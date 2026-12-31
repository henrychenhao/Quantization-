"""数据体检（批次4）：K 线缺口 / 退市停牌 / 复权跳变 / 新鲜度。

重要口径提示：当前系统使用**前复权** K 线，前复权序列本身包含未来的除权信息，
严格说不适合做 point-in-time 研究。本模块把它标注为已知偏差，而不是假装没有。
体检结果只报告，不自动改数据。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app import db
from app.account import core as account
from app.datasource.kline_store import load_local
from app.trading_calendar import load_calendar, prev_trade_day


def check(cfg: dict, lookback_days: int = 90) -> dict:
    kline_dir = cfg.get("data", {}).get("kline_dir", "data/kline")
    codes = sorted({w["code"] for w in db.list_watchlist()} |
                   set(account.positions().keys()))
    expected = prev_trade_day()
    cal = set(load_calendar())      # 按真实交易日历判缺口，避免把春节/国庆误报
    issues, missing, stale, gaps, jumps = [], [], [], [], []
    checked = 0
    cutoff = datetime.now().timestamp() - lookback_days * 86400
    for code in codes:
        try:
            df = load_local(code, kline_dir)
        except Exception as e:
            issues.append({"code": code, "level": "error",
                           "issue": f"K 线读取失败：{type(e).__name__}"})
            continue
        if df is None or df.empty:
            missing.append(code)
            continue
        checked += 1
        # 新鲜度用全序列最后一根判断：过期数据若先被 lookback 截断就永远检不出来
        if df.index.max() < expected:
            stale.append({"code": code, "last": df.index.max().strftime("%Y-%m-%d"),
                          "expected": expected.strftime("%Y-%m-%d")})
        if df.index.duplicated().any():
            issues.append({"code": code, "level": "error", "issue": "重复交易日"})
        if not df.index.is_monotonic_increasing:
            issues.append({"code": code, "level": "error", "issue": "日期非递增"})
        recent = df[df.index >= datetime.fromtimestamp(cutoff)]
        if len(recent) >= 2 and cal:
            miss = missing_trade_days(recent.index, cal)
            if miss:
                gaps.append({"code": code, "missing_trade_days": miss,
                             "note": "按交易日历检测到缺失交易日（停牌也可能是合法原因）"})
            ret = recent["close"].pct_change()
            if len(ret) > 1:
                mx = ret.abs().max()
                if mx > 0.25:
                    jumps.append({"code": code, "max_move": round(float(mx), 4),
                                  "note": "疑似复权跳变或异常价（A股单日涨跌停一般≤20%）"})
    return {
        "checked": checked, "watchlist": len(codes),
        "expected_last_trade_day": expected.strftime("%Y-%m-%d"),
        "missing": missing, "stale": stale, "gaps": gaps, "jumps": jumps,
        "issues": issues,
        "ok": not (missing or stale or gaps or jumps or issues),
        "known_bias": "前复权数据含未来复权信息，点时间研究需另行处理；本系统仅用于信号与回测参考",
    }


def pd_gap_days(idx) -> list[int]:
    """相邻 K 线的自然日差（保留给诊断用，不用于缺口判定：长假会误报）。"""
    deltas = [(idx[i] - idx[i - 1]).days for i in range(1, len(idx))]
    return deltas or [0]


def missing_trade_days(idx, cal: set[str]) -> int:
    """相邻两根 K 线之间，按交易日历本应有但缺失的交易日数量。"""
    miss = 0
    for a, b in zip(idx[:-1], idx[1:]):
        cur = a + timedelta(days=1)
        while cur < b:
            if cur.strftime("%Y-%m-%d") in cal:
                miss += 1
            cur += timedelta(days=1)
    return miss
