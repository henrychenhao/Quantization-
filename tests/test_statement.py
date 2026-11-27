"""交割单对账测试：解析兼容性、费用口径、配对与差异分类、落库。"""
import pytest

from app.account import statement as st


# ---------------------------------------------------------------- 解析
def test_parse_huatai_tab_and_preamble():
    """华泰：制表符 + 抬头行 + 手续费(含过户费)与印花税分列。"""
    text = (
        "资金账号:12345678  对账期间:20260101-20261123\n"
        "成交日期\t证券代码\t证券名称\t买卖标志\t成交价格\t成交数量\t成交金额\t手续费\t印花税\n"
        "2026-01-23\t601179\t中国西电\t证券买入\t15.793\t19500\t307963.50\t80.07\t0.00\n"
        "2026-11-19\t002747\t埃斯顿\t证券卖出\t25.48\t900\t22932.00\t5.00\t11.47\n"
    )
    d = st.parse(text)
    assert [r["side"] for r in d["rows"]] == ["buy", "sell"]
    buy, sell = d["rows"]
    assert buy["code"] == "601179" and buy["shares"] == 19500
    assert buy["fee"] == pytest.approx(80.07)
    # 卖出：手续费 + 印花税（印花税单列，必须加上）
    assert sell["fee"] == pytest.approx(16.47)


def test_parse_citic_separate_fee_columns():
    """中信：佣金/印花税/过户费三列分列 → 三项相加。"""
    text = (
        "成交日期,证券代码,证券名称,操作,成交数量,成交均价,成交金额,佣金,印花税,过户费\n"
        "2026-07-30,002156,通富微电,证券买入,900,55.86,50274.00,12.57,0.00,2.51\n"
    )
    r = st.parse(text)["rows"][0]
    assert r["fee"] == pytest.approx(15.08)
    assert r["fee_src"] == "columns"


def test_parse_derives_fee_from_cash_flow():
    """只有「发生金额」时用 |发生金额| - 成交金额 反推费用。"""
    text = (
        "发生日期,证券代码,证券名称,摘要,成交数量,成交价格,成交金额,发生金额\n"
        "2026-07-30,002156,通富微电,证券买入,900,55.86,50274.00,-50289.08\n"
    )
    r = st.parse(text)["rows"][0]
    assert r["fee"] == pytest.approx(15.08)
    assert r["fee_src"] == "derived"


def test_parse_gbk_bytes():
    """券商导出多为 GBK，解码失败会让整张表变成乱码。"""
    raw = ("成交日期,证券代码,证券名称,买卖标志,成交数量,成交均价,成交金额,手续费\n"
           "2026-01-23,601179,中国西电,证券买入,19500,15.793,307963.50,80.07\n").encode("gbk")
    d = st.parse(raw)
    assert d["rows"][0]["name"] == "中国西电"
    assert d["rows"][0]["fee"] == pytest.approx(80.07)


def test_parse_skips_non_trade_rows():
    """银证转账 / 结息 / 申购款 不是成交，必须跳过而不是当成买入。"""
    text = (
        "成交日期,证券代码,证券名称,摘要,成交数量,成交价格,成交金额,手续费\n"
        "2026-11-01,,,银行转证券,,,50000.00,0\n"
        "2026-11-02,,,利息归本,,,12.34,0\n"
        "2026-11-03,601179,中国西电,证券买入,100,15.00,1500.00,5.00\n"
    )
    d = st.parse(text)
    assert len(d["rows"]) == 1 and d["rows"][0]["code"] == "601179"
    assert len(d["skipped"]) == 2


def test_code_padded_when_excel_strips_zeros():
    """Excel 会把 002747 存成 2747，必须补回 6 位，否则匹配不上账本。"""
    text = ("成交日期,证券代码,证券名称,买卖标志,成交数量,成交价格,成交金额,手续费\n"
            "2026-11-19,2747,埃斯顿,证券卖出,900,25.48,22932.00,16.47\n")
    assert st.parse(text)["rows"][0]["code"] == "002747"


def test_price_derived_from_amount_when_missing():
    text = ("成交日期,证券代码,证券名称,买卖标志,成交数量,成交金额,手续费\n"
            "2026-01-23,601179,中国西电,证券买入,1000,15793.00,5.00\n")
    assert st.parse(text)["rows"][0]["price"] == pytest.approx(15.793)


def test_parse_rejects_wrong_export():
    """资金流水（没有成交数量）应明确报错，而不是静默产出空结果。"""
    with pytest.raises(ValueError, match="未找到表头"):
        st.parse("日期,摘要,金额\n2026-11-01,银证转账,50000\n")


