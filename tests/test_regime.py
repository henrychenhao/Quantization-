"""市场节点事件库：种子数据、相似度匹配、位置仪表、观测快照。"""
import pytest

from app.regime import events as ev_store
from app.regime import fingerprint as fp_mod
from app.regime import observe as obs


def test_seed_is_idempotent():
    n1 = ev_store.seed()
    n2 = ev_store.seed()
    assert n1 == n2 == len(ev_store.list_events())
    assert n1 >= 2


def test_seed_events_have_required_structure():
    ev_store.seed()
    for e in ev_store.list_events():
        assert e["event_key"] and e["event_date"] and e["event_type"] in ("top", "bottom")
        assert e["drivers"], f"{e['event_key']} 缺驱动因子"
        assert e["rules"], f"{e['event_key']} 缺可复用规则"
        assert isinstance(e["fingerprint"], dict)
        assert e["source"], f"{e['event_key']} 缺来源"


def test_top_event_drawdown_is_arithmetically_consistent():
    """事后回撤必须能由 price 与 min_after 复算，避免手写数字对不上。"""
    ev_store.seed()
    e = ev_store.get_event("2026-05-14-top")
    af = e["aftermath"]
    calc = (af["min_after"] / e["price"] - 1) * 100
    assert calc == pytest.approx(-af["max_drawdown_pct"], abs=0.05)


def test_bottom_event_rebound_consistent():
    ev_store.seed()
    e = ev_store.get_event("2026-11-26-bottom")
    af = e["aftermath"]
    # 12/02 收盘 3675.46 对盘中低点 3455.04
    calc = (3675.46 / e["price"] - 1) * 100
    assert calc == pytest.approx(af["rebound_from_low_pct"], abs=0.05)


def test_similarity_skips_missing_and_reports_coverage():
    a = {"turnover_yi": 6000.0, "drawdown_from_high": None}
    b = {"turnover_yi": 6000.0, "drawdown_from_high": 10.0}
    r = fp_mod.similarity(a, b)
    assert r["score"] == pytest.approx(1.0)
    assert 0 < r["coverage"] < 1
    status = {d["dim"]: d["status"] for d in r["dims"]}
    assert status["drawdown_from_high"] == "missing"
    assert status["turnover_yi"] == "match"


def test_match_picks_bottom_for_bottom_like_state():
    ev_store.seed()
    cur = {"turnover_yi": 6133.3, "drawdown_from_high": 18.87,
           "rebound_from_low": 0.0, "policy_level": 2, "external_shock": 3}
    res = fp_mod.match(cur, ev_store.list_events())
    assert res["best"]["event_key"] == "2026-11-26-bottom"
    assert res["best"]["score"] > 0.9
    assert res["verdict"] in ("高度相似", "部分相似")
    assert res["best"]["aftermath"].get("pattern")


def test_match_picks_top_for_top_like_state():
    ev_store.seed()
    cur = {"turnover_yi": 14981.2, "drawdown_from_high": 0.0,
           "margin_pct": 2.78, "policy_level": 1, "external_shock": 2}
    res = fp_mod.match(cur, ev_store.list_events())
    assert res["best"]["event_key"] == "2026-05-14-top"
    assert res["best"]["score"] > 0.9


def test_low_coverage_yields_no_directional_verdict():
    ev_store.seed()
    res = fp_mod.match({"turnover_yi": 6000.0}, ev_store.list_events())
    assert res["verdict"] == "证据不足"
    assert "覆盖率" in res["advice"]


def test_position_score_separates_top_and_bottom():
    top_fp = {"turnover_yi": 14981.2, "drawdown_from_high": 0.0, "margin_pct": 2.78,
              "policy_level": 1, "external_shock": 2}
    bot_fp = {"turnover_yi": 6133.3, "drawdown_from_high": 18.87, "policy_level": 2,
              "external_shock": 3, "rebound_from_low": 0.0, "etf_flow_5d": 900.0}
    ts = fp_mod.position_score(top_fp)
    bs = fp_mod.position_score(bot_fp)
    assert ts["top_risk"]["score"] > ts["bottom_opportunity"]["score"]
    assert bs["bottom_opportunity"]["score"] > bs["top_risk"]["score"]
    assert bs["bottom_opportunity"]["score"] == 100
    # 空指纹不得伪造分数
    empty = fp_mod.position_score({})
    assert empty["top_risk"]["score"] is None


def test_parse_fp_args_validates_dims():
    fp = fp_mod.parse_fp_args(["turnover_yi=6820", "policy_level=2"])
    assert fp == {"turnover_yi": 6820.0, "policy_level": 2.0}
    with pytest.raises(ValueError):
        fp_mod.parse_fp_args(["nonsense=1"])
    with pytest.raises(ValueError):
        fp_mod.parse_fp_args(["turnover_yi"])


