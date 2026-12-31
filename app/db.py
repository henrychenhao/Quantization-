"""SQLite 数据层：六张业务表 + 基础访问。

表设计（对齐方案第六章）：
- watchlist     自选即监控范围（持仓标的强制保留）
- signal        信号生命周期（待处理/已跟随/已忽略）
- trade         成交流水（唯一事实源，持仓与现金由此推导）
- account       账户单行表（现金余额）
- asset_snapshot 每日资产快照（现金/持仓市值/总资产）
- push_log      推送审计
"""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime

DB_PATH = os.environ.get("QUANT_DB_PATH") or os.path.join("data", "quant.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT,
    quant_enabled INTEGER DEFAULT 1,
    strategies TEXT DEFAULT '[]',
    industry TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS signal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    name TEXT,
    side TEXT NOT NULL,
    strategy TEXT NOT NULL,
    reason TEXT,
    ref_price REAL,
    suggest_shares INTEGER,
    status TEXT DEFAULT 'pending',   -- 兼容旧字段：pending / followed / ignored / expired
    signal_uid TEXT,                 -- 幂等唯一 ID：code×strategy×交易日×原因
    state TEXT DEFAULT 'NEW',        -- NEW/PUSHED/ACK/FILLED/EXPIRED/REJECTED
    pushed_at TEXT,
    acked_at TEXT,
    filled_at TEXT,
    dryrun INTEGER DEFAULT 0,        -- 1=模拟盘记录（链路相同但不推送）
    created_at TEXT DEFAULT (datetime('now','localtime')),
    followed_at TEXT
);
CREATE TABLE IF NOT EXISTS signal_transition_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER,
    from_state TEXT,
    to_state TEXT,
    reason TEXT,
    actor TEXT,
    ok INTEGER,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS trade (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER,
    code TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    shares INTEGER NOT NULL,
    fee REAL DEFAULT 0,
    traded_at TEXT DEFAULT (datetime('now','localtime')),
    note TEXT,
    origin TEXT DEFAULT 'manual',      -- manual / signal / import（存量导入）
    build_date TEXT,                   -- 真实建仓日：导入流水的 traded_at 只是录入时间
    build_date_src TEXT                -- user（用户确认）/ inferred（按成本价回溯）
);
CREATE TABLE IF NOT EXISTS account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cash REAL NOT NULL DEFAULT 0,
    initial_cash REAL
);
CREATE TABLE IF NOT EXISTS asset_snapshot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snap_date TEXT NOT NULL,
    cash REAL,
    market_value REAL,
    total REAL,
    UNIQUE(snap_date)
);
CREATE TABLE IF NOT EXISTS push_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT,
    title TEXT,
    content TEXT,
    status TEXT,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS strategy_params (
    code TEXT PRIMARY KEY,
    params TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS strategy_custom (
    code TEXT PRIMARY KEY,
    base TEXT NOT NULL,
    name TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS ai_session (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS ai_message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES ai_session(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
-- 试验台账：每次回测自动登记，回答「一共试过多少组参数」（DSR 的分母）
CREATE TABLE IF NOT EXISTS trial_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    strategy TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    metrics TEXT NOT NULL DEFAULT '{}',
    returns TEXT,                      -- 日收益序列 JSON（最多 500 点，估有效试验数用）
    tag TEXT DEFAULT 'web_backtest',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
-- 市场节点事件库：把「何时 / 为何 / 后来怎么走 / 下次怎么认」沉淀成结构化记录
CREATE TABLE IF NOT EXISTS market_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,     -- 幂等键：日期+类型，如 2026-05-14-top
    event_date TEXT NOT NULL,
    event_type TEXT NOT NULL,           -- top / bottom / policy / shock
    index_code TEXT DEFAULT '000001',
    index_name TEXT DEFAULT '上证指数',
    price REAL,                         -- 盘中极值
    close REAL,                         -- 当日收盘
    label TEXT,                         -- 一句话标签
    cycle_type TEXT,                    -- 周期归类：全面泡沫顶/杠杆牛顶/政策底/市场底…
    data_grade TEXT DEFAULT 'A',        -- 数据等级 A/B/C（C=仅有极值点位）
    drivers TEXT DEFAULT '[]',          -- 驱动因子（分层 JSON）
    fingerprint TEXT DEFAULT '{}',      -- 可量化状态指纹（用于相似度匹配）
    checklist TEXT DEFAULT '[]',        -- 判断清单（条目 + 当时是否成立）
    aftermath TEXT DEFAULT '{}',        -- 后续走势（可核算口径）
    rules TEXT DEFAULT '[]',            -- 提炼出的可复用规则
    notes TEXT,
    source TEXT,                        -- 来源与数据时点
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
-- 每日状态观测：留存「当时的市场长相」，日后才能回溯匹配
CREATE TABLE IF NOT EXISTS regime_observation (
    obs_date TEXT PRIMARY KEY,
    index_code TEXT DEFAULT '000001',
    close REAL,
    change_pct REAL,
    turnover_yi REAL,
    fingerprint TEXT DEFAULT '{}',
    note TEXT,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
-- 买入闸门审计：每次买入前检查落一条，用于统计「这个月追了几次高」
CREATE TABLE IF NOT EXISTS buy_gate_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    price REAL,
    shares INTEGER,
    verdict TEXT NOT NULL,          -- PASS / PASS_WITH_SKIP / REJECT / OVERRIDE / DISABLED
    reasons TEXT DEFAULT '[]',
    gates TEXT DEFAULT '[]',        -- 四道闸门逐条结论
    metrics TEXT DEFAULT '{}',      -- run5 / cash_ratio_after / stop / risk_pct
    source TEXT DEFAULT 'cli',      -- cli / api / follow_signal / manual_trade
    note TEXT,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_trial_strategy ON trial_ledger(strategy);
CREATE INDEX IF NOT EXISTS idx_market_event_date ON market_event(event_date);
CREATE INDEX IF NOT EXISTS idx_buy_gate_created ON buy_gate_log(created_at);
CREATE INDEX IF NOT EXISTS idx_signal_status ON signal(status);
CREATE INDEX IF NOT EXISTS idx_signal_code ON signal(code);
CREATE INDEX IF NOT EXISTS idx_ai_msg_session ON ai_message(session_id);
"""

# 信号质量结算列（ALTER TABLE 迁移添加）
_OUTCOME_COLS = ["ret_1d", "ret_5d", "ret_20d", "settled_at"]

# 信号状态机列（批次2；旧库 ALTER 补列 + 回填，历史信号全部保留）
# 市场节点表补列（历史顶底批量入库；旧库 ALTER 补列）
_MARKET_EVENT_COLS = {
    "cycle_type": "TEXT",
    "data_grade": "TEXT DEFAULT 'A'",
}

_SIGNAL_STATE_COLS = {
    "signal_uid": "TEXT",
    "state": "TEXT DEFAULT 'NEW'",
    "pushed_at": "TEXT",
    "acked_at": "TEXT",
    "filled_at": "TEXT",
    "dryrun": "INTEGER DEFAULT 0",
}


@contextmanager
def db():
    """连接上下文：自动提交。"""
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    """建表（幂等）+ 旧库迁移（补列）。"""
    with db() as conn:
        conn.executescript(SCHEMA)
        # 旧库迁移：account 表补 initial_cash 列
        cols = {r[1] for r in conn.execute("PRAGMA table_info(account)")}
        if "initial_cash" not in cols:
            conn.execute("ALTER TABLE account ADD COLUMN initial_cash REAL")
            # 由现有现金反推初始资金（cash = 初始 + 卖出净额 - 买入净额）
            conn.execute("""
                UPDATE account SET initial_cash = cash - (
                    SELECT COALESCE(SUM(CASE WHEN side='sell' THEN price*shares - fee ELSE 0 END), 0)
                         - COALESCE(SUM(CASE WHEN side='buy' THEN price*shares + fee ELSE 0 END), 0)
                    FROM trade
                ) WHERE id=1 AND initial_cash IS NULL
            """)
        # 旧库迁移：signal 表补信号质量结算列
        sig_cols = {r[1] for r in conn.execute("PRAGMA table_info(signal)")}
        for col in _OUTCOME_COLS:
            if col not in sig_cols:
                conn.execute(f"ALTER TABLE signal ADD COLUMN {col} REAL")
        # 状态机迁移：先补列，再回填历史信号（按旧 status 推断状态）
        for col, decl in _SIGNAL_STATE_COLS.items():
            if col not in sig_cols:
                conn.execute(f"ALTER TABLE signal ADD COLUMN {col} {decl}")
        conn.execute("UPDATE signal SET signal_uid='sig-' || id WHERE signal_uid IS NULL")
        conn.execute("""UPDATE signal SET state=CASE status
                        WHEN 'followed' THEN 'FILLED'
                        WHEN 'ignored' THEN 'REJECTED'
                        WHEN 'expired' THEN 'EXPIRED'
                        ELSE 'NEW' END WHERE state IS NULL""")
        # 旧库迁移：watchlist 表补 industry 列（AI 板块联动配置，可空）
        wl_cols = {r[1] for r in conn.execute("PRAGMA table_info(watchlist)")}
        if "industry" not in wl_cols:
            conn.execute("ALTER TABLE watchlist ADD COLUMN industry TEXT DEFAULT ''")
        # 旧库迁移：trade 表补来源与真实建仓日
        # 导入券商存量持仓时，traded_at 记的是**录入时间**（同一秒批量写入），
        # 真实成交日早于它；不区分这两者，持有天数/时间止损/回合收益率全错。
        tr_cols = {r[1] for r in conn.execute("PRAGMA table_info(trade)")}
        if "origin" not in tr_cols:
            conn.execute("ALTER TABLE trade ADD COLUMN origin TEXT DEFAULT 'manual'")
        if "build_date" not in tr_cols:
            conn.execute("ALTER TABLE trade ADD COLUMN build_date TEXT")
        if "build_date_src" not in tr_cols:
            conn.execute("ALTER TABLE trade ADD COLUMN build_date_src TEXT")
        # 回填历史数据：备注里写明"导入"的流水标记为 import（幂等，不覆盖已有标记）
        conn.execute("UPDATE trade SET origin='import' "
                     "WHERE origin='manual' AND note LIKE '%导入%'")
        # 旧库迁移：market_event 表补周期归类与数据等级
        me_cols = {r[1] for r in conn.execute("PRAGMA table_info(market_event)")}
        for col, decl in _MARKET_EVENT_COLS.items():
            if col not in me_cols:
                conn.execute(f"ALTER TABLE market_event ADD COLUMN {col} {decl}")


# ---------- watchlist ----------

def seed_watchlist(items: list[dict]) -> None:
    """首次启动从 config.yaml 预置自选（幂等：已存在的跳过）。"""
    with db() as conn:
        for it in items:
            conn.execute(
                "INSERT OR IGNORE INTO watchlist(code, name, quant_enabled, strategies) VALUES(?,?,?,?)",
                (it["code"], it.get("name", ""), int(it.get("quant_enabled", 1)),
                 json.dumps(it.get("strategies", []), ensure_ascii=False)),
            )


def list_watchlist() -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute("SELECT * FROM watchlist ORDER BY id").fetchall()


def add_watchlist(code: str, name: str, strategies: list[str], enabled: int = 1) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO watchlist(code, name, strategies, quant_enabled) VALUES(?,?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET name=excluded.name, strategies=excluded.strategies",
            (code, name, json.dumps(strategies, ensure_ascii=False), enabled),
        )


def update_watchlist(wid: int, **fields) -> None:
    """fields: quant_enabled / strategies / name"""
    with db() as conn:
        for k, v in fields.items():
            if k == "strategies":
                v = json.dumps(v, ensure_ascii=False)
            conn.execute(f"UPDATE watchlist SET {k}=? WHERE id=?", (v, wid))


def remove_watchlist(wid: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM watchlist WHERE id=?", (wid,))


# ---------- signal ----------

def add_signal(code, name, side, strategy, reason, ref_price, suggest_shares) -> int:
    """兼容旧调用；新代码请用 add_signal_unique 获得幂等保护。"""
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO signal(code,name,side,strategy,reason,ref_price,suggest_shares,signal_uid) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (code, name, side, strategy, reason, ref_price, suggest_shares,
             f"legacy-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"),
        )
        return cur.lastrowid


def add_signal_unique(code, name, side, strategy, reason, ref_price,
                      suggest_shares, uid: str, dryrun: bool = False) -> int | None:
    """幂等登记信号：同一 uid 已存在则跳过，返回 None；dryrun=1 落库但不推送。"""
    with db() as conn:
        # 已忽略/已过期的旧信号不占幂等位：用户忽略后条件仍满足时应再次提醒
        dup = conn.execute(
            "SELECT 1 FROM signal WHERE signal_uid=? "
            "AND COALESCE(state,'NEW') NOT IN ('REJECTED','EXPIRED') LIMIT 1",
            (uid,)).fetchone()
        if dup:
            return None
        cur = conn.execute(
            "INSERT INTO signal(code,name,side,strategy,reason,ref_price,suggest_shares,"
            "signal_uid,dryrun) VALUES(?,?,?,?,?,?,?,?,?)",
            (code, name, side, strategy, reason, ref_price, suggest_shares,
             uid, 1 if dryrun else 0),
        )
        return cur.lastrowid


def list_signals(status: str | None = None, include_dryrun: bool = False) -> list[sqlite3.Row]:
    with db() as conn:
        where, args = [], []
        if not include_dryrun:
            where.append("COALESCE(dryrun,0)=0")
        if status:
            where.append("status=?")
            args.append(status)
        sql = "SELECT * FROM signal" + (" WHERE " + " AND ".join(where) if where else "")
        return conn.execute(sql + " ORDER BY id DESC", args).fetchall()


def get_signal(sid: int) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute("SELECT * FROM signal WHERE id=?", (sid,)).fetchone()


def signal_frequency(days: int = 30) -> list[sqlite3.Row]:
    """近 N 天各「策略×标的」信号触发频次（含忽略/过期，用于信号通胀复盘）。

    返回字段：strategy, code, n（总条数）, day_cnt（覆盖的交易日数）, last_at。
    """
    with db() as conn:
        return conn.execute(
            "SELECT strategy, code, COUNT(*) AS n, "
            "COUNT(DISTINCT date(created_at)) AS day_cnt, MAX(created_at) AS last_at "
            "FROM signal WHERE created_at >= datetime('now','localtime', ?) "
            "GROUP BY strategy, code ORDER BY n DESC, last_at DESC",
            (f"-{int(days)} days",),
        ).fetchall()


def duplicate_today(code: str, strategy: str) -> bool:
    """同一标的 × 同一策略当日是否仍有「未处理」信号（去重闸门）。

    只挡 pending：同一条信号未处理时不重复生成（防盘中轮询刷屏）；
    已忽略/已跟随的信号不阻止当日再次生成——忽略只代表「这次先不做」，
    若盘中条件仍满足，再次扫描可重新提醒。
    """
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM signal WHERE code=? AND strategy=? AND status='pending' "
            "AND date(created_at)=date('now','localtime') LIMIT 1",
            (code, strategy),
        ).fetchone()
        return row is not None


_STATUS_TO_STATE = {"pending": "NEW", "followed": "FILLED",
                    "ignored": "REJECTED", "expired": "EXPIRED"}


def set_signal_status(sid: int, status: str) -> None:
    """兼容旧入口；同步 state 与四时间戳（正式路径请用 signal_state.transition）。"""
    state = _STATUS_TO_STATE.get(status)
    with db() as conn:
        if state == "FILLED":
            conn.execute("UPDATE signal SET status=?, state=?, filled_at=COALESCE(filled_at,datetime('now','localtime')), "
                         "acked_at=COALESCE(acked_at,datetime('now','localtime')), "
                         "followed_at=datetime('now','localtime') WHERE id=?", (status, state, sid))
        elif state:
            conn.execute("UPDATE signal SET status=?, state=?, followed_at=datetime('now','localtime') WHERE id=?",
                         (status, state, sid))
        else:
            conn.execute("UPDATE signal SET status=?, followed_at=datetime('now','localtime') WHERE id=?",
                         (status, sid))


def ignore_all_pending() -> int:
    """一键忽略：把全部待处理信号置为已忽略（同步终态），返回影响条数。"""
    with db() as conn:
        cur = conn.execute(
            "UPDATE signal SET status='ignored', state='REJECTED', "
            "followed_at=datetime('now','localtime') WHERE status='pending'")
        return cur.rowcount


def set_signal_outcomes(sid: int, ret_1d: float | None, ret_5d: float | None,
                        ret_20d: float | None, settled_at: str | None) -> None:
    with db() as conn:
        conn.execute("UPDATE signal SET ret_1d=?, ret_5d=?, ret_20d=?, settled_at=? WHERE id=?",
                     (ret_1d, ret_5d, ret_20d, settled_at, sid))


def unsettled_signals() -> list[sqlite3.Row]:
    """已到期但尚未结算质量的信号（settled_at 为空）。"""
    with db() as conn:
        return conn.execute("SELECT * FROM signal WHERE settled_at IS NULL").fetchall()


def expire_stale_signals(max_trade_days: int = 3,
                         calendar_path: str = "data/trade_dates.txt") -> int:
    """把超过 N 个交易日仍未跟随的 pending 信号置为 expired（过期归档）。

    信号有时效性：触发价错过即失真，未跟的信号不该一直挂在待办里。
    交易日历缺失时退化为自然日 5 天（保守）。返回本次过期条数。
    """
    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")
    rows = [s for s in list_signals("pending") if s["created_at"][:10] < today]
    if not rows:
        return 0
    cal = None
    try:
        with open(calendar_path) as f:
            cal = sorted(x.strip() for x in f if x.strip())
    except FileNotFoundError:
        pass
    n = 0
    for s in rows:
        d0 = s["created_at"][:10]
        if cal:
            elapsed = sum(1 for d in cal if d0 < d < today)     # 信号日之后的完整交易日
            expired = elapsed >= max_trade_days
        else:
            expired = (datetime.now() - datetime.strptime(d0, "%Y-%m-%d")).days >= 5
        if expired:
            with db() as conn:
                conn.execute("UPDATE signal SET status='expired', state='EXPIRED', "
                             "followed_at=datetime('now','localtime') WHERE id=?", (s["id"],))
            n += 1
    return n


# ---------- trade / account ----------

# ---------- strategy params / custom（策略参数化） ----------

def get_strategy_params(code: str) -> dict:
    """某策略的用户参数覆盖（未设置返回空 dict）。"""
    with db() as conn:
        row = conn.execute("SELECT params FROM strategy_params WHERE code=?", (code,)).fetchone()
    if not row:
        return {}
    try:
        return json.loads(row["params"])
    except json.JSONDecodeError:
        return {}


def set_strategy_params(code: str, params: dict) -> None:
    """保存参数覆盖（整体覆盖式）。"""
    with db() as conn:
        conn.execute(
            "INSERT INTO strategy_params(code, params, updated_at) VALUES(?,?,datetime('now','localtime')) "
            "ON CONFLICT(code) DO UPDATE SET params=excluded.params, updated_at=datetime('now','localtime')",
            (code, json.dumps(params, ensure_ascii=False)),
        )


def del_strategy_params(code: str) -> None:
    """清空某策略的参数覆盖（恢复默认参数）。"""
    with db() as conn:
        conn.execute("DELETE FROM strategy_params WHERE code=?", (code,))


def list_strategy_customs() -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute("SELECT * FROM strategy_custom ORDER BY code").fetchall()


def add_strategy_custom(code: str, base: str, name: str, params: dict) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO strategy_custom(code, base, name, params) VALUES(?,?,?,?)",
            (code, base, name, json.dumps(params, ensure_ascii=False)),
        )


def del_strategy_custom(code: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM strategy_custom WHERE code=?", (code,))
        conn.execute("DELETE FROM strategy_params WHERE code=?", (code,))


def add_trade(signal_id: int | None, code: str, side: str, price: float, shares: int,
              fee: float, note: str = "", origin: str = "manual",
              build_date: str | None = None) -> int:
    """记一笔流水，返回 id。

    origin='import' 表示券商存量持仓导入——此时 traded_at 是录入时间，
    真实成交日放在 build_date（可为空，由账本体检回溯后回填）。
    """
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO trade(signal_id,code,side,price,shares,fee,note,origin,build_date,"
            "build_date_src) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (signal_id, code, side, price, shares, fee, note, origin, build_date,
             "user" if build_date else None),
        )
        return cur.lastrowid


def set_trade_build_date(tid: int, build_date: str | None, src: str = "user") -> None:
    """回填/清除某笔流水的真实建仓日。src: user（用户确认）/ inferred（算法推测）。"""
    with db() as conn:
        if build_date:
            conn.execute("UPDATE trade SET build_date=?, build_date_src=? WHERE id=?",
                         (build_date, src, tid))
        else:
            conn.execute("UPDATE trade SET build_date=NULL, build_date_src=NULL WHERE id=?", (tid,))


def set_trade_origin(tid: int, origin: str) -> None:
    with db() as conn:
        conn.execute("UPDATE trade SET origin=? WHERE id=?", (origin, tid))


def get_cash() -> float:
    with db() as conn:
        row = conn.execute("SELECT cash FROM account WHERE id=1").fetchone()
        return float(row["cash"]) if row else 0.0


def set_cash(cash: float) -> None:
    with db() as conn:
        conn.execute("INSERT INTO account(id,cash) VALUES(1,?) "
                     "ON CONFLICT(id) DO UPDATE SET cash=excluded.cash", (cash,))


def init_cash(cash: float) -> None:
    """首次使用初始化现金与初始资金（幂等）。"""
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO account(id,cash,initial_cash) VALUES(1,?,?)", (cash, cash))


def set_initial_cash(cash: float) -> None:
    """重设收益率基准（总盈亏 / 收益率的分母）。

    只在「按券商总盈亏对齐」时使用：initial_cash 一旦被改，历史收益率
    曲线与策略归因的基准都会跟着变，因此调用方必须让用户显式确认。
    """
    with db() as conn:
        cur = conn.execute("UPDATE account SET initial_cash=? WHERE id=1", (float(cash),))
        if cur.rowcount == 0:
            conn.execute("INSERT INTO account(id,cash,initial_cash) VALUES(1,0,?)",
                         (float(cash),))


def get_initial_cash() -> float:
    with db() as conn:
        row = conn.execute("SELECT initial_cash FROM account WHERE id=1").fetchone()
        return float(row["initial_cash"]) if row and row["initial_cash"] is not None else 0.0


def list_trades() -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute("SELECT * FROM trade ORDER BY id DESC").fetchall()


def get_trade(tid: int) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute("SELECT * FROM trade WHERE id=?", (tid,)).fetchone()


def update_trade(tid: int, price: float, shares: int, fee: float, note: str | None = None) -> None:
    with db() as conn:
        if note is None:
            conn.execute("UPDATE trade SET price=?, shares=?, fee=? WHERE id=?",
                         (price, shares, fee, tid))
        else:
            conn.execute("UPDATE trade SET price=?, shares=?, fee=?, note=? WHERE id=?",
                         (price, shares, fee, note, tid))


def last_trade_price(code: str) -> float | None:
    """某标的最近一次成交价（网格锚点用；从未成交返回 None）。"""
    with db() as conn:
        row = conn.execute("SELECT price FROM trade WHERE code=? ORDER BY id DESC LIMIT 1",
                           (code,)).fetchone()
        return float(row["price"]) if row else None


def save_snapshot(snap_date: str, cash: float, market_value: float, total: float) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO asset_snapshot(snap_date,cash,market_value,total) VALUES(?,?,?,?) "
            "ON CONFLICT(snap_date) DO UPDATE SET cash=excluded.cash, market_value=excluded.market_value, total=excluded.total",
            (snap_date, cash, market_value, total),
        )


def list_snapshots(limit: int = 90) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute("SELECT * FROM asset_snapshot ORDER BY snap_date DESC LIMIT ?", (limit,)).fetchall()


# ---------- trial_ledger（试验台账） ----------

def add_trial(code: str, strategy: str, params: dict, metrics: dict,
              returns: list[float] | None = None, tag: str = "web_backtest") -> int:
    """登记一次回测试验；returns 只存最多 500 点，避免台账膨胀。"""
    ret_json = None
    if returns:
        vals = [float(x) for x in returns if x == x and abs(x) != float("inf")][-500:]
        ret_json = json.dumps(vals)
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO trial_ledger(code,strategy,params,metrics,returns,tag) VALUES(?,?,?,?,?,?)",
            (code, strategy, json.dumps(params, ensure_ascii=False, default=str),
             json.dumps(metrics, ensure_ascii=False, default=str), ret_json, tag),
        )
        return cur.lastrowid


def list_trials(limit: int = 50, strategy: str | None = None) -> list[sqlite3.Row]:
    with db() as conn:
        if strategy:
            return conn.execute(
                "SELECT * FROM trial_ledger WHERE strategy=? ORDER BY id DESC LIMIT ?",
                (strategy, limit)).fetchall()
        return conn.execute("SELECT * FROM trial_ledger ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def trial_count(strategy: str | None = None) -> int:
    with db() as conn:
        if strategy:
            row = conn.execute("SELECT COUNT(*) AS n FROM trial_ledger WHERE strategy=?",
                               (strategy,)).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS n FROM trial_ledger").fetchone()
        return int(row["n"])


def trial_return_series(strategy: str | None = None, limit: int = 30) -> list[list[float]]:
    """取台账中的日收益序列（供相关矩阵法估有效试验数）。"""
    rows = list_trials(limit, strategy)
    out = []
    for r in rows:
        if not r["returns"]:
            continue
        try:
            vals = json.loads(r["returns"])
        except json.JSONDecodeError:
            continue
        if vals:
            out.append([float(x) for x in vals])
    return out


# ---------- push_log ----------

def log_push(channel: str, title: str, content: str, status: str) -> None:
    with db() as conn:
        conn.execute("INSERT INTO push_log(channel,title,content,status) VALUES(?,?,?,?)",
                     (channel, title, content, status))


# ---------- 买入闸门审计 ----------

def add_buy_gate_log(code: str, price: float | None, shares: int | None, verdict: str,
                     reasons: list | None = None, gates: list | None = None,
                     metrics: dict | None = None, source: str = "cli",
                     note: str = "") -> int:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO buy_gate_log(code,price,shares,verdict,reasons,gates,metrics,source,note)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (code, price, shares, verdict,
             json.dumps(reasons or [], ensure_ascii=False),
             json.dumps(gates or [], ensure_ascii=False),
             json.dumps(metrics or {}, ensure_ascii=False),
             source, note))
        return cur.lastrowid


def list_buy_gate_log(limit: int = 50) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM buy_gate_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


# ---------- AI 会话（对话持久化） ----------

def create_ai_session(title: str = "") -> int:
    """新建一个 AI 会话，返回 id。"""
    with db() as conn:
        cur = conn.execute("INSERT INTO ai_session(title) VALUES(?)", (title,))
        return cur.lastrowid


def list_ai_sessions(limit: int = 50) -> list[sqlite3.Row]:
    """会话列表（含消息条数），按最近更新排序。"""
    with db() as conn:
        return conn.execute(
            "SELECT s.id, s.title, s.created_at, s.updated_at, "
            " (SELECT COUNT(*) FROM ai_message m WHERE m.session_id=s.id) AS msg_count "
            "FROM ai_session s ORDER BY s.updated_at DESC LIMIT ?", (limit,)).fetchall()


def update_ai_session_title(sid: int, title: str) -> None:
    with db() as conn:
        conn.execute("UPDATE ai_session SET title=? WHERE id=?", (title, sid))


def bump_ai_session(sid: int) -> None:
    with db() as conn:
        conn.execute("UPDATE ai_session SET updated_at=datetime('now','localtime') WHERE id=?", (sid,))


def list_ai_messages(sid: int, limit: int | None = None) -> list[sqlite3.Row]:
    """某会话的全部消息（旧→新）。limit 截取最近 N 条。"""
    with db() as conn:
        if limit:
            return conn.execute(
                "SELECT * FROM (SELECT * FROM ai_message WHERE session_id=? ORDER BY id DESC LIMIT ?) "
                "ORDER BY id", (sid, limit)).fetchall()
        return conn.execute(
            "SELECT * FROM ai_message WHERE session_id=? ORDER BY id", (sid,)).fetchall()


def add_ai_message(sid: int, role: str, content: str) -> None:
    """追加一条消息并刷新会话更新时间。"""
    with db() as conn:
        conn.execute("INSERT INTO ai_message(session_id, role, content) VALUES(?,?,?)",
                     (sid, role, content))
        conn.execute("UPDATE ai_session SET updated_at=datetime('now','localtime') WHERE id=?", (sid,))


def delete_ai_session(sid: int) -> None:
    """删除会话及其全部消息。"""
    with db() as conn:
        conn.execute("DELETE FROM ai_message WHERE session_id=?", (sid,))
        conn.execute("DELETE FROM ai_session WHERE id=?", (sid,))
