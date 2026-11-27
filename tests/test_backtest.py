"""回测引擎测试：事件驱动、整手、T+1、费用、基准曲线。"""
import pandas as pd
import pytest

from app.backtest.engine import Fees, run_backtest
from app.strategy.base import BaseStrategy
from conftest import make_df


class Dummy(BaseStrategy):
    """可控触发序列的假策略：第 buys/sells 根 K 线返回信号。"""
    code = "dummy"
    name = "测试策略"
    lot_ratio = 1.0

    def __init__(self, buys=(), sells=()):
        self._buys = set(buys)
        self._sells = set(sells)

    def compute(self, df):
        return df

    def signal(self, df, i, ctx):
        if i in self._buys:
            return "buy"
        if i in self._sells:
            return "sell"
        return None


def test_buy_rounds_to_100_lot():
    df = make_df([10.0] * 10)
    r = run_backtest(df, Dummy(buys=(5,)), capital=100000, code="600000")
    buy = [t for t in r.trades if t[1] == "buy"]
    assert len(buy) == 1
    shares = buy[0][3]
    assert shares % 100 == 0
    assert shares > 0
    # 买入不超现金（成交价含滑点与佣金）
    assert buy[0][2] * shares <= 100000


def test_sell_profitable_round_trip():
    # 第 5 根开盘 10 买入；第 8 根开盘 12 卖出（信号在前一根收盘确认）
    closes = [10.0] * 6 + [12.0] * 4
    r = run_backtest(make_df(closes), Dummy(buys=(4,), sells=(7,)), capital=100000, code="TEST")
    sides = [t[1] for t in r.trades]
    assert sides == ["buy", "sell"]
    assert r.trades[0][2] == pytest.approx(10.0 * 1.001)
    assert r.trades[1][2] == pytest.approx(12.0 * 0.999)
    final = float(r.equity.iloc[-1])
    assert final > 100000  # 上涨卖出应盈利


def test_signal_fills_at_next_bar_open_not_same_close():
    """撮合口径：信号当日收盘确认，次日开盘成交（杜绝收盘价前视）。"""
    # 第 3 根收盘 10.0，第 4 根开在 10.8（+8%，未触涨停）——成交价必须是 10.8，不能是 10
    closes = [10.0, 10.0, 10.0, 10.8, 10.8, 10.8]
    opens = [10.0, 10.0, 10.0, 10.8, 10.8, 10.8]
    r = run_backtest(make_df(closes, open_=opens), Dummy(buys=(2,)),
                     capital=100000, code="600000")
    assert len(r.trades) == 1
    day, side, exec_price, _sh, _fee = r.trades[0]
    assert side == "buy"
    assert day == pd.Timestamp("2025-01-06")          # 第 4 根（第 3 根之后的下一根）
    assert exec_price == pytest.approx(10.8 * 1.001)  # 开盘价 + 滑点


def test_signal_on_last_bar_is_dropped():
    """最后一根才出信号：没有下一根可成交，不产生交易（不虚构成交）。"""
    closes = [10.0] * 6
    r = run_backtest(make_df(closes), Dummy(buys=(5,)), capital=100000, code="600000")
    assert r.trades == []


def test_no_trade_keeps_equity_at_capital():
    # 不触发任何交易：净值始终等于初始资金（空仓不参与涨跌）
    closes = [10, 11, 12, 11, 10, 12, 13]
    r = run_backtest(make_df(closes), Dummy(), capital=100000, code="TEST")
    assert list(r.trades) == []
    assert (r.equity.astype(float) == 100000.0).all()
    # 基准 = 满仓买入持有
    assert float(r.benchmark_equity.iloc[-1]) == pytest.approx(100000 * 13 / 10)


