"""账本体检：识别补录流水、回溯真实建仓日、报告数据质量缺陷。

为什么需要这个模块
------------------
把券商的历史持仓一次性导入时，`traded_at` 记的是**录入时间**（常见表现：
八笔流水落在同一秒），真实成交日可能早于它几个月甚至两年。这会让：

- 持有天数、时间止损、年化收益全部失真；
- FIFO 回合收益率算的是「从录入日到卖出」，而不是真实持有期；
- 「策略当时发出什么信号、我在什么位置买入」无法还原，归因失效。

两条独立判据（互相印证，不依赖外部数据）
--------------------------------------
1. **同秒批量写入**：同一天同一秒出现 ≥3 笔流水，基本只可能是补录。
2. **成交价 vs 当日收盘**：真实成交贴近当日行情（日内波动 + 滑点，通常 <5%）；
   偏离 8% 以上几乎一定是补录。再在历史 K 线里找收盘价最接近成交价的那天，
   就是真实建仓日的最佳估计——成本价往往正好等于那天的收盘。

输出只做「提示 + 建议值」，落库要用户确认：算法可能把除权导致的价差
误判为补录，交给人判断比自动改账本安全。
"""
from collections import Counter

import pandas as pd

from app import db
from app.datasource.kline_store import load_local
from .core import _sort_key

DEVIATION_WARN = 0.08     # 成交价偏离当日收盘超过该比例 → 可疑
MATCH_TOL = 0.015         # 历史收盘与成交价相差 <1.5% → 认为是同一笔成交
BATCH_MIN = 3             # 同一天同一秒 ≥3 笔 → 判定为批量导入
LOOKBACK_DAYS = 3 * 365   # 回溯窗口：3 年（覆盖大多数中长期持仓）


def _bar_on_or_before(df: pd.DataFrame, day: str) -> tuple[pd.Timestamp | None, float]:
    """成交日（含）之前最近一根 K 线的日期与收盘价。"""
    hist = df[df.index <= pd.Timestamp(day)]
    if hist.empty:
        return None, 0.0
    return hist.index[-1], float(hist["close"].iloc[-1])


def _infer_build_dates(df: pd.DataFrame, price: float, day: str,
                       tol: float = MATCH_TOL, limit: int = 4,
                       last_price: float = 0.0) -> list[dict]:
    """在成交日之前的历史里，找收盘价接近成交价的那些天（偏差小的在前）。

    同一价格在历史上会被反复触及（涨上去又跌回来），所以通常有多个候选。
    这里不做「选一个」的决定——算法无法区分「2024-01 买的」和「2026-06 买的
    但价格恰好回到原点」，硬猜出来的日期会污染持有期、时间止损和归因。
    候选里带 `ret_since`（建仓至今收益），帮用户凭记忆认领。
    """
    end = pd.Timestamp(day)
    hist = df[(df.index <= end) & (df.index >= end - pd.Timedelta(days=LOOKBACK_DAYS))]
    if hist.empty or price <= 0:
        return []
    diff = ((hist["close"].astype(float) - price).abs() / price).sort_values()
    hits = diff[diff <= tol]
    out = []
    for i in hits.index[:limit]:
        close = float(hist.loc[i, "close"])
        out.append({
            "date": i.strftime("%Y-%m-%d"),
            "close": round(close, 4),
            "deviation": round(float(diff.loc[i]), 4),
            "ret_since": round(last_price / close - 1, 4) if last_price and close else None,
        })
    return out


def _batch_timestamps(rows) -> set[str]:
    """同一天同一秒出现 ≥BATCH_MIN 笔的 traded_at（批量导入的指纹）。"""
    cnt = Counter((r["traded_at"] or "")[:19] for r in rows if r["traded_at"])
    return {ts for ts, n in cnt.items() if n >= BATCH_MIN}


