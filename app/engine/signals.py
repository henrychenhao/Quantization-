"""实时监控引擎：对开启量化的自选标的逐一跑绑定策略，生成信号。

前置校验（对齐参考系统行为）：
0. 数据新鲜度  —— 本地 K 线必须已含上一个交易日；过期先补拉，仍过期则跳过
                  （拿旧 K 线出的信号比没有信号更危险）
1. 价格校验    —— 现价有效（非空非零）
2. 涨跌停过滤  —— 涨停买不进、跌停卖不出，信号无意义直接跳过
2b. ETF 溢价   —— 溢价超阈值禁买（买在溢价上=成交即亏损，与标的好坏无关）
3. 资金/持仓校验 —— 买入信号需可用现金覆盖（预计金额+佣金），不足收缩股数，
                  不足一手则跳过；卖出信号需有持仓，建议卖出现有持仓股数。
                  现金按**本轮累计**扣减：多标的同日买入不会各自按全额现金估股数；
                  同一标的的多个策略是备选，只按其中最大一笔占用。
4. 去重校验    —— 同一标的×同一策略当日仅一条未决信号
5. 组合级风控  —— 买入信号校验总仓位/单标的/现金预留上限（config.yaml risk 段，0=不限）
6. 退出纪律禁买 —— 退出引擎判 danger 的持仓不得同时生成买入信号（exit.block_danger_buy，
                  默认开启）；卖出信号不受限。避免"该走"与"补仓"同时推送的自相矛盾。

产出：信号入库 + 企微推送 + 推送日志。此模块不自动下单。
"""
import hashlib
import json
from datetime import datetime

import pandas as pd

from app import db
from app.account import core as account
from app.engine import exits, kill_switch, signal_state
from app.backtest.engine import Fees
from app.datasource.akshare_source import AkShareSource, EastMoneySource
from app.datasource import etf_premium
from app.datasource.base import is_etf
from app.datasource.kline_store import StaleDataError, get_or_fetch, load_local
from app.market_rules import limit_pct
from app.notify import wecom
from app.strategy import registry
from app.trading_calendar import prev_trade_day


def _portfolio_market_value(kline_dir: str) -> float:
    """组合持仓总市值：各持仓股数 × 本地 K 线最新收盘（无网络开销）。"""
    mv = 0.0
    for code, p in account.positions().items():
        df = load_local(code, kline_dir)
        if df is not None and not df.empty:
            mv += p["shares"] * float(df["close"].iloc[-1])
    return mv


def _merge_spot_bar(df: pd.DataFrame, info: dict, today: pd.Timestamp) -> tuple[pd.DataFrame, float]:
    """把实时价合成「今日」一根 K 线（前复权口径），返回 (df, 今日收盘价)。

    - 复权对齐：历史是前复权，实时价是未复权，用「qfq 昨收 ÷ 未复权昨收」作因子；
      无除权时因子 = 1，无副作用。
    - 今天已有日线（盘中补拉、收盘后重扫）→ **覆盖**该根而不是跳过：spot_mode 的
      语义是"用此刻的价"，留着几小时前抓的半根 K 线会让信号整体滞后。
    - open/high/low 优先取实时快照的真实值，缺失才退回现价（盘前这些字段常为 0）。
      早期版本一律用"昨日开盘价"当今日开盘，唐奇安/布林等看高低点的策略会失真。
    """
    raw_prev = float(info.get("prev_close") or 0)
    hist = df[df.index.normalize() < today]          # 今天之前的日线（qfq）
    qfq_prev = float(hist["close"].iloc[-1]) if not hist.empty else 0.0
    factor = (qfq_prev / raw_prev) if (raw_prev > 0 and qfq_prev > 0) else 1.0

    spot = float(info["price"]) * factor
    o = (float(info.get("open") or 0) * factor) or spot
    h = max(float(info.get("high") or 0) * factor, spot, o)
    low_raw = float(info.get("low") or 0) * factor
    l = min(low_raw or spot, spot, o)
    row = {"open": o, "high": h, "low": l, "close": spot,
           "volume": float(info.get("volume") or 0.0), "amount": 0.0}
    if "amount" not in df.columns:
        row.pop("amount")
    bar = pd.DataFrame([row], index=[today])
    if not df.empty and df.index[-1].normalize() == today:
        df = pd.concat([df.iloc[:-1], bar])          # 覆盖今日半根
    else:
        df = pd.concat([df, bar])
    return df, spot


