"""信号状态机（批次2）：NEW → PUSHED → ACK → FILLED / EXPIRED / REJECTED。

设计要点（吸收 LEAN 订单票据与 vn.py 风控状态）：
- 终态不可迁移：FILLED / EXPIRED / REJECTED；任何非法迁移都落审计表。
- 四时间戳：created_at（生成）、pushed_at（推送）、acked_at（人工确认）、
  filled_at（成交回填）；它们的中位差就是滑点归因的分母。
- dryrun 信号走同一状态机但不允许 PUSHED，防止模拟盘污染推送审计。
- 旧 status 字段继续维护，前端与历史数据不用一次性迁移。
"""
from __future__ import annotations

from app import db

TERMINAL = {"FILLED", "EXPIRED", "REJECTED"}
ALLOWED = {
    # NEW 允许直接 ACK：用户可能绕过推送、直接从账本页确认一笔成交
    "NEW": {"PUSHED", "ACK", "REJECTED", "EXPIRED"},
    "PUSHED": {"ACK", "REJECTED", "EXPIRED"},
    "ACK": {"FILLED", "REJECTED", "EXPIRED"},
    "FILLED": set(),
    "EXPIRED": set(),
    "REJECTED": set(),
}
_STATUS = {
    "NEW": "pending", "PUSHED": "pending", "ACK": "pending",
    "FILLED": "followed", "EXPIRED": "expired", "REJECTED": "ignored",
}
_TIME_COL = {
    "PUSHED": "pushed_at", "ACK": "acked_at", "FILLED": "filled_at",
}


def _log(sid: int | None, frm: str, to: str, reason: str,
         actor: str, ok: bool) -> None:
    with db.db() as conn:
        conn.execute(
            "INSERT INTO signal_transition_log(signal_id,from_state,to_state,reason,actor,ok) "
            "VALUES(?,?,?,?,?,?)",
            (sid, frm, to, reason, actor, 1 if ok else 0))


def state_of(sid: int) -> str | None:
    row = db.get_signal(sid)
    return (row["state"] if row and row["state"] else ("NEW" if row else None))


def transition(sid: int, to: str, reason: str = "", actor: str = "system") -> bool:
    """尝试状态迁移；非法迁移返回 False 并落审计表。"""
    row = db.get_signal(sid)
    if row is None:
        _log(sid, "?", to, reason or "信号不存在", actor, False)
        return False
    frm = row["state"] if row["state"] else "NEW"
    if frm in TERMINAL or to not in ALLOWED.get(frm, set()):
        _log(sid, frm, to, reason or "非法迁移", actor, False)
        return False
    if to == "PUSHED" and row["dryrun"]:
        _log(sid, frm, to, reason or "dryrun 信号禁止推送", actor, False)
        return False
    col = _TIME_COL.get(to)
    sets = [f"state=?", "status=?"]
    args: list = [to, _STATUS[to]]
    if col:
        sets.append(f"{col}=datetime('now','localtime')")
    if to in TERMINAL:
        sets.append("followed_at=datetime('now','localtime')")
    args.append(sid)
    with db.db() as conn:
        conn.execute(f"UPDATE signal SET {','.join(sets)} WHERE id=?", args)
    _log(sid, frm, to, reason, actor, True)
    return True


def mark_pushed(sids: list[int], reason: str = "推送") -> dict:
    """批量标记已推送；dryrun 信号自动跳过。"""
    ok, failed = [], []
    for sid in sids:
        (ok if transition(sid, "PUSHED", reason, "system") else failed).append(sid)
    return {"ok": ok, "failed": failed}


def ack(sid: int, actor: str = "user") -> bool:
    """人工确认：表示用户看到并决定执行，区别于被动收到推送。"""
    return transition(sid, "ACK", "人工确认", actor)


def fill(sid: int, actor: str = "user") -> bool:
    """成交回填：必须先 ACK（或由 follow_signal 自动补 ACK）。"""
    return transition(sid, "FILLED", "成交回填", actor)


def reject(sid: int, actor: str = "user") -> bool:
    return transition(sid, "REJECTED", "人工忽略", actor)


def expire(sid: int, actor: str = "system") -> bool:
    return transition(sid, "EXPIRED", "超过时效", actor)


def bulk_transition(to: str, reason: str = "", actor: str = "system") -> int:
    """对当前可迁移到 to 的信号批量操作（如一键忽略）。"""
    ids = [r["id"] for r in db.list_signals() if state_of(r["id"]) in
           {s for s, allowed in ALLOWED.items() if to in allowed}]
    return sum(1 for sid in ids if transition(sid, to, reason, actor))


def illegal_attempts(limit: int = 50) -> list[dict]:
    with db.db() as conn:
        rows = conn.execute(
            "SELECT * FROM signal_transition_log WHERE ok=0 ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
    return [dict(r) for r in rows]


def state_stats() -> dict:
    with db.db() as conn:
        rows = conn.execute(
            "SELECT state, COUNT(*) AS n FROM signal GROUP BY state").fetchall()
    out = {s: 0 for s in ALLOWED}
    for r in rows:
        out[r["state"] or "NEW"] = int(r["n"])
    return out
