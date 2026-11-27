"""账本体检：补录识别、建仓日回溯、建仓日对持有期的影响。"""
import pandas as pd
import pytest

from app import db
from app.account import audit as A
from app.account import core as account
from app.datasource import kline_store


@pytest.fixture
def kline(tmp_path):
    """写一份 100 根 K 线：前 50 根 20 元，后 50 根 10 元（模拟腰斩后横盘）。"""
    dates = pd.bdate_range("2025-01-01", periods=100)
    closes = [20.0] * 50 + [10.0] * 50
    df = pd.DataFrame({"open": closes, "high": closes, "low": closes,
                       "close": closes, "volume": [1000] * 100},
                      index=pd.DatetimeIndex(dates))
    kline_store.save("600000", df, str(tmp_path))
    return dates, tmp_path


@pytest.fixture
def kline_unique(tmp_path):
    """100 根里只有一天收在 20，其余 10 —— 唯一候选，可自动采纳。"""
    dates = pd.bdate_range("2025-01-01", periods=100)
    closes = [10.0] * 50 + [20.0] + [10.0] * 49
    df = pd.DataFrame({"open": closes, "high": closes, "low": closes,
                       "close": closes, "volume": [1000] * 100},
                      index=pd.DatetimeIndex(dates))
    kline_store.save("600000", df, str(tmp_path))
    return dates, tmp_path


def _cfg(path):
    return {"data": {"kline_dir": str(path)}}


def test_real_trade_matching_close_is_ok(kline):
    """真实成交（价与当日收盘一致、非导入）判为正常。"""
    dates, path = kline
    day = dates[-1].strftime("%Y-%m-%d")
    db.add_trade(None, "600000", "buy", 10.0, 1000, 5.0, note="手动记账",
                 origin="manual")
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE code='600000'", (day + " 10:00:00",))

    r = A.audit(_cfg(path))
    it = r["items"][0]
    assert it["status"] == "ok"
    assert it["deviation"] == pytest.approx(0.0)


def test_matching_but_import_stays_unknown(kline):
    """导入流水即使价格"看起来合理"也不猜日期：可能只是跌回原点。"""
    dates, path = kline
    day = dates[-1].strftime("%Y-%m-%d")
    db.add_trade(None, "600000", "buy", 10.0, 1000, 0.0, note="导入真实持仓",
                 origin="import")
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE code='600000'", (day + " 10:15:25",))

    r = A.audit(_cfg(path))
    it = r["items"][0]
    assert it["status"] == "unknown"
    assert it["confidence"] == "low"
    assert it["candidate_date"]          # 仍给参考，供人工认领
    assert r["summary"]["unknown"] == 1


def test_multiple_matches_are_ambiguous_not_guessed(kline):
    """价格被 50 天触及：给候选，不自动认定——猜错了会污染持有期与时间止损。"""
    dates, path = kline
    day = dates[-1].strftime("%Y-%m-%d")
    db.add_trade(None, "600000", "buy", 20.0, 1000, 0.0, note="导入真实持仓",
                 origin="import")
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE code='600000'", (day + " 10:15:25",))

    r = A.audit(_cfg(path))
    it = r["items"][0]
    assert it["status"] == "ambiguous"
    assert it["deviation"] == pytest.approx(1.0)                    # 20 / 10 - 1
    assert len(it["candidate_dates"]) > 1
    assert all(c["date"].startswith("2025-0") for c in it["candidate_dates"])


def test_unique_match_can_be_applied(kline_unique):
    """三年里只有一天价格吻合 → 唯一候选，可一键采纳。"""
    dates, path = kline_unique
    day = dates[-1].strftime("%Y-%m-%d")
    tid = db.add_trade(None, "600000", "buy", 20.0, 1000, 0.0, origin="import")
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE id=?", (day + " 10:15:25", tid))

    r = A.audit(_cfg(path))
    it = r["items"][0]
    assert it["status"] == "inferred"
    assert it["candidate_date"] == dates[50].strftime("%Y-%m-%d")

    out = A.apply_inferred(_cfg(path))
    assert [a["trade_id"] for a in out["applied"]] == [tid]
    assert db.get_trade(tid)["build_date"] == dates[50].strftime("%Y-%m-%d")
    assert db.get_trade(tid)["build_date_src"] == "inferred"
    # 建仓日提前 → 持有天数按真实建仓日算
    assert account.holding_days("600000") == (pd.Timestamp.now().normalize()
                                              - dates[50]).days


