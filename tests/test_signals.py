"""信号引擎测试：四道闸门（价格/资金/持仓/去重）+ 正常生成。

数据源与推送全部打桩，不触网、不推真消息。
"""
import pandas as pd
import pytest

from app import db
from app.engine import signals as engine
from conftest import make_df

CFG = {
    "fees": {"commission": 0.00025, "min_commission": 5.0, "stamp_tax": 0.0005, "slippage": 0.001},
    "data": {"kline_dir": "data/kline"},
    "push": {"channel": "mock"},
}


@pytest.fixture(autouse=True)
def stub_network(monkeypatch):
    """替换行情获取与推送，避免任何真实网络调用。"""
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: _KLINE)
    monkeypatch.setattr(engine.wecom, "push", lambda *a, **k: "mock")
    monkeypatch.setattr(engine.wecom, "init", lambda *a, **k: None)


# 触发双均线金叉的行情：25 根横盘后拉升 +8%（避开 +10% 涨停闸门）
_KLINE = make_df([100.0] * 25 + [108.0])


def _seed_watchlist(code="600519", strategies=("double_ma",)):
    db.add_watchlist(code, "测试股", list(strategies))
    return db.list_watchlist()[-1]["id"]


def test_generate_buy_signal(seeded_account):
    _seed_watchlist()
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 1
    sig = r["generated"][0]
    assert sig["side"] == "buy"
    assert sig["strategy"] == "double_ma"
    assert sig["shares"] >= 100
    # dry_run 不落库
    assert db.list_signals() == []


def test_generate_writes_db_and_keeps_cash(seeded_account):
    _seed_watchlist()
    r = engine.run_signals(CFG, dry_run=False)
    assert len(r["generated"]) == 1
    rows = db.list_signals()
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    # 信号不入账：现金不变
    assert db.get_cash() == seeded_account


def test_gate_dedup_skips_second_signal(seeded_account):
    _seed_watchlist()
    engine.run_signals(CFG, dry_run=False)
    r = engine.run_signals(CFG, dry_run=False)
    assert len(r["generated"]) == 0
    assert any("当日已推送过" in s["reason"] for s in r["skipped"])


def test_gate_bad_price_skipped(seeded_account, monkeypatch):
    _seed_watchlist()
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([0.0] * 30))
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 0
    assert any("价格异常" in s["reason"] for s in r["skipped"])


def test_gate_insufficient_cash_skipped(seeded_account, monkeypatch):
    _seed_watchlist()
    db.set_cash(100.0)  # 现金不足一手
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 0
    assert any("资金不足" in s["reason"] for s in r["skipped"])


def test_gate_sell_without_position_skipped(seeded_account, monkeypatch):
    wid = _seed_watchlist()
    # 布林均值回归反弹到位 → 卖信号，但无持仓 → 跳过
    db.update_watchlist(wid, strategies=["boll_mr"])
    closes = [50.0] * 30 + [40.0, 49.0, 50.0]  # 深跌反弹回中轨 → 最后一根卖
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 0
    assert any("无持仓" in s["reason"] for s in r["skipped"])


def test_sell_signal_caps_shares_at_position(seeded_account, monkeypatch):
    # 有持仓时卖信号应建议卖出全部持仓
    wid = _seed_watchlist()
    db.add_trade(None, "600519", "buy", 50.0, 300, 5.0)
    db.update_watchlist(wid, strategies=["boll_mr"])
    closes = [50.0] * 30 + [40.0, 49.0, 50.0]
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    r = engine.run_signals(CFG, dry_run=True)
    sells = [g for g in r["generated"] if g["side"] == "sell"]
    assert sells and sells[0]["shares"] == 300


def test_disabled_watchlist_not_scanned(seeded_account):
    db.add_watchlist("600519", "测试股", ["double_ma"], enabled=0)
    r = engine.run_signals(CFG, dry_run=True)
    assert r["generated"] == []
    assert r["watch"] == 0


# ---------- 涨跌停/停牌过滤 ----------

def test_limit_up_blocks_buy_signal(seeded_account, monkeypatch):
    # 主板股涨停（昨收 10 → 涨停 11）：买入信号被过滤
    wid = _seed_watchlist(strategies=("double_ma",))
    closes = [10.0] * 25 + [11.0]  # 大涨触发金叉 + 恰好涨停
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    r = engine.run_signals(CFG, dry_run=True)
    assert r["generated"] == []
    assert any("涨停" in s["reason"] for s in r["skipped"])


