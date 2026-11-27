"""A 股交易规则（涨跌停幅度等）。

集中一处，避免回测与实盘信号引擎各写一份、口径走样：
- `signals.py` 的闸门 2（实盘）与 `backtest/engine.py`（回测）共用本模块。
"""

from app.datasource.base import is_etf


def limit_pct(code: str, name: str = "") -> float | None:
    """涨跌停幅度：主板 10%、创业板/科创板 20%、北交所 30%、ST 5%。

    ETF 等场内基金返回 None 不强制过滤——跨境 ETF、债券 ETF 的涨跌幅制度与
    股票不同（部分无涨跌停或为 10%/20% 混合），按股票规则套会误杀信号。
    """
    if is_etf(code):
        return None
    if code.startswith(("688", "300", "301")):
        return 0.20
    if code.startswith(("8", "4", "92")):
        return 0.30
    if "ST" in (name or "").upper():
        return 0.05
    return 0.10
