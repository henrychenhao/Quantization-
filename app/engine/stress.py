"""持仓压力镜像（批次3）：以当前持仓为起点，实时估算极端场景账面损失。

注意这是账面压力测试，不是预测：假设所有持仓同向冲击、流动性与涨跌停均忽略。
用途是回答「如果明天再跌 10%，我的组合会变成什么样」，而不是给出操作建议。
"""
from __future__ import annotations

from app import db
from app.account import core as account
from app.datasource.kline_store import load_local


def _prices_and_vol(cfg: dict, codes: list[str]) -> tuple[dict, dict]:
    kline_dir = cfg.get("data", {}).get("kline_dir", "data/kline")
    prices, vols = {}, {}
    for code in codes:
        try:
            df = load_local(code, kline_dir)
            if df is None or df.empty:
                continue
            prices[code] = float(df["close"].iloc[-1])
            rets = df["close"].pct_change().dropna().tail(20)
            if len(rets) >= 5:
                vols[code] = float(rets.std())
        except Exception:
            continue
    return prices, vols


def stress(cfg: dict, shocks: tuple[float, ...] = (-0.05, -0.10, -0.20)) -> dict:
    pos = account.positions()
    prices, vols = _prices_and_vol(cfg, list(pos))
    cash = db.get_cash()
    exposures = []
    for code, p in pos.items():
        px = prices.get(code, 0.0)
        exposures.append({
            "code": code, "shares": int(p["shares"]), "price": px,
            "market_value": round(p["shares"] * px, 2),
            "daily_vol": vols.get(code),
        })
    market_value = sum(e["market_value"] for e in exposures)
    total = cash + market_value
    scenarios = []
    for s in shocks:
        loss = market_value * s
        scenarios.append({
            "name": f"持仓整体 {s*100:+.0f}%",
            "shock": s,
            "loss": round(loss, 2),
            "total_after": round(total + loss, 2),
            "pct_of_total": round(loss / total, 4) if total else 0.0,
        })
    # 波动翻倍：近 20 日波动 ×2 的单日 95% 正态 VaR 近似
    if exposures and vols:
        weighted_vol = sum(e["market_value"] * (vols.get(e["code"]) or 0.0)
                           for e in exposures) / market_value if market_value else 0.0
        var_loss = -1.645 * weighted_vol * 2.0 * market_value
        scenarios.append({
            "name": "波动率翻倍 · 单日95%VaR",
            "shock": None,
            "loss": round(var_loss, 2),
            "total_after": round(total + var_loss, 2),
            "pct_of_total": round(var_loss / total, 4) if total else 0.0,
        })
    return {
        "cash": round(cash, 2),
        "market_value": round(market_value, 2),
        "total": round(total, 2),
        "position_ratio": round(market_value / total, 4) if total else 0.0,
        "exposures": exposures,
        "scenarios": scenarios,
        "note": "账面压力测试，忽略涨跌停与流动性；不代表预测或操作建议",
    }
