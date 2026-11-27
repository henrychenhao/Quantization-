"""持仓快照校准：以券商 App 的「持仓」页为准，把账本推到一致状态。

为什么需要这一步
----------------
交割单是最精确的事实源，但它不是随时能拿到的东西；券商持仓页却一直摆在
眼前——代码、股数、成本价，一眼就是全部当前状态。差别在于：

    快照只有「结果」，没有「过程」。
    它不告诉你哪天买的、什么价卖的、交了多少费。

所以校准能保证的只有三件事：当前股数、当前成本、当前现金与券商一致。
卖出价是估算的，历史上漏记的已实现盈亏会被压进一笔 `adjust` 成本调整行。
这不是偷懒，而是必须显式承认的边界：

- 仓位管理、风控闸门、退出纪律、组合结构 —— 只看当前持仓，校准后完全可用；
- 历史胜率、策略归因、持有期收益 —— 依赖真实成交，必须导交割单。

校准 vs 交割单
--------------
两者不是替代关系，而是先后关系：

1. 快照校准：解决「账本和券商对不上」，让持仓立刻正确可用；
2. 交割单对账：解决「账本记得不准」，补齐真实成交日与费用。

顺序反了会白忙：交割单里的成交要跟账本逐笔配对，账本连股数都不对时
配对必然失败。所以页面上的顺序也是校准在前、对账在后。

成本调整行（side='adjust'）
---------------------------
语义：从这一行起，该标的的累计成本覆盖为 `price × 当时的股数`。
它不改变股数、不改变现金，因此不参与净持仓校验，也不算一次成交。
让「券商成本口径」（摊薄成本，卖出亏损会抬高剩余持仓成本）能与
本项目「移动加权」口径共存，而不必伪造一堆虚假成交。
"""
from __future__ import annotations

import re

from app import db
from .core import _derive, positions
from .statement import _clean, _decode, _num, _norm_code, _norm_head

# 券商持仓页的列名别名：同花顺 / 东财 / 华泰 / 天风 各家叫法都不一样
_FIELDS = {
    "code": ("证券代码", "股票代码", "证券编号", "证券代号", "代码"),
    "name": ("证券名称", "股票名称", "名称", "证券简称"),
    "shares": ("持仓数量", "股票余额", "股份余额", "当前持仓", "证券数量",
               "持仓量", "持仓", "数量", "股数"),
    "cost": ("持仓成本", "摊薄成本", "参考成本", "保本价", "成本价", "成本"),
    "price": ("最新价格", "最新价", "当前价", "现价", "市价"),
}

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
PCT_RE = re.compile(r"-?\d+(?:\.\d+)?\s*%")

COST_TOL_ABS = 0.005        # 成本差 ≤ 半分钱 → 视为一致
COST_TOL_REL = 0.002        # 或 ≤ 0.2% → 视为一致
MAX_SHARES = 100_000_000
MAX_PRICE = 100_000.0


# ---------- 解析 ----------

def _split_cells(line: str) -> list[str]:
    """切分一行：制表符 / 逗号 / 分号 / 双空格（单空格留给极简行正则处理）。"""
    s = _clean(line)
    if "\t" in s:
        return [c.strip() for c in s.split("\t")]
    if "," in s or "，" in s:
        return [c.strip() for c in re.split(r"[,，]", s)]
    if ";" in s:
        return [c.strip() for c in s.split(";")]
    return [c.strip() for c in re.split(r"\s{2,}", s)]


def _map_head(cells: list[str]) -> dict[str, int]:
    """表头行 → {字段: 列号}。只做精确匹配：模糊前缀会把「持仓市值」当成「持仓」。"""
    out: dict[str, int] = {}
    for i, c in enumerate(cells):
        h = _norm_head(c)
        if not h:
            continue
        for key, aliases in _FIELDS.items():
            if key not in out and h in aliases:
                out[key] = i
    return out


def _validate(code: str, shares, cost, price, line: str) -> tuple[dict | None, str]:
    """校验并构造一行快照。返回 (row, 错误原因)。"""
    if not code:
        return None, "找不到 6 位证券代码"
    if shares is None or shares <= 0:
        return None, "持仓数量缺失或为 0（已清仓的标的不用填，系统会自动识别）"
    if shares > MAX_SHARES:
        return None, f"持仓数量 {shares:g} 超出合理范围"
    if abs(shares - round(shares)) > 1e-6:
        return None, f"持仓数量 {shares:g} 不是整数（是不是把市值填进来了？）"
    if cost is None or cost <= 0:
        return None, "成本价缺失"
    if cost > MAX_PRICE:
        return None, f"成本价 {cost:g} 超出合理范围"
    if price is not None and price <= 0:
        price = None
    return {"code": code, "shares": int(round(shares)), "cost": float(cost),
            "price": float(price) if price else None, "raw": line}, ""


