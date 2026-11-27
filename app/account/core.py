"""账户模块：持仓/现金/资产快照/流水纠错。

设计：交易流水（trade）是唯一事实源——持仓与现金全部由流水推导。
信号"已跟随"即回执记账；历史流水写错时可修改流水，系统按初始资金
+ 全部流水重新推导现金与持仓，保证账本始终自洽。

流水方向：buy / sell / dividend / adjust。
- 分红（dividend）不是成交：只增加现金并摊薄持仓成本，不改变股数，
  因此不参与持仓净额校验与 T+1 判断。
- 成本校准（adjust）也不是成交：只把累计成本覆盖为 price × 当时股数，
  不动股数、不动现金。用于让券商「摊薄成本」口径与移动加权口径对齐
  （见 app/account/snapshot.py）。
"""
from collections import defaultdict

import pandas as pd

from app import db


def _field(row, key, default=None):
    """安全取列：兼容 sqlite3.Row（缺列抛 IndexError）与 dict。"""
    try:
        v = row[key]
    except (KeyError, IndexError):
        return default
    return default if v is None else v


def _sort_key(r):
    """流水推导顺序：真实建仓日优先，其次成交/录入时间，最后 id。

    `traded_at` 混用了「成交时间」和「录入时间」——导入券商存量持仓时，
    八笔流水的 traded_at 可能是同一秒。此时必须靠 build_date 才能还原先后，
    否则移动加权成本与 FIFO 回合配对都会把顺序搞反。
    """
    return (_field(r, "build_date") or _field(r, "traded_at") or "", _field(r, "id") or 0)


def _derive(rows) -> tuple[dict, float]:
    """由流水行推导 (持仓, 现金)。

    成本口径为**移动加权平均**：买入把成交额与费用计入成本；卖出只按
    「持仓均价 × 卖出股数」等比例冲减成本，**不改变剩余持仓的均价**。
    早期版本用「成本 -= 卖出金额」，部分止盈后均价会被稀释到 0 甚至为负，
    进而污染持仓页浮盈、AI 上下文与网格的止盈/止损判断。

    现金分红（side='dividend'，price=每股派息、shares=享受分红的股数）：
    股数不变、现金增加税后金额，并**等额摊薄持仓成本**。这是券商"摊薄成本"
    口径——除息日股价会等比下调，不摊薄就会凭空显示一笔浮亏，网格的止盈线
    也会被抬高。分红不是卖出，因此不产生持仓变动、不受 T+1 约束。

    注意：移动加权依赖成交先后顺序，这里显式按（真实建仓日 / 成交时间, id）
    升序推导——db.list_trades() 是倒序返回的，直接用会把卖出当成买入之前发生。
    """
    agg: dict[str, dict] = defaultdict(
        lambda: {"shares": 0.0, "cost": 0.0, "fees": 0.0, "dividend": 0.0})
    cash = db.get_initial_cash()
    for t in sorted(rows, key=_sort_key):
        a = agg[t["code"]]
        amt = t["price"] * t["shares"]
        if t["side"] == "buy":
            a["shares"] += t["shares"]
            a["cost"] += amt + t["fee"]
            cash -= amt + t["fee"]
        elif t["side"] == "adjust":
            # 成本校准行：只覆盖累计成本，不动股数、不动现金——它不是一次成交。
            # 券商用的是「摊薄成本」（卖出亏损会抬高剩余持仓成本），本项目用
            # 移动加权，两者口径不同；校准行让两边能在不伪造成交的前提下对齐。
            if a["shares"] > 0:
                a["cost"] = t["price"] * a["shares"]
        elif t["side"] == "dividend":
            net = amt - t["fee"]                       # 股息 - 红利税
            a["dividend"] += net
            a["cost"] = max(0.0, a["cost"] - net)      # 摊薄，最多减到 0
            a["fees"] += t["fee"]
            cash += net
        else:
            # 卖出：先取卖出前的移动均价（含费摊入），再等比例冲减成本
            avg = a["cost"] / a["shares"] if a["shares"] > 0 else t["price"]
            a["shares"] -= t["shares"]
            a["cost"] = max(0.0, a["cost"] - avg * t["shares"])
            a["fees"] += t["fee"]
            cash += amt - t["fee"]
    out = {}
    for code, a in agg.items():
        if a["shares"] > 0:
            out[code] = {"shares": int(a["shares"]),
                         "avg_cost": round(a["cost"] / a["shares"], 4),
                         "dividend": round(a["dividend"], 2)}
    return out, cash


