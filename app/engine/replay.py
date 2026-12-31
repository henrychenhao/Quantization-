"""信号回放诊断（批次2）：把录制的行情灌回引擎，只比信号不比 PnL。

定位问题的顺序：
- 信号一致、成交不同 → 执行层（滑点/漏单/人工延迟）；
- 信号本身就不同 → 数据层（复权/缺口/实时价）或策略逻辑层。

输入快照格式（JSON，单条或数组）：
{
  "code": "600519",
  "rows": [{"date": "2026-12-01", "open": 10, "high": 11,
            "low": 9.8, "close": 10.5, "volume": 100000}],
  "expected": [{"strategy": "double_ma", "side": "buy"}]
}
"""
from __future__ import annotations

import json

import pandas as pd

from app.strategy import registry


def replay_snapshot(snapshot: dict, cfg: dict | None = None) -> dict:
    """单个快照回放：重算最后一根 K 线信号，与录制时的 expected 比对。"""
    code = str(snapshot.get("code", ""))
    rows = snapshot.get("rows") or []
    expected = snapshot.get("expected") or []
    if not code or len(rows) < 5:
        return {"code": code, "error": "快照缺少 code 或 K 线不足 5 根"}
    try:
        df = pd.DataFrame(rows)
        df.index = pd.DatetimeIndex(pd.to_datetime(df.pop("date")))
        for c in ("open", "high", "low", "close", "volume"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df = df.dropna(subset=["open", "high", "low", "close"])
    except Exception as e:
        return {"code": code, "error": f"K 线解析失败：{e}"}
    if df.empty:
        return {"code": code, "error": "K 线解析后为空"}

    insts = registry.all_strategies()
    expected_map = {str(e.get("strategy")): str(e.get("side") or "")
                    for e in expected if isinstance(e, dict)}
    actual_map = {}
    for sc in expected_map:
        inst = insts.get(sc)
        if inst is None:
            actual_map[sc] = "NO_STRATEGY"
            continue
        try:
            sdf = inst.compute(df)
            i = len(sdf) - 1
            side = inst.signal(sdf, i, {"cash": 1e9, "shares": 0.0,
                                        "avg_cost": 0.0, "last_price": None}) \
                if i >= inst.warmup() else None
            actual_map[sc] = side or ""
        except Exception as e:
            actual_map[sc] = f"ERROR:{type(e).__name__}"
    diffs = [{"strategy": sc, "expected": exp, "actual": actual_map.get(sc)}
             for sc, exp in expected_map.items() if actual_map.get(sc) != exp]
    return {
        "code": code,
        "bars": len(df),
        "last_date": df.index[-1].strftime("%Y-%m-%d"),
        "expected": expected_map,
        "actual": actual_map,
        "diffs": diffs,
        "signal_match": not diffs,
        "diagnosis": ("执行层" if not diffs else "数据层或策略逻辑层"),
    }


def replay_file(path: str, cfg: dict | None = None) -> dict:
    """从 JSON 文件读入一条或多条快照，返回逐条结果与汇总。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        return {"error": f"读取回放文件失败：{e}", "items": []}
    items = data if isinstance(data, list) else [data]
    results = [replay_snapshot(it, cfg) for it in items if isinstance(it, dict)]
    ok = sum(1 for r in results if r.get("signal_match"))
    return {
        "items": results,
        "n": len(results),
        "matched": ok,
        "mismatched": len(results) - ok,
        "conclusion": ("信号一致，差异在执行层" if results and ok == len(results)
                       else "存在信号差异，先查数据与策略逻辑"),
    }
