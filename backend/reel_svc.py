"""卷盘计量与线架入位。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend import audit_svc, bay_svc, twist_svc
from backend.db import row_dict, rows_dict
from backend.rules import RuleError, assert_run_closed_for_proof, bay_has_room


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_reels(conn: sqlite3.Connection, run_id: int | None = None) -> list[dict]:
    if run_id is None:
        return rows_dict(conn.execute("SELECT * FROM reels ORDER BY id DESC").fetchall())
    return rows_dict(
        conn.execute("SELECT * FROM reels WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    )


def get_reel(conn: sqlite3.Connection, reel_id: int) -> dict | None:
    return row_dict(conn.execute("SELECT * FROM reels WHERE id=?", (reel_id,)).fetchone())


def create_reel(
    conn: sqlite3.Connection,
    reel_code: str,
    run_id: int,
    length_m: float,
    diameter_mm: float,
    actor: str,
    require_closed: bool = True,
) -> dict:
    run = twist_svc.get_run(conn, run_id)
    if not run:
        raise RuleError("机次不存在")
    if require_closed:
        assert_run_closed_for_proof(run)
    if length_m <= 0 or diameter_mm <= 0:
        raise RuleError("卷盘尺寸无效")
    try:
        conn.execute(
            "INSERT INTO reels(reel_code,run_id,length_m,residual_m,diameter_mm,status,rack_bay,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                reel_code.strip(),
                run_id,
                float(length_m),
                float(length_m),
                float(diameter_mm),
                "待检",
                "",
                _now(),
            ),
        )
    except sqlite3.IntegrityError as e:
        raise RuleError("卷盘号已存在") from e
    rid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    audit_svc.write(conn, actor, "create_reel", reel_code, f"run={run_id} len={length_m}")
    return get_reel(conn, rid)  # type: ignore[return-value]


def assign_bay(conn: sqlite3.Connection, reel_id: int, bay_code: str, actor: str) -> dict:
    reel = get_reel(conn, reel_id)
    if not reel:
        raise RuleError("卷盘不存在")
    bay = bay_svc.get_bay_by_code(conn, bay_code)
    bay_has_room(bay)
    old = reel.get("rack_bay") or ""
    if old and old != bay_code:
        bay_svc.release_one(conn, old)
    if old != bay_code:
        bay_svc.occupy_one(conn, bay_code)
    conn.execute("UPDATE reels SET rack_bay=? WHERE id=?", (bay_code, reel_id))
    audit_svc.write(conn, actor, "assign_bay", reel["reel_code"], f"bay={bay_code}")
    return get_reel(conn, reel_id)  # type: ignore[return-value]


def adjust_residual(conn: sqlite3.Connection, reel_id: int, residual_m: float) -> dict:
    if residual_m < 0:
        raise RuleError("余长不能为负")
    conn.execute("UPDATE reels SET residual_m=? WHERE id=?", (float(residual_m), reel_id))
    return get_reel(conn, reel_id)  # type: ignore[return-value]


def inventory(conn: sqlite3.Connection) -> dict[str, Any]:
    reels = list_reels(conn)
    return {
        "count": len(reels),
        "total_residual_m": round(sum(float(r["residual_m"]) for r in reels), 2),
        "by_status": _group_status(reels),
        "items": reels,
    }


def list_close_edges(conn: sqlite3.Connection, run_id: int | None = None) -> list[dict]:
    """正式卷盘边表读数。run_id 为空则读全部边。"""
    if run_id is None:
        return rows_dict(conn.execute("SELECT * FROM reel_close_edges ORDER BY id").fetchall())
    return rows_dict(
        conn.execute(
            "SELECT * FROM reel_close_edges WHERE run_id=? ORDER BY spool_id",
            (run_id,),
        ).fetchall()
    )


def write_close_edges(
    conn: sqlite3.Connection,
    run_id: int,
    spool_ids: list[int],
    actor: str,
) -> list[dict]:
    """结批双写的卷盘边表写口：一机次一纱锭仅一条正式边。

    与机次主档处于同一数据库事务内调用；本函数只做落边，提交/回滚由结批写路径统一负责。
    同机次同纱锭唯一约束是重边的最后防线，撞键归一为业务 RuleError。
    """
    from backend import twist_svc  # 延迟导入，避免 reel<->twist 模块级环依赖

    run = twist_svc.get_run(conn, run_id)
    if not run:
        raise RuleError("机次不存在")
    if not spool_ids:
        raise RuleError("结批边表无纱锭可落边")
    now = _now()
    rows: list[tuple[Any, ...]] = []
    seen: set[int] = set()
    for sid in spool_ids:
        sid = int(sid)
        if sid in seen:
            raise RuleError(f"纱锭 {sid} 重复落边")
        seen.add(sid)
        link = row_dict(
            conn.execute(
                "SELECT meters_fed FROM twist_spool_links WHERE run_id=? AND spool_id=?",
                (run_id, sid),
            ).fetchone()
        )
        if not link:
            raise RuleError(f"纱锭 {sid} 未绑定本机次，禁止落卷盘边")
        edge_code = f"EDGE-RUN{run_id}-SP{sid}"
        rows.append((edge_code, run_id, sid, float(link["meters_fed"]), "待落盘", now))
    try:
        conn.executemany(
            "INSERT INTO reel_close_edges(edge_code,run_id,spool_id,meters_fed,status,created_at) "
            "VALUES(?,?,?,?,?,?)",
            rows,
        )
    except sqlite3.IntegrityError as e:
        raise RuleError("卷盘边表落边冲突，禁止重边") from e
    audit_svc.write(
        conn,
        actor,
        "write_close_edges",
        run["run_code"],
        f"run={run_id} edges={len(rows)}",
    )
    return list_close_edges(conn, run_id)


def expected_edge_spool_ids(conn: sqlite3.Connection, run_id: int) -> list[int]:
    """机次结批应落边的纱锭集合（来自正式配组链接）。"""
    rows = conn.execute(
        "SELECT spool_id FROM twist_spool_links WHERE run_id=? ORDER BY spool_id",
        (run_id,),
    ).fetchall()
    return [int(r["spool_id"]) for r in rows]


def _group_status(reels: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in reels:
        out[r["status"]] = out.get(r["status"], 0) + 1
    return out