def positions() -> dict[str, dict]:
    """由成交流水推导当前持仓：{code: {shares, avg_cost, dividend}}。

    avg_cost 为摊薄成本（已扣除该标的累计税后分红），dividend 为累计到手分红。
    """
    return _derive(db.list_trades())[0]


def position_of(code: str) -> dict | None:
    return positions().get(code)


def position_start(code: str) -> pd.Timestamp | None:
    """当前这一轮持仓的起点（净持仓由 0 转正的那天），无持仓返回 None。

    "这一轮"很重要：中途清仓再买回来，持有期要从重新建仓算起，否则时间止损
    会把上一轮的持仓天数错算进来。优先取真实建仓日（build_date），
    导入的存量持仓才有正确起点。
    """
    rows = [r for r in db.list_trades() if r["code"] == code]
    shares = 0.0
    start = None
    for r in sorted(rows, key=_sort_key):
        if r["side"] == "buy":
            if shares <= 0:
                start = pd.Timestamp(_field(r, "build_date") or r["traded_at"]).normalize()
            shares += r["shares"]
        elif r["side"] == "sell":
            shares -= r["shares"]
            if shares <= 0:
                shares, start = 0.0, None
    return start if shares > 0 else None


def holding_days(code: str, today=None) -> int | None:
    """当前持仓已持有的自然日数（无持仓返回 None）。"""
    start = position_start(code)
    if start is None:
        return None
    end = pd.Timestamp(today).normalize() if today else pd.Timestamp.now().normalize()
    return max(0, int((end - start).days))


def cash() -> float:
    return db.get_cash()


def follow_signal(sid: int, price: float, shares: int, fee: float = 0.0, note: str = "") -> dict:
    """记账：按信号回填成交流水，重算现金与信号状态。返回摘要。"""
    sig = db.get_signal(sid)
    if sig is None:
        raise ValueError("信号不存在")
    if sig["status"] != "pending":
        raise ValueError(f"信号状态为 {sig['status']}，仅 pending 可记账")

    cash_now = db.get_cash()
    amount = price * shares
    if sig["side"] == "buy":
        if amount + fee > cash_now:
            raise ValueError(f"现金不足：需要 ¥{amount + fee:,.0f}，可用 ¥{cash_now:,.0f}")
    else:
        pos = position_of(sig["code"])
        if pos is None or pos["shares"] < shares:
            raise ValueError(f"持仓不足：{sig['code']} 持仓 {pos['shares'] if pos else 0}，卖 {shares}")

    db.add_trade(sid, sig["code"], sig["side"], price, shares, fee, note=note)
    _, new_cash = _derive(db.list_trades())
    db.set_cash(new_cash)
    db.set_signal_status(sid, "followed")
    return {"code": sig["code"], "side": sig["side"], "shares": shares, "price": price,
            "fee": fee, "amount": round(amount, 2)}


def manual_trade(code: str, side: str, price: float, shares: int,
                 fee: float = 0.0, note: str = "") -> dict:
    """手动记账：不依赖信号直接记一笔成交（吸收自同类平台）。

    适用：手动抄底/止盈等系统信号之外的操作；note 建议注明决策依据，
    便于日后回溯。校验与信号记账同口径：买入需现金覆盖、卖出需持仓足够。
    """
    if not code or not code.strip():
        raise ValueError("代码不能为空")
    if side not in ("buy", "sell"):
        raise ValueError("方向必须是 buy / sell")
    if price <= 0 or shares <= 0:
        raise ValueError("价格与数量必须大于 0")
    if fee < 0:
        raise ValueError("费用不能为负")

    code = code.strip()
    cash_now = db.get_cash()
    amount = price * shares
    if side == "buy" and amount + fee > cash_now:
        raise ValueError(f"现金不足：需要 ¥{amount + fee:,.0f}，可用 ¥{cash_now:,.0f}")
    if side == "sell":
        pos = position_of(code)
        held = pos["shares"] if pos else 0
        if held < shares:
            raise ValueError(f"持仓不足：{code} 持仓 {held}，卖 {shares}")

    db.add_trade(None, code, side, price, shares, fee, note=note or "手动记账")
    _, new_cash = _derive(db.list_trades())
    db.set_cash(new_cash)
    return {"code": code, "side": side, "price": price, "shares": shares,
            "fee": fee, "amount": round(amount, 2), "cash": round(new_cash, 2)}


