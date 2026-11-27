"""退出引擎：四类规则的触发边界与汇总排序。"""
import pandas as pd
import pytest

from app import db
from app.engine import exits


def _bars(closes, end=None):
    """K 线贴近当前日期，保证持仓起点（position_start）落在区间内。"""
    closes = [float(c) for c in closes]
    idx = pd.bdate_range(end=end or pd.Timestamp.now().normalize(), periods=len(closes))
    return pd.DataFrame({"open": closes, "high": closes, "low": closes,
                         "close": closes, "volume": [1000] * len(closes)}, index=idx)


def _hold(code, cost, shares=1000, days_ago=30):
    """建一笔持仓；days_ago 控制持有天数（决定时间止损是否触发）。"""
    tid = db.add_trade(None, code, "buy", cost, shares, 0.0)
    ts = (pd.Timestamp.now() - pd.Timedelta(days=days_ago)).strftime("%Y-%m-%d 10:00:00")
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE id=?", (ts, tid))
    return {"shares": shares, "avg_cost": cost, "dividend": 0.0}


RULES = dict(exits.DEFAULTS)


def test_rules_defaults_and_override():
    assert exits.rules_of({})["stop_loss"] == 0.10
    assert exits.rules_of({"exit": {"stop_loss": 0.2}})["stop_loss"] == 0.2
    # 显式 0 表示关闭，不能被默认值吃掉
    assert exits.rules_of({"exit": {"stop_loss": 0}})["stop_loss"] == 0


def test_stop_loss_triggers_danger():
    p = _hold("600000", 10.0)
    item = exits.evaluate_one("600000", p, _bars([10.0] * 60 + [8.0]), RULES)
    assert item["severity"] == "danger"
    assert any(h["type"] == "stop_loss" for h in item["hits"])
    assert item["pnl_pct"] == pytest.approx(-0.2)


def test_near_stop_is_info_not_danger():
    p = _hold("600000", 10.0)
    no_trend = {**RULES, "trend_exit": False}
    item = exits.evaluate_one("600000", p, _bars([10.0] * 60 + [9.3]), no_trend)
    types = {h["type"] for h in item["hits"]}
    assert "near_stop" in types and "stop_loss" not in types
    assert item["severity"] == "info"


def test_trailing_stop_after_profit():
    """曾涨到 20（+100%），回落 20% 触发移动止损；此时仍是大赚，不该报固定止损。"""
    p = _hold("600000", 10.0)
    item = exits.evaluate_one("600000", p, _bars([10.0] * 30 + [20.0] * 30 + [16.0]), RULES)
    types = {h["type"] for h in item["hits"]}
    assert "trail" in types
    assert "stop_loss" not in types
    assert item["drawdown"] == pytest.approx(-0.2)


def test_trailing_needs_arm():
    """没涨过 5% 就不启用移动止损，避免刚买入的正常波动被打出去。"""
    p = _hold("600000", 10.0)
    # 最高 10.2（+2%，未达 arm 5%），回落到 8.9
    item = exits.evaluate_one("600000", p, _bars([10.0] * 30 + [10.2] + [8.9] * 29), RULES)
    assert not any(h["type"] == "trail" for h in item["hits"])


def test_time_stop():
    p = _hold("600000", 10.0, days_ago=400)
    item = exits.evaluate_one("600000", p, _bars([10.0] * 60 + [9.9]), RULES)
    assert any(h["type"] == "time_stop" for h in item["hits"])
    assert item["holding_days"] >= 400


def test_time_stop_silent_when_profitable():
    p = _hold("600000", 10.0, days_ago=400)
    item = exits.evaluate_one("600000", p, _bars([10.0] * 60 + [12.0]), RULES)
    assert item is None or not any(h["type"] == "time_stop" for h in item["hits"])


def test_trend_exit_on_bear_alignment():
    p = _hold("600000", 10.0)
    closes = [20.0 - 10.0 * i / 59 for i in range(60)]     # 20 一路跌到 10
    item = exits.evaluate_one("600000", p, _bars(closes), RULES)
    assert any(h["type"] == "trend" for h in item["hits"])


def test_no_hit_returns_none():
    p = _hold("600000", 10.0, days_ago=30)
    item = exits.evaluate_one("600000", p, _bars([10.0 + 0.02 * i for i in range(60)]), RULES)
    assert item is None


def test_rules_can_be_disabled():
    p = _hold("600000", 10.0)
    off = {**RULES, "stop_loss": 0, "trail_drawdown": 0, "time_stop_days": 0,
           "trend_exit": False}
    assert exits.evaluate_one("600000", p, _bars([10.0] * 60 + [5.0]), off) is None


def test_evaluate_sorts_danger_first(monkeypatch):
    """汇总接口：按严重度倒序，并统计各档数量。"""
    p1 = _hold("600000", 10.0, days_ago=10)
    p2 = _hold("000001", 10.0, days_ago=10)
    frames = {"600000": _bars([10.0] * 60 + [8.0]),          # -20% → danger
              "000001": _bars([10.0] * 60 + [9.35])}         # -6.5% → info
    monkeypatch.setattr(exits.account, "positions",
                        lambda: {"600000": p1, "000001": p2})
    monkeypatch.setattr(exits, "load_local", lambda code, d: frames[code])
    monkeypatch.setattr(exits, "_strategy_sell", lambda *a, **k: None)

    r = exits.evaluate({"data": {"kline_dir": "x"}, "exit": {"trend_exit": False}})
    assert [it["code"] for it in r["items"]] == ["600000", "000001"]
    assert r["danger"] == 1 and r["info"] == 1 and r["warn"] == 0
