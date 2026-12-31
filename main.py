"""入口：A股量化系统命令行。

用法：
    python main.py backtest --code 513530 --strategy double_ma \
        --start 2023-10-21 --end 2026-10-21 --capital 100000
    python main.py serve --port 8000        # 启动 Web 回测工作台
"""
import argparse

from app.backtest.engine import Fees, run_backtest
from app.backtest.report import print_report
from app.config import load_config
from app.datasource.akshare_source import AkShareSource
from app.datasource.kline_store import get_or_fetch
from app.strategy.registry import get as get_strategy


def cmd_backtest(args, cfg: dict) -> None:
    source = AkShareSource()
    kline_dir = cfg["data"]["kline_dir"]

    df = get_or_fetch(args.code, source, kline_dir, start=args.start, end=args.end)
    if df is None or df.empty:
        raise SystemExit(f"未取到 {args.code} 的行情数据，请检查代码与网络。")

    strategy = get_strategy(args.strategy)
    df = strategy.compute(df)                       # 先算好指标
    res = run_backtest(df, strategy, args.capital,
                       Fees(**cfg["fees"]), code=args.code)
    print_report(res, args.capital)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="quant", description="A股量化系统 (P1)")
    sub = p.add_subparsers(dest="command", required=True)

    bt = sub.add_parser("backtest", help="单策略回测")
    bt.add_argument("--code", required=True, help="标的代码，如 513530 / 002156")
    bt.add_argument("--strategy", default="double_ma", help="策略 code，默认 double_ma")
    bt.add_argument("--start", default=None, help="起始日 YYYY-MM-DD，默认全量")
    bt.add_argument("--end", default=None, help="结束日 YYYY-MM-DD，默认最新")
    bt.add_argument("--capital", type=float, default=100000.0, help="初始资金，默认 100000")

    sv = sub.add_parser("serve", help="启动 Web 控制台（回测工作台）")
    sv.add_argument("--port", type=int, default=8000, help="端口，默认 8000")
    sv.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")

    dr = sub.add_parser("dryrun", help="模拟盘：同一信号链路落库但不推送成交建议")
    dr.add_argument("--spot", action="store_true", help="强制用实时价（默认按交易时段自动判断）")

    rp = sub.add_parser("replay", help="信号回放诊断：录制快照灌回引擎，只比信号不比 PnL")
    rp.add_argument("--input", required=True, help="快照 JSON 文件（单条或数组）")

    sc = sub.add_parser("schedule", help="启动定时调度（心跳/尾盘信号/数据同步，常驻）")

    ri = sub.add_parser("reconcile-import",
                        help="导入券商持仓文件生成对账快照（不改账本）")
    ri.add_argument("--file", default=None, help="同花顺/券商导出的持仓 csv 或 xlsx")
    ri.add_argument("--cash", type=float, default=None,
                    help="券商账户可用资金；缺省取账本现金并在快照中标注")
    ri.add_argument("--as-of", default=None, help="快照日期 YYYY-MM-DD，默认今天")
    ri.add_argument("--from-ledger", action="store_true",
                    help="用当前账本生成基准快照（仅验证链路，非券商真实数据）")
    ri.add_argument("--dry-run", action="store_true", help="只解析打印，不写快照文件")

    sp = sub.add_parser("signals-purge-danger",
                        help="清扫存量「danger 持仓买入」信号（默认预览，--yes 才执行）")
    sp.add_argument("--yes", action="store_true", help="确认执行：置为 REJECTED 并留痕")

    bc = sub.add_parser("buy-check",
                        help="买入前四道硬闸门检查（位置/时点/计划/现金；REJECT 退出码 1）")
    bc.add_argument("--code", required=True, help="标的代码")
    bc.add_argument("--price", type=float, required=True, help="拟买入价")
    bc.add_argument("--shares", type=int, default=0, help="拟买入股数（现金闸需要）")
    bc.add_argument("--fee", type=float, default=0.0, help="预估费用，默认 0")
    bc.add_argument("--stop", type=float, default=None, help="止损价（必须低于买入价）")
    bc.add_argument("--target", type=float, default=None, help="目标价（可选）")
    bc.add_argument("--deadline", default=None, help="计划失效日 YYYY-MM-DD")
    bc.add_argument("--invalidate", default=None, help="证伪条件（一句话）")
    bc.add_argument("--backfill", action="store_true",
                    help="补录/回溯场景：不校验下单时点")
    bc.add_argument("--record", action="store_true", help="把本次检查写入 buy_gate_log")
    bc.add_argument("--note", default="")
    bc.add_argument("--json", action="store_true", help="输出 JSON（脚本用）")

    bl = sub.add_parser("buy-gate-log", help="查看买入闸门审计：历史拦截记录与通过率")
    bl.add_argument("--days", type=int, default=30, help="统计窗口（天），默认 30")
    bl.add_argument("--limit", type=int, default=20, help="明细条数，默认 20")

    rg = sub.add_parser("regime", help="市场节点事件库：记录历史顶底、比对当前状态")
    rgsub = rg.add_subparsers(dest="regime_cmd", required=True)
    rgsub.add_parser("list", help="列出全部节点")
    rgsub.add_parser("seed", help="写入内置节点（幂等）")
    rgs = rgsub.add_parser("show", help="查看单个节点详情")
    rgs.add_argument("key", help="event_key 或 id")
    rgm = rgsub.add_parser("match", help="当前状态与事件库比对")
    rgm.add_argument("--fp", action="append", default=[],
                     help="维度赋值，如 turnover_yi=6820，可重复")
    rgm.add_argument("--date", default=None,
                     help="改用已保存的观测快照（YYYY-MM-DD）；缺省取最新快照")
    rgo = rgsub.add_parser("observe", help="记录今日状态观测（供日后回溯）")
    rgo.add_argument("--date", default=None, help="观测日 YYYY-MM-DD，默认今天")
    rgo.add_argument("--close", type=float, required=True, help="指数收盘")
    rgo.add_argument("--change", type=float, default=None, help="当日涨跌幅 %%")
    rgo.add_argument("--turnover", type=float, default=None, help="全市场成交额（亿元）")
    rgo.add_argument("--high", type=float, default=None, help="区间高点（缺省取事件库）")
    rgo.add_argument("--low", type=float, default=None, help="区间低点（缺省取事件库）")
    rgo.add_argument("--fp", action="append", default=[], help="额外维度 key=value")
    rgo.add_argument("--note", default="")
    return p


