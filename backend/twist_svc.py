"""捻绳机次：开跑、读数、结批。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend import audit_svc, locks_svc, yarn_svc
from backend.db import row_dict, rows_dict
from backend.rules import (
    RuleError,
    assert_lot_locked_for_run,
    assert_run_open_for_reading,
    assert_tpi_sane,
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_machines(conn: sqlite3.Connection) -> list[dict]:
    return rows_dict(conn.execute("SELECT * FROM machines ORDER BY id").fetchall())


def list_runs(conn: sqlite3.Connection, status: str | None = None) -> list[dict]:
    if status:
        return rows_dict(
            conn.execute(
                "SELECT * FROM twist_runs WHERE status=? ORDER BY id DESC",
                (status,),
            ).fetchall()
        )
    return rows_dict(conn.execute("SELECT * FROM twist_runs ORDER BY id DESC").fetchall())


def get_run(conn: sqlite3.Connection, run_id: int) -> dict | None:
    return row_dict(conn.execute("SELECT * FROM twist_runs WHERE id=?", (run_id,)).fetchone())


def list_readings(conn: sqlite3.Connection, run_id: int) -> list[dict]:
    return rows_dict(
        conn.execute(
            "SELECT * FROM twist_readings WHERE run_id=? ORDER BY seq",
            (run_id,),
        ).fetchall()
    )


def list_links(conn: sqlite3.Connection, run_id: int) -> list[dict]:
    return rows_dict(
        conn.execute(
            "SELECT l.*, s.spool_code, s.residual_m FROM twist_spool_links l "
            "JOIN yarn_spools s ON s.id=l.spool_id WHERE l.run_id=? ORDER BY l.id",
            (run_id,),
        ).fetchall()
    )


def open_run(
    conn: sqlite3.Connection,
    run_code: str,
    machine_id: int,
    lot_id: int,
    target_tpi: float,
    spool_ids: list[int],
    actor: str,
    note: str = "",
) -> dict:
    lot = yarn_svc.get_lot(conn, lot_id)
    assert_lot_locked_for_run(lot)
    machine = row_dict(conn.execute("SELECT * FROM machines WHERE id=?", (machine_id,)).fetchone())
    if not machine:
        raise RuleError("设备不存在")
    if target_tpi <= 0:
        raise RuleError("目标捻度无效")
    if not spool_ids:
        raise RuleError("至少绑定一只纱锭")
    for sid in spool_ids:
        sp = row_dict(conn.execute("SELECT * FROM yarn_spools WHERE id=?", (sid,)).fetchone())
        if not sp or int(sp["lot_id"]) != int(lot_id):
            raise RuleError(f"纱锭 {sid} 不属于本批")
        if float(sp["residual_m"]) <= 0:
            raise RuleError(f"纱锭 {sid} 已用尽")
    try:
        conn.execute(
            "INSERT INTO twist_runs(run_code,machine_id,lot_id,target_tpi,status,closed,closed_at,operator,note,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                run_code.strip(),
                machine_id,
                lot_id,
                float(target_tpi),
                "运转中",
                0,
                "",
                actor,
                note or "",
                _now(),
            ),
        )
    except sqlite3.IntegrityError as e:
        raise RuleError("机次号已存在") from e
    run_id = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    for sid in spool_ids:
        conn.execute(
            "INSERT INTO twist_spool_links(run_id,spool_id,meters_fed) VALUES(?,?,0)",
            (run_id, sid),
        )
    conn.execute("UPDATE machines SET status=? WHERE id=?", ("运转", machine_id))
    audit_svc.write(conn, actor, "open_run", run_code, f"machine={machine_id} lot={lot_id}")
    return get_run(conn, run_id)  # type: ignore[return-value]


def add_reading(
    conn: sqlite3.Connection,
    run_id: int,
    tpi_value: float,
    tension_n: float,
    actor: str,
    source: str = "人工",
) -> dict:
    run = get_run(conn, run_id)
    assert_run_open_for_reading(run)
    assert_tpi_sane(float(run["target_tpi"]), float(tpi_value))  # type: ignore[index]
    if tension_n < 0:
        raise RuleError("张力无效")
    seq_row = conn.execute(
        "SELECT COALESCE(MAX(seq),0) AS m FROM twist_readings WHERE run_id=?",
        (run_id,),
    ).fetchone()
    seq = int(seq_row["m"]) + 1
    conn.execute(
        "INSERT INTO twist_readings(run_id,seq,tpi_value,tension_n,captured_at,source) VALUES(?,?,?,?,?,?)",
        (run_id, seq, float(tpi_value), float(tension_n), _now(), source),
    )
    rid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    audit_svc.write(conn, actor, "add_reading", f"run:{run_id}", f"seq={seq} tpi={tpi_value}")
    return row_dict(conn.execute("SELECT * FROM twist_readings WHERE id=?", (rid,)).fetchone())  # type: ignore[return-value]


def feed_meters(conn: sqlite3.Connection, run_id: int, spool_id: int, meters: float, actor: str) -> dict:
    run = get_run(conn, run_id)
    assert_run_open_for_reading(run)
    if meters <= 0:
        raise RuleError("喂入米数无效")
    link = row_dict(
        conn.execute(
            "SELECT * FROM twist_spool_links WHERE run_id=? AND spool_id=?",
            (run_id, spool_id),
        ).fetchone()
    )
    if not link:
        raise RuleError("纱锭未绑定本机次")
    yarn_svc.consume_spool_meters(conn, spool_id, meters)
    conn.execute(
        "UPDATE twist_spool_links SET meters_fed=meters_fed+? WHERE id=?",
        (float(meters), link["id"]),
    )
    audit_svc.write(conn, actor, "feed_meters", f"run:{run_id}", f"spool={spool_id} m={meters}")
    return row_dict(
        conn.execute("SELECT * FROM twist_spool_links WHERE id=?", (link["id"],)).fetchone()
    )  # type: ignore[return-value]


def close_run(conn: sqlite3.Connection, run_id: int, actor: str) -> dict:
    """机次结批：正式主档与正式卷盘边表同一数据库事务双写（写路径甲，唯一写口）。

    不设影子轨：边表先沉匣、升正再迁入的乙写法不在本仓启用，禁止双轨并行。
    本函数只在当前连接的同一事务内做写操作，提交/回滚由调用方（路由层）统一负责；
    任一边表或主档写失败都抛出，路由层 rollback 后主档与边表同败、零脏增。

    并发互斥不靠手工 BEGIN（本仓为共享单连接、统一延迟事务），而由三层保证：
    连接级 busy_timeout 让后到者等待、yard_locks 的 UNIQUE 撞键归一为业务 RuleError、
    reel_close_edges 的 UNIQUE(run_id, spool_id) 作为重边最后防线。
    """
    run = get_run(conn, run_id)
    if not run:
        raise RuleError("机次不存在")
    # 注意：不在此处做 closed 早返回。结批互斥判定必须置于 yard 业务锁保护内，
    # 否则两个并发请求会在加锁前同时通过 closed==0 检查，造成无锁双成。
    readings = list_readings(conn, run_id)
    if len(readings) < 2:
        raise RuleError("至少两笔捻度读数方可结批")

    from backend import reel_svc  # 延迟导入，避免 twist<->reel 模块级环依赖

    key = locks_svc.run_lock_key(run_id)
    locks_svc.acquire(conn, key, actor, "机次结批双写")
    try:
        # 取锁后在锁保护下重检主档：并发排队的后到者/重复结批在此撞上已结批即互斥拒绝，
        # 保证同一结批写段只被一路执行，主档与边表不会双写。
        locked_run = get_run(conn, run_id)
        if not locked_run:
            raise RuleError("机次不存在")
        if int(locked_run["closed"]):
            raise RuleError(f"机次 {run_id} 已结批，重复/并发结批被互斥拒绝")
        spool_ids = [int(l["spool_id"]) for l in list_links(conn, run_id)]
        if not spool_ids:
            raise RuleError("机次未绑定纱锭，禁止结批")
        # 先落正式卷盘边，再翻主档；两者同一事务，边失败则主档绝不先结批
        edges = reel_svc.write_close_edges(conn, run_id, spool_ids, actor)
        conn.execute(
            "UPDATE twist_runs SET closed=1, status=?, closed_at=?, operator=? WHERE id=?",
            ("已结批", _now(), actor, run_id),
        )
        conn.execute(
            "UPDATE machines SET status=? WHERE id=?",
            ("空闲", run["machine_id"]),
        )
        audit_svc.write(
            conn,
            actor,
            "close_run",
            run["run_code"],
            f"readings={len(readings)} edges={len(edges)}",
        )
    finally:
        # 锁的删除与业务写同事务；失败时随路由层 rollback 一并撤销，不留持锁
        locks_svc.release(conn, key, actor)
    return get_run(conn, run_id)  # type: ignore[return-value]


def run_detail(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    run = get_run(conn, run_id)
    if not run:
        raise RuleError("机次不存在")
    from backend import reel_svc

    links = list_links(conn, run_id)
    edges = reel_svc.list_close_edges(conn, run_id)
    expected = reel_svc.expected_edge_spool_ids(conn, run_id)
    return {
        "run": run,
        "readings": list_readings(conn, run_id),
        "links": links,
        "avg_tpi": _avg_tpi(list_readings(conn, run_id)),
        "close_edges": edges,
        "expected_edge_count": len(expected),
        "edge_complete": bool(expected)
        and {int(e["spool_id"]) for e in edges} == set(expected),
    }


def _avg_tpi(readings: list[dict]) -> float | None:
    if not readings:
        return None
    return round(sum(float(r["tpi_value"]) for r in readings) / len(readings), 3)


def board(conn: sqlite3.Connection) -> dict[str, Any]:
    runs = list_runs(conn)
    open_n = sum(1 for r in runs if not int(r["closed"]))
    closed_n = sum(1 for r in runs if int(r["closed"]))
    return {
        "machines": list_machines(conn),
        "open_runs": open_n,
        "closed_runs": closed_n,
        "recent": runs[:12],
    }