def test_limit_down_blocks_sell_signal(seeded_account, monkeypatch):
    # 持有仓位 + 主板跌停（-10%）：死叉卖出信号被过滤
    wid = _seed_watchlist(code="600519", strategies=("double_ma",))
    db.add_trade(None, "600519", "buy", 100.0, 300, 5.0)
    closes = [100.0] * 25 + [90.0]  # 大跌至跌停，MA5 下穿 MA20
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    r = engine.run_signals(CFG, dry_run=True)
    assert r["generated"] == []
    assert any("跌停" in s["reason"] for s in r["skipped"])


def test_etf_not_filtered_by_limit(seeded_account, monkeypatch):
    # ETF 不做涨跌停强制过滤
    wid = _seed_watchlist(code="513530", strategies=("double_ma",))
    closes = [1.0] * 25 + [1.1]
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 1
    assert not any("涨停" in s["reason"] for s in r["skipped"])


def test_spot_limit_up_blocks_buy(seeded_account, monkeypatch):
    # 盘中实时价涨停（昨收 50 → 实时 55，+10%）：唐奇安突破买入被过滤
    wid = _seed_watchlist(code="600519", strategies=("donchian",))
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([50.0] * 30))
    monkeypatch.setattr(engine.AkShareSource, "get_spots", _spot_fake(55.0, 50.0))
    r = engine.run_signals(CFG, dry_run=True, spot_mode=True)
    assert r["generated"] == []
    assert any("涨停" in s["reason"] for s in r["skipped"])


# ---------- 盘中轮询（spot_mode） ----------

def _spot_fake(price, prev_close=1.0):
    """构造 get_spots 的替换方法：按调用时的 code 回填。"""
    def _fake(self, codes):
        code = codes[0] if codes else "600519"
        return {code: {"name": "测试", "price": price, "prev_close": prev_close, "change_pct": 0.0}}
    return _fake


def test_spot_mode_uses_intraday_price(seeded_account, monkeypatch):
    # 历史 30 根平稳（qfq 昨收 50），盘中实时价深跌 → 跌破布林下轨，信号价 = 实时价
    wid = _seed_watchlist(strategies=("boll_mr",))
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([50.0] * 30))
    monkeypatch.setattr(engine.AkShareSource, "get_spots", _spot_fake(40.0, 50.0))
    r = engine.run_signals(CFG, dry_run=True, spot_mode=True)
    assert len(r["generated"]) == 1
    assert r["generated"][0]["price"] == pytest.approx(40.0)


def test_spot_mode_adjusts_for_dividend_adjustment(seeded_account, monkeypatch):
    """复权口径统一：qfq 昨收 50，未复权昨收 100（10 送 10 后的口径差）→ 实时价应翻倍对齐。"""
    wid = _seed_watchlist(strategies=("boll_mr",))
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([50.0] * 30))
    # 未复权昨收 100，实时价 80 → 折算 qfq 口径 = 80 × (50/100) = 40
    monkeypatch.setattr(engine.AkShareSource, "get_spots", _spot_fake(80.0, 100.0))
    r = engine.run_signals(CFG, dry_run=True, spot_mode=True)
    assert len(r["generated"]) == 1
    assert r["generated"][0]["price"] == pytest.approx(40.0)


def test_spot_mode_suspended_price_skipped(seeded_account, monkeypatch):
    # 停牌/无实时价 → 跳过且不落库
    wid = _seed_watchlist(strategies=("boll_mr",))
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([50.0] * 30))
    monkeypatch.setattr(engine.AkShareSource, "get_spots", lambda self, codes: {})
    r = engine.run_signals(CFG, dry_run=False, spot_mode=True)
    assert r["generated"] == []
    assert any("实时价" in s["reason"] for s in r["skipped"])
    assert db.list_signals() == []

