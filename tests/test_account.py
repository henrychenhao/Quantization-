"""账户闭环测试：记账、持仓/现金推导、快照、错误分支。"""
import pytest

from app import db
from app.account import core as account


def _add_signal(code="600000", side="buy", strategy="double_ma", price=10.0, shares=1000):
    return db.add_signal(code, "测试股", side, strategy, "测试触发", price, shares)


def test_follow_buy_deducts_cash_and_creates_position(seeded_account):
    sid = _add_signal()
    ret = account.follow_signal(sid, price=10.0, shares=1000, fee=7.5)
    assert ret["amount"] == 10000.0
    # 现金 = 100000 - 10000 - 7.5
    assert db.get_cash() == pytest.approx(100000 - 10000 - 7.5)
    pos = account.position_of("600000")
    assert pos["shares"] == 1000
    assert pos["avg_cost"] == pytest.approx((10000 + 7.5) / 1000, abs=1e-4)
    assert db.get_signal(sid)["status"] == "followed"


def test_follow_sell_increases_cash_and_reduces_position(seeded_account):
    # 先买后卖：两笔流水推导出空仓
    bid = _add_signal(side="buy")
    account.follow_signal(bid, price=10.0, shares=1000, fee=7.5)
    sid = _add_signal(side="sell")
    ret = account.follow_signal(sid, price=12.0, shares=1000, fee=8.0)
    assert ret["amount"] == 12000.0
    assert account.position_of("600000") is None
    # 现金 = 100000 - 10007.5 + 12000 - 8
    assert db.get_cash() == pytest.approx(100000 - 10007.5 + 12000 - 8)
    assert len(db.list_trades()) == 2


def test_follow_insufficient_cash_rejected(seeded_account):
    sid = _add_signal()
    with pytest.raises(ValueError, match="现金不足"):
        account.follow_signal(sid, price=200000.0, shares=1, fee=0)


def test_follow_insufficient_position_rejected(seeded_account):
    sid = _add_signal(side="sell")
    with pytest.raises(ValueError, match="持仓不足"):
        account.follow_signal(sid, price=10.0, shares=100, fee=0)


def test_follow_sell_more_than_position_rejected(seeded_account):
    bid = _add_signal(side="buy")
    account.follow_signal(bid, price=10.0, shares=100, fee=0)
    sid = _add_signal(side="sell")
    with pytest.raises(ValueError, match="持仓不足"):
        account.follow_signal(sid, price=10.0, shares=101, fee=0)


def test_follow_non_pending_rejected(seeded_account):
    sid = _add_signal()
    account.follow_signal(sid, price=10.0, shares=100, fee=0)
    with pytest.raises(ValueError, match="仅 pending"):
        account.follow_signal(sid, price=10.0, shares=100, fee=0)


def test_follow_missing_signal_rejected():
    with pytest.raises(ValueError, match="不存在"):
        account.follow_signal(99999, price=10.0, shares=100, fee=0)


def test_snapshot_persists_row(seeded_account):
    bid = _add_signal(side="buy")
    account.follow_signal(bid, price=10.0, shares=1000, fee=5)
    snap = account.snapshot({"600000": 11.0})
    assert snap["market_value"] == pytest.approx(11000.0)
    rows = db.list_snapshots(10)
    assert len(rows) == 1
    assert float(rows[0]["total"]) == pytest.approx(snap["total"])


def test_position_average_cost_includes_buy_fee(seeded_account):
    bid = _add_signal(side="buy")
    account.follow_signal(bid, price=10.0, shares=1000, fee=10.0)
    pos = account.position_of("600000")
    assert pos["avg_cost"] == pytest.approx(10.01)


def test_partial_sell_keeps_average_cost(seeded_account):
    """部分止盈不改变剩余持仓均价（回归：旧实现把成本冲减为 0）。"""
    bid = _add_signal(side="buy")
    account.follow_signal(bid, price=10.0, shares=1000, fee=10.0)
    sid = _add_signal(side="sell", shares=500)
    account.follow_signal(sid, price=20.0, shares=500, fee=10.0)
    pos = account.position_of("600000")
    assert pos["shares"] == 500
    assert pos["avg_cost"] == pytest.approx(10.01)
    # 现金 = 100000 - 10010 + 9990
    assert db.get_cash() == pytest.approx(100000 - 10010 + 9990)


