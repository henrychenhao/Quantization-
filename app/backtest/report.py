"""绩效计算：从回测结果提炼绩效指标，并输出终端报告。

统计口径（比收益率本身更容易出错，务必看清）：
- **回合 = 成交配对**：买入建立持仓批次（成本含买入费用），卖出按 FIFO 消耗批次
  （净额已扣卖出费用），每配成一批算一个回合。回测引擎的成交是
  (date, side, price, shares, fee)，费用因此真正进了盈亏，而不是只比买卖价。
- 网格这类多档策略：5 档买入 + 1 次清仓 = 5 个回合（按档计），不会像早期实现
  那样被"最后一笔买入价"覆盖成一个回合、把盈亏算成单档的。
- 期末仍未平仓的批次记为 open_lots，不计入胜率（未实现盈亏不进统计）。

指标：总收益 / 年化 / 超额(对买入持有) / 最大回撤 / 夏普 / 回合胜率 /
盈亏比 / 期望 / 交易笔数 / 期末资产 / 最大连亏，以及样本内外分段。
"""
import math

import pandas as pd


def _split(t) -> tuple:
    """兼容 4 元组（无费用）与 5 元组（含费用）的成交流水。"""
    day, side, price, shares = t[0], t[1], t[2], t[3]
    fee = t[4] if len(t) > 4 else 0.0
    return day, side, float(price), float(shares), float(fee)


def match_rounds(trades: list) -> tuple[list[dict], list[dict]]:
    """把成交流水按 FIFO 配对成已平仓回合，返回 (rounds, open_lots)。

    每个回合：{entry_date, exit_date, shares, pnl, ret}
    - pnl 为含费金额（买入成本含佣金，卖出净额已扣佣金与印花税）
    - ret 为该批次的收益率（含费），用于胜率与盈亏比
    """
    open_lots: list[dict] = []
    rounds: list[dict] = []
    for t in trades:
        day, side, price, shares, fee = _split(t)
        if shares <= 0:
            continue
        if side == "buy":
            open_lots.append({"date": day, "shares": shares,
                              "unit_cost": (price * shares + fee) / shares})
            continue
        unit_net = (price * shares - fee) / shares
        remain = shares
        while remain > 1e-9 and open_lots:
            lot = open_lots[0]
            q = min(remain, lot["shares"])
            cost = lot["unit_cost"] * q
            pnl = unit_net * q - cost
            rounds.append({
                "entry_date": lot["date"], "exit_date": day, "shares": q,
                "pnl": pnl,
                "ret": (unit_net / lot["unit_cost"] - 1.0) if lot["unit_cost"] > 0 else 0.0,
            })
            lot["shares"] -= q
            remain -= q
            if lot["shares"] <= 1e-9:
                open_lots.pop(0)
    return rounds, open_lots


def _round_stats(rounds: list[dict]) -> dict:
    """回合级统计：胜率 / 盈亏比 / 期望 / 最大连亏（rounds 按成交先后排列）。"""
    n = len(rounds)
    if n == 0:
        return {"rounds": 0, "win_rate": 0.0, "profit_factor": None,
                "avg_win": 0.0, "avg_loss": 0.0, "expectancy": 0.0,
                "expectancy_ret": 0.0, "realized_pnl": 0.0, "max_consec_loss": 0}
    wins = [r for r in rounds if r["pnl"] > 0]
    losses = [r for r in rounds if r["pnl"] <= 0]
    gross_win = sum(r["pnl"] for r in wins)
    gross_loss = sum(r["pnl"] for r in losses)          # ≤ 0
    consec = worst = 0
    for r in rounds:
        consec = consec + 1 if r["pnl"] <= 0 else 0
        worst = max(worst, consec)
    return {
        "rounds": n,
        "win_rate": len(wins) / n,
        "profit_factor": (gross_win / abs(gross_loss)) if gross_loss < 0 else None,
        "avg_win": (sum(r["ret"] for r in wins) / len(wins)) if wins else 0.0,
        "avg_loss": (sum(r["ret"] for r in losses) / len(losses)) if losses else 0.0,
        "expectancy": sum(r["pnl"] for r in rounds) / n,
        "expectancy_ret": sum(r["ret"] for r in rounds) / n,
        "realized_pnl": sum(r["pnl"] for r in rounds),
        "max_consec_loss": worst,
    }


