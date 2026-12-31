"""买入前四道硬闸门：位置 / 时点 / 计划 / 现金。

每个用例对应一次真实的亏损：追 5 日涨 38% 的票、开盘冲动、没写卖出条件、
满仓没有现金。闸门必须硬——数据缺失可以 SKIP，但不能静默放行。
"""
import os
from datetime import datetime

import pandas as pd
import pytest

from app import db
from app.account import core as account
from app.engine import buy_gate


# ---------------------------------------------------------------- 工具

def _write_kline(kdir: str, code: str, closes: list[float],
                 end: str = "2026-12-03") -> None:
    os.makedirs(kdir, exist_ok=True)
    n = len(closes)
    idx = pd.bdate_range(end=end, periods=n)
    df = pd.DataFrame({"open": closes, "high": closes, "low": closes,
                       "close": closes, "volume": [100000] * n}, index=idx)
    df.to_parquet(os.path.join(kdir, code + ".parquet"))


def _cfg(kdir: str, **over) -> dict:
    sec = {"enabled": True, "max_run5": 0.20, "enforce_window": True,
           "earliest_entry": "14:30", "require_plan": True, "min_cash_ratio": 0.20}
    sec.update(over)
    return {"data": {"kline_dir": kdir}, "buy_gate": sec}


_HOT = [100.0] * 20 + [102.02, 111.41, 122.49, 125.84, 135.08, 138.02]   # 5 日 +35%
_FLAT = [100.0] * 26

_PLAN = {"stop": 125.6, "deadline": "2026-12-31",
         "invalidate": "Q4 网安业务收入增速低于 10% 则逻辑证伪"}


# ---------------------------------------------------------------- ① 位置闸

def test_position_gate_rejects_after_35pct_run(tmp_path):
    kdir = str(tmp_path / "k")
    _write_kline(kdir, "300454", _HOT)
    res = buy_gate.evaluate("300454", 141.29, 100, cfg=_cfg(kdir),
                            now=datetime(2026, 12, 4, 10, 0))
    g = next(x for x in res["gates"] if x["id"] == "run5")
    assert g["status"] == "reject"
    # 今日 141.29 vs 5 个交易日前（11-27 收 111.41）= +26.8%
    assert g["value"] > 0.25
    assert res["passed"] is False


def test_position_gate_passes_flat_stock(tmp_path):
    kdir = str(tmp_path / "k")
    _write_kline(kdir, "600000", _FLAT)
    res = buy_gate.evaluate("600000", 105.0, 100, cfg=_cfg(kdir),
                            now=datetime(2026, 12, 4, 10, 0))
    g = next(x for x in res["gates"] if x["id"] == "run5")
    assert g["status"] == "pass"
    assert abs(g["value"] - 0.05) < 1e-9


def test_position_gate_boundary_is_inclusive(tmp_path):
    """正好 20% 放行：规则是「超过」才拦，边界不能自己加码。"""
    kdir = str(tmp_path / "k")
    _write_kline(kdir, "600000", _FLAT)
    res = buy_gate.evaluate("600000", 120.0, 100, cfg=_cfg(kdir),
                            now=datetime(2026, 12, 4, 10, 0))
    g = next(x for x in res["gates"] if x["id"] == "run5")
    assert g["status"] == "pass"


def test_position_gate_skips_without_kline(tmp_path):
    """取不到 K 线 → SKIP 并写明未校验，不静默放行也不误杀。"""
    kdir = str(tmp_path / "empty")
    os.makedirs(kdir, exist_ok=True)
    res = buy_gate.evaluate("999999", 10.0, 100, cfg=_cfg(kdir),
                            now=datetime(2026, 12, 4, 10, 0),
                            only=("run5",))
    g = res["gates"][0]
    assert g["status"] == "skip"
    assert "未校验" in g["detail"]
    assert res["verdict"] == "PASS_WITH_SKIP"


def test_strict_on_missing_turns_skip_into_reject(tmp_path):
    kdir = str(tmp_path / "empty")
    os.makedirs(kdir, exist_ok=True)
    res = buy_gate.evaluate("999999", 10.0, 100,
                            cfg=_cfg(kdir, strict_on_missing=True),
                            now=datetime(2026, 12, 4, 10, 0), only=("run5",))
    assert res["passed"] is False


# ---------------------------------------------------------------- ② 时点闸

def test_window_gate_rejects_morning_entry():
    res = buy_gate.evaluate("600000", 10.0, 100, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 4, 10, 0), only=("window",))
    g = res["gates"][0]
    assert g["status"] == "reject"
    assert "14:30" in g["detail"]


def test_window_gate_allows_after_1430():
    res = buy_gate.evaluate("600000", 10.0, 100, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 4, 14, 45), only=("window",))
    assert res["gates"][0]["status"] == "pass"


def test_window_gate_skipped_for_backfill():
    res = buy_gate.evaluate("600000", 10.0, 100, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 4, 10, 0), live=False,
                            only=("window",))
    assert res["gates"][0]["status"] == "skip"