def audit(cfg: dict, deviation_warn: float = DEVIATION_WARN,
          match_tol: float = MATCH_TOL) -> dict:
    """体检全部流水与持仓，返回问题清单 + 建议建仓日 + 持仓摘要。

    只读，不修改任何数据；落库走 apply_inferred() / set_build_date()。
    """
    kline_dir = cfg["data"]["kline_dir"]
    rows = sorted((dict(r) for r in db.list_trades()), key=_sort_key)
    batch_ts = _batch_timestamps(rows)

    items, n_zero_fee, n_no_data = [], 0, 0
    for r in rows:
        side = r["side"]
        if side not in ("buy", "sell"):
            continue
        if (r.get("origin") or "") == "snapshot":
            # 快照校准生成的买卖是按持仓反推的，成交价本身就是估算值，
            # 没有「真实成交日」可回溯，也不该计入零费用统计——那是设计使然，
            # 不是漏记。把它们列进体检只会制造噪音，掩盖真正需要核对的历史流水。
            continue
        if (r.get("origin") or "") == "snapshot":
            # 快照校准生成的买卖是按持仓反推的，成交价本身就是估算值，
            # 没有「真实成交日」可回溯，也不该计入零费用统计——那是设计使然，
            # 不是漏记。把它们列进体检只会制造噪音，掩盖真正需要核对的历史流水。
            continue
        code, price = r["code"], float(r["price"])
        day = (r["traded_at"] or "")[:10]
        item = {
            "trade_id": r["id"], "code": code, "side": side, "price": price,
            "shares": r["shares"], "fee": float(r["fee"] or 0),
            "traded_at": r["traded_at"], "note": r["note"] or "",
            "origin": r.get("origin") or "manual",
            "build_date": r.get("build_date"),
            "build_date_src": r.get("build_date_src"),
            "batch_import": (r["traded_at"] or "")[:19] in batch_ts,
        }
        if r["fee"] == 0:
            n_zero_fee += 1
            item["zero_fee"] = True

        df = load_local(code, kline_dir)
        if df is None or df.empty or day not in (r["traded_at"] or ""):
            n_no_data += 1
            item.update(status="no_data", note_hint="本地无 K 线，无法校验成交价")
            items.append(item)
            continue

        bar_date, bar_close = _bar_on_or_before(df, day)
        if bar_date is None or bar_close <= 0:
            n_no_data += 1
            item.update(status="no_data", note_hint="成交日之前无 K 线")
            items.append(item)
            continue

        dev = price / bar_close - 1
        item.update(bar_date=bar_date.strftime("%Y-%m-%d"), bar_close=round(bar_close, 4),
                    deviation=round(dev, 4))
        # 已确认过建仓日的流水不再参与判定，页面只展示"已确认"（仍可改）
        if r.get("build_date"):
            src = {"user": "用户确认", "statement": "交割单",
                   "inferred": "算法推测"}.get(r.get("build_date_src"), "算法推测")
            item.update(status="resolved",
                        note_hint=f"已确认建仓日 {r['build_date']}（{src}）")
            items.append(item)
            continue
        # 批量导入的流水，即使价格看起来"合理"，traded_at 也不是真实成交日：
        # 成本价可能只是恰好等于几个月前的收盘（跌回原点），此时无法从价格
        # 区分「今天真的买了」和「更早买入后跌回来」。宁可标为未知，也不猜。
        is_import = item["batch_import"] or item["origin"] == "import"

        if abs(dev) <= deviation_warn and not is_import:
            item["status"] = "ok"
        elif side == "sell":
            # 卖出价偏离当日收盘：可能记错价，也可能停牌/大宗，不做建仓日推断
            item.update(status="suspicious", note_hint="卖出价与当日收盘偏离较大，建议核对")
        else:
            last_px = float(df["close"].iloc[-1])
            cands = _infer_build_dates(df, price, day, match_tol, last_price=last_px)
            if cands:
                item["candidate_dates"] = cands
                item["candidate_date"] = cands[0]["date"]
                item["candidate_close"] = cands[0]["close"]
                item["candidate_deviation"] = cands[0]["deviation"]
            if cands and abs(dev) > deviation_warn:
                if len(cands) == 1:
                    # 三年里只有这一天价格吻合 → 基本可以确定
                    item.update(status="inferred", confidence="high",
                                note_hint="价格偏离显著，且三年内只有这一天收盘价吻合")
                else:
                    # 多个日期都吻合：不猜，让用户按记忆认领
                    item.update(status="ambiguous", confidence="medium",
                                note_hint=f"价格偏离显著，但有 {len(cands)} 个交易日的收盘价都吻合，"
                                          f"请按建仓时的盈亏记忆认领")
            elif is_import:
                # 导入流水但价格无区分度（或找不到匹配）：时间未知，交给人认领
                item.update(status="unknown", confidence="low",
                            note_hint="导入的存量持仓，录入时间不是真实成交日；建议手动填写建仓日")
                if cands:
                    item["note_hint"] = ("导入的存量持仓；历史价格有参考日，但可能有多个日期"
                                         "触及同一价格，请自行认领")
            else:
                item.update(status="suspicious",
                            note_hint="成交价与当日收盘偏离较大，且找不到匹配的历史交易日（可能录错价或除权未同步）")
        items.append(item)

    # 持仓摘要：成本、现价、浮亏、真实持有天数
    from .core import holding_days, position_start, positions
    pos_out = []
    for code, p in positions().items():
        df = load_local(code, kline_dir)
        last = float(df["close"].iloc[-1]) if df is not None and not df.empty else 0.0
        start = position_start(code)
        pos_out.append({
            "code": code, "shares": p["shares"], "avg_cost": p["avg_cost"],
            "last": round(last, 4), "dividend": p.get("dividend", 0.0),
            "market_value": round(p["shares"] * last, 2),
            "pnl_pct": round(last / p["avg_cost"] - 1, 4) if p["avg_cost"] > 0 else None,
            "start_date": start.strftime("%Y-%m-%d") if start is not None else None,
            "holding_days": holding_days(code),
        })
    pos_out.sort(key=lambda x: -x["market_value"])

    status_cnt = Counter(it["status"] for it in items)
    cash_now = db.get_cash()
    return {
        "items": items,
        "positions": pos_out,
        "summary": {
            "n_trades": len(items),
            "ok": status_cnt.get("ok", 0),
            "resolved": status_cnt.get("resolved", 0),
            "inferred": status_cnt.get("inferred", 0),
            "ambiguous": status_cnt.get("ambiguous", 0),
            "unknown": status_cnt.get("unknown", 0),
            "suspicious": status_cnt.get("suspicious", 0),
            "no_data": status_cnt.get("no_data", 0),
            "zero_fee": n_zero_fee,
            "batch_import_ts": sorted(batch_ts),
            "cash": round(cash_now, 2),
            "cash_negative": cash_now < 0,
        },
    }