def parse(raw) -> dict:
    """解析粘贴的持仓快照。

    支持两种格式：

    1. 带表头的表格粘贴（券商 App 复制 / Excel 卖出）——
       ``证券代码  证券名称  持仓数量  成本价  现价``，列顺序随意，可缺现价。
    2. 极简行，每行一句——
       ``601688 12400 18.891 17.300``（代码 股数 成本 [现价]），
       前面可带名称，但名称里不能有数字。

    返回 ``{rows, skipped, warnings, has_header}``。解析不了的行进 skipped
    并附原因——宁可让用户改一行，也不猜错股数把账本带跑偏。
    """
    text = _decode(raw)
    lines = [ln for ln in text.splitlines() if _clean(ln)]
    if not lines:
        raise ValueError("内容为空，请先粘贴券商持仓")

    header_at, mapping = None, {}
    for i, ln in enumerate(lines[:10]):
        cells = _split_cells(ln)
        if len(cells) < 2:
            continue
        m = _map_head(cells)
        if "code" in m and "shares" in m and "cost" in m:
            header_at, mapping = i, m
            break

    rows: list[dict] = []
    skipped: list[dict] = []
    warnings: list[str] = []
    body = lines[header_at + 1:] if header_at is not None else lines

    for ln in body:
        if header_at is not None:
            cells = _split_cells(ln)

            def cell(key):
                idx = mapping.get(key)
                return cells[idx] if idx is not None and idx < len(cells) else None

            code = _norm_code(cell("code"))
            row, err = _validate(code, _num(cell("shares")), _num(cell("cost")),
                                 _num(cell("price")), ln)
            if row is None:
                skipped.append({"line": ln, "reason": err})
                continue
            row["name"] = _clean(cell("name")) or None
            rows.append(row)
            continue

        m = CODE_RE.search(ln)
        if not m:
            skipped.append({"line": ln, "reason": "找不到 6 位证券代码"})
            continue
        code = _norm_code(m.group(1))
        # 先抹掉百分数（同花顺复制出来常有 -8.423%），避免被当成数字
        tail = PCT_RE.sub(" ", ln[m.end():])
        nums = NUM_RE.findall(tail)
        if len(nums) < 2:
            skipped.append({"line": ln, "reason": "代码后面至少要跟「股数 成本」两个数字"})
            continue
        if len(nums) > 3:
            skipped.append({"line": ln, "reason":
                            f"代码后面有 {len(nums)} 个数字，无法判断哪个是股数；"
                            f"请带上表头，或整理成「代码 股数 成本 现价」"})
            continue
        row, err = _validate(code, float(nums[0]), float(nums[1]),
                             float(nums[2]) if len(nums) >= 3 else None, ln)
        if row is None:
            skipped.append({"line": ln, "reason": err})
            continue
        row["name"] = _clean(ln[:m.start()]) or None
        rows.append(row)

    # 同一代码出现多次：以最后一行为准（券商分市场显示同一代码的情况极少）
    dedup: dict[str, dict] = {}
    for r in rows:
        if r["code"] in dedup:
            warnings.append(f"{r['code']} 出现多次，以最后一行为准")
        dedup[r["code"]] = r
    rows = list(dedup.values())

    if not rows:
        raise ValueError("没有解析出任何一行持仓，请检查格式"
                         + (f"（跳过 {len(skipped)} 行）" if skipped else ""))
    if not any(r["price"] for r in rows):
        warnings.append("没有读到现价：减仓/清仓的成交价将按成本价估算，"
                        "已实现盈亏不会体现在流水里（现金若填了则不受影响）")
    return {"rows": rows, "skipped": skipped, "warnings": warnings,
            "has_header": header_at is not None}


# ---------- 比对 ----------

def _name_map() -> dict[str, str]:
    return {r["code"]: r["name"] for r in db.list_watchlist()}


def _simulate(shares: float, cost: float, actions: list[dict]) -> tuple[float, float]:
    """模拟成交后的 (股数, 总成本)，口径与 core._derive 的移动加权一致。"""
    sh, c = float(shares), float(cost)
    for a in actions:
        if a["type"] == "buy":
            sh += a["shares"]
            c += a["price"] * a["shares"]
        elif a["type"] == "sell":
            avg = c / sh if sh > 0 else a["price"]
            sh = max(0.0, sh - a["shares"])
            c = max(0.0, c - avg * a["shares"])
    return sh, c