def test_window_gate_skipped_on_weekend():
    res = buy_gate.evaluate("600000", 10.0, 100, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 5, 10, 0), only=("window",))
    assert res["gates"][0]["status"] == "skip"


# ---------------------------------------------------------------- ③ 计划闸

def test_plan_gate_rejects_missing_plan():
    res = buy_gate.evaluate("600000", 140.0, 100, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 4, 15, 0), only=("plan",))
    g = res["gates"][0]
    assert g["status"] == "reject"
    assert "未提供卖出计划" in g["detail"]


def test_plan_gate_accepts_complete_plan():
    res = buy_gate.evaluate("600000", 140.0, 100, plan=_PLAN, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 4, 15, 0), only=("plan",))
    g = res["gates"][0]
    assert g["status"] == "pass"
    assert abs(g["value"] - (140 - 125.6) / 140) < 1e-3      # 风险 10.3%


def test_plan_gate_rejects_stop_above_price():
    plan = {**_PLAN, "stop": 150.0}
    res = buy_gate.evaluate("600000", 140.0, 100, plan=plan, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 4, 15, 0), only=("plan",))
    assert res["gates"][0]["status"] == "reject"
    assert "不低于买入价" in res["gates"][0]["detail"]


def test_plan_gate_rejects_expired_deadline():
    plan = {**_PLAN, "deadline": "2025-01-01"}
    res = buy_gate.evaluate("600000", 140.0, 100, plan=plan, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 4, 15, 0), only=("plan",))
    assert res["gates"][0]["status"] == "reject"
    assert "已过期" in res["gates"][0]["detail"]


@pytest.mark.parametrize("blank", ["", "无", "看情况", "跌了就走", "略"])
def test_plan_gate_rejects_placeholder_invalidate(blank):
    plan = {**_PLAN, "invalidate": blank}
    res = buy_gate.evaluate("600000", 140.0, 100, plan=plan, cfg=_cfg("/tmp"),
                            now=datetime(2026, 12, 4, 15, 0), only=("plan",))
    assert res["gates"][0]["status"] == "reject"


# ---------------------------------------------------------------- ④ 现金闸

def _seed_position(kdir: str, code: str = "600000", cash: float = 90000.0) -> None:
    _write_kline(kdir, code, [10.0] * 30)
    db.add_trade(None, code, "buy", 10.0, 1000, 0.0, note="底仓")
    db.set_cash(cash)


def test_cash_gate_rejects_when_ratio_too_low(tmp_path):
    kdir = str(tmp_path / "k")
    _seed_position(kdir, cash=90000.0)          # 持仓 1 万，总资产 10 万
    res = buy_gate.evaluate("600519", 100.0, 800, cfg=_cfg(kdir),
                            now=datetime(2026, 12, 4, 15, 0), only=("cash",))
    g = res["gates"][0]
    assert g["status"] == "reject"
    assert g["value"] < 0.20


def test_cash_gate_passes_when_room_left(tmp_path):
    kdir = str(tmp_path / "k")
    _seed_position(kdir, cash=90000.0)
    res = buy_gate.evaluate("600519", 100.0, 300, cfg=_cfg(kdir),
                            now=datetime(2026, 12, 4, 15, 0), only=("cash",))
    assert res["gates"][0]["status"] == "pass"


def test_cash_gate_rejects_when_cash_insufficient(tmp_path):
    kdir = str(tmp_path / "k")
    _seed_position(kdir, cash=5000.0)
    res = buy_gate.evaluate("600519", 100.0, 300, cfg=_cfg(kdir),
                            now=datetime(2026, 12, 4, 15, 0), only=("cash",))
    g = res["gates"][0]
    assert g["status"] == "reject"
    assert "现金不足" in g["detail"]


# ---------------------------------------------------------------- 组合与开关

def test_full_check_lists_all_four_reasons(tmp_path):
    kdir = str(tmp_path / "k")
    _write_kline(kdir, "300454", _HOT)
    db.set_cash(92566.83)
    res = buy_gate.evaluate("300454", 141.29, 100, plan=None, cfg=_cfg(kdir),
                            now=datetime(2026, 12, 4, 10, 45))
    assert res["verdict"] == "REJECT"
    assert len(res["gates"]) == 4
    assert len(res["reasons"]) >= 3
    assert any("位置闸" in r for r in res["reasons"])
    assert any("时点闸" in r for r in res["reasons"])


def test_disabled_when_config_has_no_section():
    res = buy_gate.evaluate("300454", 141.29, 100, cfg={"data": {}})
    assert res["verdict"] == "DISABLED"
    assert res["passed"] is True
    assert res["gates"] == []


def test_enabled_false_disables(tmp_path):
    res = buy_gate.evaluate("300454", 141.29, 100,
                            cfg=_cfg(str(tmp_path), enabled=False))
    assert res["verdict"] == "DISABLED"


# ---------------------------------------------------------------- 接入记账

