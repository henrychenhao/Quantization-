"""批次3：熔断 / 日损触发 / 压力镜像 / 券商对账。"""
import os

import pytest

from app import db
from app.engine import kill_switch, reconcile, signals, stress
from conftest import make_df


@pytest.fixture(autouse=True)
def clean_risk_files():
    base = os.path.dirname(db.DB_PATH) or "."
    for name in ("risk_state.json", "HALT", "broker_snapshot.json"):
        p = os.path.join(base, name)
        if os.path.exists(p):
            os.unlink(p)
    yield
    for name in ("risk_state.json", "HALT", "broker_snapshot.json"):
        p = os.path.join(base, name)
        if os.path.exists(p):
            os.unlink(p)


def test_kill_switch_escalates_only():
    assert kill_switch.state()["level"] == "NORMAL"
    kill_switch.raise_to("PAUSE", "测试")
    assert kill_switch.state()["level"] == "PAUSE"
    kill_switch.raise_to("HALT", "测试")
    assert kill_switch.state()["level"] == "HALT"
    kill_switch.raise_to("PAUSE", "降级尝试")
    assert kill_switch.state()["level"] == "HALT"
    assert kill_switch.state()["reason"] == "测试"


def test_kill_switch_resume_is_explicit():
    kill_switch.raise_to("HALT", "人工拉闸")
    kill_switch.resume("user", "已确认")
    assert kill_switch.state()["level"] == "NORMAL"
    assert kill_switch.state()["history"][-1]["actor"] == "user"


def test_halt_file_forces_halt_and_blocks_resume():
    base = os.path.dirname(db.DB_PATH) or "."
    with open(os.path.join(base, "HALT"), "w") as f:
        f.write("")
    assert kill_switch.state()["level"] == "HALT"
    with pytest.raises(ValueError):
        kill_switch.resume()
    os.unlink(os.path.join(base, "HALT"))
    kill_switch.resume()
    assert kill_switch.state()["level"] == "NORMAL"


def test_signals_blocked_when_paused():
    kill_switch.raise_to("PAUSE", "盘中暂停")
    result = signals.run_signals({})
    assert result["generated"] == []
    assert "熔断 PAUSE" in result["skipped"][0]["reason"]


def test_daily_loss_triggers_pause(seeded_account):
    db.save_snapshot("2026-12-01", 100000, 20000, 120000)
    risk = kill_switch.evaluate_risk({})
    assert risk["day_drawdown"] < -0.15
    assert risk["triggered"]
    assert kill_switch.state()["level"] == "PAUSE"
    assert not kill_switch.can_scan()


def test_no_trigger_without_history(seeded_account):
    risk = kill_switch.evaluate_risk({})
    assert risk["triggered"] == []
    assert kill_switch.state()["level"] == "NORMAL"


def test_stress_reports_scenarios(seeded_account, monkeypatch):
    db.add_trade(None, "600519", "buy", 10.0, 1000, 5.0)
    db.set_cash(90000.0)
    kline_dir = os.path.join(os.path.dirname(db.DB_PATH), "kline")
    os.makedirs(kline_dir, exist_ok=True)
    import pandas as pd
    df = pd.DataFrame({"open": [10.0] * 30, "high": [10.0] * 30,
                       "low": [10.0] * 30,
                       "close": [10.0 + 0.1 * (i % 3) for i in range(30)],
                       "volume": [1000] * 30},
                      index=pd.bdate_range("2026-11-01", periods=30))
    df.to_parquet(os.path.join(kline_dir, "600519.parquet"))
    out = stress.stress({"data": {"kline_dir": kline_dir}})
    assert out["market_value"] > 0
    assert any(s["shock"] == -0.10 for s in out["scenarios"])
    crash = next(s for s in out["scenarios"] if s["shock"] == -0.10)
    assert crash["loss"] < 0 and crash["total_after"] < out["total"]


def test_reconcile_detects_hard_diff(seeded_account):
    report = reconcile.compare({"date": "2026-12-02", "cash": 90000.0, "positions": []},
                               push=False)
    assert report["hard_diff"] is True
    assert report["cash_diff"] == pytest.approx(-10000.0)


def test_reconcile_clean_books_pass(seeded_account):
    report = reconcile.compare({"date": "2026-12-02", "cash": 100000.0,
                                "positions": []}, push=False)
    assert report["hard_diff"] is False
    assert report["diff_pct"] == 0.0
