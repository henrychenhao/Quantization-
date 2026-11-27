"""K 线本地库：区间覆盖 + 新鲜度（min_last）判定 + 过期补拉/报错。"""
import pandas as pd
import pytest

from app.datasource import kline_store as ks
from conftest import make_df


class FakeSource:
    """按需返回固定 K 线，并记录被调用次数。"""

    def __init__(self, df):
        self.df = df
        self.calls = 0

    def get_daily(self, code, start=None, end=None):
        self.calls += 1
        return self.df


@pytest.fixture
def kdir(tmp_path):
    return str(tmp_path / "kline")


# ---------- covers ----------

def test_covers_ignores_freshness_by_default():
    """不传 min_last 时只看区间——回测等「只要历史够长」的场景保持原语义。"""
    df = make_df([10.0] * 5, dates=pd.bdate_range("2025-01-01", periods=5))
    assert ks.covers(df, None, None) is True


def test_covers_rejects_stale_by_min_last():
    # bdate_range 默认跳到工作日：01-01/02/03/06/07，最后一根是 01-07
    df = make_df([10.0] * 5, dates=pd.bdate_range("2025-01-01", periods=5))
    assert ks.covers(df, None, None, min_last="2025-01-07") is True      # 含应有最新一根
    assert ks.covers(df, None, None, min_last="2025-01-08") is False     # 缺下一根


def test_covers_empty_df():
    assert ks.covers(None, None, None, min_last="2025-01-01") is False
    assert ks.covers(pd.DataFrame(), None, None) is False


# ---------- get_or_fetch ----------

def test_fresh_local_not_refetched(kdir):
    """本地已含应有最新一根 → 不触发网络拉取（盘中轮询不刷全量历史）。"""
    ks.save("600000", make_df([10.0] * 5), kdir)
    src = FakeSource(make_df([99.0] * 5))
    df = ks.get_or_fetch("600000", src, kdir, min_last="2025-01-05")
    assert src.calls == 0
    assert float(df["close"].iloc[-1]) == 10.0


def test_stale_local_refetched_once(kdir):
    ks.save("600000", make_df([10.0] * 3), kdir)
    fresh = make_df([10.0] * 5)
    src = FakeSource(fresh)
    df = ks.get_or_fetch("600000", src, kdir, min_last="2025-01-05")
    assert src.calls == 1
    assert len(df) == 5
    assert len(ks.load_local("600000", kdir)) == 5          # 补拉结果已落盘


def test_stale_after_refetch_raises(kdir):
    """补拉后仍过期（停牌/源滞后）→ 显式报错，调用方跳过而不是用旧数据出信号。"""
    src = FakeSource(make_df([10.0] * 3))                   # 数据源也只有 01-03
    with pytest.raises(ks.StaleDataError) as e:
        ks.get_or_fetch("600000", src, kdir, min_last="2025-01-06")
    assert "2025-01-03" in str(e.value) and "2025-01-06" in str(e.value)


def test_no_local_fetches_and_checks(kdir):
    src = FakeSource(make_df([10.0] * 5))
    df = ks.get_or_fetch("600000", src, kdir, min_last="2025-01-05")
    assert src.calls == 1 and len(df) == 5
