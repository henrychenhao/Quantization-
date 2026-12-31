"""FastAPI 应用：回测工作台 + 自选监控 + 信号中心 + 账户账本。

启动：main.py serve
"""
import json
import os

import pandas as pd
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app import db
from app.account import core as account
from app.backtest.engine import Fees, run_backtest
from app.backtest.report import compute_metrics
from app.backtest import validation as bt_validation
from app.config import load_config
from app.datasource import etf_premium, industry_map, sector, stock_dict
from app.datasource.akshare_source import AkShareSource, INDEX_CODES
from app.datasource.base import is_etf
from app.datasource.kline_store import get_or_fetch
from app.engine import signals as signal_engine
from app.engine import signal_state
from app.engine.outcome import strategy_stats
from app.engine.recommend import CATEGORY, recommend
from app.notify import wecom
from app.strategy import registry
from app.trading_calendar import in_trading_session

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE, "static")
TEMPLATE_DIR = os.path.join(BASE, "templates")

app = FastAPI(title="A股半自动量化")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATE_DIR)

cfg = load_config()
db.init_db()
db.seed_watchlist(cfg.get("watchlist", []))
db.init_cash(cfg.get("account", {}).get("initial_cash", 100000))
wecom.init(cfg.get("push", {}))


@app.on_event("startup")
def _warm_stock_dict():
    """服务启动时后台预热全市场标的字典（缺失/过期时自动拉取，不阻塞启动）。"""
    from app import selfcheck, version
    version.log_startup()
    try:
        selfcheck.run(cfg)
    except Exception as e:
        print(f"[selfcheck] 启动自检失败：{e}")
    stock_dict.ensure_ready_async()

def _strategy_meta() -> list[dict]:
    """页面用策略列表（动态：含调参副本与调参后参数），供回测/自选/信号页渲染。"""
    return [{"code": k, "name": s.name, "params": dict(s.params)}
            for k, s in registry.all_strategies().items()]


def _to(m: dict) -> dict:
    out = {}
    for k, v in m.items():
        if isinstance(v, pd.Timestamp):
            out[k] = v.strftime("%Y-%m-%d")
        elif hasattr(v, "item"):
            out[k] = v.item()
        else:
            out[k] = v
    return out


def _safe(v):
    """递归转成可 JSON 序列化结构（深度验证结果含 numpy 标量 / Timestamp）。"""
    if isinstance(v, pd.Timestamp):
        return v.strftime("%Y-%m-%d")
    if hasattr(v, "item"):
        return v.item()
    if isinstance(v, dict):
        return {k: _safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_safe(x) for x in v]
    return v


def _last_prices(codes: list[str]) -> dict[str, float]:
    """用本地 K 线缓存取最新收盘价（避免每次实时拉数）。"""
    out = {}
    for code in codes:
        df = get_or_fetch(code, AkShareSource(), cfg["data"]["kline_dir"])
        if df is not None and not df.empty:
            out[code] = float(df["close"].iloc[-1])
    return out


def _live_quotes(codes: list[str]) -> dict[str, dict]:
    """实时行情 {code: {price, prev_close, change_pct}}；单只失败回退本地 K 线收盘与昨收。"""
    out = {}
    try:
        spots = AkShareSource().get_spots(codes)
    except Exception:
        spots = {}
    for c in codes:
        s = spots.get(c)
        if s and s.get("price"):
            out[c] = s
            continue
        try:
            df = get_or_fetch(c, AkShareSource(), cfg["data"]["kline_dir"])
            if df is not None and not df.empty:
                prev = float(df["close"].iloc[-2]) if len(df) >= 2 else float(df["close"].iloc[-1])
                last = float(df["close"].iloc[-1])
                out[c] = {"price": last, "prev_close": prev,
                          "change_pct": (last / prev - 1) * 100 if prev else 0.0}
        except Exception:
            pass
    return out


def _position_advice(pnl_pct: float, day_pct: float | None, has_signal: bool) -> dict:
    """持仓操作建议（规则化）：信号 > 深亏 > 回撤 > 浮盈 > 当日异动 > 持有。"""
    if has_signal:
        return {"level": "signal", "text": "今日待处理信号 · 前往信号中心"}
    if pnl_pct <= -25:
        return {"level": "danger", "text": "浮亏超 25% · 评估止损或补仓摊薄"}
    if pnl_pct <= -15:
        return {"level": "warn", "text": "浮亏较重 · 关注支撑位"}
    if pnl_pct >= 5:
        return {"level": "profit", "text": "已有浮盈 · 可分批止盈"}
    if day_pct is not None and day_pct >= 5:
        return {"level": "warn", "text": f"当日大涨 {day_pct:.0f}% · 警惕冲高回落"}
    if day_pct is not None and day_pct <= -5:
        return {"level": "warn", "text": f"当日大跌 {day_pct:.0f}% · 注意趋势"}
    if pnl_pct <= -5:
        return {"level": "hold", "text": "小幅浮亏 · 持有观察"}
    return {"level": "hold", "text": "持有 · 等待策略信号"}


# ---------- 页面 ----------

@app.get("/")
def root():
    return RedirectResponse("/backtest")


@app.get("/backtest")
def page_backtest(request: Request):
    return templates.TemplateResponse(request, "backtest.html", {
        "active": "backtest", "strategies": _strategy_meta(), "watchlist": _watch_presets(),
    })


@app.get("/watchlist")
def page_watchlist(request: Request):
    return templates.TemplateResponse(request, "watchlist.html", {
        "active": "watchlist", "strategies": _strategy_meta(),
    })


@app.get("/signals")
def page_signals(request: Request):
    return templates.TemplateResponse(request, "signals.html", {"active": "signals", "strategies": _strategy_meta()})


@app.get("/regime")
def page_regime(request: Request):
    return templates.TemplateResponse(request, "regime.html", {"active": "regime"})