def test_t1_satisfied_by_next_open_fill():
    """T+1：买入与卖出不可能在同一天成交（次日开盘成交口径天然满足）。

    买入在第 4 根确认、第 5 根开盘成交；第 5 根收盘确认卖出、第 6 根开盘成交。
    """
    closes = [10.0] * 10
    r = run_backtest(make_df(closes), Dummy(buys=(4,), sells=(5,)), capital=100000, code="600000")
    sides = [t[1] for t in r.trades]
    assert sides == ["buy", "sell"]
    buy_day, sell_day = r.trades[0][0], r.trades[1][0]
    assert sell_day > buy_day


def test_etf_round_trip_same_as_stock():
    # 日线回测不再做标的级 T+0/T+1 区分：ETF 与股票走同一套撮合口径
    closes = [10.0] * 10
    etf = run_backtest(make_df(closes), Dummy(buys=(4,), sells=(5,)), capital=100000, code="510300")
    stock = run_backtest(make_df(closes), Dummy(buys=(4,), sells=(5,)), capital=100000, code="600000")
    assert [t[1] for t in etf.trades] == [t[1] for t in stock.trades] == ["buy", "sell"]


# ---------- 涨跌停过滤（与实盘闸门 2 同口径） ----------

def test_limit_up_open_blocks_buy():
    """次日开盘即涨停：买不进，信号作废并计入拦截数。"""
    closes = [10.0] * 8
    opens = [10.0, 10.0, 10.0, 10.0, 11.0, 10.0, 10.0, 10.0]   # 第 5 根开在 +10%
    r = run_backtest(make_df(closes, open_=opens), Dummy(buys=(3,)),
                     capital=100000, code="600000")
    assert r.trades == []
    assert r.blocked["limit_up"] == 1


def test_limit_down_open_blocks_sell():
    """持仓遇次日跌停开盘：卖不出，卖单作废（买入仍成交）。"""
    closes = [10.0] * 8
    opens = [10.0, 10.0, 10.0, 10.0, 10.0, 9.0, 10.0, 10.0]    # 第 6 根开在 -10%
    r = run_backtest(make_df(closes, open_=opens), Dummy(buys=(2,), sells=(4,)),
                     capital=100000, code="600000")
    assert [t[1] for t in r.trades] == ["buy"]
    assert r.blocked["limit_down"] == 1


def test_limit_filter_skipped_for_etf():
    """ETF 不按股票涨跌幅过滤（跨境/债券 ETF 制度不同）。"""
    closes = [10.0] * 8
    opens = [10.0, 10.0, 10.0, 10.0, 11.0, 10.0, 10.0, 10.0]
    r = run_backtest(make_df(closes, open_=opens), Dummy(buys=(3,)),
                     capital=100000, code="510300")
    assert [t[1] for t in r.trades] == ["buy"]
    assert r.blocked["limit_up"] == 0


def test_invalid_open_drops_order():
    """开盘价缺失（停牌/缺口）→ 挂单作废，不顺延到下一日。"""
    closes = [10.0] * 8
    opens = [10.0, 10.0, 10.0, 10.0, 0.0, 10.0, 10.0, 10.0]
    r = run_backtest(make_df(closes, open_=opens), Dummy(buys=(3,)),
                     capital=100000, code="600000")
    assert r.trades == []
    assert r.blocked["no_price"] == 1


# ---------- 回合统计：FIFO 配对 + 含费盈亏 ----------

from app.backtest.report import match_rounds, _round_stats
from datetime import date


def _t(d, side, price, shares, fee=0.0):
    return (d, side, price, shares, fee)


def test_rounds_pair_fifo_and_include_fees():
    """费用进盈亏：10 买 10 卖，价差 2 元但双边各 5 元手续费 → 净亏。"""
    d1, d2 = date(2025, 1, 2), date(2025, 1, 6)
    rounds, open_lots = match_rounds([_t(d1, "buy", 10.0, 100, 5.0),
                                      _t(d2, "sell", 10.02, 100, 5.0)])
    assert open_lots == []
    assert len(rounds) == 1
    assert rounds[0]["pnl"] == pytest.approx(2.0 - 10.0)
    stats = _round_stats(rounds)
    assert stats["win_rate"] == 0.0        # 扣费后是亏损，不能算赢
    assert stats["profit_factor"] == 0.0   # 无盈利回合
    assert stats["realized_pnl"] == pytest.approx(-8.0)