def test_gate_dedup_ignored_allows_regenerate(seeded_account):
    """忽略后当日可再次生成：去重只挡未处理的 pending 信号。"""
    _seed_watchlist()
    r1 = engine.run_signals(CFG, dry_run=False)
    assert len(r1["generated"]) == 1
    db.set_signal_status(r1["generated"][0]["id"], "ignored")
    r2 = engine.run_signals(CFG, dry_run=False)
    assert len(r2["generated"]) == 1                  # 忽略后重新提醒
    # 新信号未处理时，再扫描不重复生成
    r3 = engine.run_signals(CFG, dry_run=False)
    assert r3["generated"] == []
    assert any("当日已推送过" in s["reason"] for s in r3["skipped"])


# ---------- 信号过期（3 个交易日未跟随自动归档） ----------

from datetime import datetime, timedelta


def _add_pending_days_ago(code, days, strategy="double_ma"):
    """直接插一条 N 天前创建的 pending 信号（绕过当日去重）。"""
    with db.db() as c:
        c.execute(
            "INSERT INTO signal(code,name,side,strategy,reason,ref_price,suggest_shares,created_at,status)"
            " VALUES(?,?,?,?,?,?,?,?, 'pending')",
            (code, "测试股", "buy", strategy, "测试", 10.0, 100,
             (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")),
        )


def test_expire_stale_signals_by_calendar(tmp_path, seeded_account):
    """自定义日历：信号日之后 3 个完整交易日 → 过期。"""
    days = [(datetime.now() - timedelta(days=n)).strftime("%Y-%m-%d") for n in range(2, 12)]
    cal = tmp_path / "cal.txt"
    cal.write_text("\n".join(days), encoding="utf-8")
    _add_pending_days_ago("600519", 9)      # 日历内：之后有 ≥3 个交易日
    _add_pending_days_ago("600000", 3)      # 日历内：之后仅 1 个交易日
    n = db.expire_stale_signals(calendar_path=str(cal))
    assert n == 1
    statuses = {s["code"]: s["status"] for s in db.list_signals()}
    assert statuses["600519"] == "expired"
    assert statuses["600000"] == "pending"


def test_expire_fallback_to_natural_days(seeded_account):
    """日历缺失时退化：自然日 ≥5 天过期。"""
    _add_pending_days_ago("600519", 7)
    _add_pending_days_ago("600000", 2)
    n = db.expire_stale_signals(calendar_path="data/__no_such_cal__.txt")
    assert n == 1
    statuses = {s["code"]: s["status"] for s in db.list_signals()}
    assert statuses["600519"] == "expired"
    assert statuses["600000"] == "pending"


def test_today_signals_never_expire(seeded_account):
    """当日信号不参与过期（当日 K 线未走完）。"""
    _seed_watchlist()
    engine.run_signals(CFG, dry_run=False)      # 今日信号
    assert db.expire_stale_signals(calendar_path="data/__no_such_cal__.txt") == 0
    assert db.list_signals("pending")


# ---------- 合并推送：同标的同向多策略只推一条 ----------

def test_merged_push_single_message_for_multi_strategies(seeded_account, monkeypatch):
    """同一标的同时触发两个买入策略 → 落 2 条信号、只推送 1 条。"""
    calls = []
    monkeypatch.setattr(engine.wecom, "push", lambda title, content, **k: calls.append((title, content)) or "mock")
    # 双均线 + 唐奇安都被同一根大阳线触发金叉/突破
    closes = [100.0] * 25 + [108.0]
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    wid = _seed_watchlist(code="600519", strategies=("double_ma", "donchian"))
    r = engine.run_signals(CFG, dry_run=False)
    assert len(r["generated"]) == 2                          # 两条信号落库
    assert db.list_signals("pending").__len__() == 2
    assert len(calls) == 1                                   # 只推送一条
    body = calls[0][1]
    assert "2 个策略共振" in body
    assert "双均线交叉" in body and "唐奇安通道突破" in body


def test_single_strategy_push_unaffected(seeded_account, monkeypatch):
    """单策略触发时推送文案仍是单条且含建议量。"""
    calls = []
    monkeypatch.setattr(engine.wecom, "push", lambda title, content, **k: calls.append((title, content)) or "mock")
    _seed_watchlist()
    r = engine.run_signals(CFG, dry_run=False)
    assert len(r["generated"]) == 1
    assert len(calls) == 1
    assert "共振" not in calls[0][1]
    assert "建议" in calls[0][1]


# ---------- 盘中极端涨跌防护（159107 异常价案例） ----------

class _FakeSource:
    """按需返回固定实时快照的数据源桩。"""
    def __init__(self, spot):
        self._spot = spot

    def get_spots(self, codes):
        return {c: self._spot for c in codes}


def test_intraday_extreme_move_skipped(seeded_account, monkeypatch):
    """盘中 |涨跌幅| 超阈值（默认 15%）的价格不生成信号（159107 异常价防护）。"""
    _seed_watchlist()
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([100.0] * 26))
    monkeypatch.setattr(engine, "AkShareSource",
                        lambda *a, **k: _FakeSource({"price": 120.0, "prev_close": 100.0,
                                                     "change_pct": 20.0}))
    r = engine.run_signals(CFG, dry_run=True, spot_mode=True)
    assert not r["generated"]
    assert any("超阈值" in s["reason"] for s in r["skipped"])


def test_intraday_normal_move_generates(seeded_account, monkeypatch):
    """盘中正常涨幅（8%）不受防护影响：横盘后当日拉升，双均线金叉照常触发。"""
    _seed_watchlist()
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([100.0] * 26))
    monkeypatch.setattr(engine, "AkShareSource",
                        lambda *a, **k: _FakeSource({"price": 108.0, "prev_close": 100.0,
                                                     "change_pct": 8.0}))
    r = engine.run_signals(CFG, dry_run=True, spot_mode=True)
    assert len(r["generated"]) == 1


