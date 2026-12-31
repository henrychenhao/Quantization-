"""买入前四道硬闸门：把「什么情况下不许买」变成可执行判断。

为什么单独做
------------
已有的闸门（1-6）回答的是「**这只票**能不能买」——数据质量、溢价、相关性、
danger 持仓、单标的与总仓位上限。它们拦不住一个更常见、也更贵的问题：

    **这只票现在，是不是一个可以被买的时点。**

追热点的账不是算错的，是买错的：能看见的时候价格已经反映，买到的是别人的
卖点。这个模块不判断标的好坏，只判断「现在买」这件事是否成立。

四道闸门（config.yaml 的 buy_gate 段）
--------------------------------------
① 位置闸  近 5 日涨幅 > max_run5（默认 20%）不买。
          依据：你能「看见」一个热点，等于价格已经反映，赔率已经下降。
② 时点闸  只在 earliest_entry（默认 14:30）之后下单。
          依据：开盘 5 分钟是全天情绪最贵的时候，也是追高最集中的时候。
③ 计划闸  必须先写出卖出条件（止损价 / 期限 / 证伪条件），写不出就不买。
          依据：把「买」从情绪行为变成签合同；签不出合同的票本来就不该买。
④ 现金闸  买入后现金占总资产 < min_cash_ratio（默认 20%）不买。
          依据：现金是选择权，不是闲置资金。

失败模式
--------
- 数据取不到（无 K 线 / 网络失败）→ 该道闸门记 SKIP，并在结论里显式写出
  「本次未校验」，**不静默放行**。静默失效比没有闸门更危险。
- config 无 buy_gate 段或 enabled=false → 整体关闭（向后兼容，不改变旧行为）。
- 记录/回溯场景（live=False）→ 不校验②时点闸，其余照常。
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, time as dtime

from app import db

# 项目根与其 config.yaml：cfg 未传时用绝对路径兜底读取，
# 避免调用方在非项目目录下运行时读到空配置而静默放行。
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_CONFIG_PATH = os.path.join(_ROOT, "config.yaml")

GATE_IDS = ("run5", "window", "plan", "cash")
GATE_NAMES = {
    "run5": "① 位置闸",
    "window": "② 时点闸",
    "plan": "③ 计划闸",
    "cash": "④ 现金闸",
}

DEFAULTS = {
    "enabled": True,
    "max_run5": 0.20,            # 近 5 日涨幅上限（20%）
    "enforce_window": True,      # 是否校验下单时点
    "earliest_entry": "14:30",   # 最早下单时间（HH:MM）
    "require_plan": True,        # 是否强制卖出计划
    "min_cash_ratio": 0.20,      # 买入后现金 / 总资产 下限
    "strict_on_missing": False,  # True = 数据缺失也算不通过（默认 SKIP）
}

# 常见无效证伪条件（写了等于没写）
_PLACEHOLDERS = {"", "无", "没有", "暂无", "看情况", "跌了就走", "亏了就卖",
                 "na", "n/a", "none", "-", "略"}


def rules_of(cfg: dict | None) -> dict:
    """读 buy_gate 配置；无该段 = 关闭（不改变既有行为）。

    cfg 为 None 表示调用点没传配置，此时自动读 config.yaml，而**不是**当作
    「已关闭」——漏传配置应退回默认保护，不该静默放行。若配置文件也读不到，
    返回值带 _source 说明来源，供 evaluate 在结论里显式标注。
    """
    source = "caller"
    if cfg is None:
        source = "config.yaml"
        if not os.path.exists(_CONFIG_PATH):
            cfg, source = None, "unavailable"
        else:
            try:
                from app.config import load_config
                cfg = load_config(_CONFIG_PATH)
            except Exception:                            # noqa: BLE001
                cfg, source = None, "unavailable"
    sec = (cfg or {}).get("buy_gate")
    if not isinstance(sec, dict):
        return {"enabled": False, "_source": source}
    out = dict(DEFAULTS)
    for k, v in sec.items():
        if v is not None:
            out[k] = v
    out["_source"] = source
    return out


# ---------------------------------------------------------------- 工具

def _parse_hhmm(s: str, default: dtime = dtime(14, 30)) -> dtime:
    try:
        h, m = str(s).split(":")
        return dtime(int(h), int(m))
    except (ValueError, AttributeError):
        return default


def _kline(code: str, cfg: dict):
    """取日线：本地优先，缺则拉取（失败返回 None，交给 SKIP 处理）。"""
    from app.datasource.kline_store import load_local, get_or_fetch
    kl = ((cfg.get("data") or {}).get("kline_dir")) or "data/kline"
    try:
        df = load_local(code, kl)
    except Exception:                                  # noqa: BLE001
        df = None
    if df is not None and len(df) >= 6:
        return df
    try:
        from app.datasource.akshare_source import AkShareSource, EastMoneySource
        got = get_or_fetch(code, AkShareSource(), kl, fallback=EastMoneySource())
        if got is not None and len(got) >= 6:
            return got
    except Exception:                                  # noqa: BLE001
        pass
    return df if (df is not None and len(df) > 0) else None


def _last_price(code: str, cfg: dict) -> float | None:
    df = _kline(code, cfg)
    if df is not None and len(df):
        try:
            return float(df["close"].iloc[-1])
        except Exception:                              # noqa: BLE001
            return None
    return None


def _account_totals(cfg: dict, own_code: str = "", own_price: float = 0.0) -> dict:
    """现金 / 持仓市值 / 总资产（缺价按最近成交价兜底）。"""
    from app.account import core as account
    cash = float(account.cash())
    pos = account.positions() or {}
    mv = 0.0
    for code, p in pos.items():
        shares = int(p.get("shares") or 0)
        if shares <= 0:
            continue
        px = own_price if (own_code and code == own_code and own_price) else None
        if not px:
            px = _last_price(code, cfg)
        if not px:
            px = float(db.last_trade_price(code) or p.get("avg_cost") or 0.0)
        mv += shares * float(px or 0.0)
    return {"cash": cash, "market_value": round(mv, 2),
            "total": round(cash + mv, 2)}


def _gate(status: str, detail: str, **extra) -> dict:
    return {"status": status, "detail": detail, **extra}


# ---------------------------------------------------------------- 四道闸门

def _gate_run5(code: str, price: float, cfg: dict, now: datetime, rules: dict) -> dict:
    df = _kline(code, cfg)
    if df is None or len(df) < 6:
        st = "reject" if rules.get("strict_on_missing") else "skip"
        return _gate(st, "无 K 线数据，本次未校验 5 日涨幅", value=None)
    try:
        closes = [float(x) for x in df["close"].tolist()]
        last_dt = df.index[-1]
        last_day = last_dt.date() if hasattr(last_dt, "date") else date.fromisoformat(str(last_dt)[:10])
    except Exception:                                  # noqa: BLE001
        return _gate("skip", "K 线格式异常，本次未校验 5 日涨幅", value=None)

    # 今天还没收盘 → 用当前价当最后一根；已有今日 K 线 → 用它
    if last_day != now.date():
        if price and price > 0:
            closes = closes + [float(price)]
        else:
            return _gate("skip", "缺少今日价格，本次未校验 5 日涨幅", value=None)
    elif price and price > 0:
        closes[-1] = float(price)

    if len(closes) < 6:
        return _gate("skip", "有效 K 线不足 6 根，本次未校验 5 日涨幅", value=None)
    run5 = closes[-1] / closes[-6] - 1 if closes[-6] else 0.0
    limit = float(rules.get("max_run5") or 0.0)
    if limit <= 0:
        return _gate("pass", f"近 5 日 {run5 * 100:+.1f}%（位置闸已关闭）", value=run5)
    if run5 > limit:
        return _gate("reject",
                     f"近 5 日 {run5 * 100:+.1f}%，超过上限 {limit * 100:.0f}%"
                     "（热点已被定价，买在这里是接别人的卖点）", value=run5)
    return _gate("pass", f"近 5 日 {run5 * 100:+.1f}%（上限 {limit * 100:.0f}%）",
                 value=run5)


def _gate_window(now: datetime, rules: dict, live: bool) -> dict:
    if not live:
        return _gate("skip", "记录/回溯场景，不校验下单时点")
    if not rules.get("enforce_window", True):
        return _gate("pass", "时点闸已关闭")
    try:
        from app.trading_calendar import in_trading_session
        trading = bool(in_trading_session(now))
    except Exception:                                  # noqa: BLE001
        trading = True
    if not trading:
        return _gate("skip", f"{now:%H:%M} 非交易时段，不校验下单时点")
    earliest = _parse_hhmm(rules.get("earliest_entry", "14:30"))
    if now.time() < earliest:
        return _gate("reject",
                     f"当前 {now:%H:%M}，早于窗口 {earliest:%H:%M}"
                     f"（开盘后 5 小时是情绪最贵的一段，尾盘再买）")
    if now.time() > dtime(15, 0):
        return _gate("skip", f"{now:%H:%M} 已收盘，不校验下单时点")
    return _gate("pass", f"当前 {now:%H:%M}，在 {earliest:%H:%M} 之后")


def _gate_plan(plan: dict | None, price: float, shares: int, now: datetime, rules: dict) -> dict:
    if not rules.get("require_plan", True):
        return _gate("pass", "计划闸已关闭")
    if not plan:
        return _gate("reject",
                     "未提供卖出计划：必须写明 止损价 / 期限 / 证伪条件（写不出就不买）")

    problems = []
    stop = plan.get("stop")
    try:
        stop = float(stop) if stop not in (None, "") else None
    except (TypeError, ValueError):
        stop = None
    if stop is None:
        problems.append("缺止损价")
    elif stop <= 0:
        problems.append("止损价必须为正")
    elif price and stop >= price:
        problems.append(f"止损价 {stop:.2f} 不低于买入价 {price:.2f}")

    deadline = plan.get("deadline")
    dl = None
    if deadline in (None, ""):
        problems.append("缺期限（计划失效日）")
    else:
        try:
            dl = date.fromisoformat(str(deadline)[:10])
            if dl < now.date():
                problems.append(f"期限 {dl} 已过期")
        except ValueError:
            problems.append("期限格式应为 YYYY-MM-DD")

    inv = str(plan.get("invalidate") or "").strip()
    if inv.lower() in _PLACEHOLDERS or len(inv) < 5:
        problems.append("证伪条件为空或过短（要写「什么情况下我承认买错了」）")

    if problems:
        return _gate("reject", "卖出计划不完整：" + "；".join(problems))

    risk_pct = (price - stop) / price if price else 0.0
    extra = {"value": round(risk_pct, 4), "stop": stop, "deadline": str(dl),
             "invalidate": inv,
             "max_loss": round((price - stop) * max(shares, 0), 2)}
    warn = ""
    if risk_pct > 0.12:
        warn = f"；注意止损距现价 {risk_pct * 100:.1f}%，单笔风险偏大"
    return _gate("pass",
                 f"止损 {stop:.2f}（−{risk_pct * 100:.1f}%）、期限 {dl}、证伪条件已写{warn}",
                 **extra)


def _gate_cash(code: str, price: float, shares: int, fee: float, cfg: dict, rules: dict) -> dict:
    if shares <= 0:
        return _gate("skip", "未提供买入数量，本次未校验现金占比")
    limit = float(rules.get("min_cash_ratio") or 0.0)
    if limit <= 0:
        return _gate("pass", "现金闸已关闭")
    t = _account_totals(cfg, own_code=code, own_price=price)
    total = t["total"]
    if total <= 0:
        return _gate("skip", "总资产为 0，本次未校验现金占比")
    amount = price * shares + max(fee, 0.0)
    cash_after = t["cash"] - amount
    ratio = cash_after / total
    if cash_after < 0:
        return _gate("reject", f"现金不足：需要 ¥{amount:,.0f}，可用 ¥{t['cash']:,.0f}",
                     value=ratio)
    if ratio < limit:
        return _gate("reject",
                     f"买入后现金 {ratio * 100:.1f}%（¥{cash_after:,.0f}），"
                     f"低于下限 {limit * 100:.0f}%（¥{total * limit:,.0f}）",
                     value=ratio)
    return _gate("pass", f"买入后现金 {ratio * 100:.1f}%（下限 {limit * 100:.0f}%）",
                 value=ratio)


# ---------------------------------------------------------------- 对外

def evaluate(code: str, price: float, shares: int = 0, plan: dict | None = None,
             *, cfg: dict | None = None, now: datetime | None = None,
             live: bool = True, fee: float = 0.0,
             only: tuple[str, ...] | None = None) -> dict:
    """跑四道闸门，返回结构化结论。passed=False 即禁止买入。

    only 可只跑其中几道（信号跟随路径没有「卖出计划」概念，传 ("run5","cash")）。
    """
    rules = rules_of(cfg)
    now = now or datetime.now()
    picked = tuple(only) if only else GATE_IDS
    base = {"code": str(code).strip(), "price": round(float(price or 0), 4),
            "shares": int(shares or 0), "checked_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "amount": round(float(price or 0) * int(shares or 0), 2),
            "config_source": rules.get("_source") or "caller"}

    if not rules.get("enabled"):
        src = rules.get("_source") or "caller"
        if src == "unavailable":
            why = f"买入闸门未启用：配置文件读取失败（{_CONFIG_PATH}），本次未做任何拦截"
        elif src == "config.yaml":
            why = "买入闸门未启用（config.yaml 无 buy_gate 段或 enabled=false）"
        else:
            why = "买入闸门未启用（调用方传入的配置里没有 buy_gate 段或 enabled=false）"
        return {**base, "verdict": "DISABLED", "passed": True, "gates": [],
                "reasons": [why], "metrics": {}, "config_source": src}

    gates = []
    for gid in picked:
        if gid == "run5":
            g = _gate_run5(base["code"], base["price"], cfg or {}, now, rules)
        elif gid == "window":
            g = _gate_window(now, rules, live)
        elif gid == "plan":
            g = _gate_plan(plan, base["price"], base["shares"], now, rules)
        elif gid == "cash":
            g = _gate_cash(base["code"], base["price"], base["shares"], fee, cfg or {}, rules)
        else:
            continue
        gates.append({"id": gid, "name": GATE_NAMES.get(gid, gid), **g})

    rejected = [g for g in gates if g["status"] == "reject"]
    skipped = [g for g in gates if g["status"] == "skip"]
    reasons = [f"{g['name']} {g['detail']}" for g in rejected]
    if skipped and not rejected:
        reasons = [f"{g['name']} 未校验（{g['detail']}）" for g in skipped]

    metrics = {}
    for g in gates:
        if g["id"] == "run5" and g.get("value") is not None:
            metrics["run5"] = round(float(g["value"]), 4)
        if g["id"] == "cash" and g.get("value") is not None:
            metrics["cash_ratio_after"] = round(float(g["value"]), 4)
        if g["id"] == "plan" and g.get("stop") is not None:
            metrics.update({"stop": g["stop"], "deadline": g["deadline"],
                            "risk_pct": g.get("value"), "max_loss": g.get("max_loss")})

    return {**base,
            "verdict": "REJECT" if rejected else ("PASS_WITH_SKIP" if skipped else "PASS"),
            "passed": not rejected,
            "gates": gates,
            "reasons": reasons,
            "metrics": metrics}


def summary_line(res: dict) -> str:
    """一行结论，便于推送/日志。"""
    if res.get("verdict") == "DISABLED":
        return "买入闸门未启用"
    if res.get("passed"):
        tail = "；".join(res.get("reasons") or [])
        return f"可通过{('（' + tail + '）') if tail else ''}"
    return "禁止买入 — " + "；".join(res.get("reasons") or [])


def log_result(res: dict, source: str = "cli", note: str = "") -> int | None:
    """把一次检查结果落库（用于统计「这个月追了几次高」）。"""
    try:
        return db.add_buy_gate_log(
            code=res.get("code", ""), price=res.get("price"), shares=res.get("shares"),
            verdict=res.get("verdict", ""), reasons=res.get("reasons") or [],
            gates=res.get("gates") or [], metrics=res.get("metrics") or {},
            source=source, note=note)
    except Exception:                                  # noqa: BLE001
        return None


def history(limit: int = 50) -> list[dict]:
    return db.list_buy_gate_log(limit)


def stats(days: int = 30) -> dict:
    """近 N 天通过率与违规构成——回答「我的买入有多少是不该买的」。"""
    rows = db.list_buy_gate_log(limit=1000)
    if not rows:
        return {"days": days, "total": 0, "pass": 0, "reject": 0,
                "override": 0, "pass_rate": None, "by_gate": {}}
    cutoff = datetime.now().timestamp() - days * 86400
    keep = []
    for r in rows:
        try:
            ts = datetime.strptime(str(r["created_at"])[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            ts = cutoff
        if ts >= cutoff:
            keep.append(r)
    by_gate: dict[str, int] = {}
    for r in keep:
        if r["verdict"] != "REJECT":
            continue
        for g in json.loads(r["gates"] or "[]"):
            if g.get("status") == "reject":
                by_gate[g["id"]] = by_gate.get(g["id"], 0) + 1
    passed = sum(1 for r in keep if r["verdict"] in ("PASS", "PASS_WITH_SKIP"))
    reject = sum(1 for r in keep if r["verdict"] == "REJECT")
    override = sum(1 for r in keep if r["verdict"] == "OVERRIDE")
    checked = passed + reject
    return {"days": days, "total": len(keep), "pass": passed, "reject": reject,
            "override": override,
            "pass_rate": round(passed / checked, 3) if checked else None,
            "by_gate": by_gate}
