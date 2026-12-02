"""ropeyard-09 争用失败测：两路抢「结批双写互斥」禁止无锁双成。

两条独立连接 + 屏障同时对同一机次发起结批：
- 至多一路执行结批写段，边表行数严格等于绑定纱锭数，禁止重边；
- 主档只结批一次、close_run 审计只一条、应用锁全部释放；
- 互斥冲突必须归一为业务 RuleError，禁止裸 sqlite3.IntegrityError/OperationalError 外泄；
- 不同机次锁键互不阻塞，可并发结批。
"""
from __future__ import annotations

import os
import sqlite3
import threading

import pytest

from backend import db, reel_svc, twist_svc
from backend.rules import RuleError


def _fresh_conn(path) -> sqlite3.Connection:
    c = db.connect(path)
    c.execute("PRAGMA busy_timeout=8000")
    return c


@pytest.fixture()
def path(tmp_path):
    p = tmp_path / "ry_f09_race.db"
    os.environ["ROPEYARD_DB"] = str(p)
    db.bootstrap(p)
    return p


def _ready_run(c, run_code: str, spool_ids=(1, 2)) -> int:
    run = twist_svc.open_run(
        c, run_code, machine_id=3, lot_id=1, target_tpi=12.5,
        spool_ids=list(spool_ids), actor="foreman",
    )
    c.commit()
    rid = int(run["id"])
    twist_svc.add_reading(c, rid, 12.4, 120.0, "foreman")
    twist_svc.add_reading(c, rid, 12.6, 122.0, "foreman")
    c.commit()
    return rid


def test_concurrent_close_same_run_is_mutually_exclusive(path):
    setup = _fresh_conn(path)
    rid = _ready_run(setup, "RUN-F09-RACE")
    link_count = len(twist_svc.list_links(setup, rid))
    setup.close()

    outcomes: list[dict] = []
    barrier = threading.Barrier(2)

    def worker(actor: str) -> None:
        c = _fresh_conn(path)
        try:
            barrier.wait()
            run = twist_svc.close_run(c, rid, actor)
            c.commit()
            outcomes.append({"actor": actor, "ok": True, "closed": int(run["closed"])})
        except RuleError as e:
            c.rollback()
            outcomes.append({"actor": actor, "ok": False, "rule": str(e)})
        except (sqlite3.IntegrityError, sqlite3.OperationalError) as e:
            c.rollback()
            outcomes.append({"actor": actor, "ok": False, "raw_sqlite": repr(e)})
        finally:
            c.close()

    t1 = threading.Thread(target=worker, args=("foreman",))
    t2 = threading.Thread(target=worker, args=("twister",))
    t1.start(); t2.start()
    t1.join(15); t2.join(15)
    assert not t1.is_alive() and not t2.is_alive()

    # 禁止裸 SQLite 异常外泄，互斥只能以业务 RuleError 表达
    assert all("raw_sqlite" not in o for o in outcomes), outcomes
    assert len(outcomes) == 2
    assert any(o["ok"] for o in outcomes)  # 至少一路结批成功

    check = _fresh_conn(path)
    run = twist_svc.get_run(check, rid)
    assert int(run["closed"]) == 1  # 主档只结批一次

    edges = reel_svc.list_close_edges(check, rid)
    # 无锁双成的硬证据：边数恰好等于纱锭边数，不得翻倍
    assert len(edges) == link_count
    keys = [(int(e["run_id"]), int(e["spool_id"])) for e in edges]
    assert len(set(keys)) == len(keys)  # 同机次同纱锭唯一，无重边

    close_audits = check.execute(
        "SELECT COUNT(*) AS c FROM audit_log WHERE action='close_run' AND entity=?",
        (run["run_code"],),
    ).fetchone()["c"]
    assert close_audits == 1  # 结批写段只执行一次

    left_locks = check.execute(
        "SELECT COUNT(*) AS c FROM yard_locks WHERE lock_key=?",
        (f"twist-run:{rid}",),
    ).fetchone()["c"]
    assert left_locks == 0  # 锁全部释放
    check.close()


def test_concurrent_close_distinct_runs_do_not_block(path):
    setup = _fresh_conn(path)
    rid_a = _ready_run(setup, "RUN-F09-RACE-A", spool_ids=(1,))
    rid_b = _ready_run(setup, "RUN-F09-RACE-B", spool_ids=(2,))
    setup.close()

    barrier = threading.Barrier(2)
    results: list[bool] = []

    def worker(rid: int, actor: str) -> None:
        c = _fresh_conn(path)
        try:
            barrier.wait()
            twist_svc.close_run(c, rid, actor)
            c.commit()
            results.append(True)
        except RuleError:
            results.append(False)
        finally:
            c.close()

    ta = threading.Thread(target=worker, args=(rid_a, "foreman"))
    tb = threading.Thread(target=worker, args=(rid_b, "twister"))
    ta.start(); tb.start()
    ta.join(15); tb.join(15)

    check = _fresh_conn(path)
    assert int(twist_svc.get_run(check, rid_a)["closed"]) == 1
    assert int(twist_svc.get_run(check, rid_b)["closed"]) == 1
    assert results == [True, True]  # 不同锁键互不阻塞
    check.close()
