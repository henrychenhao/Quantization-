"""状态观测：把「今天的市场长相」固化成指纹，存起来供日后回溯。

为什么必须存：事后回看 K 线，你只会记得「那天跌了」；
但当时的两融、ETF 流向、政策层级、外部冲击强度，一个月后就查不到了。
不留观测快照，事件库永远只有别人总结的结论，没有你自己的样本。
"""
from app.regime import events as event_store
from app.regime import fingerprint as fp_mod


def default_high_low() -> tuple[float | None, float | None]:
    """取**当前这一轮**的区间高低点，作为回撤与反弹的计算基准。

    历史库入库后，全库 max/min 会变成 6124.04 / 998.23——那是二十年区间的极值，
    用来算今天的回撤毫无意义。正确口径是：最近一个顶部的点位为高点，
    该顶部之后的最低一个底部点位为低点。
    """
    evs = sorted(event_store.list_events(), key=lambda e: e["event_date"])
    tops = [e for e in evs if e["event_type"] == "top" and e.get("price") is not None]
    if not tops:
        return None, None
    last_top = tops[-1]
    high = float(last_top["price"])
    lows = [float(e["price"]) for e in evs
            if e["event_type"] == "bottom" and e.get("price") is not None
            and e["event_date"] > last_top["event_date"]]
    return high, (min(lows) if lows else None)


def build(close: float, high: float | None = None, low: float | None = None,
          change_pct: float | None = None, turnover_yi: float | None = None,
          extra: dict | None = None) -> dict:
    """构造指纹：点位类指标自动算，结构类指标由调用方给出。"""
    fp: dict = {}
    if turnover_yi is not None:
        fp["turnover_yi"] = float(turnover_yi)
    if high:
        fp["drawdown_from_high"] = round((high - close) / high * 100, 2)
    if low:
        fp["rebound_from_low"] = round((close - low) / low * 100, 2)
    for k, v in (extra or {}).items():
        if k in fp_mod.DIMS:
            fp[k] = v
    return fp


def record(obs_date: str, close: float, change_pct: float | None = None,
           turnover_yi: float | None = None, high: float | None = None,
           low: float | None = None, extra: dict | None = None,
           note: str = "") -> dict:
    if high is None or low is None:
        d_high, d_low = default_high_low()
        high = high if high is not None else d_high
        low = low if low is not None else d_low
    fp = build(close, high, low, change_pct, turnover_yi, extra)
    event_store.save_observation(obs_date, close, change_pct, turnover_yi, fp, note)
    return {"obs_date": obs_date, "close": close, "change_pct": change_pct,
            "turnover_yi": turnover_yi, "fingerprint": fp, "note": note,
            "baseline": {"high": high, "low": low}}
