"""回测可信度验证：真 walk-forward / 试验台账 / Monte Carlo / 参数敏感性 / PBO / DSR。

这是批次 1 的纯新增模块，不改动撮合引擎与信号逻辑。所有函数都只依赖
传入的 K 线与策略类，调用方负责把结果写进台账或展示在 Web 端。

口径说明（必须坦白，否则数字会被误读）：
- rolling_walk_forward 是真滚动：训练窗内选参数 → 紧邻测试窗验证 → 窗口右移，
  参数不接触未来数据；拼接的样本外净值按各段起点复利连接。
- 拼接段内的回合统计按各段独立账户计算，跨段持仓不结转；这与实盘连续持仓
  不同，因此样本外指标主要用于「策略是否稳定」，不是可交易收益的精确估计。
- Monte Carlo 打乱的是已平仓回合的收益率序列（bootstrap），不含时间相关性，
  用于观察回撤分布的下分位，不是逐日路径模拟。
- CSCV-PBO 把收益序列切成 2S 块、组成 S 对互补半样本；训练半样本选参、
  测试半样本检验排名。块拼接破坏时间连续性，适合检测参数过拟合而非收益预测。
- DSR 采用 Bailey 形式，多重检验门槛按 Bonferroni 近似（sqrt(2 ln N / n)），
  是保守估计；N 应由台账的有效试验数给出，而不是回测次数。
"""
from __future__ import annotations

import math
import random

import numpy as np
import pandas as pd

from app.backtest.engine import Fees, Result, run_backtest
from app.backtest.report import compute_metrics, match_rounds

_SQRT252 = math.sqrt(252.0)


# ---------- 参数网格 ----------

def candidate_params(strategy, max_params: int = 2,
                     scales=(0.8, 1.0, 1.2)) -> list[dict]:
    """从策略默认参数生成小规模候选网格（只扰动数值参数，最多 max_params 个）。

    参数组合数随参数个数指数增长，机构实践要先限制搜索空间；这里最多 3²=9 组，
    并且保留原始参数（全部 scale=1.0）作为对照。
    """
    base = dict(getattr(strategy, "default_params", {}) or {})
    keys = [k for k, v in base.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v != 0]
    keys = keys[:max_params]
    if not keys:
        return [base]
    grid: list[dict] = []
    for k in keys:
        original = base[k]
        vals = []
        for s in scales:
            v = original * s
            if isinstance(original, int):
                v = max(1, int(round(v)))
            else:
                v = round(float(v), 6)
            if v not in vals:
                vals.append(v)
        if not grid:
            grid = [{k: v} for v in vals]
        else:
            grid = [{**g, k: v} for g in grid for v in vals]
    # 原始参数必须存在（被 scales 取整后可能丢失）
    if base not in grid:
        grid.append(base)
    return grid


def limit_grid(grid: list[dict], max_n: int = 9) -> list[dict]:
    """限制候选数：保留原始参数（末尾追加），其余按原顺序截断（避免 Web 端卡死）。"""
    if len(grid) <= max_n:
        return grid
    kept = grid[:max_n - 1]
    return kept + [grid[-1]] if grid[-1] not in kept else kept


def _run(df: pd.DataFrame, strategy_cls, params: dict, capital: float,
         fees: Fees, code: str) -> Result:
    inst = strategy_cls(params)
    return run_backtest(inst.compute(df), inst, capital, fees, code=code)


def _score(m: dict) -> float:
    """训练窗选参目标：夏普优先；无交易/无波动时退化到总收益并施加惩罚。"""
    if m.get("n_trades", 0) == 0:
        return -1e6
    sharpe = float(m.get("sharpe") or 0.0)
    if abs(sharpe) < 1e-9:
        return float(m.get("total_return") or 0.0) - 1e3
    return sharpe


def _concat_oos(segments: list[tuple[pd.Series, pd.Series]], capital: float):
    """把各测试段的净值按起点复利拼接，避免日期重复与收益率跳变。"""
    eq_parts, bm_parts = [], []
    running = capital
    for eq, bm in segments:
        if eq.empty:
            continue
        e0, b0 = float(eq.iloc[0]), float(bm.iloc[0])
        if e0 <= 0 or b0 <= 0:
            continue
        e = eq / e0 * running
        b = bm / b0 * running
        if eq_parts:
            e = e.iloc[1:]
            b = b.iloc[1:]
        eq_parts.append(e)
        bm_parts.append(b)
        running = float(e.iloc[-1])
    if not eq_parts:
        return pd.Series(dtype=float), pd.Series(dtype=float)
    return pd.concat(eq_parts), pd.concat(bm_parts)


# ---------- 1.1 真 walk-forward ----------

