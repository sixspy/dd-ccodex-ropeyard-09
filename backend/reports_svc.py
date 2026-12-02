"""台账汇总与对账视图。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend import cutship_svc, proof_svc, reel_svc, twist_svc, yarn_svc
from backend.rules import DOMAIN_BLURB, handbook_sections


def dashboard(conn: sqlite3.Connection) -> dict[str, Any]:
    lots = yarn_svc.lot_summary(conn)
    runs = twist_svc.board(conn)
    proofs = proof_svc.desk(conn)
    cuts = cutship_svc.desk(conn)
    inv = reel_svc.inventory(conn)
    closed_runs = twist_svc.list_runs(conn, "已结批")
    edge_alarms = []
    for r in closed_runs:
        rid = int(r["id"])
        expected = set(reel_svc.expected_edge_spool_ids(conn, rid))
        got = {int(e["spool_id"]) for e in reel_svc.list_close_edges(conn, rid)}
        if not expected or got != expected:
            edge_alarms.append(
                {
                    "run_id": rid,
                    "run_code": r["run_code"],
                    "expected": len(expected),
                    "actual": len(got & expected),
                    "missing": sorted(expected - got),
                }
            )
    return {
        "blurb": DOMAIN_BLURB.strip(),
        "lots": len(lots),
        "locked_lots": sum(1 for x in lots if int(x["locked"])),
        "open_runs": runs["open_runs"],
        "closed_runs": runs["closed_runs"],
        "formal_proofs": len(proofs["formal"]),
        "shadow_proofs": len(proofs["shadow"]),
        "formal_cuts": len(cuts["formal"]),
        "total_cut_m": cuts["total_cut_m"],
        "reel_residual_m": inv["total_residual_m"],
        "close_edge_alarms": edge_alarms,
        "close_edge_alarm_count": len(edge_alarms),
        "handbook": handbook_sections(),
    }


def reconcile_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    detail = twist_svc.run_detail(conn, run_id)
    reels = reel_svc.list_reels(conn, run_id)
    proofs = [
        t
        for t in proof_svc.list_tests(conn)
        if int(t["run_id"]) == int(run_id) and not int(t["is_shadow"])
    ]
    fed = sum(float(l["meters_fed"]) for l in detail["links"])
    reel_len = sum(float(r["length_m"]) for r in reels)

    # 齐套灯由正式卷盘边表完整性驱动，禁止只比长度差、禁止空喂入兜底为真
    expected_ids = reel_svc.expected_edge_spool_ids(conn, run_id)
    edges = reel_svc.list_close_edges(conn, run_id)
    edge_spool_ids = {int(e["spool_id"]) for e in edges}
    expected_set = set(expected_ids)
    gap_ids = sorted(expected_set - edge_spool_ids)
    extra_ids = sorted(edge_spool_ids - expected_set)
    edge_complete = bool(expected_set) and not gap_ids and not extra_ids
    length_ok = abs(fed - reel_len) <= max(5.0, fed * 0.08) if fed else True

    spool_code = {
        int(s["id"]): s["spool_code"]
        for s in yarn_svc.list_spools(conn)
    }
    edge_gaps = [
        {"spool_id": sid, "spool_code": spool_code.get(sid, str(sid))} for sid in gap_ids
    ]
    return {
        "run": detail["run"],
        "avg_tpi": detail["avg_tpi"],
        "meters_fed": round(fed, 2),
        "reel_length_m": round(reel_len, 2),
        "length_gap_m": round(fed - reel_len, 2),
        "reels": reels,
        "proofs": proofs,
        "expected_edge_count": len(expected_set),
        "edge_count": len(edges),
        "edge_complete": edge_complete,
        "edge_gaps": edge_gaps,
        "edge_extras": extra_ids,
        "length_ok": length_ok,
        # 边齐套是绿灯硬前置：缺边/无边一律红，长度差只在边齐套后参与
        "ok": bool(edge_complete and length_ok),
    }


def export_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "lots": yarn_svc.list_lots(conn),
        "runs": twist_svc.list_runs(conn),
        "reels": reel_svc.list_reels(conn),
        "proofs": proof_svc.list_tests(conn, include_shadow=False),
        "cuts": cutship_svc.list_orders(conn, include_shadow=False),
    }
