"""ETF 溢价率（IOPV）—— 买入闸门「2b」的数据层。

为什么需要它
------------
ETF 的二级市场价可以显著偏离净值，跨境（QDII / 港股通）类尤甚，常态溢价
3%~10%，极端时 20%+。溢价买入等于成交瞬间就先亏掉这块，之后能不能赚
完全取决于溢价是否回归——跟「这只 ETF 跟踪的资产好不好」毫无关系。
策略信号只看价格形态，天然看不见这一层，所以要在闸门里单独挡。

口径：自算，不取第三方字段
--------------------------
    premium = 现价 / IOPV - 1

东财同时给「折价率」（f402），但第三方符号约定历史上出现过正负颠倒。
所以本文只用 f2（现价）与 f441（IOPV 实时估值）自算，折价率仅作交叉校验：
两者符号相反才是对的（折价率 +0.25% ⇔ 溢价 -0.25%），同号则打 sign_conflict
标记留待排查，不静默采信任何一方。

双源：雪球优先，东财兜底
------------------------
IOPV 只有东财和雪球两家公开接口拿得到，两者都是批量查询（只查我们在意的
几只，比拉全市场 1000+ 行轻）。

- **雪球** `v5/stock/batch/quote.json?extend=detail`：返回 iopv 与 premium_rate，
  需先取 cookie；实测在本机（东财被风控期间）稳定可用，故列为首选。
- **东财** `qt/ulist.np/get`：本机时通时断，其列表接口 clist 更是被直接断连。
- 谁先成功谁就被记为下次的首选（`_pref`），避免每轮都先撞一次失败源。

  实测（2026-11-22）两源口径一致：
    513530 现价 1.491 / IOPV 1.4947 → 自算 -0.248%，雪球 premium_rate -0.25，
    东财 f402 折价率 +0.25（正号=折价，与溢价反号）。

失败策略：fail-open + 显式可见
------------------------------
取不到数据时**不抛异常、不阻塞扫描**，返回空 dict 并把原因记在 status()。
调用方据此放行信号，但必须在推送/页面上写明「本次未做溢价过滤」——
静默失效的闸门比没有闸门更危险：用户以为有保护，实际裸奔。
"""
from __future__ import annotations

import logging
import time

import requests

from app.datasource.akshare_source import sina_symbol

log = logging.getLogger(__name__)

# 同一接口的多个入口，前一个不可用就换下一个
_HOSTS = ("push2.eastmoney.com", "push2delay.eastmoney.com", "88.push2.eastmoney.com")
_PATH = "/api/qt/ulist.np/get"
_UT = "bd1d9ddb04089700cf9c27f6f7426281"
_FIELDS = "f2,f12,f14,f402,f441"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")
_HEADERS = {"User-Agent": _UA, "Referer": "https://quote.eastmoney.com/"}

# 雪球：批量行情 + extend=detail 才带 iopv；需先访问首页拿 cookie
_XQ_HOST = "stock.xueqiu.com"
_XQ_PATH = "/v5/stock/batch/quote.json"
_XQ_HEADERS = {"User-Agent": _UA, "Referer": "https://xueqiu.com/",
               "Accept": "application/json"}
_XQ_COOKIE_TTL = 1800.0
_xq = {"session": None, "ts": 0.0, "direct": None}

DEFAULT_TTL = 120.0          # 缓存秒数；盘中轮询本身是 5 分钟一次
_BATCH = 40                  # 单次批量查询的代码数上限

# 溢价率合理区间：超过 ±30% 的一律视为脏数据（净值单位错位 / 停牌前旧值 /
# 接口字段变更）。宁可少拦一只，不可因脏值误杀全部 ETF 信号。
_MAX_ABS_PREMIUM = 0.30
_IOPV_RANGE = (0.05, 5000.0)   # 挡掉 f441 返回份额数（如 -117559862）那类脏值

_cache: dict = {"ts": 0.0, "data": {}, "error": None}


def secid(code: str) -> str:
    """东财 secid：沪市 1.xxxxxx、深市 0.xxxxxx（与新浪 sh/sz 前缀同源）。"""
    return ("1." if sina_symbol(code).startswith("sh") else "0.") + code


def _parse(payload: dict) -> dict[str, dict]:
    """东财 JSON（data.diff）→ {code: {...}}。逐行校验，脏行直接丢弃。"""
    rows = ((payload or {}).get("data") or {}).get("diff") or []
    if isinstance(rows, dict):                 # 某些接口返回 {index: row} 形式
        rows = list(rows.values())
    out: dict[str, dict] = {}
    for r in rows:
        code = str(r.get("f12") or "").strip()
        if not code:
            continue
        try:
            price = float(r.get("f2"))
            iopv = float(r.get("f441"))
        except (TypeError, ValueError):
            continue                      # "-" / None / 空串 → 该行无估值
        if price <= 0 or not (_IOPV_RANGE[0] <= iopv <= _IOPV_RANGE[1]):
            continue
        item = _build(code, str(r.get("f14") or ""), price, iopv, r.get("f402"))
        if item:
            out[code] = item
    return out


