"""ETF 溢价闸门（闸门 2b）测试：数据层解析/缓存/降级 + 拦截口径。

全部打桩，不触网。重点验三件事：
1. 溢价自算口径不受第三方字段影响，脏行一律丢弃（宁漏不误杀）；
2. 数据源挂了必须 fail-open 且**明确暴露**，不能静默假装过滤过；
3. 只拦买入：溢价对买方是成本，对卖方是收益。
"""
import pytest

from app.datasource import etf_premium as ep
from app.engine import signals as engine


@pytest.fixture(autouse=True)
def clean_cache():
    ep.reset()
    yield
    ep.reset()


def _payload(*rows):
    return {"data": {"total": len(rows), "diff": list(rows)}}


def _row(code, price, iopv, name="某ETF", disc=None):
    r = {"f12": code, "f14": name, "f2": price, "f441": iopv}
    if disc is not None:
        r["f402"] = disc
    return r


# ---------- 解析 ----------

def test_parse_premium_is_self_calculated():
    """溢价 = 现价/iopv - 1，不采信折价率字段。"""
    data = ep._parse(_payload(_row("513530", 1.53, 1.50, disc=-2.0)))
    item = data["513530"]
    assert item["premium"] == pytest.approx(0.02, abs=1e-9)
    assert item["iopv"] == pytest.approx(1.50)
    # 折价率 -2.0 与溢价 +2% 符号相反 → 口径一致，不打冲突标记
    assert "sign_conflict" not in item


def test_parse_drops_dirty_rows():
    """IOPV 缺失/为份额数/溢价超 30% 的行全部丢弃。"""
    data = ep._parse(_payload(
        _row("510300", 4.0, 4.01),          # 正常
        _row("513530", 1.5, -117559862.0),  # f441 返回份额数
        _row("159740", 0.0, 1.0),           # 现价 0（停牌）
        {"f12": "588000", "f2": 1.0, "f441": "-"},   # IOPV 缺失
        _row("512880", 2.0, 1.0),           # 溢价 100% → 必是脏数据
        {"f14": "无代码", "f2": 1.0, "f441": 1.0},
    ))
    assert set(data) == {"510300"}
    assert data["510300"]["premium"] == pytest.approx(4.0 / 4.01 - 1, abs=1e-9)


def test_parse_flags_sign_conflict():
    """折价率与自算溢价同号 → 打标记（不采信任一方，仅留痕排查）。"""
    data = ep._parse(_payload(_row("513530", 1.53, 1.50, disc=2.0)))
    assert data["513530"]["sign_conflict"] is True


def test_parse_empty_payload():
    assert ep._parse({}) == {}
    assert ep._parse({"data": None}) == {}


# ---------- 缓存与降级 ----------

def test_fetch_caches_within_ttl(monkeypatch):
    calls = []

    def fake_once(codes, timeout):
        calls.append(1)
        return {"513530": {"code": "513530", "price": 1.5, "iopv": 1.5, "premium": 0.0}}, None

    monkeypatch.setattr(ep, "_fetch_once", fake_once)
    ep.fetch(["513530"])
    ep.fetch(["513530"])
    assert len(calls) == 1, "TTL 内第二次应命中缓存"


def test_fetch_force_bypasses_cache(monkeypatch):
    calls = []
    monkeypatch.setattr(ep, "_fetch_once",
                        lambda codes, timeout: (calls.append(1) or {"513530": {"premium": 0.0, "price": 1.0, "iopv": 1.0, "code": "513530"}}, None))
    ep.fetch(["513530"])
    ep.fetch(["513530"], force=True)
    assert len(calls) == 2


def test_fetch_all_hosts_down_fails_open(monkeypatch):
    """全 host 失败：返回空、不抛异常、status 带原因。"""
    monkeypatch.setattr(ep, "_fetch_once", lambda codes, timeout: ({}, "push2.eastmoney.com TimeoutError: timed out"))
    assert ep.fetch(["513530"]) == {}
    st = ep.status()
    assert st["available"] is False
    assert "TimeoutError" in st["error"]