@app.get("/account")
def page_account(request: Request):
    from datetime import datetime

    pos = account.positions()
    codes = list(pos.keys())
    live = _live_quotes(codes)
    today = datetime.now().strftime("%Y-%m-%d")
    today_pending = {s["code"] for s in db.list_signals("pending")
                     if (s["created_at"] or "")[:10] == today}

    positions, market_value, day_pnl_total = [], 0.0, 0.0
    for c, p in pos.items():
        q = live.get(c) or {}
        last = q.get("price") or 0.0
        prev = q.get("prev_close") or 0.0
        day_pct = q.get("change_pct")
        if day_pct is None and prev:
            day_pct = (last / prev - 1) * 100 if prev else 0.0
        mv = last * p["shares"]
        day_pnl = (last - prev) * p["shares"] if last and prev else 0.0
        pnl_pct = (last / p["avg_cost"] - 1) * 100 if p["avg_cost"] else 0.0
        positions.append({
            "code": c, "name": _name_of(c), "shares": p["shares"],
            "avg_cost": p["avg_cost"], "last_price": last, "prev_close": prev,
            "day_pct": day_pct, "day_pnl": day_pnl, "pnl_pct": pnl_pct,
            "holding_days": account.holding_days(c),
            "is_etf": is_etf(c),
            "market_value": mv, "advice": _position_advice(pnl_pct, day_pct, c in today_pending),
        })
        market_value += mv
        day_pnl_total += day_pnl

    cash_now = account.cash()
    init_cash = db.get_initial_cash()     # 以账本为准（config 仅首次建库）
    total_now = cash_now + market_value
    pnl = total_now - init_cash
    dividend_total = sum(float(t["price"]) * t["shares"] - float(t["fee"])
                         for t in db.list_trades() if t["side"] == "dividend")
    snap_rows = [{"date": s["snap_date"], "cash": float(s["cash"]),
                  "market_value": float(s["market_value"]), "total": float(s["total"])}
                 for s in db.list_snapshots(90)]
    from app.account import audit as audit_mod
    ledger_audit = audit_mod.audit(cfg)      # 本地 K 线，无网络开销
    from app.engine import exits as exit_engine
    exit_eval = exit_engine.evaluate(cfg)
    for _it in exit_eval["items"]:
        _it["name"] = _name_of(_it["code"])
    from app.engine import concentration as conc_engine
    live_prices = {c: (live.get(c) or {}).get("price") or 0.0 for c in codes}
    conc = conc_engine.evaluate(cfg, live_prices)
    return templates.TemplateResponse(request, "account.html", {
        "active": "account", "cash": cash_now, "market_value": market_value,
        "total": total_now, "init_cash": init_cash, "pnl": pnl,
        "pnl_pct": (pnl / init_cash) if init_cash else 0,
        "day_pnl_total": day_pnl_total,
        "dividend_total": dividend_total,
        "positions": positions,
        "audit": ledger_audit,
        "exit_eval": exit_eval,
        "conc": conc,
        "has_etf_pos": any(is_etf(c) for c in codes),
        "trades": db.list_trades(), "snapshots": snap_rows,
    })


# ---------- 页面：AI 分析 ----------

@app.get("/ai")
def page_ai(request: Request):
    return templates.TemplateResponse(request, "ai.html", {
        "active": "ai",
        "watchlist": [{"code": w["code"], "name": w["name"] or w["code"]} for w in db.list_watchlist()],
        "llm_ready": bool((cfg.get("llm", {}).get("api_key") or "").strip()),
        "llm_model": cfg.get("llm", {}).get("model", "deepseek-chat"),
    })


# ---------- API: watchlist ----------

class WatchAdd(BaseModel):
    code: str
    name: str = ""
    strategies: list[str] = []


@app.get("/api/watchlist")
def api_watchlist():
    pos = account.positions()
    items = [{
        "id": w["id"], "code": w["code"], "name": w["name"],
        "quant_enabled": bool(w["quant_enabled"]),
        "strategies": json.loads(w["strategies"] or "[]"),
        "industry": w["industry"] or "",
        "is_etf": is_etf(w["code"]),
        "shares": pos.get(w["code"], {}).get("shares"),
    } for w in db.list_watchlist()]
    return {"items": items}


@app.get("/api/stock_search")
def api_stock_search(q: str, limit: int = 20):
    """全市场标的模糊搜索（A 股 5500+ + 场内 ETF 1700+）：代码前缀 > 名称包含 > 代码包含。

    ready=false 表示字典首次拉取中，前端提示可直接手输代码。
    """
    items, ready = stock_dict.search(q, max(1, min(limit, 50)))
    return {"items": items, "ready": ready}


@app.get("/api/market_overview")
def api_market_overview():
    """大盘总览：三大指数实时行情 + 近 90 日收盘走势（本地 K 线缓存，缺则首次拉取）。"""
    source = AkShareSource()
    kline_dir = cfg["data"]["kline_dir"]
    spots = source.get_spots(list(INDEX_CODES))
    items = []
    for code, fallback_name in INDEX_CODES.items():
        s = spots.get(code) or {}
        kline: list[dict] = []
        try:
            df = get_or_fetch(code, source, kline_dir)
            if df is not None and not df.empty:
                for d, c in df.tail(90)["close"].items():
                    kline.append({"date": d.strftime("%m-%d"), "close": round(float(c), 2)})
        except Exception as e:
            print(f"[market_overview] {code} 走势获取失败: {e}")
        items.append({
            "code": code, "name": s.get("name") or fallback_name,
            "price": s.get("price"), "change_pct": s.get("change_pct"),
            "kline": kline,
        })
    return {"items": items}


