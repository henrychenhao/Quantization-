"""批次1：回测可信度四把锁——真 walk-forward / 台账 / MC / 敏感性 / PBO / DSR。"""
import math

import numpy as np
import pandas as pd
import pytest

from app import db
from app.backtest import validation as V
from app.backtest.engine import Fees
from app.strategy.registry import STRATEGIES
from conftest import make_df


def _wave(n=240):
    return make_df([100.0 + 12.0 * math.sin(i / 9.0) + 0.05 * i for i in range(n)])


# ---------- 参数网格 ----------

def test_candidate_params_keeps_base_and_limits_size():
    cls = STRATEGIES["double_ma"]
    grid = V.candidate_params(cls())
    assert grid
    assert {"short": 5, "long": 20} in grid
    assert len(grid) <= 10
    # 非数值参数原样返回
    class Dummy:
        default_params = {"mode": "a", "flag": True}
    assert V.candidate_params(Dummy()) == [{"mode": "a", "flag": True}]


def test_limit_grid_keeps_last_as_original():
    grid = [{"n": i} for i in range(20)]
    out = V.limit_grid(grid, 5)
    assert len(out) == 5 and out[-1] == {"n": 19}


# ---------- 真 walk-forward ----------

def test_rolling_wf_uses_unseen_test_windows_and_returns_oos():
    df = _wave()
    cls = STRATEGIES["double_ma"]
    wf = V.rolling_walk_forward(df, cls, 100000.0, grid=V.candidate_params(cls()))
    assert wf is not None
    assert wf["n_folds"] >= 2
    for f in wf["folds"]:
        assert f["train_end"] < f["test_start"]
        assert f["test_start"] <= f["test_end"]
    # 测试窗不重叠、按时间递增
    dates = [f["test_start"] for f in wf["folds"]]
    assert dates == sorted(dates) and len(dates) == len(set(dates))
    assert wf["oos"]["n_trades"] >= 0
    assert isinstance(wf["oos"]["total_return"], float)
    assert len(wf["oos_equity"]) >= 2


def test_rolling_wf_short_series_returns_none():
    cls = STRATEGIES["double_ma"]
    assert V.rolling_walk_forward(_wave(30), cls, 100000.0) is None


def test_param_stability_reports_jumps():
    df = _wave()
    cls = STRATEGIES["double_ma"]
    wf = V.rolling_walk_forward(df, cls, 100000.0)
    assert wf is not None
    assert "short" in wf["param_stability"]
    assert 0.0 <= wf["param_stability"]["short"]["max_jump"] < 100.0


# ---------- 试验台账 ----------

def test_trial_ledger_records_and_counts():
    tid = db.add_trial("600519", "double_ma", {"short": 5},
                       {"sharpe": 1.2, "total_return": 0.1}, [0.01, -0.02])
    assert tid > 0
    assert db.trial_count() == 1
    assert db.trial_count("double_ma") == 1
    assert db.trial_count("grid") == 0
    rows = db.list_trials(10, "double_ma")
    assert rows[0]["code"] == "600519"
    assert db.trial_return_series("double_ma") == [[0.01, -0.02]]


def test_effective_trials_discounts_correlated_trials():
    idx = pd.bdate_range("2025-01-01", periods=50)
    a = pd.Series([0.01 * ((i % 3) - 1) for i in range(50)], index=idx)
    same = a.copy()
    other = pd.Series([0.02 * ((i % 7) - 3) for i in range(50)], index=idx)
    assert V.effective_trials([a]) == 1.0
    assert V.effective_trials([a, same]) < 1.5
    assert V.effective_trials([a, other]) > 1.5


# ---------- Monte Carlo ----------

