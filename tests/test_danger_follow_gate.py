"""闸门 6 补漏：存量 NEW 买入信号不能绕过 danger 禁买。"""
import os

import pandas as pd
import pytest

from app import db
from app.account import core as account


def _write_kline(kdir: str, code: str, close: float, n: int = 90) -> None:
    os.makedirs(kdir, exist_ok=True)
    idx = pd.bdate_range("2026-07-01", periods=n)
    df = pd.DataFrame({"open": [close] * n, "high": [close] * n,
                       "low": [close] * n, "close": [close] * n,
                       "volume": [100000] * n}, index=idx)
    df.to_parquet(os.path.join(kdir, code + ".parquet"))


def _cfg(kdir: str, block: bool = True) -> dict:
    return {"exit": {"block_danger_buy": block, "stop_loss": 0.1},
            "data": {"kline_dir": kdir}}


def test_follow_buy_blocked_when_position_is_danger(tmp_path):
    kdir = str(tmp_path / "kline")
    db.set_cash(100000.0)
    db.add_trade(None, "688311", "buy", 34.5, 100, 0.0, note="t")
    _write_kline(kdir, "688311", 20.0)                 # 浮亏约 -42%
    sid = db.add_signal("688311", "盟升", "buy", "double_ma", "r", 20.0, 100)

    with pytest.raises(ValueError) as ei:
        account.follow_signal(sid, 20.0, 100, cfg=_cfg(kdir))
    assert "闸门6" in str(ei.value)
    assert db.get_signal(sid)["status"] == "pending"   # 未记账、状态未变


def test_follow_buy_allowed_when_position_is_healthy(tmp_path):
    kdir = str(tmp_path / "kline")
    db.set_cash(100000.0)
    db.add_trade(None, "600000", "buy", 10.0, 1000, 0.0, note="t")
    _write_kline(kdir, "600000", 10.2)                 # 微盈，不应触发
    sid = db.add_signal("600000", "浦发", "buy", "double_ma", "r", 10.2, 100)

    res = account.follow_signal(sid, 10.2, 100, cfg=_cfg(kdir))
    assert res["shares"] == 100
    assert db.get_signal(sid)["status"] == "followed"


def test_follow_buy_allowed_when_no_position(tmp_path):
    kdir = str(tmp_path / "kline")
    db.set_cash(100000.0)
    _write_kline(kdir, "600519", 20.0)
    sid = db.add_signal("600519", "茅台", "buy", "double_ma", "r", 20.0, 100)

    res = account.follow_signal(sid, 20.0, 100, cfg=_cfg(kdir))
    assert res["shares"] == 100


def test_switch_off_releases_gate(tmp_path):
    kdir = str(tmp_path / "kline")
    db.set_cash(100000.0)
    db.add_trade(None, "688311", "buy", 34.5, 100, 0.0, note="t")
    _write_kline(kdir, "688311", 20.0)
    sid = db.add_signal("688311", "盟升", "buy", "double_ma", "r", 20.0, 100)

    res = account.follow_signal(sid, 20.0, 100, cfg=_cfg(kdir, block=False))
    assert res["shares"] == 100


def test_sell_signal_not_blocked(tmp_path):
    kdir = str(tmp_path / "kline")
    db.set_cash(100000.0)
    db.add_trade(None, "688311", "buy", 34.5, 100, 0.0, note="t")
    _write_kline(kdir, "688311", 20.0)
    sid = db.add_signal("688311", "盟升", "sell", "double_ma", "止损", 20.0, 100)

    res = account.follow_signal(sid, 20.0, 100, cfg=_cfg(kdir))
    assert res["side"] == "sell"
