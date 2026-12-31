"""版本留痕（批次4）：日志哈希 + 配置哈希，让任何一份报告可追溯。"""
from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
from datetime import datetime

from app.config import load_config


def info() -> dict:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg_path = os.path.join(root, "config.yaml")
    cfg_hash = ""
    try:
        with open(cfg_path, "rb") as f:
            cfg_hash = hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        pass
    commit = ""
    dirty = None
    try:
        commit = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True, timeout=3).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", root, "status", "--porcelain"],
                                    capture_output=True, text=True, timeout=3).stdout.strip())
    except Exception:
        pass
    return {
        "commit": commit or "unknown",
        "dirty": dirty,
        "config_sha256_16": cfg_hash,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "run_mode": "semi_auto",   # 不自动下单：半自动是刻意的安全设计
    }


def log_startup(path: str = "logs/startup.log") -> dict:
    v = info()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{v['checked_at']} commit={v['commit']} dirty={v['dirty']} "
                    f"config={v['config_sha256_16']} mode={v['run_mode']}\n")
    except OSError:
        pass
    return v
