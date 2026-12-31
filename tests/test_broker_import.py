"""批次 3 后续：券商快照导入（只写快照、不改账本、可被对账消费）。"""
import json

import pandas as pd
import pytest

from app import broker_import, db
from app.engine import reconcile


def test_normalize_code_variants():
    assert broker_import.normalize_code("sh600000") == "600000"
    assert broker_import.normalize_code("600000.SH") == "600000"
    assert broker_import.normalize_code("000001") == "000001"
    assert broker_import.normalize_code(600000.0) == "600000"
    assert broker_import.normalize_code(" 002156 ") == "002156"
    assert broker_import.normalize_code("") == ""
    assert broker_import.normalize_code(None) == ""
    assert broker_import.normalize_code("abc") == ""


def test_to_snapshot_merges_duplicates_and_filters_zero():
    df = pd.DataFrame({
        "证券代码": ["600000", "600000", "000001", "300999"],
        "证券名称": ["浦发银行", "浦发银行", "平安银行", "已清仓"],
        "股票余额": ["1,000", "500", "2000", "0"],
        "参考成本价": ["10.5", "10.5", "12.0", "9.0"],
    })
    snap = broker_import.to_snapshot(df, cash=5000, as_of="2026-12-02", source="t.csv")
    assert snap["date"] == "2026-12-02"
    assert snap["cash"] == 5000
    assert snap["rows_dropped"] == 1
    codes = {p["code"]: p for p in snap["positions"]}
    assert codes["600000"]["shares"] == 1500          # 重复行累加
    assert codes["000001"]["shares"] == 2000
    assert "300999" not in codes                      # 0 股被过滤


def test_missing_columns_raise():
    with pytest.raises(broker_import.SnapshotError):
        broker_import.to_snapshot(pd.DataFrame({"证券名称": ["x"], "股票余额": ["100"]}), cash=0)
    with pytest.raises(broker_import.SnapshotError):
        broker_import.to_snapshot(pd.DataFrame({"证券代码": ["600000"], "证券名称": ["x"]}), cash=0)


def test_cash_defaults_to_ledger_and_is_marked():
    db.set_cash(8888.0)
    df = pd.DataFrame({"证券代码": ["600000"], "股票余额": ["100"]})
    snap = broker_import.to_snapshot(df, cash=None)
    assert snap["cash"] == 8888.0
    assert snap["cash_source"] == "from_ledger"


def test_import_gbk_csv_end_to_end(tmp_path):
    csv_path = tmp_path / "ths.csv"
    csv_path.write_text(
        "证券代码,证券名称,股票余额,参考成本价,最新价\n"
        "601688,华泰证券,13000,18.832,17.17\n"
        "601179,中国西电,16000,17.105,10.53\n",
        encoding="gb18030")
    out = tmp_path / "broker_snapshot.json"
    snap = broker_import.import_file(str(csv_path), cash=92566.83, out=str(out))
    assert snap["written_to"] == str(out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["cash"] == 92566.83
    assert len(data["positions"]) == 2
    assert [p["code"] for p in data["positions"]] == ["601179", "601688"]


def test_xlsx_import(tmp_path):
    xlsx = tmp_path / "pos.xlsx"
    pd.DataFrame({
        "证券代码": ["600519"],
        "证券名称": ["贵州茅台"],
        "当前持仓": ["200"],
        "成本价": ["1500"],
    }).to_excel(xlsx, index=False)
    snap = broker_import.import_file(str(xlsx), cash=1000.0, out=str(tmp_path / "s.json"))
    assert snap["positions"][0] == {"code": "600519", "shares": 200,
                                    "name": "贵州茅台", "cost": 1500.0}


def test_from_ledger_is_reconcile_consistent(tmp_path):
    db.set_cash(100000.0)
    db.add_trade(None, "600000", "buy", 10.0, 1000, 0.0, note="t")
    out = tmp_path / "snap.json"
    snap = broker_import.from_ledger(out=str(out))
    assert snap["source"] == "ledger_baseline"
    assert [p["code"] for p in snap["positions"]] == ["600000"]

    loaded = json.loads(out.read_text(encoding="utf-8"))
    rep = reconcile.compare(loaded, {"data": {"kline_dir": str(tmp_path / "kline")}},
                            push=False)
    assert rep["hard_diff"] is False
    assert rep["ledger_cash"] == rep["broker_cash"] == 100000.0


def test_daily_reconcile_pending_without_snapshot():
    rep = reconcile.daily_reconcile({"data": {"kline_dir": "no-such"}}, push=False)
    assert rep["status"] == "pending"


def test_dry_run_does_not_write(tmp_path):
    out = tmp_path / "never.json"
    snap = broker_import.from_ledger(out=str(out), dry_run=True)
    assert "written_to" not in snap
    assert not out.exists()