@app.post("/api/watchlist")
def api_watch_add(req: WatchAdd):
    code = req.code.strip()
    if not code:
        return JSONResponse(status_code=400, content={"error": "代码不能为空"})
    name = req.name.strip()
    if not name:
        # 自动取名：从新浪实时接口拿真实证券名称
        try:
            quotes = AkShareSource().get_spots([code])
            name = quotes.get(code, {}).get("name", "") or code
        except Exception:
            name = code
    try:
        db.add_watchlist(code, name, req.strategies)
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True}


@app.get("/api/watchlist/quotes")
def api_watchlist_quotes():
    """自选标的实时行情（新浪批量接口），供页面轮询刷新；顺带补齐缺失名称。"""
    codes = [w["code"] for w in db.list_watchlist()]
    quotes = AkShareSource().get_spots(codes)
    # 名称缺失/为代码的存量行，用行情名称补全
    for w in db.list_watchlist():
        q = quotes.get(w["code"])
        if q and q.get("name") and (not w["name"] or w["name"] == w["code"]):
            db.update_watchlist(w["id"], name=q["name"])
    return {"items": [
        {"code": c, **q} for c, q in quotes.items()
    ]}


@app.post("/api/watchlist/{wid}/toggle")
def api_watch_toggle(wid: int):
    row = _watch_row(wid)
    if row is None:
        return JSONResponse(status_code=404, content={"error": "自选不存在"})
    db.update_watchlist(wid, quant_enabled=1 if not row["quant_enabled"] else 0)
    return {"ok": True}


@app.delete("/api/watchlist/{wid}")
def api_watch_del(wid: int):
    db.remove_watchlist(wid)
    return {"ok": True}


class ApplyStrategies(BaseModel):
    strategies: list[str]


@app.post("/api/watchlist/{wid}/strategies")
def api_watch_strategies(wid: int, body: ApplyStrategies):
    row = _watch_row(wid)
    if row is None:
        return JSONResponse(status_code=404, content={"error": "自选不存在"})
    db.update_watchlist(wid, strategies=body.strategies)
    return {"ok": True, "strategies": body.strategies}


class SetIndustry(BaseModel):
    industry: str = ""


@app.post("/api/watchlist/{wid}/industry")
def api_watch_industry(wid: int, body: SetIndustry):
    """设置所属行业（AI 板块联动用，可空）。"""
    if _watch_row(wid) is None:
        return JSONResponse(status_code=404, content={"error": "自选不存在"})
    db.update_watchlist(wid, industry=body.industry.strip())
    return {"ok": True, "industry": body.industry.strip()}


@app.get("/api/industries")
def api_industries():
    """同花顺行业名单（约 90 个），供自选页选择所属行业。"""
    return {"items": sector.get_industries()}


@app.post("/api/watchlist/{wid}/auto_industry")
def api_watch_auto_industry(wid: int):
    """单只自动识别所属行业（同花顺成分映射）。

    映射缓存缺失时自动构建一次（约 30 秒）；识别失败（ETF/新股）返回 400。
    """
    row = _watch_row(wid)
    if row is None:
        return JSONResponse(status_code=404, content={"error": "自选不存在"})
    industry = industry_map.detect_industry(row["code"])
    if industry is None and not industry_map.map_status()["built"]:
        m = industry_map.build_map()
        industry = m.get(row["code"])
    if industry is None:
        return JSONResponse(status_code=400,
                            content={"error": f"未能识别 {row['code']} 的行业（ETF 无行业概念或不在映射中）"})
    db.update_watchlist(wid, industry=industry)
    return {"ok": True, "industry": industry}


@app.post("/api/industries/auto_all")
def api_industries_auto_all():
    """构建/加载全市场行业映射，并覆盖式回填全部非 ETF 自选的行业。

    幂等：映射已构建时直接复用（秒回）；force 重抓约 30 秒。
    """
    m = industry_map.build_map()
    if not m:
        return JSONResponse(status_code=503,
                            content={"error": "行业映射构建失败（行业名单接口不可用），请稍后重试"})
    updated, unknown = [], []
    for w in db.list_watchlist():
        if is_etf(w["code"]):
            continue
        ind = m.get(w["code"])
        if ind:
            if (w["industry"] or "") != ind:
                db.update_watchlist(w["id"], industry=ind)
            updated.append({"code": w["code"], "name": w["name"], "industry": ind})
        else:
            unknown.append(w["code"])
    return {"ok": True, "stocks": len(m), "detected": len(updated),
            "items": updated, "unknown": unknown}


@app.get("/api/recommend")
def api_recommend(code: str, capital: float = 100000.0):
    try:
        return recommend(cfg, code, capital)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": f"推荐计算失败：{e}"})


# ---------- API: signals ----------

class RunSignals(BaseModel):
    dry_run: bool = False
    # 是否用实时价：不传则按当前时刻自动判断（盘中=True，收盘后=False）
    spot: bool | None = None


@app.get("/api/signals")
def api_signals():
    db.expire_stale_signals()       # 惰性过期：打开信号中心即见最新状态
    items = []
    for s in db.list_signals():
        items.append({**dict(s), "name": _name_of(s["code"])})
    return {"items": items}


@app.get("/api/signal_stats")
def api_signal_stats():
    """各策略近期战绩（已结算信号聚合），供信号中心展示与 AI 引用。"""
    return {"items": strategy_stats()}


@app.get("/api/signal_frequency")
def api_signal_frequency(days: int = 30):
    """近 N 天信号触发频次（策略×标的）：信号通胀体检，复盘用。"""
    names = {c: s.name for c, s in registry.all_strategies().items()}
    items = []
    for r in db.signal_frequency(max(1, min(days, 365))):
        items.append({**dict(r), "name": _name_of(r["code"]),
                      "strategy_name": names.get(r["strategy"], r["strategy"])})
    return {"items": items, "days": days}


