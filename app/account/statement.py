"""券商交割单对账：把券商导出的成交明细与账本逐笔核对。

为什么需要
----------
账本里的存量持仓是「按当前持仓反推」录入的，必然缺两样东西：

1. **真实成交日**——`traded_at` 记的是录入时间，持有天数全错；
2. **真实费用**——导入时无从得知，一律填 0，导致持仓成本系统性偏低。

两者的后果不同但都实在：持有天数错 → 时间止损与移动止损的峰值区间错；
费用为 0 → 每笔盈亏都少算一笔成本，小单尤其明显（佣金最低 5 元，
一笔 3000 元的交易费率能达到 0.17%，足以吃掉一整个网格档位的利润）。

券商 App 都能导出「成交明细 / 交割单」，里面两样都有。本模块只做**对账**：
逐笔比对、列出差异、给出建议动作；落库一律由用户勾选后调用 `apply()`。
算法猜错的代价是账本被污染，而这个代价不可逆。

兼容性
------
券商导出格式差异极大（列名、编码、分隔符、表头前的说明行），这里做三件事：

- 列名别名表覆盖华泰/中信/东财/国君/招商/银河等常见写法；
- 自动定位表头行（跳过「资金账号：xxx」之类的抬头）、自动识别分隔符；
- 编码按 utf-8-sig → gbk → gb18030 依次尝试（券商导出多为 GBK）。

费用口径
--------
优先用「佣金/手续费 + 印花税 + 过户费 + 其他」各项相加；若只有合计列则用合计
再加印花税（多数券商把过户费并入手续费，印花税单列）；都没有时用
`|发生金额| - 成交金额` 反推。反推值只用于交叉校验，标记 `fee_src='derived'`
让人知道这个数是怎么来的。
"""
from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from difflib import SequenceMatcher

from app import db

# ---------------------------------------------------------------- 列名别名
# 顺序即优先级：同一含义有多个列时取表中靠前的那个
ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("成交日期", "发生日期", "交易日期", "委托日期", "日期", "成交时间", "发生时间"),
    "code": ("证券代码", "股票代码", "基金代码", "证券编码", "代码"),
    "name": ("证券名称", "股票名称", "基金名称", "名称"),
    "side": ("买卖标志", "买卖方向", "操作", "委托类别", "摘要", "业务名称",
             "交易类别", "成交类型", "方向", "业务标志"),
    "shares": ("成交数量", "成交股数", "发生数量", "数量", "成交笔数"),
    "price": ("成交均价", "成交价格", "成交价", "均价", "价格"),
    "amount": ("成交金额", "发生金额", "成交额", "金额"),
    "commission": ("佣金",),
    "flat_fee": ("手续费", "交易费用", "费用", "总费用", "交易手续费", "杂费"),
    "stamp_tax": ("印花税",),
    "transfer_fee": ("过户费",),
    "other_fee": ("经手费", "证管费", "规费", "其他费用", "附加费"),
}

# 方向归一：值为 buy / sell / dividend；None 表示该行不是成交（转账、结息、撤单等）
_BUY_KW = ("买入", "买进", "证券买入", "担保品买入", "融资买入", "申购", "认购", "受让")
_SELL_KW = ("卖出", "卖出成交", "证券卖出", "担保品卖出", "融券卖出", "赎回")
_DIV_KW = ("红利", "股息", "分红", "派息", "股息入账")
# 明确不是成交的行（银证转账、结息、指定交易、撤单……）
_IGNORE_KW = ("转账", "转存", "转出", "转入", "利息", "结息", "指定", "撤单",
              "废单", "申购款", "中签", "配号", "托管")

DECIMAL_RE = re.compile(r"-?\d+(?:\.\d+)?")


# ---------------------------------------------------------------- 解析辅助
def _clean(v) -> str:
    """去 BOM、全角空格、首尾空白与包裹引号。"""
    if v is None:
        return ""
    s = str(v).replace("\ufeff", "").replace("\u3000", " ").replace("\xa0", " ")
    return s.strip().strip('"').strip("'")


def _norm_head(v) -> str:
    """表头归一：去掉括号注释与空白，便于匹配（"成交金额(元)" → "成交金额"）。"""
    s = re.sub(r"[（(].*?[)）]", "", _clean(v))
    return re.sub(r"\s+", "", s)