def _build(code: str, name: str, price, iopv, disc=None) -> dict | None:
    """校验并组装一条记录；越界/异常返回 None（宁可少拦一只，不误杀全部）。"""
    try:
        price, iopv = float(price), float(iopv)
    except (TypeError, ValueError):
        return None
    if price <= 0 or not (_IOPV_RANGE[0] <= iopv <= _IOPV_RANGE[1]):
        return None
    premium = price / iopv - 1.0
    if abs(premium) > _MAX_ABS_PREMIUM:
        return None
    item = {"code": code, "name": name, "price": price, "iopv": iopv, "premium": premium}
    # 交叉校验：折价率与溢价必须反号。只打标记不打日志——若数据源整体
    # 改了符号约定，全市场都会冲突，逐条 WARN 等于刷屏。
    if isinstance(disc, (int, float)) and abs(premium) > 0.005:
        if (float(disc) > 0) == (premium > 0):
            item["sign_conflict"] = True
    return item


def _get(host: str, codes: list[str], timeout: float, direct: bool = False):
    """单次批量请求。direct=True 时绕开环境代理——本机沙箱代理会直接断连
    东财，而真实网络是通的；先按系统配置走，失败再直连一次兜底。"""
    params = {"fltt": "2", "invt": "2", "ut": _UT, "fields": _FIELDS,
              "secids": ",".join(secid(c) for c in codes)}
    url = f"https://{host}{_PATH}"
    if not direct:
        return requests.get(url, params=params, headers=_HEADERS, timeout=timeout)
    s = requests.Session()
    s.trust_env = False
    try:
        return s.get(url, params=params, headers=_HEADERS, timeout=timeout)
    finally:
        s.close()


def _fetch_em(codes: list[str], timeout: float) -> tuple[dict[str, dict], str | None]:
    """东财批量查询；host 轮换 + 代理兜底，任一 host 拿全了即返回。"""
    err = None
    chunks = [codes[i:i + _BATCH] for i in range(0, len(codes), _BATCH)]
    for host in _HOSTS:
        for direct in (False, True):
            try:
                got: dict[str, dict] = {}
                for ch in chunks:
                    r = _get(host, ch, timeout, direct)
                    if r.status_code != 200:
                        raise RuntimeError(f"HTTP {r.status_code}")
                    got.update(_parse(r.json()))
                if got:
                    return got, None
                err = f"{host} 返回空数据（字段口径可能已变）"
            except Exception as e:                   # noqa: BLE001 网络异常一律降级
                err = f"{host}{'(直连)' if direct else ''} {type(e).__name__}: {e}"
    return {}, err


def _xq_symbol(code: str) -> str:
    """雪球代码：沪市 SH513530、深市 SZ159740。"""
    return ("SH" if sina_symbol(code).startswith("sh") else "SZ") + code


def _xq_session(direct: bool, timeout: float) -> requests.Session:
    """复用 cookie 的会话；过期或指定方式变化时重建。

    雪球批量接口不带头部 cookie 会返回 4xx，所以建会话时先访问首页预热。
    预热失败不抛——让真正的请求去暴露问题，免得把网络抖动当成致命错误。
    """
    cached = _xq["session"]
    expired = time.time() - _xq["ts"] > _XQ_COOKIE_TTL
    if cached is None or expired or _xq["direct"] != direct:
        sess = requests.Session()
        sess.trust_env = not direct
        sess.headers.update(_XQ_HEADERS)
        try:
            sess.get("https://xueqiu.com/", timeout=timeout)
        except Exception:                       # noqa: BLE001 预热失败留给正式请求报错
            pass
        _xq.update(session=sess, ts=time.time(), direct=direct)
        return sess
    return cached


def _invalidate_xq() -> None:
    """丢弃 cookie（可能已过期），下次重建。"""
    _xq.update(session=None, ts=0.0)


def _parse_xq(payload: dict) -> dict[str, dict]:
    """雪球 batch JSON → {code: {...}}。个股 iopv 为 None，会被 _build 丢掉。"""
    items = ((payload or {}).get("data") or {}).get("items") or []
    out: dict[str, dict] = {}
    for it in items:
        q = (it or {}).get("quote") or {}
        code = str(q.get("symbol") or "")[-6:]
        if not code.isdigit():
            continue
        # 不传 premium_rate 做交叉校验：雪球这一列本身就是溢价率（与自算同号），
        # 而 _build 的 disc 形参约定的是折价率（正=折价），传进去会误报符号冲突。
        item = _build(code, str(q.get("name") or ""), q.get("current"), q.get("iopv"))
        if item:
            item["src"] = "xueqiu"
            out[code] = item
    return out


