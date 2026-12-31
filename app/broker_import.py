"""券商持仓快照导入（批次 3 后续落地）。

背景：同花顺（天风证券账户）没有官方开放接口。半自动系统的安全做法是：
用户导出持仓文件 → 本模块转成 data/broker_snapshot.json → reconcile 每日比对。

原则：
1. 只生成快照文件，**不修改账本、不猜测、不自动校准**；差异由人工确认。
2. 列名做别名兼容（同花顺各版本表头不一致），代码统一补零为 6 位。
3. 现金未提供时取账本现金兜底，并在快照里标注，避免把 0 当成券商余额。

快照格式（与 app.engine.reconcile 兼容）：
    {"date": "2026-12-02", "cash": 92566.83,
     "positions": [{"code": "601688", "shares": 13000}, ...]}
"""
from __future__ import annotations

import json
import os
from datetime import datetime

import pandas as pd

# 列名别名：按优先级从高到低匹配（同花顺 / 券商导出常见表头）
_CODE_KEYS = ("证券代码", "股票代码", "代码", "证券编码", "合约代码", "code")
_NAME_KEYS = ("证券名称", "股票名称", "名称", "证券简称", "name")
_SHARES_KEYS = ("股票余额", "持仓数量", "当前持仓", "股份余额", "证券数量",
                "持仓量", "实际数量", "数量", "shares")
_COST_KEYS = ("参考成本价", "成本价", "摊薄成本价", "买入均价", "持仓成本", "cost")
_PRICE_KEYS = ("最新价", "市价", "现价", "当前价", "price")

_ENCODINGS = ("utf-8-sig", "gb18030", "utf-16", "utf-8")
_SEPARATORS = (",", "\t", ";")


class SnapshotError(ValueError):
    """快照无法生成（文件缺失 / 缺列 / 无有效行）。"""


def normalize_code(raw) -> str:
    """把各种写法的代码归一为 6 位数字：sh600000 / 600000.SH / 600000.0 → 600000。"""
    if raw is None:
        return ""
    if isinstance(raw, float):
        if raw != raw:            # NaN
            return ""
        if raw.is_integer():
            raw = str(int(raw))
    s = str(raw).strip().upper()
    if not s:
        return ""
    for pre in ("SH", "SZ", "BJ"):
        if s.startswith(pre):
            s = s[len(pre):]
    for suf in (".SH", ".SZ", ".BJ", ".SS", ".XSHG", ".XSHE"):
        if s.endswith(suf):
            s = s[: -len(suf)]
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return ""
    return digits[-6:].zfill(6)


