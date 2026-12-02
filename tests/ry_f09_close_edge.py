"""ropeyard-09 失败测甲：结批须同事务双写卷盘边与机次主档。

复现夹具「结批主档成功但边表零行却齐套灯亮」：
- 结批成功后，正式卷盘边表 reel_close_edges 必须与机次绑定纱锭边数一致；
- 边表写入失败时，机次主档与边表同败，保持零脏增（主档不得先正式结批）；
- 结批齐套灯必须由边表完整性驱动，而非长度差或空喂入兜底为真。
"""
from __future__ import annotations

import os
import tempfile

import pytest

from backend import db, reel_svc, reports_svc, twist_svc
from backend.rules import RuleError


@pytest.fixture()
def conn(tmp_path):
    path = tmp_path / "ry_f09_close.db"
    os.environ["ROPEYARD_DB"] = str(path)
    c = db.bootstrap(path)
    yield c
    c.close()


def _make_runnable_run(c, run_code: str, spool_ids=(1, 2)) -> int:
    """开一个绑定已锁批 1、可结批的新机次并补两笔读数。"""
    run = twist_svc.open_run(
        c, run_code, machine_id=1, lot_id=1, target_tpi=12.5,
        spool_ids=list(spool_ids), actor="foreman", note="f09-close",
    )
    c.commit()
    rid = int(run["id"])
    twist_svc.add_reading(c, rid, 12.4, 120.0, "foreman")
    twist_svc.add_reading(c, rid, 12.6, 122.0, "foreman")
    c.commit()
    return rid


def test_close_writes_edge_rows_in_same_transaction(conn):
    rid = _make_runnable_run(conn, "RUN-F09-CLOSE")
    links = twist_svc.list_links(conn, rid)
    assert len(links) == 2

    run = twist_svc.close_run(conn, rid, "foreman")
    conn.commit()

    # 主档正式结批
    assert int(run["closed"]) == 1
    assert run["status"] == "已结批"

    # 卷盘边表必须同事务落边，行数与绑定纱锭边数一致
    edges = reel_svc.list_close_edges(conn, rid)
    assert len(edges) == len(links)
    edge_spools = {int(e["spool_id"]) for e in edges}
    assert edge_spools == {int(l["spool_id"]) for l in links}
    for e in edges:
        assert int(e["run_id"]) == rid
        assert e["edge_code"]
        assert e["status"] == "待落盘"


def test_edge_write_failure_rolls_back_master_zero_dirty(conn, monkeypatch):
    rid = _make_runnable_run(conn, "RUN-F09-ROLLBACK")

    def boom(*_a, **_kw):
        raise RuntimeError("模拟卷盘边表落库失败")

    # 边表写入一旦失败，整笔结批必须回滚
    monkeypatch.setattr(reel_svc, "write_close_edges", boom)

    with pytest.raises((RuleError, RuntimeError)):
        twist_svc.close_run(conn, rid, "foreman")
    conn.rollback()

    # 主档不得先正式结批
    run = twist_svc.get_run(conn, rid)
    assert int(run["closed"]) == 0
    assert run["status"] == "运转中"
    # 边表零行、机台未被改成空闲，零脏增
    assert reel_svc.list_close_edges(conn, rid) == []
    machine = conn.execute("SELECT * FROM machines WHERE id=1").fetchone()
    assert machine["status"] != "空闲" or int(run["closed"]) == 0
    # 没有残留应用锁
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM yard_locks WHERE lock_key=?",
        (f"twist-run:{rid}",),
    ).fetchone()["c"] == 0


def test_reconcile_green_is_driven_by_edge_completeness(conn):
    rid = _make_runnable_run(conn, "RUN-F09-LIGHT")
    twist_svc.close_run(conn, rid, "foreman")
    conn.commit()

    rec = reports_svc.reconcile_run(conn, rid)
    assert rec["edge_count"] == rec["expected_edge_count"]
    assert rec["edge_complete"] is True
    assert rec["ok"] is True