def diff(rows: list[dict], ledger: dict | None = None) -> dict:
    """快照 vs 账本，生成待执行动作（只读，不落库）。

    每项动作都标了估算性质：股数差是确定的，成交价是猜的（有现价用现价，
    没有就退到成本价）。成本差额单独算成 ``cost_shift``，让用户看清
    「这次校准会凭空抹平多少已实现盈亏」。
    """
    led = positions() if ledger is None else ledger
    names = _name_map()
    items: list[dict] = []
    seen: set[str] = set()

    for r in rows:
        code = r["code"]
        seen.add(code)
        cur = led.get(code) or {}
        cur_sh = int(cur.get("shares") or 0)
        cur_cost = float(cur.get("avg_cost") or 0.0)
        snap_sh, snap_cost = int(r["shares"]), float(r["cost"])
        px = r.get("price")
        delta = snap_sh - cur_sh

        actions: list[dict] = []
        if delta > 0:
            actions.append({"type": "buy", "code": code, "shares": delta,
                            "price": round(float(px or snap_cost), 4)})
            kind = "new" if cur_sh == 0 else "add"
        elif delta < 0:
            actions.append({"type": "sell", "code": code, "shares": -delta,
                            "price": round(float(px or cur_cost or snap_cost), 4)})
            kind = "close" if snap_sh == 0 else "reduce"
        else:
            kind = "match" if cur_sh else "new"

        # 成本对齐：先按动作模拟，再把总成本压到「快照成本 × 快照股数」
        sim_sh, sim_cost = _simulate(cur_sh, cur_cost * cur_sh, actions)
        target = snap_cost * snap_sh
        shift = target - sim_cost
        tol = max(COST_TOL_ABS * max(snap_sh, 1), abs(target) * COST_TOL_REL)
        if snap_sh > 0 and abs(shift) > tol:
            actions.append({"type": "adjust", "code": code,
                            "shares": snap_sh, "price": round(snap_cost, 4)})
        else:
            shift = 0.0

        items.append({
            "code": code, "name": r.get("name") or names.get(code) or code,
            "kind": kind, "snap_shares": snap_sh, "snap_cost": round(snap_cost, 4),
            "snap_price": px,
            "ledger_shares": cur_sh, "ledger_cost": round(cur_cost, 4),
            "delta_shares": snap_sh - cur_sh,
            "cost_shift": round(shift, 2),
            "est_price": px is None and snap_sh != cur_sh,
            "actions": actions,
        })

    # 账本有、快照没有 → 已清仓（券商持仓页只显示在仓标的）
    for code, cur in led.items():
        if code in seen:
            continue
        sh = int(cur.get("shares") or 0)
        if sh <= 0:
            continue
        cost = float(cur.get("avg_cost") or 0.0)
        items.append({
            "code": code, "name": names.get(code) or code, "kind": "close",
            "snap_shares": 0, "snap_cost": 0.0, "snap_price": None,
            "ledger_shares": sh, "ledger_cost": round(cost, 4),
            "delta_shares": -sh, "cost_shift": 0.0, "est_price": True,
            "actions": [{"type": "sell", "code": code, "shares": sh,
                         "price": round(cost, 4)}],
        })

    mv = sum(i["snap_shares"] * (i["snap_price"] or i["snap_cost"]) for i in items)
    return {
        "items": items,
        "summary": {
            "snap_rows": len(rows),
            "match": sum(1 for i in items if i["kind"] == "match"),
            "changed": sum(1 for i in items if i["kind"] in ("add", "reduce", "new", "cost")),
            "closed": sum(1 for i in items if i["kind"] == "close"),
            "cost_shift_total": round(sum(i["cost_shift"] for i in items), 2),
            "snap_market_value": round(mv, 2),
            "ledger_cash": round(db.get_cash(), 2),
            "ledger_market_value": round(sum(
                int(p["shares"]) * float(p["avg_cost"]) for p in led.values()), 2),
        },
    }


# ---------- 落库 ----------

_KIND_NOTE = {
    "buy": "快照校准·补记买入",
    "sell": "快照校准·补记卖出",
    "adjust": "快照校准·成本调整",
}


def apply(items: list[dict], cash: float | None = None,
          initial_cash: float | None = None) -> dict:
    """按勾选项落库：补记买卖流水 + 成本调整行，最后校准现金。

    ``cash`` 给定时直接以券商「可用」为准——这是最快让账本与 App 对上的方式，
    也让卖出价的估算误差不会漏到现金上。不给则按流水重推（会更保守，
    但卖出价猜错就会体现在现金里）。
    """
    if not items:
        raise ValueError("没有勾选任何待校准项")

    written: list[dict] = []
    for it in items:
        if it.get("apply") is False:
            continue
        code = _norm_code(it.get("code"))
        if not code:
            raise ValueError(f"标的代码无效：{it.get('code')}")
        for a in it.get("actions") or []:
            typ = a.get("type")
            if typ not in _KIND_NOTE:
                continue
            try:
                shares = int(a.get("shares") or 0)
                price = float(a.get("price") or 0)
            except (TypeError, ValueError):
                raise ValueError(f"{code} 的动作参数无法解析：{a}")
            if shares <= 0 or price <= 0:
                raise ValueError(f"{code} 的动作参数无效（股数与价格须大于 0）：{a}")
            tid = db.add_trade(None, code, typ, round(price, 4), shares, 0.0,
                               note=_KIND_NOTE[typ], origin="snapshot")
            written.append({"trade_id": tid, "code": code, "side": typ,
                            "shares": shares, "price": round(price, 4)})

    pos, derived_cash = _derive(db.list_trades())
    final_cash = float(cash) if cash is not None else derived_cash
    db.set_cash(final_cash)
    if initial_cash is not None:
        db.set_initial_cash(float(initial_cash))

    return {
        "written": written,
        "cash": round(final_cash, 2),
        "cash_source": "broker" if cash is not None else "derived",
        "initial_cash": round(db.get_initial_cash(), 2),
        "positions": {k: v["shares"] for k, v in pos.items()},
    }