def _fetch_xq(codes: list[str], timeout: float) -> tuple[dict[str, dict], str | None]:
    """雪球批量查询；先按系统网络配置走，失败再直连。"""
    err = None
    for direct in (False, True):
        try:
            sess = _xq_session(direct, timeout)
            got: dict[str, dict] = {}
            for ch in [codes[i:i + _BATCH] for i in range(0, len(codes), _BATCH)]:
                params = [("symbol", _xq_symbol(c)) for c in ch] + [("extend", "detail")]
                r = sess.get(f"https://{_XQ_HOST}{_XQ_PATH}", params=params, timeout=timeout)
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                got.update(_parse_xq(r.json()))
            if got:
                return got, None
            err = "雪球返回空数据"
        except Exception as e:                  # noqa: BLE001 网络异常一律降级
            err = f"雪球{'(直连)' if direct else ''} {type(e).__name__}: {e}"
        _invalidate_xq()                        # 失败后重建 cookie 再试直连
    return {}, err


# 源优先级：上次成功的排前面，避免每轮都先撞一次已知失败的源
_pref = {"name": "xueqiu"}


def _fetch_once(codes: list[str], timeout: float) -> tuple[dict[str, dict], str | None]:
    """双源调度：先优选源，失败换另一个。两源都挂才返回空 + 合并后的原因。"""
    sources = [("xueqiu", _fetch_xq), ("eastmoney", _fetch_em)]
    sources.sort(key=lambda x: x[0] != _pref["name"])
    errs = []
    for name, fn in sources:
        try:
            data, err = fn(codes, timeout)
        except Exception as e:                  # noqa: BLE001 保一层，绝不让闸门拖垮扫描
            data, err = {}, f"{type(e).__name__}: {e}"
        if data:
            _pref["name"] = name
            return data, None
        errs.append(f"{name}: {err}")
    return {}, " | ".join(errs)


def fetch(codes: list[str], ttl: float | None = None,
          force: bool = False, timeout: float = 5.0) -> dict[str, dict]:
    """取指定 ETF 的溢价，返回 {code: {...}}（无数据的代码缺键）。

    缓存未过期且非 force 时直接命中，不产生网络请求。
    """
    codes = [c for c in dict.fromkeys(codes or []) if c]
    if not codes:
        return {}
    ttl = DEFAULT_TTL if ttl is None else float(ttl)
    now = time.time()
    # 按时间戳判过期，而不是按「有没有数据」——数据源挂掉时若按数据判，
    # 每次调用都会重试，一轮扫描白等 3 个 host × timeout。失败也要冷却。
    stale = (now - _cache["ts"] > ttl) or (_cache["ts"] == 0.0)
    if force or stale:
        data, err = _fetch_once(codes, timeout)
        # 失败时保留上一轮的数据（比空更好），时间戳照样推进 → 冷却期内不重试
        if data:
            _cache.update(ts=now, data=data, error=None)
        else:
            _cache.update(ts=now, error=err)
            log.warning("ETF 溢价数据获取失败，%d 秒内不再重试：%s", int(ttl), err)
    d = _cache["data"]
    want = set(codes)
    return {c: v for c, v in d.items() if c in want}


def premium_of(code: str, ttl: float | None = None) -> dict | None:
    """单只 ETF 的溢价信息；取不到返回 None（调用方应 fail-open）。"""
    return fetch([code], ttl=ttl).get(code)


def status() -> dict:
    """当前缓存状态，用于页面/推送里如实告知「这次到底有没有做溢价过滤」。"""
    return {
        "available": bool(_cache["data"]),
        "error": _cache["error"],
        "ts": _cache["ts"],
        "count": len(_cache["data"]),
    }


def reset() -> None:
    """清空缓存与会话状态（测试与强制刷新用）。"""
    _cache.update(ts=0.0, data={}, error=None)
    _xq.update(session=None, ts=0.0, direct=None)
    _pref["name"] = "xueqiu"


# 跨境（QDII / 港股通）ETF 名称关键词。仅用于 `premium.only_cross_border`
# 开关为 true 时缩小检查范围——代码段无法可靠区分跨境与境内 ETF。
_CROSS_BORDER_KW = (
    "港股", "恒生", "恒指", "H股", "中概", "海外", "全球", "国际",
    "纳指", "纳斯达克", "标普", "道琼斯", "美国", "日本", "德国", "法国",
    "东南亚", "亚太", "越南", "沙特", "印度", "欧洲", "新兴市场",
)


def is_cross_border(name: str, code: str = "") -> bool:
    """按名称粗判是否跨境 ETF（名称比代码段可靠）。"""
    text = (name or "").upper()
    return any(k.upper() in text for k in _CROSS_BORDER_KW)
