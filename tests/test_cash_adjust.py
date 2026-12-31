"""现金校准流水：让快照校准后的现金在任意重算路径下都保持不变。"""
import pytest

from app import db
from app.account import core as account


def test_cash_adjust_changes_cash_only(seeded_account):
    db.add_trade(None, "600519", "buy", 10.0, 100, 0.0, origin="snapshot")
    db.add_trade(None, "600519", "adjust", 12.0, 0, 0.0, origin="snapshot")
    assert account._derive(db.list_trades())[1] == 99000
    db.add_trade(None, "CASH", "cash_adjust", 5000.0, 0, 0.0, note="现金校准")
    assert account._derive(db.list_trades())[1] == 104000
    pos = account.position_of("600519")
    assert pos["shares"] == 100
    assert pos["avg_cost"] == 12.0


def test_manual_trade_keeps_calibrated_cash(seeded_account):
    """校准落地后手动记账，现金按增量变动，不被全量重算冲回。"""
    db.add_trade(None, "CASH", "cash_adjust", 5000.0, 0, 0.0)
    db.set_cash(account._derive(db.list_trades())[1])
    assert db.get_cash() == 105000
    account.manual_trade("600519", "buy", 10.0, 100, 5.0)
    assert db.get_cash() == pytest.approx(105000 - 1005)


def test_negative_cash_adjust_allowed(seeded_account):
    db.add_trade(None, "CASH", "cash_adjust", -20000.0, 0, 0.0)
    assert account._derive(db.list_trades())[1] == 80000