def test_partial_sell_above_cost_never_negative(seeded_account):
    """高价部分卖出后均价不得为负（回归：旧实现 cost -= 卖出金额）。"""
    bid = _add_signal(side="buy")
    account.follow_signal(bid, price=10.0, shares=100, fee=0)
    sid = _add_signal(side="sell", shares=50)
    account.follow_signal(sid, price=30.0, shares=50, fee=0)
    pos = account.position_of("600000")
    assert pos["shares"] == 50
    assert pos["avg_cost"] == pytest.approx(10.0)
    assert pos["avg_cost"] > 0


def test_add_position_uses_weighted_average(seeded_account):
    """多次买入后均价为移动加权平均（含费）。"""
    sid1 = _add_signal(side="buy")
    account.follow_signal(sid1, price=10.0, shares=100, fee=0)
    sid2 = _add_signal(side="buy")
    account.follow_signal(sid2, price=20.0, shares=200, fee=0)
    pos = account.position_of("600000")
    assert pos["shares"] == 300
    assert pos["avg_cost"] == pytest.approx((1000 + 4000) / 300, abs=1e-4)


# ---------- 流水纠错（update_trade） ----------

def _seed_buy():
    """买 1000 股 @10（费7.5），返回 trade id。"""
    sid = _add_signal()
    account.follow_signal(sid, price=10.0, shares=1000, fee=7.5)
    return db.list_trades()[0]["id"]


def test_update_trade_recomputes_cash_and_position(seeded_account):
    tid = _seed_buy()
    # 修正买入价为 12：现金与持仓成本应重新推导
    r = account.update_trade(tid, price=12.0, shares=1000, fee=7.5)
    assert r["cash"] == pytest.approx(100000 - 12000 - 7.5)
    pos = account.position_of("600000")
    assert pos["avg_cost"] == pytest.approx(12.0075, abs=1e-4)


def test_update_trade_change_shares(seeded_account):
    tid = _seed_buy()
    account.update_trade(tid, price=10.0, shares=500, fee=5.0)
    assert account.position_of("600000")["shares"] == 500
    assert db.get_cash() == pytest.approx(100000 - 5000 - 5.0)


def test_update_trade_reject_negative_cash(seeded_account):
    tid = _seed_buy()
    with pytest.raises(ValueError, match="现金为负"):
        account.update_trade(tid, price=200000.0, shares=1000, fee=0)
    # 拒绝后数据不变
    assert db.get_cash() == pytest.approx(100000 - 10000 - 7.5)


def test_update_trade_reject_negative_position(seeded_account):
    bid = _add_signal(side="buy")
    account.follow_signal(bid, price=10.0, shares=500, fee=5.0)
    # 先把 500 股卖光，再把买入流水改小数量 → 持仓为负
    sid = _add_signal(side="sell")
    account.follow_signal(sid, price=11.0, shares=500, fee=5.0)
    tid = db.list_trades()[0]["id"]  # 最新一条 = 卖出流水
    with pytest.raises(ValueError, match="持仓为负"):
        account.update_trade(tid, price=11.0, shares=600, fee=5.0)


def test_update_trade_missing_rejected():
    with pytest.raises(ValueError, match="流水不存在"):
        account.update_trade(99999, price=10.0, shares=100, fee=0)


def test_update_trade_invalid_values_rejected(seeded_account):
    tid = _seed_buy()
    with pytest.raises(ValueError):
        account.update_trade(tid, price=0, shares=100, fee=0)
    with pytest.raises(ValueError):
        account.update_trade(tid, price=10.0, shares=-5, fee=0)
    with pytest.raises(ValueError):
        account.update_trade(tid, price=10.0, shares=100, fee=-1)

# ---------- 手动记账（不依赖信号） ----------

def test_manual_trade_buy_then_sell(seeded_account):
    r = account.manual_trade("600519", "buy", 100.0, 200, 5.0, "跌破支撑手动补仓")
    assert r["cash"] == pytest.approx(100000 - 200 * 100 - 5)
    pos = account.position_of("600519")
    assert pos["shares"] == 200

    r2 = account.manual_trade("600519", "sell", 110.0, 100, 5.0)
    assert account.position_of("600519")["shares"] == 100
    # 手动流水不带信号关联，备注原样保留供回溯
    assert any(t["note"] == "跌破支撑手动补仓" for t in db.list_trades())
    # 现金重推正确：-20005 + 11000 - 5
    assert account.cash() == pytest.approx(100000 - 20000 - 5 + 11000 - 5)


