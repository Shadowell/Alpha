"""A 股短线打板实时数据聚合服务（同花顺直连 + 东财极速四池 + Tushare/PG 双保险降级）。

设计约束：
- 同花顺 ``hexin-v`` 通过模块级懒加载 ``py_mini_racer.MiniRacer()`` + ``threading.Lock``
  保证线程安全，生成失败时允许重建实例一次；
- 所有外部 HTTP 请求均使用 ``httpx.AsyncClient(trust_env=False, timeout=...)`` 硬超时；
- HTML 表格一律用 ``BeautifulSoup(..., "lxml")``（不可用时退回 ``"html.parser"``）解析，
  严禁使用 ``pd.read_html``；
- 所有浮点数经 ``NaN``/``Inf`` 清洗，避免非法 JSON 破坏前端渲染；
- 上游异常或休市无数据时自动降级至 Tushare THS（需显式配置 Token 且启用）
  与本地 PostgreSQL（``moneyflow_daily`` / ``limit_board_daily`` / ``kline_daily`` /
  ``kline_daily_extras`` / ``symbol_names``）。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import os
import re
import threading
from collections.abc import Mapping
from typing import Any

import httpx
from bs4 import BeautifulSoup

from app.services.market_session import build_session_payload
from app.services.perf_cache import PERF_CACHE
from app.services.pg_pool import active_search_path, resolve_database_url
from app.services.pg_reader import open_readonly, table_exists
from app.services.time_utils import now_cn

log = logging.getLogger("realtime_daban")

# ─── 常量与 URL ───────────────────────────────────────────────────

THS_BIG_DEAL_URL = (
    "http://data.10jqka.com.cn/funds/ddzz/order/desc/page/1/ajax/1/free/1/"
)
THS_STOCK_FLOW_URL = (
    "http://data.10jqka.com.cn/funds/ggzjl/field/zjjlr/order/desc/page/1/ajax/1/free/1/"
)
THS_CONCEPT_FLOW_URL = (
    "http://data.10jqka.com.cn/funds/gnzjl/field/tradezdf/order/desc/page/1/ajax/1/free/1/"
)
THS_INDUSTRY_FLOW_URL = (
    "http://data.10jqka.com.cn/funds/hyzjl/field/tradezdf/order/desc/page/1/ajax/1/free/1/"
)

EM_POOL_UT = "7eea3edcaed734bea9cbfc24409ed989"
EM_POOL_BASE_URL = "https://push2ex.eastmoney.com"
EM_CHANGES_URL = "https://push2ex.eastmoney.com/getAllStockChanges"
EM_ORDERBOOK_URL = "https://push2.eastmoney.com/api/qt/stock/get"
EM_ORDERBOOK_UT = "fa5fd1943c7b386f172d6893dbfba10b"
EM_ORDERBOOK_FIELDS = (
    "f43,f44,f45,f46,f47,f48,f49,f50,f51,f52,f57,f58,f60,"
    "f161,f168,f170,f191,f192,f137,f193,f140,f143,"
    "f19,f20,f17,f18,f15,f16,f13,f14,f11,f12,"
    "f39,f40,f37,f38,f35,f36,f33,f34,f31,f32"
)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_BROAD_CONCEPT_KEYWORDS: tuple[str, ...] = (
    "融资融券",
    "深股通",
    "沪股通",
    "MSCI",
    "标普道琼斯",
    "富时罗素",
    "转融券",
    "同花顺漂亮100",
    "证金持股",
)

_ALERT_TYPE_MAP: dict[int, tuple[str, str]] = {
    4: ("封涨停板", "bull"),
    16: ("打开涨停板", "bear"),
    8193: ("火箭发射", "bull"),
    8201: ("大笔买入", "bull"),
    64: ("有大买盘", "bull"),
    8207: ("竞价上涨", "bull"),
    8194: ("快速反弹", "bull"),
    8: ("高台跳水", "bear"),
    8202: ("大笔卖出", "bear"),
    32: ("有大卖盘", "bear"),
}

_ALERT_TYPES_QUERY = "4,16,8193,8201,64,8207,8194,8,8202,32"

_SYMBOL_6_RE = re.compile(r"\d{6}")
_AMOUNT_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*(万亿|亿|万|元)?$")

_UNIT_TO_YUAN: dict[str, float] = {
    "yuan": 1.0,
    "元": 1.0,
    "wan": 1e4,
    "万": 1e4,
    "yi": 1e8,
    "亿": 1e8,
    "万亿": 1e12,
}

# ─── 线程安全同花顺 hexin-v 生成器 ───────────────────────────────

_THS_LOCK = threading.Lock()
_THS_CTX: Any = None
_THS_JS_SOURCE: str | None = None


def _load_ths_js_source() -> str:
    global _THS_JS_SOURCE
    if _THS_JS_SOURCE is None:
        from akshare.stock_feature.stock_fund_flow import _get_file_content_ths

        _THS_JS_SOURCE = _get_file_content_ths("ths.js")
    return _THS_JS_SOURCE


def _build_ths_ctx() -> Any:
    import py_mini_racer

    ctx = py_mini_racer.MiniRacer()
    ctx.eval(_load_ths_js_source())
    return ctx


def _generate_hexin_v() -> str:
    """线程安全生成同花顺 ``hexin-v`` 令牌；失败时允许重建 MiniRacer 实例一次。"""
    global _THS_CTX
    with _THS_LOCK:
        for attempt in range(2):
            try:
                if _THS_CTX is None or attempt == 1:
                    _THS_CTX = _build_ths_ctx()
                token = _THS_CTX.call("v")
                if token:
                    return str(token)
            except Exception as exc:  # noqa: BLE001 — V8 上下文异常时重建重试一次
                log.warning(
                    "THS hexin-v generation failed (attempt=%d): %s",
                    attempt + 1,
                    type(exc).__name__,
                )
                _THS_CTX = None
                if attempt == 1:
                    raise
    raise RuntimeError("THS hexin-v token is empty")


def _http_timeout() -> httpx.Timeout:
    return httpx.Timeout(connect=2.0, read=4.5, write=2.0, pool=2.0)


def _ths_headers(hexin_v: str, referer: str = "http://data.10jqka.com.cn/funds/hyzjl/") -> dict[str, str]:
    return {
        "Accept": "text/html, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Host": "data.10jqka.com.cn",
        "Referer": referer,
        "User-Agent": _BROWSER_UA,
        "X-Requested-With": "XMLHttpRequest",
        "hexin-v": hexin_v,
    }


def _em_headers(referer: str = "https://quote.eastmoney.com/") -> dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": referer,
        "User-Agent": _BROWSER_UA,
    }


# ─── 通用清洗与中文金额/时间解析工具 ─────────────────────────────


def _clean_float(value: Any, ndigits: int | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text in {"-", "--", "N/A", "nan", "NaN", "None"}:
            return None
        value = text.replace(",", "")
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, ndigits) if ndigits is not None else num


def _clean_int(value: Any) -> int | None:
    num = _clean_float(value)
    if num is None:
        return None
    return int(round(num))


def _sanitize_json(obj: Any) -> Any:
    """递归消除 NaN/Inf/datetime 等非标准 JSON 值。"""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, (dt.datetime, dt.date)):
        return obj.isoformat()
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_sanitize_json(v) for v in obj]
    item_fn = getattr(obj, "item", None)
    if callable(item_fn):
        try:
            return _sanitize_json(item_fn())
        except Exception:
            pass
    return str(obj)


def parse_cn_amount(
    raw: Any,
    *,
    target_unit: str = "yi",
    default_unit: str = "yuan",
    ndigits: int = 4,
) -> float | None:
    """解析中文金额字符串（如 ``75.10亿`` / ``-1.2亿`` / ``8500万`` / ``12345`` / ``--``）。

    ``default_unit`` 决定无单位后缀时的解释单位（``"yuan"`` / ``"wan"`` / ``"yi"``），
    ``target_unit`` 决定输出单位。无法解析或非有限值时返回 ``None``。
    """
    if raw is None or isinstance(raw, bool):
        return None
    target_scale = _UNIT_TO_YUAN.get(target_unit)
    default_scale = _UNIT_TO_YUAN.get(default_unit)
    if target_scale is None or default_scale is None:
        raise ValueError(f"Unsupported unit: target={target_unit!r}, default={default_unit!r}")

    if isinstance(raw, (int, float)):
        num = float(raw)
        if not math.isfinite(num):
            return None
        return round((num * default_scale) / target_scale, ndigits)

    text = str(raw).strip().replace(",", "").replace(" ", "")
    if not text or text in {"-", "--", "---", "N/A", "nan", "NaN", "None"}:
        return None
    match = _AMOUNT_RE.fullmatch(text)
    if match is None:
        return None
    num = float(match.group(1))
    if not math.isfinite(num):
        return None
    unit_suffix = match.group(2)
    src_scale = _UNIT_TO_YUAN[unit_suffix] if unit_suffix else default_scale
    value = (num * src_scale) / target_scale
    return round(value, ndigits) if math.isfinite(value) else None


def parse_pct(raw: Any, *, ndigits: int = 2) -> float | None:
    """解析涨跌幅/换手率百分比（如 ``"7.86%"`` -> ``7.86``，``"--"`` -> ``None``）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return _clean_float(raw, ndigits)
    text = str(raw).strip().replace(",", "").replace("%", "")
    return _clean_float(text, ndigits)


