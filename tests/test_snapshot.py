"""持仓快照校准测试：解析、比对、落库、成本调整行。"""
import pytest

from app import db
from app.account import core as account
from app.account import snapshot as snap


def _seed(trades):
    """trades: [(code, side, price, shares, fee), ...]"""
    for code, side, price, shares, fee in trades:
        db.add_trade(None, code, side, price, shares, fee, origin="import")
    _, cash = account._derive(db.list_trades())
    db.set_cash(cash)


# ---------- 解析 ----------

def test_parse_minimal_lines():
    r = snap.parse("601688 12400 18.891 17.300\n601179 13000 18.619 10.310")
    assert [x["code"] for x in r["rows"]] == ["601688", "601179"]
    a = r["rows"][0]
    assert a["shares"] == 12400
    assert a["cost"] == pytest.approx(18.891)
    assert a["price"] == pytest.approx(17.3)
    assert r["has_header"] is False


def test_parse_line_without_price():
    r = snap.parse("002156 900 55.860")
    assert r["rows"][0]["price"] is None


def test_parse_name_prefix_is_kept():
    r = snap.parse("华泰证券 601688 12400 18.891 17.300")
    assert r["rows"][0]["name"] == "华泰证券"


def test_parse_header_tab_separated():
    text = ("证券代码\t证券名称\t持仓数量\t成本价\t现价\n"
            "601688\t华泰证券\t12400\t18.891\t17.300\n"
            "300058\t蓝色光标\t5400\t15.454\t11.310")
    r = snap.parse(text)
    assert r["has_header"] is True
    assert len(r["rows"]) == 2
    assert r["rows"][1]["name"] == "蓝色光标"
    assert r["rows"][1]["shares"] == 5400


def test_parse_header_comma_separated_with_units():
    text = ("证券代码,持仓数量(股),成本价(元)\n601179,13000,18.619")
    r = snap.parse(text)
    assert r["rows"][0]["shares"] == 13000
    assert r["rows"][0]["cost"] == pytest.approx(18.619)


def test_parse_noise_line_is_skipped_not_guessed():
    """同花顺整行复制：市值/盈亏/百分比混在一起，无法判断哪个是股数 → 跳过。"""
    text = ("601688 华泰证券 214520.00 -19717.80 -8.423% 12400 11800 18.891 17.300\n"
            "601179 13000 18.619")
    r = snap.parse(text)
    assert [x["code"] for x in r["rows"]] == ["601179"]
    assert len(r["skipped"]) == 1
    assert "数字" in r["skipped"][0]["reason"]


def test_parse_empty_raises():
    with pytest.raises(ValueError, match="内容为空"):
        snap.parse("   \n  ")


def test_parse_all_invalid_raises():
    with pytest.raises(ValueError, match="没有解析出"):
        snap.parse("这一行没有代码\n也没有")


def test_parse_rejects_fractional_shares():
    r = snap.parse("601688 12400.5 18.891\n601179 13000 18.619")
    assert len(r["skipped"]) == 1
    assert "整数" in r["skipped"][0]["reason"]


def test_parse_rejects_zero_shares():
    """已清仓的标的不用填；填 0 视为无效行，而不是当成清仓。"""
    r = snap.parse("601688 0 18.891\n601179 13000 18.619")
    assert len(r["skipped"]) == 1
    assert "持仓数量" in r["skipped"][0]["reason"]


def test_parse_duplicate_code_keeps_last():
    r = snap.parse("601688 1000 18.0\n601688 12400 18.891")
    assert len(r["rows"]) == 1
    assert r["rows"][0]["shares"] == 12400
    assert any("出现多次" in w for w in r["warnings"])


def test_parse_warns_when_no_price():
    r = snap.parse("601688 12400 18.891")
    assert any("现价" in w for w in r["warnings"])


# ---------- 比对 ----------

def _one(code, shares, cost, price=None):
    return {"code": code, "shares": shares, "cost": cost, "price": price,
            "name": None, "raw": ""}