@app.get("/api/health/source")
def api_health_source():
    """数据源健康探测：新浪实时接口拉一只权重股，返回可用性与耗时。"""
    import time as _t
    t0 = _t.time()
    try:
        quotes = AkShareSource().get_spots(["000001"])
        price = quotes.get("000001", {}).get("price", 0)
        ok = price > 0
    except Exception:
        ok = False
    return {"source": "新浪", "ok": ok, "latency_ms": round((_t.time() - t0) * 1000)}


@app.get("/api/scheduler_state")
def api_scheduler_state():
    """调度器最近执行状态 + 各任务计划时间（页面透明化展示）。"""
    import json as _json
    import os as _os
    state: dict = {}
    try:
        with open(_os.path.join("data", "scheduler_state.json")) as f:
            state = _json.load(f)
    except (FileNotFoundError, _json.JSONDecodeError):
        pass
    jobs = cfg.get("schedule", {})

    def _fmt(j, default):
        j = jobs.get(j, default)
        return f"{int(j.get('hour', 0)):02d}:{int(j.get('minute', 0)):02d}"

    return {
        "state": state,
        "plan": {
            "heartbeat": "交易日 " + _fmt("heartbeat", {"hour": 9, "minute": 35}),
            "signal": "交易日 " + _fmt("eod_signal", {"hour": 14, "minute": 50}),
            "sync": "交易日 " + _fmt("data_sync", {"hour": 17, "minute": 30}),
            "intraday": f"交易时段每 {jobs.get('intraday', 0) or '—'} 分钟"
                        if jobs.get("intraday") else "已关闭",
        },
    }


@app.post("/api/signals/run")
def api_signals_run(body: RunSignals):
    try:
        # 盘中默认取实时价：手动点"扫描"与 14:50 定时任务同一口径，
        # 否则盘中扫描出来的信号其实是按昨天收盘算的，却记在今天名下。
        spot = body.spot if body.spot is not None else in_trading_session()
        result = signal_engine.run_signals(cfg, dry_run=body.dry_run, spot_mode=spot)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})
    result["spot_mode"] = spot
    return result


class FollowReq(BaseModel):
    price: float
    shares: int
    fee: float = 0.0
    note: str = ""


@app.post("/api/signals/{sid}/follow")
def api_signal_follow(sid: int, body: FollowReq):
    try:
        return account.follow_signal(sid, body.price, body.shares, body.fee, body.note)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


class UpdateTradeReq(BaseModel):
    price: float
    shares: int
    fee: float = 0.0
    note: str | None = None


class ManualTradeReq(BaseModel):
    code: str
    side: str
    price: float
    shares: int
    fee: float = 0.0
    note: str = ""
    # 买入前四道硬闸门需要的卖出计划；写不出就只能 override_reason 强制记账
    stop: float | None = None
    deadline: str | None = None
    invalidate: str | None = None
    override_reason: str = ""


@app.post("/api/trades")
def api_manual_trade(body: ManualTradeReq):
    """手动记账：不依赖信号直接记一笔成交，现金与持仓按全部流水重推。

    买入走「四道硬闸门」（位置/时点/计划/现金）：不通过则拒记，
    券商已成交的情况必须给 override_reason，按 OVERRIDE 留痕。
    """
    plan = None
    if any(v is not None for v in (body.stop, body.deadline, body.invalidate)):
        plan = {"stop": body.stop, "deadline": body.deadline,
                "invalidate": body.invalidate}
    try:
        return account.manual_trade(body.code.strip(), body.side, body.price,
                                    body.shares, body.fee, body.note,
                                    plan=plan, cfg=cfg, gate=True,
                                    override_reason=body.override_reason)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/api/buy_gate/check")
def api_buy_gate_check(code: str, price: float, shares: int = 0,
                       stop: float | None = None, target: float | None = None,
                       deadline: str | None = None, invalidate: str | None = None,
                       backfill: bool = False, record: bool = False,
                       fee: float = 0.0):
    """买入前四道硬闸门预检（不改账本；record=true 才写审计日志）。"""
    from app.engine import buy_gate
    plan = None
    if any(v is not None for v in (stop, target, deadline, invalidate)):
        plan = {"stop": stop, "target": target,
                "deadline": deadline, "invalidate": invalidate}
    res = buy_gate.evaluate(code.strip(), price, shares, plan=plan, cfg=cfg,
                            live=not backfill, fee=fee)
    if record:
        res["log_id"] = buy_gate.log_result(res, "api", "")
    return res


@app.get("/api/buy_gate/log")
def api_buy_gate_log(days: int = 30, limit: int = 50):
    """闸门审计：通过率 + 拦截构成 + 明细。"""
    import json as _json

    from app.engine import buy_gate
    items = []
    for r in buy_gate.history(limit):
        d = dict(r)
        for k in ("reasons", "gates", "metrics"):
            try:
                d[k] = _json.loads(d.get(k) or ("[]" if k != "metrics" else "{}"))
            except (TypeError, ValueError):
                pass
        items.append(d)
    return {"stats": buy_gate.stats(days), "items": items}


class DividendReq(BaseModel):
    code: str
    per_share: float
    shares: int | None = None
    tax: float = 0.0
    note: str = ""


@app.post("/api/trades/dividend")
def api_add_dividend(body: DividendReq):
    """现金分红入账：现金增加、成本摊薄，股数不变（不是卖出，受 T+1 无关）。"""
    try:
        return account.add_dividend(body.code.strip(), body.per_share,
                                    body.shares, body.tax, body.note)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.put("/api/trades/{tid}")
def api_update_trade(tid: int, body: UpdateTradeReq):
    """账本纠错：修改一笔流水后全量重推现金与持仓。"""
    try:
        return account.update_trade(tid, body.price, body.shares, body.fee, body.note)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


# ---------- 账本体检 ----------

@app.get("/api/account/audit")
def api_account_audit():
    """体检流水：识别补录、回溯推测建仓日、列出数据质量缺陷（只读）。"""
    from app.account import audit as audit_mod
    return audit_mod.audit(cfg)