def main() -> None:
    args = build_parser().parse_args()
    cfg = load_config()
    if args.command == "backtest":
        cmd_backtest(args, cfg)
    elif args.command == "serve":
        cmd_serve(args)
    elif args.command == "schedule":
        cmd_schedule(cfg)
    elif args.command == "dryrun":
        cmd_dryrun(args, cfg)
    elif args.command == "replay":
        cmd_replay(args, cfg)
    elif args.command == "reconcile-import":
        cmd_reconcile_import(args)
    elif args.command == "signals-purge-danger":
        cmd_purge_danger(args)
    elif args.command == "buy-check":
        cmd_buy_check(args, cfg)
    elif args.command == "buy-gate-log":
        cmd_buy_gate_log(args)
    elif args.command == "regime":
        cmd_regime(args, cfg)


def cmd_schedule(cfg: dict) -> None:
    from app.engine.scheduler import start_scheduler
    start_scheduler(cfg)


def cmd_dryrun(args, cfg: dict) -> None:
    """模拟盘：与实盘共用信号引擎、闸门与账本，只是信号落 dryrun=1 且不推送。"""
    from app.engine.signals import run_signals
    from app.trading_calendar import in_trading_session

    spot = args.spot if args.spot else in_trading_session()
    result = run_signals(cfg, dry_run=True, spot_mode=spot)
    print(f"模拟盘扫描（{'实时价' if spot else '日线收盘价'}）："
          f"生成 {len(result['generated'])} 条 / 拦截 {len(result['skipped'])} 条")
    for g in result["generated"]:
        print(f"  {g['code']} {g['side']} {g['strategy']} "
              f"{g['shares']}股 @ {g['price']:.3f}  uid={g.get('uid')}")
    for s in result["skipped"][:10]:
        print(f"  拦截 {s.get('code', '—')}: {s['reason']}")


