"""市场节点事件库：把「何时 / 为何 / 后来怎么走 / 下次怎么认」沉淀成结构化记录。

设计原则（很重要，决定这个库有没有用）：
1. **只记已核实的事实**。拿不到精确值的维度一律留 None，不猜、不用约数凑数。
   匹配器会跳过 None 并显示覆盖率，宁可比得少，不可比得假。
2. **驱动因子分层**，而不是一锅粥。同一根阳线可能同时有事件、资金、估值三层原因，
   混在一起就无法回答「哪一层消失了，行情就结束了」。
3. **aftermath 用可核算口径**。写「后来跌了」没用，要写「自高点最大回撤 12.16%、
   用了 196 天才收回一半」，下次才能估算持有成本。
4. **rules 是可执行判据，不是感想**。「杠杆太拥挤」不可执行，
   「两融占流通市值 > 2.7% 且单行业融资净买入 > 200 亿」才可执行。
"""
import json

from app import db
from app.regime.history import HISTORY_EVENTS


# ---------- 内置节点（数据均为公开可溯源，时点见 source 字段） ----------

SEED_EVENTS: list[dict] = [
    {
        "event_key": "2026-05-14-top",
        "event_date": "2026-05-14",
        "event_type": "top",
        "index_code": "000001",
        "index_name": "上证指数",
        "price": 4258.86,
        "close": 4177.92,
        "label": "近11年新高当日回落：事件兑现 + 杠杆拥挤 + 承接盘缺失",
        "cycle_type": "结构性高点",
        "data_grade": "A",
        "drivers": [
            {"layer": "触发", "text": "中美领导人会晤当日正式落地，围绕该事件的数周上涨被一次性定价，"
                                      "「利好落地即利空」，高开成为获利盘兑现窗口"},
            {"layer": "筹码", "text": "两融余额 5/13 达 2.87 万亿、5 月末 2.91 万亿，连续创历史新高；"
                                      "TMT 合计融资净买入接近 1400 亿，电子单行业超 200 亿，杠杆高度集中"},
            {"layer": "估值", "text": "科创 PE 100 倍以上、部分科技股超 200 倍，而上证 PE(TTM) 17.75 倍；"
                                      "100 倍 PE 要求接近 100% 的业绩增长且同比环比双升，兑现难度极高"},
            {"layer": "承接", "text": "5 月股票型 ETF 净申购 -2997.69 亿（较 4 月流出扩大 461 亿）；"
                                      "产业资本净减持 449.74 亿；北向终结连续 9 日净流入"},
            {"layer": "外部", "text": "美伊冲突推布伦特原油 70→90 美元，市场开始定价 2026 年底美联储加息 1-3 次；"
                                      "日本收益率上行引发 carry trade 平仓"},
            {"layer": "技术", "text": "当日高开低走收「穿头破脚」放量中阴（两市成交 3.39 万亿），"
                                      "回补 5/11 缺口并被认定为衰竭缺口；4300+ 只个股下跌"},
            {"layer": "政策", "text": "5/7 三部门「10+8+3」组合拳，降准 0.5pct 于 5/15（见顶次日）落地——"
                                      "政策是托底而非助涨，对高位兑现没有对冲"},
        ],
        "fingerprint": {
            "turnover_yi": 14981.2,      # 5/14 沪市成交 1.498 万亿（两市合计 3.39 万亿，口径不同不混用）
            "limit_up": None,            # 76 家是「涨幅超 9.9%」口径，非涨停数，不混用
            "drawdown_from_high": 0.0,   # 当日即为区间最高
            "rebound_from_low": None,
            "margin_pct": 2.78,          # 5 月末两融占流通市值
            "etf_flow_5d": None,         # 仅有 5 月整月 -2997.69 亿，无 5 日口径
            "valuation_pct": None,       # 仅有「近三年中位数上方」的定性描述
            "policy_level": 1,           # 部委级发布会
            "external_shock": 2,
        },
        "checklist": [
            {"key": "event_landed", "text": "重大事件/政策利好当日正式落地", "hit": True},
            {"key": "margin_record", "text": "两融余额创历史新高且行业集中度高", "hit": True},
            {"key": "etf_outflow", "text": "股票型 ETF 月度净流出（承接盘消失）", "hit": True},
            {"key": "valuation_extreme", "text": "主线板块估值处于历史高分位（PE>100）", "hit": True},
            {"key": "exhaustion_gap", "text": "出现衰竭缺口 / 穿头破脚放量阴线", "hit": True},
            {"key": "northbound_stall", "text": "北向资金终止连续净流入", "hit": True},
            {"key": "policy_support", "text": "政策仍在宽松（托底不助涨）", "hit": True},
        ],
        "aftermath": {
            "t5_pct": -2.41,             # 5/21 收 4077.28 对 5/14 收 4177.92
            "min_after": 3741.0,         # 7 月最低
            "max_drawdown_pct": 12.16,   # 3741 / 4258.86 - 1
            "full_drawdown_pct": 18.87,  # 至 11/26 低点 3455.04
            "pattern": "8-10 月在 3880-3980 箱体震荡，4000 点整数关反复受阻，年末仍在消化该筹码区",
            "note": "调整性质为杠杆结构拥挤后的健康回调 + 估值消化，非牛市终结；"
                    "但创业板指自高点回撤约 45%，远大于上证",
        },
        "rules": [
            "重大事件落地当日若高开低走且放量，优先按「兑现」而非「启动」处理",
            "两融占流通市值 > 2.7% 且融资集中于单一行业时，任何预期外扰动都会引发连锁平仓",
            "股票型 ETF 月度净流出叠加产业资本净减持，说明承接盘在撤，指数上涨缺乏买方基础",
            "政策宽松落地时点晚于指数高点，不构成对冲——「政策底」不等于「市场顶不成立」",
        ],
        "notes": "4258.86 为近 11 年新高（非「两年最好点」），且是盘中价：当日收盘已回落至 4177.92（-1.52%）。",
        "source": "westock-data 行情 sh000001 2026-05-14；中国证券报 2026-05-12；"
                  "天风证券《A股七大资金主体面面观》2026-06-08；国金证券 2026-05-14 盘后点评",
    },
    {
        "event_key": "2026-11-26-bottom",
        "event_date": "2026-11-26",
        "event_type": "bottom",
        "index_code": "000001",
        "index_name": "上证指数",
        "price": 3455.04,
        "close": 3476.88,
        "label": "本轮低点：AI 交易退潮 + 内需偏弱，11/27 国常会定调确认政策底",
        "cycle_type": "政策底（待确认）",
        "data_grade": "A",
        "drivers": [
            {"layer": "外部", "text": "AI 交易退潮：英伟达管理层变动引发资本开支持续性质疑，"
                                      "费城半导体指数 11/24 单日 -7.88%，Anthropic 上市三日破发；"
                                      "11/25 KOSPI -6.16%（三星 -10%、SK 海力士 -11%）"},
            {"layer": "利率", "text": "美国 10 月 CPI 连续第三个月超预期，12 月加息 25BP 成为基准预期，"
                                      "并打开 50BP 及明年初继续加息的讨论空间，全球贴现率抬升压制高估值成长"},
            {"layer": "基本面", "text": "10 月社零同比仅 +0.4%，1-10 月固定资产投资同比 -8.1%"
                                        "（房地产开发投资 -21.6%），内需偏弱压制风险偏好"},
            {"layer": "资金", "text": "成交额连续多日不足 1.5 万亿，11/25 缩至 1.39 万亿；"
                                      "无持续主线，资金转向银行、煤炭等红利防御"},
            {"layer": "权重", "text": "宁德时代 11/25 跌逾 8%，市值 9644 亿跌破万亿，较 5 月初高点 -55%；"
                                      "创业板指自 6 月下旬高点累计跌幅一度超 50%"},
            {"layer": "反转", "text": "11/27 国常会盘中发布，首次在通稿写入「加力发挥国家队稳市作用」"
                                      "「优化中央汇金类平准基金功能」「资本市场事关经济发展大局」"},
        ],
        "fingerprint": {
            "turnover_yi": 6133.3,       # 11/26 成交 6133 亿（缩量至地量区）
            "limit_up": None,
            "drawdown_from_high": 18.87, # 距 4258.86 回撤
            "rebound_from_low": 0.0,     # 当日即为区间最低
            "margin_pct": None,
            "etf_flow_5d": None,         # 仅有 11/1-26 宽基 ETF 累计约 4091 亿
            "valuation_pct": None,       # 上证 PE 15.47，缺历史分位
            "policy_level": 2,           # 国常会级
            "external_shock": 3,
        },
        "checklist": [
            {"key": "volume_drought", "text": "成交额缩至地量（连续多日 <1.5 万亿）", "hit": True},
            {"key": "leader_breakdown", "text": "权重龙头破位（宁德跌破万亿）", "hit": True},
            {"key": "etf_inflow", "text": "宽基 ETF 逆势大额净流入（越跌越买）", "hit": True},
            {"key": "policy_upgrade", "text": "政策层级升级到国常会 / 政治局，且措辞出现新提法", "hit": True},
            {"key": "earnings_turn", "text": "盈利数据同步转好（工业利润 +16.0%）", "hit": True},
            {"key": "external_peak", "text": "外部冲击已达极端（费半 -7.88%、KOSPI -6.16%）", "hit": True},
            {"key": "breadth_extreme", "text": "市场广度极值（11/25 下跌 4926 只、跌停 44 只）", "hit": True},
        ],
        "aftermath": {
            "t1_pct": 3.73,              # 11/27 单日
            "t4_pct": 5.71,              # 12/02 收 3675.46 对 11/26 收 3476.88
            "rebound_from_low_pct": 6.38,  # 3675.46 / 3455.04 - 1
            "pattern": "11/27 放量 6824 亿至 2.02 万亿、涨停 417 家、封板率 89%，"
                       "双创创历史第三大单日涨幅；随后 12/01 缩量回踩、12/02 收复 3675",
            "note": "机构口径一致：政策底确认后的超跌反弹，市场底通常还需底部震荡整固；"
                    "截至 12/02 沪指 60 日仍 -7.65%、年初至今 -7.39%，未收复全部失地",
        },
        "rules": [
            "成交地量 + 权重龙头破位 + 广度极值三者同现，是底部区域的必要非充分条件",
            "政策层级从部委升到国常会、且出现「类平准基金」「国家队」等新提法时，"
            "政策底的置信度显著高于普通表态",
            "宽基 ETF 在下跌中连续净流入、且尾盘集中放量，是稳市资金的典型脚印，先于政策公开",
            "政策底 → 市场底通常不是同一天：政策底后多有震荡整固，不宜按「一把梭」处理",
        ],
        "notes": "低点为 11/26 盘中 3455.04；政策催化发生在次日 11/27 盘中，"
                 "故本节点按「底部区域」记录，event_date 取极值日。",
        "source": "westock-data 行情 sh000001 2026-11-26 / 2026-12-02；"
                  "国务院常务会议通稿 2026-11-27；国家统计局 2026-11-27；"
                  "第一财经 2026-11-25；华夏时报 2026-11-20 / 11-25",
    },
]