# ---------- 触发频次统计（信号通胀体检） ----------

def test_signal_frequency_stats(seeded_account):
    """按策略×标的聚合触发次数与覆盖天数（含忽略状态）。"""
    db.add_signal("600519", "测试股", "buy", "double_ma", "r1", 100.0, 100)
    db.add_signal("600519", "测试股", "buy", "double_ma", "r2", 100.0, 100)
    db.add_signal("600519", "测试股", "sell", "macd", "r3", 100.0, 100)
    rows = db.signal_frequency(30)
    agg = {(r["strategy"], r["code"]): r for r in rows}
    assert agg[("double_ma", "600519")]["n"] == 2
    assert agg[("double_ma", "600519")]["day_cnt"] == 1     # 同日两条
    assert agg[("macd", "600519")]["n"] == 1


# ---------- 现金滚动扣减（多标的同日买入不重复用同一份现金） ----------

def test_cash_reserved_across_codes(seeded_account, monkeypatch):
    """两个标的同日都触发买入：第二个只能按剩余现金估股数，不足一手则跳过。"""
    _seed_watchlist(code="600519", strategies=("double_ma",))
    _seed_watchlist(code="600000", strategies=("double_ma",))
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 1                     # 现金 10 万只够一只满仓
    first = r["generated"][0]
    assert first["shares"] == pytest.approx(900)
    reason = next(s["reason"] for s in r["skipped"] if s["code"] != first["code"])
    assert "资金不足" in reason and "本轮其它信号已占用" in reason


def test_same_code_strategies_share_one_slot(seeded_account, monkeypatch):
    """同标的两个策略是备选，不互相挤占现金（各自都按全额估股数）。"""
    closes = [100.0] * 25 + [108.0]
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    _seed_watchlist(code="600519", strategies=("double_ma", "donchian"))
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 2
    assert {g["shares"] for g in r["generated"]} == {900}


def test_dry_run_also_reserves(seeded_account, monkeypatch):
    """预览与实扫同一套口径：dry_run 也要按轮次扣减，否则预览出的建议量合计会超现金。"""
    _seed_watchlist(code="600519", strategies=("double_ma",))
    _seed_watchlist(code="600000", strategies=("double_ma",))
    r = engine.run_signals(CFG, dry_run=True)
    total = sum(g["price"] * g["shares"] for g in r["generated"])
    assert total <= seeded_account


# ---------- 局部数据过期 ----------

def test_stale_kline_skipped(seeded_account, monkeypatch):
    """本地缓存过期且补拉失败：跳过并给出原因，绝不用旧 K 线出信号。"""
    from app.datasource.kline_store import StaleDataError
    _seed_watchlist(strategies=("double_ma",))

    def boom(*a, **k):
        raise StaleDataError("600519 最新 K 线 2026-11-10 早于应有交易日 2026-11-20（停牌或数据源滞后）")
    monkeypatch.setattr(engine, "get_or_fetch", boom)
    r = engine.run_signals(CFG, dry_run=True)
    assert r["generated"] == []
    assert any("K线过期" in s["reason"] and "2026-11-20" in s["reason"] for s in r["skipped"])


