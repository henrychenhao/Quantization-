"""定时调度：心跳推送 / 尾盘信号扫描 / 收盘数据同步。

三个 job 均前置"交易日判断"（真实交易日历，实现在 app/trading_calendar.py，
本地缓存 data/trade_dates.txt；日历不可用时退化为"非周末"）。
启动方式：python main.py schedule（常驻进程）。
"""
import os
from datetime import datetime

from apscheduler.schedulers.blocking import BlockingScheduler

from app import db
from app.account import core as account
from app.datasource.akshare_source import AkShareSource
from app.datasource.kline_store import load_local, refresh
from app.notify import wecom
from app.trading_calendar import CALENDAR_CACHE, in_trading_session, is_trade_day  # noqa: F401
from . import signals as signal_engine


def _ensure_notify(cfg: dict) -> None:
    """推送配置初始化（幂等，独立调 job 也能推）。"""
    wecom.init(cfg.get("push", {}))

# ---------- 调度状态（供页面透明化展示） ----------

STATE_PATH = os.path.join("data", "scheduler_state.json")


def _write_state(job: str, note: str) -> None:
    """把各 job 的最近执行结果写入状态文件（页面「上次扫描/同步」展示用）。

    调度器单进程顺序执行，无并发写风险；写失败静默不影响任务本身。
    """
    try:
        state = {}
        if os.path.exists(STATE_PATH):
            import json
            with open(STATE_PATH) as f:
                state = json.load(f)
        state[job] = {"last": datetime.now().strftime("%Y-%m-%d %H:%M"), "note": note}
        import json
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except Exception as e:
        print(f"[state] 写入失败: {e}")


# ---------- 三个定时任务 ----------

def _last_prices(cfg: dict, codes: list[str]) -> dict[str, float]:
    """用本地 K 线缓存取最新收盘价（心跳/快照用，不实时拉数）。"""
    out = {}
    for code in codes:
        df = load_local(code, cfg["data"]["kline_dir"])
        if df is not None and not df.empty:
            out[code] = float(df["close"].iloc[-1])
    return out


def job_heartbeat(cfg: dict) -> None:
    """交易日 09:35：推送心跳（自选数/现金/持仓市值/总资产）并落资产快照。"""
    _ensure_notify(cfg)
    if not is_trade_day():
        print("[heartbeat] 非交易日，跳过")
        _write_state("heartbeat", "非交易日跳过")
        return
    items = db.list_watchlist()
    enabled = sum(1 for w in items if w["quant_enabled"])
    codes = [w["code"] for w in items]
    prices = _last_prices(cfg, codes)
    snap = account.snapshot(prices)
    content = wecom.heartbeat_msg(len(items), enabled,
                                  snap["cash"], snap["market_value"], snap["total"])
    status = wecom.push("每日心跳", content)
    print(f"[heartbeat] 监控{len(items)}只(开启{enabled}) 总资产¥{snap['total']:,.0f} push={status}")
    _write_state("heartbeat", f"总资产¥{snap['total']:,.0f}")


def job_signal_scan(cfg: dict) -> None:
    """交易日 14:50：尾盘信号扫描（五道校验 → 落库 → 合并推送）。

    用 spot_mode：14:50 时本地日线还停在昨天（17:30 才同步当日 K 线），
    不取实时价就会"基于昨天收盘判断、却打上今天的标签"。
    """
    _ensure_notify(cfg)
    if not is_trade_day():
        print("[signal] 非交易日，跳过")
        _write_state("signal", "非交易日跳过")
        return
    result = signal_engine.run_signals(cfg, spot_mode=True)
    print(f"[signal] 标的{result['watch']} 生成{len(result['generated'])} 跳过{len(result['skipped'])}")
    _print_premium(result)
    for s in result["skipped"]:
        print(f"  - 跳过 {s['code']}: {s['reason']}")
    _write_state("signal", f"生成{len(result['generated'])}条")


def _print_premium(result: dict) -> None:
    """打印本轮溢价闸门状态。跳过扫描时说明原因，避免「以为在过滤其实没过滤」。"""
    pm = result.get("premium") or {}
    if pm.get("skipped") or not pm.get("codes"):
        return
    if pm.get("available"):
        print(f"  溢价数据：{len(pm['codes'])} 只 ETF 已校验")
    else:
        print(f"  ⚠️ 溢价数据不可用，本轮未过滤溢价：{pm.get('error')}")


def job_exit_check(cfg: dict) -> None:
    """收盘后：按 exit 段规则评估持仓，触发止损线则推送汇总（提醒级不推）。"""
    from app.engine import exits
    try:
        r = exits.evaluate(cfg)
    except Exception as e:
        print(f"[exit] 评估失败：{e}")
        _write_state("exit", f"评估失败：{e}")
        return
    n = len(r["items"])
    _write_state("exit", f"持仓 {r['n_positions']} 只，命中 {n} 条"
                 + (f"（止损 {r['danger']}）" if r["danger"] else ""))
    if not r["danger"]:
        return                      # 只有提醒级（接近止损/趋势走坏）不推送，页面可见
    try:
        _ensure_notify(cfg)
        lines = [f"【持仓退出提示】<font color=\"warning\">{r['danger']} 只已破止损线</font>"]
        for it in r["items"]:
            if it["severity"] != "danger":
                continue
            top = "；".join(h["text"] for h in it["hits"] if h["severity"] == "danger")
            lines.append(f"> {it['code']} 浮亏 {it['pnl_pct']:+.1%} · 持有 {it['holding_days']} 天\n"
                         f"> {top}")
        lines.append("<font color=\"comment\">按 config.yaml 的 exit 段判定，仅供参考，不构成投资建议</font>")
        wecom.push("持仓退出提示", "\n".join(lines))
    except Exception as e:
        print(f"[exit] 推送失败：{e}")