def _loads(v, default):
    if v in (None, ""):
        return default
    if isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return default


_ENSURED = False


def _ensure() -> None:
    """首次访问时确保节点表存在（CLI 直接跑时不一定走过 serve 的初始化）。"""
    global _ENSURED
    if not _ENSURED:
        db.init_db()
        _ENSURED = True


def _row_to_dict(r) -> dict:
    return {
        "id": r["id"],
        "event_key": r["event_key"],
        "event_date": r["event_date"],
        "event_type": r["event_type"],
        "index_code": r["index_code"],
        "index_name": r["index_name"],
        "price": r["price"],
        "close": r["close"],
        "label": r["label"],
        "cycle_type": (r["cycle_type"] if "cycle_type" in r.keys() else None),
        "data_grade": (r["data_grade"] if "data_grade" in r.keys() else "A"),
        "drivers": _loads(r["drivers"], []),
        "fingerprint": _loads(r["fingerprint"], {}),
        "checklist": _loads(r["checklist"], []),
        "aftermath": _loads(r["aftermath"], {}),
        "rules": _loads(r["rules"], []),
        "notes": r["notes"],
        "source": r["source"],
        "created_at": r["created_at"],
    }


def upsert_event(ev: dict) -> int:
    """按 event_key 幂等写入：已存在则更新内容，不产生重复节点。"""
    _ensure()
    key = ev.get("event_key")
    if not key:
        raise ValueError("event_key 不能为空")
    payload = (
        key, ev["event_date"], ev["event_type"],
        ev.get("index_code", "000001"), ev.get("index_name", "上证指数"),
        ev.get("price"), ev.get("close"), ev.get("label", ""),
        ev.get("cycle_type"), ev.get("data_grade", "A"),
        json.dumps(ev.get("drivers", []), ensure_ascii=False),
        json.dumps(ev.get("fingerprint", {}), ensure_ascii=False),
        json.dumps(ev.get("checklist", []), ensure_ascii=False),
        json.dumps(ev.get("aftermath", {}), ensure_ascii=False),
        json.dumps(ev.get("rules", []), ensure_ascii=False),
        ev.get("notes", ""), ev.get("source", ""),
    )
    with db.db() as conn:
        conn.execute(
            """INSERT INTO market_event
               (event_key,event_date,event_type,index_code,index_name,price,close,label,
                cycle_type,data_grade,drivers,fingerprint,checklist,aftermath,rules,notes,source)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(event_key) DO UPDATE SET
                 event_date=excluded.event_date, event_type=excluded.event_type,
                 index_code=excluded.index_code, index_name=excluded.index_name,
                 price=excluded.price, close=excluded.close, label=excluded.label,
                 cycle_type=excluded.cycle_type, data_grade=excluded.data_grade,
                 drivers=excluded.drivers, fingerprint=excluded.fingerprint,
                 checklist=excluded.checklist, aftermath=excluded.aftermath,
                 rules=excluded.rules, notes=excluded.notes, source=excluded.source""",
            payload,
        )
        row = conn.execute("SELECT id FROM market_event WHERE event_key=?", (key,)).fetchone()
        return int(row["id"])