def add_dividend(code: str, per_share: float, shares: int | None = None,
                 tax: float = 0.0, note: str = "") -> dict:
    """现金分红入账：现金增加（税后），持仓股数不变，成本按到手金额摊薄。

    适用：ETF/股票现金分红到账。红利 ETF、银行股这类高股息标的长期持有，
    不记分红会系统性低估收益（也会让持仓页在除息日凭空出现一笔浮亏）。

    参数：
      per_share  每股派息（元，税前）
      shares     享受分红的股数；缺省取当前持仓。若除息后已减仓，可填
                 股权登记日的持仓（允许大于当前持仓）
      tax        红利税（元），按**到手**金额摊薄成本
    """
    code = (code or "").strip()
    if not code:
        raise ValueError("代码不能为空")
    if per_share <= 0:
        raise ValueError("每股派息必须大于 0")
    if tax < 0:
        raise ValueError("红利税不能为负")

    pos = position_of(code)
    held = pos["shares"] if pos else 0
    if held <= 0:
        raise ValueError(f"{code} 当前无持仓；分红按持仓登记，请先补记买入流水")
    shares = int(shares or held)
    if shares <= 0:
        raise ValueError("分红股数必须大于 0")

    gross = per_share * shares
    if tax > gross:
        raise ValueError(f"红利税 ¥{tax:,.2f} 大于股息 ¥{gross:,.2f}，请检查")

    db.add_trade(None, code, "dividend", per_share, shares, tax,
                 note=note or f"现金分红 每股 {per_share:.4f} × {shares} 股")
    _, new_cash = _derive(db.list_trades())
    db.set_cash(new_cash)
    out = {"code": code, "side": "dividend", "per_share": per_share, "shares": shares,
           "gross": round(gross, 2), "tax": round(tax, 2),
           "net": round(gross - tax, 2), "cash": round(new_cash, 2)}
    if shares > held:
        out["warning"] = (f"分红股数 {shares} 大于当前持仓 {held}，"
                          f"按股权登记日持仓入账（成本最多摊薄到 0）")
    return out


def update_trade(tid: int, price: float, shares: int, fee: float, note: str | None = None) -> dict:
    """修改流水（账本纠错）：更新该行后按全部流水重推现金与持仓。

    校验：价格/数量为正、费用非负；修改后现金与持仓不得为负，否则拒绝。
    """
    t = db.get_trade(tid)
    if t is None:
        raise ValueError("流水不存在")
    if price <= 0 or shares <= 0 or fee < 0:
        raise ValueError("价格与数量必须大于 0，费用不能为负")

    rows = [dict(r) for r in db.list_trades()]
    for r in rows:
        if r["id"] == tid:
            r["price"], r["shares"], r["fee"] = price, shares, fee
            if note is not None:
                r["note"] = note
            break

    pos, new_cash = _derive(rows)
    if new_cash < -1e-6:
        raise ValueError(f"修改后现金为负（¥{new_cash:,.2f}），请检查价格与数量")
    # 逐标的净持仓不得为负（_derive 会丢弃负持仓，需单独检查）；分红不改股数
    net: dict[str, float] = defaultdict(float)
    for r in rows:
        if r["side"] in ("dividend", "adjust"):
            continue
        net[r["code"]] += r["shares"] if r["side"] == "buy" else -r["shares"]
    if any(v < -1e-6 for v in net.values()):
        raise ValueError("修改后持仓为负，请检查数量")

    db.update_trade(tid, price, shares, fee, note)
    db.set_cash(new_cash)
    return {"ok": True, "cash": round(new_cash, 2), "positions": {k: v["shares"] for k, v in pos.items()}}


def snapshot(prices: dict[str, float]) -> dict:
    """生成当日资产快照。prices: {code: 最新收盘价}。返回快照值。"""
    pos = positions()
    market_value = sum(p["shares"] * prices.get(code, 0.0) for code, p in pos.items())
    cash_now = db.get_cash()
    total = cash_now + market_value
    db.save_snapshot(pd.Timestamp.now().strftime("%Y-%m-%d"), round(cash_now, 2),
                     round(market_value, 2), round(total, 2))
    return {"cash": cash_now, "market_value": market_value, "total": total}