@app.get("/api/exits")
def api_exits():
    """持仓退出评估：固定止损 / 移动止损 / 时间止损 / 趋势与策略背离。"""
    from app.engine import exits as exit_engine
    r = exit_engine.evaluate(cfg)
    for it in r["items"]:
        it["name"] = _name_of(it["code"])
    return r


@app.get("/api/concentration")
def api_concentration():
    """组合结构：单标的/行业占比 + 两两相关性 + 告警。"""
    from app.engine import concentration as conc_engine
    live = _live_quotes(list(account.positions().keys()))
    prices = {c: (v or {}).get("price") or 0.0 for c, v in live.items()}
    return conc_engine.evaluate(cfg, prices)


@app.get("/api/premium")
def api_premium(force: int = 0, ttl: int | None = None):
    """本轮涉及的 ETF 场内溢价（现价 vs IOPV）。

    只查「持仓 + 自选」里的 ETF，不拉全市场——扫描一次的开销要可控。
    取不到数据时返回 available=false 与原因，前端据此显示「数据不可用」，
    而不是留白让人误以为溢价为零。
    """
    codes = [c for c in list(account.positions()) +
             [w["code"] for w in db.list_watchlist()] if is_etf(c)]
    codes = list(dict.fromkeys(codes))
    if not codes:
        return {"available": False, "reason": "无 ETF 标的", "items": {}}
    pc = cfg.get("premium") or {}
    data = etf_premium.fetch(codes, ttl=ttl if ttl is not None else pc.get("ttl"),
                             force=bool(force))
    for c, v in data.items():
        v["name"] = v.get("name") or _name_of(c)
        v["cross_border"] = etf_premium.is_cross_border(v["name"], c)
    st = etf_premium.status()
    return {"available": bool(data), "error": st.get("error"),
            "max_premium": float(pc.get("max_premium") or 0),
            "warn_premium": float(pc.get("warn_premium") or 0),
            "items": data}


class SnapshotReq(BaseModel):
    text: str


@app.post("/api/account/snapshot/preview")
def api_snapshot_preview(body: SnapshotReq):
    """持仓快照校准（只读）：解析券商持仓页，逐项给出与账本的动作建议。

    快照只描述「当前结果」，不含成交过程，所以这里的卖出价全部是估算值；
    成本差额会单独列出来，让用户看清这次校准会抹平多少已实现盈亏。
    """
    from app.account import snapshot as snap_mod
    try:
        parsed = snap_mod.parse(body.text)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    out = snap_mod.diff(parsed["rows"])
    out["skipped"] = parsed["skipped"]
    out["warnings"] = parsed["warnings"]
    out["parsed_rows"] = [{k: r[k] for k in ("code", "name", "shares", "cost", "price")}
                          for r in parsed["rows"]]
    return out


class SnapshotApplyReq(BaseModel):
    items: list[dict] = []
    cash: float | None = None
    initial_cash: float | None = None


@app.post("/api/account/snapshot/apply")
def api_snapshot_apply(body: SnapshotApplyReq):
    """按勾选落库：补记买卖 + 成本调整行，现金以券商「可用」为准。"""
    from app.account import snapshot as snap_mod
    try:
        return snap_mod.apply(body.items, body.cash, body.initial_cash)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


class StatementReq(BaseModel):
    text: str


@app.post("/api/statement/preview")
def api_statement_preview(body: StatementReq):
    """交割单对账（只读）：解析券商导出的成交明细，逐笔列出与账本的差异。

    不改账本——差异要不要采纳由用户在页面上逐条勾选，算法只给建议。
    """
    from app.account import statement as stmt_mod
    try:
        return stmt_mod.preview(body.text)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


class StatementApplyReq(BaseModel):
    decisions: list[dict] = []
    add_rows: list[dict] = []


@app.post("/api/statement/apply")
def api_statement_apply(body: StatementApplyReq):
    """按勾选落库：补费用 / 补真实成交日 / 补录漏记的成交。"""
    from app.account import statement as stmt_mod
    try:
        return stmt_mod.apply(body.decisions, body.add_rows)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


class AuditApplyReq(BaseModel):
    trade_ids: list[int] | None = None


@app.post("/api/account/audit/apply")
def api_account_audit_apply(body: AuditApplyReq):
    """采纳推测建仓日。不传 trade_ids 只应用高置信度项。"""
    from app.account import audit as audit_mod
    try:
        return audit_mod.apply_inferred(cfg, body.trade_ids)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


class BuildDateReq(BaseModel):
    build_date: str | None = None


@app.post("/api/trades/{tid}/build-date")
def api_set_build_date(tid: int, body: BuildDateReq):
    """手工填写/清除某笔流水的真实建仓日。"""
    from app.account import audit as audit_mod
    try:
        return audit_mod.set_build_date(tid, body.build_date)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.post("/api/signals/{sid}/ignore")
def api_signal_ignore(sid: int):
    ok = signal_state.reject(sid)
    return {"ok": ok, "state": signal_state.state_of(sid)}


@app.post("/api/signals/{sid}/ack")
def api_signal_ack(sid: int):
    """人工确认：记录 acked_at，为信号→成交延迟归因提供分母。"""
    ok = signal_state.ack(sid)
    return {"ok": ok, "state": signal_state.state_of(sid)}


@app.get("/api/signal_state")
def api_signal_state():
    """状态机看板：各状态数量 + 非法迁移审计（正常系统应为 0 或极少）。"""
    return {"states": signal_state.state_stats(),
            "illegal": signal_state.illegal_attempts(20)}


@app.post("/api/signals/ignore_all")
def api_signals_ignore_all():
    """一键忽略：清空全部待处理信号，返回忽略条数（走状态机并留审计）。"""
    n = signal_state.bulk_transition("REJECTED", "一键忽略")
    return {"ok": True, "ignored": n}


# ---------- API: 市场节点事件库（regime memory） ----------

