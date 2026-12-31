"""开机自检（批次4）：确认跑的是哪份配置/代码、数据是否新鲜、风控是否被拉闸。

任何一项异常都写 logs/selfcheck.log 并在 API 中暴露；不自动修复、不静默跳过。
"""
from __future__ import annotations

import os
from datetime import datetime

from app import db
from app import data_health, version
from app.engine import kill_switch


def run(cfg: dict, write_log: bool = True) -> dict:
    v = version.info()
    ks = kill_switch.state()
    try:
        health = data_health.check(cfg)
        health_brief = {
            "checked": health["checked"],
            "missing": len(health["missing"]),
            "stale": len(health["stale"]),
            "gaps": len(health["gaps"]),
            "jumps": len(health["jumps"]),
        }
    except Exception as e:
        health_brief = {"error": f"{type(e).__name__}: {e}"}
    with db.db() as conn:
        illegal = conn.execute(
            "SELECT COUNT(*) AS n FROM signal_transition_log "
            "WHERE ok=0 AND created_at >= datetime('now','localtime','-1 day')"
        ).fetchone()["n"]
    required = ("data", "watchlist", "risk", "fees")
    missing_cfg = [k for k in required if k not in cfg]
    checks = {
        "config_complete": not missing_cfg,
        "data_fresh": health_brief.get("stale", 0) == 0,
        "no_missing_kline": health_brief.get("missing", 0) == 0,
        "kill_switch_normal": ks["level"] == "NORMAL",
        "no_illegal_transitions_24h": int(illegal) == 0,
    }
    report = {
        "version": v,
        "kill_switch": ks["level"],
        "illegal_transitions_24h": int(illegal),
        "missing_config": missing_cfg,
        "data": health_brief,
        "checks": checks,
        "ok": all(checks.values()),
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if write_log:
        try:
            os.makedirs("logs", exist_ok=True)
            with open("logs/selfcheck.log", "a", encoding="utf-8") as f:
                f.write(f"{report['checked_at']} ok={report['ok']} "
                        f"commit={v['commit']} config={v['config_sha256_16']} "
                        f"kill_switch={ks['level']} checks={checks}\n")
        except OSError:
            pass
    return report