def test_manual_trade_insufficient_cash(seeded_account):
    with pytest.raises(ValueError, match="现金不足"):
        account.manual_trade("600519", "buy", 100.0, 99999, 0)


def test_manual_trade_sell_more_than_held(seeded_account):
    with pytest.raises(ValueError, match="持仓不足"):
        account.manual_trade("600519", "sell", 100.0, 100, 0)


def test_manual_trade_validates_args(seeded_account):
    for code, side, price, shares in [("", "buy", 1, 100), ("600519", "hold", 1, 100),
                                      ("600519", "buy", 0, 100), ("600519", "buy", 1, 0),
                                      ("600519", "buy", 1, -5)]:
        with pytest.raises(ValueError):
            account.manual_trade(code, side, price, shares, -1 if shares == -5 else 0)


# ---------- 现金分红（cash dividend） ----------

def test_dividend_adds_cash_and_dilutes_cost(seeded_account):
    """分红：现金 += 税后金额，股数不变，成本按到手金额摊薄。"""
    bid = _add_signal()
    account.follow_signal(bid, price=10.0, shares=1000, fee=7.5)   # 成本 10.0075

    ret = account.add_dividend("600000", per_share=0.5, tax=50.0)
    assert ret["gross"] == pytest.approx(500.0)
    assert ret["net"] == pytest.approx(450.0)

    pos = account.position_of("600000")
    assert pos["shares"] == 1000                                   # 分红不改股数
    assert pos["avg_cost"] == pytest.approx((10007.5 - 450) / 1000, abs=1e-4)
    assert pos["dividend"] == pytest.approx(450.0)
    assert db.get_cash() == pytest.approx(100000 - 10007.5 + 450)


def test_dividend_default_shares_is_current_holding(seeded_account):
    bid = _add_signal()
    account.follow_signal(bid, price=10.0, shares=1000, fee=0)
    ret = account.add_dividend("600000", per_share=0.1)            # 不传股数
    assert ret["shares"] == 1000
    assert ret["net"] == pytest.approx(100.0)


def test_dividend_requires_position(seeded_account):
    with pytest.raises(ValueError, match="无持仓"):
        account.add_dividend("600000", per_share=0.5)


def test_dividend_rejects_bad_input(seeded_account):
    bid = _add_signal()
    account.follow_signal(bid, price=10.0, shares=1000, fee=0)
    with pytest.raises(ValueError, match="大于 0"):
        account.add_dividend("600000", per_share=0)
    with pytest.raises(ValueError, match="红利税不能为负"):
        account.add_dividend("600000", per_share=0.5, tax=-1)
    with pytest.raises(ValueError, match="大于股息"):
        account.add_dividend("600000", per_share=0.01, tax=1000)


def test_dividend_cost_floors_at_zero(seeded_account):
    """分红超过成本时成本归 0，不出现负成本（否则浮盈与网格止盈会失真）。"""
    bid = _add_signal()
    account.follow_signal(bid, price=1.0, shares=1000, fee=0)      # 成本 1.0
    account.add_dividend("600000", per_share=5.0)                  # 每股派 5 元
    pos = account.position_of("600000")
    assert pos["avg_cost"] == 0.0
    assert pos["shares"] == 1000
    assert db.get_cash() == pytest.approx(100000 - 1000 + 5000)


def test_sell_after_dividend_keeps_cash_consistent(seeded_account):
    """分红后清仓：现金只受买卖与分红影响，成本摊薄不改变现金流。"""
    bid = _add_signal()
    account.follow_signal(bid, price=10.0, shares=1000, fee=0)
    account.add_dividend("600000", per_share=0.5)
    sid = _add_signal(side="sell")
    account.follow_signal(sid, price=9.5, shares=1000, fee=5.0)    # 除息后股价下调
    assert account.position_of("600000") is None
    assert db.get_cash() == pytest.approx(100000 - 10000 + 500 + 9500 - 5)


def test_dividend_entry_does_not_break_trade_edit(seeded_account):
    """账本纠错重算时，分红行不能被当成卖出（否则净持仓被误判为负）。"""
    bid = _add_signal()
    account.follow_signal(bid, price=10.0, shares=1000, fee=0)
    account.add_dividend("600000", per_share=0.5)
    div_row = next(t for t in db.list_trades() if t["side"] == "dividend")
    ret = account.update_trade(div_row["id"], 0.6, 1000, 0.0)      # 更正为每股 0.6
    assert ret["positions"]["600000"] == 1000
    assert db.get_cash() == pytest.approx(100000 - 10000 + 600)