def _num(v) -> float | None:
    """从单元格取数：支持 "1,234.50"、"¥5.00"、空/'-'返回 None。"""
    s = _clean(v).replace(",", "").replace("，", "").replace("¥", "").replace("￥", "")
    if not s or s in ("-", "--", "—", "/"):
        return None
    m = DECIMAL_RE.search(s)
    return float(m.group()) if m else None


def _norm_code(v) -> str:
    """代码归一：去市场前缀/后缀，补足 6 位（Excel 会把 002747 存成 2747）。"""
    s = _clean(v).upper().replace("SH", "").replace("SZ", "").replace("BJ", "")
    digits = re.sub(r"\D", "", s)
    return digits.zfill(6) if 4 <= len(digits) <= 6 else ""


def _classify(text: str) -> str | None:
    """按文本判定行类型。先判忽略词，再判方向——"申购款退回"这类含"申购"的
    行如果先判方向会被误当成买入。"""
    t = _clean(text)
    if not t:
        return None
    if any(k in t for k in _IGNORE_KW):
        return None
    if any(k in t for k in _DIV_KW):
        return "dividend"
    # 卖出先于买入判断："买入撤单"已被忽略词挡掉，剩余冲突极少
    if any(k in t for k in _SELL_KW):
        return "sell"
    if any(k in t for k in _BUY_KW):
        return "buy"
    return None


def _sniff_delimiter(sample: str) -> str:
    """逗号 / 制表符 / 分号，按出现次数取最多的一个。"""
    counts = {d: sample.count(d) for d in (",", "\t", ";")}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _decode(raw) -> str:
    """解码交割单：券商导出多为 GBK，先试 UTF-8（带 BOM）再降级。"""
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8-sig", "gbk", "gb18030", "utf-8"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _map_header(cells: list[str]) -> dict[str, int]:
    """表头 → {规范字段: 列号}。只认完整匹配，避免"金"匹配到无关列。"""
    heads = [_norm_head(c) for c in cells]
    mapping: dict[str, int] = {}
    for field, names in ALIASES.items():
        for name in names:
            if name in heads:
                mapping[field] = heads.index(name)
                break
    return mapping


def _find_header(rows: list[list[str]]) -> int | None:
    """定位表头行：必须同时含「代码类」与「数量类」列，否则视为抬头说明行。"""
    best, best_score = None, 0
    for i, cells in enumerate(rows[:30]):
        m = _map_header(cells)
        score = len(m)
        if "code" in m and "shares" in m and score > best_score:
            best, best_score = i, score
    return best


# ---------------------------------------------------------------- 费用
def _fee_of(row: dict, cash_flow: float | None) -> tuple[float, str, dict]:
    """算出该行费用，返回 (fee, 来源, 明细)。口径见模块文档。"""
    parts = {
        "commission": float(row.get("commission") or 0),
        "flat": float(row.get("flat_fee") or 0),
        "stamp": float(row.get("stamp_tax") or 0),
        "transfer": float(row.get("transfer_fee") or 0),
        "other": float(row.get("other_fee") or 0),
    }
    if parts["flat"] > 0:
        # 多数券商把佣金与过户费合并进「手续费」，印花税单列
        return parts["flat"] + parts["stamp"] + parts["other"], "columns", parts
    detail = parts["commission"] + parts["stamp"] + parts["transfer"] + parts["other"]
    if detail > 0:
        return detail, "columns", parts

    # 兜底：用发生金额反推（买入时发生金额含费用，卖出时已扣费用）
    amount = abs(float(row.get("amount") or 0))
    if cash_flow is not None and amount > 0:
        derived = abs(cash_flow) - amount
        if 0 <= derived <= amount * 0.02:      # 费率超过 2% 只可能是脏数据
            return round(derived, 2), "derived", parts
    return 0.0, "unknown", parts


