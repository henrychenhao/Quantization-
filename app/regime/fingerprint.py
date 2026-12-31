"""状态指纹与相似度匹配。

为什么不用「涨跌幅像不像」做匹配：涨跌是结果，不是原因。
这里比的是**原因层的状态**——成交、杠杆、承接盘、政策层级、外部冲击强度。
如果两个时点的这些条件相似，那么后续演化路径的参考价值才成立。

缺失值处理：任一维度为 None 即跳过，不插值、不用均值填。
匹配结果同时返回 coverage（有效权重占比），coverage 低于 0.4 时不给方向性结论。
"""
from typing import Iterable

# 维度定义：scale 是「多大差异算完全不像」，不是数据范围
DIMS: dict[str, dict] = {
    "turnover_yi":       {"label": "沪市成交额", "unit": "亿元", "scale": 8000.0, "weight": 1.2},
    "drawdown_from_high": {"label": "距区间高点回撤", "unit": "%", "scale": 20.0, "weight": 1.3},
    "rebound_from_low":  {"label": "距区间低点反弹", "unit": "%", "scale": 20.0, "weight": 1.3},
    "margin_pct":        {"label": "两融占流通市值", "unit": "%", "scale": 1.0, "weight": 1.5},
    "etf_flow_5d":       {"label": "宽基ETF 5日净流入", "unit": "亿元", "scale": 1500.0, "weight": 1.5},
    "valuation_pct":     {"label": "指数PE历史分位", "unit": "%", "scale": 100.0, "weight": 1.2},
    "policy_level":      {"label": "政策层级(0无/1部委/2国常会/3政治局)", "unit": "档", "scale": 3.0, "weight": 1.4},
    "external_shock":    {"label": "外部冲击强度(0-3)", "unit": "档", "scale": 3.0, "weight": 0.8},
    "limit_up":          {"label": "涨停家数", "unit": "家", "scale": 150.0, "weight": 0.6},
}


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def similarity(a: dict, b: dict) -> dict:
    """加权相似度。返回 score(0-1)、coverage(0-1)、逐维明细。"""
    total_w = 0.0
    hit_w = 0.0
    rows = []
    for key, spec in DIMS.items():
        va, vb = _num(a.get(key)), _num(b.get(key))
        if va is None or vb is None:
            rows.append({"dim": key, "label": spec["label"], "unit": spec["unit"],
                         "current": va, "event": vb, "sim": None,
                         "status": "missing"})
            continue
        d = min(1.0, abs(va - vb) / spec["scale"]) if spec["scale"] else 0.0
        s = 1.0 - d
        total_w += spec["weight"]
        hit_w += spec["weight"] * s
        rows.append({"dim": key, "label": spec["label"], "unit": spec["unit"],
                     "current": va, "event": vb, "sim": round(s, 4),
                     "status": "match" if s >= 0.7 else ("near" if s >= 0.4 else "differ")})
    score = (hit_w / total_w) if total_w else 0.0
    coverage = total_w / sum(s["weight"] for s in DIMS.values())
    return {"score": round(score, 4), "coverage": round(coverage, 4), "dims": rows}


def match(current: dict, events: Iterable[dict], top: int = 3,
          min_coverage: float = 0.35) -> dict:
    """把当前状态与事件库逐个比，返回最像的节点及差异说明。

    历史节点（2005-2024）的量化维度天然稀疏，若只按 score 排序，
    一个「仅有两维、但恰好完全吻合」的老节点会盖过数据完整的近期节点。
    因此 best 只在覆盖率达到 min_coverage 的候选里选；全都不够时再退回最高覆盖者，
    并如实给出「证据不足」。
    """
    out = []
    for ev in events:
        r = similarity(current, ev.get("fingerprint") or {})
        same = [x for x in r["dims"] if x["status"] in ("match", "near")]
        diffsel = [x for x in r["dims"] if x["status"] == "differ"]
        missing = [x for x in r["dims"] if x["status"] == "missing"]
        out.append({
            "event_key": ev["event_key"],
            "event_date": ev["event_date"],
            "event_type": ev["event_type"],
            "cycle_type": ev.get("cycle_type"),
            "data_grade": ev.get("data_grade") or "A",
            "label": ev["label"],
            "price": ev.get("price"),
            "close": ev.get("close"),
            "score": r["score"],
            "coverage": r["coverage"],
            "same": same,
            "differ": diffsel,
            "missing": missing,
            "aftermath": ev.get("aftermath") or {},
            "rules": ev.get("rules") or [],
        })
    out.sort(key=lambda x: (-x["score"], -x["coverage"]))
    eligible = [m for m in out if m["coverage"] >= min_coverage]
    best = (eligible or out or [None])[0]
    if best and best["coverage"] < 0.4:
        verdict = "证据不足"
        advice = ("可比维度覆盖率仅 %.0f%%，不足以支撑方向性结论；"
                  "请补录成交额 / 两融 / ETF 流向 / 政策层级后再看。" % (best["coverage"] * 100))
    elif best and best["score"] >= 0.75:
        verdict = "高度相似"
        advice = "当前状态与 %s 接近，可优先参考该节点的后续演化与应对规则。" % best["event_date"]
    elif best and best["score"] >= 0.55:
        verdict = "部分相似"
        advice = "方向偏 %s，但差异项已足以改变结论，需逐条核对 differ 列表。" % best["event_date"]
    else:
        verdict = "不相似"
        advice = "事件库中没有足够接近的节点，这次可能是新情形，应先记录再判断。"
    return {
        "verdict": verdict,
        "advice": advice,
        "best": best,
        "matches": out[:top],
        "covered_dims": sum(1 for v in current.values() if _num(v) is not None),
        "total_dims": len(DIMS),
    }


