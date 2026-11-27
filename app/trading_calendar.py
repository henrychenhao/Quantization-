"""交易日历：新浪源 + 本地缓存（data/trade_dates.txt）。

两处消费方：
- `engine/scheduler.py`：判断当天是否交易日（决定 job 是否执行）
- `engine/signals.py`：判断本地 K 线是否已过期（决定要不要强制补拉）

日历缓存缺失、或缓存未覆盖目标日期时自动刷新一次；刷新失败时降级为
「周一至周五都是交易日」——宁可多跑一次，也不要因为日历问题整天不扫描。
"""
import os
from datetime import datetime, time, timedelta

import pandas as pd

CALENDAR_CACHE = os.path.join("data", "trade_dates.txt")


def refresh_trade_calendar() -> list[str]:
    """从新浪拉取交易日历并缓存到本地（覆盖未来年份）。"""
    import akshare as ak

    df = ak.tool_trade_date_hist_sina()
    dates = [d.strftime("%Y-%m-%d") for d in pd.to_datetime(df["trade_date"])]
    os.makedirs(os.path.dirname(CALENDAR_CACHE) or ".", exist_ok=True)
    with open(CALENDAR_CACHE, "w") as f:
        f.write("\n".join(dates))
    return dates


def load_calendar() -> list[str]:
    """读取本地日历（升序）；文件缺失返回空列表。"""
    try:
        with open(CALENDAR_CACHE) as f:
            return sorted(x.strip() for x in f if x.strip())
    except FileNotFoundError:
        return []


def calendar_covering(day) -> list[str]:
    """取覆盖 day 的交易日列表；缓存未覆盖则刷新一次（刷新失败返回已有缓存）。"""
    key = pd.Timestamp(day).strftime("%Y-%m-%d")
    dates = load_calendar()
    if dates and max(dates) >= key:
        return dates
    try:
        return sorted(refresh_trade_calendar())
    except Exception:
        return dates


def is_trade_day(day=None) -> bool:
    """是否交易日。日历不可用（含未覆盖该日期）时退化为「非周末」。"""
    day = day or datetime.now()
    key = pd.Timestamp(day).strftime("%Y-%m-%d")
    dates = calendar_covering(day)
    if dates and max(dates) >= key:
        return key in set(dates)
    return pd.Timestamp(day).weekday() < 5


def in_trading_session(now=None) -> bool:
    """是否处于连续竞价时段（09:30-11:30 / 13:00-15:00）且当天为交易日。

    手动扫描据此决定要不要取实时价：盘中按实时价判断，收盘后按日线判断。
    """
    now = now or datetime.now()
    if not is_trade_day(now):
        return False
    t = now.time()
    return (time(9, 30) <= t <= time(11, 30)) or (time(13, 0) <= t <= time(15, 0))


def prev_trade_day(day=None) -> pd.Timestamp:
    """严格早于 day 的最近一个交易日（收盘后数据的「应有最新一根」）。

    用途：盘中/尾盘扫描时，本地日线最多只可能到**上一个交易日**——
    当天那根要等收盘同步才有。以此判断缓存是否过期，比按自然日数容差
    （春节/国庆长假会误判）可靠。
    """
    day = pd.Timestamp(day or datetime.now()).normalize()
    dates = calendar_covering(day)
    key = day.strftime("%Y-%m-%d")
    if dates:
        before = [d for d in dates if d < key]
        if before:
            return pd.Timestamp(before[-1])
    # 日历不可用：退化为工作日回退（最多 10 天）
    d = day - timedelta(days=1)
    for _ in range(10):
        if d.weekday() < 5:
            return pd.Timestamp(d)
        d -= timedelta(days=1)
    return pd.Timestamp(d)