def apply_inferred(cfg: dict, trade_ids: list[int] | None = None) -> dict:
    """把体检给出的推测建仓日落库（src='inferred'）。

    - 不传 trade_ids：只应用「唯一匹配」的（status=inferred）——三年内只有那一天
      收盘价吻合，才敢自动填。有多候选的一律不动，等用户认领。
    - 传 trade_ids：可显式采纳任意候选（多候选也可，由用户选定具体日期后
      走 set_build_date 更直接）。
    已有 build_date 的跳过，不覆盖用户确认过的值。
    """
    result = audit(cfg)
    applied = []
    for it in result["items"]:
        if it.get("build_date") or not it.get("candidate_date"):
            continue
        if trade_ids:
            if it["trade_id"] not in trade_ids:
                continue
        elif it["status"] != "inferred":
            continue
        db.set_trade_build_date(it["trade_id"], it["candidate_date"], "inferred")
        applied.append({"trade_id": it["trade_id"], "code": it["code"],
                        "build_date": it["candidate_date"],
                        "confidence": it.get("confidence", "high")})
    return {"applied": applied, "audit": audit(cfg)}


def set_build_date(tid: int, build_date: str | None) -> dict:
    """手工指定/清除某笔流水的真实建仓日（用户确认，src='user'）。"""
    t = db.get_trade(tid)
    if t is None:
        raise ValueError("流水不存在")
    if build_date:
        try:
            d = pd.Timestamp(build_date).normalize()
        except (ValueError, TypeError):
            raise ValueError("建仓日格式应为 YYYY-MM-DD")
        if d > pd.Timestamp.now().normalize():
            raise ValueError("建仓日不能晚于今天")
        if (t["traded_at"] or "")[:10] and d > pd.Timestamp(t["traded_at"][:10]):
            raise ValueError("建仓日不能晚于该流水的录入时间")
        db.set_trade_build_date(tid, d.strftime("%Y-%m-%d"), "user")
        return {"ok": True, "trade_id": tid, "build_date": d.strftime("%Y-%m-%d")}
    db.set_trade_build_date(tid, None)
    return {"ok": True, "trade_id": tid, "build_date": None}