def seed() -> int:
    """写入/刷新内置节点（含 2005-2024 历史顶底），返回节点总数（幂等）。"""
    _ensure()
    for ev in list(SEED_EVENTS) + list(HISTORY_EVENTS):
        upsert_event(ev)
    return len(list_events())


def list_events(event_type: str | None = None) -> list[dict]:
    _ensure()
    with db.db() as conn:
        if event_type:
            rows = conn.execute(
                "SELECT * FROM market_event WHERE event_type=? ORDER BY event_date",
                (event_type,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM market_event ORDER BY event_date").fetchall()
    return [_row_to_dict(r) for r in rows]


def get_event(key_or_id) -> dict | None:
    _ensure()
    with db.db() as conn:
        if isinstance(key_or_id, int) or str(key_or_id).isdigit():
            r = conn.execute("SELECT * FROM market_event WHERE id=?",
                             (int(key_or_id),)).fetchone()
            if r is None:
                r = conn.execute("SELECT * FROM market_event WHERE event_key=?",
                                 (str(key_or_id),)).fetchone()
        else:
            r = conn.execute("SELECT * FROM market_event WHERE event_key=?",
                             (str(key_or_id),)).fetchone()
    return _row_to_dict(r) if r else None


def delete_event(key_or_id) -> int:
    _ensure()
    with db.db() as conn:
        cur = conn.execute("DELETE FROM market_event WHERE event_key=? OR id=?",
                           (str(key_or_id), int(key_or_id) if str(key_or_id).isdigit() else -1))
        return cur.rowcount


# ---------- 每日观测 ----------

def save_observation(obs_date: str, close: float, change_pct: float | None,
                     turnover_yi: float | None, fingerprint: dict,
                     note: str = "", index_code: str = "000001") -> None:
    _ensure()
    with db.db() as conn:
        conn.execute(
            """INSERT INTO regime_observation
               (obs_date,index_code,close,change_pct,turnover_yi,fingerprint,note)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(obs_date) DO UPDATE SET
                 close=excluded.close, change_pct=excluded.change_pct,
                 turnover_yi=excluded.turnover_yi, fingerprint=excluded.fingerprint,
                 note=excluded.note""",
            (obs_date, index_code, close, change_pct, turnover_yi,
             json.dumps(fingerprint, ensure_ascii=False), note))


def list_observations(limit: int = 30) -> list[dict]:
    _ensure()
    with db.db() as conn:
        rows = conn.execute(
            "SELECT * FROM regime_observation ORDER BY obs_date DESC LIMIT ?",
            (limit,)).fetchall()
    return [{
        "obs_date": r["obs_date"],
        "index_code": r["index_code"],
        "close": r["close"],
        "change_pct": r["change_pct"],
        "turnover_yi": r["turnover_yi"],
        "fingerprint": _loads(r["fingerprint"], {}),
        "note": r["note"],
    } for r in rows]


def latest_observation() -> dict | None:
    obs = list_observations(1)
    return obs[0] if obs else None