def _combo_risk_check(code: str, side: str, price: float, shares: int, fee: float,
                      risk: dict, kline_dir: str, cash: float) -> str | None:
    """闸门5：组合级风控（仅买入信号）。返回拦截原因，None 表示放行。

    risk 段（config.yaml）：
      max_position_ratio  买入后全部持仓市值 / 总资产 上限（0=不限）
      max_single_ratio    买入后该标的市值 / 总资产 上限（0=不限）
      min_cash_ratio      买入后现金 ≥ 初始资金 × 该比例（0=不限）
    均为 0 或未配置时不限制，保持原有行为。
    """
    if side != "buy":
        return None
    max_pos = float(risk.get("max_position_ratio") or 0)
    max_single = float(risk.get("max_single_ratio") or 0)
    min_cash = float(risk.get("min_cash_ratio") or 0)
    if not (max_pos or max_single or min_cash):
        return None

    mv = _portfolio_market_value(kline_dir)
    total = cash + mv
    if total <= 0:
        return None
    buy_mv = price * shares
    this_mv = buy_mv
    pos = account.position_of(code)
    if pos:
        this_mv += pos["shares"] * price
    new_mv = mv + this_mv
    new_cash = cash - buy_mv - fee
    if max_pos and new_mv / total > max_pos:
        return f"组合级风控：买入后仓位 {new_mv / total:.0%} 超上限 {max_pos:.0%}"
    if max_single and this_mv / total > max_single:
        return f"组合级风控：该标的占比 {this_mv / total:.0%} 超单标的上限 {max_single:.0%}"
    if min_cash and new_cash < min_cash * db.get_initial_cash():
        return f"组合级风控：买入后现金 ¥{new_cash:,.0f} 低于预留 ¥{min_cash * db.get_initial_cash():,.0f}"
    return None


