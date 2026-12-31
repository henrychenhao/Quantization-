"""批次2：信号状态机 / 幂等 / 四时间戳 / dryrun / 回放诊断。"""
import pytest

from app import db
from app.account import core as account
from app.engine import signal_state as S
from app.engine.replay import replay_snapshot
from conftest import make_df


def _sig(uid="uid-test", dryrun=False, side="buy"):
    sid = db.add_signal_unique("600519", "贵州茅台", side, "double_ma",
                               "测试原因", 10.0, 100, uid, dryrun)
    assert sid is not None
    return sid


# ---------- 状态迁移 ----------

def test_new_to_pushed_to_ack_to_filled():
    sid = _sig()
    assert S.state_of(sid) == "NEW"
    assert S.transition(sid, "PUSHED")
    assert S.transition(sid, "ACK")
    assert S.transition(sid, "FILLED")
    assert S.state_of(sid) == "FILLED"
    assert db.get_signal(sid)["status"] == "followed"


def test_illegal_new_to_filled_is_logged():
    sid = _sig()
    assert not S.transition(sid, "FILLED")
    assert S.state_of(sid) == "NEW"
    assert S.illegal_attempts()[0]["to_state"] == "FILLED"


def test_terminal_state_cannot_move():
    sid = _sig()
    S.transition(sid, "REJECTED")
    assert not S.transition(sid, "PUSHED")
    assert not S.transition(sid, "ACK")
    assert S.state_of(sid) == "REJECTED"


def test_filled_is_terminal():
    sid = _sig()
    S.transition(sid, "PUSHED")
    S.transition(sid, "ACK")
    S.transition(sid, "FILLED")
    assert not S.transition(sid, "ACK")
    assert not S.transition(sid, "REJECTED")


def test_expired_is_terminal():
    sid = _sig()
    assert S.expire(sid)
    assert not S.ack(sid)
    assert S.state_of(sid) == "EXPIRED"


def test_unknown_signal_logs_failure():
    assert not S.ack(99999)
    assert S.illegal_attempts()[0]["signal_id"] == 99999


def test_dryrun_cannot_be_pushed():
    sid = _sig(uid="uid-dry", dryrun=True)
    assert not S.transition(sid, "PUSHED")
    assert S.state_of(sid) == "NEW"
    assert "dryrun" in S.illegal_attempts()[0]["reason"]


def test_four_timestamps_are_recorded():
    sid = _sig()
    S.transition(sid, "PUSHED")
    S.transition(sid, "ACK")
    S.transition(sid, "FILLED")
    row = db.get_signal(sid)
    assert row["created_at"] and row["pushed_at"] and row["acked_at"] and row["filled_at"]
    assert row["created_at"] <= row["pushed_at"] <= row["acked_at"] <= row["filled_at"]


# ---------- 幂等与批量 ----------

def test_add_signal_unique_is_idempotent():
    assert _sig(uid="uid-same") is not None
    assert db.add_signal_unique("600519", "贵州茅台", "buy", "double_ma",
                                "测试原因", 10.0, 100, "uid-same") is None
    assert db.trial_count() == 0  # 台账与信号互不干扰
    assert len(db.list_signals()) == 1


def test_dryrun_signals_hidden_from_default_list():
    _sig(uid="dry-1", dryrun=True)
    _sig(uid="real-1")
    assert len(db.list_signals()) == 1
    assert len(db.list_signals(include_dryrun=True)) == 2


def test_bulk_reject_and_state_stats():
    a, b = _sig("a"), _sig("b")
    S.transition(a, "PUSHED")
    assert S.bulk_transition("REJECTED", "一键忽略") >= 1
    assert S.state_of(a) == "REJECTED" and S.state_of(b) == "REJECTED"
    stats = S.state_stats()
    assert stats["REJECTED"] == 2


# ---------- 成交回填 ----------

def test_follow_signal_auto_acks_then_fills(seeded_account):
    sid = _sig()
    S.transition(sid, "PUSHED")
    out = account.follow_signal(sid, 10.0, 100, 5.0)
    assert out["shares"] == 100
    row = db.get_signal(sid)
    assert row["state"] == "FILLED" and row["acked_at"] and row["filled_at"]


# ---------- 回放诊断 ----------

def test_replay_signal_match_and_diff():
    closes = [10 + (i % 5) for i in range(80)]
    df = make_df(closes)
    rows = [{"date": d.strftime("%Y-%m-%d"), "open": float(r.open),
             "high": float(r.high), "low": float(r.low),
             "close": float(r.close), "volume": float(r.volume)}
            for d, r in df.iterrows()]
    snap = {"code": "600519", "rows": rows,
            "expected": [{"strategy": "double_ma", "side": ""}]}
    out = replay_snapshot(snap)
    assert out["signal_match"] is True
    assert out["diagnosis"] == "执行层"
    snap["expected"][0]["side"] = "buy"
    out2 = replay_snapshot(snap)
    assert out2["signal_match"] is False
    assert out2["diffs"][0]["strategy"] == "double_ma"


def test_replay_short_bars_reports_error():
    assert "error" in replay_snapshot({"code": "600519", "rows": [{"date": "2026-01-01"}]})
