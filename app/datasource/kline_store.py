"""K 线本地库：Parquet 按代码分区，pandas 直读直写。

策略：拉一次存一份，日常增量；回测前若本地已覆盖目标区间则直接用，
否则从数据源重新拉取并覆盖更新。备份即拷目录。
"""
import os

import pandas as pd


class StaleDataError(RuntimeError):
    """本地缓存与数据源都没能提供所需最新交易日的数据。

    与「无数据」区分开：无数据可以跳过，过期数据必须显式失败——
    拿三天前的 K 线算出来的信号，比没有信号更危险。
    """


def _path(code: str, kline_dir: str) -> str:
    return os.path.join(kline_dir, f"{code}.parquet")


def load_local(code: str, kline_dir: str) -> pd.DataFrame | None:
    """读取本地 K 线；不存在则返回 None。"""
    p = _path(code, kline_dir)
    if not os.path.exists(p):
        return None
    df = pd.read_parquet(p)
    df.index = pd.to_datetime(df.index)
    return df.sort_index()


def save(code: str, df: pd.DataFrame, kline_dir: str) -> str:
    """落盘（覆盖写）。返回文件路径。"""
    os.makedirs(kline_dir, exist_ok=True)
    p = _path(code, kline_dir)
    df.to_parquet(p)
    return p


def covers(df: pd.DataFrame, start: str | None, end: str | None,
           min_last: pd.Timestamp | str | None = None) -> bool:
    """本地数据是否已覆盖 [start, end] 区间，且最新一根不早于 min_last。

    `min_last` 是**新鲜度**要求（通常传上一个交易日）：只给区间不给新鲜度时，
    `covers(local, None, None)` 恒为真，正是历史上"永远吃旧缓存"的根因。
    """
    if df is None or df.empty:
        return False
    lo, hi = df.index.min(), df.index.max()
    if start and lo > pd.Timestamp(start):
        return False
    if end and hi < pd.Timestamp(end):
        return False
    if min_last is not None and hi < pd.Timestamp(min_last):
        return False
    return True


def _log_fallback(code: str, primary: str, backup: str, err: str) -> None:
    """数据源切换写日志：诊断「信号为何变了」时第一手证据。"""
    from datetime import datetime
    path = os.path.join("logs", "datasource_fallback.log")
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {code} "
                    f"{primary} -> {backup}: {err[:160]}\n")
    except OSError:
        pass


def get_or_fetch(code: str, source, kline_dir: str,
                 start: str | None = None, end: str | None = None,
                 min_last: pd.Timestamp | str | None = None,
                 fallback=None) -> pd.DataFrame:
    """优先复用本地 K 线；不足（含过期）则拉取全量历史并保存，再按区间切片。

    min_last：要求最新一根 K 线不早于该日期。给定时若本地过期会强制补拉一次，
    补拉后仍不满足则抛 StaleDataError（停牌/数据源滞后都走这条路径，调用方
    应跳过该标的而不是拿旧数据出信号）。
    """
    local = load_local(code, kline_dir)
    if covers(local, start, end, min_last):
        df = local
    else:
        try:
            df = source.get_daily(code)      # 全量历史（主源）
        except Exception as e:
            if fallback is None:
                raise
            _log_fallback(code, type(source).__name__, type(fallback).__name__, str(e))
            df = fallback.get_daily(code)    # 备源：新浪挂了切东财，切换写日志
        if not df.empty:
            save(code, df, kline_dir)
    if start:
        df = df[df.index >= start]
    if end:
        df = df[df.index <= end]
    if min_last is not None and not df.empty and df.index.max() < pd.Timestamp(min_last):
        raise StaleDataError(
            f"{code} 最新 K 线 {df.index.max():%Y-%m-%d} 早于应有交易日 "
            f"{pd.Timestamp(min_last):%Y-%m-%d}（停牌或数据源滞后）")
    return df


def refresh(code: str, source, kline_dir: str) -> int:
    """强制全量刷新某标的 K 线（每日收盘数据同步用）。返回根数。"""
    df = source.get_daily(code)
    if not df.empty:
        save(code, df, kline_dir)
    return len(df)