def cmd_replay(args, cfg: dict) -> None:
    from app.engine.replay import replay_file
    import json
    result = replay_file(args.input, cfg)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_reconcile_import(args) -> None:
    """把券商导出文件转成对账快照；只写快照，不动账本。"""
    from app import broker_import

    if not args.from_ledger and not args.file:
        raise SystemExit("请提供 --file <持仓文件>，或用 --from-ledger 生成基准快照")
    try:
        if args.from_ledger:
            snap = broker_import.from_ledger(cash=args.cash, as_of=args.as_of,
                                             dry_run=args.dry_run)
        else:
            snap = broker_import.import_file(args.file, cash=args.cash,
                                             as_of=args.as_of, dry_run=args.dry_run)
    except broker_import.SnapshotError as e:
        raise SystemExit(f"快照生成失败：{e}")
    print(broker_import.summarize(snap))


def cmd_purge_danger(args) -> None:
    """清扫存量的「danger 持仓买入」信号：闸门 6 只拦新信号，存量需一次清理。

    默认只预览不动数据；--yes 才置为 REJECTED，原因写入 signal_transition_log。
    """
    from app import db
    from app.account import core as account
    from app.engine import signal_state

    victims = []
    for r in db.list_signals():
        if str(r["side"]) != "buy":
            continue
        if signal_state.state_of(r["id"]) not in ("NEW", "PUSHED"):
            continue
        reason = account.danger_buy_reason(r["code"])
        if reason:
            victims.append((r, reason))

    print(f"扫描完成：存量 danger 买入信号 {len(victims)} 条")
    for r, reason in victims:
        st = signal_state.state_of(r["id"])
        print(f"  #{r['id']} {r['code']} {str(r['created_at'])[:16]} {st} :: {reason}")
    if not victims:
        return
    if not args.yes:
        print("预览模式，未改动任何数据；确认执行请加 --yes")
        return

    done = 0
    for r, reason in victims:
        if signal_state.transition(r["id"], "REJECTED", reason, actor="system"):
            db.set_signal_status(r["id"], "ignored")
            done += 1
    print(f"已置为 REJECTED 并留痕：{done} 条")


def _pad(s: str, width: int) -> str:
    """按终端显示宽度左对齐（中文按 2 格算）。"""
    def w(x: str) -> int:
        return sum(2 if ord(c) > 0x2E80 else 1 for c in str(x))
    s = str(s)
    return s + " " * max(0, width - w(s))


