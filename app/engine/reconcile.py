"""每日对账自动化（批次3）：账本 vs 券商快照，硬差异推送告警。

券商：同花顺 App（天风证券开户）。同花顺没有官方开放接口，半自动系统的安全
做法是由用户导出/填写快照到 data/broker_snapshot.json，系统每日收盘后自动比对；
不猜测、不自动改账本。差异 >1% 视为硬差异，推送告警并要求人工确认。

快照格式：
{"date": "2026-12-02", "cash": 92566.83,
 "positions": [{"code": "601688", "shares": 13000}, ...]}
"""
from __future__ import annotations

import json
import os

from app import db
from app.account import core as account
from app.datasource.kline_store import load_local
from app.notify import wecom


def snapshot_path(cfg: dict | None = None) -> str:
    base = os.path.dirname(db.DB_PATH) or "."
    return os.path.join(base, "broker_snapshot.json")


def compare(broker: dict, cfg: dict | None = None,
            threshold: float = 0.01, push: bool = True) -> dict:
    """比较账本与券商快照；不修改任何账本数据。"""
    cfg = cfg or {}
    pos = account.positions()
    ledger_cash = db.get_cash()
    bpos = {str(x.get("code", "")).strip(): int(x.get("shares", 0) or 0)
            for x in (broker.get("positions") or []) if isinstance(x, dict)}
    prices = {}
    kline_dir = cfg.get("data", {}).get("kline_dir", "data/kline")
    for code in set(pos) | set(bpos):
        try:
            df = load_local(code, kline_dir)
            if df is not None and not df.empty:
                prices[code] = float(df["close"].iloc[-1])
        except Exception:
            continue
    rows = []
    for code in sorted(set(pos) | set(bpos)):
        lshares = int(pos.get(code, {}).get("shares", 0))
        bshares = bpos.get(code, 0)
        px = prices.get(code, 0.0)
        rows.append({
            "code": code, "ledger_shares": lshares, "broker_shares": bshares,
            "share_diff": bshares - lshares, "price": px,
            "value_diff": round((bshares - lshares) * px, 2),
        })
    ledger_total = ledger_cash + sum(r["ledger_shares"] * r["price"] for r in rows)
    broker_total = float(broker.get("cash", 0.0) or 0.0) + \
        sum(r["broker_shares"] * r["price"] for r in rows)
    cash_diff = float(broker.get("cash", 0.0) or 0.0) - ledger_cash
    denom = max(abs(ledger_total), abs(broker_total), 1.0)
    diff_pct = abs(broker_total - ledger_total) / denom
    hard = diff_pct > threshold
    report = {
        "date": broker.get("date", ""),
        "ledger_cash": round(ledger_cash, 2),
        "broker_cash": round(float(broker.get("cash", 0.0) or 0.0), 2),
        "cash_diff": round(cash_diff, 2),
        "ledger_total": round(ledger_total, 2),
        "broker_total": round(broker_total, 2),
        "diff_pct": round(diff_pct, 4),
        "hard_diff": hard,
        "rows": rows,
        "note": "对账以券商为准；系统不自动改账，差异需人工核对后确认",
    }
    if hard and push:
        try:
            wecom.push("账本对账告警",
                       f"账本与券商差异 {diff_pct*100:.2f}% "
                       f"(账本 {ledger_total:,.0f} / 券商 {broker_total:,.0f})，"
                       "请核对后手动校准", "wecom")
        except Exception:
            pass
    return report


def daily_reconcile(cfg: dict | None = None, push: bool = True) -> dict:
    """每日收盘对账入口；快照缺失时返回 pending，不打扰用户。"""
    cfg = cfg or {}
    path = snapshot_path(cfg)
    try:
        with open(path, encoding="utf-8") as f:
            broker = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"status": "pending", "path": path,
                "note": "未找到券商快照，请导出同花顺持仓后写入该文件"}
    return {"status": "done", **compare(broker, cfg, push=push)}