def test_fetch_cools_down_after_failure(monkeypatch):
    """失败后 TTL 内不重试——否则盘中每轮扫描都要白等 3 个 host 超时。"""
    calls = []

    def fake_once(codes, timeout):
        calls.append(1)
        return {}, "all hosts down"

    monkeypatch.setattr(ep, "_fetch_once", fake_once)
    ep.fetch(["513530"])
    ep.fetch(["513530"])
    ep.fetch(["513530"])
    assert len(calls) == 1
    assert ep.status()["error"] == "all hosts down"


def test_fetch_keeps_last_good_data_on_failure(monkeypatch):
    """先成功后失败：保留上一轮数据（比空更好），但标记错误。"""
    monkeypatch.setattr(ep, "_fetch_once",
                        lambda codes, timeout: ({"513530": {"code": "513530", "price": 1.5,
                                                     "iopv": 1.5, "premium": 0.0}}, None))
    ep.fetch(["513530"], force=True)
    monkeypatch.setattr(ep, "_fetch_once", lambda codes, timeout: ({}, "boom"))
    data = ep.fetch(["513530"], force=True)
    assert "513530" in data
    assert ep.status()["error"] == "boom"


class _FakeResp:
    status_code = 200

    def json(self):
        return _payload(_row("513530", 1.53, 1.50))


def test_em_falls_back_to_direct(monkeypatch):
    """东财：走环境代理失败 → 同一 host 直连重试（沙箱代理会断连，真实网络通）。"""
    seen = []

    def fake_get(host, codes, timeout, direct=False):
        seen.append((host, direct))
        if not direct:
            raise ConnectionError("ProxyError: RemoteDisconnected")
        return _FakeResp()

    monkeypatch.setattr(ep, "_get", fake_get)
    data, err = ep._fetch_em(["513530"], timeout=1.0)
    assert err is None and "513530" in data
    assert seen == [(ep._HOSTS[0], False), (ep._HOSTS[0], True)]


def test_em_rotates_hosts(monkeypatch):
    """东财：第一个 host 的两种方式都失败 → 换下一个 host。"""
    seen = []

    def fake_get(host, codes, timeout, direct=False):
        seen.append(host)
        if host == ep._HOSTS[0]:
            raise ConnectionError("RemoteDisconnected")
        return _FakeResp()

    monkeypatch.setattr(ep, "_get", fake_get)
    data, err = ep._fetch_em(["513530"], timeout=1.0)
    assert err is None and "513530" in data
    assert seen == [ep._HOSTS[0], ep._HOSTS[0], ep._HOSTS[1]]


def test_parse_xq_maps_fields():
    """雪球 batch → 统一结构；个股 iopv 为 None 必须被丢弃。"""
    payload = {"data": {"items": [
        {"quote": {"symbol": "SH513530", "name": "港股通红利ETF华泰柏瑞",
                   "current": 1.491, "iopv": 1.4947, "premium_rate": -0.25}},
        {"quote": {"symbol": "SH600519", "name": "贵州茅台",
                   "current": 1485.75, "iopv": None, "premium_rate": None}},
    ]}}
    d = ep._parse_xq(payload)
    assert set(d) == {"513530"}
    assert d["513530"]["iopv"] == pytest.approx(1.4947)
    assert d["513530"]["premium"] == pytest.approx(1.491 / 1.4947 - 1, abs=1e-9)
    assert d["513530"]["src"] == "xueqiu"


def test_parse_xq_has_no_sign_conflict():
    """雪球 premium_rate 本身是溢价率，不能拿去和「折价率」做符号校验。"""
    payload = {"data": {"items": [
        {"quote": {"symbol": "SZ159107", "name": "创业板软件ETF富国",
                   "current": 0.588, "iopv": 0.591, "premium_rate": -0.51}},
    ]}}
    d = ep._parse_xq(payload)
    assert "sign_conflict" not in d["159107"]


def test_parse_xq_has_no_sign_conflict():
    """雪球 premium_rate 本身是溢价率，不能拿去和「折价率」做符号校验。"""
    payload = {"data": {"items": [
        {"quote": {"symbol": "SZ159107", "name": "创业板软件ETF富国",
                   "current": 0.588, "iopv": 0.591, "premium_rate": -0.51}},
    ]}}
    d = ep._parse_xq(payload)
    assert "sign_conflict" not in d["159107"]