# ---------- 启发式位置打分（只用于提示，不作为决策依据） ----------

# 判据声明：(指纹维度, 描述, 判定函数)。维度为空则跳过该条，不计入分母。
TOP_RULES = [
    ("drawdown_from_high", "接近区间高点（回撤 <3%）", lambda v: v < 3),
    ("turnover_yi", "沪市成交额处天量区（>1.4 万亿）", lambda v: v > 14000),
    ("margin_pct", "两融占流通市值偏高（>2.6%）", lambda v: v > 2.6),
    ("etf_flow_5d", "宽基 ETF 净流出（<-500 亿/5日）", lambda v: v < -500),
    ("valuation_pct", "估值处高分位（>80%）", lambda v: v > 80),
    # 政策「利好兑现」属事件型判据，无法由数值指纹推断，故不入仪表（见节点 checklist）
    ("external_shock", "外部冲击开始显现（>=2）", lambda v: v >= 2),
]

BOTTOM_RULES = [
    ("drawdown_from_high", "已明显回撤（>12%）", lambda v: v > 12),
    ("turnover_yi", "沪市成交地量（<7000 亿）", lambda v: v < 7000),
    ("etf_flow_5d", "宽基 ETF 逆势净流入（>500 亿/5日）", lambda v: v > 500),
    ("policy_level", "政策层级升级（国常会及以上）", lambda v: v >= 2),
    ("external_shock", "外部冲击已极端（>=3）", lambda v: v >= 3),
    ("rebound_from_low", "自低点反弹仍小（<8%）", lambda v: v < 8),
    ("valuation_pct", "估值处低分位（<30%）", lambda v: v < 30),
]


def _score_rules(fp: dict, rules: list) -> dict:
    evaluated, hits = [], []
    for key, text, cond in rules:
        v = _num(fp.get(key))
        if v is None:
            continue
        evaluated.append(text)
        if cond(v):
            hits.append(text)
    if not evaluated:
        return {"score": None, "hits": [], "evaluated": 0, "unknown": len(rules)}
    return {"score": round(100 * len(hits) / len(evaluated)),
            "hits": hits, "evaluated": len(evaluated),
            "unknown": len(rules) - len(evaluated)}


def position_score(fp: dict) -> dict:
    """分别评估「顶部风险」与「底部机会」，0-100。

    这不是预测模型，是把事件库里提炼的判据做成仪表：
    分数高只说明「具备类似条件」，不说明「一定发生」。
    """
    return {
        "top_risk": _score_rules(fp, TOP_RULES),
        "bottom_opportunity": _score_rules(fp, BOTTOM_RULES),
    }


def parse_fp_args(pairs: list[str]) -> dict:
    """把 ['turnover_yi=6820','policy_level=2'] 解析成指纹 dict。"""
    fp = {}
    for p in pairs or []:
        if "=" not in p:
            raise ValueError(f"格式应为 key=value：{p}")
        k, v = p.split("=", 1)
        k, v = k.strip(), v.strip()
        if k not in DIMS:
            raise ValueError(f"未知维度 {k}，可选：{', '.join(DIMS)}")
        fp[k] = None if v.lower() in ("none", "null", "") else float(v)
    return fp
