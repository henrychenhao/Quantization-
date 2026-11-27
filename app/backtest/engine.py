"""回测引擎：事件驱动，逐 K 线回放。

撮合口径（最关键的一处假设，务必与实盘对齐）：
- 第 i 根 K 线**收盘**确认信号，第 i+1 根**开盘价**成交，并计入滑点。
- 不用"当日收盘出信号、当日收盘成交"：收盘价只有 15:00 之后才知道，回测拿它
  成交等于偷看信号日最后 10 分钟的行情。实测口径从收盘改成次日开盘，单只标的
  结果可差 100pp 以上（个股日内开收盘价差中位数就有 1.0~1.7%，大于多数策略的
  单笔边际），所以这不是精度问题，而是结论有没有意义的问题。
- 相对实盘（14:50 触发、收盘前成交）此口径晚了一夜，方向上偏保守：回测通过
  不代表实盘能拿到同样的价格，反之则实盘更没戏。
- 信号挂在下一根；若下一根缺失/开盘价无效（停牌、数据缺口），该信号作废，
  不跨日顺延（实盘也不会隔几天再帮你补一笔昨日信号）。
- 区间起点前 K 线仅用于指标预热，仿真从起点开始、初始空仓（杜绝前视偏差）；
- 买入按 100 股整手向下取整，卖出允许零股清仓；
- 费用：佣金万2.5（最低 5 元）+ 股票卖出印花税 0.05%（ETF 免）+ 滑点；
- T+1：次日开盘成交天然满足 T+1（同一笔持仓不可能同日买卖），故不做标的级
  T+0/T+1 区分；跨境 ETF 的 T+0 优势需要日内数据才能兑现，日线回测无法体现。
- 涨跌停：按**开盘价**判定——开在涨停则放弃买入、开在跌停则放弃卖出（保守口径：
  一字板与"开板后回落"都按放弃处理）。被拦截的笔数记在 Result.blocked 里，
  回测报告会显示，避免"实盘根本成交不了的单子"被算成收益。
"""
from dataclasses import dataclass, field

import pandas as pd

from app.datasource.base import is_etf
from app.market_rules import limit_pct


@dataclass
class Fees:
    commission: float = 0.00025
    min_commission: float = 5.0
    stamp_tax: float = 0.0005
    slippage: float = 0.001


@dataclass
class Result:
    code: str
    strategy: str
    start: pd.Timestamp
    end: pd.Timestamp
    equity: pd.Series           # 策略每日净值曲线（index=日期）
    benchmark_equity: pd.Series  # 买入持有基准每日净值
    trades: list                # 成交笔 (date, side, exec_price, shares, fee)
    blocked: dict = field(default_factory=dict)   # 被涨跌停/无有效价拦截的信号数


def _fee(amount: float, side: str, etf: bool, fees: Fees) -> float:
    """单边费用 = 佣金 +（卖出股票时的）印花税。ETF 免印花税。"""
    comm = max(amount * fees.commission, fees.min_commission)
    stamp = fees.stamp_tax * amount if (side == "sell" and not etf) else 0.0
    return comm + stamp


