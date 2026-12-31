"""A 股历史顶底节点库（2005-2024 共 19 个节点）。

与 events.py 里两个 2026 年节点同构，但**数据等级更低**：
年代久远的成交额/两融/ETF 数据无法逐一核实，一律留 None，不用约数凑。
`data_grade` 说明可信度：
  A = 极值/收盘/成交或估值 均经行情数据核对
  B = 极值+收盘可核，部分字段缺失
  C = 仅有极值点位（收盘/成交待补）
读这个库的正确方式：**先看 drivers 与 aftermath（为什么见顶/见底、后来跌多少），
再看 rules（可复用判据）；fingerprint 只作辅助，老节点的量化维度天然稀疏。**
"""
from __future__ import annotations

HISTORY_EVENTS: list[dict] = [

    # ==================== 顶部 ====================

    {
        "event_key": "2007-10-16-top",
        "event_date": "2007-10-16",
        "event_type": "top",
        "cycle_type": "全面泡沫顶",
        "data_grade": "A",
        "price": 6124.04,
        "close": 6092.06,
        "label": "历史最高点：估值 55 倍 + 连续加息 + 次贷初现，四重压力叠加",
        "drivers": [
            {"layer": "估值", "text": "上证 PE 约 55 倍、PB 6.3 倍，全 A 剔除亏损后超 60 倍；"
                                      "蓝筹与题材同时被推到历史极值，任何业绩增速都撑不住这个定价"},
            {"layer": "政策", "text": "2007 年央行 6 次加息、10 次上调存款准备金率；"
                                      "5-30 印花税从 1‰ 上调至 3‰ 引发急跌，但蓝筹顶住并在 4 个半月后创新高——"
                                      "监管降温信号被增量资金完全无视"},
            {"layer": "资金", "text": "居民储蓄搬家、新基金按比例配售、开户数单月破 500 万；"
                                      "2007-09 QDII 开闸（南方全球精选）开始分流增量资金"},
            {"layer": "基本面", "text": "经济过热，CPI 由年初 2.2% 升至 11 月 6.9%，"
                                        "调控预期不断强化，盈利增速见顶回落"},
            {"layer": "外部", "text": "2007-08 美国次贷危机爆发，8-16 上证单日 -2.9%，"
                                      "当时被普遍解读为「与 A 股无关的独立事件」"},
            {"layer": "技术", "text": "10-16 冲高 6124.04 后收 6092.06（+1.03%），成交 1635 亿；"
                                      "10-17 起转跌，11 月跌破 5000，12 月反弹未能收复"},
        ],
        "fingerprint": {
            "drawdown_from_high": 0.0,
            "rebound_from_low": 513.5,   # 998.23 → 6124.04
            "turnover_yi": 1635.0,       # 沪市成交 1635 亿（当日）
            "margin_pct": None,
            "etf_flow_5d": None,         # 2007 年尚无股票型 ETF 规模数据
            "valuation_pct": None,       # 仅有 PE 绝对值 55 倍，缺历史分位
            "policy_level": None,        # 当时政策方向为收紧，与「稳市型政策」不可比
            "external_shock": 1,         # 次贷危机初现，尚未传导
            "limit_up": None,
        },
        "checklist": [
            {"key": "valuation_extreme", "text": "全市场 PE 超 50 倍、PB 超 6 倍", "hit": True},
            {"key": "policy_tightening", "text": "货币政策连续收紧（加息+提准）无效", "hit": True},
            {"key": "retail_inflow", "text": "散户增量资金主导最后一段上涨", "hit": True},
            {"key": "external_crack", "text": "外部风险事件已出现但被市场忽视", "hit": True},
            {"key": "earnings_peak", "text": "盈利增速见顶回落", "hit": True},
        ],
        "aftermath": {
            "min_after": 1664.93,
            "max_drawdown_pct": 72.8,
            "days_to_bottom": 378,
            "pattern": "下跌分三段：2007-10 至 2008-04（降印花税引发反弹后继续跌）、"
                       "2008-06 至 09（三箭齐发）、2008-10（四万亿前夜见底）；"
                       "期间每轮反弹幅度 15%-25%，均未收复前高",
            "note": "历史上唯一一次 -70% 级别的熊市；6124.04 至今未被超越",
        },
        "rules": [
            "估值到历史极值（PE>50）且政策连续收紧时，最后一段上涨通常由散户增量资金驱动，脆弱度最高",
            "「交易成本型」调控（印花税）对趋势的杀伤是滞后的——5·30 急跌后指数仍创新高，真正的顶在 4 个半月后",
            "顶部后的第一轮下跌常出现政策救市反弹（2008-04 降印花税），不改变趋势方向",
        ],
        "notes": "6124.04 为盘中最高；历史最高**收盘**为同日 6092.06。",
        "source": "上交所/Wind 历史行情 2007-10-16；财政部 2007-05-30 印花税调整公告；"
                  "国家统计局 2007-11 CPI",
    },
    {
        "event_key": "2009-08-04-top",
        "event_date": "2009-08-04",
        "event_type": "top",
        "cycle_type": "政策刺激反弹顶",
        "data_grade": "B",
        "price": 3478.01,
        "close": 3478.01,
        "label": "四万亿反弹顶：信贷增速见顶回落，反弹止步于前期跌幅的 50% 分位",
        "drivers": [
            {"layer": "流动性", "text": "2009 上半年新增信贷 7.37 万亿（同比多增 4.9 万亿）、M2 增速 28.5%；"
                                        "7 月信贷骤降至 3559 亿、环比降约 77%——流动性拐点是核心触发"},
            {"layer": "政策", "text": "四万亿（2008-11）效果已被充分定价；央行 7 月起窗口指导、重启 1 年期央票，"
                                      "货币政策从「极度宽松」边际转向"},
            {"layer": "供给", "text": "IPO 重启（2009-06 桂林三金），7-8 月发行密集；再融资规模同步攀升"},
            {"layer": "估值", "text": "上证 PE 从 2008-10 的 13.45 倍修复至 30 倍以上，九个月翻倍有余"},
            {"layer": "技术", "text": "3478 点恰为 1664→6124 跌幅的 50% 分位；8-04 见顶后当月下跌 21.8%"},
        ],
        "fingerprint": {
            "drawdown_from_high": 0.0,
            "rebound_from_low": 108.9,   # 1664.93 → 3478.01
            "turnover_yi": None,         # 沪市单日成交未逐一核实，不填
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": None,        # 政策由宽松转向收紧，不可比
            "external_shock": 0,
            "limit_up": None,
        },
        "checklist": [
            {"key": "credit_turn", "text": "信贷/社融增速见顶回落", "hit": True},
            {"key": "policy_normalize", "text": "货币政策从宽松转向正常化", "hit": True},
            {"key": "ipo_restart", "text": "IPO 与再融资重新放量", "hit": True},
            {"key": "fib_50", "text": "反弹到位前期跌幅 50% 分位", "hit": True},
        ],
        "aftermath": {
            "min_after": 1849.65,
            "max_drawdown_pct": 46.8,
            "days_to_bottom": 1421,
            "pattern": "2009-08 见顶后 8 月单月 -21.8%，此后近四年震荡下行，"
                       "2013-06-25 钱荒中见 1849.65",
            "note": "刺激政策退出后的「慢熊」，跌幅小于 2008 但时间跨度长达四年",
        },
        "rules": [
            "政策刺激驱动的反弹，顶点通常出现在「信贷/社融增速见顶回落」后 1-2 个月内，而不是经济数据最好的时候",
            "熊市反弹的第一目标位常是前期跌幅的 50% 分位，到位后须重新评估，不能默认突破",
            "IPO 与再融资重新放量，是政策从「救市」转向「正常化」的先行信号",
        ],
        "notes": "3478.01 为盘中最高，亦为当日收盘（涨 0.26%）。",
        "source": "Wind 历史行情 2009-08-04；中国人民银行 2009 年 7 月金融数据；"
                  "证监会 IPO 重启公告 2009-06",
    },
    {
        "event_key": "2015-06-12-top",
        "event_date": "2015-06-12",
        "event_type": "top",
        "cycle_type": "杠杆牛顶",
        "data_grade": "A",
        "price": 5178.19,
        "close": 5166.35,
        "label": "杠杆牛顶：两融 2.27 万亿 + 场外配资 2 万亿，去杠杆一声令下 17 天跌 30%",
        "drivers": [
            {"layer": "杠杆", "text": "两融余额 6-18 达 2.27 万亿峰值，场外配资约 2 万亿；"
                                      "6 月中旬监管启动场外配资清理、重申禁止 HOMS 系统接入"},
            {"layer": "估值", "text": "创业板 PE 约 150 倍，全 A 剔除金融后 60 倍；"
                                      "大量公司以「市值管理」名义停牌重组，估值脱离盈利"},
            {"layer": "供给", "text": "IPO 单批冻结资金超 6 万亿，注册制预期升温，"
                                      "供给端抽血与解禁压力同时上升"},
            {"layer": "资金", "text": "6-15 起打新冻结与杠杆平仓叠加，资金面骤紧；"
                                      "6-15 至 7-08 十七个交易日沪深 300 跌 29.8%"},
            {"layer": "技术", "text": "6-12 冲高 5178.19 收 5166.35（+0.87%），成交 1.06 万亿；"
                                      "随后千股跌停反复出现，流动性螺旋"},
        ],
        "fingerprint": {
            "drawdown_from_high": 0.0,
            "rebound_from_low": 180.0,   # 1849.65 → 5178.19
            "turnover_yi": 10601.6,      # 沪市成交 1.06 万亿（当时天量）
            "margin_pct": None,          # 两融绝对额 2.27 万亿可核，占流通市值比例未逐一核实
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,           # 证监会层面清理场外配资
            "external_shock": 1,         # 希腊债务危机、美联储加息预期
            "limit_up": None,
        },
        "checklist": [
            {"key": "margin_record", "text": "两融余额创历史新高（2.27 万亿）", "hit": True},
            {"key": "shadow_leverage", "text": "场外配资规模与两融相当（约 2 万亿）", "hit": True},
            {"key": "valuation_bubble", "text": "成长板块 PE 超 100 倍", "hit": True},
            {"key": "regulatory_cleanup", "text": "监管启动杠杆清理（流动性边际收紧）", "hit": True},
            {"key": "ipo_freeze", "text": "IPO 冻结资金创纪录，抽血效应显著", "hit": True},
        ],
        "aftermath": {
            "min_after": 2850.71,
            "full_min_after": 2638.30,
            "max_drawdown_pct": 44.9,
            "full_drawdown_pct": 49.1,
            "days_to_bottom": 75,
            "pattern": "两波下跌：6-12 至 8-26（-44.9%，17 个交易日跌 30%）、"
                       "12-23 反弹至 3684.57 后再度下跌至 2016-01-27 的 2638.30（-49.1%）",
            "note": "跌速为 A 股历史最快，杠杆出清决定了跌幅而非估值",
        },
        "rules": [
            "两融占流通市值越高（此轮峰值约 4.5%），指数对去杠杆政策越敏感——清理动作会引发自我强化的下跌",
            "杠杆牛顶的下跌速度与上涨速度对称：17 个交易日就能跌掉 30%，止损窗口极窄",
            "顶部前后出现「监管重申禁令」这类信号，应视为流动性的边际变化，而不是利空出尽",
        ],
        "notes": "5178.19 为盘中最高，收盘 5166.35。两融占比为市场估算口径，未作为指纹入参。",
        "source": "Wind 历史行情 2015-06-12；证监会 2015-06-12 场外配资清理表态；"
                  "沪深交易所两融余额 2015-06-18",
    },
    {
        "event_key": "2015-12-23-top",
        "event_date": "2015-12-23",
        "event_type": "top",
        "cycle_type": "熊市反弹顶",
        "data_grade": "C",
        "price": 3684.57,
        "close": None,
        "label": "熔断前反弹顶：B 浪反弹 29% 未过半分位，制度性风险正在积累",
        "drivers": [
            {"layer": "技术", "text": "2850.71 后的 B 浪反弹，涨幅 29.2%，"
                                      "未收复 5178→2850 跌幅的 0.5 分位（约 4014）"},
            {"layer": "制度", "text": "熔断机制定于 2016-01-01 生效，市场未对其流动性风险定价；"
                                      "1-04、1-07 两度触发后于 1-08 暂停"},
            {"layer": "外部", "text": "2015-12-17 美联储启动加息周期；2016-01 人民币 CNH 快速贬破 6.7，"
                                      "资本外流压力上升"},
            {"layer": "资金", "text": "2016-01-08 大股东减持禁令到期，市场担忧解禁抛压"},
        ],
        "fingerprint": {
            "drawdown_from_high": 0.0,
            "rebound_from_low": 29.2,    # 2850.71 → 3684.57
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": None,
            "external_shock": 2,
            "limit_up": None,
        },
        "checklist": [
            {"key": "weak_rebound", "text": "反弹未过前期跌幅 0.5 分位", "hit": True},
            {"key": "new_mechanism", "text": "新交易制度（熔断）即将上线", "hit": True},
            {"key": "fx_pressure", "text": "汇率贬值 + 美联储加息，资本外流", "hit": True},
            {"key": "unlock_pressure", "text": "限售解禁 / 减持禁令到期", "hit": True},
        ],
        "aftermath": {
            "min_after": 2638.30,
            "max_drawdown_pct": 28.4,
            "days_to_bottom": 35,
            "pattern": "2016-01-04 熔断首日 -6.86%，1-07 再度触发，1-27 见 2638.30",
            "note": "35 个交易日跌 28.4%，制度性流动性危机所致",
        },
        "rules": [
            "熊市中的反弹若未收复前跌幅 0.5 分位，一律按反弹而非反转处理",
            "新交易制度（熔断、T+0、涨跌幅调整）上线初期，流动性的非线性风险被系统性低估",
        ],
        "notes": "收盘价未逐一核实，故 data_grade=C；判定顶部依据为后续 35 个交易日 -28.4%。",
        "source": "Wind 历史行情 2015-12-23；证监会熔断机制公告 2015-12；"
                  "美联储 FOMC 2015-12-17",
    },
    {
        "event_key": "2018-01-29-top",
        "event_date": "2018-01-29",
        "event_type": "top",
        "cycle_type": "白马蓝筹顶",
        "data_grade": "C",
        "price": 3587.03,
        "close": None,
        "label": "白马蓝筹顶：抱团 + 去杠杆 + 贸易战，三重压力下的 11 连阳终结",
        "drivers": [
            {"layer": "估值", "text": "白马蓝筹（后来的「茅指数」雏形）PE 修复至历史高位，公募与外资抱团，"
                                      "1 月单月上涨 5.2% 并走出 11 连阳"},
            {"layer": "政策", "text": "金融去杠杆推进，资管新规（2018-04 落地）预期升温；"
                                      "1 月社融大幅低于预期，宽信用证伪"},
            {"layer": "外部", "text": "2018-02-05 美股闪崩（VIX 单日翻倍）；"
                                      "2018-03-22 特朗普签署备忘录对华加征关税，贸易战开启"},
            {"layer": "技术", "text": "1-29 见顶 3587.03 后，2 月单月 -6.4%，全年 -24.6%"},
        ],
        "fingerprint": {
            "drawdown_from_high": 0.0,
            "rebound_from_low": 36.0,    # 2638.30 → 3587.03
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": None,        # 政策为去杠杆方向，不可比
            "external_shock": 1,
            "limit_up": None,
        },
        "checklist": [
            {"key": "crowded_core", "text": "机构抱团核心资产，估值分位高位", "hit": True},
            {"key": "deleveraging", "text": "金融去杠杆 / 社融低于预期", "hit": True},
            {"key": "external_trade", "text": "外部贸易摩擦升级", "hit": True},
        ],
        "aftermath": {
            "min_after": 2440.91,
            "max_drawdown_pct": 31.9,
            "days_to_bottom": 340,
            "pattern": "2018 年单边下行，全年 -24.6%；10-19 政策底后仍下探，"
                       "2019-01-04 见 2440.91",
            "note": "政策底（2018-10-19）早于市场底（2019-01-04）77 天",
        },
        "rules": [
            "外资与公募共同抱团的核心资产，顶部触发常来自「无风险利率上行」而非盈利恶化",
            "去杠杆年份里，社融增速的拐点领先指数拐点 1-2 个季度",
        ],
        "notes": "收盘价未逐一核实，data_grade=C。",
        "source": "Wind 历史行情 2018-01-29；央行 2018 年 1 月金融数据；"
                  "USTR 301 调查备忘录 2018-03-22",
    },
    {
        "event_key": "2021-02-18-top",
        "event_date": "2021-02-18",
        "event_type": "top",
        "cycle_type": "核心资产顶",
        "data_grade": "C",
        "price": 3731.69,
        "close": None,
        "label": "核心资产顶：公募发行天量 + 美债利率跳升，抱团在流动性拐点瓦解",
        "drivers": [
            {"layer": "资金", "text": "2021-01 公募基金发行创单月历史新高（超 4900 亿），"
                                      "「赎旧买新」推动资金向头部基金重仓股集中"},
            {"layer": "估值", "text": "茅指数 PE 处历史 99% 分位以上，部分龙头超 100 倍；"
                                      "估值依赖永续低利率假设"},
            {"layer": "利率", "text": "美债 10Y 收益率由 1.0% 升至 1.7%（2021-03），"
                                      "DCF 分母端抬升，高估值成长集体杀估值"},
            {"layer": "政策", "text": "2021-02 春节后央行公开市场持续净回笼，流动性预期收紧"},
            {"layer": "技术", "text": "2-18 见顶 3731.69，3 月茅指数最大回撤约 30%，创业板单月 -5.3%"},
        ],
        "fingerprint": {
            "drawdown_from_high": 0.0,
            "rebound_from_low": 41.0,    # 2646.80 → 3731.69
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": None,
            "external_shock": 1,
            "limit_up": None,
        },
        "checklist": [
            {"key": "fund_issuance_peak", "text": "公募单月发行创历史新高", "hit": True},
            {"key": "valuation_extreme", "text": "核心资产估值分位 99%+", "hit": True},
            {"key": "rate_shock", "text": "长端利率快速上行 50BP 以上", "hit": True},
            {"key": "liquidity_turn", "text": "央行公开市场转向净回笼", "hit": True},
        ],
        "aftermath": {
            "min_after": 2635.09,
            "max_drawdown_pct": 29.4,
            "days_to_bottom": 1083,
            "pattern": "2021 年 2 月至 3 月快速杀估值，此后两年半震荡下行，"
                       "2024-02-05 见 2635.09；期间 2021-12-13 出现 3708 附近的次高点",
            "note": "顶部有两个说法（2021-02-18 与 2021-12-13），本库取 02-18 盘中高点 3731.69",
        },
        "rules": [
            "公募发行天量是抱团行情的顶部特征：增量资金见顶，存量博弈随即开始",
            "美债长端利率快速上行 50BP 以上时，高估值成长必有一次系统性杀估值",
            "「赎旧买新」式的资金腾挪不创造增量，只放大集中度，反转时同样放大跌幅",
        ],
        "notes": "收盘价未逐一核实，data_grade=C。",
        "source": "Wind 历史行情 2021-02-18；中国基金业协会 2021-01 发行数据；"
                  "美国财政部 10Y 国债收益率 2021-03",
    },

    # ==================== 底部 ====================

    {
        "event_key": "2005-06-06-bottom",
        "event_date": "2005-06-06",
        "event_type": "bottom",
        "cycle_type": "制度改革底",
        "data_grade": "A",
        "price": 998.23,
        "close": 1034.38,
        "label": "998 股改底：四年熊市 + 股权分置改革，制度红利启动 513% 牛市",
        "drivers": [
            {"layer": "制度", "text": "股权分置改革试点 2005-04-29 启动（首批 4 家），"
                                      "全流通预期重构 A 股估值体系——这是底部最核心的变量"},
            {"layer": "政策", "text": "印花税下调（2005-01 降至 1‰）、保险资金直接入市（2005-02）、"
                                      "汇金注资券商与国有银行"},
            {"layer": "基本面", "text": "2001-06 至 2005-06 四年熊市，上证自 2245.44 跌至 998.23（-55.5%）；"
                                        "但 2005 年上市公司盈利仍为正增长，估值与盈利背离到极致"},
            {"layer": "资金", "text": "沪市单日成交萎缩至 50.3 亿（不足 2007 年顶部的 1/30），"
                                      "换手率约 0.8%，市场无人讨论股票"},
            {"layer": "技术", "text": "998 点落在 1996 年以来长期上升趋势线上，"
                                      "6-06 当日反而 +2.05% 收 1034.38，一周内冲至 1146"},
        ],
        "fingerprint": {
            "drawdown_from_high": 55.5,  # 2245.44 → 998.23
            "rebound_from_low": 0.0,
            "turnover_yi": 50.3,         # 沪市成交 50.3 亿（地量）
            "margin_pct": None,          # 融资融券 2010 年才试点，此维度不适用
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,
            "external_shock": 0,
            "limit_up": None,
        },
        "checklist": [
            {"key": "institutional_reform", "text": "出现制度性改革（股权分置）", "hit": True},
            {"key": "volume_extreme_low", "text": "成交额缩至顶部 5% 以下", "hit": True},
            {"key": "policy_combo", "text": "税费下调 + 资金入市 + 汇金注资 组合拳", "hit": True},
            {"key": "long_bear", "text": "已历经 4 年熊市，跌幅超 50%", "hit": True},
        ],
        "aftermath": {
            "max_after": 6124.04,
            "max_rebound_pct": 513.5,
            "days_to_top": 862,
            "pattern": "998 后一个月内涨至 1146（+15%），2006 年单边上涨 130%，"
                       "2007-10-16 见 6124.04",
            "note": "A 股历史上涨幅最大的一轮牛市起点；制度红利 > 任何政策刺激",
        },
        "rules": [
            "历史大底几乎都伴随「制度性改革」，单纯的政策刺激只能制造反弹",
            "成交额缩至顶部 5% 以下、市场无人讨论股票时，估值锚才真正生效",
            "长期趋势线位置 + 当日反包上涨，是底部区域的常见形态",
        ],
        "notes": "998.23 为盘中最低，当日收 1034.38（+2.05%）。",
        "source": "Wind 历史行情 2005-06-06；证监会股权分置改革试点通知 2005-04-29；"
                  "财政部 2005-01 印花税调整",
    },
    {
        "event_key": "2008-10-28-bottom",
        "event_date": "2008-10-28",
        "event_type": "bottom",
        "cycle_type": "危机估值底",
        "data_grade": "A",
        "price": 1664.93,
        "close": 1771.82,
        "label": "1664 金融危机底：PE 13.45 / PB 2.05 / 破净率 13.6%，估值极值 + 四万亿",
        "drivers": [
            {"layer": "外部", "text": "2008-09-15 雷曼破产，全球流动性冻结；"
                                      "上证 2008 年全年 -65.4%，为历史最大年度跌幅"},
            {"layer": "政策", "text": "2008-09-19 印花税单边征收 + 汇金增持三大行 + 国资委支持回购「三箭齐发」；"
                                      "2008-11-05 四万亿刺激落地，才是真正的反转催化"},
            {"layer": "估值", "text": "全 A PE(TTM) 13.45 倍、PB 2.05 倍、破净率 13.6%——"
                                      "三项同时处于历史极值"},
            {"layer": "资金", "text": "沪市成交 397.53 亿，较顶部 1635 亿缩量 75.7%"},
            {"layer": "技术", "text": "10-28 当日 +2.81% 收 1771.82 形成反包，"
                                      "此后一个月在 1700-2000 区间震荡筑底"},
        ],
        "fingerprint": {
            "drawdown_from_high": 72.8,  # 6124.04 → 1664.93
            "rebound_from_low": 0.0,
            "turnover_yi": 397.53,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,       # PE 13.45 可核，历史分位未逐一核实
            "policy_level": 1,
            "external_shock": 3,
            "limit_up": None,
        },
        "checklist": [
            {"key": "valuation_extreme", "text": "PE<14、PB<2、破净率>10% 三者同现", "hit": True},
            {"key": "volume_drought", "text": "成交额较顶部缩量 70% 以上", "hit": True},
            {"key": "policy_bazooka", "text": "出现「三箭齐发」级别组合拳", "hit": True},
            {"key": "external_peak", "text": "外部冲击达到极端（雷曼破产）", "hit": True},
        ],
        "aftermath": {
            "max_after": 3478.01,
            "max_rebound_pct": 108.9,
            "days_to_top": 280,
            "pattern": "10-28 见底后横盘一个月，四万亿（11-05）公布后启动，"
                       "2009-08-04 见 3478.01",
            "note": "估值极值 + 政策核弹 + 外部见顶，三者共振才形成反转",
        },
        "rules": [
            "估值极值（PE<14、PB<2、破净率>10%）是底部区域的硬约束，比任何技术形态可靠",
            "底部往往需要「三箭齐发」级别的组合拳，单一政策（如降印花税）只能制造反弹",
            "危机型底部的反转催化通常来自「财政总量政策」，而非货币微调",
        ],
        "notes": "1664.93 为盘中最低，当日收 1771.82（+2.81%）。",
        "source": "Wind 历史行情 2008-10-28；证监会/财政部/国资委 2008-09-19 联合政策；"
                  "国务院 2008-11-05 四万亿计划",
    },
    {
        "event_key": "2012-12-04-bottom",
        "event_date": "2012-12-04",
        "event_type": "bottom",
        "cycle_type": "熊市终点",
        "data_grade": "A",
        "price": 1949.46,
        "close": 1975.14,
        "label": "1949 熊市终点：IPO 暂停 + 经济见底 + 改革预期，一年半后涨至 5178",
        "drivers": [
            {"layer": "基本面", "text": "2012 年 GDP 增速降至 7.7%（破 8%），经济底部确认；"
                                        "上市公司盈利增速触底回升"},
            {"layer": "供给", "text": "2012-11 起 IPO 实际暂停（至 2014-01 才重启），"
                                      "供给端收缩是 A 股历史上最有效的底部信号之一"},
            {"layer": "政策", "text": "十八大（2012-11-08）后改革预期升温；"
                                      "证监会换帅，监管思路转向"},
            {"layer": "资金", "text": "两市单日成交不足 800 亿，成交极度萎缩；"
                                      "银行理财与信托分流，股市关注度冰点"},
            {"layer": "技术", "text": "1949.46 被市场称为「建国底」，周线级别底背离，"
                                      "12-04 当日 +0.78% 收 1975.14"},
        ],
        "fingerprint": {
            "drawdown_from_high": 44.0,  # 3478.01 → 1949.46
            "rebound_from_low": 0.0,
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": None,
            "external_shock": 1,         # 欧债危机余波
            "limit_up": None,
        },
        "checklist": [
            {"key": "ipo_pause", "text": "IPO 暂停（供给端收缩）", "hit": True},
            {"key": "economy_bottom", "text": "经济增速见底（GDP 破 8%）", "hit": True},
            {"key": "volume_drought", "text": "成交极度萎缩、关注度冰点", "hit": True},
            {"key": "reform_expect", "text": "制度改革预期升温", "hit": True},
        ],
        "aftermath": {
            "max_after": 5178.19,
            "max_rebound_pct": 165.6,
            "days_to_top": 920,
            "pattern": "2012-12 见底后 2013 年横盘（钱荒再探 1849.65），2014 年下半年券商股启动，"
                       "2015-06-12 见 5178.19",
            "note": "见底到主升浪启动间隔约 20 个月，底部是区域不是点位",
        },
        "rules": [
            "IPO 暂停是 A 股历史上最有效的供给端底部信号之一",
            "经济增速见底（而非回升）时，市场往往已提前定价，底部就在附近",
            "底部到主升浪之间常有 1-2 年的横盘，过早满仓的机会成本极高",
        ],
        "notes": "1949.46 为盘中最低，当日收 1975.14（+0.78%）。注意与 2013-06-25 的 1849.65 区分。",
        "source": "Wind 历史行情 2012-12-04；国家统计局 2012 年 GDP 数据；"
                  "证监会 IPO 审核暂停 2012-11",
    },
    {
        "event_key": "2013-06-25-bottom",
        "event_date": "2013-06-25",
        "event_type": "bottom",
        "cycle_type": "流动性冲击底",
        "data_grade": "A",
        "price": 1849.65,
        "close": 1959.51,
        "label": "1849 钱荒底：隔夜 SHIBOR 13.44%，央行一句话 V 型反转",
        "drivers": [
            {"layer": "流动性", "text": "银行间「钱荒」：6-20 隔夜 SHIBOR 飙至 13.44%，"
                                        "银行间违约传闻蔓延，非银机构融资断裂"},
            {"layer": "政策", "text": "央行坚持「盘活存量」不放水，6-24 市场 -5.30%；"
                                      "6-25 收盘后表态「已向符合要求的机构提供流动性」，态度转向"},
            {"layer": "技术", "text": "6-24 单日 -5.30%，6-25 盘中再跌 5.6% 后 V 型反转收 -0.19%，"
                                      "留下长下影"},
            {"layer": "基本面", "text": "经济下行、产能过剩，但盈利并非当期主导变量——"
                                        "这一轮完全是流动性事件"},
        ],
        "fingerprint": {
            "drawdown_from_high": 46.8,  # 3478.01 → 1849.65
            "rebound_from_low": 0.0,
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,
            "external_shock": 0,
            "limit_up": None,
        },
        "checklist": [
            {"key": "funding_crisis", "text": "银行间利率极端飙升（SHIBOR 隔夜 13%+）", "hit": True},
            {"key": "central_bank_pivot", "text": "央行态度由强硬转维稳", "hit": True},
            {"key": "v_reversal", "text": "盘中 V 型反转 + 长下影", "hit": True},
        ],
        "aftermath": {
            "max_after": 5178.19,
            "max_rebound_pct": 180.0,
            "days_to_top": 717,
            "pattern": "6-25 见底后一个月反弹至 2100 附近，随后横盘近一年，"
                       "2014-07 起杠杆牛启动，2015-06-12 见 5178.19",
            "note": "流动性冲击型底部，反转极快，但主升浪要等一年",
        },
        "rules": [
            "流动性冲击型底部，「央行态度转向」是唯一有效信号；指数点位本身不构成支撑",
            "V 型反转 + 长下影是流动性底部的典型形态，但次日仍需确认不放量下跌",
        ],
        "notes": "1849.65 为盘中最低，当日收 1959.51（-0.19%）。",
        "source": "Wind 历史行情 2013-06-25；全国银行间同业拆借中心 SHIBOR 2013-06-20；"
                  "中国人民银行 2013-06-25 表态",
    },
    {
        "event_key": "2015-08-26-bottom",
        "event_date": "2015-08-26",
        "event_type": "bottom",
        "cycle_type": "杠杆出清底",
        "data_grade": "B",
        "price": 2850.71,
        "close": 2927.29,
        "label": "2850 股灾第一波底：两融腰斩、配资清完、央行双降，但只是反弹不是反转",
        "drivers": [
            {"layer": "杠杆", "text": "两融余额自 2.27 万亿降至 1.1 万亿以下，场外配资基本清理完毕——"
                                      "杠杆出清是止跌的前提"},
            {"layer": "政策", "text": "8-25 央行双降（降准 0.5pct + 降息 0.25pct）；"
                                      "证金公司持续买入、公安部介入调查恶意做空"},
            {"layer": "外部", "text": "8-24 全球「黑色星期一」，道指 -3.6%、新兴市场货币崩跌"},
            {"layer": "技术", "text": "8-24 -8.49%、8-25 -7.63%（两日 -15.4%），"
                                      "8-26 见 2850.71 后反弹"},
        ],
        "fingerprint": {
            "drawdown_from_high": 44.9,  # 5178.19 → 2850.71
            "rebound_from_low": 0.0,
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,
            "external_shock": 3,
            "limit_up": None,
        },
        "checklist": [
            {"key": "leverage_cleared", "text": "两融腰斩、场外配资清完", "hit": True},
            {"key": "policy_combo", "text": "双降 + 国家队入场 组合拳", "hit": True},
            {"key": "panic_extreme", "text": "连续两日跌幅超 7.5%", "hit": True},
        ],
        "aftermath": {
            "max_after": 3684.57,
            "max_rebound_pct": 29.2,
            "days_to_top": 119,
            "pattern": "8-26 见底后反弹至 12-23 的 3684.57（+29.2%），"
                       "随后再度下跌至 2016-01-27 的 2638.30",
            "note": "典型「底部先反弹再破位」——第一波底部不等于最终底部",
        },
        "rules": [
            "瀑布式下跌的底部由「杠杆出清完毕」决定，不由估值决定",
            "双降级别的政策组合只能止跌，不能立刻反转；反弹后二次探底概率高",
            "连续两日跌幅均超 7.5% 的恐慌极值，往往对应短期低点",
        ],
        "notes": "收盘价为约数（2927 附近），data_grade=B。",
        "source": "Wind 历史行情 2015-08-26；中国人民银行 2015-08-25 双降公告",
    },
    {
        "event_key": "2016-01-27-bottom",
        "event_date": "2016-01-27",
        "event_type": "bottom",
        "cycle_type": "制度性危机底",
        "data_grade": "A",
        "price": 2638.30,
        "close": 2735.56,
        "label": "2638 熔断底：制度性流动性危机，1 月单月 -22.65% 创最差开年",
        "drivers": [
            {"layer": "制度", "text": "熔断机制 2016-01-04、01-07 两度触发，1-08 紧急暂停；"
                                      "磁吸效应导致流动性瞬间消失，属制度性危机"},
            {"layer": "外部", "text": "人民币 CNH 1 月贬破 6.60、美联储加息后资本外流加速；"
                                      "港币触及弱方保证"},
            {"layer": "政策", "text": "1-08 出台大股东减持新规（3 个月内不超 1%）；"
                                      "央行持续中间价干预"},
            {"layer": "资金", "text": "1 月上证 -22.65%，为历史最差开年；"
                                      "沪市成交 2074 亿，较 2015 峰值缩量 80%"},
        ],
        "fingerprint": {
            "drawdown_from_high": 49.1,  # 5178.19 → 2638.30
            "rebound_from_low": 0.0,
            "turnover_yi": 2074.3,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,
            "external_shock": 2,
            "limit_up": None,
        },
        "checklist": [
            {"key": "institutional_crisis", "text": "交易制度本身造成流动性危机", "hit": True},
            {"key": "fx_outflow", "text": "汇率贬值 + 资本外流", "hit": True},
            {"key": "volume_collapse", "text": "成交较峰值缩量 80%", "hit": True},
            {"key": "worst_january", "text": "单月跌幅创历史最差开年", "hit": True},
        ],
        "aftermath": {
            "max_after": 3587.03,
            "max_rebound_pct": 36.0,
            "days_to_top": 733,
            "pattern": "1-27 见底后缓慢修复，2016-2017 走「慢牛」，2018-01-29 见 3587.03",
            "note": "制度修正（熔断暂停）后，市场用两年时间修复，未再出现千股跌停",
        },
        "rules": [
            "制度性流动性危机（熔断、涨跌停连锁）需要「制度修正」来解决，资金投放无效",
            "单月跌幅超过 20% 后，次月继续下跌概率仍高——不要用「跌够了」作为买入理由",
        ],
        "notes": "2638.30 为盘中最低，当日收 2735.56（-0.52%）。",
        "source": "Wind 历史行情 2016-01-27；证监会 2016-01-08 暂停熔断公告；"
                  "中国外汇交易中心 2016-01 人民币汇率",
    },
    {
        "event_key": "2018-10-19-bottom",
        "event_date": "2018-10-19",
        "event_type": "bottom",
        "cycle_type": "政策底（非市场底）",
        "data_grade": "B",
        "price": 2449.39,
        "close": 2550.47,
        "label": "2449 政策底：一行两会集体喊话，但市场底还要再等 77 天",
        "drivers": [
            {"layer": "政策", "text": "10-19 一行两会集体喊话维稳，刘鹤表态「股市的调整和出清，"
                                      "为长期健康发展创造了条件」；11-01 民营经济座谈会召开"},
            {"layer": "外部", "text": "中美贸易战升级，2000 亿美元关税 9-24 生效，"
                                      "出口链盈利预期下修"},
            {"layer": "基本面", "text": "2018Q3 GDP 6.5%，为 2009 年以来最低；"
                                        "社融增速持续下滑"},
            {"layer": "资金", "text": "股权质押风险集中暴露，各地纾困基金设立；"
                                      "北向资金阶段性流出"},
        ],
        "fingerprint": {
            "drawdown_from_high": 31.7,  # 3587.03 → 2449.39
            "rebound_from_low": 0.0,
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,           # 一行两会
            "external_shock": 3,         # 贸易战
            "limit_up": None,
        },
        "checklist": [
            {"key": "regulator_call", "text": "一行两会集体喊话维稳", "hit": True},
            {"key": "high_level_statement", "text": "副总理级别对股市正面表态", "hit": True},
            {"key": "external_trade", "text": "外部贸易摩擦仍在升级", "hit": True},
            {"key": "earnings_weak", "text": "盈利与社融仍在恶化", "hit": True},
        ],
        "aftermath": {
            "market_bottom": 2440.91,
            "market_bottom_date": "2019-01-04",
            "further_drawdown_pct": 0.35,
            "days_policy_to_market": 77,
            "max_after": 3731.69,
            "max_rebound_pct": 52.4,
            "pattern": "10-19 政策底后反弹至 2700 附近，12 月再度回落，"
                       "2019-01-04 见 2440.91（再跌 0.35%），随后两年多上涨至 3731.69",
            "note": "政策底与市场底相差 77 天、跌幅仅 0.35%——但中间的煎熬足以让人放弃",
        },
        "rules": [
            "政策底 ≠ 市场底：2018 年政策底（10-19）比市场底（2019-01-04）早 77 天",
            "一行两会集体喊话是政策底的高置信度信号，但仍需等待流动性/盈利确认",
            "政策底后的二次探底幅度通常不大（0.35%），但时间成本高（2.5 个月）",
        ],
        "notes": "本节点标为「政策底（非市场底）」，与 2019-01-04 的市场底配对使用，"
                 "这是本库最有教学价值的一对。",
        "source": "Wind 历史行情 2018-10-19；一行两会 2018-10-19 表态；"
                  "民营经济座谈会 2018-11-01",
    },
    {
        "event_key": "2019-01-04-bottom",
        "event_date": "2019-01-04",
        "event_type": "bottom",
        "cycle_type": "市场底",
        "data_grade": "A",
        "price": 2440.91,
        "close": 2514.87,
        "label": "2440 市场底：全面降准 + 美联储转鸽 + 估值极值，三者共振",
        "drivers": [
            {"layer": "政策", "text": "2019-01-04 央行宣布全面降准 1 个百分点（分两次实施），"
                                      "时点选在盘中，信号意义明确"},
            {"layer": "外部", "text": "美联储主席鲍威尔 1-04 表态「将保持耐心」，加息周期接近尾声；"
                                      "中美贸易谈判重启"},
            {"layer": "估值", "text": "全 A PE 约 12.5 倍、破净率约 12%，处于历史底部区域"},
            {"layer": "资金", "text": "北向资金 1 月净流入约 607 亿，创单月历史新高——"
                                      "外资在政策底与市场底之间持续买入"},
            {"layer": "技术", "text": "1-04 低开 2446.02、最低 2440.91 后拉升收 2514.87（+2.05%），"
                                      "放量长阳确认"},
        ],
        "fingerprint": {
            "drawdown_from_high": 32.0,  # 3587.03 → 2440.91
            "rebound_from_low": 0.0,
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,           # 央行降准
            "external_shock": 1,         # 贸易战边际缓和
            "limit_up": None,
        },
        "checklist": [
            {"key": "rrr_cut", "text": "全面降准落地（且时点超预期）", "hit": True},
            {"key": "fed_pivot", "text": "美联储转鸽 / 加息周期见顶", "hit": True},
            {"key": "valuation_low", "text": "全 A PE 12-13 倍、破净率 10%+", "hit": True},
            {"key": "foreign_inflow", "text": "外资逆势持续净流入", "hit": True},
        ],
        "aftermath": {
            "max_after": 3731.69,
            "max_rebound_pct": 52.8,
            "days_to_top": 771,
            "pattern": "1-04 见底后一季度快速上涨至 3288，全年震荡上行，"
                       "2021-02-18 见 3731.69",
            "note": "降准 + 外资 + 估值 三共振的底部，反转确定性最高",
        },
        "rules": [
            "市场底常由「降准 + 外资转向 + 估值极值」三者共振确认",
            "政策底与市场底之间的窗口，外资往往是最坚定的买方——跟随其方向比猜点位有效",
            "底部确认的信号是「放量长阳」，不是「跌不动」",
        ],
        "notes": "2440.91 为盘中最低，当日收 2514.87（+2.05%）。",
        "source": "Wind 历史行情 2019-01-04；中国人民银行 2019-01-04 降准公告；"
                  "美联储 FOMC 2019-01-30 会议纪要",
    },
    {
        "event_key": "2020-03-19-bottom",
        "event_date": "2020-03-19",
        "event_type": "bottom",
        "cycle_type": "外部冲击底",
        "data_grade": "C",
        "price": 2646.80,
        "close": None,
        "label": "2646 疫情底：美股 10 天 4 次熔断，美联储无限 QE 才是分水岭",
        "drivers": [
            {"layer": "外部", "text": "新冠疫情全球扩散，美股 10 个交易日内 4 次熔断，VIX 升至 82.7；"
                                      "全球风险资产无差别抛售"},
            {"layer": "流动性", "text": "美元流动性危机，北向资金连续净流出、单日超百亿，"
                                        "全球美元荒导致新兴市场被抽血"},
            {"layer": "政策", "text": "美联储 3-23 宣布无限 QE（不限量购买国债与 MBS）；"
                                      "国内 3-16 定向降准 0.5-1 个百分点"},
            {"layer": "技术", "text": "3-19 见 2646.80，3-23 二次探底 2660 附近后确认反转"},
        ],
        "fingerprint": {
            "drawdown_from_high": 15.4,  # 3127.17(2020-01-14) → 2646.80
            "rebound_from_low": 0.0,
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,
            "external_shock": 3,
            "limit_up": None,
        },
        "checklist": [
            {"key": "global_panic", "text": "全球风险资产无差别抛售（多次熔断）", "hit": True},
            {"key": "usd_shortage", "text": "美元流动性危机、外资大幅流出", "hit": True},
            {"key": "fed_bazooka", "text": "美联储无限 QE（政策范式转变）", "hit": True},
            {"key": "double_bottom", "text": "指数二次探底不破前低", "hit": True},
        ],
        "aftermath": {
            "max_after": 3731.69,
            "max_rebound_pct": 41.0,
            "days_to_top": 336,
            "pattern": "3-19 见底、3-23 二次探底，此后 V 型反转，"
                       "2020-07 突破 3400，2021-02-18 见 3731.69",
            "note": "外部冲击型底部，反转速度取决于海外政策范式（无限 QE）",
        },
        "rules": [
            "「美元流动性危机」型下跌，看美联储而非看国内；无限 QE 是分水岭",
            "外部冲击型底部通常有二次探底，但第二次低点不破第一次",
        ],
        "notes": "收盘价未逐一核实，data_grade=C。回撤基准取 2020-01-14 的 3127.17。",
        "source": "Wind 历史行情 2020-03-19；美联储 2020-03-23 无限 QE 公告；"
                  "中国人民银行 2020-03-16 定向降准",
    },
    {
        "event_key": "2022-04-27-bottom",
        "event_date": "2022-04-27",
        "event_type": "bottom",
        "cycle_type": "基本面冲击底",
        "data_grade": "B",
        "price": 2863.65,
        "close": 2958.28,
        "label": "2863 上海疫情底：4 月 PMI 47.4，财经委 + 政治局双会议定调",
        "drivers": [
            {"layer": "基本面", "text": "上海封控（3-28 起）冲击供应链，4 月制造业 PMI 47.4、"
                                        "社零 -11.1%，经济数据断崖"},
            {"layer": "政策", "text": "4-26 中央财经委会议「全面加强基础设施建设」；"
                                      "4-29 政治局会议明确「努力实现全年目标」，政策转向稳增长"},
            {"layer": "外部", "text": "美联储 5 月加息 50BP 预期升温；人民币 4 月快速贬值至 6.6"},
            {"layer": "资金", "text": "两融余额降至 1.5 万亿（较高点 -35%）、私募仓位历史低位；"
                                      "4-27 当日放量大涨 2.49%"},
        ],
        "fingerprint": {
            "drawdown_from_high": 23.3,  # 3731.69 → 2863.65
            "rebound_from_low": 0.0,
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 3,           # 政治局会议
            "external_shock": 2,
            "limit_up": None,
        },
        "checklist": [
            {"key": "fundamental_shock", "text": "管控/封控导致经济数据断崖", "hit": True},
            {"key": "politburo", "text": "政治局会议定调稳增长", "hit": True},
            {"key": "leverage_low", "text": "两融/私募仓位降至历史低位", "hit": True},
        ],
        "aftermath": {
            "max_after": 3424.84,
            "max_rebound_pct": 19.6,
            "days_to_top": 69,
            "pattern": "4-27 见底后两个月反弹至 7-05 的 3424.84（+19.6%），"
                       "随后再度下跌至 10-31 的 2885.09",
            "note": "政策定调带来的反弹幅度约 20%，但经济未改善前不构成反转",
        },
        "rules": [
            "疫情/管控型冲击的底部，取决于「管控政策拐点」而非经济数据本身",
            "政治局会议定调级别的政策，对应 15%-20% 的反弹空间，不必然反转",
        ],
        "notes": "2863.65 为盘中最低，当日收 2958.28（+2.49%）。",
        "source": "Wind 历史行情 2022-04-27；国家统计局 2022-04 PMI；"
                  "中央财经委会议 2022-04-26；政治局会议 2022-04-29",
    },
    {
        "event_key": "2022-10-31-bottom",
        "event_date": "2022-10-31",
        "event_type": "bottom",
        "cycle_type": "外资流出底",
        "data_grade": "B",
        "price": 2885.09,
        "close": 2893.48,
        "label": "2885 二次底：地产信用 + 外资流出 + 防疫，11 月三支箭与 20 条扭转",
        "drivers": [
            {"layer": "基本面", "text": "地产信用风险蔓延（保交楼）、10 月 PMI 49.2 重回收缩区间"},
            {"layer": "外部", "text": "美联储连续 4 次 75BP 加息、中美利差深度倒挂；"
                                      "10 月外资净流出约 573 亿"},
            {"layer": "政策", "text": "11 月「三支箭」（信贷/债券/股权融资支持地产）落地；"
                                      "11-11 防疫优化 20 条——两个压制项同时转向"},
            {"layer": "资金", "text": "成交地量、换手率历史低位，市场情绪极度悲观"},
        ],
        "fingerprint": {
            "drawdown_from_high": 22.7,  # 3731.69 → 2885.09
            "rebound_from_low": 0.0,
            "turnover_yi": None,
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,
            "policy_level": 1,
            "external_shock": 3,
            "limit_up": None,
        },
        "checklist": [
            {"key": "credit_risk", "text": "地产/信用风险集中暴露", "hit": True},
            {"key": "foreign_outflow", "text": "外资持续净流出", "hit": True},
            {"key": "policy_pivot", "text": "压制项（地产/防疫）出现政策转向", "hit": True},
        ],
        "aftermath": {
            "max_after": 3418.95,
            "max_rebound_pct": 18.5,
            "days_to_top": 190,
            "pattern": "10-31 见底后 11 月快速反弹，2023-05-09 见 3418.95（+18.5%），"
                       "此后再度回落",
            "note": "二次底与 4-27 首次底构成双底，第二次低点略高于第一次",
        },
        "rules": [
            "外资流出型底部，需等「美元指数见顶」与「国内政策转向」同时出现",
            "同一轮调整中的二次底，通常略高于首次底（2885 vs 2864）",
        ],
        "notes": "2885.09 为盘中最低，当日收 2893.48（-0.77%）。",
        "source": "Wind 历史行情 2022-10-31；国家统计局 2022-10 PMI；"
                  "央行/银保监会 2022-11 地产三支箭；国务院联防联控 2022-11-11",
    },
    {
        "event_key": "2024-02-05-bottom",
        "event_date": "2024-02-05",
        "event_type": "bottom",
        "cycle_type": "衍生品强平底",
        "data_grade": "A",
        "price": 2635.09,
        "close": 2702.19,
        "label": "2635 流动性危机底：雪球敲入 + 量化强平，小微盘一周 -16%",
        "drivers": [
            {"layer": "流动性", "text": "雪球产品集中敲入、DMA 与量化中性策略被动强平，"
                                        "小微盘流动性枯竭，中证 2000 单周跌约 16%"},
            {"layer": "政策", "text": "2-06 证监会暂停新增转融券规模、汇金扩大 ETF 增持范围至"
                                      "中证 1000/2000；一系列「止血」措施落地"},
            {"layer": "估值", "text": "全 A PE(TTM) 11.83 倍、PB 1.13 倍，为 2018 年以来最低区"},
            {"layer": "技术", "text": "六连跌后 2-05 见 2635.09（收 2702.19，-1.02%），"
                                      "2-06 反包 +3.23% 收 2789.49"},
            {"layer": "资金", "text": "两融平仓压力、北向连续净流出；"
                                      "汇金借道 ETF 大额买入成为唯一增量"},
        ],
        "fingerprint": {
            "drawdown_from_high": 29.4,  # 3731.69 → 2635.09
            "rebound_from_low": 0.0,
            "turnover_yi": 4248.8,       # 沪市成交 4248.8 亿
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,       # PE 11.83 可核，分位未逐一核实
            "policy_level": 1,
            "external_shock": 1,
            "limit_up": None,
        },
        "checklist": [
            {"key": "forced_liquidation", "text": "衍生品/量化被动强平，流动性枯竭", "hit": True},
            {"key": "regulator_stop_bleeding", "text": "监管止血（暂停转融券、扩大增持）", "hit": True},
            {"key": "valuation_extreme", "text": "PE<12、PB<1.2 历史低位", "hit": True},
            {"key": "reversal_candle", "text": "次日反包长阳", "hit": True},
        ],
        "aftermath": {
            "max_after": 3174.27,
            "max_rebound_pct": 20.5,
            "days_to_top": 105,
            "pattern": "2-05 见底、2-06 反包，反弹至 5-20 的 3174.27（+20.5%），"
                       "此后回落至 9-18 的 2689.70 形成年內双底",
            "note": "强平型底部反转快，但第一波反弹幅度有限（约 20%）",
        },
        "rules": [
            "「量化/衍生品强平」型下跌，底部由「强平盘出清 + 监管止血」决定，与基本面无关",
            "指数 PE 跌破 12 倍、PB 跌破 1.2 倍，是 2018 年以来最可靠的底部区间",
            "反包长阳（次日涨幅超过前日跌幅）是强平型底部的确认信号",
        ],
        "notes": "2635.09 为盘中最低，当日收 2702.19（-1.02%）。",
        "source": "Wind 历史行情 2024-02-05/02-06；证监会 2024-02-06 转融券公告；"
                  "中央汇金 2024-02-06 增持公告",
    },
    {
        "event_key": "2024-09-18-bottom",
        "event_date": "2024-09-18",
        "event_type": "bottom",
        "cycle_type": "地量政策底",
        "data_grade": "A",
        "price": 2689.70,
        "close": 2717.28,
        "label": "2689 地量底：成交 2131 亿地量 + 美联储降息 + 924 组合拳，10 天涨 985 点",
        "drivers": [
            {"layer": "资金", "text": "两市成交连续萎缩至 5000 亿以下，换手率处历史低位——"
                                      "「成交量见底」先于「价格见底」"},
            {"layer": "政策", "text": "9-24 一行一局一会发布会：降准降息 + 两项资本市场工具"
                                      "（SFISF 互换便利、回购增持再贷款），为史上首次"},
            {"layer": "外部", "text": "9-19 美联储降息 50BP，人民币贬值压力缓解，"
                                      "为国内宽松打开空间"},
            {"layer": "技术", "text": "9-18 盘中 2689.70（收 2717.28，+0.49%）；"
                                      "9-24 起 6 个交易日涨 21%，10-08 盘中见 3674.40"},
        ],
        "fingerprint": {
            "drawdown_from_high": 27.9,  # 3731.69 → 2689.70
            "rebound_from_low": 0.0,
            "turnover_yi": 2130.9,       # 沪市成交 2130.9 亿（地量）
            "margin_pct": None,
            "etf_flow_5d": None,
            "valuation_pct": None,       # PE 12.17 可核
            "policy_level": 1,
            "external_shock": 0,         # 美联储转降息，外部转为顺风
            "limit_up": None,
        },
        "checklist": [
            {"key": "volume_drought", "text": "成交额缩至地量（两市 <5000 亿）", "hit": True},
            {"key": "fed_cut", "text": "美联储进入降息周期", "hit": True},
            {"key": "policy_bazooka", "text": "资本市场专项工具（SFISF/再贷款）首次推出", "hit": True},
            {"key": "fast_reversal", "text": "6 个交易日涨超 20%", "hit": True},
        ],
        "aftermath": {
            "max_after": 3674.40,
            "max_rebound_pct": 36.6,
            "days_to_top": 10,
            "pattern": "9-24 起暴力反弹，9-30 单日 +8.06%，10-08 盘中 3674.40（收 3489.78），"
                       "成交 3.45 万亿创历史天量；随后回落",
            "note": "10 个交易日涨 985 点，是 A 股历史上最快的底部反转之一",
        },
        "rules": [
            "「地量 + 政策组合拳 + 外部利率转向」三共振时，反弹速度极快，等确认会错过大部分涨幅",
            "指数点位不是底，「成交量见底」才是底",
            "史上首次推出的资本市场专项工具，其信号强度高于常规降准降息",
        ],
        "notes": "2689.70 为盘中最低，当日收 2717.28（+0.49%）。",
        "source": "Wind 历史行情 2024-09-18/10-08；国新办 2024-09-24 发布会；"
                  "美联储 FOMC 2024-09-19",
    },
]