# ---------------------------------------------------------------- 主解析
def parse(raw) -> dict:
    """解析交割单文本/字节 → 标准化成交记录。

    返回 {rows, skipped, warnings, header, mapping, encoding_hint}。
    rows 里每条：{date, code, name, side, shares, price, amount, fee, fee_src, fee_parts, raw}
    """
    text = _decode(raw)
    if not text.strip():
        raise ValueError("内容为空")
    delim = _sniff_delimiter("\n".join(text.splitlines()[:60]))
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    hi = _find_header(rows)
    if hi is None:
        raise ValueError("未找到表头：需含「证券代码」与「成交数量」两列。"
                         "请导出「成交明细/交割单」而不是「资金流水」。")
    mapping = _map_header(rows[hi])
    warnings: list[str] = []
    if "price" not in mapping:
        warnings.append("未识别到成交价格列，将用成交金额 ÷ 数量反推")

    out, skipped = [], []
    for r in rows[hi + 1:]:
        if not any(_clean(c) for c in r):
            continue

        def cell(field):
            idx = mapping.get(field)
            return r[idx] if idx is not None and idx < len(r) else ""

        code = _norm_code(cell("code"))
        raw_side = " ".join(_clean(cell("side")).split())
        side = _classify(raw_side) or _classify(_clean(cell("name")))
        shares = _num(cell("shares"))
        price = _num(cell("price"))
        amount = _num(cell("amount"))

        if not code or side is None or not shares or shares <= 0:
            if _clean(cell("code")) or raw_side:
                skipped.append({"reason": "非成交行或字段不全",
                                "cells": [_clean(c)[:20] for c in r[:8]]})
            continue
        if side == "dividend":
            # 分红行：数量是股数、单价是每股派息，费用是红利税
            fee, src, parts = _fee_of({}, None)
            out.append({"date": _clean(cell("date"))[:10], "code": code,
                        "name": _clean(cell("name")), "side": "dividend",
                        "shares": int(shares), "price": price or 0.0,
                        "amount": amount or 0.0, "fee": fee,
                        "fee_src": src, "fee_parts": parts, "raw": raw_side})
            continue

        if not price or price <= 0:
            if amount and shares:
                price = round(amount / shares, 4)
            else:
                skipped.append({"reason": "缺少价格与金额",
                                "cells": [_clean(c)[:20] for c in r[:8]]})
                continue

        # 「发生金额」是含费现金流（买入为负、卖出为正），可反推费用。
        # 不能复用 amount 列号——别名表会优先选中「成交金额」，两者同时存在时
        # 恰好指向不含费的那个，反推出的费用永远是 0。
        cash_flow = None
        heads = [_norm_head(c) for c in rows[hi]]
        for kw in ("发生金额", "发生额", "净金额"):
            if kw in heads:
                idx = heads.index(kw)
                if idx < len(r):
                    cash_flow = _num(r[idx])
                break
        fee_parts_in = {k: _num(cell(k)) for k in ("commission", "flat_fee", "stamp_tax",
                                                   "transfer_fee", "other_fee")}
        fee_parts_in["amount"] = amount        # 反推口径要用含费前的成交金额
        fee, src, parts = _fee_of(fee_parts_in, cash_flow)
        if src == "unknown":
            warnings.append(f"{code} {_clean(cell('date'))[:10]} 未识别到费用列，费用记为 0")

        out.append({
            "date": _clean(cell("date"))[:10],
            "code": code, "name": _clean(cell("name")), "side": side,
            "shares": int(shares), "price": round(price, 4),
            "amount": round(amount if amount else price * shares, 2),
            "fee": round(fee, 2), "fee_src": src, "fee_parts": parts,
            "raw": raw_side,
        })

    if not out:
        raise ValueError("未解析出任何成交记录。若导出的是「资金流水」请改导「成交明细」；"
                         "也可能是导出区间内没有成交。")
    out.sort(key=lambda x: (x["date"], x["code"]))
    return {"rows": out, "skipped": skipped, "warnings": sorted(set(warnings)),
            "header": [_clean(c) for c in rows[hi]], "mapping": mapping}


# ---------------------------------------------------------------- 对账
def _eff_date(trade: dict) -> str:
    """账本一侧的有效日期：真实建仓日优先，其次成交/录入时间。"""
    return (trade.get("build_date") or (trade.get("traded_at") or "")[:10] or "")[:10]