# ---------- 盘中合成 K 线：真实 OHLC / 覆盖今日半根 / 复权对齐 ----------

def test_merge_spot_bar_uses_real_ohlc():
    today = pd.Timestamp.now().normalize()
    dates = list(pd.bdate_range("2025-01-01", periods=3)) + [today]
    df = make_df([10.0, 11.0, 12.0, 13.0], dates=dates)   # 今日已有的半根 close=13
    info = {"price": 15.0, "prev_close": 12.0, "open": 14.0,
            "high": 15.5, "low": 13.8, "volume": 5000}
    out, spot = engine._merge_spot_bar(df, info, today)
    assert spot == pytest.approx(15.0)
    assert len(out) == 4                                  # 覆盖今日半根，不新增一行
    bar = out.iloc[-1]
    assert [bar["open"], bar["high"], bar["low"], bar["close"]] == [14.0, 15.5, 13.8, 15.0]


def test_merge_spot_bar_falls_back_when_ohlc_missing():
    """盘前/接口缺字段时（open/high/low 为 0）退化为现价，不产生 0 值 K 线。"""
    today = pd.Timestamp.now().normalize()
    df = make_df([10.0, 12.0], dates=list(pd.bdate_range("2025-01-01", periods=2)))
    out, _ = engine._merge_spot_bar(df, {"price": 13.0, "prev_close": 12.0}, today)
    bar = out.iloc[-1]
    assert [bar["open"], bar["high"], bar["low"], bar["close"]] == [13.0, 13.0, 13.0, 13.0]


def test_merge_spot_bar_applies_qfq_factor_to_all_prices():
    """除权口径：未复权昨收 24、qfq 昨收 12 → 因子 0.5，OHLC 全部折算。"""
    today = pd.Timestamp.now().normalize()
    df = make_df([10.0, 12.0], dates=list(pd.bdate_range("2025-01-01", periods=2)))
    info = {"price": 30.0, "prev_close": 24.0, "open": 28.0, "high": 31.0, "low": 27.0}
    out, spot = engine._merge_spot_bar(df, info, today)
    bar = out.iloc[-1]
    assert spot == pytest.approx(15.0)
    assert [round(float(bar[c]), 2) for c in ("open", "high", "low", "close")] == [14.0, 15.5, 13.5, 15.0]


# ---------- 现金滚动扣减（多标的同日买入不重复用同一份现金） ----------

def test_cash_reserved_across_codes(seeded_account, monkeypatch):
    """两个标的同日都触发买入：第二个只能按剩余现金估股数，不足一手则跳过。"""
    _seed_watchlist(code="600519", strategies=("double_ma",))
    _seed_watchlist(code="600000", strategies=("double_ma",))
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 1                     # 现金 10 万只够一只满仓
    first = r["generated"][0]
    assert first["shares"] == pytest.approx(900)
    reason = next(s["reason"] for s in r["skipped"] if s["code"] != first["code"])
    assert "资金不足" in reason and "本轮其它信号已占用" in reason


def test_same_code_strategies_share_one_slot(seeded_account, monkeypatch):
    """同标的两个策略是备选，不互相挤占现金（各自都按全额估股数）。"""
    closes = [100.0] * 25 + [108.0]
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df(closes))
    _seed_watchlist(code="600519", strategies=("double_ma", "donchian"))
    r = engine.run_signals(CFG, dry_run=True)
    assert len(r["generated"]) == 2
    assert {g["shares"] for g in r["generated"]} == {900}


def test_dry_run_also_reserves(seeded_account, monkeypatch):
    """预览与实扫同一套口径：dry_run 也要按轮次扣减，否则预览出的建议量合计会超现金。"""
    _seed_watchlist(code="600519", strategies=("double_ma",))
    _seed_watchlist(code="600000", strategies=("double_ma",))
    r = engine.run_signals(CFG, dry_run=True)
    total = sum(g["price"] * g["shares"] for g in r["generated"])
    assert total <= seeded_account


# ---------- 局部数据过期 ----------