# ---------------------------------------------------------------- 对账
LEDGER = [
    {"id": 3, "code": "601179", "side": "buy", "price": 15.793, "shares": 19500,
     "fee": 0.0, "traded_at": "2026-11-05 10:15:25", "build_date": "2026-01-23",
     "origin": "import", "note": "导入真实持仓"},
    {"id": 5, "code": "300058", "side": "buy", "price": 14.252, "shares": 7300,
     "fee": 0.0, "traded_at": "2026-11-05 10:15:25", "build_date": None,
     "origin": "import", "note": "导入真实持仓"},
    {"id": 11, "code": "002747", "side": "sell", "price": 25.48, "shares": 900,
     "fee": 5.0, "traded_at": "2026-11-19 09:52:57", "build_date": None,
     "origin": "manual", "note": "手动记账"},
]


def _rows(text):
    return st.parse(text)["rows"]


def test_reconcile_flags_zero_fee_and_fills_it():
    rec = st.reconcile(_rows(
        "成交日期,证券代码,证券名称,买卖标志,成交数量,成交价格,成交金额,手续费\n"
        "2026-01-23,601179,中国西电,证券买入,19500,15.793,307963.50,80.07\n"), LEDGER)
    p = rec["pairs"][0]
    assert p["status"] == "fee_mismatch"
    assert p["actions"] == [{"type": "fill_fee", "value": 80.07}]


def test_reconcile_suggests_build_date_for_import_without_one():
    """导入流水的 traded_at 是录入时间（2026-11-05），交割单才是真相。"""
    rec = st.reconcile(_rows(
        "成交日期,证券代码,证券名称,买卖标志,成交数量,成交价格,成交金额,手续费\n"
        "2026-07-19,300058,蓝色光标,证券买入,7300,14.252,104039.60,26.01\n"), LEDGER)
    p = rec["pairs"][0]
    kinds = {a["type"] for a in p["actions"]}
    assert kinds == {"fill_fee", "build_date"}
    bd = [a for a in p["actions"] if a["type"] == "build_date"][0]
    assert bd["value"] == "2026-07-19"
    assert p["status"] == "fee_mismatch"


def test_reconcile_matches_by_shares_not_date():
    """账面日期是录入时间、还差着几个月，仍要靠价量配对成功。"""
    rec = st.reconcile(_rows(
        "成交日期,证券代码,证券名称,买卖标志,成交数量,成交价格,成交金额,手续费\n"
        "2026-11-19,002747,埃斯顿,证券卖出,900,25.48,22932.00,16.47\n"), LEDGER)
    p = rec["pairs"][0]
    assert p["trade_id"] == 11
    assert p["status"] == "fee_mismatch"       # 账面 5.00 vs 交割单 16.47


def test_reconcile_ok_when_everything_matches():
    rec = st.reconcile(_rows(
        "成交日期,证券代码,证券名称,买卖标志,成交数量,成交价格,成交金额,手续费\n"
        "2026-01-23,601179,中国西电,证券买入,19500,15.793,307963.50,80.07\n"),
        [dict(LEDGER[0], fee=80.07)])
    assert rec["pairs"][0]["status"] == "ok"
    assert rec["pairs"][0]["actions"] == []


def test_reconcile_detects_price_change():
    rec = st.reconcile(_rows(
        "成交日期,证券代码,证券名称,买卖标志,成交数量,成交价格,成交金额,手续费\n"
        "2026-01-23,601179,中国西电,证券买入,19500,16.500,321750.00,80.07\n"),
        [dict(LEDGER[0], fee=80.07)])
    p = rec["pairs"][0]
    assert p["status"] == "price_mismatch"
    assert {"type": "update_price", "value": 16.5} in p["actions"]


def test_reconcile_marks_missing_and_extra():
    """「账面独有」要分区间内外：区间外只是导出不全，区间内才是真漏账。"""
    rec = st.reconcile(_rows(
        "成交日期,证券代码,证券名称,买卖标志,成交数量,成交价格,成交金额,手续费\n"
        "2026-08-01,000977,浪潮信息,证券买入,1000,80.013,80013.00,20.00\n"
        "2026-12-01,000977,浪潮信息,证券卖出,1000,90.000,90000.00,45.00\n"), LEDGER)
    assert rec["summary"]["stmt_only"] == 2
    assert rec["summary"]["ledger_only"] == 3
    assert rec["summary"]["range"] == {"start": "2026-08-01", "end": "2026-12-01"}
    statuses = {x["trade_id"]: x["status"] for x in rec["ledger_only"]}
    assert statuses[3] == "out_of_range"           # 2026-01-23 早于导出区间
    assert statuses[5] == "missing_in_statement"   # 2026-11-05 在区间内却查不到


def test_reconcile_does_not_reuse_a_ledger_row():
    """两条交割单记录不能配到同一笔账面流水。"""
    ledger = [{"id": 1, "code": "600000", "side": "buy", "price": 10.0, "shares": 100,
               "fee": 0.0, "traded_at": "2026-01-02", "build_date": None, "origin": "manual"}]
    rec = st.reconcile(_rows(
        "成交日期,证券代码,证券名称,买卖标志,成交数量,成交价格,成交金额,手续费\n"
        "2026-01-02,600000,浦发银行,证券买入,100,10.00,1000.00,5.00\n"
        "2026-01-03,600000,浦发银行,证券买入,100,10.00,1000.00,5.00\n"), ledger)
    assert rec["summary"]["matched"] == 1
    assert rec["summary"]["stmt_only"] == 1


