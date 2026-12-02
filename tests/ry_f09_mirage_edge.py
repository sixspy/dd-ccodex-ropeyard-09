"""ropeyard-09 失败测乙：总览对账不得把缺边映成齐套假绿。

事故现场用低层 SQL 复刻「主档已正式结批、卷盘边表零行」：
- 边表零行（含喂入为 0 的兜底场景）必须判红，禁止 `if fed else True` 式假绿；
- 部分缺边（应有 N 边实有 M<N）必须判红；
- 只有边数齐套才允许齐套灯亮，长度差不得单独决定绿灯。
"""
from __future__ import annotations

import os

import pytest

from backend import db, reel_svc, reports_svc, twist_svc


@pytest.fixture()
def conn(tmp_path):
    path = tmp_path / "ry_f09_mirage.db"
    os.environ["ROPEYARD_DB"] = str(path)
    c = db.bootstrap(path)
    yield c
    c.close()


def _open_with_readings(c, run_code: str, spool_ids, feed=None):
    run = twist_svc.open_run(
        c, run_code, machine_id=2, lot_id=1, target_tpi=12.5,
        spool_ids=list(spool_ids), actor="foreman",
    )
    c.commit()
    rid = int(run["id"])
    twist_svc.add_reading(c, rid, 12.4, 120.0, "foreman")
    twist_svc.add_reading(c, rid, 12.6, 122.0, "foreman")
    if feed:
        for sid, meters in feed.items():
            twist_svc.feed_meters(c, rid, sid, meters, "foreman")
    c.commit()
    return rid


def _force_master_closed_without_edges(c, rid: int) -> None:
    """复刻事故写法：只把主档置为已结批，卷盘边表一行不落。"""
    c.execute(
        "UPDATE twist_runs SET closed=1, status='已结批', closed_at='2026-12-02T00:00:00Z' WHERE id=?",
        (rid,),
    )
    c.commit()


def test_zero_edges_closed_run_is_red_even_when_no_feed(conn):
    # 喂入为 0：旧口径 `if fed else True` 会直接给绿灯
    rid = _open_with_readings(conn, "RUN-F09-MIRAGE-ZERO", spool_ids=(1, 2))
    _force_master_closed_without_edges(conn, rid)

    assert reel_svc.list_close_edges(conn, rid) == []
    rec = reports_svc.reconcile_run(conn, rid)

    assert rec["expected_edge_count"] == 2
    assert rec["edge_count"] == 0
    assert rec["edge_complete"] is False
    assert rec["ok"] is False
    assert rec["edge_gaps"]  # 须指出缺哪条边


def test_partial_edges_closed_run_is_red(conn):
    rid = _open_with_readings(
        conn, "RUN-F09-MIRAGE-PART", spool_ids=(1, 2), feed={1: 100.0, 2: 120.0}
    )
    # 只落一条边，缺第二条
    reel_svc.write_close_edges(conn, rid, [1], "foreman")
    _force_master_closed_without_edges(conn, rid)
    conn.commit()

    rec = reports_svc.reconcile_run(conn, rid)
    assert rec["expected_edge_count"] == 2
    assert rec["edge_count"] == 1
    assert rec["edge_complete"] is False
    assert rec["ok"] is False


def test_complete_edges_turn_green_despite_length_gap(conn):
    rid = _open_with_readings(
        conn, "RUN-F09-MIRAGE-FULL", spool_ids=(1, 2), feed={1: 100.0, 2: 120.0}
    )
    reel_svc.write_close_edges(conn, rid, [1, 2], "foreman")
    _force_master_closed_without_edges(conn, rid)
    # 补一盘与喂入米数匹配的卷盘，使长度差落在容差带内
    reel_svc.create_reel(conn, "REEL-F09-FULL", rid, 220.0, 16.0, "foreman", require_closed=True)
    conn.commit()

    rec = reports_svc.reconcile_run(conn, rid)
    assert rec["edge_complete"] is True
    # 边齐套是绿灯硬前置；长度差在容差内则齐套灯亮
    assert rec["ok"] is True


def test_open_run_without_edges_not_falsely_flagged(conn):
    # 未结批机次不应被当成"结批缺边"事故，但也不能冒充齐套
    rid = _open_with_readings(conn, "RUN-F09-MIRAGE-OPEN", spool_ids=(1, 2))
    rec = reports_svc.reconcile_run(conn, rid)
    assert int(rec["run"]["closed"]) == 0
    assert rec["edge_complete"] is False