def test_stale_kline_skipped(seeded_account, monkeypatch):
    """本地缓存过期且补拉失败：跳过并给出原因，绝不用旧 K 线出信号。"""
    from app.datasource.kline_store import StaleDataError
    _seed_watchlist(strategies=("double_ma",))

    def boom(*a, **k):
        raise StaleDataError("600519 最新 K 线 2026-11-10 早于应有交易日 2026-11-20（停牌或数据源滞后）")
    monkeypatch.setattr(engine, "get_or_fetch", boom)
    r = engine.run_signals(CFG, dry_run=True)
    assert r["generated"] == []
    assert any("K线过期" in s["reason"] and "2026-11-20" in s["reason"] for s in r["skipped"])


# ---------- 盘中合成 K 线：真实 OHLC / 覆盖今日半根 / 复权对齐 ----------

def test_merge_spot_bar_uses_real_ohlc():
    today = pd.Timestamp.now().normalize()
    dates = list(pd.bdate_range("2025-01-01", periods=3)) + [today]
    df = make_df([10.0, 11.0, 12.0, 13.0], dates=dates)   # 今日已有的半根 close=13
    info = {"price": 15.0, "prev_close": 12.0, "open": 14.0,
            "high": 15.5, "low": 13.8, "volume": 5000}
    out, spot = engine._merge_spot_bar(df, info, today)
    assert spot == pytest.approx(15.0)
    assert len(out) == 4                                  # 覆盖今日半根，不新增一行
    bar = out.iloc[-1]
    assert [bar["open"], bar["high"], bar["low"], bar["close"]] == [14.0, 15.5, 13.8, 15.0]


def test_merge_spot_bar_falls_back_when_ohlc_missing():
    """盘前/接口缺字段时（open/high/low 为 0）退化为现价，不产生 0 值 K 线。"""
    today = pd.Timestamp.now().normalize()
    df = make_df([10.0, 12.0], dates=list(pd.bdate_range("2025-01-01", periods=2)))
    out, _ = engine._merge_spot_bar(df, {"price": 13.0, "prev_close": 12.0}, today)
    bar = out.iloc[-1]
    assert [bar["open"], bar["high"], bar["low"], bar["close"]] == [13.0, 13.0, 13.0, 13.0]


def test_merge_spot_bar_applies_qfq_factor_to_all_prices():
    """除权口径：未复权昨收 24、qfq 昨收 12 → 因子 0.5，OHLC 全部折算。"""
    today = pd.Timestamp.now().normalize()
    df = make_df([10.0, 12.0], dates=list(pd.bdate_range("2025-01-01", periods=2)))
    info = {"price": 30.0, "prev_close": 24.0, "open": 28.0, "high": 31.0, "low": 27.0}
    out, spot = engine._merge_spot_bar(df, info, today)
    bar = out.iloc[-1]
    assert spot == pytest.approx(15.0)
    assert [round(float(bar[c]), 2) for c in ("open", "high", "low", "close")] == [14.0, 15.5, 13.5, 15.0]


# ---------- 一键忽略 ----------

def test_ignore_all_pending_clears_only_pending(seeded_account):
    """一键忽略：只清 pending，已忽略/已跟随的不受影响。"""
    db.add_signal("600519", "测试股", "buy", "double_ma", "r", 100.0, 100)
    db.add_signal("000001", "平安银行", "buy", "macd", "r", 10.0, 100)
    db.add_signal("000002", "万科A", "sell", "rsi", "r", 10.0, 100)
    first_id = db.list_signals("pending")[0]["id"]
    db.set_signal_status(first_id, "ignored")          # 先人工忽略一条

    n = db.ignore_all_pending()
    assert n == 2                                     # 剩余 2 条 pending 被清
    assert db.list_signals("pending") == []
    ignored = [s for s in db.list_signals() if s["status"] == "ignored"]
    assert len(ignored) == 3


def test_api_ignore_all_endpoint(seeded_account):
    from app.web import app as webapp
    db.add_signal("600519", "测试股", "buy", "double_ma", "r", 100.0, 100)
    d = webapp.api_signals_ignore_all()
    assert d["ok"] and d["ignored"] >= 1
    assert db.list_signals("pending") == []
    d2 = webapp.api_signals_ignore_all()
    assert d2["ignored"] == 0                         # 无待处理时为 0
