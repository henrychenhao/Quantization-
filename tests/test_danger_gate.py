"""闸门6：退出纪律 danger 标的禁买。

核心回归：退出引擎说"该走"、入场引擎说"补仓"时，只放行卖出、拦截买入。
避免把用户"越跌越买"的旧习惯自动化。
"""
import pytest

from app import db
from app.engine import signals as engine
from conftest import make_df

CFG = {
    "fees": {"commission": 0.00025, "min_commission": 5.0, "stamp_tax": 0.0005, "slippage": 0.001},
    "data": {"kline_dir": "data/kline"},
    "push": {"channel": "mock"},
    "exit": {"stop_loss": 0.10, "block_danger_buy": True},
}

# 25 根横盘 + 拉升 8% → 双均线金叉给 buy；现价 108
_KLINE = make_df([100.0] * 25 + [108.0])


@pytest.fixture(autouse=True)
def stub_network(monkeypatch):
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: _KLINE)
    monkeypatch.setattr(engine.wecom, "push", lambda *a, **k: "mock")
    monkeypatch.setattr(engine.wecom, "init", lambda *a, **k: None)


def _watch(code="600519", strategies=("double_ma",)):
    db.add_watchlist(code, "测试股", list(strategies))


def test_danger_blocks_buy(seeded_account):
    """成本 200、现价 108 → 浮亏 46% 破止损 → 买入信号必须被拦。"""
    _watch()
    db.add_trade(None, "600519", "buy", 200.0, 300, 5.0)
    r = engine.run_signals(CFG, dry_run=True)
    assert r["generated"] == []
    assert any("退出纪律禁买" in s["reason"] and "止损" in s["reason"]
               for s in r["skipped"])


def test_danger_allows_sell(seeded_account, monkeypatch):
    """同一只 danger 标的的卖出信号必须放行——闸门只锁买入。"""
    _watch(strategies=("boll_mr",))
    db.add_trade(None, "600519", "buy", 200.0, 300, 5.0)
    closes = [50.0] * 30 + [40.0, 49.0, 50.0]
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    r = engine.run_signals(CFG, dry_run=True)
    assert any(g["side"] == "sell" for g in r["generated"])


def test_no_position_buy_allowed(seeded_account):
    """无持仓 → 退出引擎不判 danger → 买入正常放行。"""
    _watch()
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 1
    assert not any("退出纪律禁买" in s["reason"] for s in r["skipped"])


def test_healthy_position_buy_allowed(seeded_account):
    """成本 80、现价 108 → 浮盈 35% → 非 danger → 买入放行。"""
    _watch()
    db.add_trade(None, "600519", "buy", 80.0, 300, 5.0)
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 1


def test_gate_can_be_disabled(seeded_account):
    """显式关闭开关时恢复原行为（留给有意为之的补仓场景）。"""
    _watch()
    db.add_trade(None, "600519", "buy", 200.0, 300, 5.0)
    cfg = {**CFG, "exit": {**CFG["exit"], "block_danger_buy": False}}
    r = engine.run_signals(cfg, dry_run=True)
    assert len(r["generated"]) == 1