def _days_between(a: str, b: str) -> int:
    """两个 YYYY-MM-DD 相差的天数；任一为空返回一个大数（排序时排最后）。"""
    from datetime import date
    try:
        ya, ma, da = (int(x) for x in a[:10].split("-"))
        yb, mb, db_ = (int(x) for x in b[:10].split("-"))
        return abs((date(ya, ma, da) - date(yb, mb, db_)).days)
    except (ValueError, TypeError):
        return 9999


def _pair_score(s: dict, t: dict) -> tuple[float, int, int]:
    """配对打分：价格接近优先，其次日期接近，再次数量相等。

    不把日期当硬条件——导入流水的 traded_at 是录入时间，可能差几个月，
    真实日期又可能还没填。价格与数量才是同一笔成交的指纹。
    """
    price_diff = abs(s["price"] - float(t["price"])) / max(float(t["price"]), 1e-9)
    return (price_diff, _days_between(s["date"], _eff_date(t)),
            0 if s["shares"] == int(t["shares"]) else 1)


def reconcile(stmt_rows: list[dict], ledger: list[dict] | None = None,
              price_tol: float = 0.01) -> dict:
    """逐笔配对并分类差异。只读，不改任何数据。

    配对按 (代码, 方向) 分组，组内贪心匹配：对每条交割单记录，挑价格最接近且
    尚未配对的账本流水。同码同向同时有多次成交时，价格差 + 日期差是可靠判据。
    """
    trades = ledger if ledger is not None else [dict(r) for r in db.list_trades()]
    trades = [t for t in trades if t["side"] in ("buy", "sell", "dividend")]

    pool: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for t in trades:
        pool[(t["code"], t["side"])].append(t)

    pairs, stmt_only = [], []
    for s in stmt_rows:
        cands = pool.get((s["code"], s["side"])) or []
        if not cands:
            stmt_only.append(s)
            continue
        # 优先取数量完全一致的（同一笔成交股数不会变），再按价格/日期排序
        same = [t for t in cands if int(t["shares"]) == s["shares"]]
        pick = min(same or cands, key=lambda t: _pair_score(s, t))
        pool[(s["code"], s["side"])].remove(pick)
        pairs.append({"stmt": s, "ledger": pick})

    ledger_only = [t for lst in pool.values() for t in lst]

    # 交割单覆盖区间：区间外的「账本独有」只是导出范围不够，不是真问题
    dates = sorted(x["date"] for x in stmt_rows if x["date"])
    rng = {"start": dates[0] if dates else None, "end": dates[-1] if dates else None}

    out_pairs = []
    for p in pairs:
        s, t = p["stmt"], p["ledger"]
        ledger_fee = float(t["fee"] or 0)
        price_diff = s["price"] / float(t["price"]) - 1 if t["price"] else 0.0
        issues, actions = [], []

        if int(t["shares"]) != s["shares"]:
            issues.append({"kind": "shares", "ledger": int(t["shares"]), "stmt": s["shares"],
                           "text": f"股数不一致：账面 {t['shares']} / 交割单 {s['shares']}"})
        if abs(price_diff) > price_tol:
            issues.append({"kind": "price", "ledger": float(t["price"]), "stmt": s["price"],
                           "text": f"成交价不一致：账面 {t['price']:.3f} / 交割单 {s['price']:.3f}"
                                   f"（{price_diff:+.2%}）"})
            actions.append({"type": "update_price", "value": s["price"]})

        if s["fee"] > 0 and abs(ledger_fee - s["fee"]) > 0.01:
            if ledger_fee == 0:
                issues.append({"kind": "fee", "ledger": 0.0, "stmt": s["fee"],
                               "text": f"账面费用为 0，交割单为 ¥{s['fee']:.2f}"})
                actions.append({"type": "fill_fee", "value": s["fee"]})
            else:
                issues.append({"kind": "fee", "ledger": ledger_fee, "stmt": s["fee"],
                               "text": f"费用不一致：账面 ¥{ledger_fee:.2f} / 交割单 ¥{s['fee']:.2f}"})
                actions.append({"type": "fill_fee", "value": s["fee"]})

        eff = _eff_date(t)
        if s["date"] and eff and s["date"] != eff:
            gap = _days_between(s["date"], eff)
            if t.get("build_date"):
                # 已确认过建仓日却与交割单不符 → 以交割单为准（它有法律效力）
                issues.append({"kind": "date", "ledger": eff, "stmt": s["date"],
                               "text": f"建仓日与交割单不符：账面 {eff} / 交割单 {s['date']}"})
                actions.append({"type": "build_date", "value": s["date"]})
            elif gap > 3:
                issues.append({"kind": "date", "ledger": eff, "stmt": s["date"],
                               "text": f"成交日不一致：账面 {eff} / 交割单 {s['date']}"
                                       f"（差 {gap} 天，账面大概率是录入时间）"})
                actions.append({"type": "build_date", "value": s["date"]})

        status = ("shares_mismatch" if any(i["kind"] == "shares" for i in issues) else
                  "price_mismatch" if any(i["kind"] == "price" for i in issues) else
                  "fee_mismatch" if any(i["kind"] == "fee" for i in issues) else
                  "date_mismatch" if any(i["kind"] == "date" for i in issues) else "ok")
        out_pairs.append({
            "trade_id": t["id"], "code": s["code"], "name": s.get("name") or "",
            "side": s["side"], "status": status, "issues": issues, "actions": actions,
            "stmt": s, "ledger": {
                "id": t["id"], "price": float(t["price"]), "shares": int(t["shares"]),
                "fee": ledger_fee, "date": eff, "traded_at": t.get("traded_at"),
                "build_date": t.get("build_date"), "origin": t.get("origin"),
                "note": t.get("note") or "",
            },
        })

    # 账本独有：分「导出区间外」与「区间内缺失」——前者不用管，后者是真漏账
    out_lo = []
    for t in ledger_only:
        eff = _eff_date(t)
        in_range = bool(rng["start"] and rng["end"] and rng["start"] <= eff <= rng["end"])
        out_lo.append({
            "trade_id": t["id"], "code": t["code"], "side": t["side"],
            "price": float(t["price"]), "shares": int(t["shares"]),
            "fee": float(t["fee"] or 0), "date": eff,
            "origin": t.get("origin"), "note": t.get("note") or "",
            "in_range": in_range,
            "status": "missing_in_statement" if in_range else "out_of_range",
        })
    out_lo.sort(key=lambda x: (not x["in_range"], x["date"]))

    n = defaultdict(int)
    for p in out_pairs:
        n[p["status"]] += 1
    summary = {
        "stmt_rows": len(stmt_rows),
        "ledger_rows": len(trades),
        "matched": len(out_pairs),
        "ok": n["ok"],
        "fee_mismatch": n["fee_mismatch"],
        "date_mismatch": n["date_mismatch"],
        "price_mismatch": n["price_mismatch"],
        "shares_mismatch": n["shares_mismatch"],
        "ledger_only": len(out_lo),
        "ledger_only_in_range": sum(1 for x in out_lo if x["in_range"]),
        "stmt_only": len(stmt_only),
        # 少记的费用总额：只看「交割单更高」的差额，把「账面已记 5 元、
        # 实际 16.47 元」这类半记也纳入——否则漏记金额会被低估。
        "fee_gap": round(sum(max(0.0, p["stmt"]["fee"] - float(p["ledger"]["fee"] or 0))
                             for p in out_pairs), 2),
        "range": rng,
        "actions": sum(len(p["actions"]) for p in out_pairs),
    }
    return {"pairs": out_pairs, "ledger_only": out_lo, "stmt_only": stmt_only,
            "summary": summary}