def cmd_buy_check(args, cfg: dict) -> None:
    """买入前四道硬闸门：位置 / 时点 / 计划 / 现金。"""
    import json as _json

    from app import db
    from app.engine import buy_gate

    db.init_db()          # 幂等建表：旧库没有 buy_gate_log 时补上
    plan = None
    if any(v is not None for v in (args.stop, args.deadline, args.invalidate)):
        plan = {"stop": args.stop, "target": args.target,
                "deadline": args.deadline, "invalidate": args.invalidate}

    res = buy_gate.evaluate(args.code.strip(), args.price, args.shares, plan=plan,
                            cfg=cfg, live=not args.backfill, fee=args.fee)
    if args.record:
        res["log_id"] = buy_gate.log_result(res, "cli", args.note)

    if args.json:
        print(_json.dumps(res, ensure_ascii=False, indent=2))
    else:
        name = next((w["name"] for w in db.list_watchlist()
                     if w["code"] == res["code"]), "") or ""
        print(f"\n买入闸门 · {res['code']} {name}".rstrip())
        print(f"{res['price']:.2f} × {res['shares']} 股 = ¥{res['amount']:,.0f}"
              f"    检查时间 {res['checked_at']}"
              f"{'（补录模式：不校验时点）' if args.backfill else '（实时）'}")
        print("─" * 62)
        if res["verdict"] == "DISABLED":
            print("闸门未启用（config.yaml 的 buy_gate 段缺失或 enabled=false）")
            return
        for g in res["gates"]:
            mark = {"pass": "PASS  ", "reject": "REJECT", "skip": "SKIP  "}.get(g["status"], g["status"])
            print(f"{_pad(g['name'], 10)}{mark}  {g['detail']}")
        print("─" * 62)
        bad = [g for g in res["gates"] if g["status"] == "reject"]
        skip = [g for g in res["gates"] if g["status"] == "skip"]
        if bad:
            print(f"结论 REJECT：禁止买入 —— {len(res['gates'])} 道中 {len(bad)} 道不通过")
        else:
            extra = f"（{len(skip)} 道未校验）" if skip else ""
            print(f"结论 PASS：可以买入{extra}")
        print()

    if not res["passed"]:
        raise SystemExit(1)


def cmd_buy_gate_log(args) -> None:
    """买入闸门审计：拦截了多少次、卡在哪一道。"""
    import json as _json

    from app import db
    from app.engine import buy_gate

    db.init_db()
    st = buy_gate.stats(args.days)
    if not st["total"]:
        print(f"近 {args.days} 天没有闸门检查记录（buy-check --record 才会落库）")
        return
    rate = "—" if st["pass_rate"] is None else f"{st['pass_rate'] * 100:.0f}%"
    print(f"近 {args.days} 天：检查 {st['total']} 次 / 通过 {st['pass']} / 拦截 {st['reject']}"
          f" / 强制绕过 {st['override']}    通过率 {rate}")
    if st["by_gate"]:
        names = buy_gate.GATE_NAMES
        items = sorted(st["by_gate"].items(), key=lambda x: -x[1])
        print("拦截构成：" + "、".join(f"{names.get(k, k)} {v} 次" for k, v in items))
    rows = buy_gate.history(args.limit)
    if not rows:
        return
    print()
    for r in rows:
        reasons = _json.loads(r["reasons"] or "[]")
        print(f"{str(r['created_at'])[:16]}  {_pad(r['code'], 8)}"
              f"{_pad(r['verdict'], 14)}{(reasons[0] if reasons else '')[:56]}")