def test_diff_match_has_no_actions():
    led = {"601688": {"shares": 12400, "avg_cost": 18.891, "dividend": 0.0}}
    out = snap.diff([_one("601688", 12400, 18.891, 17.3)], ledger=led)
    it = out["items"][0]
    assert it["kind"] == "match"
    assert it["actions"] == []
    assert it["cost_shift"] == 0.0


def test_diff_add_generates_buy():
    led = {"601688": {"shares": 11800, "avg_cost": 18.97, "dividend": 0.0}}
    out = snap.diff([_one("601688", 12400, 18.891, 17.3)], ledger=led)
    it = out["items"][0]
    assert it["kind"] == "add"
    buy = it["actions"][0]
    assert buy["type"] == "buy" and buy["shares"] == 600
    assert buy["price"] == pytest.approx(17.3)


def test_diff_reduce_generates_sell():
    led = {"300058": {"shares": 7300, "avg_cost": 14.252, "dividend": 0.0}}
    out = snap.diff([_one("300058", 5400, 15.454, 11.31)], ledger=led)
    it = out["items"][0]
    assert it["kind"] == "reduce"
    assert it["actions"][0]["type"] == "sell"
    assert it["actions"][0]["shares"] == 1900


def test_diff_new_position_generates_buy():
    out = snap.diff([_one("688311", 2791, 34.5, 18.17)], ledger={})
    it = out["items"][0]
    assert it["kind"] == "new"
    assert it["actions"][0]["type"] == "buy"
    assert it["actions"][0]["shares"] == 2791


def test_diff_close_detects_position_missing_in_snapshot():
    led = {"000977": {"shares": 1000, "avg_cost": 80.013, "dividend": 0.0}}
    out = snap.diff([_one("601179", 13000, 18.619, 10.31)], ledger=led)
    close = [i for i in out["items"] if i["code"] == "000977"][0]
    assert close["kind"] == "close"
    assert close["actions"][0]["type"] == "sell"
    assert close["actions"][0]["shares"] == 1000
    assert out["summary"]["closed"] == 1


def test_diff_cost_shift_is_signed():
    """券商摊薄成本高于账本平均成本 → 成本上调，差额为正。"""
    led = {"601179": {"shares": 13000, "avg_cost": 15.793, "dividend": 0.0}}
    out = snap.diff([_one("601179", 13000, 18.619, 10.31)], ledger=led)
    it = out["items"][0]
    assert it["kind"] == "match"
    assert it["cost_shift"] == pytest.approx(13000 * (18.619 - 15.793), abs=0.5)
    assert it["actions"][-1]["type"] == "adjust"
    assert it["actions"][-1]["price"] == pytest.approx(18.619)


def test_diff_no_adjust_within_tolerance():
    led = {"601688": {"shares": 12400, "avg_cost": 18.891, "dividend": 0.0}}
    out = snap.diff([_one("601688", 12400, 18.892)], ledger=led)
    assert out["items"][0]["actions"] == []


# ---------- 成本调整行（adjust） ----------

def test_adjust_overrides_cost_without_touching_shares_or_cash():
    _seed([("601179", "buy", 15.793, 13000, 0.0)])
    cash_before = db.get_cash()
    db.add_trade(None, "601179", "adjust", 18.619, 13000, 0.0, origin="snapshot")
    pos = account.position_of("601179")
    assert pos["shares"] == 13000
    assert pos["avg_cost"] == pytest.approx(18.619, abs=1e-4)
    _, cash_after = account._derive(db.list_trades())
    assert cash_after == pytest.approx(cash_before)


def test_adjust_is_ignored_by_position_start():
    """成本调整不是买卖，不能把持仓起点冲成空仓。"""
    _seed([("601688", "buy", 18.0, 1000, 0.0)])
    buy_id = [t["id"] for t in db.list_trades() if t["side"] == "buy"][0]
    db.set_trade_build_date(buy_id, "2026-01-05", "user")
    db.add_trade(None, "601688", "adjust", 19.0, 1000, 0.0, origin="snapshot")
    assert account.position_start("601688") is not None
    assert account.holding_days("601688") is not None