def test_monte_carlo_returns_lower_quantiles():
    from conftest import make_df
    from app.backtest.engine import run_backtest
    cls = STRATEGIES["double_ma"]
    inst = cls()
    res = run_backtest(inst.compute(_wave()), inst, 100000.0, Fees(), code="TEST")
    mc = V.monte_carlo(res, n_sim=200)
    assert mc is not None
    assert mc["n_sim"] == 200 and mc["n_rounds"] >= 1
    assert mc["mdd_p05"] <= mc["mdd_median"] <= 0
    assert mc["ret_p05"] <= mc["ret_median"]
    assert 0.0 <= mc["prob_loss"] <= 1.0


def test_monte_carlo_none_without_rounds():
    res = type("R", (), {"trades": []})()
    assert V.monte_carlo(res) is None


# ---------- 参数敏感性 ----------

def test_parameter_sensitivity_detects_fragility():
    df = _wave()
    cls = STRATEGIES["double_ma"]
    sens = V.parameter_sensitivity(df, cls, {"short": 5, "long": 20}, 100000.0)
    assert sens is not None
    assert len(sens["variants"]) == 4
    assert 0.0 <= sens["degraded_ratio"] <= 1.0
    assert isinstance(sens["stable"], bool)


# ---------- PBO / DSR ----------

def test_cscv_pbo_bounds_and_pairs():
    df = _wave()
    cls = STRATEGIES["double_ma"]
    pbo = V.cscv_pbo(df, cls, 100000.0, grid=V.candidate_params(cls()), S=4)
    assert pbo is not None
    assert 0.0 <= pbo["pbo"] <= 1.0
    assert len(pbo["pairs"]) >= 2
    assert pbo["pass"] == (pbo["pbo"] < 0.2)


def test_dsr_penalizes_more_trials_and_short_history():
    r = pd.Series([0.01 if i % 2 else -0.008 for i in range(100)])
    a = V.dsr(1.0, r, 1)
    b = V.dsr(1.0, r, 100)
    assert 0.0 <= b["dsr"] <= a["dsr"] <= 1.0
    assert b["n_trials"] == 100
    assert V.dsr(1.0, r.iloc[:10], 1)["dsr"] == 0.0


# ---------- 汇总 ----------

def test_deep_validate_has_all_checks():
    df = _wave()
    cls = STRATEGIES["double_ma"]
    val = V.deep_validate(df, cls, 100000.0, code="TEST")
    assert set(val["checks"]) == {
        "walk_forward_oos_positive", "params_stable",
        "monte_carlo_mdd_acceptable", "sensitivity_stable",
        "pbo_below_0_2", "dsr_above_0_95",
    }
    assert val["verdict"] in ("通过", "未通过")
    assert isinstance(val["failed"], list)


# ---------- DSR 退化场景（常数收益 / 非法 Sharpe） ----------

def test_dsr_constant_series_returns_zero_not_nan():
    """长期空仓的常数收益序列，偏度/峰度为 nan，DSR 不能跟着变 nan。"""
    r = pd.Series([0.0] * 60)
    d = V.dsr(0.0, r, 3.0)
    assert math.isfinite(d["dsr"])       # 关键：不能是 nan
    assert d["dsr"] < 0.5
    assert d["pass"] is False


def test_dsr_non_finite_sharpe_returns_zero():
    r = pd.Series(np.random.RandomState(7).normal(0, 0.01, 80))
    for bad in (float("inf"), float("-inf"), float("nan")):
        d = V.dsr(bad, r, 5.0)
        assert d["dsr"] == 0.0
        assert d["pass"] is False


def test_dsr_health_check_passes():
    """修复后，稀疏收益（大量空仓 0）也应给出 0-1 之间的确定数值。"""
    rs = np.random.RandomState(11)
    vals = rs.normal(0.0008, 0.012, 90)
    vals[:70] = 0.0                      # 模拟长期空仓，偏度/峰度接近 nan
    d = V.dsr(0.45, pd.Series(vals), 2.0)
    assert d["dsr"] == d["dsr"]          # 非 nan
    assert 0.0 <= d["dsr"] <= 1.0