def cmd_regime(args, cfg: dict) -> None:
    """市场节点事件库：记录 / 查看 / 匹配。"""
    from app.regime import events as ev_store
    from app.regime import fingerprint as fp_mod
    from app.regime import observe as obs

    ev_store.seed()  # 内置节点幂等写入

    cmd = args.regime_cmd
    if cmd == "seed":
        print(f"内置节点已写入，当前共 {len(ev_store.list_events())} 个节点")
        return

    if cmd == "list":
        evs = ev_store.list_events()
        if not evs:
            print("事件库为空，先执行 python main.py regime seed")
            return
        print(f"{'日期':<12}{'类型':<8}{'极值':>10}{'收盘':>10}  标签")
        for e in evs:
            p = f"{e['price']:.2f}" if e["price"] else "-"
            c = f"{e['close']:.2f}" if e["close"] else "-"
            print(f"{e['event_date']:<12}{e['event_type']:<8}{p:>10}{c:>10}  {e['label']}")
        return

    if cmd == "show":
        e = ev_store.get_event(args.key)
        if e is None:
            print(f"未找到节点：{args.key}")
            return
        print(f"【{e['event_date']} {e['event_type']}】{e['label']}")
        print(f"极值 {e['price']}  收盘 {e['close']}  幂等键 {e['event_key']}\n")
        print("— 驱动因子 —")
        for d in e["drivers"]:
            print(f"  [{d.get('layer')}] {d.get('text')}")
        print("\n— 判断清单（当时） —")
        for c in e["checklist"]:
            print(f"  {'✓' if c.get('hit') else '✗'} {c.get('text')}")
        print("\n— 可量化指纹 —")
        for k, v in (e["fingerprint"] or {}).items():
            spec = fp_mod.DIMS.get(k, {})
            print(f"  {spec.get('label', k)}: {'未采集' if v is None else v}")
        print("\n— 后续走势 —")
        for k, v in (e["aftermath"] or {}).items():
            print(f"  {k}: {v}")
        print("\n— 可复用规则 —")
        for r in e["rules"]:
            print(f"  · {r}")
        print(f"\n备注：{e['notes']}\n来源：{e['source']}")
        return

    if cmd == "observe":
        from datetime import date as _date
        d = args.date or _date.today().isoformat()
        extra = fp_mod.parse_fp_args(args.fp)
        rec = obs.record(d, args.close, args.change, args.turnover,
                         args.high, args.low, extra, args.note)
        print(f"已记录 {d} 状态观测：")
        for k, v in rec["fingerprint"].items():
            label = fp_mod.DIMS.get(k, {}).get("label", k)
            print(f"  {label}: {v}")
        print(f"  基准：高点 {rec['baseline']['high']} / 低点 {rec['baseline']['low']}")
        return

    if cmd == "match":
        if args.date == "latest" or (args.date is None and not args.fp):
            saved = ev_store.latest_observation()
            if saved is None:
                print("尚无观测快照，请先执行 regime observe，或用 --fp 直接给值。")
                return
            cur = saved["fingerprint"]
            print(f"使用观测快照 {saved['obs_date']}（收 {saved['close']}）")
        elif args.date:
            saved = next((o for o in ev_store.list_observations(365)
                          if o["obs_date"] == args.date), None)
            if saved is None:
                print(f"未找到 {args.date} 的观测快照")
                return
            cur = saved["fingerprint"]
        else:
            cur = fp_mod.parse_fp_args(args.fp)

        res = fp_mod.match(cur, ev_store.list_events())
        ps = fp_mod.position_score(cur)

        print("\n=== 当前状态指纹 ===")
        for k, v in cur.items():
            print(f"  {fp_mod.DIMS.get(k, {}).get('label', k)}: {v}")
        print(f"  有效维度 {res['covered_dims']}/{res['total_dims']}")

        print(f"\n=== 匹配结论：{res['verdict']} ===")
        print(f"{res['advice']}\n")
        for i, m in enumerate(res["matches"], 1):
            print(f"#{i} {m['event_date']} {m['event_type']}  相似度 {m['score']:.2f}  "
                  f"覆盖 {m['coverage']:.0%}  {m['label']}")
            if m["same"]:
                print("   一致：" + "、".join(
                    f"{x['label']}({x['current']} vs {x['event']})" for x in m["same"]))
            if m["differ"]:
                print("   差异：" + "、".join(
                    f"{x['label']}({x['current']} vs {x['event']})" for x in m["differ"]))
            if m["missing"]:
                print("   缺失：" + "、".join(x["label"] for x in m["missing"]))
            if i == 1 and m["aftermath"].get("pattern"):
                print(f"   当时后续：{m['aftermath']['pattern']}")
            if i == 1:
                for r in m["rules"][:3]:
                    print(f"   · {r}")

        print("\n=== 位置仪表（启发式，非预测） ===")
        for name, key in (("顶部风险", "top_risk"), ("底部机会", "bottom_opportunity")):
            s = ps[key]
            sc = "证据不足" if s["score"] is None else f"{s['score']} 分"
            print(f"  {name}：{sc}（已评估 {s['evaluated']} 条，缺 {s['unknown']} 条）")
            for h in s["hits"]:
                print(f"    ✓ {h}")
        return


def cmd_serve(args) -> None:
    import uvicorn
    print(f"回测工作台启动: http://{args.host}:{args.port}  (Ctrl+C 退出)")
    uvicorn.run("app.web.app:app", host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()