def test_xq_symbol_prefix():
    assert ep._xq_symbol("513530") == "SH513530"
    assert ep._xq_symbol("159740") == "SZ159740"


def test_fetch_once_switches_source_and_remembers(monkeypatch):
    """雪球挂了 → 用东财；下次仍以雪球为先（不因一次失败永久降级）。"""
    monkeypatch.setattr(ep, "_fetch_xq", lambda c, t: ({}, "雪球 boom"))
    monkeypatch.setattr(ep, "_fetch_em", lambda c, t: (
        {"513530": {"code": "513530", "price": 1.5, "iopv": 1.5, "premium": 0.0}}, None))
    data, err = ep._fetch_once(["513530"], timeout=1.0)
    assert err is None and "513530" in data
    assert ep._pref["name"] == "eastmoney"

    # 下一轮东财成功 → 保持东财为首选
    ep._fetch_once(["513530"], timeout=1.0)
    assert ep._pref["name"] == "eastmoney"

    # 雪球恢复后若东财挂了，应切回雪球
    monkeypatch.setattr(ep, "_fetch_em", lambda c, t: ({}, "东财 boom"))
    monkeypatch.setattr(ep, "_fetch_xq", lambda c, t: (
        {"513530": {"code": "513530", "price": 1.5, "iopv": 1.5, "premium": 0.0}}, None))
    data, err = ep._fetch_once(["513530"], timeout=1.0)
    assert err is None and "513530" in data
    assert ep._pref["name"] == "xueqiu"


def test_fetch_once_all_sources_down_merges_reason(monkeypatch):
    monkeypatch.setattr(ep, "_fetch_xq", lambda c, t: ({}, "雪球 boom"))
    monkeypatch.setattr(ep, "_fetch_em", lambda c, t: ({}, "东财 boom"))
    data, err = ep._fetch_once(["513530"], timeout=1.0)
    assert data == {}
    assert "雪球 boom" in err and "东财 boom" in err


def test_fetch_once_survives_source_exception(monkeypatch):
    """数据源抛异常也不能穿透到扫描主流程。"""
    def boom(c, t):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(ep, "_fetch_xq", boom)
    monkeypatch.setattr(ep, "_fetch_em", lambda c, t: ({}, "东财 boom"))
    data, err = ep._fetch_once(["513530"], timeout=1.0)
    assert data == {}
    assert "unexpected" in err


def test_fetch_filters_by_codes(monkeypatch):
    """只回请求的代码：批量接口可能带回多余行，不能让它们污染结果。"""
    monkeypatch.setattr(ep, "_fetch_once", lambda codes, timeout: ({
        "513530": {"code": "513530", "price": 1.0, "iopv": 1.0, "premium": 0.0},
        "510300": {"code": "510300", "price": 4.0, "iopv": 4.0, "premium": 0.0},
    }, None))
    assert set(ep.fetch(["513530"])) == {"513530"}


def test_fetch_empty_codes_makes_no_request(monkeypatch):
    called = []
    monkeypatch.setattr(ep, "_fetch_once", lambda codes, timeout: called.append(1) or ({}, None))
    assert ep.fetch([]) == {}
    assert called == []


@pytest.mark.parametrize("code,expect", [
    ("513530", "1.513530"), ("515050", "1.515050"),
    ("159740", "0.159740"), ("159107", "0.159107"),
])
def test_secid_market_prefix(code, expect):
    assert ep.secid(code) == expect


# ---------- 跨境判定 ----------

@pytest.mark.parametrize("name,expect", [
    ("港股通红利ETF华泰柏瑞", True),
    ("恒生科技ETF大成", True),
    ("纳指ETF", True),
    ("标普500ETF", True),
    ("创业板软件ETF富国", False),
    ("通信ETF华夏", False),
])
def test_is_cross_border(name, expect):
    assert ep.is_cross_border(name) is expect


# ---------- 闸门口径 ----------

CFG = {"premium": {"max_premium": 0.03, "warn_premium": 0.015}}
PREM_HIGH = {"code": "513530", "price": 1.53, "iopv": 1.50, "premium": 0.02}
PREM_OVER = {"code": "513530", "price": 1.60, "iopv": 1.50, "premium": 0.0667}