def preview(raw, ledger: list[dict] | None = None) -> dict:
    """一步到位：解析 + 对账。Web 接口直接用这个。"""
    parsed = parse(raw)
    rec = reconcile(parsed["rows"], ledger)
    return {"parse": {k: v for k, v in parsed.items() if k != "rows"},
            "rows": parsed["rows"], **rec}


# ---------------------------------------------------------------- 落库
def apply(decisions: list[dict], add_rows: list[dict] | None = None) -> dict:
    """按用户勾选的决定改账本，最后统一重推现金与持仓。

    decisions 每项：{trade_id, fill_fee?, build_date?, update_price?}
    只改传了字段的列，未传的保持原值——避免「点一下把别的字段也覆盖了」。

    一次性改多笔后再统一 `_derive` 一次，而不是逐笔重推：逐笔会在中间态
    触发「现金为负」的误拒（先加费用再加价格时可能瞬时为负）。
    """
    from .core import _derive

    rows = {int(r["id"]): dict(r) for r in db.list_trades()}
    applied, errors = [], []
    for d in decisions or []:
        tid = int(d.get("trade_id") or 0)
        row = rows.get(tid)
        if row is None:
            errors.append({"trade_id": tid, "reason": "流水不存在"})
            continue
        changed = {}
        if "fill_fee" in d and d["fill_fee"] is not None:
            fee = float(d["fill_fee"])
            if fee < 0:
                errors.append({"trade_id": tid, "reason": "费用不能为负"})
                continue
            if abs(fee - float(row["fee"] or 0)) > 0.001:
                changed["fee"] = fee
        if "update_price" in d and d["update_price"]:
            price = float(d["update_price"])
            if price <= 0:
                errors.append({"trade_id": tid, "reason": "价格必须大于 0"})
                continue
            if abs(price - float(row["price"])) > 1e-9:
                changed["price"] = price
        if not changed and not d.get("build_date"):
            continue
        for k, v in changed.items():
            row[k] = v
            db.update_trade(tid, row["price"], int(row["shares"]), float(row["fee"] or 0),
                            row.get("note"))
        bd_raw = d.get("build_date") or d.get("update_build_date")
        if bd_raw:
            bd = str(bd_raw)[:10]
            db.set_trade_build_date(tid, bd, "statement")
            row["build_date"] = bd
        applied.append({"trade_id": tid, "code": row["code"], **changed,
                        "build_date": row.get("build_date")})

    def _dup_of(r) -> dict | None:
        """找一笔「同代码 + 同方向 + 同股数 + 同日期 + 价格接近」的已有流水。

        重复补录会让持仓翻倍、现金对不上，而用户第二次粘贴同一张交割单
        是很容易发生的事（对账页面不清空就没收起来）。
        """
        code0 = _norm_code(r.get("code"))
        day0 = (r.get("date") or "")[:10]
        px0 = float(r.get("price") or 0)
        for row in list(rows.values()):
            if (row["code"] == code0 and row["side"] == r.get("side")
                    and int(row["shares"]) == int(r.get("shares") or 0)
                    and _eff_date(row) == day0
                    and abs(float(row["price"]) - px0) <= max(0.001, px0 * 0.005)):
                return row
        return None

    added, skipped_dup = [], []
    for r in add_rows or []:
        code = _norm_code(r.get("code"))
        side = r.get("side")
        shares = int(r.get("shares") or 0)
        price = float(r.get("price") or 0)
        if not code or side not in ("buy", "sell", "dividend") or shares <= 0 or price < 0:
            errors.append({"trade_id": None, "reason": f"新增记录字段不全：{r}"})
            continue
        hit = _dup_of(r)
        if hit:
            skipped_dup.append({"code": code, "date": (r.get("date") or "")[:10],
                                "reason": f"已存在相同成交（流水 #{hit['id']}），跳过"})
            continue
        tid = db.add_trade(None, code, side, price, shares, float(r.get("fee") or 0),
                           note=r.get("note") or "交割单补录", origin="statement",
                           build_date=(r.get("date") or "")[:10] or None)
        if r.get("date"):
            db.set_trade_build_date(tid, str(r["date"])[:10], "statement")
        added.append({"trade_id": tid, "code": code, "side": side,
                      "shares": shares, "price": price, "fee": float(r.get("fee") or 0)})
        # 让同一批里的重复行也能被拦住
        rows[tid] = {"id": tid, "code": code, "side": side, "price": price,
                     "shares": shares, "fee": float(r.get("fee") or 0),
                     "traded_at": None, "build_date": (r.get("date") or "")[:10] or None}

    if applied or added:
        _, cash = _derive(db.list_trades())
        db.set_cash(cash)
    else:
        cash = db.get_cash()
    return {"applied": applied, "added": added, "skipped_dup": skipped_dup,
            "errors": errors, "cash": round(cash, 2)}