def format_em_time(raw: Any) -> str:
    """将东财整数时间（如 ``92500`` / ``145517``）格式化为 ``"HH:MM:SS"``。"""
    if raw is None or raw == "" or raw == "-":
        return ""
    if isinstance(raw, str) and ":" in raw:
        return raw.strip()[:8]
    val = _clean_int(raw)
    if val is None or val <= 0:
        return ""
    text = f"{val:06d}"
    if len(text) > 6:
        text = text[-6:]
    return f"{text[0:2]}:{text[2:4]}:{text[4:6]}"


def _normalize_symbol_6(raw: Any) -> str:
    text = str(raw or "").strip()
    match = _SYMBOL_6_RE.search(text)
    return match.group(0) if match else ""


def _date_to_yyyymmdd(value: str | None) -> str:
    if not value:
        return now_cn().strftime("%Y%m%d")
    compact = str(value).strip().replace("-", "").replace("/", "")
    if len(compact) == 8 and compact.isdigit():
        return compact
    return now_cn().strftime("%Y%m%d")


def _yyyymmdd_to_iso(value: str | None) -> str:
    compact = str(value or "").strip().replace("-", "").replace("/", "")
    if len(compact) == 8 and compact.isdigit():
        return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
    return now_cn().date().isoformat()


def _is_broad_concept(name: str, company_num: int | None) -> bool:
    if company_num is not None and company_num > 400:
        return True
    cleaned = str(name or "").strip()
    return any(kw in cleaned for kw in _BROAD_CONCEPT_KEYWORDS)


def _is_limit_up_by_pct(symbol: str, name: str, pct_chg: float | None) -> bool:
    if pct_chg is None:
        return False
    upper_name = str(name or "").upper()
    if "ST" in upper_name:
        return pct_chg >= 4.7
    if symbol.startswith(("8", "4", "92")):
        return pct_chg >= 29.5
    if symbol.startswith(("300", "301", "688", "689")):
        return pct_chg >= 19.5
    return pct_chg >= 9.7