@app.get("/api/regime/events")
def api_regime_events(event_type: str | None = None, brief: bool = True):
    """历史顶底节点列表（内置节点幂等写入，不覆盖用户自建节点）。

    21 个节点带上 drivers/rules 后单次响应近 70KB，列表页只用得到摘要，
    故默认返回 brief；要看完整内容走 /api/regime/events/{key}。
    """
    from app.regime import events as ev_store
    ev_store.seed()
    evs = ev_store.list_events(event_type)
    if brief:
        keep = ("id", "event_key", "event_date", "event_type", "cycle_type",
                "data_grade", "price", "close", "label")
        evs = [{k: e.get(k) for k in keep} for e in evs]
    return {"total": len(evs), "items": evs}


@app.get("/api/regime/events/{key}")
def api_regime_event(key: str):
    from app.regime import events as ev_store
    ev_store.seed()
    e = ev_store.get_event(key)
    if e is None:
        return JSONResponse(status_code=404, content={"error": f"未找到节点 {key}"})
    return e


class RegimeMatchReq(BaseModel):
    fingerprint: dict = {}
    obs_date: str | None = None       # 用已存快照比对；与 fingerprint 同时给时优先快照


@app.post("/api/regime/match")
def api_regime_match(body: RegimeMatchReq):
    """把当前状态指纹与事件库比对，返回最像的节点、差异项与位置仪表。"""
    from app.regime import events as ev_store
    from app.regime import fingerprint as fp_mod
    ev_store.seed()
    if body.obs_date:
        saved = next((o for o in ev_store.list_observations(365)
                      if o["obs_date"] == body.obs_date), None)
        if saved is None:
            return JSONResponse(status_code=404,
                                content={"error": f"未找到 {body.obs_date} 的观测快照"})
        cur = saved["fingerprint"]
    else:
        cur = body.fingerprint or {}
    if not cur:
        latest = ev_store.latest_observation()
        if latest is None:
            return JSONResponse(status_code=400,
                                content={"error": "请提供 fingerprint，或先记录观测快照"})
        cur = latest["fingerprint"]
    res = fp_mod.match(cur, ev_store.list_events())
    res["fingerprint"] = cur
    res["position"] = fp_mod.position_score(cur)
    return res


@app.get("/api/regime/observations")
def api_regime_observations(limit: int = 30):
    from app.regime import events as ev_store
    return {"items": ev_store.list_observations(limit)}


class RegimeObsReq(BaseModel):
    obs_date: str | None = None
    close: float
    change_pct: float | None = None
    turnover_yi: float | None = None
    high: float | None = None
    low: float | None = None
    extra: dict = {}
    note: str = ""


@app.post("/api/regime/observe")
def api_regime_observe(body: RegimeObsReq):
    """记录一次状态观测（同日重复提交覆盖）。"""
    from datetime import date as _date
    from app.regime import observe as obs
    from app.regime import fingerprint as fp_mod
    bad = [k for k in (body.extra or {}) if k not in fp_mod.DIMS]
    if bad:
        return JSONResponse(status_code=400,
                            content={"error": f"未知维度：{', '.join(bad)}",
                                     "allowed": list(fp_mod.DIMS)})
    d = body.obs_date or _date.today().isoformat()
    return obs.record(d, body.close, body.change_pct, body.turnover_yi,
                      body.high, body.low, body.extra, body.note)


# ---------- API: 版本 / 自检 / 数据体检（批次4） ----------

@app.get("/api/version")
def api_version():
    from app import version
    return version.info()


@app.get("/api/selfcheck")
def api_selfcheck():
    from app import selfcheck
    return selfcheck.run(cfg, write_log=False)


@app.get("/api/data_health")
def api_data_health():
    from app import data_health
    return data_health.check(cfg)


# ---------- API: 熔断 / 压力 / 对账（批次3） ----------

@app.get("/api/kill_switch")
def api_kill_switch():
    from app.engine import kill_switch
    return kill_switch.state()


class KillSwitchReq(BaseModel):
    level: str                      # PAUSE / HALT / NORMAL
    reason: str = ""
    confirm: bool = False           # 降到 NORMAL 必须显式确认


@app.post("/api/kill_switch")
def api_kill_switch_set(body: KillSwitchReq):
    from app.engine import kill_switch
    if body.level not in ("PAUSE", "HALT", "NORMAL"):
        return JSONResponse(status_code=400, content={"error": "level 必须是 PAUSE/HALT/NORMAL"})
    try:
        if body.level == "NORMAL":
            if not body.confirm:
                return JSONResponse(status_code=400,
                                    content={"error": "恢复 NORMAL 需要 confirm=true（人工确认）"})
            return kill_switch.resume("user", body.reason or "人工恢复")
        return kill_switch.raise_to(body.level, body.reason, "user")
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/api/risk/evaluate")
def api_risk_evaluate():
    from app.engine import kill_switch
    return kill_switch.evaluate_risk(cfg)


@app.get("/api/stress")
def api_stress():
    from app.engine import stress
    return stress.stress(cfg)


@app.get("/api/reconcile")
def api_reconcile():
    from app.engine import reconcile
    return reconcile.daily_reconcile(cfg)


class ReconcileReq(BaseModel):
    date: str = ""
    cash: float
    positions: list[dict] = []


@app.post("/api/reconcile")
def api_reconcile_submit(body: ReconcileReq):
    """直接提交券商快照比对（不落盘、不改账本）。"""
    from app.engine import reconcile
    return reconcile.compare({"date": body.date, "cash": body.cash,
                              "positions": body.positions}, cfg)


# ---------- API: backtest ----------

class BacktestReq(BaseModel):
    code: str
    strategies: list[str]
    start: str | None = None
    end: str | None = None
    capital: float = 100000.0
    deep: bool = False          # 深度验证：真 walk-forward / MC / PBO / DSR（较慢）