def test_build_computes_drawdown_and_rebound():
    fp = obs.build(3675.46, high=4258.86, low=3455.04, turnover_yi=6820.0)
    # 回撤统一用正数表示「距高点下跌了多少 %」，与种子数据口径一致
    assert fp["drawdown_from_high"] == pytest.approx(13.70, abs=0.02)
    assert fp["rebound_from_low"] == pytest.approx(6.38, abs=0.02)
    assert fp["turnover_yi"] == 6820.0


def test_observe_uses_event_baseline_and_overwrites_same_day():
    ev_store.seed()
    r = obs.record("2026-12-02", 3675.46, change_pct=0.61, turnover_yi=6820.0)
    assert r["baseline"]["high"] == pytest.approx(4258.86)
    assert r["baseline"]["low"] == pytest.approx(3455.04)
    obs.record("2026-12-02", 3680.0, change_pct=0.7, turnover_yi=6900.0)
    rows = [o for o in ev_store.list_observations(10) if o["obs_date"] == "2026-12-02"]
    assert len(rows) == 1
    assert rows[0]["close"] == 3680.0


def test_upsert_updates_instead_of_duplicating():
    ev_store.seed()
    before = len(ev_store.list_events())
    ev = ev_store.get_event("2026-05-14-top")
    ev["label"] = "改过的标签"
    ev_store.upsert_event(ev)
    assert len(ev_store.list_events()) == before
    assert ev_store.get_event("2026-05-14-top")["label"] == "改过的标签"


def test_get_event_accepts_id_and_key():
    ev_store.seed()
    by_key = ev_store.get_event("2026-11-26-bottom")
    by_id = ev_store.get_event(by_key["id"])
    assert by_id["event_key"] == "2026-11-26-bottom"


# ---------- 历史顶底库（2005-2024） ----------

def test_history_library_is_complete_and_typed():
    ev_store.seed()
    evs = ev_store.list_events()
    assert len(evs) >= 20, "历史顶底应至少 20 个节点"
    types = {e["event_type"] for e in evs}
    assert types == {"top", "bottom"}
    old = [e for e in evs if e["event_date"] < "2025-01-01"]
    assert len(old) >= 15
    # 顶部与底部都不少于 6 个
    assert sum(1 for e in old if e["event_type"] == "top") >= 6
    assert sum(1 for e in old if e["event_type"] == "bottom") >= 8


def test_every_event_declares_cycle_type_and_grade():
    ev_store.seed()
    for e in ev_store.list_events():
        assert e.get("cycle_type"), f"{e['event_key']} 缺周期归类"
        assert e.get("data_grade") in ("A", "B", "C"), f"{e['event_key']} 数据等级非法"
        assert e["event_date"][:4].isdigit()


def test_no_duplicate_event_keys():
    keys = [e["event_key"] for e in ev_store.HISTORY_EVENTS] + \
           [e["event_key"] for e in ev_store.SEED_EVENTS]
    assert len(keys) == len(set(keys))


def test_historical_top_drawdown_recomputes():
    """凡给出 min_after 的节点，max_drawdown_pct 必须能由 price 复算。"""
    checked = 0
    for e in ev_store.HISTORY_EVENTS:
        af = e.get("aftermath") or {}
        if e["event_type"] != "top" or "min_after" not in af:
            continue
        calc = (af["min_after"] / e["price"] - 1) * 100
        assert calc == pytest.approx(-af["max_drawdown_pct"], abs=0.15), e["event_key"]
        checked += 1
    assert checked >= 5


def test_historical_bottom_rebound_recomputes():
    checked = 0
    for e in ev_store.HISTORY_EVENTS:
        af = e.get("aftermath") or {}
        if e["event_type"] != "bottom" or "max_after" not in af:
            continue
        calc = (af["max_after"] / e["price"] - 1) * 100
        assert calc == pytest.approx(af["max_rebound_pct"], abs=0.15), e["event_key"]
        checked += 1
    assert checked >= 5


def test_policy_bottom_precedes_market_bottom():
    """2018 政策底与 2019 市场底是本库最有教学价值的一对，必须能对上。"""
    ev_store.seed()
    p = ev_store.get_event("2018-10-19-bottom")
    m = ev_store.get_event("2019-01-04-bottom")
    assert p["cycle_type"].startswith("政策底")
    assert m["cycle_type"] == "市场底"
    assert m["price"] < p["price"]
    assert p["aftermath"]["market_bottom_date"] == m["event_date"]


def test_sparse_node_cannot_beat_rich_node_on_best():
    """覆盖率不足的历史节点，即使相似度更高也不能成为 best。"""
    ev_store.seed()
    cur = {"turnover_yi": 6133.3, "drawdown_from_high": 18.87,
           "rebound_from_low": 0.0, "policy_level": 2, "external_shock": 3}
    res = fp_mod.match(cur, ev_store.list_events())
    assert res["best"]["coverage"] >= 0.35
    assert res["best"]["event_key"] == "2026-11-26-bottom"