def rolling_walk_forward(df: pd.DataFrame, strategy_cls, capital: float,
                         fees: Fees | None = None, code: str = "",
                         folds: int = 4, test_ratio: float = 0.15,
                         min_train: int = 60,
                         grid: list[dict] | None = None) -> dict | None:
    """滚动重训样本外验证：每折只在训练段选参，测试段紧随其后且不重叠。

    返回 None 表示数据不足；否则含逐折参数/指标、拼接样本外指标与参数稳定性。
    """
    fees = fees or Fees()
    n = len(df)
    if folds < 2 or n < min_train + folds * 5:
        return None
    test_len = max(5, int(n * test_ratio))
    start = max(min_train, n - folds * test_len)
    if start + folds * test_len > n:
        test_len = max(5, (n - start) // folds)
    grid = limit_grid(grid or candidate_params(strategy_cls()))
    if not grid:
        return None

    fold_rows: list[dict] = []
    segments: list[tuple[pd.Series, pd.Series]] = []
    oos_trades: list[tuple] = []
    running = capital
    for i in range(folds):
        tr = df.iloc[:start + i * test_len]
        te = df.iloc[start + i * test_len:start + (i + 1) * test_len]
        if len(te) < 5 or len(tr) < min_train:
            break
        scored = []
        for p in grid:
            r = _run(tr, strategy_cls, p, capital, fees, code)
            scored.append((_score(compute_metrics(r, capital)), p))
        best_score, best_p = max(scored, key=lambda x: x[0])
        r_test = _run(te, strategy_cls, best_p, running, fees, code)
        m_test = compute_metrics(r_test, running)
        segments.append((r_test.equity, r_test.benchmark_equity))
        oos_trades.extend(r_test.trades)
        running = float(r_test.equity.iloc[-1])
        fold_rows.append({
            "fold": i + 1,
            "train_end": tr.index[-1].strftime("%Y-%m-%d"),
            "test_start": te.index[0].strftime("%Y-%m-%d"),
            "test_end": te.index[-1].strftime("%Y-%m-%d"),
            "params": dict(best_p),
            "train_score": round(best_score, 4),
            "test_total_return": m_test["total_return"],
            "test_sharpe": m_test["sharpe"],
            "test_max_drawdown": m_test["max_drawdown"],
            "n_trades": m_test["n_trades"],
        })

    if len(fold_rows) < 2:
        return None
    eq, bm = _concat_oos(segments, capital)
    if eq.empty:
        return None
    res = Result(
        code=code, strategy=getattr(strategy_cls, "code", "custom"),
        start=eq.index[0], end=eq.index[-1],
        equity=eq, benchmark_equity=bm, trades=oos_trades,
    )
    oos = compute_metrics(res, capital)
    stability: dict[str, dict] = {}
    for k in sorted({k for f in fold_rows for k in f["params"]}):
        vals = [float(f["params"][k]) for f in fold_rows if k in f["params"]]
        mean = sum(vals) / len(vals)
        jumps = [abs(vals[i] - vals[i - 1]) / abs(mean)
                 for i in range(1, len(vals)) if abs(mean) > 1e-9]
        stability[k] = {
            "unique": len(set(vals)),
            "max_jump": max(jumps) if jumps else 0.0,
            "stable": len(set(vals)) <= max(2, len(vals) // 2),
        }
    return {
        "folds": fold_rows,
        "n_folds": len(fold_rows),
        "oos": oos,
        "oos_equity": [round(float(v), 2) for v in eq.tolist()],
        "oos_dates": [d.strftime("%Y-%m-%d") for d in eq.index],
        "param_stability": stability,
        "all_params_stable": all(v["stable"] for v in stability.values()),
        "note": "训练窗选参、紧邻测试窗验证；拼接段内账户独立，样本外指标用于稳定性判断",
    }


# ---------- 1.4 Monte Carlo ----------

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def monte_carlo(res: Result, n_sim: int = 1000, seed: int = 7) -> dict | None:
    """回合收益 bootstrap：观察最大回撤与收益的下 5% 分位（保守场景）。"""
    rounds, _ = match_rounds(res.trades)
    rets = [float(r["ret"]) for r in rounds if -1.0 < r["ret"] < 10.0]
    if len(rets) < 3 or n_sim < 10:
        return None
    rng = random.Random(seed)
    mdds, totals = [], []
    k = len(rets)
    for _ in range(n_sim):
        sample = [rets[rng.randrange(k)] for _ in range(k)]
        eq = 1.0
        peak = 1.0
        worst = 0.0
        for r in sample:
            eq *= (1.0 + r)
            peak = max(peak, eq)
            worst = min(worst, eq / peak - 1.0)
        mdds.append(worst)
        totals.append(eq - 1.0)
    mdds.sort()
    totals.sort()
    i5 = max(0, int(len(mdds) * 0.05) - 1)
    return {
        "n_sim": n_sim,
        "n_rounds": k,
        "mdd_p05": mdds[i5],          # 5% 分位（更差的那一端）
        "mdd_median": mdds[len(mdds) // 2],
        "ret_p05": totals[i5],
        "ret_median": totals[len(totals) // 2],
        "prob_loss": sum(1 for x in totals if x <= 0) / len(totals),
    }


def parameter_sensitivity(df: pd.DataFrame, strategy_cls, params: dict,
                          capital: float, fees: Fees | None = None,
                          code: str = "") -> dict | None:
    """每个数值参数单独 ±20% 扰动：收益/夏普是否坍塌。"""
    fees = fees or Fees()
    base_p = dict(params)
    numeric = [k for k, v in base_p.items()
               if isinstance(v, (int, float)) and not isinstance(v, bool) and v != 0]
    if not numeric:
        return None
    base_m = compute_metrics(_run(df, strategy_cls, base_p, capital, fees, code), capital)
    variants = []
    for k in numeric:
        original = base_p[k]
        for s in (0.8, 1.2):
            v = original * s
            v = max(1, int(round(v))) if isinstance(original, int) else round(float(v), 6)
            p = {**base_p, k: v}
            m = compute_metrics(_run(df, strategy_cls, p, capital, fees, code), capital)
            variants.append({
                "param": k, "value": v,
                "total_return": m["total_return"], "sharpe": m["sharpe"],
                "max_drawdown": m["max_drawdown"],
            })
    base_sharpe = float(base_m["sharpe"])
    degraded = sum(1 for v in variants
                   if v["sharpe"] < base_sharpe * 0.5 or v["total_return"] < 0)
    return {
        "base": {"params": base_p, "total_return": base_m["total_return"],
                 "sharpe": base_sharpe, "max_drawdown": base_m["max_drawdown"]},
        "variants": variants,
        "degraded_ratio": degraded / len(variants) if variants else 0.0,
        "stable": degraded / len(variants) <= 0.34 if variants else False,
        "note": "每个参数单独 ±20% 扰动；超过 1/3 变体坍塌视为不稳定",
    }


# ---------- 1.5 PBO / DSR ----------

def cscv_pbo(df: pd.DataFrame, strategy_cls, capital: float,
             fees: Fees | None = None, code: str = "",
             grid: list[dict] | None = None, S: int = 8) -> dict | None:
    """CSCV 概率回测过拟合：S 对互补半样本，训练选参、测试检验排名。"""
    fees = fees or Fees()
    grid = limit_grid(grid or candidate_params(strategy_cls()))
    if len(grid) < 2:
        return None
    S = max(2, min(16, int(S)))
    # 按行位置切块，保留 DataFrame 的日期索引（np.array_split(df) 会退化成 ndarray）
    bounds = np.linspace(0, len(df), 2 * S + 1).astype(int)
    blocks = [df.iloc[int(bounds[i]):int(bounds[i + 1])] for i in range(2 * S)
              if int(bounds[i + 1]) - int(bounds[i]) >= 5]
    if len(blocks) < 2 * S:
        S = len(blocks) // 2
    if S < 2:
        return None
    logd = []
    for s in range(S):
        test_idx = {s, S + s}
        if len(blocks[s]) < 5 or len(blocks[S + s]) < 5:
            continue
        train_df = pd.concat([b for i, b in enumerate(blocks) if i not in test_idx])
        test_df = pd.concat([blocks[s], blocks[S + s]])
        scored = []
        for p in grid:
            tr = _run(train_df, strategy_cls, p, capital, fees, code)
            te = _run(test_df, strategy_cls, p, capital, fees, code)
            scored.append((_score(compute_metrics(tr, capital)),
                           _score(compute_metrics(te, capital)), p))
        best = max(scored, key=lambda x: x[0])
        below = sum(1 for x in scored if x[1] < best[1])
        rank = below / (len(scored) - 1) if len(scored) > 1 else 0.5
        logd.append({"pair": s + 1, "rank": round(rank, 4),
                     "underperformed": bool(rank < 0.5), "params": best[2]})
    if len(logd) < 2:
        return None
    pbo = sum(1 for x in logd if x["underperformed"]) / len(logd)
    return {
        "pbo": pbo, "S": S, "n_params": len(grid),
        "pairs": logd, "pass": pbo < 0.2,
        "note": "CSCV 训练半样本选参、测试半样本排名；PBO<0.2 才放行",
    }


def effective_trials(return_series: list[pd.Series]) -> float:
    """相关矩阵特征值熵法估计有效试验数：高度相关的试验不应算作独立。"""
    if not return_series:
        return 1.0
    if len(return_series) == 1:
        return 1.0
    mat = pd.concat(return_series, axis=1).corr().fillna(0.0).to_numpy()
    eig = np.clip(np.linalg.eigvalsh(mat), 1e-9, None)
    p = eig / eig.sum()
    entropy = -float((p * np.log(p)).sum())
    return max(1.0, float(math.exp(entropy)))


def dsr(sharpe: float, returns: pd.Series, n_trials: float,
        sr0: float = 0.0) -> dict:
    """Deflated Sharpe Ratio（Bailey 形式，Bonferroni 门槛近似）。"""
    r = returns.dropna()
    n = len(r)
    if n < 20:
        return {"dsr": 0.0, "n_obs": n, "note": "样本不足 20 日，DSR 记为 0", "pass": False}
    if not np.isfinite(float(sharpe)):
        return {"dsr": 0.0, "n_obs": n,
                "note": "Sharpe 非法（inf/nan），DSR 记为 0", "pass": False}
    sr_d = float(sharpe) / _SQRT252
    n_trials = max(1.0, float(n_trials))
    sr0_d = sr0 / _SQRT252 + math.sqrt(2.0 * math.log(n_trials) / n)
    # 常数序列（长期空仓）会让偏度/峰度为 nan，此时按正态处理，避免整条结果变 nan
    skew = float(r.skew()) if r.nunique() > 1 else 0.0
    kurt = float(r.kurt()) if r.nunique() > 1 else 0.0
    skew = 0.0 if not np.isfinite(skew) else skew
    kurt = 0.0 if not np.isfinite(kurt) else kurt
    var = (1.0 - skew * sr_d + (kurt - 1.0) / 4.0 * sr_d ** 2) / (n - 1)
    denom = math.sqrt(var) if var > 1e-12 else 0.0
    if denom == 0.0:
        # 方差退化：不足以做显著性判断，保守记为不通过
        return {"dsr": 0.0, "n_obs": n, "n_trials": n_trials,
                "sr_daily": sr_d, "threshold_daily": sr0_d,
                "skew": skew, "excess_kurtosis": kurt, "z": 0.0, "pass": False,
                "note": "收益方差退化，DSR 记为 0"}
    z = (sr_d - sr0_d) / denom
    val = _norm_cdf(z)
    if not np.isfinite(val):
        val, z = 0.0, 0.0
    return {
        "dsr": val,
        "n_obs": n,
        "n_trials": n_trials,
        "sr_daily": sr_d,
        "threshold_daily": sr0_d,
        "skew": skew,
        "excess_kurtosis": kurt,
        "z": z,
        "pass": bool(val > 0.95),
        "note": "Bonferroni 门槛为保守近似；N 应取台账有效试验数",
    }


# ---------- 汇总 ----------

def deep_validate(df: pd.DataFrame, strategy_cls, capital: float,
                  fees: Fees | None = None, code: str = "",
                  params: dict | None = None, n_trials: float = 1.0,
                  with_pbo: bool = True) -> dict:
    """一次跑齐四把锁，并给出放行结论（不拦截调用方，只给判断）。"""
    fees = fees or Fees()
    params = dict(params or getattr(strategy_cls, "default_params", {}) or {})
    res = _run(df, strategy_cls, params, capital, fees, code)
    metrics = compute_metrics(res, capital)
    # 默认把候选压缩到 6 组：完整 9 组 × 8 对 CSCV 约需 2 分钟，Web 端不可用；
    # 需要更严格估计时可由调用方直接给出更大的 grid 给 cscv_pbo。
    grid = limit_grid(candidate_params(strategy_cls()), 6)
    wf = rolling_walk_forward(df, strategy_cls, capital, fees, code, grid=grid)
    mc = monte_carlo(res)
    sens = parameter_sensitivity(df, strategy_cls, params, capital, fees, code)
    pbo = cscv_pbo(df, strategy_cls, capital, fees, code, grid=grid, S=4) if with_pbo else None
    rets = res.equity.pct_change().dropna()
    d = dsr(metrics["sharpe"], rets, n_trials)
    checks = {
        "walk_forward_oos_positive": bool(wf and wf["oos"]["total_return"] > 0),
        "params_stable": bool(wf and wf["all_params_stable"]),
        "monte_carlo_mdd_acceptable": bool(mc and mc["mdd_p05"] > -0.35),
        "sensitivity_stable": bool(sens and sens["stable"]),
        "pbo_below_0_2": bool(pbo and pbo["pass"]),
        "dsr_above_0_95": bool(d["pass"]),
    }
    return {
        "metrics": metrics,
        "rolling_walk_forward": wf,
        "monte_carlo": mc,
        "sensitivity": sens,
        "cscv_pbo": pbo,
        "dsr": d,
        "checks": checks,
        "verdict": "通过" if all(checks.values()) else "未通过",
        "failed": [k for k, v in checks.items() if not v],
    }