def job_data_sync(cfg: dict) -> None:
    """交易日 17:30：收盘后全量刷新自选标的 K 线，并结算信号质量。"""
    if not is_trade_day():
        print("[sync] 非交易日，跳过")
        _write_state("sync", "非交易日跳过")
        return
    source = AkShareSource()
    ok, failed = 0, []
    for w in db.list_watchlist():
        try:
            n = refresh(w["code"], source, cfg["data"]["kline_dir"])
            print(f"[sync] {w['code']} K线刷新 {n} 根")
            ok += 1
        except Exception as e:
            failed.append(w["code"])
            print(f"[sync] {w['code']} 刷新失败: {e}")
    if failed:
        print(f"[sync] 注意：{len(failed)} 只标的刷新失败，次日同步会重试")
    for idx in ("sh000001", "sz399001", "sz399006"):
        try:
            n = refresh(idx, source, cfg["data"]["kline_dir"])
            print(f"[sync] 指数 {idx} K线刷新 {n} 根")
        except Exception as e:
            print(f"[sync] 指数 {idx} 刷新失败: {e}")
    try:
        from app.datasource.stock_dict import refresh as refresh_dict
        n = refresh_dict()
        print(f"[sync] 标的字典刷新 {n} 只")
    except Exception as e:
        print(f"[sync] 标的字典刷新失败（沿用旧文件）: {e}")
    try:
        n = db.expire_stale_signals()
        print(f"[sync] 信号过期归档 {n} 条")
    except Exception as e:
        print(f"[sync] 信号过期失败: {e}")
    try:
        from app.engine.outcome import settle_signal_outcomes
        n = settle_signal_outcomes(cfg)
        print(f"[sync] 信号质量结算更新 {n} 条")
    except Exception as e:
        print(f"[sync] 信号质量结算失败: {e}")
    try:
        from app.engine.backup import backup_data
        backup_data(cfg)
    except Exception as e:
        print(f"[sync] 数据备份失败: {e}")
    job_exit_check(cfg)          # K 线刷新完之后再评估持仓退出，用当天收盘价
    try:
        from app.engine import reconcile
        rec = reconcile.daily_reconcile(cfg)
        print(f"[sync] 券商对账: {rec['status']}" +
              (f" 差异 {rec['diff_pct']*100:.2f}%" if rec.get("diff_pct") else ""))
    except Exception as e:
        print(f"[sync] 券商对账失败: {e}")
    try:
        from app.engine import kill_switch
        if cfg.get("risk", {}).get("kill_switch_auto", False):
            risk = kill_switch.evaluate_risk(cfg)
            print(f"[sync] 风控评估: 当日 {risk['day_drawdown']*100:.2f}% / "
                  f"峰值 {risk['peak_drawdown']*100:.2f}% → {risk['state']}")
    except Exception as e:
        print(f"[sync] 风控评估失败: {e}")
    _write_state("sync", f"K线刷新 {ok} 只" +
                 (f"（失败：{'、'.join(failed)}）" if failed else "") + " / 质量结算 / 备份完成")


def job_intraday(cfg: dict) -> None:
    """盘中轮询（默认每 5 分钟）：实时价追加今日 K 线后跑信号引擎，触发即推送。

    只在交易时段内执行（09:30-11:30 / 13:00-15:00），非时段静默返回。
    """
    if not in_trading_session():
        return
    result = signal_engine.run_signals(cfg, spot_mode=True)
    print(f"[intraday] 标的{result['watch']} 生成{len(result['generated'])} 跳过{len(result['skipped'])}")
    _print_premium(result)
    _write_state("intraday", f"生成{len(result['generated'])}条")


# ---------- 启动 ----------

def start_scheduler(cfg: dict) -> None:
    sch = BlockingScheduler(timezone="Asia/Shanghai")
    jobs = cfg.get("schedule", {})
    sch.add_job(job_heartbeat, "cron", args=[cfg],
                **jobs.get("heartbeat", {"hour": 9, "minute": 35}),
                id="heartbeat", misfire_grace_time=600)
    sch.add_job(job_signal_scan, "cron", args=[cfg],
                **jobs.get("eod_signal", {"hour": 14, "minute": 50}),
                id="eod_signal", misfire_grace_time=600)
    sch.add_job(job_data_sync, "cron", args=[cfg],
                **jobs.get("data_sync", {"hour": 17, "minute": 30}),
                id="data_sync", misfire_grace_time=3600)
    intra = int(jobs.get("intraday", 0) or 0)
    if intra > 0:
        # 盘中实时扫描：交易时段内每 N 分钟一次（job 内部再过滤真实时段）
        sch.add_job(job_intraday, "cron", args=[cfg],
                    hour="9-11,13-14", minute=f"*/{intra}",
                    id="intraday", misfire_grace_time=600)
        print(f"调度器：盘中轮询每 {intra} 分钟（交易时段生效）")
    print(f"调度器已启动（交易日：心跳 09:35 / 尾盘信号 14:50 / 数据同步 17:30）"
          f"  Ctrl+C 退出")
    try:
        sch.start()
    except (KeyboardInterrupt, SystemExit):
        print("调度器已停止")