def _num(raw) -> float:
    """宽松数字解析：去千分位、去占位符，非法值返回 0.0。"""
    if raw is None:
        return 0.0
    if isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        return 0.0 if raw != raw else float(raw)
    s = str(raw).strip().replace(",", "").replace("，", "").replace(" ", "")
    if s in ("", "-", "--", "—", "None", "nan", "NaN", "null"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _pick(columns, keys) -> str | None:
    """先精确匹配，再包含匹配；排除「股东代码」这类易混淆列。"""
    cols = [str(c).strip() for c in columns]
    for k in keys:
        for c in cols:
            if c == k:
                return c
    for k in keys:
        for c in cols:
            if k in c and "股东" not in c:
                return c
    return None


def read_table(path: str) -> pd.DataFrame:
    """读取持仓表（csv / tsv / xlsx），全部按字符串读入以保住代码前导零。"""
    if not os.path.exists(path):
        raise SnapshotError(f"文件不存在：{path}")
    ext = os.path.splitext(path)[1].lower()
    if ext == ".xls":
        raise SnapshotError("不支持旧版 .xls，请用 Excel/WPS 另存为 .xlsx 或 .csv 后重试")
    if ext in (".xlsx", ".xlsm"):
        try:
            return pd.read_excel(path, dtype=str)
        except Exception as e:                      # noqa: BLE001
            raise SnapshotError(f"Excel 读取失败：{e}") from e

    last = None
    for sep in _SEPARATORS:
        for enc in _ENCODINGS:
            try:
                df = pd.read_csv(path, sep=sep, encoding=enc, dtype=str)
                if df.shape[1] >= 2:
                    return df
            except Exception as e:                  # noqa: BLE001
                last = e
    raise SnapshotError(f"CSV 读取失败（已尝试分隔符 {_SEPARATORS} / 编码 {_ENCODINGS}）：{last}")


def to_snapshot(df: pd.DataFrame, cash: float | None = None,
                as_of: str | None = None, source: str = "") -> dict:
    """把持仓表转成快照字典。重复代码行会累加（多账户/多行导出）。"""
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    cols = list(df.columns)

    code_col = _pick(cols, _CODE_KEYS)
    share_col = _pick(cols, _SHARES_KEYS)
    if not code_col:
        raise SnapshotError(f"未找到代码列。识别到的表头：{cols[:12]}")
    if not share_col:
        raise SnapshotError(f"未找到持仓数量列。识别到的表头：{cols[:12]}")

    name_col = _pick(cols, _NAME_KEYS)
    cost_col = _pick(cols, _COST_KEYS)
    price_col = _pick(cols, _PRICE_KEYS)

    merged: dict[str, dict] = {}
    dropped = 0
    for _, row in df.iterrows():
        code = normalize_code(row.get(code_col))
        shares = int(round(_num(row.get(share_col))))
        if not code or shares <= 0:
            dropped += 1
            continue
        item = merged.setdefault(code, {"code": code, "shares": 0})
        item["shares"] += shares
        if name_col and str(row.get(name_col) or "").strip():
            item["name"] = str(row.get(name_col)).strip()
        if cost_col:
            c = _num(row.get(cost_col))
            if c > 0:
                item["cost"] = round(c, 4)
        if price_col:
            p = _num(row.get(price_col))
            if p > 0:
                item["price"] = round(p, 4)

    if not merged:
        raise SnapshotError("文件中没有可用持仓行（代码为空或数量<=0）")

    cash_note = "from_file"
    if cash is None:
        from app import db
        cash = db.get_cash()
        cash_note = "from_ledger"

    return {
        "date": as_of or datetime.now().strftime("%Y-%m-%d"),
        "cash": round(float(cash), 2),
        "positions": [merged[k] for k in sorted(merged)],
        "source": source or "unknown",
        "imported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cash_source": cash_note,
        "rows_dropped": dropped,
    }


def snapshot_path(out: str | None = None) -> str:
    """默认与 reconcile.snapshot_path 保持一致（DB 同目录）。"""
    if out:
        return out
    from app import db
    base = os.path.dirname(db.DB_PATH) or "."
    return os.path.join(base, "broker_snapshot.json")


def write_snapshot(snap: dict, out: str | None = None) -> str:
    path = snapshot_path(out)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)          # 原子写，避免 reconcile 读到半个文件
    return path


def import_file(path: str, cash: float | None = None, as_of: str | None = None,
                out: str | None = None, dry_run: bool = False) -> dict:
    """导入券商导出文件并写快照；dry_run 只返回不落盘。"""
    df = read_table(path)
    snap = to_snapshot(df, cash=cash, as_of=as_of,
                       source=os.path.basename(path))
    if not dry_run:
        snap["written_to"] = write_snapshot(snap, out)
    return snap


def from_ledger(cash: float | None = None, as_of: str | None = None,
                out: str | None = None, dry_run: bool = False) -> dict:
    """以当前账本生成基准快照：仅用于验证对账链路通不通，不代表券商真实持仓。

    真实对账必须用券商导出文件覆盖，否则就是「自己跟自己对账」。
    """
    from app import db
    from app.account import core as account

    pos = account.positions()
    positions = []
    for code in sorted(pos):
        shares = int(pos[code].get("shares", 0) or 0)
        if shares <= 0:
            continue
        cost = float(pos[code].get("avg_cost", 0) or 0)
        positions.append({"code": code, "shares": shares, "cost": round(cost, 4)})

    snap = {
        "date": as_of or datetime.now().strftime("%Y-%m-%d"),
        "cash": round(float(db.get_cash() if cash is None else cash), 2),
        "positions": positions,
        "source": "ledger_baseline",
        "imported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cash_source": "from_ledger",
        "note": "以账本生成的基准快照，仅用于验证对账链路；真实对账请用券商导出文件覆盖该文件",
    }
    if not dry_run:
        snap["written_to"] = write_snapshot(snap, out)
    return snap


def summarize(snap: dict) -> str:
    """给 CLI 打印用的一行摘要。"""
    lines = [
        f"快照日期 {snap.get('date')}　来源 {snap.get('source')}　"
        f"现金 {snap.get('cash'):,.2f}（{snap.get('cash_source')}）",
        f"持仓 {len(snap.get('positions') or [])} 只，丢弃无效行 {snap.get('rows_dropped', 0)} 行",
    ]
    for p in snap.get("positions") or []:
        lines.append(f"  {p['code']} {p.get('name', '')} {p['shares']} 股"
                     + (f"  成本 {p['cost']}" if p.get("cost") else ""))
    if snap.get("written_to"):
        lines.append(f"已写入 {snap['written_to']}")
    if snap.get("note"):
        lines.append(f"注意：{snap['note']}")
    return "\n".join(lines)