def test_profit_factor_none_when_no_losses():
    """全部盈利时盈亏比无定义（返回 None，避免 inf 进 JSON）。"""
    d1, d2 = date(2025, 1, 2), date(2025, 1, 6)
    rounds, _ = match_rounds([_t(d1, "buy", 10.0, 100), _t(d2, "sell", 12.0, 100)])
    stats = _round_stats(rounds)
    assert stats["win_rate"] == 1.0
    assert stats["profit_factor"] is None


def test_grid_multi_lot_pairs_by_lot_not_last_buy():
    """网格 5 档买入 + 1 次清仓 = 5 个回合（按档计，而非被最后一笔买入覆盖）。"""
    d = [date(2025, 1, i) for i in range(1, 8)]
    trades = [_t(d[0], "buy", 100.0, 100),
              _t(d[1], "buy", 90.0, 100),
              _t(d[2], "buy", 80.0, 100),
              _t(d[3], "buy", 70.0, 100),
              _t(d[4], "buy", 60.0, 100),
              _t(d[5], "sell", 85.0, 500)]
    rounds, open_lots = match_rounds(trades)
    assert len(rounds) == 5
    assert open_lots == []
    # 100/90/80 三档赚，70/60 两档亏
    assert sum(1 for r in rounds if r["pnl"] > 0) == 3
    assert _round_stats(rounds)["win_rate"] == pytest.approx(3 / 5)


def test_open_lots_excluded_from_win_rate():
    """期末未平仓的批次不计入胜率。"""
    d1 = date(2025, 1, 2)
    rounds, open_lots = match_rounds([_t(d1, "buy", 10.0, 100)])
    assert rounds == [] and len(open_lots) == 1


def test_sell_stock_pays_stamp_tax_but_etf_not():
    fees = Fees()
    amt = 100000.0
    from app.backtest.engine import _fee
    stock_sell = _fee(amt, "sell", etf=False, fees=fees)
    etf_sell = _fee(amt, "sell", etf=True, fees=fees)
    assert stock_sell == pytest.approx(etf_sell + amt * fees.stamp_tax)
    assert etf_sell == pytest.approx(max(amt * fees.commission, fees.min_commission))


def test_min_commission_applies():
    fees = Fees()
    from app.backtest.engine import _fee
    # 小额成交也收最低 5 元佣金
    assert _fee(100.0, "buy", etf=True, fees=fees) == fees.min_commission


def test_start_uses_first_bar_and_benchmark_base():
    closes = [20, 22, 19, 21, 23]
    r = run_backtest(make_df(closes), Dummy(), capital=10000, code="TEST")
    assert float(r.benchmark_equity.iloc[-1]) == pytest.approx(10000 * 23 / 20)


def test_grid_multi_level_accumulates_then_exits():
    """网格多档：逐级加仓 3 档，反弹到均价 +3% 时整仓止盈。"""
    from app.strategy.registry import STRATEGIES
    grid = STRATEGIES["grid"]()
    closes = [100.0] * 10 + [90.0] * 10 + [80.0] * 10 + [70.0] * 5 + [95.0] * 5
    r = run_backtest(make_df(closes), grid, capital=100000, code="TEST")
    buys = [t for t in r.trades if t[1] == "buy"]
    sells = [t for t in r.trades if t[1] == "sell"]
    assert len(buys) == 3   # 空仓第1档 + 2次加仓
    assert len(sells) == 1
    # 每档预算 = 20万 × 20% = 4万，单档股数应约为 40000/成交价（整手）
    assert all(b[3] % 100 == 0 for b in buys)

# ---------- 样本外验证（walk-forward） ----------

from app.backtest.engine import Result
from app.backtest.report import walk_forward


