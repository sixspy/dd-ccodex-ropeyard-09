#!/usr/bin/env python3
"""ropeyard-09 并发双请求脚本：两路抢「结批双写互斥」。

用两条独立 HTTP 会话（屏障同步）同时对同一机次发起结批，验证：
- 至多一路 200 结批成功，另一路被互斥拒绝（400 业务 RuleError），无 500/裸 SQLite 异常；
- 结批后正式卷盘边表行数恰好等于绑定纱锭数，无重边、无翻倍；
- close_run 审计只一条，主档只结批一次。

用法（隔离临时库，不污染 data/）：
  python -I scripts/race_ry_f09_edge.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

# 允许从仓库根直接运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ROPEYARD_DB"] = _tmp.name

from app import app  # noqa: E402
from backend import db, reel_svc, twist_svc  # noqa: E402


def _login(client: TestClient) -> dict[str, str]:
    r = client.post("/api/login", json={"username": "foreman", "password": "rope-demo"})
    r.raise_for_status()
    return {"X-Token": r.json()["token"]}


def _prepare_run() -> int:
    """直接用服务层开一个绑定已锁批 1、含两笔读数的可结批机次。"""
    c = db.bootstrap(Path(_tmp.name))
    run = twist_svc.open_run(
        c, "RUN-RACE-F09", machine_id=1, lot_id=1, target_tpi=12.5,
        spool_ids=[1, 2], actor="foreman", note="race f09",
    )
    c.commit()
    rid = int(run["id"])
    twist_svc.add_reading(c, rid, 12.4, 120.0, "foreman")
    twist_svc.add_reading(c, rid, 12.6, 122.0, "foreman")
    c.commit()
    return rid


def main() -> int:
    rid = _prepare_run()
    barrier = threading.Barrier(2)
    results: list[dict] = []

    def worker(name: str) -> None:
        client = TestClient(app)
        headers = _login(client)
        barrier.wait()  # 两线程同时放行，最大化争用
        r = client.post(f"/api/twist/runs/{rid}/close", headers=headers)
        results.append({"worker": name, "status": r.status_code, "body": r.json()})

    t1 = threading.Thread(target=worker, args=("A",))
    t2 = threading.Thread(target=worker, args=("B",))
    t1.start(); t2.start()
    t1.join(20); t2.join(20)

    c = db.connect(Path(_tmp.name))
    edges = reel_svc.list_close_edges(c, rid)
    run = twist_svc.get_run(c, rid)
    audits = c.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action='close_run' AND entity='RUN-RACE-F09'"
    ).fetchone()["n"]
    locks = c.execute(
        "SELECT COUNT(*) AS n FROM yard_locks WHERE lock_key=?", (f"twist-run:{rid}",)
    ).fetchone()["n"]

    print("== 并发结批响应 ==")
    for r in sorted(results, key=lambda x: x["worker"]):
        print(f"  worker={r['worker']} status={r['status']} body={r['body']}")
    print("== 库内对账 ==")
    print(f"  run.closed={int(run['closed'])} edges={len(edges)} close_audits={audits} locks_left={locks}")
    for e in edges:
        print(f"  edge {e['edge_code']} run={e['run_id']} spool={e['spool_id']} status={e['status']}")

    statuses = sorted(r["status"] for r in results)
    ok = (
        statuses == [200, 400]
        and int(run["closed"]) == 1
        and len(edges) == 2
        and len({(e["run_id"], e["spool_id"]) for e in edges}) == 2
        and audits == 1
        and locks == 0
        and all(r["status"] != 500 for r in results)
    )
    print("RACE_RESULT:", "PASS 互斥成立、无双写重边" if ok else "FAIL 存在无锁双成或脏数据")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