# ---------------------------------------------------------------- 落库
def test_apply_fee_and_build_date(tmp_path, monkeypatch):
    import app.db as dbm
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    dbm.init_db()
    dbm.init_cash(1_000_000.0)
    tid = dbm.add_trade(None, "601179", "buy", 15.793, 19500, 0.0, "导入", origin="import")

    r = st.apply([{"trade_id": tid, "fill_fee": 80.07, "build_date": "2026-01-23"}])
    assert r["errors"] == []
    t = dict(dbm.get_trade(tid))
    assert t["fee"] == pytest.approx(80.07)
    assert t["build_date"] == "2026-01-23"
    assert t["build_date_src"] == "statement"
    # 费用增加 → 现金减少
    assert r["cash"] == pytest.approx(1_000_000.0 - 15.793 * 19500 - 80.07, abs=0.01)


def test_apply_batch_is_not_rejected_midway(tmp_path, monkeypatch):
    """多笔一起改时现金可能瞬时为负，必须整体改完再重推一次。"""
    import app.db as dbm
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t2.db"))
    dbm.init_db()
    dbm.init_cash(10_000.0)                # 恰好够买 1000 股 @10，现金归零
    a = dbm.add_trade(None, "600000", "buy", 10.0, 1000, 0.0, "", origin="import")
    dbm.set_cash(0.0)
    r = st.apply([{"trade_id": a, "fill_fee": 5.0}])
    assert r["errors"] == []
    assert r["cash"] == pytest.approx(-5.0)   # 允许为负——费用确实是已经付掉的


def test_apply_bad_id_is_reported_not_raised(tmp_path, monkeypatch):
    import app.db as dbm
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t3.db"))
    dbm.init_db()
    r = st.apply([{"trade_id": 999, "fill_fee": 1.0}])
    assert r["applied"] == [] and r["errors"][0]["trade_id"] == 999


def test_apply_skips_duplicate_add(tmp_path, monkeypatch):
    """同一张交割单粘两次，第二次补录必须被拦住（否则持仓翻倍）。"""
    import app.db as dbm
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t4.db"))
    dbm.init_db()
    dbm.init_cash(1_000_000.0)
    row = {"code": "000977", "side": "buy", "shares": 1000, "price": 80.013,
           "fee": 20.0, "date": "2026-07-28", "note": "交割单补录"}

    r1 = st.apply([], [dict(row)])
    assert len(r1["added"]) == 1 and r1["skipped_dup"] == []

    r2 = st.apply([], [dict(row)])
    assert r2["added"] == []
    assert len(r2["skipped_dup"]) == 1
    assert len(dbm.list_trades()) == 1


def test_apply_dedupes_within_one_batch(tmp_path, monkeypatch):
    """同一批里重复两行也只应写入一笔。"""
    import app.db as dbm
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t5.db"))
    dbm.init_db()
    dbm.init_cash(1_000_000.0)
    row = {"code": "000977", "side": "buy", "shares": 1000, "price": 80.013,
           "fee": 20.0, "date": "2026-07-28"}
    r = st.apply([], [dict(row), dict(row)])
    assert len(r["added"]) == 1 and len(r["skipped_dup"]) == 1


def test_apply_skips_duplicate_add(tmp_path, monkeypatch):
    """同一张交割单粘两次，第二次补录必须被拦住（否则持仓翻倍）。"""
    import app.db as dbm
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t4.db"))
    dbm.init_db()
    dbm.init_cash(1_000_000.0)
    row = {"code": "000977", "side": "buy", "shares": 1000, "price": 80.013,
           "fee": 20.0, "date": "2026-07-28", "note": "交割单补录"}

    r1 = st.apply([], [dict(row)])
    assert len(r1["added"]) == 1 and r1["skipped_dup"] == []

    r2 = st.apply([], [dict(row)])
    assert r2["added"] == []
    assert len(r2["skipped_dup"]) == 1
    assert len(dbm.list_trades()) == 1


def test_apply_dedupes_within_one_batch(tmp_path, monkeypatch):
    """同一批里重复两行也只应写入一笔。"""
    import app.db as dbm
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t5.db"))
    dbm.init_db()
    dbm.init_cash(1_000_000.0)
    row = {"code": "000977", "side": "buy", "shares": 1000, "price": 80.013,
           "fee": 20.0, "date": "2026-07-28"}
    r = st.apply([], [dict(row), dict(row)])
    assert len(r["added"]) == 1 and len(r["skipped_dup"]) == 1
