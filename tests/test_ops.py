"""批次4：版本留痕 / 数据体检 / 启动自检 / 数据源冗余 / AI 风控上下文。"""
import os

import pandas as pd
import pytest

from app import data_health, db, selfcheck, version
from app.datasource.kline_store import get_or_fetch
from app.llm import analyst


def test_version_info_has_commit_and_config_hash():
    v = version.info()
    assert "commit" in v and len(v["config_sha256_16"]) == 16
    assert v["run_mode"] == "semi_auto"


def test_data_health_flags_missing_and_stale(monkeypatch, tmp_path):
    kdir = str(tmp_path / "kline")
    os.makedirs(kdir, exist_ok=True)
    db.add_watchlist("600519", "贵州茅台", [])
    # 无 K 线 → missing
    rep = data_health.check({"data": {"kline_dir": kdir}})
    assert "600519" in rep["missing"]
    # 过期 K 线 → stale
    idx = pd.bdate_range("2025-01-01", periods=30)
    pd.DataFrame({"open": [10.0] * 30, "high": [10.0] * 30,
                  "low": [10.0] * 30, "close": [10.0] * 30,
                  "volume": [1000] * 30}, index=idx).to_parquet(
        os.path.join(kdir, "600519.parquet"))
    rep2 = data_health.check({"data": {"kline_dir": kdir}})
    assert any(x["code"] == "600519" for x in rep2["stale"])
    assert rep2["known_bias"].startswith("前复权")


def test_data_health_flags_price_jump(monkeypatch, tmp_path):
    kdir = str(tmp_path / "kline")
    os.makedirs(kdir, exist_ok=True)
    db.add_watchlist("600519", "贵州茅台", [])
    idx = pd.bdate_range("2026-11-01", periods=30)
    closes = [10.0] * 29 + [20.0]
    pd.DataFrame({"open": closes, "high": closes, "low": closes,
                  "close": closes, "volume": [1000] * 30},
                 index=idx).to_parquet(os.path.join(kdir, "600519.parquet"))
    rep = data_health.check({"data": {"kline_dir": kdir}})
    assert any(x["code"] == "600519" for x in rep["jumps"])


def test_selfcheck_reports_all_checks():
    rep = selfcheck.run({"data": {"kline_dir": "no-such-dir"},
                         "watchlist": [], "risk": {}, "fees": {}},
                        write_log=False)
    assert set(rep["checks"]) >= {"config_complete", "kill_switch_normal",
                                   "no_illegal_transitions_24h"}
    assert isinstance(rep["ok"], bool)


def test_datasource_fallback_writes_log(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    kdir = str(tmp_path / "kline")
    idx = pd.bdate_range("2026-11-01", periods=10)
    df = pd.DataFrame({"open": [10.0] * 10, "high": [10.0] * 10,
                       "low": [10.0] * 10, "close": [11.0] * 10,
                       "volume": [1000] * 10}, index=idx)

    class Broken:
        def get_daily(self, code):
            raise RuntimeError("sina down")

    class Backup:
        def get_daily(self, code):
            return df

    out = get_or_fetch("600519", Broken(), kdir, fallback=Backup())
    assert len(out) == 10
    log = tmp_path / "logs" / "datasource_fallback.log"
    assert log.exists() and "Broken -> Backup" in log.read_text()


def test_ai_prompt_includes_risk_context():
    from app.config import load_config
    prompt = analyst.system_prompt(None, load_config())
    assert "风控" in prompt
    assert "不得给出相反的买入建议" in prompt