def _parse_soup_table_rows(html: str) -> list[list[str]]:
    """使用 BeautifulSoup 解析首个 ``<table>`` 的 tbody 行文本列表（严禁 pd.read_html）。"""
    if not html or "<table" not in html.lower():
        return []
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:  # noqa: BLE001 — lxml 不可用时退回标准库 html.parser
        soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if table is None:
        return []
    tbody = table.find("tbody") or table
    rows: list[list[str]] = []
    for tr in tbody.find_all("tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if cells:
            rows.append(cells)
    return rows


# ─── 可选 Tushare THS 短超时辅助 ─────────────────────────────────


def _tushare_enabled() -> bool:
    flag = os.getenv("ENABLE_TUSHARE", "true").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    return bool(os.getenv("TUSHARE_TOKEN", "").strip())


def _call_tushare_sync(api_name: str, **kwargs: Any) -> Any:
    import tushare as ts

    token = os.getenv("TUSHARE_TOKEN", "").strip()
    if not token:
        return None
    pro = ts.pro_api(token)
    fn = getattr(pro, api_name, None)
    if not callable(fn):
        return None
    return fn(**kwargs)


async def _fetch_tushare_records(
    api_name: str,
    *,
    timeout_seconds: float = 3.5,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    if not _tushare_enabled():
        return []
    try:
        df = await asyncio.wait_for(
            asyncio.to_thread(_call_tushare_sync, api_name, **kwargs),
            timeout=timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 — 可选兜底失败静默降级
        log.debug("Tushare %s fallback skipped: %s", api_name, type(exc).__name__)
        return []
    if df is None or getattr(df, "empty", True):
        return []
    try:
        return [dict(row) for row in df.to_dict(orient="records")]
    except Exception:
        return []


async def _fetch_kpl_concept_zt_map() -> dict[str, int]:
    """短缓存读取 Tushare ``kpl_concept`` 涨停家数映射；不可用时返回空字典。"""
    if not _tushare_enabled():
        return {}
    cache_key = ("daban_kpl_concept", now_cn().strftime("%Y%m%d"))
    cached = PERF_CACHE.get(cache_key)
    if cached is not None:
        return cached
    records = await _fetch_tushare_records("kpl_concept", trade_date=now_cn().strftime("%Y%m%d"))
    mapping: dict[str, int] = {}
    for row in records:
        name = str(row.get("name") or "").strip()
        z_t_num = _clean_int(row.get("z_t_num"))
        if name and z_t_num is not None:
            mapping[name] = z_t_num
    PERF_CACHE.set(cache_key, mapping, ttl=60.0)
    return mapping


# ─── 同花顺 HTML 解析器（纯函数，便于单测） ──────────────────────


def parse_ths_big_deals_html(html: str, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = _parse_soup_table_rows(html)
    items: list[dict[str, Any]] = []
    for cells in rows:
        if len(cells) < 8:
            continue
        symbol = _normalize_symbol_6(cells[1])
        if not symbol:
            continue
        side_raw = cells[6].strip()
        if "买" in side_raw:
            direction = "buy"
            direction_label = "买盘"
        elif "卖" in side_raw:
            direction = "sell"
            direction_label = "卖盘"
        else:
            direction = "neutral"
            direction_label = side_raw or "中性盘"
        amount_wan = parse_cn_amount(cells[5], target_unit="wan", default_unit="wan", ndigits=2)
        items.append(
            {
                "time": cells[0].strip(),
                "symbol": symbol,
                "name": cells[2].strip(),
                "price": _clean_float(cells[3], 2),
                "volume": _clean_int(cells[4].replace(",", "")),
                "amount_wan": amount_wan,
                "amount_yi": round(amount_wan / 1e4, 4) if amount_wan is not None else None,
                "direction": direction,
                "direction_label": direction_label,
                "pct_chg": parse_pct(cells[7], ndigits=2),
            }
        )
        if len(items) >= limit:
            break
    return items


def parse_ths_stock_flows_html(html: str, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = _parse_soup_table_rows(html)
    items: list[dict[str, Any]] = []
    for idx, cells in enumerate(rows, start=1):
        if len(cells) < 10:
            continue
        symbol = _normalize_symbol_6(cells[1])
        if not symbol:
            continue
        name = cells[2].strip()
        pct_chg = parse_pct(cells[4], ndigits=2)
        items.append(
            {
                "rank": _clean_int(cells[0]) or idx,
                "symbol": symbol,
                "name": name,
                "price": _clean_float(cells[3], 2),
                "pct_chg": pct_chg,
                "turnover_rate": parse_pct(cells[5], ndigits=2),
                "inflow_yi": parse_cn_amount(cells[6], target_unit="yi", default_unit="yuan", ndigits=4),
                "outflow_yi": parse_cn_amount(cells[7], target_unit="yi", default_unit="yuan", ndigits=4),
                "net_yi": parse_cn_amount(cells[8], target_unit="yi", default_unit="yuan", ndigits=4),
                "amount_yi": parse_cn_amount(cells[9], target_unit="yi", default_unit="yuan", ndigits=4),
                "is_limit_up": _is_limit_up_by_pct(symbol, name, pct_chg),
            }
        )
        if len(items) >= limit:
            break
    return items


def parse_ths_board_flows_html(
    html: str,
    *,
    limit: int = 25,
    filter_broad: bool = False,
    zt_map: Mapping[str, int] | None = None,
) -> list[dict[str, Any]]:
    rows = _parse_soup_table_rows(html)
    items: list[dict[str, Any]] = []
    for cells in rows:
        if len(cells) < 10:
            continue
        name = cells[1].strip()
        if not name:
            continue
        company_num = _clean_int(cells[7])
        if filter_broad and _is_broad_concept(name, company_num):
            continue
        item: dict[str, Any] = {
            "name": name,
            "pct_chg": parse_pct(cells[3], ndigits=2),
            "inflow_yi": parse_cn_amount(cells[4], target_unit="yi", default_unit="yi", ndigits=2),
            "outflow_yi": parse_cn_amount(cells[5], target_unit="yi", default_unit="yi", ndigits=2),
            "net_yi": parse_cn_amount(cells[6], target_unit="yi", default_unit="yi", ndigits=2),
            "company_num": company_num,
            "leader": cells[8].strip(),
            "leader_pct_chg": parse_pct(cells[9], ndigits=2),
        }
        if filter_broad:
            item["zt_num"] = zt_map.get(name) if zt_map else None
        items.append(item)
        if len(items) >= limit:
            break
    return items


# ─── HTTP 拉取辅助 ────────────────────────────────────────────────


async def _fetch_ths_html(url: str, *, client: httpx.AsyncClient | None = None) -> str:
    hexin_v = await asyncio.to_thread(_generate_hexin_v)
    headers = _ths_headers(hexin_v)
    if client is not None:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        return resp.text
    async with httpx.AsyncClient(trust_env=False, timeout=_http_timeout()) as c:
        resp = await c.get(url, headers=headers)
        resp.raise_for_status()
        return resp.text


# ─── 本地 PostgreSQL 降级查询 ─────────────────────────────────────


def _pg_latest_trade_date(dsn: str | None) -> str | None:
    """查询本地 PG ``limit_board_daily`` 或 ``kline_daily`` 最新交易日（YYYYMMDD）。"""
    resolved = resolve_database_url(dsn)
    try:
        with open_readonly(resolved, dict_rows=True) as conn:
            for table_name in ("limit_board_daily", "kline_daily", "moneyflow_daily"):
                if not table_exists(conn, table_name):
                    continue
                row = conn.execute(f"SELECT MAX(trade_date) AS d FROM {table_name}").fetchone()
                raw_date = row.get("d") if row else None
                if raw_date:
                    compact = str(raw_date).replace("-", "").replace("/", "")[:8]
                    if len(compact) == 8 and compact.isdigit():
                        return compact
    except Exception as exc:  # noqa: BLE001
        log.debug("PG latest trade date lookup failed: %s", type(exc).__name__)
    return None


def _pg_fallback_big_deals(dsn: str | None, limit: int = 30) -> list[dict[str, Any]]:
    resolved = resolve_database_url(dsn)
    cap = min(max(int(limit), 1), 30)
    try:
        with open_readonly(resolved, dict_rows=True) as conn:
            if not table_exists(conn, "moneyflow_daily"):
                return []
            latest = conn.execute("SELECT MAX(trade_date) AS d FROM moneyflow_daily").fetchone()
            td = latest.get("d") if latest else None
            if not td:
                return []
            has_names = table_exists(conn, "symbol_names")
            has_kline = table_exists(conn, "kline_daily")
            name_join = "LEFT JOIN symbol_names sn ON sn.symbol = m.symbol" if has_names else ""
            name_col = "COALESCE(sn.name, m.symbol) AS name" if has_names else "m.symbol AS name"
            price_join = (
                "LEFT JOIN kline_daily k ON k.symbol = m.symbol AND k.trade_date = m.trade_date"
                if has_kline
                else ""
            )
            price_col = "k.close AS price, k.volume AS volume" if has_kline else "NULL::double precision AS price, NULL::double precision AS volume"
            rows = conn.execute(
                f"""
                SELECT m.trade_date, m.symbol, {name_col}, {price_col},
                       ((COALESCE(m.buy_elg_amount, 0) - COALESCE(m.sell_elg_amount, 0))
                        + (COALESCE(m.buy_lg_amount, 0) - COALESCE(m.sell_lg_amount, 0))) AS big_net_yuan
                FROM moneyflow_daily m
                {name_join}
                {price_join}
                WHERE m.trade_date = %s
                ORDER BY ABS(
                    (COALESCE(m.buy_elg_amount, 0) - COALESCE(m.sell_elg_amount, 0))
                    + (COALESCE(m.buy_lg_amount, 0) - COALESCE(m.sell_lg_amount, 0))
                ) DESC
                LIMIT %s
                """,
                (td, cap),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning("PG fallback big deals failed: %s", type(exc).__name__)
        return []

    items: list[dict[str, Any]] = []
    for row in rows:
        big_net = _clean_float(row.get("big_net_yuan")) or 0.0
        abs_wan = round(abs(big_net) / 1e4, 2)
        if big_net > 0:
            direction, label = "buy", "买盘"
        elif big_net < 0:
            direction, label = "sell", "卖盘"
        else:
            direction, label = "neutral", "中性盘"
        items.append(
            {
                "time": f"{row['trade_date']} 收盘",
                "symbol": _normalize_symbol_6(row.get("symbol")),
                "name": str(row.get("name") or row.get("symbol") or ""),
                "price": _clean_float(row.get("price"), 2),
                "volume": _clean_int(row.get("volume")),
                "amount_wan": abs_wan,
                "amount_yi": round(abs_wan / 1e4, 4),
                "direction": direction,
                "direction_label": label,
                "pct_chg": None,
            }
        )
    return items


def _pg_fallback_stock_flows(dsn: str | None, limit: int = 50) -> list[dict[str, Any]]:
    resolved = resolve_database_url(dsn)
    try:
        with open_readonly(resolved, dict_rows=True) as conn:
            if not table_exists(conn, "moneyflow_daily"):
                return []
            latest = conn.execute("SELECT MAX(trade_date) AS d FROM moneyflow_daily").fetchone()
            td = latest.get("d") if latest else None
            if not td:
                return []
            has_names = table_exists(conn, "symbol_names")
            has_kline = table_exists(conn, "kline_daily")
            has_extras = table_exists(conn, "kline_daily_extras")
            name_join = "LEFT JOIN symbol_names sn ON sn.symbol = m.symbol" if has_names else ""
            name_col = "COALESCE(sn.name, m.symbol) AS name" if has_names else "m.symbol AS name"
            kline_join = (
                "LEFT JOIN kline_daily k ON k.symbol = m.symbol AND k.trade_date = m.trade_date"
                if has_kline
                else ""
            )
            kline_col = "k.close AS price, k.amount AS amount_yuan" if has_kline else "NULL::double precision AS price, NULL::double precision AS amount_yuan"
            extras_join = (
                "LEFT JOIN kline_daily_extras e ON e.symbol = m.symbol AND e.trade_date = m.trade_date"
                if has_extras
                else ""
            )
            extras_col = "e.turnover_rate AS turnover_rate" if has_extras else "NULL::double precision AS turnover_rate"
            rows = conn.execute(
                f"""
                SELECT m.symbol, {name_col}, {kline_col}, {extras_col},
                       (COALESCE(m.buy_elg_amount, 0) + COALESCE(m.buy_lg_amount, 0)) AS inflow_yuan,
                       (COALESCE(m.sell_elg_amount, 0) + COALESCE(m.sell_lg_amount, 0)) AS outflow_yuan,
                       ((COALESCE(m.buy_elg_amount, 0) - COALESCE(m.sell_elg_amount, 0))
                        + (COALESCE(m.buy_lg_amount, 0) - COALESCE(m.sell_lg_amount, 0))) AS net_yuan
                FROM moneyflow_daily m
                {name_join}
                {kline_join}
                {extras_join}
                WHERE m.trade_date = %s
                ORDER BY net_yuan DESC
                LIMIT %s
                """,
                (td, max(int(limit), 1)),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning("PG fallback stock flows failed: %s", type(exc).__name__)
        return []

    items: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        symbol = _normalize_symbol_6(row.get("symbol"))
        inflow = _clean_float(row.get("inflow_yuan"))
        outflow = _clean_float(row.get("outflow_yuan"))
        net = _clean_float(row.get("net_yuan"))
        amount = _clean_float(row.get("amount_yuan"))
        items.append(
            {
                "rank": idx,
                "symbol": symbol,
                "name": str(row.get("name") or symbol),
                "price": _clean_float(row.get("price"), 2),
                "pct_chg": None,
                "turnover_rate": _clean_float(row.get("turnover_rate"), 2),
                "inflow_yi": round(inflow / 1e8, 4) if inflow is not None else None,
                "outflow_yi": round(outflow / 1e8, 4) if outflow is not None else None,
                "net_yi": round(net / 1e8, 4) if net is not None else None,
                "amount_yi": round(amount / 1e8, 4) if amount is not None else None,
                "is_limit_up": False,
            }
        )
    return items


def _pg_fallback_board_flows(
    dsn: str | None,
    *,
    group_by: str,
    limit: int = 25,
) -> list[dict[str, Any]]:
    col = "theme" if group_by == "concept" else "industry"
    resolved = resolve_database_url(dsn)
    try:
        with open_readonly(resolved, dict_rows=True) as conn:
            if not table_exists(conn, "limit_board_daily"):
                return []
            latest = conn.execute("SELECT MAX(trade_date) AS d FROM limit_board_daily").fetchone()
            td = latest.get("d") if latest else None
            if not td:
                return []
            rows = conn.execute(
                f"""
                SELECT symbol, name, {col} AS grp, pct_chg, amount, limit_flag, limit_times
                FROM limit_board_daily
                WHERE trade_date = %s AND {col} IS NOT NULL AND TRIM({col}) <> ''
                """,
                (td,),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning("PG fallback %s flows failed: %s", group_by, type(exc).__name__)
        return []

    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grp_name = str(row.get("grp") or "").strip()
        if not grp_name:
            continue
        if group_by == "concept" and _is_broad_concept(grp_name, None):
            continue
        buckets.setdefault(grp_name, []).append(row)

    items: list[dict[str, Any]] = []
    for grp_name, members in buckets.items():
        pcts = [_clean_float(m.get("pct_chg")) for m in members]
        valid_pcts = [p for p in pcts if p is not None]
        avg_pct = round(sum(valid_pcts) / len(valid_pcts), 2) if valid_pcts else None
        amt_sum = sum(_clean_float(m.get("amount")) or 0.0 for m in members)
        leader_row = max(
            members,
            key=lambda m: (_clean_int(m.get("limit_times")) or 0, _clean_float(m.get("pct_chg")) or -999.0),
        )
        zt_num = sum(1 for m in members if str(m.get("limit_flag") or "").upper() == "U")
        entry: dict[str, Any] = {
            "name": grp_name,
            "pct_chg": avg_pct,
            "inflow_yi": round(amt_sum / 1e8, 2) if amt_sum else 0.0,
            "outflow_yi": None,
            "net_yi": round(amt_sum / 1e8, 2) if amt_sum else 0.0,
            "company_num": len(members),
            "leader": str(leader_row.get("name") or leader_row.get("symbol") or ""),
            "leader_pct_chg": _clean_float(leader_row.get("pct_chg"), 2),
        }
        if group_by == "concept":
            entry["zt_num"] = zt_num
        items.append(entry)

    items.sort(key=lambda x: (x.get("zt_num") or 0, x.get("pct_chg") or -999.0, x.get("net_yi") or 0.0), reverse=True)
    return items[:limit]


# ─── 同花顺 4 大直连抓取函数（含降级） ────────────────────────────


async def fetch_ths_big_deals(
    limit: int = 50,
    *,
    dsn: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """抓取同花顺实时大单追踪；失败降级本地 PG ``moneyflow_daily`` Top 30。"""
    cap = max(1, min(int(limit), 100))
    try:
        html = await _fetch_ths_html(THS_BIG_DEAL_URL, client=client)
        items = parse_ths_big_deals_html(html, limit=cap)
        if items:
            return {"source": "ths_live", "items": items}
    except Exception as exc:  # noqa: BLE001
        log.warning("THS big deals fetch failed, falling back to PG: %s", type(exc).__name__)
    fallback_items = await asyncio.to_thread(_pg_fallback_big_deals, dsn, min(cap, 30))
    return {"source": "pg_fallback" if fallback_items else "empty", "items": fallback_items}


async def fetch_ths_stock_flows(
    limit: int = 50,
    *,
    dsn: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """抓取同花顺个股主力资金流 Top N；失败降级 Tushare ``moneyflow_ths`` 或本地 PG。"""
    cap = max(1, min(int(limit), 100))
    try:
        html = await _fetch_ths_html(THS_STOCK_FLOW_URL, client=client)
        items = parse_ths_stock_flows_html(html, limit=cap)
        if items:
            return {"source": "ths_live", "items": items}
    except Exception as exc:  # noqa: BLE001
        log.warning("THS stock flows fetch failed: %s", type(exc).__name__)

    ts_rows = await _fetch_tushare_records("moneyflow_ths")
    if ts_rows:
        ts_items: list[dict[str, Any]] = []
        for idx, row in enumerate(ts_rows[:cap], start=1):
            symbol = _normalize_symbol_6(row.get("ts_code") or row.get("symbol"))
            name = str(row.get("name") or symbol)
            pct = _clean_float(row.get("pct_change") or row.get("pct_chg"), 2)
            net_wan = _clean_float(row.get("net_amount"))
            ts_items.append(
                {
                    "rank": idx,
                    "symbol": symbol,
                    "name": name,
                    "price": _clean_float(row.get("latest"), 2),
                    "pct_chg": pct,
                    "turnover_rate": _clean_float(row.get("turnover_rate"), 2),
                    "inflow_yi": None,
                    "outflow_yi": None,
                    "net_yi": round(net_wan / 1e4, 4) if net_wan is not None else None,
                    "amount_yi": None,
                    "is_limit_up": _is_limit_up_by_pct(symbol, name, pct),
                }
            )
        if ts_items:
            return {"source": "tushare_ths", "items": ts_items}

    pg_items = await asyncio.to_thread(_pg_fallback_stock_flows, dsn, cap)
    return {"source": "pg_fallback" if pg_items else "empty", "items": pg_items}


async def fetch_ths_concept_flows(
    limit: int = 25,
    *,
    dsn: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """抓取同花顺概念资金流（过滤宽基概念）；失败降级 Tushare 或本地 PG。"""
    cap = max(1, min(int(limit), 100))
    zt_map: dict[str, int] = {}
    try:
        zt_map = await _fetch_kpl_concept_zt_map()
    except Exception:
        zt_map = {}

    try:
        html = await _fetch_ths_html(THS_CONCEPT_FLOW_URL, client=client)
        items = parse_ths_board_flows_html(html, limit=cap, filter_broad=True, zt_map=zt_map)
        if items:
            return {"source": "ths_live", "items": items}
    except Exception as exc:  # noqa: BLE001
        log.warning("THS concept flows fetch failed: %s", type(exc).__name__)

    ts_rows = await _fetch_tushare_records("moneyflow_cnt_ths")
    if ts_rows:
        ts_items: list[dict[str, Any]] = []
        for row in ts_rows:
            name = str(row.get("name") or "").strip()
            company_num = _clean_int(row.get("company_num"))
            if not name or _is_broad_concept(name, company_num):
                continue
            ts_items.append(
                {
                    "name": name,
                    "pct_chg": _clean_float(row.get("pct_change"), 2),
                    "inflow_yi": _clean_float(row.get("net_buy_amount"), 2),
                    "outflow_yi": _clean_float(row.get("net_sell_amount"), 2),
                    "net_yi": _clean_float(row.get("net_amount"), 2),
                    "company_num": company_num,
                    "leader": str(row.get("lead_stock") or ""),
                    "leader_pct_chg": _clean_float(row.get("pct_change_stock"), 2),
                    "zt_num": zt_map.get(name),
                }
            )
            if len(ts_items) >= cap:
                break
        if ts_items:
            return {"source": "tushare_ths", "items": ts_items}

    pg_items = await asyncio.to_thread(_pg_fallback_board_flows, dsn, group_by="concept", limit=cap)
    return {"source": "pg_fallback" if pg_items else "empty", "items": pg_items}


async def fetch_ths_industry_flows(
    limit: int = 20,
    *,
    dsn: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """抓取同花顺行业资金流；失败降级 Tushare ``moneyflow_ind_ths`` 或本地 PG。"""
    cap = max(1, min(int(limit), 100))
    try:
        html = await _fetch_ths_html(THS_INDUSTRY_FLOW_URL, client=client)
        items = parse_ths_board_flows_html(html, limit=cap, filter_broad=False)
        if items:
            return {"source": "ths_live", "items": items}
    except Exception as exc:  # noqa: BLE001
        log.warning("THS industry flows fetch failed: %s", type(exc).__name__)

    ts_rows = await _fetch_tushare_records("moneyflow_ind_ths")
    if ts_rows:
        ts_items: list[dict[str, Any]] = []
        for row in ts_rows[:cap]:
            name = str(row.get("industry") or row.get("name") or "").strip()
            if not name:
                continue
            ts_items.append(
                {
                    "name": name,
                    "pct_chg": _clean_float(row.get("pct_change"), 2),
                    "inflow_yi": _clean_float(row.get("net_buy_amount"), 2),
                    "outflow_yi": _clean_float(row.get("net_sell_amount"), 2),
                    "net_yi": _clean_float(row.get("net_amount"), 2),
                    "company_num": _clean_int(row.get("company_num")),
                    "leader": str(row.get("lead_stock") or ""),
                    "leader_pct_chg": _clean_float(row.get("pct_change_stock"), 2),
                }
            )
        if ts_items:
            return {"source": "tushare_ths", "items": ts_items}

    pg_items = await asyncio.to_thread(_pg_fallback_board_flows, dsn, group_by="industry", limit=cap)
    return {"source": "pg_fallback" if pg_items else "empty", "items": pg_items}


# ─── 东财极速实时打板 4 池 ────────────────────────────────────────


def _parse_em_pool_row(kind: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    symbol = _normalize_symbol_6(raw.get("c"))
    price_li = _clean_float(raw.get("p"))
    ztp_li = _clean_float(raw.get("ztp"))
    amount = _clean_float(raw.get("amount"))
    ltsz = _clean_float(raw.get("ltsz"))
    fund = _clean_float(raw.get("fund"))
    tshare = _clean_float(raw.get("tshare"))
    zttj = raw.get("zttj") if isinstance(raw.get("zttj"), Mapping) else {}

    seal_to_amount_pct = (
        round((fund / amount) * 100.0, 2)
        if fund is not None and amount is not None and amount > 0
        else None
    )
    seal_to_mv_pct = (
        round((fund / ltsz) * 100.0, 2)
        if fund is not None and ltsz is not None and ltsz > 0
        else None
    )

    item: dict[str, Any] = {
        "symbol": symbol,
        "name": str(raw.get("n") or symbol),
        "price": round(price_li / 1000.0, 2) if price_li is not None else None,
        "limit_price": round(ztp_li / 1000.0, 2) if ztp_li is not None else None,
        "pct_chg": _clean_float(raw.get("zdp"), 2),
        "amount_yi": round(amount / 1e8, 2) if amount is not None else None,
        "float_mv_yi": round(ltsz / 1e8, 2) if ltsz is not None else None,
        "total_mv_yi": round(tshare / 1e8, 2) if tshare is not None else None,
        "turnover_rate": _clean_float(raw.get("hs"), 2),
        "seal_yi": round(fund / 1e8, 2) if fund is not None else None,
        "fd_amount_yi": round(fund / 1e8, 2) if fund is not None else None,
        "seal_to_amount_pct": seal_to_amount_pct,
        "seal_to_mv_pct": seal_to_mv_pct,
        "board_count": _clean_int(raw.get("lbc")) if kind == "zt" else (_clean_int(raw.get("days")) if kind == "dt" else _clean_int(zttj.get("ct"))),
        "limit_times": _clean_int(raw.get("lbc")) if kind == "zt" else (_clean_int(raw.get("days")) if kind == "dt" else _clean_int(zttj.get("ct"))),
        "first_seal_time": format_em_time(raw.get("fbt")),
        "first_time": format_em_time(raw.get("fbt")),
        "last_seal_time": format_em_time(raw.get("lbt")),
        "last_time": format_em_time(raw.get("lbt")),
        "open_times": _clean_int(raw.get("zbc") if "zbc" in raw else raw.get("oc")),
        "industry": str(raw.get("hybk") or ""),
        "zt_days": _clean_int(zttj.get("days")),
        "zt_count": _clean_int(zttj.get("ct")),
        "zt_stat": (
            f"{_clean_int(zttj.get('ct'))}/{_clean_int(zttj.get('days'))}"
            if _clean_int(zttj.get("ct")) and _clean_int(zttj.get("days"))
            else None
        ),
        "ths_net_yi": None,
        "big_deal_hits": 0,
    }
    if kind == "qs":
        item["is_limit_up"] = str(raw.get("ztf") or "") == "1"
        item["volume_ratio"] = _clean_float(raw.get("lb"), 2)
    if kind == "zb":
        item["amplitude"] = _clean_float(raw.get("zf"), 2)
    if kind == "dt":
        fba = _clean_float(raw.get("fba"))
        item["board_amount_yi"] = round(fba / 1e8, 2) if fba is not None else None
    return item


async def _fetch_single_em_pool(
    client: httpx.AsyncClient,
    endpoint: str,
    kind: str,
    date_yyyymmdd: str,
    sort: str,
) -> tuple[list[dict[str, Any]], str | None]:
    params = {
        "ut": EM_POOL_UT,
        "dpt": "wz.ztzt",
        "Pageindex": "0",
        "pagesize": "200",
        "sort": sort,
        "date": date_yyyymmdd,
    }
    resp = await client.get(f"{EM_POOL_BASE_URL}/{endpoint}", params=params)
    resp.raise_for_status()
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        return [], None
    qdate = str(data.get("qdate") or "") or None
    pool = data.get("pool")
    if not isinstance(pool, list):
        return [], qdate
    return [_parse_em_pool_row(kind, row) for row in pool if isinstance(row, Mapping)], qdate


def _pg_fallback_live_pools(dsn: str | None, trade_date_iso: str | None) -> dict[str, Any]:
    resolved = resolve_database_url(dsn)
    empty = {"trade_date": trade_date_iso or now_cn().date().isoformat(), "source": "empty", "zt": [], "zb": [], "qs": [], "dt": []}
    try:
        with open_readonly(resolved, dict_rows=True) as conn:
            if not table_exists(conn, "limit_board_daily"):
                return empty
            target_date = trade_date_iso
            if not target_date:
                row = conn.execute("SELECT MAX(trade_date) AS d FROM limit_board_daily").fetchone()
                target_date = str(row["d"]) if row and row.get("d") else None
            if not target_date:
                return empty
            has_names = table_exists(conn, "symbol_names")
            name_join = "LEFT JOIN symbol_names sn ON sn.symbol = lb.symbol" if has_names else ""
            name_col = "COALESCE(NULLIF(lb.name, ''), sn.name, lb.symbol) AS disp_name" if has_names else "COALESCE(NULLIF(lb.name, ''), lb.symbol) AS disp_name"
            rows = conn.execute(
                f"""
                SELECT lb.*, {name_col}
                FROM limit_board_daily lb
                {name_join}
                WHERE lb.trade_date = %s
                ORDER BY COALESCE(lb.limit_times, 0) DESC, lb.first_time ASC NULLS LAST
                """,
                (target_date,),
            ).fetchall()
            if not rows:
                latest_row = conn.execute("SELECT MAX(trade_date) AS d FROM limit_board_daily").fetchone()
                fallback_td = str(latest_row["d"]) if latest_row and latest_row.get("d") else None
                if fallback_td and fallback_td != target_date:
                    target_date = fallback_td
                    rows = conn.execute(
                        f"""
                        SELECT lb.*, {name_col}
                        FROM limit_board_daily lb
                        {name_join}
                        WHERE lb.trade_date = %s
                        ORDER BY COALESCE(lb.limit_times, 0) DESC, lb.first_time ASC NULLS LAST
                        """,
                        (target_date,),
                    ).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning("PG fallback live pools failed: %s", type(exc).__name__)
        return empty

    zt: list[dict[str, Any]] = []
    zb: list[dict[str, Any]] = []
    dt_list: list[dict[str, Any]] = []
    for row in rows:
        flag = str(row.get("limit_flag") or "").upper()
        fund = _clean_float(row.get("fd_amount"))
        amount = _clean_float(row.get("amount"))
        ltsz = _clean_float(row.get("float_mv"))
        tshare = _clean_float(row.get("total_mv"))
        item = {
            "symbol": _normalize_symbol_6(row.get("symbol")),
            "name": str(row.get("disp_name") or row.get("symbol") or ""),
            "price": _clean_float(row.get("close"), 2),
            "limit_price": _clean_float(row.get("close"), 2),
            "pct_chg": _clean_float(row.get("pct_chg"), 2),
            "amount_yi": round(amount / 1e8, 2) if amount is not None else None,
            "float_mv_yi": round(ltsz / 1e8, 2) if ltsz is not None else None,
            "total_mv_yi": round(tshare / 1e8, 2) if tshare is not None else None,
            "turnover_rate": _clean_float(row.get("turnover_ratio"), 2),
            "seal_yi": round(fund / 1e8, 2) if fund is not None else None,
            "fd_amount_yi": round(fund / 1e8, 2) if fund is not None else None,
            "seal_to_amount_pct": round((fund / amount) * 100.0, 2) if fund is not None and amount else None,
            "seal_to_mv_pct": round((fund / ltsz) * 100.0, 2) if fund is not None and ltsz else None,
            "board_count": _clean_int(row.get("limit_times")),
            "limit_times": _clean_int(row.get("limit_times")),
            "first_seal_time": format_em_time(row.get("first_time")),
            "first_time": format_em_time(row.get("first_time")),
            "last_seal_time": format_em_time(row.get("last_time")),
            "last_time": format_em_time(row.get("last_time")),
            "open_times": _clean_int(row.get("open_times")),
            "industry": str(row.get("industry") or row.get("theme") or ""),
            "theme": str(row.get("theme") or ""),
            "zt_days": _clean_int(row.get("limit_times")),
            "zt_count": _clean_int(row.get("limit_times")),
            "zt_stat": str(row.get("up_stat") or "") or None,
            "ths_net_yi": None,
            "big_deal_hits": 0,
        }
        if flag == "U":
            zt.append(item)
        elif flag == "Z":
            zb.append(item)
        elif flag == "D":
            dt_list.append(item)
    return {
        "trade_date": target_date,
        "source": "pg_fallback" if (zt or zb or dt_list) else "empty",
        "zt": zt,
        "zb": zb,
        "qs": [],
        "dt": dt_list,
    }


async def _fetch_all_em_pools_once(
    client: httpx.AsyncClient, date_yyyymmdd: str
) -> dict[str, Any]:
    specs = (
        ("zt", "getTopicZTPool", "fbt:asc"),
        ("zb", "getTopicZBPool", "fbt:asc"),
        ("qs", "getTopicQSPool", "zdp:desc"),
        ("dt", "getTopicDTPool", "fund:asc"),
    )
    results = await asyncio.gather(
        *[_fetch_single_em_pool(client, ep, kind, date_yyyymmdd, sort) for kind, ep, sort in specs],
        return_exceptions=True,
    )
    pools: dict[str, list[dict[str, Any]]] = {"zt": [], "zb": [], "qs": [], "dt": []}
    ok_count = 0
    qdate_found: str | None = None
    for (kind, _ep, _sort), res in zip(specs, results, strict=True):
        if isinstance(res, BaseException):
            log.warning("EM pool %s failed for %s: %s", kind, date_yyyymmdd, type(res).__name__)
            continue
        rows, qdate = res
        ok_count += 1
        pools[kind] = rows
        if qdate and not qdate_found:
            qdate_found = qdate
    return {
        "ok_count": ok_count,
        "qdate": qdate_found,
        **pools,
    }


async def fetch_em_live_pools(
    trade_date_yyyymmdd: str | None,
    dsn: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """并发抓取东财涨停/炸板/强势/跌停四池；休市自动回退 PG 最新交易日重试。"""
    requested = _date_to_yyyymmdd(trade_date_yyyymmdd)
    try:
        if client is not None:
            res = await _fetch_all_em_pools_once(client, requested)
        else:
            async with httpx.AsyncClient(
                trust_env=False, timeout=_http_timeout(), headers=_em_headers()
            ) as c:
                res = await _fetch_all_em_pools_once(c, requested)
                if (
                    res["ok_count"] > 0
                    and not (res["zt"] or res["zb"] or res["qs"] or res["dt"])
                ):
                    latest_pg = await asyncio.to_thread(_pg_latest_trade_date, dsn)
                    if latest_pg and latest_pg != requested:
                        res = await _fetch_all_em_pools_once(c, latest_pg)
                        requested = latest_pg
        if res["ok_count"] > 0 and (res["zt"] or res["zb"] or res["qs"] or res["dt"]):
            return {
                "trade_date": _yyyymmdd_to_iso(res.get("qdate") or requested),
                "source": "em_live",
                "zt": res["zt"],
                "zb": res["zb"],
                "qs": res["qs"],
                "dt": res["dt"],
            }
        # 若使用外部注入 client，也支持无数据回退 PG 最新交易日重试
        if client is not None and res["ok_count"] > 0:
            latest_pg = await asyncio.to_thread(_pg_latest_trade_date, dsn)
            if latest_pg and latest_pg != requested:
                res2 = await _fetch_all_em_pools_once(client, latest_pg)
                if res2["ok_count"] > 0 and (res2["zt"] or res2["zb"] or res2["qs"] or res2["dt"]):
                    return {
                        "trade_date": _yyyymmdd_to_iso(res2.get("qdate") or latest_pg),
                        "source": "em_live",
                        "zt": res2["zt"],
                        "zb": res2["zb"],
                        "qs": res2["qs"],
                        "dt": res2["dt"],
                    }
    except Exception as exc:  # noqa: BLE001
        log.warning("EM live pools fetch failed, falling back to PG: %s", type(exc).__name__)

    return await asyncio.to_thread(
        _pg_fallback_live_pools, dsn, _yyyymmdd_to_iso(trade_date_yyyymmdd) if trade_date_yyyymmdd else None
    )


# ─── 东财盘口异动播报 ──────────────────────────────────────────────


def parse_em_intraday_alerts(payload: Mapping[str, Any], *, limit: int = 40) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, Mapping) else None
    allstock = data.get("allstock") if isinstance(data, Mapping) else None
    if not isinstance(allstock, list):
        return []
    items: list[dict[str, Any]] = []
    for row in allstock:
        if not isinstance(row, Mapping):
            continue
        symbol = _normalize_symbol_6(row.get("c"))
        if not symbol:
            continue
        type_code = _clean_int(row.get("t")) or 0
        label, sentiment = _ALERT_TYPE_MAP.get(type_code, (f"异动({type_code})", "bull"))
        info_raw = str(row.get("i") or "")
        info_parts = info_raw.split(",") if info_raw else []
        price = _clean_float(info_parts[0], 2) if len(info_parts) >= 1 else None
        pct_ratio = _clean_float(info_parts[3]) if len(info_parts) >= 4 else None
        pct_chg = round(pct_ratio * 100.0, 2) if pct_ratio is not None else None
        vol_val = _clean_int(info_parts[1]) if len(info_parts) >= 2 else None
        readable_parts: list[str] = []
        if price is not None:
            readable_parts.append(f"现价 {price:.2f}")
        if pct_chg is not None:
            readable_parts.append(f"{pct_chg:+.2f}%")
        if vol_val is not None and vol_val > 0:
            readable_parts.append(f"{vol_val / 1e4:.1f}万股" if vol_val >= 10000 else f"{vol_val}股")
        readable_info = " · ".join(readable_parts) if readable_parts else info_raw
        items.append(
            {
                "time": format_em_time(row.get("tm")),
                "symbol": symbol,
                "name": str(row.get("n") or symbol),
                "type_code": type_code,
                "type_label": label,
                "sentiment": sentiment,
                "price": price,
                "pct_chg": pct_chg,
                "info": readable_info,
                "raw_info": info_raw,
            }
        )
        if len(items) >= limit:
            break
    return items


async def fetch_em_intraday_alerts(
    limit: int = 40,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """抓取东财盘口异动实时播报。"""
    cap = max(1, min(int(limit), 100))
    params = {
        "type": _ALERT_TYPES_QUERY,
        "ut": EM_POOL_UT,
        "pageindex": "0",
        "pagesize": str(cap),
        "dpt": "wzchanges",
    }
    try:
        if client is not None:
            resp = await client.get(EM_CHANGES_URL, params=params)
        else:
            async with httpx.AsyncClient(
                trust_env=False, timeout=_http_timeout(), headers=_em_headers()
            ) as c:
                resp = await c.get(EM_CHANGES_URL, params=params)
        resp.raise_for_status()
        items = parse_em_intraday_alerts(resp.json(), limit=cap)
        return {"source": "em_live" if items else "empty", "items": items}
    except Exception as exc:  # noqa: BLE001
        log.warning("EM intraday alerts fetch failed: %s", type(exc).__name__)
        return {"source": "empty", "items": []}


# ─── 个股五档盘口与主力/超大单快照 ────────────────────────────────


def parse_em_orderbook_payload(symbol: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """解析东财 ``stock/get`` 响应为五档盘口 + 封板金额 + 主力/超大单快照。"""
    price = _clean_float(data.get("f43"), 2)
    pre_close = _clean_float(data.get("f60"), 2)
    limit_up = _clean_float(data.get("f51"), 2)
    limit_down = _clean_float(data.get("f52"), 2)

    bid_fields = (("f19", "f20"), ("f17", "f18"), ("f15", "f16"), ("f13", "f14"), ("f11", "f12"))
    ask_fields = (("f31", "f32"), ("f33", "f34"), ("f35", "f36"), ("f37", "f38"), ("f39", "f40"))

    bids = [
        {
            "level": idx,
            "price": _clean_float(data.get(pf), 2),
            "volume": _clean_int(data.get(vf)),
            "vol": _clean_int(data.get(vf)),
        }
        for idx, (pf, vf) in enumerate(bid_fields, start=1)
    ]
    asks = [
        {
            "level": 6 - idx,
            "price": _clean_float(data.get(pf), 2),
            "volume": _clean_int(data.get(vf)),
            "vol": _clean_int(data.get(vf)),
        }
        for idx, (pf, vf) in enumerate(ask_fields, start=1)
    ]

    bid1_p = bids[0]["price"]
    bid1_v = bids[0]["volume"]
    bid1_seal_yi = (
        round((bid1_p * bid1_v * 100.0) / 1e8, 4)
        if bid1_p is not None and bid1_v is not None and bid1_p > 0 and bid1_v > 0
        else 0.0
    )

    if price is not None and limit_up is not None and price > 0 and limit_up > 0:
        dist_to_limit_pct: float | None = round(max(0.0, ((limit_up - price) / price) * 100.0), 2)
    else:
        dist_to_limit_pct = None

    main_net_yuan = _clean_float(data.get("f137"))
    super_net_yuan = _clean_float(data.get("f140"))
    large_net_yuan = _clean_float(data.get("f143"))
    amount_yuan = _clean_float(data.get("f48"))

    return {
        "symbol": _normalize_symbol_6(data.get("f57")) or symbol,
        "name": str(data.get("f58") or symbol),
        "source": "em_live",
        "server_time": now_cn().isoformat(),
        "price": price,
        "open": _clean_float(data.get("f46"), 2),
        "high": _clean_float(data.get("f44"), 2),
        "low": _clean_float(data.get("f45"), 2),
        "pre_close": pre_close,
        "prev_close": pre_close,
        "limit_up": limit_up,
        "up_limit": limit_up,
        "limit_down": limit_down,
        "down_limit": limit_down,
        "pct_chg": _clean_float(data.get("f170"), 2),
        "turnover_rate": _clean_float(data.get("f168"), 2),
        "volume": _clean_int(data.get("f47")),
        "amount_yi": round(amount_yuan / 1e8, 4) if amount_yuan is not None else None,
        "outer_vol": _clean_int(data.get("f49")),
        "inner_vol": _clean_int(data.get("f161")),
        "volume_ratio": _clean_float(data.get("f50"), 2),
        "weibi_pct": _clean_float(data.get("f191"), 2),
        "weibi": _clean_float(data.get("f191"), 2),
        "weicha": _clean_int(data.get("f192")),
        "main_net_inflow_wan": round(main_net_yuan / 1e4, 2) if main_net_yuan is not None else None,
        "main_net_wan": round(main_net_yuan / 1e4, 2) if main_net_yuan is not None else None,
        "main_net_inflow_pct": _clean_float(data.get("f193"), 2),
        "main_net_pct": _clean_float(data.get("f193"), 2),
        "super_large_net_wan": round(super_net_yuan / 1e4, 2) if super_net_yuan is not None else None,
        "large_net_wan": round(large_net_yuan / 1e4, 2) if large_net_yuan is not None else None,
        "bid1_seal_yi": bid1_seal_yi,
        "dist_to_limit_pct": dist_to_limit_pct,
        "bids": bids,
        "asks": asks,
    }


def _pg_fallback_orderbook(symbol: str, dsn: str | None) -> dict[str, Any]:
    resolved = resolve_database_url(dsn)
    name = symbol
    trade_date: str | None = None
    price = open_p = high_p = low_p = pre_close = amount_yi = limit_up = limit_down = None
    turnover_rate = volume_ratio = pct_chg = main_wan = super_wan = large_wan = None
    volume: int | None = None

    try:
        with open_readonly(resolved, dict_rows=True) as conn:
            if table_exists(conn, "symbol_names"):
                nrow = conn.execute("SELECT name FROM symbol_names WHERE symbol = %s", (symbol,)).fetchone()
                if nrow and nrow.get("name"):
                    name = str(nrow["name"])
            if table_exists(conn, "kline_daily"):
                krows = conn.execute(
                    """
                    SELECT trade_date, open, high, low, close, volume, amount
                    FROM kline_daily
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT 2
                    """,
                    (symbol,),
                ).fetchall()
                if krows:
                    cur = krows[0]
                    trade_date = str(cur["trade_date"])
                    price = _clean_float(cur.get("close"), 2)
                    open_p = _clean_float(cur.get("open"), 2)
                    high_p = _clean_float(cur.get("high"), 2)
                    low_p = _clean_float(cur.get("low"), 2)
                    volume = _clean_int(cur.get("volume"))
                    amt = _clean_float(cur.get("amount"))
                    amount_yi = round(amt / 1e8, 4) if amt is not None else None
                    if len(krows) >= 2:
                        d_cur = str(krows[0].get("trade_date") or "")[:10]
                        d_prev = str(krows[1].get("trade_date") or "")[:10]
                        gap_days = None
                        try:
                            gap_days = (
                                dt.date.fromisoformat(d_cur) - dt.date.fromisoformat(d_prev)
                            ).days
                        except ValueError:
                            gap_days = None
                        if gap_days is None or gap_days <= 10:
                            pre_close = _clean_float(krows[1].get("close"), 2)
                            if price is not None and pre_close and pre_close > 0:
                                pct_chg = round(((price - pre_close) / pre_close) * 100.0, 2)
            if table_exists(conn, "kline_daily_extras"):
                erow = conn.execute(
                    """
                    SELECT trade_date, turnover_rate, volume_ratio, up_limit, down_limit
                    FROM kline_daily_extras
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT 1
                    """,
                    (symbol,),
                ).fetchone()
                if erow:
                    turnover_rate = _clean_float(erow.get("turnover_rate"), 2)
                    volume_ratio = _clean_float(erow.get("volume_ratio"), 2)
                    limit_up = _clean_float(erow.get("up_limit"), 2)
                    limit_down = _clean_float(erow.get("down_limit"), 2)
                    if trade_date is None and erow.get("trade_date"):
                        trade_date = str(erow["trade_date"])
                    # 断档防误报：若未拿到相邻昨收，优先用涨跌停价中点反推真实昨收与单日涨跌幅
                    if pre_close is None and limit_up and limit_down and limit_up > limit_down > 0:
                        pre_close = round((limit_up + limit_down) / 2.0, 2)
                        if price is not None and pre_close > 0:
                            pct_chg = round(((price - pre_close) / pre_close) * 100.0, 2)
            if pct_chg is None and trade_date and table_exists(conn, "limit_board_daily"):
                lrow = conn.execute(
                    """
                    SELECT pct_chg FROM limit_board_daily
                    WHERE symbol = %s AND trade_date = %s
                    LIMIT 1
                    """,
                    (symbol, trade_date),
                ).fetchone()
                if lrow and lrow.get("pct_chg") is not None:
                    pct_chg = _clean_float(lrow.get("pct_chg"), 2)
            if table_exists(conn, "moneyflow_daily"):
                mrow = conn.execute(
                    """
                    SELECT buy_elg_amount, sell_elg_amount, buy_lg_amount, sell_lg_amount
                    FROM moneyflow_daily
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT 1
                    """,
                    (symbol,),
                ).fetchone()
                if mrow:
                    elg_net = (_clean_float(mrow.get("buy_elg_amount")) or 0.0) - (
                        _clean_float(mrow.get("sell_elg_amount")) or 0.0
                    )
                    lg_net = (_clean_float(mrow.get("buy_lg_amount")) or 0.0) - (
                        _clean_float(mrow.get("sell_lg_amount")) or 0.0
                    )
                    super_wan = round(elg_net / 1e4, 2)
                    large_wan = round(lg_net / 1e4, 2)
                    main_wan = round((elg_net + lg_net) / 1e4, 2)
    except Exception as exc:  # noqa: BLE001
        log.warning("PG fallback orderbook failed for %s: %s", symbol, type(exc).__name__)

    dist_to_limit_pct = (
        round(max(0.0, ((limit_up - price) / price) * 100.0), 2)
        if price is not None and limit_up is not None and price > 0 and limit_up > 0
        else None
    )
    return {
        "symbol": symbol,
        "name": name,
        "source": "pg_fallback" if (price is not None or main_wan is not None) else "empty",
        "trade_date": trade_date,
        "server_time": now_cn().isoformat(),
        "price": price,
        "open": open_p,
        "high": high_p,
        "low": low_p,
        "pre_close": pre_close,
        "prev_close": pre_close,
        "limit_up": limit_up,
        "up_limit": limit_up,
        "limit_down": limit_down,
        "down_limit": limit_down,
        "pct_chg": pct_chg,
        "turnover_rate": turnover_rate,
        "volume": volume,
        "amount_yi": amount_yi,
        "outer_vol": None,
        "inner_vol": None,
        "volume_ratio": volume_ratio,
        "weibi_pct": None,
        "weibi": None,
        "weicha": None,
        "main_net_inflow_wan": main_wan,
        "main_net_wan": main_wan,
        "main_net_inflow_pct": None,
        "main_net_pct": (
            round((main_wan / (amount_yi * 1e4)) * 100.0, 2)
            if main_wan is not None and amount_yi is not None and amount_yi > 0
            else None
        ),
        "super_large_net_wan": super_wan,
        "large_net_wan": large_wan,
        "bid1_seal_yi": 0.0,
        "dist_to_limit_pct": dist_to_limit_pct,
        "bids": [],
        "asks": [],
    }


async def fetch_stock_orderbook(
    symbol: str,
    dsn: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """抓取个股五档盘口与主力/超大单净流入快照；失败降级本地 PG。"""
    clean = _normalize_symbol_6(symbol)
    if len(clean) != 6:
        raise ValueError("symbol 需为 6 位数字股票代码")
    market_prefix = "1" if clean.startswith(("6", "68", "90")) else "0"
    params = {
        "secid": f"{market_prefix}.{clean}",
        "ut": EM_ORDERBOOK_UT,
        "fltt": "2",
        "invt": "2",
        "fields": EM_ORDERBOOK_FIELDS,
    }
    try:
        if client is not None:
            resp = await client.get(EM_ORDERBOOK_URL, params=params)
        else:
            async with httpx.AsyncClient(
                trust_env=False,
                timeout=_http_timeout(),
                headers=_em_headers(f"https://quote.eastmoney.com/{'sh' if market_prefix == '1' else 'sz'}{clean}.html"),
            ) as c:
                resp = await c.get(EM_ORDERBOOK_URL, params=params)
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if isinstance(data, Mapping) and data:
            return _sanitize_json(parse_em_orderbook_payload(clean, data))
    except Exception as exc:  # noqa: BLE001
        log.warning("EM orderbook fetch failed for %s, falling back to PG: %s", clean, type(exc).__name__)

    return _sanitize_json(await asyncio.to_thread(_pg_fallback_orderbook, clean, dsn))


# ─── 主聚合函数 ───────────────────────────────────────────────────


def _compute_warroom_metrics(
    live_pools: Mapping[str, Any],
    big_deals_raw: list[dict[str, Any]],
    stock_flows: list[dict[str, Any]],
    concept_flows: list[dict[str, Any]],
    timing_plan: Mapping[str, Any] | None,
    sentiment_latest: Mapping[str, Any] | None,
) -> dict[str, Any]:
    zt_list = live_pools.get("zt") or []
    zb_list = live_pools.get("zb") or []
    qs_list = live_pools.get("qs") or []
    dt_list = live_pools.get("dt") or []

    zt_count = len(zt_list)
    zb_count = len(zb_list)
    dt_count = len(dt_list)
    qs_count = len(qs_list)
    total_touch = zt_count + zb_count
    broken_board_rate = round((zb_count / total_touch) * 100.0, 2) if total_touch > 0 else 0.0
    max_board_height = max(
        (_clean_int(item.get("board_count")) or 0 for item in zt_list),
        default=0,
    )

    buy_wan = 0.0
    sell_wan = 0.0
    total_wan = 0.0
    for deal in big_deals_raw:
        amt = _clean_float(deal.get("amount_wan")) or 0.0
        total_wan += amt
        if deal.get("direction") == "buy":
            buy_wan += amt
        elif deal.get("direction") == "sell":
            sell_wan += amt
    big_deal_buy_ratio_pct = round((buy_wan / total_wan) * 100.0, 2) if total_wan > 0 else 0.0

    top10_net_yi = round(
        sum(_clean_float(item.get("net_yi")) or 0.0 for item in stock_flows[:10]),
        2,
    )
    top_stock = stock_flows[0] if stock_flows else None
    top_concept = concept_flows[0] if concept_flows else None

    seal_rate_pct = round((zt_count / total_touch) * 100.0, 2) if total_touch > 0 else 0.0
    tp = timing_plan if isinstance(timing_plan, Mapping) else {}
    sl = sentiment_latest if isinstance(sentiment_latest, Mapping) else {}
    return {
        "limit_up_count": zt_count,
        "limit_down_count": dt_count,
        "broken_board_count": zb_count,
        "broken_board_rate": broken_board_rate,
        "seal_rate_pct": seal_rate_pct,
        "strong_count": qs_count,
        "max_board_height": max_board_height,
        "big_deal_count": len(big_deals_raw),
        "big_deal_buy_ratio_pct": big_deal_buy_ratio_pct,
        "big_deal_total_wan": round(total_wan, 2),
        "big_deal_buy_wan": round(buy_wan, 2),
        "big_deal_buy_amount_wan": round(buy_wan, 2),
        "big_deal_sell_wan": round(sell_wan, 2),
        "big_deal_sell_amount_wan": round(sell_wan, 2),
        "ths_top10_net_inflow_yi": top10_net_yi,
        "ths_top_stock_name": top_stock.get("name") if top_stock else None,
        "ths_top_stock_net_yi": top_stock.get("net_yi") if top_stock else None,
        "ths_top_concept_name": top_concept.get("name") if top_concept else None,
        "ths_top_concept_pct": top_concept.get("pct_chg") if top_concept else None,
        "sentiment_score": _clean_float(sl.get("sentiment_score") or tp.get("sentiment_score"), 2),
        "sentiment_phase": sl.get("phase") or sl.get("regime"),
        "regime": sl.get("regime") or tp.get("regime"),
        "timing_regime": tp.get("regime"),
        "risk_level": tp.get("risk_level"),
        "suggested_position": tp.get("suggested_position"),
        "max_total_position_pct": _clean_float(tp.get("max_total_position_pct"), 1),
        "max_single_position_pct": _clean_float(tp.get("max_single_position_pct"), 1),
        "allow_new_positions": tp.get("allow_new_positions"),
        "max_board_height_limit": _clean_int(tp.get("max_board_height")),
        "advice": tp.get("advice"),
    }


def _pg_moneyflow_net_map(dsn: str | None, trade_date: str | None) -> dict[str, float]:
    """批量从 PG ``moneyflow_daily`` 读取最新交易日全市场主力净流入（亿元）。"""
    resolved = resolve_database_url(dsn)
    out: dict[str, float] = {}
    try:
        with open_readonly(resolved, dict_rows=True) as conn:
            if not table_exists(conn, "moneyflow_daily"):
                return out
            td = trade_date
            if td:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM moneyflow_daily WHERE trade_date = %s",
                    (td,),
                ).fetchone()
                if not row or not row.get("c"):
                    td = None
            if not td:
                latest = conn.execute("SELECT MAX(trade_date) AS d FROM moneyflow_daily").fetchone()
                td = str(latest["d"]) if latest and latest.get("d") else None
            if not td:
                return out
            rows = conn.execute(
                """
                SELECT symbol,
                       ((COALESCE(buy_elg_amount, 0) - COALESCE(sell_elg_amount, 0))
                        + (COALESCE(buy_lg_amount, 0) - COALESCE(sell_lg_amount, 0))) AS net_yuan
                FROM moneyflow_daily
                WHERE trade_date = %s
                """,
                (td,),
            ).fetchall()
            for r in rows:
                sym = _normalize_symbol_6(r.get("symbol"))
                net = _clean_float(r.get("net_yuan"))
                if sym and net is not None:
                    out[sym] = round(net / 1e8, 4)
    except Exception as exc:  # noqa: BLE001
        log.debug("PG moneyflow net map failed: %s", type(exc).__name__)
    return out


def _enrich_pools_with_ths(
    live_pools: dict[str, Any],
    stock_flows: list[dict[str, Any]],
    big_deals_raw: list[dict[str, Any]],
    pg_net_map: dict[str, float] | None = None,
) -> dict[str, Any]:
    flow_map: dict[str, float | None] = {}
    for row in stock_flows:
        sym = _normalize_symbol_6(row.get("symbol"))
        if sym and sym not in flow_map:
            flow_map[sym] = _clean_float(row.get("net_yi"), 4)
    if pg_net_map:
        for sym, net_yi in pg_net_map.items():
            if sym not in flow_map or flow_map[sym] is None:
                flow_map[sym] = net_yi

    hit_counts: dict[str, int] = {}
    for deal in big_deals_raw:
        sym = _normalize_symbol_6(deal.get("symbol"))
        if sym:
            hit_counts[sym] = hit_counts.get(sym, 0) + 1

    enriched = {
        "trade_date": live_pools.get("trade_date"),
        "source": live_pools.get("source"),
    }
    for key in ("zt", "zb", "qs", "dt"):
        pool_items = []
        for item in live_pools.get(key) or []:
            copy_item = dict(item)
            sym = _normalize_symbol_6(copy_item.get("symbol"))
            if key in ("zt", "zb", "qs"):
                copy_item["ths_net_yi"] = flow_map.get(sym)
                copy_item["big_deal_hits"] = hit_counts.get(sym, 0)
            pool_items.append(copy_item)
        enriched[key] = pool_items
    return enriched


async def _build_unfiltered_realtime_snapshot(
    dsn: str | None,
    *,
    trade_date: str | None,
) -> dict[str, Any]:
    target_yyyymmdd = _date_to_yyyymmdd(trade_date) if trade_date else now_cn().strftime("%Y%m%d")

    (
        big_deals_res,
        stock_flows_res,
        concept_flows_res,
        industry_flows_res,
        live_pools_raw,
        alerts_res,
    ) = await asyncio.gather(
        fetch_ths_big_deals(50, dsn=dsn),
        fetch_ths_stock_flows(50, dsn=dsn),
        fetch_ths_concept_flows(25, dsn=dsn),
        fetch_ths_industry_flows(20, dsn=dsn),
        fetch_em_live_pools(target_yyyymmdd, dsn),
        fetch_em_intraday_alerts(40),
    )

    pg_net_map = await asyncio.to_thread(
        _pg_moneyflow_net_map,
        dsn,
        live_pools_raw.get("trade_date"),
    )
    enriched_pools = _enrich_pools_with_ths(
        live_pools_raw,
        stock_flows_res["items"],
        big_deals_res["items"],
        pg_net_map=pg_net_map,
    )

    sources = {
        "ths_big_deals": big_deals_res["source"],
        "ths_stock_flows": stock_flows_res["source"],
        "ths_concept_flows": concept_flows_res["source"],
        "ths_industry_flows": industry_flows_res["source"],
        "em_live_pools": live_pools_raw["source"],
        "live_pools": live_pools_raw["source"],
        "em_intraday_alerts": alerts_res["source"],
        "intraday_alerts": alerts_res["source"],
    }
    return {
        "trade_date": enriched_pools.get("trade_date") or _yyyymmdd_to_iso(target_yyyymmdd),
        "sources": sources,
        "ths_concept_flows": concept_flows_res["items"],
        "ths_industry_flows": industry_flows_res["items"],
        "ths_stock_flows": stock_flows_res["items"],
        "ths_big_deals_raw": big_deals_res["items"],
        "live_pools": enriched_pools,
        "intraday_alerts": alerts_res["items"],
    }


async def get_realtime_daban_feed(
    dsn: str | None,
    *,
    trade_date: str | None = None,
    min_big_deal_wan: float = 0.0,
    only_buy: bool = False,
    timing_plan: Mapping[str, Any] | None = None,
    sentiment_latest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """获取一屏打板作战台实时聚合快照（底层未过滤数据经 ``PERF_CACHE`` 缓存）。"""
    resolved_dsn = resolve_database_url(dsn)
    session_info = build_session_payload()
    market_session = str(session_info.get("market_session") or "closed")
    cache_ttl = 8.0 if market_session == "open" else 60.0

    cache_key = ("daban_realtime", resolved_dsn, active_search_path(), str(trade_date or ""))
    snapshot = PERF_CACHE.get(cache_key)
    if snapshot is None:
        snapshot = await _build_unfiltered_realtime_snapshot(resolved_dsn, trade_date=trade_date)
        PERF_CACHE.set(cache_key, snapshot, ttl=cache_ttl)

    big_deals_raw: list[dict[str, Any]] = snapshot["ths_big_deals_raw"]
    min_wan = max(0.0, float(min_big_deal_wan or 0.0))
    filtered_big_deals = [
        {
            **deal,
            "full_time": deal.get("full_time") or deal.get("time"),
            "side": deal.get("side") or deal.get("direction"),
            "side_label": deal.get("side_label") or deal.get("direction_label"),
        }
        for deal in big_deals_raw
        if ((_clean_float(deal.get("amount_wan")) or 0.0) >= min_wan)
        and (not only_buy or (deal.get("direction") or deal.get("side")) == "buy")
    ]

    sources: dict[str, str] = snapshot["sources"]
    any_live = any(src in {"ths_live", "em_live"} for src in sources.values())
    is_live = bool(market_session == "open" and any_live)

    warroom_metrics = _compute_warroom_metrics(
        snapshot["live_pools"],
        big_deals_raw,
        snapshot["ths_stock_flows"],
        snapshot["ths_concept_flows"],
        timing_plan,
        sentiment_latest,
    )

    payload = {
        "trade_date": snapshot["trade_date"],
        "server_time": now_cn().isoformat(),
        "market_session": market_session,
        "is_live": is_live,
        "sources": sources,
        "warroom_metrics": warroom_metrics,
        "ths_concept_flows": snapshot["ths_concept_flows"],
        "ths_industry_flows": snapshot["ths_industry_flows"],
        "ths_stock_flows": snapshot["ths_stock_flows"],
        "ths_big_deals": filtered_big_deals,
        "live_pools": snapshot["live_pools"],
        "intraday_alerts": snapshot["intraday_alerts"],
    }
    return _sanitize_json(payload)


__all__ = [
    "fetch_em_intraday_alerts",
    "fetch_em_live_pools",
    "fetch_stock_orderbook",
    "fetch_ths_big_deals",
    "fetch_ths_concept_flows",
    "fetch_ths_industry_flows",
    "fetch_ths_stock_flows",
    "format_em_time",
    "get_realtime_daban_feed",
    "parse_cn_amount",
    "parse_em_intraday_alerts",
    "parse_em_orderbook_payload",
    "parse_pct",
    "parse_ths_big_deals_html",
    "parse_ths_board_flows_html",
    "parse_ths_stock_flows_html",
]
