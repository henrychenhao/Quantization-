"""组合级退出引擎：不管策略信号，只按持仓风险给出离场提示。

为什么单独做
------------
现有的 9 个策略全是「入场」逻辑，网格的止盈也只服务网格自己的仓位。
一笔持仓建好之后就再没有规则看管它——而实际亏损主要发生在入场之后。
这里把离场当成独立判断：与具体策略无关，只看持仓的盈亏、回撤、时间与趋势。

四类规则（config.yaml 的 exit 段，0 表示关闭）
--------------------------------------------
1. 固定止损   —— 浮亏达到 stop_loss
2. 移动止损   —— 曾浮盈 trail_arm 以上，之后从持仓期最高点回撤 trail_drawdown
3. 时间止损   —— 持有超过 time_stop_days 且收益低于 time_stop_return
4. 趋势/策略  —— 空头排列（价 < MA20 < MA60），或绑定策略当前明确给出 sell

输出只做提示，不下单、不改账本。severity 取命中规则里最重的一条。
"""
import json

import pandas as pd

from app import db
from app.account import core as account
from app.datasource.kline_store import load_local
from app.strategy import registry

DEFAULTS = {
    "stop_loss": 0.10,        # 浮亏 10% 止损
    "trail_drawdown": 0.15,   # 从持仓期最高点回撤 15%
    "trail_arm": 0.05,        # 曾浮盈 5% 以上才启用移动止损
    "time_stop_days": 180,    # 持有 180 天
    "time_stop_return": 0.0,  # 且收益低于 0
    "trend_exit": True,       # 空头排列提示
}

_SEVERITY_RANK = {"danger": 3, "warn": 2, "info": 1}


def rules_of(cfg: dict) -> dict:
    r = dict(DEFAULTS)
    for k, v in (cfg.get("exit") or {}).items():
        if v is not None:
            r[k] = v
    return r


def _strategy_sell(code: str, df: pd.DataFrame, ctx: dict) -> str | None:
    """绑定策略当前是否明确给出卖出信号（返回策略代码）。"""
    row = next((w for w in db.list_watchlist() if w["code"] == code), None)
    if row is None:
        return None
    try:
        strategies = json.loads(row["strategies"] or "[]")
    except json.JSONDecodeError:
        return None
    for sc in strategies:
        try:
            st = registry.get(sc)
            sdf = st.compute(df)
            if st.signal(sdf, len(sdf) - 1, ctx) == "sell":
                return sc
        except Exception:
            continue          # 单个策略算不出来不影响其它判据
    return None


def _trend_bear(df: pd.DataFrame) -> tuple[bool, float, float]:
    """空头排列：收盘 < MA20 且 MA20 < MA60。返回 (是否, ma20, ma60)。"""
    if len(df) < 60:
        return False, 0.0, 0.0
    close = df["close"].astype(float)
    ma20 = float(close.rolling(20).mean().iloc[-1])
    ma60 = float(close.rolling(60).mean().iloc[-1])
    last = float(close.iloc[-1])
    return (last < ma20 < ma60), ma20, ma60


def evaluate_one(code: str, p: dict, df: pd.DataFrame, rules: dict) -> dict | None:
    """评估单个持仓；没有任何规则命中时返回 None。"""
    close = df["close"].astype(float)
    last = float(close.iloc[-1])
    cost = float(p["avg_cost"])
    if cost <= 0 or last <= 0:
        return None
    pnl = last / cost - 1

    start = account.position_start(code)
    seg = df[df.index >= start] if start is not None else df.tail(250)
    peak = float(seg["close"].astype(float).max()) if not seg.empty else last
    drawdown = last / peak - 1 if peak > 0 else 0.0

    hits = []
    stop = float(rules.get("stop_loss") or 0)
    if stop > 0 and pnl <= -stop:
        hits.append({"type": "stop_loss", "severity": "danger",
                     "text": f"浮亏 {pnl:+.1%}，已破 {stop:.0%} 止损线"})
    elif stop > 0 and pnl <= -stop * 0.6:
        hits.append({"type": "near_stop", "severity": "info",
                     "text": f"浮亏 {pnl:+.1%}，接近 {stop:.0%} 止损线"})

    trail = float(rules.get("trail_drawdown") or 0)
    arm = float(rules.get("trail_arm") or 0)
    if trail > 0 and peak >= cost * (1 + arm) and drawdown <= -trail:
        hits.append({"type": "trail", "severity": "warn",
                     "text": f"曾浮盈 {(peak / cost - 1):+.1%}，现从最高点回落 {drawdown:.1%}"})

    days = float(rules.get("time_stop_days") or 0)
    hd = account.holding_days(code) or 0
    min_ret = float(rules.get("time_stop_return") or 0)
    if days > 0 and hd >= days and pnl < min_ret:
        hits.append({"type": "time_stop", "severity": "warn",
                     "text": f"持有 {hd} 天仍未盈利（{pnl:+.1%}）"})

    ctx = {"cash": 0.0, "shares": float(p["shares"]), "avg_cost": cost,
           "last_price": last, "grid_lots": 0, "grid_lot_shares": 0.0}
    sell_by = _strategy_sell(code, df, ctx)
    if sell_by:
        hits.append({"type": "strategy_sell", "severity": "danger",
                     "text": f"绑定策略 {sell_by} 当前给出卖出信号"})
    if rules.get("trend_exit"):
        bear, ma20, ma60 = _trend_bear(df)
        if bear:
            hits.append({"type": "trend", "severity": "warn",
                         "text": f"空头排列：收盘 {last:.2f} < MA20 {ma20:.2f} < MA60 {ma60:.2f}"})

    if not hits:
        return None
    severity = max((h["severity"] for h in hits), key=lambda s: _SEVERITY_RANK[s])
    return {
        "code": code, "name": "",
        "shares": p["shares"], "avg_cost": round(cost, 4), "last": round(last, 4),
        "pnl_pct": round(pnl, 4), "market_value": round(p["shares"] * last, 2),
        "holding_days": hd,
        "start_date": start.strftime("%Y-%m-%d") if start is not None else None,
        "peak": round(peak, 4), "drawdown": round(drawdown, 4),
        "hits": hits, "severity": severity,
    }


def evaluate(cfg: dict) -> dict:
    """评估全部持仓，返回按严重度排序的退出提示。"""
    rules = rules_of(cfg)
    kline_dir = cfg["data"]["kline_dir"]
    items = []
    for code, p in account.positions().items():
        df = load_local(code, kline_dir)
        if df is None or df.empty:
            continue
        item = evaluate_one(code, p, df, rules)
        if item is not None:
            items.append(item)
    items.sort(key=lambda x: (-_SEVERITY_RANK[x["severity"]], x["pnl_pct"]))
    return {
        "as_of": pd.Timestamp.now().strftime("%Y-%m-%d"),
        "rules": rules,
        "n_positions": len(account.positions()),
        "danger": sum(1 for x in items if x["severity"] == "danger"),
        "warn": sum(1 for x in items if x["severity"] == "warn"),
        "info": sum(1 for x in items if x["severity"] == "info"),
        "items": items,
    }