def _estimate_buy_shares(cash: float, price: float, fees: Fees) -> int:
    """按可用现金估算整手买入股数（预留滑点+佣金）。"""
    if price <= 0:
        return 0
    exec_price = price * (1 + fees.slippage)
    shares = int((cash / (exec_price * (1 + fees.commission))) // 100 * 100)
    return max(shares, 0)


def _limit_pct(code: str, name: str = "") -> float | None:
    """涨跌停幅度（规则见 app/market_rules.py，与回测共用同一口径）。"""
    return limit_pct(code, name)


def _premium_block(side: str, prem: dict | None, cfg: dict) -> str | None:
    """闸门 2b：ETF 溢价。返回拦截原因，None 表示放行。

    只在**买入**方向拦截：溢价买入是确定的成本（净值不涨、价格也会向净值回归），
    而溢价对卖出方是收益——同一件事，方向不同意义相反。

    prem 为 None（数据源不可用 / 非 ETF）时一律放行（fail-open），
    由调用方在推送里如实告知「本次未做溢价过滤」。
    """
    if side != "buy" or not prem:
        return None
    pc = cfg.get("premium") or {}
    max_premium = float(pc.get("max_premium") or 0)
    if max_premium <= 0:
        return None
    premium = prem.get("premium")
    if premium is None or premium <= max_premium:
        return None
    return (f"ETF 溢价 {premium:+.2%} 超上限 {max_premium:.1%}"
            f"（现价 {prem['price']:.3f} / IOPV {prem['iopv']:.3f}），"
            f"买入即锁定这部分亏损，等溢价回落到 {max_premium:.1%} 以内再看")


def _premium_note(side: str, prem: dict | None, cfg: dict) -> str:
    """溢价提示后缀：买入侧未达拦截线时提醒成本，卖出侧提示可吃到溢价。"""
    if not prem:
        return ""
    premium = prem.get("premium")
    if premium is None:
        return ""
    pc = cfg.get("premium") or {}
    if side == "buy":
        warn = float(pc.get("warn_premium") or 0)
        if warn and premium >= warn:
            return f"；⚠️ 场内溢价 {premium:+.2%}，买入成本偏高"
        return ""
    max_premium = float(pc.get("max_premium") or 0)
    if premium > max_premium > 0 or premium >= float(pc.get("warn_premium") or 0) > 0:
        return f"；场内溢价 {premium:+.2%}，卖出可吃到这笔溢价"
    return ""


def _load_premiums(items: list, cfg: dict) -> tuple[dict, dict]:
    """扫描前一次性取本轮涉及的 ETF 溢价，返回 (map, status)。

    没有 ETF、或 premium 段未启用时零网络请求——非 ETF 用户完全不受影响。
    """
    pc = cfg.get("premium") or {}
    enabled = float(pc.get("max_premium") or 0) or float(pc.get("warn_premium") or 0)
    codes = [w["code"] for w in items if is_etf(w["code"])]
    if not enabled or not codes:
        return {}, {"available": False, "skipped": True, "error": None, "codes": []}
    if pc.get("only_cross_border"):
        names = {w["code"]: (w["name"] or "") for w in items}
        codes = [c for c in codes if etf_premium.is_cross_border(names.get(c, ""), c)]
        if not codes:
            return {}, {"available": False, "skipped": True, "error": None, "codes": []}
    try:
        data = etf_premium.fetch(codes, ttl=pc.get("ttl"))
    except Exception as e:                     # 数据层已兜底，这里再保一层
        return {}, {"available": False, "skipped": False, "error": str(e), "codes": codes}
    st = etf_premium.status()
    return data, {"available": bool(data), "skipped": False,
                  "error": st.get("error"), "codes": codes,
                  "total": st.get("count")}


def _premium_push_note(code: str, side: str, prem_status: dict) -> str | None:
    """溢价数据不可用、而这条买入信号本该被它过滤时，在推送里如实说明。

    只在「涉及 ETF 的买入信号」上说，不刷屏；`skipped=True`（未启用/无 ETF 可查）
    属于设计上就不做，不需要提醒。
    """
    if side != "buy" or not is_etf(code):
        return None
    if prem_status.get("skipped") or prem_status.get("available"):
        return None
    err = (prem_status.get("error") or "原因未知")
    return f"⚠️ ETF 溢价数据不可用（{err[:60]}），本信号未做溢价过滤，请自行核对场内溢价"


def run_signals(cfg: dict, dry_run: bool = False, spot_mode: bool = False) -> dict:
    """扫描全部开启的标的 → 校验 → 生成信号 → 推送。

    dry_run=True：只返回将要生成的信号，不落库不推送（页面预览用）。
    spot_mode=True：盘中模式——用新浪实时价追加"今日"一根 K 线再判断，
    信号反映盘中行情而非昨日收盘（历史 K 线不被污染）。14:50 尾盘扫描与
    盘中轮询都必须用它，否则判断基于昨天的 K 线却标成今天的信号。
    返回 {generated: [...], skipped: [...], codes: n}
    """
    # 熔断闸门（批次3）：PAUSE 停新信号，HALT 连推送也停；独立于策略逻辑。
    ks = kill_switch.state()
    if ks["level"] != "NORMAL":
        return {"generated": [], "skipped": [{"code": "—",
                "reason": f"熔断 {ks['level']}：{ks['reason'] or '人工拉闸'}"}],
                "watch": 0, "kill_switch": ks}
    if cfg.get("risk", {}).get("kill_switch_auto", False):
        risk = kill_switch.evaluate_risk(cfg)
        if risk["triggered"]:
            ks = kill_switch.state()
            return {"generated": [], "skipped": [{"code": "—",
                    "reason": f"日损熔断：{'；'.join(risk['triggered'])}"}],
                    "watch": 0, "kill_switch": ks, "risk": risk}

    items = [w for w in db.list_watchlist() if w["quant_enabled"]]
    fees = Fees(**cfg.get("fees", {}))
    kline_dir = cfg["data"]["kline_dir"]
    all_inst = registry.all_strategies()   # 含调参与副本，整个扫描期口径一致
    source = AkShareSource()
    wecom.init(cfg.get("push", {}))          # 信号推送前确保 webhook 就绪（幂等）

    generated, skipped = [], []
    prem_map, prem_status = _load_premiums(items, cfg)   # 无 ETF 时零请求
    cash = account.cash()
    # 本轮现金占用：同一标的的多个策略是**备选**（选一个执行），按该标的最高一笔算；
    # 不同标的才真叠加。早期版本每个标的都按「全额现金 × 占比」估股数，多标的同日
    # 买入时建议量合计可远超真实现金。
    reserved: dict[str, float] = {}

    def available_cash(exclude_code: str | None = None) -> float:
        """扣除本轮已占用后的可用现金。

        exclude_code：评估该标的自身信号时排除它自己的占用——同标的的多个策略
        是备选方案（你只会执行其中一个），不该互相挤占额度。
        """
        used = sum(v for k, v in reserved.items() if k != exclude_code)
        return max(0.0, cash - used)

    # 缓存新鲜度基线：盘中/尾盘最多只可能有到上一个交易日的数据
    min_last = prev_trade_day()
    exit_rules = exits.rules_of(cfg)   # 闸门6：退出纪律判据（整个扫描期口径一致）

    for w in items:
        code, name = w["code"], w["name"] or w["code"]
        try:
            strategies = json.loads(w["strategies"] or "[]")
        except json.JSONDecodeError:
            strategies = []
        if not strategies:
            skipped.append({"code": code, "reason": "未绑定策略"})
            continue

        try:
            df = get_or_fetch(code, source, kline_dir, min_last=min_last,
                              fallback=EastMoneySource())
        except StaleDataError as e:
            skipped.append({"code": code, "reason": f"K线过期：{e}"})
            continue
        except Exception as e:
            skipped.append({"code": code, "reason": f"行情获取失败：{e}"})
            continue
        if df is None or df.empty:
            skipped.append({"code": code, "reason": "无行情数据"})
            continue

        # 盘中模式：实时价合成/覆盖"今日"K 线（指标不含未来数据，历史不被污染）
        spot_info = None
        if spot_mode:
            info = source.get_spots([code]).get(code)
            if not info or not (info.get("price", 0) > 0):
                skipped.append({"code": code, "reason": "实时价获取失败/停牌"})
                continue
            # 极端涨跌防护：|当日涨跌幅| 超阈值（默认 15%）的盘中价不生成信号。
            # 防数据源异常值/瞬间脉冲追高（实锤案例：159107 盘中 +19.5% 异常价触发假金叉）。
            max_move = float(cfg.get("risk", {}).get("max_intraday_move") or 0.15)
            chg = info.get("change_pct")
            if chg is not None and abs(float(chg)) / 100.0 > max_move:
                skipped.append({"code": code,
                                "reason": f"盘中涨跌 {float(chg):+.1f}% 超阈值 {max_move:.0%}，跳过（防异常价/追高）"})
                continue
            spot_info = info                    # 未复权原始值（涨跌停判定用）
            df, _spot = _merge_spot_bar(df, info, pd.Timestamp.now().normalize())

        price = float(df["close"].iloc[-1])
        # 闸门1：价格校验
        if not (price > 0) or pd.isna(price):
            skipped.append({"code": code, "reason": "价格异常/停牌"})
            continue

        # 昨收（涨跌停判定基准）：盘中用新浪未复权昨收；日 K 模式用前一交易日收盘
        prev_close = 0.0
        if spot_info and spot_info.get("prev_close"):
            prev_close = float(spot_info["prev_close"])
        elif len(df) >= 2:
            prev_close = float(df["close"].iloc[-2])

        pos = account.position_of(code)
        # 闸门6：退出纪律禁买。退出引擎判 danger 的持仓（破止损/绑定策略给卖等），
        # 不得同时生成买入信号——否则"该走"和"补仓"会同时推送，等于自动化越跌越买。
        # 仅约束买入；卖出信号照常放行。引擎异常时失败开放，不阻断入场。
        danger_note = ""
        if pos and pos["shares"] > 0 and cfg.get("exit", {}).get("block_danger_buy", True):
            try:
                _ex = exits.evaluate_one(code, pos, df, exit_rules)
                if _ex and _ex["severity"] == "danger":
                    danger_note = "; ".join(h["text"] for h in _ex["hits"]
                                            if h["severity"] == "danger")
            except Exception:
                danger_note = ""
        ctx = {
            "cash": available_cash(code),     # 扣除本轮已生成买入信号占用后的可用现金
            "shares": float(pos["shares"]) if pos else 0.0,
            "avg_cost": float(pos["avg_cost"]) if pos else 0.0,
            "last_price": db.last_trade_price(code),   # 网格锚点
        }
        for sc in strategies:
            if sc not in all_inst:
                continue
            # 闸门4：去重校验
            if not dry_run and db.duplicate_today(code, sc):
                skipped.append({"code": code, "reason": f"{sc} 当日已推送过（含已忽略），不重复"})
                continue
            strategy = all_inst[sc]
            # 网格等多档策略：由持仓量估算已持有档数（每档股数按初始资金占比估算）
            if getattr(strategy, "multi_lot", False) and pos:
                lot_shares = max(100, int((db.get_initial_cash() * strategy.lot_ratio) / price // 100 * 100))
                ctx["grid_lots"] = max(1, round(pos["shares"] / lot_shares)) if lot_shares else 1
            else:
                ctx["grid_lots"] = 0
            sdf = strategy.compute(df)
            i = len(sdf) - 1
            side = strategy.signal(sdf, i, ctx) if i >= strategy.warmup() else None
            if side is None:
                continue

            reason = strategy.explain(sdf, i, side)
            # 闸门6：退出纪律禁买——danger 持仓禁止加仓，卖出信号不受限
            if side == "buy" and danger_note:
                skipped.append({"code": code, "reason": f"{sc} 退出纪律禁买：{danger_note}（{reason}）"})
                continue
            # 闸门2：涨跌停/停牌过滤（涨停买不进、跌停卖不出，信号无意义）
            # 用未复权原始价比较：盘中的 price 已折算成前复权口径，混着比会误判
            limit_price = float(spot_info["price"]) if spot_info else price
            limit_pct = _limit_pct(code, name)
            if side == "buy" and limit_pct and prev_close > 0 \
                    and limit_price >= prev_close * (1 + limit_pct) - 1e-4:
                skipped.append({"code": code, "reason": f"{sc} 现价涨停，无法买入（{reason}）"})
                continue
            if side == "sell" and limit_pct and prev_close > 0 \
                    and limit_price <= prev_close * (1 - limit_pct) + 1e-4:
                skipped.append({"code": code, "reason": f"{sc} 现价跌停，无法卖出（{reason}）"})
                continue

            # 闸门2b：ETF 溢价（与涨跌停同属「市场能不能成交」的约束，故紧邻）
            prem = prem_map.get(code)
            prem_reason = _premium_block(side, prem, cfg)
            if prem_reason:
                skipped.append({"code": code, "reason": f"{sc} {prem_reason}（{reason}）"})
                continue
            reason += _premium_note(side, prem, cfg)

            # 闸门3：资金与持仓（分档策略按 lot_ratio 占比估算）
            avail = available_cash(code)
            if side == "buy":
                budget = avail * getattr(strategy, "lot_ratio", 1.0)
                shares = _estimate_buy_shares(budget, price, fees)
                if shares < 100:
                    used = cash - avail
                    extra = f"，本轮其它信号已占用 ¥{used:,.0f}" if used > 0.01 else ""
                    skipped.append({"code": code,
                                    "reason": f"{sc} 资金不足{extra}，跳过（{reason}）"})
                    continue
                # 闸门5：组合级风控（总仓位/单标的/现金预留）——用扣除本轮占用后的现金
                risk_fee = max(price * shares * fees.commission, fees.min_commission)
                risk_reason = _combo_risk_check(code, side, price, shares, risk_fee,
                                                cfg.get("risk", {}), kline_dir, avail)
                if risk_reason:
                    skipped.append({"code": code, "reason": f"{sc} {risk_reason}"})
                    continue
            else:
                if pos is None or pos["shares"] <= 0:
                    skipped.append({"code": code, "reason": f"{sc} 无持仓，跳过（{reason}）"})
                    continue
                shares = pos["shares"]

            amount = round(price * shares, 2)
            if side == "buy":
                # 登记本轮占用（同标的取最大一笔，避免多策略重复占用同一份现金）
                fee_est = max(amount * fees.commission, fees.min_commission)
                reserved[code] = max(reserved.get(code, 0.0), amount + fee_est)

            # 幂等 ID：同一标的×策略×交易日×原因只生成一次；dry-run 也落库，
            # 这样模拟盘与实盘走完全相同的信号链路，只是不推送（状态机禁 PUSHED）。
            today = datetime.now().strftime("%Y-%m-%d")
            digest = hashlib.sha1(reason.encode("utf-8")).hexdigest()[:8]
            uid = f"{today}-{code}-{sc}-{side}-{digest}"
            sid = db.add_signal_unique(code, name, side, sc, reason, price, shares,
                                       uid, dryrun=bool(dry_run))
            if sid is None:
                skipped.append({"code": code, "reason": f"{sc} 幂等去重：同策略同原因今日已生成"})
                continue
            generated.append({"id": sid, "uid": uid, "code": code, "name": name,
                              "side": side, "strategy": sc, "strategy_name": strategy.name,
                              "reason": reason, "price": price, "shares": shares,
                              "amount": amount, "dryrun": bool(dry_run),
                              "cash": avail if side == "buy" else None})

    # 推送：同标的同向多策略合并成一条（防刷屏；各策略建议量独立展示）
    if not dry_run and generated and not kill_switch.can_push():
        for g in generated:
            g["push"] = "blocked_by_kill_switch"
    elif not dry_run and generated:
        remain = available_cash()          # 本轮全部买入信号执行后的可用现金
        groups: dict[tuple, list] = {}
        for g in generated:
            groups.setdefault((g["code"], g["side"]), []).append(g)
        for (code, side), items in groups.items():
            head = items[0]
            content = wecom.signal_msg_merged(
                code, head["name"], side, head["price"],
                [{"strategy_name": it["strategy_name"], "reason": it["reason"],
                  "shares": it["shares"], "amount": it["amount"]} for it in items],
                cash=remain if side == "buy" else None,
                extra_note=_premium_push_note(code, side, prem_status))
            status = wecom.push(f"交易信号 {code}", content)
            signal_state.mark_pushed([it["id"] for it in items],
                                     reason=f"推送状态 {status}")
            for it in items:
                it["push"] = status
                it["state"] = signal_state.state_of(it["id"])

    return {"generated": generated, "skipped": skipped,
            "watch": len(items), "cash": account.cash(),
            "premium": prem_status}