def _segment_stats(eq: pd.Series, bm: pd.Series, trades: list, base: float) -> dict:
    """单段绩效：eq 为段内净值，base 为段初资产基准（算收益用）。"""
    final = float(eq.iloc[-1])
    total = final / base - 1.0
    n = len(eq)
    annual = (1.0 + total) ** (252.0 / n) - 1.0 if n > 0 and total > -1 else 0.0
    peak = eq.cummax()
    mdd = float(((eq - peak) / peak).min())
    rets = eq.pct_change().dropna()
    std = float(rets.std())
    sharpe = float(rets.mean()) / std * math.sqrt(252.0) if std > 0 else 0.0
    rounds, _open = match_rounds(trades)
    out = {
        "total_return": total,
        "annual_return": annual,
        "max_drawdown": mdd,
        "sharpe": sharpe,
        "n_trades": len(trades),
        "benchmark_total": float(bm.iloc[-1]) / float(bm.iloc[0]) - 1.0,
        "excess_return": total - (float(bm.iloc[-1]) / float(bm.iloc[0]) - 1.0),
    }
    out.update(_round_stats(rounds))
    return out


def walk_forward(res, capital: float, oos_ratio: float = 0.3) -> dict | None:
    """样本内/样本外切分绩效（粗检过拟合）。

    把回测区间按时间切分：前 70% 为样本内（策略"见过"的行情），后 30% 为
    样本外。若样本外收益/夏普显著劣化，警惕过拟合。
    注意这只是**单次留出（holdout）**，不是滚动重训的 walk-forward：
    参数仍是在全历史上选出来的，所以样本外结果偏乐观。
    数据不足（<20 交易日）时返回 None。
    """
    eq, bm = res.equity, res.benchmark_equity
    n = len(eq)
    if n < 20 or not (0.0 < oos_ratio < 1.0):
        return None
    cut = int(n * (1.0 - oos_ratio))
    if cut < 10 or n - cut < 5:
        return None
    cut_date = eq.index[cut - 1]
    in_eq, in_bm = eq.iloc[:cut], bm.iloc[:cut]
    # 样本外段含切点当日，保证区间连续、段初资产与样本内期末一致
    oos_eq, oos_bm = eq.iloc[cut - 1:], bm.iloc[cut - 1:]
    in_trades = [t for t in res.trades if t[0] <= cut_date]
    oos_trades = [t for t in res.trades if t[0] > cut_date]
    ins = _segment_stats(in_eq, in_bm, in_trades, capital)
    oos = _segment_stats(oos_eq, oos_bm, oos_trades, float(in_eq.iloc[-1]))
    return {
        "ratio": oos_ratio,
        "cut_date": cut_date.strftime("%Y-%m-%d"),
        "in_days": cut,
        "oos_days": n - cut + 1,
        "in_sample": ins,
        "out_sample": oos,
        "return_decay": ins["total_return"] - oos["total_return"],
    }


def grade_backtest(m: dict) -> dict:
    """回测结果评级（规则透明，吸收自同类平台）。

    推荐区  收益≥15% 且 夏普≥0.5 且 交易≥5 笔 且 回撤≤35%
    可用    收益≥3%，但未全部满足推荐条件（附缺口原因）
    一般    仅微利（0 ≤ 收益 < 3%）
    慎用    交易不足 3 笔——样本太少，收益率容易被单笔运气放大
    不推荐  亏损
    """
    total = m["total_return"]
    sharpe = m["sharpe"]
    trades = m["n_trades"]
    mdd = abs(m["max_drawdown"])          # max_drawdown 为负值

    if total < 0:
        return {"grade": "不推荐", "reasons": ["亏损"]}
    if trades < 3:
        return {"grade": "慎用", "reasons": [f"仅 {trades} 笔交易，收益不可信"]}
    gaps = []
    if total < 0.15:
        gaps.append("收益未达15%")
    if sharpe < 0.5:
        gaps.append("夏普低于0.5")
    if trades < 5:
        gaps.append("交易少于5笔")
    if mdd > 0.35:
        gaps.append("回撤大")
    if not gaps:
        return {"grade": "推荐", "reasons": []}
    if total >= 0.03:
        return {"grade": "可用", "reasons": gaps}
    return {"grade": "一般", "reasons": ["仅微利"] + gaps}