def test_update_trade_ignores_adjust_in_net_check():
    db.set_initial_cash(100000.0)
    _seed([("601688", "buy", 18.0, 1000, 0.0)])
    buy_id = [t["id"] for t in db.list_trades() if t["side"] == "buy"][0]
    tid = db.add_trade(None, "601688", "adjust", 19.0, 1000, 0.0, origin="snapshot")
    # 只改买入那一笔（不能因 adjust 行被判成负持仓）
    account.update_trade(buy_id, price=18.0, shares=1000, fee=5.0)
    assert account.position_of("601688")["avg_cost"] == pytest.approx(19.0, abs=1e-4)
    assert db.get_trade(tid)["side"] == "adjust"


# ---------- 落库 ----------

def test_apply_writes_actions_and_aligns_positions():
    _seed([("601179", "buy", 15.793, 19500, 0.0),
           ("000977", "buy", 80.013, 1000, 0.0)])
    rows = [_one("601179", 13000, 18.619, 10.31)]
    out = snap.diff(rows)
    snap.apply(out["items"], cash=169838.25)

    pos = account.positions()
    assert pos["601179"]["shares"] == 13000
    assert pos["601179"]["avg_cost"] == pytest.approx(18.619, abs=1e-4)
    assert "000977" not in pos
    assert db.get_cash() == pytest.approx(169838.25)


def test_apply_marks_cash_source_broker():
    _seed([("601688", "buy", 18.0, 1000, 0.0)])
    out = snap.diff([_one("601688", 1200, 18.0, 18.0)])
    ret = snap.apply(out["items"], cash=5000.0)
    assert ret["cash_source"] == "broker"
    assert ret["cash"] == pytest.approx(5000.0)


def test_apply_without_cash_derives_it():
    _seed([("601688", "buy", 18.0, 1000, 0.0)])
    out = snap.diff([_one("601688", 1200, 18.0, 18.0)])
    ret = snap.apply(out["items"])
    assert ret["cash_source"] == "derived"
    assert ret["cash"] == pytest.approx(account.cash())


def test_apply_sets_initial_cash():
    _seed([("601688", "buy", 18.0, 1000, 0.0)])
    db.set_initial_cash(100000)
    out = snap.diff([_one("601688", 1000, 18.0)])
    snap.apply(out["items"], initial_cash=876013.26)
    assert db.get_initial_cash() == pytest.approx(876013.26)


def test_apply_skips_item_marked_false():
    _seed([("601688", "buy", 18.0, 1000, 0.0)])
    out = snap.diff([_one("601688", 2000, 18.0, 18.0)])
    out["items"][0]["apply"] = False
    ret = snap.apply(out["items"], cash=1.0)
    assert ret["written"] == []
    assert account.position_of("601688")["shares"] == 1000


def test_apply_rejects_bad_action():
    with pytest.raises(ValueError, match="参数无效"):
        snap.apply([{"code": "601688", "actions": [
            {"type": "buy", "shares": 0, "price": 10.0}]}])


def test_apply_rejects_empty_selection():
    with pytest.raises(ValueError, match="没有勾选"):
        snap.apply([])


def test_apply_is_idempotent_only_when_nothing_changed():
    """重复应用同一份快照：第二次 diff 应无动作（除了现金校准）。"""
    _seed([("601179", "buy", 15.793, 19500, 0.0)])
    rows = [_one("601179", 13000, 18.619, 10.31)]
    out = snap.diff(rows)
    snap.apply(out["items"], cash=100000.0)

    again = snap.diff(rows)
    it = again["items"][0]
    assert it["kind"] == "match"
    assert it["actions"] == []
    assert it["cost_shift"] == 0.0