def _buy_shares(cash: float, exec_price: float, lot: int, fees: Fees) -> int:
    """估算现金最多可买的整手数（含滑点与佣金近似）。"""
    if exec_price <= 0:
        return 0
    # 粗略：预留约 (1+佣金) 倍资金覆盖手续费
    shares = int((cash / (exec_price * (1 + fees.commission))) // lot * lot)
    return shares


def _blocked_reason(side: str, open_px: float, prev_close: float | None,
                    limit: float | None) -> str | None:
    """该笔挂单在开盘时能否成交？返回拦截原因，None 表示可成交。

    - no_price：开盘价缺失（停牌/数据缺口）
    - limit_up / limit_down：开在涨停买不进 / 开在跌停卖不出
    ETF（limit=None）不按股票涨跌幅过滤。
    """
    if not (open_px > 0):
        return "no_price"
    if limit and prev_close and prev_close > 0:
        if side == "buy" and open_px >= prev_close * (1 + limit) - 1e-4:
            return "limit_up"
        if side == "sell" and open_px <= prev_close * (1 - limit) + 1e-4:
            return "limit_down"
    return None


def run_backtest(price_df: pd.DataFrame, strategy, capital: float,
                 fees: Fees | None = None, code: str = "") -> Result:
    fees = fees or Fees()
    etf = is_etf(code)
    limit = limit_pct(code)
    df = price_df

    cash = float(capital)
    shares = 0.0
    trades: list[tuple] = []
    equity: dict = {}
    benchmark: dict = {}
    pending: str | None = None      # 上一根收盘确认、待本根开盘执行的信号
    blocked = {"limit_up": 0, "limit_down": 0, "no_price": 0}

    # 账户上下文：回测与实盘共用同一结构，网格等状态型策略由它推导档位
    ctx = {"cash": capital, "shares": 0.0, "avg_cost": 0.0, "last_price": None,
           "grid_lots": 0, "grid_lot_shares": 0.0}
    multi = getattr(strategy, "multi_lot", False)      # 网格等多档策略：允许已有持仓继续加仓
    first_close = float(df["close"].iloc[0])

    for i in range(len(df)):
        row = df.iloc[i]
        day = row.name
        close = float(row["close"])
        open_px = float(row["open"])
        prev_close = float(df["close"].iloc[i - 1]) if i > 0 else None

        # ---- 1) 开盘：执行上一根收盘挂出的信号（涨跌停/无价则作废） ----
        if pending is not None:
            why = _blocked_reason(pending, open_px, prev_close, limit)
            if why:
                blocked[why] += 1
                pending = None

        if pending == "buy" and (shares <= 0 or multi):
            exec_price = open_px * (1 + fees.slippage)
            if multi:
                # 多档网格：每档预算 = 初始资金 × 每档占比（不受已持仓影响）
                budget = capital * getattr(strategy, "lot_ratio", 1.0)
            else:
                budget = cash * getattr(strategy, "lot_ratio", 1.0)   # 分档仓位
            lot = _buy_shares(budget, exec_price, 100, fees)
            if lot >= 100:
                amount = lot * exec_price
                fee = _fee(amount, "buy", etf, fees)
                if amount + fee <= cash:
                    cash -= amount + fee
                    shares += lot
                    trades.append((day, "buy", exec_price, lot, fee))
                    if multi:
                        ctx["grid_lots"] = ctx.get("grid_lots", 0) + 1
                        ctx["grid_lot_shares"] = float(lot)
                        ctx["_grid_cost"] = ctx.get("_grid_cost", 0.0) + amount
                        ctx["avg_cost"] = ctx["_grid_cost"] / shares
                    else:
                        ctx["avg_cost"] = exec_price
                    ctx.update(cash=cash, shares=float(shares), last_price=exec_price)
        elif pending == "sell" and shares > 0:
            exec_price = open_px * (1 - fees.slippage)
            amount = shares * exec_price
            fee = _fee(amount, "sell", etf, fees)
            cash += amount - fee
            trades.append((day, "sell", exec_price, shares, fee))
            ctx.update(cash=cash, shares=0.0, last_price=exec_price,
                       grid_lots=0, grid_lot_shares=0.0, avg_cost=0.0)
            ctx.pop("_grid_cost", None)
            shares = 0.0
        pending = None

        # ---- 2) 收盘：评估信号，挂到下一根开盘执行 ----
        if i >= strategy.warmup():
            side = strategy.signal(df, i, ctx)
            if side == "buy" and (shares <= 0 or multi):
                pending = "buy"
            elif side == "sell" and shares > 0:
                pending = "sell"

        equity[day] = cash + shares * close
        benchmark[day] = capital * (close / first_close)

    eq = pd.Series(equity).sort_index()
    bm = pd.Series(benchmark).sort_index()
    return Result(
        code=code, strategy=strategy.code,
        start=eq.index[0], end=eq.index[-1],
        equity=eq, benchmark_equity=bm, trades=trades, blocked=blocked,
    )