@app.post("/api/backtest")
def api_backtest(req: BacktestReq):
    try:
        df = get_or_fetch(req.code, AkShareSource(), cfg["data"]["kline_dir"],
                          start=req.start, end=req.end)
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": f"行情获取失败：{e}"})
    if df is None or df.empty:
        return JSONResponse(status_code=400, content={"error": "无行情数据"})

    fees = Fees(**cfg.get("fees", {}))
    rows, curves, drawdown = [], {}, {}
    dates = [d.strftime("%Y-%m-%d") for d in df.index]
    benchmark = None

    insts = registry.all_strategies()
    for sc in req.strategies:
        if sc not in insts:
            continue
        strategy = insts[sc]
        sdf = strategy.compute(df)
        res = run_backtest(sdf, strategy, req.capital, fees, code=req.code)
        m = compute_metrics(res, req.capital)
        # 每次运行自动登记试验台账：没有试验数 N，DSR 无从谈起
        db.add_trial(
            req.code, sc, dict(strategy.params),
            {k: m[k] for k in ("total_return", "sharpe", "max_drawdown",
                               "n_trades", "win_rate") if k in m},
            res.equity.pct_change().dropna().tolist(),
        )
        row = {
            **_to(m), "code": sc, "name": strategy.name,
            "trades": [{"date": d.strftime("%Y-%m-%d"), "side": s,
                        "price": round(p, 3), "shares": n, "fee": round(f, 2)}
                       for (d, s, p, n, f) in res.trades],
            "trial_count": db.trial_count(sc),
        }
        if req.deep:
            try:
                val = bt_validation.deep_validate(
                    df, type(strategy), req.capital, fees, req.code,
                    params=dict(strategy.params),
                    n_trials=max(1.0, float(row["trial_count"])))
                row["validation"] = _safe(val)
            except Exception as e:
                row["validation"] = {"error": f"深度验证失败：{e}"}
        rows.append(row)
        eq = res.equity
        curves[sc] = [round(v, 2) for v in eq.tolist()]
        peak = eq.cummax()
        drawdown[sc] = [round(v * 100, 2) for v in ((eq - peak) / peak).tolist()]
        if benchmark is None:
            benchmark = [round(v, 2) for v in res.benchmark_equity.tolist()]

    return {
        "dates": dates, "rows": rows, "curves": curves,
        "benchmark": benchmark or [], "drawdown": drawdown,
        "kline": {"start": df.index[0].strftime("%Y-%m-%d"),
                  "end": df.index[-1].strftime("%Y-%m-%d"), "days": len(df)},
    }


@app.get("/api/trials")
def api_trials(limit: int = 50, strategy: str | None = None):
    """试验台账摘要：回答「一共试过多少组参数」，并给有效试验数（相关矩阵法）。"""
    rows = db.list_trials(limit, strategy)
    out = []
    for r in rows:
        try:
            params = json.loads(r["params"] or "{}")
            metrics = json.loads(r["metrics"] or "{}")
        except json.JSONDecodeError:
            params, metrics = {}, {}
        out.append({
            "id": r["id"], "code": r["code"], "strategy": r["strategy"],
            "params": params, "metrics": metrics, "tag": r["tag"],
            "created_at": r["created_at"],
        })
    series = [pd.Series(s) for s in db.trial_return_series(strategy)]
    return {
        "total": db.trial_count(strategy),
        "effective": round(bt_validation.effective_trials(series), 2) if series else 1.0,
        "trials": out,
    }


# ---------- API: strategies（策略池） ----------

class StrategyParamsReq(BaseModel):
    params: dict[str, float]


class CustomStrategyReq(BaseModel):
    base: str
    name: str
    params: dict[str, float] = {}


@app.get("/strategies")
def page_strategies(request: Request):
    """策略池页：内置策略调参 + 自定义副本管理（数据由 /api/strategies 拉取）。"""
    return templates.TemplateResponse(request, "strategies.html", {"active": "strategies"})


@app.get("/api/strategies")
def api_strategies():
    """策略池：内置（含当前生效参数）+ 自定义副本；含每策略被自选绑定数。"""
    from app.llm.analyst import _STRATEGY_KNOWLEDGE
    bind_cnt: dict[str, int] = {}
    for w in db.list_watchlist():
        for sc in json.loads(w["strategies"] or "[]"):
            bind_cnt[sc] = bind_cnt.get(sc, 0) + 1
    items = []
    for code, s in registry.all_strategies().items():
        base = getattr(s, "base_code", None)
        items.append({
            "code": code, "name": s.name, "base": base or code,
            "is_custom": bool(base),
            "category": CATEGORY.get(base or code, "—"),
            "params": dict(s.params), "defaults": dict(type(s).default_params),
            "doc": _STRATEGY_KNOWLEDGE.get(base or code, ""),
            "watchers": bind_cnt.get(code, 0),
        })
    return {"items": items}


def _coerce_param(defaults: dict, k: str, v) -> float | int:
    """参数值转数字；默认值为整数且新值也是整数时保持 int（展示口径一致）。"""
    v = float(v)
    if isinstance(defaults.get(k), int) and v.is_integer():
        return int(v)
    return v


@app.put("/api/strategies/{code}/params")
def api_strategy_params(code: str, body: StrategyParamsReq):
    """策略调参：只存与默认值的差异（内置与副本统一走 strategy_params 表），
    保存后全链路（信号/回测/推荐/AI）即时生效。"""
    customs = {c["code"]: c for c in db.list_strategy_customs()}
    if code not in registry.BUILT_IN and code not in customs:
        return JSONResponse(status_code=404, content={"error": f"策略 {code} 不存在"})
    base = customs[code]["base"] if code in customs else code
    defaults = registry.BUILT_IN[base].default_params
    bad = [k for k in body.params if k not in defaults]
    if bad:
        return JSONResponse(status_code=400,
                            content={"error": f"非法参数名：{', '.join(bad)}（可选：{', '.join(defaults)}）"})
    cur = db.get_strategy_params(code)
    cur.update({k: _coerce_param(defaults, k, v) for k, v in body.params.items()})
    db.set_strategy_params(code, cur)
    return {"ok": True, "params": dict(registry.get(code).params)}


