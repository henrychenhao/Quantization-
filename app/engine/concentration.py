"""组合结构检查：单标的 / 行业占比与持仓相关性。

每个持仓单独看都「合理」，合起来可能只是同一笔赌注。这个模块回答三件事：

1. 单标的占比——某只票占了总资产多少（阈值复用 risk.max_single_ratio 的语义）
2. 行业占比——watchlist.industry 聚合，避免「五只票四个行业其实都是 AI 算力」
3. 两两相关性——60 日收益率相关系数。两只高相关的票同时持有，风险上等于
   把同一笔仓位买了两遍，分散是假的

输出只做提示；真正的拦截在信号引擎的闸门 5（risk.max_single_ratio）。
"""
import pandas as pd

from app import db
from app.account import core as account
from app.datasource.kline_store import load_local

DEFAULTS = {
    "max_single_ratio": 0.25,
    "max_industry_ratio": 0.40,
    "corr_threshold": 0.75,
    "corr_window": 60,
    "min_cash_ratio": 0.05,
}


def limits_of(cfg: dict) -> dict:
    out = dict(DEFAULTS)
    for k, v in (cfg.get("concentration") or {}).items():
        if v is not None:
            out[k] = v
    return out


def _names() -> dict[str, str]:
    return {w["code"]: (w["name"] or w["code"]) for w in db.list_watchlist()}


def _industries() -> dict[str, str]:
    return {w["code"]: (w["industry"] or "") for w in db.list_watchlist()}


def evaluate(cfg: dict, prices: dict[str, float] | None = None) -> dict:
    """组合结构快照。prices 可传实时价（页面），缺省用本地最新收盘。"""
    limits = limits_of(cfg)
    kl = cfg["data"]["kline_dir"]
    pos = account.positions()
    names, inds = _names(), _industries()
    prices = prices or {}

    px, last_close = {}, {}
    for code in pos:
        df = load_local(code, kl)
        if df is not None and not df.empty:
            last_close[code] = float(df["close"].iloc[-1])
        live = prices.get(code)
        px[code] = float(live) if live and live > 0 else last_close.get(code, 0.0)

    holdings = []
    for code, p in pos.items():
        mv = p["shares"] * px.get(code, 0.0)
        holdings.append({"code": code, "name": names.get(code, code),
                         "industry": inds.get(code, "") or "未分类",
                         "shares": p["shares"], "price": round(px.get(code, 0.0), 4),
                         "market_value": round(mv, 2)})
    market_value = sum(h["market_value"] for h in holdings)
    cash = account.cash()
    total = market_value + cash
    for h in holdings:
        h["ratio"] = round(h["market_value"] / total, 4) if total else 0.0
    holdings.sort(key=lambda x: -x["market_value"])

    by_industry: dict[str, dict] = {}
    for h in holdings:
        g = by_industry.setdefault(h["industry"], {"industry": h["industry"],
                                                   "market_value": 0.0, "codes": []})
        g["market_value"] += h["market_value"]
        g["codes"].append(h["code"])
    industries = []
    for g in by_industry.values():
        g["ratio"] = round(g["market_value"] / total, 4) if total else 0.0
        g["market_value"] = round(g["market_value"], 2)
        industries.append(g)
    industries.sort(key=lambda x: -x["market_value"])

    # 相关性：60 日收益率，缺失日对齐后算
    window = int(limits.get("corr_window") or 60)
    rets = {}
    for code in pos:
        df = load_local(code, kl)
        if df is None or len(df) < window + 1:
            continue
        rets[code] = df["close"].astype(float).pct_change().iloc[-window:]
    pairs, corr_note = [], ""
    if len(rets) >= 2:
        mat = pd.DataFrame(rets).dropna()
        if len(mat) >= 20 and mat.shape[1] >= 2:
            corr = mat.corr()
            codes = list(corr.columns)
            for i, a in enumerate(codes):
                for b in codes[i + 1:]:
                    c = float(corr.loc[a, b])
                    if c >= limits["corr_threshold"]:
                        pairs.append({"a": a, "b": b,
                                      "a_name": names.get(a, a), "b_name": names.get(b, b),
                                      "corr": round(c, 3)})
            pairs.sort(key=lambda x: -x["corr"])
        else:
            corr_note = "可用重叠交易日不足 20 天，相关性未计算"
    else:
        corr_note = "持仓少于 2 只或 K 线不足，相关性未计算"

    alerts = []
    for h in holdings:
        if limits["max_single_ratio"] and h["ratio"] > limits["max_single_ratio"]:
            alerts.append({"level": "warn", "kind": "single",
                           "text": f"{h['code']} {h['name']} 占总资产 {h['ratio']:.1%}，"
                                   f"超单标的上限 {limits['max_single_ratio']:.0%}"})
    for g in industries:
        if limits["max_industry_ratio"] and g["ratio"] > limits["max_industry_ratio"]:
            alerts.append({"level": "warn", "kind": "industry",
                           "text": f"行业「{g['industry']}」占 {g['ratio']:.1%}"
                                   f"（{'、'.join(g['codes'])}），超上限 {limits['max_industry_ratio']:.0%}"})
    for pr in pairs:
        alerts.append({"level": "info", "kind": "corr",
                       "text": f"{pr['a']} 与 {pr['b']} 近 {window} 日相关性 {pr['corr']:.2f}，"
                               f"同时持有等于同一笔仓位"})
    cash_ratio = cash / total if total else 0.0
    if total and limits.get("min_cash_ratio") and cash_ratio < limits["min_cash_ratio"]:
        alerts.append({"level": "info", "kind": "cash",
                       "text": f"现金仅占 {cash_ratio:.1%}，低于预留 {limits['min_cash_ratio']:.0%}，"
                               f"无补仓余地"})

    return {
        "total": round(total, 2), "cash": round(cash, 2),
        "market_value": round(market_value, 2), "cash_ratio": round(cash_ratio, 4),
        "holdings": holdings, "industries": industries, "pairs": pairs,
        "corr_note": corr_note, "alerts": alerts, "limits": limits,
        "n_positions": len(holdings),
    }
