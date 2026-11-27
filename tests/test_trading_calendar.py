"""交易日历：交易日判定 + 上一交易日（信号引擎的缓存新鲜度基线）。"""
import pandas as pd
import pytest

from app import trading_calendar as tc


@pytest.fixture
def calendar(tmp_path, monkeypatch):
    """固定日历：2026-11-16 ~ 11-27 的全部工作日；缓存覆盖范围外不触网。"""
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-11-16", "2026-11-27")]
    path = tmp_path / "cal.txt"
    path.write_text("\n".join(days), encoding="utf-8")
    monkeypatch.setattr(tc, "CALENDAR_CACHE", str(path))
    monkeypatch.setattr(tc, "refresh_trade_calendar", lambda: pytest.fail("不应触网刷新"))
    return days


def test_is_trade_day_uses_cache(calendar):
    assert tc.is_trade_day("2026-11-18") is True
    assert tc.is_trade_day("2026-11-21") is False        # 周六，且缓存已覆盖该日期


def test_prev_trade_day_weekend(calendar):
    assert tc.prev_trade_day("2026-11-22") == pd.Timestamp("2026-11-20")   # 周日 → 周五
    assert tc.prev_trade_day("2026-11-21") == pd.Timestamp("2026-11-20")   # 周六 → 周五


def test_prev_trade_day_is_strictly_before(calendar):
    """盘中扫描当天不算：当天那根 K 线要等收盘同步，不能作为"应有"数据。"""
    assert tc.prev_trade_day("2026-11-20") == pd.Timestamp("2026-11-19")


def test_prev_trade_day_holiday_gap(tmp_path, monkeypatch):
    """长假：日历里没有中间日期时直接跳到上一个交易日（按自然日容差会误判）。"""
    path = tmp_path / "cal.txt"
    path.write_text("2026-02-13\n2026-02-24\n2026-02-26\n", encoding="utf-8")  # 春节休市
    monkeypatch.setattr(tc, "CALENDAR_CACHE", str(path))
    monkeypatch.setattr(tc, "refresh_trade_calendar", lambda: pytest.fail("不应触网刷新"))
    assert tc.prev_trade_day("2026-02-25") == pd.Timestamp("2026-02-24")


def test_prev_trade_day_fallback_without_calendar(tmp_path, monkeypatch):
    """日历缺失且刷新失败 → 退化为工作日回退，不抛异常（否则整个扫描停摆）。"""
    monkeypatch.setattr(tc, "CALENDAR_CACHE", str(tmp_path / "missing.txt"))

    def boom():
        raise RuntimeError("网络不可用")
    monkeypatch.setattr(tc, "refresh_trade_calendar", boom)
    assert tc.prev_trade_day("2026-11-23") == pd.Timestamp("2026-11-20")   # 周一 → 周五


def test_in_trading_session(calendar):
    from datetime import datetime
    assert tc.in_trading_session(datetime(2026, 11, 18, 10, 0)) is True       # 交易日上午
    assert tc.in_trading_session(datetime(2026, 11, 18, 13, 5)) is True       # 下午
    assert tc.in_trading_session(datetime(2026, 11, 18, 12, 0)) is False      # 午休
    assert tc.in_trading_session(datetime(2026, 11, 18, 15, 30)) is False     # 收盘后
    assert tc.in_trading_session(datetime(2026, 11, 21, 10, 0)) is False      # 周六


def test_in_trading_session(calendar):
    from datetime import datetime
    assert tc.in_trading_session(datetime(2026, 11, 18, 10, 0)) is True       # 交易日上午
    assert tc.in_trading_session(datetime(2026, 11, 18, 13, 5)) is True       # 下午
    assert tc.in_trading_session(datetime(2026, 11, 18, 12, 0)) is False      # 午休
    assert tc.in_trading_session(datetime(2026, 11, 18, 15, 30)) is False     # 收盘后
    assert tc.in_trading_session(datetime(2026, 11, 21, 10, 0)) is False      # 周六