def test_follow_signal_blocked_by_position_gate(tmp_path):
    kdir = str(tmp_path / "k")
    _write_kline(kdir, "300454", _HOT)
    db.set_cash(200000.0)
    sid = db.add_signal("300454", "深信服", "buy", "double_ma", "突破", 141.29, 100)

    with pytest.raises(ValueError) as ei:
        account.follow_signal(sid, 141.29, 100, cfg=_cfg(kdir))
    assert "买入闸门未通过" in str(ei.value)
    assert db.get_signal(sid)["status"] == "pending"

    row = db.list_buy_gate_log(1)[0]
    assert row["verdict"] == "REJECT"
    assert row["source"] == "follow_signal"


def test_follow_signal_override_records_with_trace(tmp_path):
    kdir = str(tmp_path / "k")
    _write_kline(kdir, "300454", _HOT)
    db.set_cash(200000.0)
    sid = db.add_signal("300454", "深信服", "buy", "double_ma", "突破", 141.29, 100)

    res = account.follow_signal(sid, 141.29, 100, cfg=_cfg(kdir),
                                override_reason="券商端已成交，补录")
    assert res["gate"]["verdict"] == "OVERRIDE"
    assert db.get_signal(sid)["status"] == "followed"
    assert db.list_buy_gate_log(1)[0]["verdict"] == "OVERRIDE"


def test_manual_trade_gate_blocks_then_override(tmp_path):
    kdir = str(tmp_path / "k")
    _write_kline(kdir, "300454", _HOT)
    db.set_cash(200000.0)
    now = datetime(2026, 12, 4, 10, 45)

    with pytest.raises(ValueError) as ei:
        account.manual_trade("300454", "buy", 141.29, 100, cfg=_cfg(kdir),
                             gate=True, now=now)
    assert "买入闸门未通过" in str(ei.value)
    assert db.get_cash() == 200000.0           # 未记账，现金未动

    res = account.manual_trade("300454", "buy", 141.29, 100, cfg=_cfg(kdir),
                               gate=True, now=now, override_reason="已成交补录")
    assert res["gate"]["verdict"] == "OVERRIDE"
    assert db.get_cash() < 200000.0


def test_manual_trade_without_gate_flag_is_unchanged(tmp_path):
    """不传 gate=True 时保持旧行为：导入/补录老流水不能因新闸门而失败。"""
    db.set_cash(100000.0)
    res = account.manual_trade("600000", "buy", 10.0, 100)
    assert res["shares"] == 100
    assert "gate" not in res


def test_sell_not_affected_by_gate(tmp_path):
    kdir = str(tmp_path / "k")
    _write_kline(kdir, "300454", _HOT)
    db.set_cash(1000.0)
    db.add_trade(None, "300454", "buy", 100.0, 100, 0.0, note="老仓")
    res = account.manual_trade("300454", "sell", 141.29, 100, cfg=_cfg(kdir),
                               gate=True, now=datetime(2026, 12, 4, 10, 45))
    assert res["side"] == "sell"
    assert "gate" not in res


# ---------------------------------------------------------------- 审计统计

def test_stats_counts_reject_and_override():
    db.add_buy_gate_log("300454", 141.29, 100, "REJECT",
                        reasons=["位置闸"], gates=[{"id": "run5", "status": "reject"}])
    db.add_buy_gate_log("600000", 10.0, 100, "PASS", reasons=[], gates=[])
    db.add_buy_gate_log("600519", 100.0, 100, "OVERRIDE",
                        reasons=["位置闸"], gates=[{"id": "run5", "status": "reject"}])

    st = buy_gate.stats(30)
    assert st["total"] == 3
    assert st["pass"] == 1
    assert st["reject"] == 1
    assert st["override"] == 1
    assert st["pass_rate"] == 0.5
    assert st["by_gate"] == {"run5": 1}

def test_none_cfg_falls_back_to_config_file(tmp_path, monkeypatch):
    """cfg=None 不得当作「已关闭」——必须回退读 config.yaml，否则漏传即静默放行。"""
    p = tmp_path / "config.yaml"
    p.write_text("buy_gate:\n  enabled: true\n  min_cash_ratio: 0.20\n", encoding="utf-8")
    monkeypatch.setattr(buy_gate, "_CONFIG_PATH", str(p))
    res = buy_gate.evaluate("300454", 141.29, 100, cfg=None)
    assert res["verdict"] != "DISABLED"
    assert len(res["gates"]) == 4
    assert res["config_source"] == "config.yaml"


def test_none_cfg_unreadable_config_is_explicit(tmp_path, monkeypatch):
    """配置文件读不到时，结论必须显式说明「本次未拦截」，不能只说未启用。"""
    monkeypatch.setattr(buy_gate, "_CONFIG_PATH", str(tmp_path / "nope.yaml"))
    res = buy_gate.evaluate("300454", 141.29, 100, cfg=None)
    assert res["verdict"] == "DISABLED"
    assert res["config_source"] == "unavailable"
    assert "读取失败" in res["reasons"][0]
    assert "未做任何拦截" in res["reasons"][0]