def compute_metrics(res, capital: float) -> dict:
    eq = res.equity
    bm = res.benchmark_equity

    final_asset = float(eq.iloc[-1])
    total_return = final_asset / capital - 1.0

    n_days = len(eq)
    annual_return = (1.0 + total_return) ** (252.0 / n_days) - 1.0 if n_days > 0 else 0.0

    benchmark_total = float(bm.iloc[-1]) / capital - 1.0
    excess_return = total_return - benchmark_total

    # 最大回撤
    peak = eq.cummax()
    dd = (eq - peak) / peak
    max_drawdown = float(dd.min())

    # 夏普（日收益年化，无风险利率按 0 处理）
    rets = eq.pct_change().dropna()
    std = float(rets.std())
    sharpe = float(rets.mean()) / std * math.sqrt(252.0) if std > 0 else 0.0

    # 回合统计：FIFO 配对 + 含费盈亏（早期版本只比买卖价，忽略费用与多档加仓）
    rounds, open_lots = match_rounds(res.trades)
    stats = _round_stats(rounds)
    blocked = getattr(res, "blocked", None) or {}

    return {
        "total_return": total_return,
        "annual_return": annual_return,
        "benchmark_total": benchmark_total,
        "excess_return": excess_return,
        "max_drawdown": max_drawdown,
        "sharpe": sharpe,
        "win_rate": stats["win_rate"],
        "profit_factor": stats["profit_factor"],
        "avg_win": stats["avg_win"],
        "avg_loss": stats["avg_loss"],
        "expectancy": stats["expectancy"],
        "expectancy_ret": stats["expectancy_ret"],
        "realized_pnl": stats["realized_pnl"],
        "max_consec_loss": stats["max_consec_loss"],
        "open_lots": len(open_lots),
        "n_trades": len(res.trades),
        "rounds": stats["rounds"],
        "final_asset": final_asset,
        "blocked": dict(blocked),
        "blocked_total": sum(blocked.values()),
        "start": res.start,
        "end": res.end,
        "grade": grade_backtest({"total_return": total_return, "sharpe": sharpe,
                                 "n_trades": len(res.trades),
                                 "max_drawdown": max_drawdown}),
        "walk_forward": walk_forward(res, capital),
    }


def _pct(x: float) -> str:
    return f"{x * 100:+.2f}%"


def print_report(res, capital: float) -> None:
    m = compute_metrics(res, capital)
    pf = "—" if m["profit_factor"] is None else f"{m['profit_factor']:.2f}"
    print("=" * 58)
    print(f"回测标的    : {res.code}   策略: {res.strategy}")
    print(f"回测区间    : {m['start'].date()} ~ {m['end'].date()}   {len(res.equity)} 个交易日")
    print(f"初始资金    : ¥{capital:,.0f}")
    print("-" * 58)
    print(f"总收益      : {_pct(m['total_return'])}")
    print(f"年化收益    : {_pct(m['annual_return'])}")
    print(f"基准(买入持有): {_pct(m['benchmark_total'])}   超额: {_pct(m['excess_return'])}")
    print(f"最大回撤    : {_pct(m['max_drawdown'])}")
    print(f"夏普比率    : {m['sharpe']:.2f}")
    print(f"胜率        : {m['win_rate']*100:.0f}% ({m['rounds']} 回合，含费)")
    print(f"盈亏比      : {pf}   期望/回合: {_pct(m['expectancy_ret'])}")
    print(f"平均盈/亏   : {_pct(m['avg_win'])} / {_pct(m['avg_loss'])}"
          f"   最大连亏: {m['max_consec_loss']}")
    print(f"已实现盈亏  : ¥{m['realized_pnl']:,.0f}"
          + (f"   未平仓批次: {m['open_lots']}" if m["open_lots"] else ""))
    print(f"交易笔数    : {m['n_trades']}")
    if m["blocked_total"]:
        b = m["blocked"]
        print(f"涨跌停拦截  : 涨停买不进 {b.get('limit_up', 0)} 次 / 跌停卖不出 "
              f"{b.get('limit_down', 0)} 次 / 无有效价 {b.get('no_price', 0)} 次")
    print(f"期末资产    : ¥{m['final_asset']:,.0f}")
    print("=" * 58)