def _wf_result(n=100, up_days=70):
    """前 up_days 天每日 +1%，其余每日 -0.5% 的净值序列。"""
    dates = pd.bdate_range("2025-01-01", periods=n)
    vals, v = [], 100000.0
    for i in range(n):
        if i < up_days:
            v *= 1.01
        else:
            v *= 0.995
        vals.append(v)
    eq = pd.Series(vals, index=dates)
    bm = pd.Series([100000.0] * n, index=dates)
    return Result(code="600519", strategy="double_ma", start=dates[0], end=dates[-1],
                  equity=eq, benchmark_equity=bm, trades=[])


def test_walk_forward_split_points():
    r = _wf_result(n=100, up_days=70)
    wf = walk_forward(r, 100000.0, oos_ratio=0.3)
    assert wf is not None
    assert wf["in_days"] == 70
    assert wf["oos_days"] == 31          # 含切点当日，保证连续
    assert wf["cut_date"] == r.equity.index[69].strftime("%Y-%m-%d")
    # 样本内收益 = 第 70 天净值 / 初始 - 1（>0）
    assert wf["in_sample"]["total_return"] == pytest.approx(r.equity.iloc[69] / 100000 - 1, rel=1e-9)
    # 样本外收益 = 期末 / 切点当日 - 1（<0）
    assert wf["out_sample"]["total_return"] == pytest.approx(r.equity.iloc[-1] / r.equity.iloc[69] - 1, rel=1e-9)
    assert wf["out_sample"]["total_return"] < 0
    assert wf["return_decay"] > 0


def test_walk_forward_short_series_none():
    r = _wf_result(n=15, up_days=10)
    assert walk_forward(r, 100000.0) is None


def test_walk_forward_trades_segmented():
    """成交按切分点归属：样本内/外笔数不重叠；回合胜率只统计段内配对。"""
    r = _wf_result(n=100, up_days=70)
    dates = r.equity.index
    r.trades = [(dates[10], "buy", 10.0, 100),     # 样本内：未配对
                (dates[75], "buy", 11.0, 100),     # 样本外：配对买入
                (dates[80], "sell", 12.0, 100)]    # 样本外：配对卖出（赚）
    wf = walk_forward(r, 100000.0)
    assert wf["in_sample"]["n_trades"] == 1
    assert wf["out_sample"]["n_trades"] == 2
    assert wf["in_sample"]["rounds"] == 0        # 只有买入，未形成回合
    assert wf["out_sample"]["rounds"] == 1
    assert wf["out_sample"]["win_rate"] == 1.0   # 卖价 > 买价


# ---------- 回测评级 ----------

from app.backtest.report import compute_metrics, grade_backtest


def test_grade_recommend_when_all_good():
    g = grade_backtest({"total_return": 0.20, "sharpe": 0.8, "n_trades": 10, "max_drawdown": -0.20})
    assert g["grade"] == "推荐" and g["reasons"] == []


def test_grade_usable_with_gap_reasons():
    g = grade_backtest({"total_return": 0.05, "sharpe": 0.3, "n_trades": 10, "max_drawdown": -0.20})
    assert g["grade"] == "可用"
    assert "夏普低于0.5" in g["reasons"] and "收益未达15%" in g["reasons"]


def test_grade_caution_when_trades_too_few():
    """收益再高、交易不足 3 笔也不给推荐——样本太少易被单笔运气放大。"""
    g = grade_backtest({"total_return": 0.50, "sharpe": 1.2, "n_trades": 2, "max_drawdown": -0.10})
    assert g["grade"] == "慎用"


def test_grade_bad_on_loss():
    g = grade_backtest({"total_return": -0.01, "sharpe": 0.0, "n_trades": 10, "max_drawdown": -0.20})
    assert g["grade"] == "不推荐"


def test_grade_mid_on_tiny_profit():
    g = grade_backtest({"total_return": 0.01, "sharpe": 0.1, "n_trades": 5, "max_drawdown": -0.10})
    assert g["grade"] == "一般"


def test_metrics_includes_grade():
    r = _wf_result(n=100, up_days=70)
    m = compute_metrics(r, 100000.0)
    assert m["grade"]["grade"] in ("推荐", "可用", "一般", "慎用", "不推荐")
