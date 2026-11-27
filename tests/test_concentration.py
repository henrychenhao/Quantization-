"""组合结构：单标的/行业占比、相关性告警。"""
import numpy as np
import pandas as pd
import pytest

from app.engine import concentration as conc


def _df(closes):
    closes = [float(c) for c in closes]
    idx = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=len(closes))
    return pd.DataFrame({"open": closes, "high": closes, "low": closes,
                         "close": closes, "volume": [1000] * len(closes)}, index=idx)


def _setup(monkeypatch, holdings: dict, frames: dict, cash: float, wl: list | None = None):
    """holdings: {code: shares}；frames: {code: DataFrame}"""
    monkeypatch.setattr(conc.account, "positions",
                        lambda: {c: {"shares": s, "avg_cost": 1.0, "dividend": 0.0}
                                 for c, s in holdings.items()})
    monkeypatch.setattr(conc.account, "cash", lambda: cash)
    monkeypatch.setattr(conc, "load_local", lambda code, d: frames.get(code))
    rows = wl or [{"code": c, "name": c, "industry": ""} for c in holdings]
    monkeypatch.setattr(conc.db, "list_watchlist", lambda: rows)
    return {"data": {"kline_dir": "x"}, "concentration": {}}


def test_single_ratio_alert(monkeypatch):
    frames = {"600000": _df([100.0] * 40), "000001": _df([100.0] * 40)}
    cfg = _setup(monkeypatch, {"600000": 8, "000001": 2}, frames, cash=1000)
    r = conc.evaluate(cfg)
    # 市值 800 / 200，总资产 2000 → 40% 与 10%
    h = {x["code"]: x for x in r["holdings"]}
    assert h["600000"]["ratio"] == pytest.approx(0.4)
    kinds = [a["kind"] for a in r["alerts"]]
    assert "single" in kinds


def test_industry_ratio_alert(monkeypatch):
    frames = {"600000": _df([100.0] * 40), "000001": _df([100.0] * 40)}
    wl = [{"code": "600000", "name": "A", "industry": "半导体"},
          {"code": "000001", "name": "B", "industry": "半导体"}]
    cfg = _setup(monkeypatch, {"600000": 3, "000001": 3}, frames, cash=400, wl=wl)
    r = conc.evaluate(cfg)
    # 每只 300，合计 600 / 1000 = 60% > 40%
    assert r["industries"][0]["industry"] == "半导体"
    assert r["industries"][0]["ratio"] == pytest.approx(0.6)
    assert any(a["kind"] == "industry" for a in r["alerts"])


def test_high_correlation_alert(monkeypatch):
    """两只走势完全同步 → 相关性 1，提示「分散是假的」。"""
    base = [100 + 5 * np.sin(i / 3) for i in range(80)]
    frames = {"600000": _df(base), "000001": _df([x * 2 for x in base])}
    cfg = _setup(monkeypatch, {"600000": 1, "000001": 1}, frames, cash=100)
    r = conc.evaluate(cfg)
    assert r["pairs"], "应有高相关对"
    assert r["pairs"][0]["corr"] > 0.99
    assert any(a["kind"] == "corr" for a in r["alerts"])


def test_low_cash_alert(monkeypatch):
    frames = {"600000": _df([100.0] * 40)}
    cfg = _setup(monkeypatch, {"600000": 10}, frames, cash=10)
    r = conc.evaluate(cfg)
    assert r["cash_ratio"] < 0.05
    assert any(a["kind"] == "cash" for a in r["alerts"])


def test_healthy_portfolio_has_no_alerts(monkeypatch):
    frames = {"600000": _df([100.0] * 40), "000001": _df([100.0] * 40),
              "000002": _df([100.0] * 40)}
    cfg = _setup(monkeypatch, {"600000": 1, "000001": 1, "000002": 1}, frames, cash=700)
    r = conc.evaluate(cfg)
    # 每只 100 / 1000 = 10%，现金 70%，相关性 0（价格不动）
    assert r["alerts"] == []


def test_limits_override_and_zero_disables(monkeypatch):
    assert conc.limits_of({})["max_single_ratio"] == 0.25
    assert conc.limits_of({"concentration": {"max_single_ratio": 0}})["max_single_ratio"] == 0

    frames = {"600000": _df([100.0] * 40), "000001": _df([100.0] * 40)}
    cfg = _setup(monkeypatch, {"600000": 8, "000001": 2}, frames, cash=1000)
    cfg["concentration"] = {"max_single_ratio": 0, "min_cash_ratio": 0}
    r = conc.evaluate(cfg)
    assert not any(a["kind"] == "single" for a in r["alerts"])


def test_uses_live_prices_when_given(monkeypatch):
    """页面传实时价：市值按实时价算，而不是本地收盘。"""
    frames = {"600000": _df([100.0] * 40)}
    cfg = _setup(monkeypatch, {"600000": 10}, frames, cash=0)
    r = conc.evaluate(cfg, {"600000": 200.0})
    assert r["holdings"][0]["market_value"] == pytest.approx(2000.0)
    assert r["holdings"][0]["price"] == pytest.approx(200.0)


def test_corr_note_when_insufficient_data(monkeypatch):
    frames = {"600000": _df([100.0] * 40)}      # 只有一只持仓
    cfg = _setup(monkeypatch, {"600000": 1}, frames, cash=100)
    r = conc.evaluate(cfg)
    assert r["pairs"] == []
    assert "少于 2 只" in r["corr_note"]
