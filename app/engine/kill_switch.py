"""分级熔断（批次3）：NORMAL → PAUSE → HALT，独立于策略引擎的文件状态。

关键设计：
- 状态写在磁盘（与数据库同目录的 risk_state.json），原子替换；策略进程卡死时
  仍可在外部改文件拉闸。data/HALT 文件存在即强制 HALT。
- 只升不降：系统自动只能升级；降级必须显式人工 resume，并留审计。
- 半自动系统没有撤单接口：PAUSE=停新信号，HALT=停新信号+停推送+要求人工确认。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime

from app import db
from app.account import core as account

LEVELS = {"NORMAL": 0, "PAUSE": 1, "HALT": 2}


def _paths() -> tuple[str, str]:
    base = os.path.dirname(db.DB_PATH) or "."
    return os.path.join(base, "risk_state.json"), os.path.join(base, "HALT")


def state() -> dict:
    path, halt_file = _paths()
    data = {"level": "NORMAL", "reason": "", "since": None,
            "updated_by": "system", "history": []}
    try:
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data.update(loaded)
    except (OSError, json.JSONDecodeError):
        pass
    if os.path.exists(halt_file):
        data["level"] = "HALT"
        data["reason"] = (data.get("reason", "") + "；HALT 文件存在").strip("；")
    return data


def _write(data: dict) -> None:
    path, _ = _paths()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="risk_state-", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def raise_to(level: str, reason: str = "", actor: str = "system") -> dict:
    """只升不降；返回最新状态。"""
    if level not in LEVELS:
        raise ValueError(f"未知熔断等级：{level}")
    cur = state()
    if LEVELS[level] <= LEVELS[cur["level"]]:
        return cur
    entry = {"from": cur["level"], "to": level, "reason": reason,
             "actor": actor, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    cur.update(level=level, reason=reason, since=entry["at"], updated_by=actor)
    cur.setdefault("history", []).append(entry)
    cur["history"] = cur["history"][-50:]
    _write(cur)
    try:
        db.log_push("kill_switch", f"熔断升级 {level}", reason or "无说明", "ok")
    except Exception:
        pass
    return cur


def resume(actor: str = "user", reason: str = "人工恢复") -> dict:
    """人工恢复：必须显式调用；HALT 文件仍在时拒绝恢复。"""
    path, halt_file = _paths()
    if os.path.exists(halt_file):
        raise ValueError("data/HALT 文件仍存在，请先移除后恢复")
    cur = state()
    entry = {"from": cur["level"], "to": "NORMAL", "reason": reason,
             "actor": actor, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    cur.update(level="NORMAL", reason="", since=entry["at"], updated_by=actor)
    cur.setdefault("history", []).append(entry)
    cur["history"] = cur["history"][-50:]
    _write(cur)
    db.log_push("kill_switch", "熔断恢复 NORMAL", reason, "ok")
    return cur


def can_scan() -> bool:
    return state()["level"] == "NORMAL"


def can_push() -> bool:
    return state()["level"] == "NORMAL"


def evaluate_risk(cfg: dict | None = None) -> dict:
    """日损/峰值回撤触发：当日回撤≥2% 或权益自峰值回撤≥8% → PAUSE。

    总资产 = 现金 + 持仓市值（用本地 K 线最新收盘，无网络依赖）。
    峰值取资产快照历史与当前值的最大者；快照缺失时退化为空仓现金基准。
    """
    cfg = cfg or {}
    risk = cfg.get("risk", {})
    day_limit = float(risk.get("daily_loss_limit", 0.02) or 0.02)
    peak_limit = float(risk.get("peak_drawdown_limit", 0.08) or 0.08)
    prices = {}
    from app.datasource.kline_store import load_local
    kline_dir = cfg.get("data", {}).get("kline_dir", "data/kline")
    for code, pos in account.positions().items():
        try:
            df = load_local(code, kline_dir)
            if df is not None and not df.empty:
                prices[code] = float(df["close"].iloc[-1])
        except Exception:
            continue
    snap = account.snapshot(prices)
    total = float(snap.get("total", 0.0))
    snaps = db.list_snapshots(limit=500)
    prev = None
    today = datetime.now().strftime("%Y-%m-%d")
    for s in snaps:
        if s["snap_date"][:10] < today:
            prev = float(s["total"])
            break
    peak_candidates = [float(s["total"]) for s in snaps] + [total]
    peak = max(peak_candidates) if peak_candidates else total
    day_dd = (total / prev - 1.0) if prev and prev > 0 else 0.0
    peak_dd = (total / peak - 1.0) if peak > 0 else 0.0
    triggered = []
    if day_dd <= -day_limit:
        triggered.append(f"当日回撤 {day_dd*100:.2f}% ≤ -{day_limit*100:.0f}%")
    if peak_dd <= -peak_limit:
        triggered.append(f"峰值回撤 {peak_dd*100:.2f}% ≤ -{peak_limit*100:.0f}%")
    if triggered:
        raise_to("PAUSE", "；".join(triggered), "risk_engine")
    return {
        "total": total, "prev_total": prev, "peak": peak,
        "day_drawdown": day_dd, "peak_drawdown": peak_dd,
        "limits": {"day": day_limit, "peak": peak_limit},
        "triggered": triggered, "state": state()["level"],
    }