def test_gate_blocks_overpriced_buy():
    reason = engine._premium_block("buy", PREM_OVER, CFG)
    assert reason and "溢价" in reason and "超上限" in reason


def test_gate_lets_buy_through_under_threshold():
    assert engine._premium_block("buy", PREM_HIGH, CFG) is None


def test_gate_never_blocks_sell():
    """溢价高对卖方是好事，绝不拦卖出。"""
    assert engine._premium_block("sell", PREM_OVER, CFG) is None


def test_gate_disabled_when_zero():
    assert engine._premium_block("buy", PREM_OVER, {"premium": {"max_premium": 0}}) is None


def test_gate_fail_open_without_data():
    """取不到溢价数据必须放行——不能因为数据源挂了就冻结整个买入侧。"""
    assert engine._premium_block("buy", None, CFG) is None


def test_note_warns_on_pricey_buy():
    assert "溢价" in engine._premium_note("buy", PREM_HIGH, CFG)


def test_note_tells_seller_to_capture_premium():
    note = engine._premium_note("sell", PREM_OVER, CFG)
    assert "卖出可吃到" in note


def test_push_note_silent_when_filter_disabled():
    assert engine._premium_push_note("513530", "buy", {"skipped": True}) is None


def test_push_note_speaks_up_when_data_missing():
    note = engine._premium_push_note("513530", "buy",
                                     {"skipped": False, "available": False, "error": "boom"})
    assert note and "未做溢价过滤" in note


def test_push_note_ignores_stocks_and_sells():
    st = {"skipped": False, "available": False, "error": "boom"}
    assert engine._premium_push_note("600519", "buy", st) is None   # 个股不适用
    assert engine._premium_push_note("513530", "sell", st) is None  # 卖出不需过滤


# ---------- 集成：run_signals 里真的挡住了 ----------

def test_run_signals_blocks_overpriced_etf(seeded_account, monkeypatch):
    from app import db
    from conftest import make_df

    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([100.0] * 25 + [108.0]))
    monkeypatch.setattr(engine.wecom, "push", lambda *a, **k: "mock")
    monkeypatch.setattr(engine.wecom, "init", lambda *a, **k: None)
    monkeypatch.setattr(engine.etf_premium, "fetch",
                        lambda *a, **k: {"513530": dict(PREM_OVER)})
    monkeypatch.setattr(engine.etf_premium, "status",
                        lambda: {"available": True, "error": None, "ts": 1.0, "count": 1})

    db.add_watchlist("513530", "港股通红利ETF", ["double_ma"])
    cfg = {
        "fees": {"commission": 0.00025, "min_commission": 5.0,
                 "stamp_tax": 0.0005, "slippage": 0.001},
        "data": {"kline_dir": "data/kline"},
        "push": {"channel": "mock"},
        "premium": {"max_premium": 0.03},
    }
    r = engine.run_signals(cfg, dry_run=True)
    assert r["generated"] == []
    assert any("溢价" in s["reason"] for s in r["skipped"])
    assert r["premium"]["available"] is True


def test_run_signals_skips_premium_when_not_configured(seeded_account, monkeypatch):
    """未配置 premium 段 → 零请求（非 ETF 用户完全不受影响）。"""
    from app import db
    from conftest import make_df

    called = []
    monkeypatch.setattr(engine, "get_or_fetch", lambda *a, **k: make_df([100.0] * 25 + [108.0]))
    monkeypatch.setattr(engine.wecom, "push", lambda *a, **k: "mock")
    monkeypatch.setattr(engine.wecom, "init", lambda *a, **k: None)
    monkeypatch.setattr(engine.etf_premium, "fetch", lambda *a, **k: called.append(1) or {})

    db.add_watchlist("513530", "港股通红利ETF", ["double_ma"])
    cfg = {"fees": {"commission": 0.00025, "min_commission": 5.0,
                    "stamp_tax": 0.0005, "slippage": 0.001},
           "data": {"kline_dir": "data/kline"}, "push": {"channel": "mock"}}
    r = engine.run_signals(cfg, dry_run=True)
    assert called == []
    assert r["premium"]["skipped"] is True
    assert len(r["generated"]) == 1