def test_batch_import_signature_detected(kline):
    """同一天同一秒 ≥3 笔 → 批量导入指纹（不依赖 K 线即可判定）。"""
    dates, path = kline
    ts = dates[-1].strftime("%Y-%m-%d") + " 10:15:25"
    for i, price in enumerate((10.0, 11.0, 12.0)):
        db.add_trade(None, "600000", "buy", price, 100, 0.0, note="导入真实持仓",
                     origin="import")
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=?", (ts,))

    r = A.audit(_cfg(path))
    assert r["summary"]["batch_import_ts"] == [ts]
    assert all(it["batch_import"] for it in r["items"])


def test_apply_does_not_overwrite_confirmed(kline):
    """已确认过的建仓日不会被再次覆盖。"""
    dates, path = kline
    day = dates[-1].strftime("%Y-%m-%d")
    tid = db.add_trade(None, "600000", "buy", 20.0, 1000, 0.0, origin="import")
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE id=?", (day + " 10:15:25", tid))
    db.set_trade_build_date(tid, "2025-02-03", "user")

    out = A.apply_inferred(_cfg(path))
    assert out["applied"] == []
    assert db.get_trade(tid)["build_date"] == "2025-02-03"


def test_set_build_date_rejects_future_and_after_recorded(kline):
    dates, path = kline
    day = dates[-1].strftime("%Y-%m-%d")
    tid = db.add_trade(None, "600000", "buy", 10.0, 100, 0.0, origin="manual")
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE id=?", (day + " 10:00:00", tid))

    with pytest.raises(ValueError, match="不能晚于今天"):
        A.set_build_date(tid, "2099-01-01")
    with pytest.raises(ValueError, match="不能晚于该流水的录入时间"):
        A.set_build_date(tid, (dates[-1] + pd.Timedelta(days=10)).strftime("%Y-%m-%d"))
    # 合法值（录入日之前）
    A.set_build_date(tid, dates[0].strftime("%Y-%m-%d"))
    assert db.get_trade(tid)["build_date_src"] == "user"
    # 清除
    A.set_build_date(tid, None)
    assert db.get_trade(tid)["build_date"] is None


def test_position_start_resets_after_clear(tmp_path):
    """清仓后再买回来，持有期从重新建仓算起，不继承上一轮。"""
    tid1 = db.add_trade(None, "600000", "buy", 10.0, 1000, 0.0)
    db.add_trade(None, "600000", "sell", 11.0, 1000, 0.0)
    tid2 = db.add_trade(None, "600000", "buy", 12.0, 500, 0.0)
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at='2024-01-02 10:00:00' WHERE id=?", (tid1,))
        c.execute("UPDATE trade SET traded_at='2024-06-03 10:00:00' WHERE side='sell'")
        c.execute("UPDATE trade SET traded_at='2025-03-04 10:00:00' WHERE id=?", (tid2,))

    assert account.position_start("600000") == pd.Timestamp("2025-03-04")
    assert account.holding_days("600000", today="2025-04-03") == 30


def test_sell_far_from_close_is_suspicious(kline):
    """卖出价与当日收盘差太多：提示核对，不做建仓日推断。"""
    dates, path = kline
    day = dates[-1].strftime("%Y-%m-%d")
    db.add_trade(None, "600000", "buy", 10.0, 1000, 0.0)
    db.add_trade(None, "600000", "sell", 5.0, 1000, 0.0)
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE code='600000'", (day + " 10:00:00",))

    r = A.audit(_cfg(path))
    sell = next(it for it in r["items"] if it["side"] == "sell")
    assert sell["status"] == "suspicious"
    assert "candidate_date" not in sell


def test_zero_fee_counted(kline):
    dates, path = kline
    day = dates[-1].strftime("%Y-%m-%d")
    db.add_trade(None, "600000", "buy", 10.0, 1000, 0.0)
    with db.db() as c:
        c.execute("UPDATE trade SET traded_at=? WHERE code='600000'", (day + " 10:00:00",))
    r = A.audit(_cfg(path))
    assert r["summary"]["zero_fee"] == 1
    assert r["items"][0]["zero_fee"] is True