@app.delete("/api/strategies/{code}/params")
def api_strategy_params_reset(code: str):
    """恢复默认参数：清空该策略（内置或副本）的参数覆盖。"""
    customs = {c["code"] for c in db.list_strategy_customs()}
    if code not in registry.BUILT_IN and code not in customs:
        return JSONResponse(status_code=404, content={"error": f"策略 {code} 不存在"})
    db.del_strategy_params(code)
    return {"ok": True, "params": dict(registry.get(code).params)}


@app.post("/api/strategies/custom")
def api_strategy_custom_add(body: CustomStrategyReq):
    """从内置策略另存调参副本：新 code 新名，可与原策略并存、绑定不同标的。"""
    base = body.base.strip()
    if base not in registry.BUILT_IN:
        return JSONResponse(status_code=400,
                            content={"error": f"基础策略 {base} 须为内置策略：{', '.join(registry.BUILT_IN)}"})
    name = body.name.strip()
    if not name:
        return JSONResponse(status_code=400, content={"error": "副本名称不能为空"})
    defaults = registry.BUILT_IN[base].default_params
    bad = [k for k in body.params if k not in defaults]
    if bad:
        return JSONResponse(status_code=400,
                            content={"error": f"非法参数名：{', '.join(bad)}（可选：{', '.join(defaults)}）"})
    exist = {c["code"] for c in db.list_strategy_customs()} | set(registry.BUILT_IN)
    n = 1
    new_code = f"{base}_c{n}"
    while new_code in exist:
        n += 1
        new_code = f"{base}_c{n}"
    body.params = {k: _coerce_param(defaults, k, v) for k, v in body.params.items()}
    db.add_strategy_custom(new_code, base, name, body.params)
    return {"ok": True, "code": new_code, "name": name,
            "params": dict(registry.get(new_code).params)}


@app.delete("/api/strategies/custom/{code}")
def api_strategy_custom_del(code: str):
    """删除副本：顺带清理自选页对该副本的绑定（内置策略不可删）。"""
    if next((c for c in db.list_strategy_customs() if c["code"] == code), None) is None:
        return JSONResponse(status_code=404, content={"error": f"副本 {code} 不存在"})
    db.del_strategy_custom(code)
    for w in db.list_watchlist():
        sts = json.loads(w["strategies"] or "[]")
        if code in sts:
            db.update_watchlist(w["id"], strategies=[s for s in sts if s != code])
    return {"ok": True}


# ---------- API: AI 分析 ----------

class AIChatReq(BaseModel):
    session_id: int | None = None   # 会话 id；为空自动新建
    content: str                    # 本轮用户输入
    code: str | None = None         # 当前选中的诊断标的（注入个股上下文）


@app.post("/api/ai/chat")
def api_ai_chat(body: AIChatReq):
    """AI 对话（会话持久化）：历史存库、首轮 system 服务端重建，SSE 流式返回。"""
    from app.llm.client import LLMClient, LLMNotConfigured
    from app.llm import analyst

    try:
        client = LLMClient(cfg.get("llm", {}))
    except LLMNotConfigured as e:
        return JSONResponse(status_code=400, content={"error": str(e)})

    content = (body.content or "").strip()
    if not content:
        return JSONResponse(status_code=400, content={"error": "内容不能为空"})

    # 会话：无 id 自动新建；首条消息回填会话标题
    sid = body.session_id if body.session_id is not None else db.create_ai_session()
    db.add_ai_message(sid, "user", content)
    sess = {s["id"]: s for s in db.list_ai_sessions(100)}.get(sid)
    if sess and not sess["title"]:
        db.update_ai_session_title(sid, content[:24])

    # 组装上下文：重建的 system（保证数据最新）+ 最近 12 条历史（含本轮 user）
    try:
        sys_prompt = analyst.system_prompt(body.code, cfg)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": f"分析上下文构建失败：{e}"})
    hist = db.list_ai_messages(sid, limit=12)
    msgs = [{"role": "system", "content": sys_prompt}] + \
           [{"role": m["role"], "content": m["content"]} for m in hist]

    def gen():
        try:
            answer = ""
            for chunk in client.stream_chat(msgs):
                answer += chunk
                yield f"data: {json.dumps({'text': chunk}, ensure_ascii=False)}\n\n"
            db.add_ai_message(sid, "assistant", answer or "（模型未返回内容）")
            yield "data: [DONE]\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------- API: AI 会话管理 ----------

@app.get("/api/ai/sessions")
def api_ai_sessions():
    return {"items": [dict(s) for s in db.list_ai_sessions()]}


@app.post("/api/ai/sessions")
def api_ai_session_new():
    return {"id": db.create_ai_session()}


@app.get("/api/ai/sessions/{sid}/messages")
def api_ai_session_messages(sid: int):
    return {"items": [dict(m) for m in db.list_ai_messages(sid)]}


@app.delete("/api/ai/sessions/{sid}")
def api_ai_session_del(sid: int):
    db.delete_ai_session(sid)
    return {"ok": True}


# ---------- helpers ----------

def _watch_presets() -> list[dict]:
    rows = db.list_watchlist()
    return [{"code": r["code"], "name": r["name"] or r["code"]} for r in rows] or \
           [{"code": c, "name": c} for c in ["513530", "159107", "515050"]]


def _watch_row(wid: int):
    for r in db.list_watchlist():
        if r["id"] == wid:
            return r
    return None


def _name_of(code: str) -> str:
    for r in db.list_watchlist():
        if r["code"] == code:
            return r["name"] or code
    return code