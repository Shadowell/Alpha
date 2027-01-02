"""十倍数据丰富度聚合服务与本地历史打板/情绪自算回填引擎。

职责：
1. ``backfill_local_daban_and_sentiment``：零外网依赖，从本地 PG ``kline_daily`` +
   ``kline_daily_extras`` 批量自算回填近 N 个交易日的 ``limit_board_daily``
   （``ON CONFLICT(symbol, trade_date) DO NOTHING`` 严格保留已有 Tushare 真数据）、
   ``limit_ladder_daily``（含真实连板晋级率）与 ``market_sentiment_daily``
   （六阶段情绪周期曲线）；
2. 市场大盘指数（``get_market_indices``）、全市场涨跌宽度与 11 档直方图
   （``get_market_breadth``）、全市场内存极速搜股（``search_stocks``）；
3. 标准技术指标纯函数（``compute_technical_indicators``：MA5/10/20/60、
   MACD、RSI6/12/24、BOLL20，严格无 NaN/Inf 泄露）；
4. 个股 360° 全景聚合（``get_stock_profile_360``：行情+指标+估值+资金流+
   涨停股性+龙虎榜与游资拆解+概念+公告）；
5. 打板研究资产激活：情绪择时仓位计划（``get_daban_timing_plan``）、
   游资席位汇总与 T+1 跟随信号（``get_daban_hotmoney_summary``）、
   137 因子能力矩阵与单股因子快照（``get_daban_factors_capability`` /
   ``get_daban_factors_for_symbol``）、打板复盘总览（``get_daban_overview``）。

约定：
* 全程基于 PostgreSQL（``pg_pool`` / ``pg_reader``），0 ``sqlite3``；
* 自带线程安全的 30–60s 内存 TTL 缓存（按 ``(dsn, search_path)`` 隔离，兼顾测试 Schema）；
* 空表/缺表一律优雅降级返回空结构，绝不抛出未捕获 500。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import re
import statistics
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg

from app.services.pg_pool import active_search_path, pg_connection, resolve_database_url
from app.services.pg_reader import open_readonly, table_exists
from app.services.sentiment_factors import compute_sentiment_frame, normalize_symbol
from app.services.time_utils import now_cn

log = logging.getLogger("market_enrichment")

_TICK_EPSILON = 0.005

MAJOR_INDICES: tuple[tuple[str, str], ...] = (
    ("000001.SH", "上证指数"),
    ("399001.SZ", "深证成指"),
    ("399006.SZ", "创业板指"),
    ("000300.SH", "沪深300"),
)

# 11 档涨跌幅分布桶（对称覆盖全市场涨跌分布）
_BREADTH_BUCKETS: tuple[tuple[str, float | None, float | None], ...] = (
    ("<-7%", None, -7.0),
    ("-7%~-5%", -7.0, -5.0),
    ("-5%~-3%", -5.0, -3.0),
    ("-3%~-1%", -3.0, -1.0),
    ("-1%~0%", -1.0, 0.0),
    ("0%", 0.0, 0.0),
    ("0%~+1%", 0.0, 1.0),
    ("+1%~+3%", 1.0, 3.0),
    ("+3%~+5%", 3.0, 5.0),
    ("+5%~+7%", 5.0, 7.0),
    (">+7%", 7.0, None),
)

_FACTOR_FAMILY_NAMES: dict[str, str] = {
    "28": "资金流向与龙虎榜",
    "29": "题材板块与生命周期",
    "30": "集合竞价与盘中强度",
    "31": "筹码解禁与事件风险",
}


# ─── 线程安全进程内 TTL 缓存 ──────────────────────────────────────


class _TTLCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[tuple[Any, ...], tuple[float, Any]] = {}

    def get(self, key: tuple[Any, ...]) -> tuple[bool, Any]:
        now = time.monotonic()
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return False, None
            expires_at, value = item
            if now >= expires_at:
                self._store.pop(key, None)
                return False, None
            return True, value

    def set(self, key: tuple[Any, ...], value: Any, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        expires_at = time.monotonic() + ttl_seconds
        with self._lock:
            if len(self._store) > 512:
                now = time.monotonic()
                expired = [k for k, (exp, _) in self._store.items() if now >= exp]
                for k in expired:
                    self._store.pop(k, None)
            self._store[key] = (expires_at, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_CACHE = _TTLCache()


def clear_enrichment_cache() -> None:
    """清空内存 TTL 缓存（供回填落库后或单测调用）。"""
    _CACHE.clear()


def _cache_key(dsn: str, namespace: str, *parts: Any) -> tuple[Any, ...]:
    return (dsn, active_search_path(), namespace, *parts)


# ─── 数值与 JSON 脱敏清洗工具 ────────────────────────────────────


def _clean_float(value: Any, ndigits: int | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, ndigits) if ndigits is not None else number


def _clean_int(value: Any) -> int | None:
    number = _clean_float(value)
    if number is None:
        return None
    return int(round(number))


def _sanitize_json(obj: Any) -> Any:
    """递归消除 NaN/Inf/numpy 标量/datetime，确保输出 100% 合法 JSON。"""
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
    # 兼容 numpy / pandas 标量
    item_fn = getattr(obj, "item", None)
    if callable(item_fn):
        try:
            return _sanitize_json(item_fn())
        except Exception:
            pass
    try:
        if pd.isna(obj):
            return None
    except Exception:
        pass
    return str(obj)


def _normalize_date_str(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    compact = text.replace("-", "").replace("/", "")
    if len(compact) == 8 and compact.isdigit():
        return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
    return text[:10]


def _calendar_gap_days(earlier: str | None, later: str | None) -> int | None:
    if not earlier or not later:
        return None
    try:
        d1 = dt.date.fromisoformat(str(earlier)[:10])
        d2 = dt.date.fromisoformat(str(later)[:10])
        return (d2 - d1).days
    except ValueError:
        return None


def _resolve_prev_close(
    *,
    trade_date: str,
    prev_date: str | None,
    prev_close: float | None,
    up_limit: float | None,
    down_limit: float | None,
) -> float | None:
    """解析真实昨收：常规相邻交易日用 prev_close；跨 >15 日断层或无前收时，
    若当日存在交易所涨跌停价，用 (up_limit + down_limit) / 2 精确还原昨收。"""
    gap_days = _calendar_gap_days(prev_date, trade_date)
    has_limits = (
        up_limit is not None
        and down_limit is not None
        and up_limit > 0
        and down_limit > 0
        and up_limit > down_limit
    )
    if has_limits and (
        prev_close is None
        or prev_close <= 0
        or (gap_days is not None and gap_days > 15)
    ):
        return round((up_limit + down_limit) / 2.0, 4)
    if prev_close is not None and prev_close > 0:
        return prev_close
    return None


def _round_price(value: float) -> float:
    """交易所口径价格四舍五入到分（half-up）。"""
    return math.floor(value * 100.0 + 0.5) / 100.0


def _limit_ratio_for(symbol: str, *, is_st: bool = False) -> float:
    """A 股板块涨跌停幅度：ST ±5% / 创业板科创板 ±20% / 北交所 ±30% / 主板 ±10%。"""
    code = normalize_symbol(symbol)
    if is_st:
        return 0.05
    if code.startswith(("30", "68")):
        return 0.20
    if code.startswith(("43", "83", "87", "88", "92")):
        return 0.30
    return 0.10


def _ts_code_for(symbol: str) -> str:
    code = normalize_symbol(symbol)
    if code.startswith(("60", "68", "90")):
        return f"{code}.SH"
    if code.startswith(("43", "83", "87", "88", "92")):
        return f"{code}.BJ"
    return f"{code}.SZ"


def _board_type_for(
    limit_flag: str,
    limit_times: int | None,
    *,
    open_price: float | None,
    high: float | None,
    low: float | None,
    up_limit: float | None,
) -> str | None:
    if limit_flag != "U":
        return None
    if (
        open_price is not None
        and high is not None
        and low is not None
        and up_limit is not None
        and abs(open_price - up_limit) <= _TICK_EPSILON
        and abs(high - up_limit) <= _TICK_EPSILON
        and abs(low - up_limit) <= _TICK_EPSILON
    ):
        return "一字板"
    if limit_times is None or limit_times <= 1:
        return "首板"
    return f"{limit_times}连板"


# ─── 情绪周期落库共享助手 ─────────────────────────────────────────


def _persist_sentiment_records(
    dsn: str,
    records: Sequence[Mapping[str, Any]],
) -> int:
    if not records:
        return 0
    ts = now_cn().isoformat()
    params_list: list[tuple[Any, ...]] = []
    for raw in records:
        rec = _sanitize_json(dict(raw))
        trade_date = str(rec.get("trade_date") or "").strip()
        if not trade_date:
            continue
        max_board = rec.get("max_consecutive_boards")
        if max_board is None:
            max_board = rec.get("max_board_height")
        promo = rec.get("promotion_rate_1_to_2")
        if promo is None:
            promo = rec.get("first_board_promotion_rate")
        if promo is None:
            promo = rec.get("promotion_rate")
        regime_val = rec.get("regime")
        params_list.append(
            (
                trade_date,
                _clean_float(rec.get("sentiment_score"), 4),
                None if regime_val in (None, "") else str(regime_val),
                _clean_int(rec.get("limit_up_count")),
                _clean_int(rec.get("limit_down_count")),
                _clean_float(rec.get("broken_board_rate"), 6),
                _clean_int(max_board),
                _clean_int(rec.get("first_board_count")),
                _clean_int(rec.get("continuation_count")),
                _clean_float(promo, 6),
                json.dumps(rec, ensure_ascii=False, default=str),
                ts,
            )
        )
    if not params_list:
        return 0
    with pg_connection(dsn) as conn:
        if not table_exists(conn, "market_sentiment_daily"):
            return 0
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO market_sentiment_daily (
                    trade_date, sentiment_score, regime, limit_up_count,
                    limit_down_count, broken_board_rate, max_board_height,
                    first_board_count, continuation_count, promotion_rate,
                    payload_json, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(trade_date) DO UPDATE SET
                    sentiment_score=excluded.sentiment_score,
                    regime=excluded.regime,
                    limit_up_count=excluded.limit_up_count,
                    limit_down_count=excluded.limit_down_count,
                    broken_board_rate=excluded.broken_board_rate,
                    max_board_height=excluded.max_board_height,
                    first_board_count=excluded.first_board_count,
                    continuation_count=excluded.continuation_count,
                    promotion_rate=excluded.promotion_rate,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                params_list,
            )
    return len(params_list)


def compute_and_persist_sentiment_for_date(
    dsn: str | Path | None,
    trade_date: str | None,
) -> dict[str, Any]:
    """计算并落库单个交易日的 ``market_sentiment_daily``（供盘后封账链路调用）。"""
    resolved = resolve_database_url(dsn)
    target = _normalize_date_str(trade_date)
    if not target:
        return {"status": "skipped", "trade_date": "", "upserted": 0}
    frame = compute_sentiment_frame(resolved, target, target)
    if frame.empty:
        return {"status": "empty", "trade_date": target, "upserted": 0}
    records = frame.to_dict("records")
    upserted = _persist_sentiment_records(resolved, records)
    clear_enrichment_cache()
    return {"status": "ok", "trade_date": target, "upserted": upserted}


# ─── 1. 零外网本地历史打板与情绪回填 ─────────────────────────────


def backfill_local_daban_and_sentiment(
    dsn: str | Path | None,
    lookback_days: int = 180,
) -> dict[str, Any]:
    """从本地 PG ``kline_daily`` + ``kline_daily_extras`` 自算回填近 ``lookback_days`` 个交易日。

    保证：
    * 零外网请求；
    * ``limit_board_daily`` 严格使用 ``ON CONFLICT(symbol, trade_date) DO NOTHING``，
      绝不覆盖已有 Tushare 真数据（如 12-31 的封板时间/封单额/题材）；
    * 基于合并后的真实 ``limit_board_daily`` 重算并落库 ``limit_ladder_daily``（含晋级率）；
    * 调用 ``sentiment_factors.compute_sentiment_frame`` 计算并落库 ``market_sentiment_daily``。
    """
    started = time.perf_counter()
    resolved = resolve_database_url(dsn)
    days = max(1, min(int(lookback_days), 1000))

    with open_readonly(resolved) as conn:
        if not table_exists(conn, "kline_daily"):
            return {
                "status": "ok",
                "lookback_days": days,
                "trade_dates_processed": 0,
                "start_date": None,
                "end_date": None,
                "limit_board_inserted": 0,
                "limit_board_preserved": 0,
                "limit_ladder_upserted": 0,
                "sentiment_upserted": 0,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        date_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM kline_daily "
            "ORDER BY trade_date DESC LIMIT %s",
            (days + 15,),
        ).fetchall()
        all_dates = sorted(
            str(r["trade_date"]) for r in date_rows if r and r.get("trade_date")
        )
        if not all_dates:
            return {
                "status": "ok",
                "lookback_days": days,
                "trade_dates_processed": 0,
                "start_date": None,
                "end_date": None,
                "limit_board_inserted": 0,
                "limit_board_preserved": 0,
                "limit_ladder_upserted": 0,
                "sentiment_upserted": 0,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        target_dates = all_dates[-days:]
        start_date = target_dates[0]
        end_date = target_dates[-1]
        load_start = all_dates[0]
        target_set = set(target_dates)

        # 加载证券名称表用于 ST 判断与名称填充
        name_map: dict[str, str] = {}
        if table_exists(conn, "symbol_names"):
            for r in conn.execute("SELECT symbol, name FROM symbol_names").fetchall():
                if r.get("symbol"):
                    name_map[normalize_symbol(r["symbol"])] = str(r.get("name") or "")

        # 加载区间内已有 limit_board_daily（用于保护真数据与衔接连板高度）
        existing_pairs: set[tuple[str, str]] = set()
        existing_u_times: dict[tuple[str, str], int] = {}
        preserved_in_target = 0
        if table_exists(conn, "limit_board_daily"):
            for r in conn.execute(
                """
                SELECT symbol, trade_date, limit_flag, limit_times
                FROM limit_board_daily
                WHERE trade_date >= %s AND trade_date <= %s
                """,
                (load_start, end_date),
            ).fetchall():
                sym = normalize_symbol(r["symbol"])
                td = str(r["trade_date"])
                existing_pairs.add((sym, td))
                if td in target_set:
                    preserved_in_target += 1
                if str(r.get("limit_flag") or "").upper() == "U":
                    existing_u_times[(sym, td)] = _clean_int(r.get("limit_times")) or 1

        # 单条窗口 SQL 预筛可能触板/跌停候选行（在 PG 端过滤 93%+ 非涨跌停普通行）
        has_extras = table_exists(conn, "kline_daily_extras")
        if has_extras:
            candidate_sql = """
                WITH base AS (
                    SELECT
                        k.symbol,
                        k.trade_date,
                        k.open,
                        k.high,
                        k.low,
                        k.close,
                        k.amount,
                        LAG(k.close) OVER (
                            PARTITION BY k.symbol ORDER BY k.trade_date
                        ) AS prev_close,
                        LAG(k.trade_date) OVER (
                            PARTITION BY k.symbol ORDER BY k.trade_date
                        ) AS prev_trade_date,
                        e.up_limit,
                        e.down_limit,
                        e.turnover_rate,
                        e.circ_mv,
                        e.total_mv
                    FROM kline_daily k
                    LEFT JOIN kline_daily_extras e
                        ON e.symbol = k.symbol AND e.trade_date = k.trade_date
                    WHERE k.trade_date >= %s AND k.trade_date <= %s
                )
                SELECT * FROM base
                WHERE (
                    (up_limit IS NOT NULL AND up_limit > 0
                        AND (close + 0.005 >= up_limit OR high + 0.005 >= up_limit))
                    OR (down_limit IS NOT NULL AND down_limit > 0
                        AND close - 0.005 <= down_limit)
                    OR (
                        (up_limit IS NULL OR up_limit <= 0)
                        AND prev_close IS NOT NULL AND prev_close > 0
                        AND (
                            (high / prev_close - 1.0) >= 0.045
                            OR (close / prev_close - 1.0) <= -0.045
                        )
                    )
                )
                ORDER BY symbol ASC, trade_date ASC
            """
        else:
            candidate_sql = """
                WITH base AS (
                    SELECT
                        k.symbol,
                        k.trade_date,
                        k.open,
                        k.high,
                        k.low,
                        k.close,
                        k.amount,
                        LAG(k.close) OVER (
                            PARTITION BY k.symbol ORDER BY k.trade_date
                        ) AS prev_close,
                        LAG(k.trade_date) OVER (
                            PARTITION BY k.symbol ORDER BY k.trade_date
                        ) AS prev_trade_date,
                        NULL::DOUBLE PRECISION AS up_limit,
                        NULL::DOUBLE PRECISION AS down_limit,
                        NULL::DOUBLE PRECISION AS turnover_rate,
                        NULL::DOUBLE PRECISION AS circ_mv,
                        NULL::DOUBLE PRECISION AS total_mv
                    FROM kline_daily k
                    WHERE k.trade_date >= %s AND k.trade_date <= %s
                )
                SELECT * FROM base
                WHERE prev_close IS NOT NULL AND prev_close > 0
                  AND (
                      (high / prev_close - 1.0) >= 0.045
                      OR (close / prev_close - 1.0) <= -0.045
                  )
                ORDER BY symbol ASC, trade_date ASC
            """
        candidate_rows = conn.execute(candidate_sql, (load_start, end_date)).fetchall()

    # 精确判定 U / D / Z 并递推连续涨停板数 limit_times
    synced_at = now_cn().isoformat()
    streak_by_pair: dict[tuple[str, str], int] = dict(existing_u_times)
    insert_rows: list[tuple[Any, ...]] = []

    for row in candidate_rows:
        sym = normalize_symbol(row["symbol"])
        td = str(row["trade_date"])
        close_p = _clean_float(row.get("close"))
        high_p = _clean_float(row.get("high"))
        low_p = _clean_float(row.get("low"))
        open_p = _clean_float(row.get("open"))
        prev_close = _clean_float(row.get("prev_close"))
        prev_td = str(row["prev_trade_date"]) if row.get("prev_trade_date") else None
        if close_p is None or close_p <= 0:
            continue

        name = name_map.get(sym, "")
        is_st = "ST" in name.upper()
        up_lim = _clean_float(row.get("up_limit"))
        down_lim = _clean_float(row.get("down_limit"))
        from_extras = up_lim is not None and up_lim > 0
        if not from_extras:
            if prev_close is None or prev_close <= 0:
                continue
            ratio = _limit_ratio_for(sym, is_st=is_st)
            up_lim = _round_price(prev_close * (1.0 + ratio))
            down_lim = _round_price(prev_close * (1.0 - ratio))
        elif (down_lim is None or down_lim <= 0) and prev_close is not None and prev_close > 0:
            ratio = _limit_ratio_for(sym, is_st=is_st)
            down_lim = _round_price(prev_close * (1.0 - ratio))

        limit_flag: str | None = None
        if up_lim is not None and up_lim > 0:
            if close_p + _TICK_EPSILON >= up_lim:
                # 无 extras 时剔除新股首日无涨跌幅限制暴涨（> 理论涨停价 + 1.5%）
                if from_extras or close_p <= up_lim * 1.015:
                    limit_flag = "U"
            elif (
                down_lim is not None
                and down_lim > 0
                and close_p - _TICK_EPSILON <= down_lim
            ):
                if from_extras or close_p >= down_lim * 0.985:
                    limit_flag = "D"
            elif high_p is not None and high_p + _TICK_EPSILON >= up_lim:
                if from_extras or high_p <= up_lim * 1.015:
                    limit_flag = "Z"

        if limit_flag is None:
            continue

        limit_times: int | None = None
        if limit_flag == "U":
            if (sym, td) in existing_u_times:
                limit_times = existing_u_times[(sym, td)]
            else:
                gap_d = _calendar_gap_days(prev_td, td)
                if prev_td and (gap_d is None or gap_d <= 15):
                    prev_streak = streak_by_pair.get((sym, prev_td), 0)
                else:
                    prev_streak = 0
                limit_times = prev_streak + 1
            streak_by_pair[(sym, td)] = limit_times

        if td not in target_set or (sym, td) in existing_pairs:
            continue

        eff_prev = _resolve_prev_close(
            trade_date=td,
            prev_date=prev_td,
            prev_close=prev_close,
            up_limit=up_lim if from_extras else None,
            down_limit=down_lim if from_extras else None,
        )
        pct_chg = (
            round((close_p / eff_prev - 1.0) * 100.0, 2)
            if eff_prev is not None and eff_prev > 0
            else None
        )
        board_type = _board_type_for(
            limit_flag,
            limit_times,
            open_price=open_p,
            high=high_p,
            low=low_p,
            up_limit=up_lim,
        )
        insert_rows.append(
            (
                sym,
                td,
                _ts_code_for(sym),
                name or None,
                None,
                limit_flag,
                None,
                None,
                None,
                limit_times,
                None,
                None,
                _clean_float(row.get("amount"), 6),
                None,
                _clean_float(row.get("turnover_rate"), 6),
                _clean_float(row.get("circ_mv"), 6),
                _clean_float(row.get("total_mv"), 6),
                close_p,
                pct_chg,
                board_type,
                None,
                None,
                "self_calc.local_backfill",
                synced_at,
            )
        )

    inserted_count = 0
    if insert_rows:
        with pg_connection(resolved) as conn:
            if table_exists(conn, "limit_board_daily"):
                before_row = conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM limit_board_daily
                    WHERE trade_date >= %s AND trade_date <= %s
                    """,
                    (start_date, end_date),
                ).fetchone()
                before_count = int(before_row["c"] or 0) if before_row else 0
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO limit_board_daily (
                            symbol, trade_date, ts_code, name, industry, limit_flag,
                            first_time, last_time, open_times, limit_times, up_stat,
                            fd_amount, amount, limit_amount, turnover_ratio, float_mv,
                            total_mv, close, pct_chg, board_type, theme, limit_reason,
                            source, synced_at
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s,
                            %s, %s
                        )
                        ON CONFLICT(symbol, trade_date) DO NOTHING
                        """,
                        insert_rows,
                    )
                after_row = conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM limit_board_daily
                    WHERE trade_date >= %s AND trade_date <= %s
                    """,
                    (start_date, end_date),
                ).fetchone()
                after_count = int(after_row["c"] or 0) if after_row else 0
                inserted_count = max(0, after_count - before_count)

    # 基于合并后的真实 limit_board_daily 重算并落库 limit_ladder_daily（补齐连板晋级率）
    ladder_upserted = _rebuild_limit_ladder(
        resolved,
        all_dates=all_dates,
        target_dates=target_dates,
        synced_at=synced_at,
    )

    # 计算并落库 market_sentiment_daily（六阶段情绪周期）
    sentiment_upserted = 0
    try:
        frame = compute_sentiment_frame(resolved, start_date, end_date)
        if not frame.empty:
            sentiment_upserted = _persist_sentiment_records(
                resolved, frame.to_dict("records")
            )
    except Exception as exc:  # noqa: BLE001 — 记录错误并向上/或降级
        log.warning("backfill sentiment compute failed: %s", exc)
        raise

    clear_enrichment_cache()
    return {
        "status": "ok",
        "lookback_days": days,
        "trade_dates_processed": len(target_dates),
        "start_date": start_date,
        "end_date": end_date,
        "limit_board_inserted": inserted_count,
        "limit_board_preserved": preserved_in_target,
        "limit_ladder_upserted": ladder_upserted,
        "sentiment_upserted": sentiment_upserted,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def _rebuild_limit_ladder(
    dsn: str,
    *,
    all_dates: list[str],
    target_dates: list[str],
    synced_at: str,
) -> int:
    """基于库内最新 limit_board_daily 聚合写入 limit_ladder_daily（计算晋级率）。"""
    if not target_dates:
        return 0
    target_start = target_dates[0]
    target_end = target_dates[-1]
    start_idx = all_dates.index(target_start)
    prev_seed_date = all_dates[start_idx - 1] if start_idx > 0 else target_start

    with open_readonly(dsn) as conn:
        if not (
            table_exists(conn, "limit_board_daily")
            and table_exists(conn, "limit_ladder_daily")
        ):
            return 0
        rows = conn.execute(
            """
            SELECT trade_date, symbol, name, limit_times, fd_amount,
                   amount, open_times, source
            FROM limit_board_daily
            WHERE limit_flag = 'U'
              AND trade_date >= %s AND trade_date <= %s
            ORDER BY trade_date ASC, COALESCE(fd_amount, 0) DESC, symbol ASC
            """,
            (prev_seed_date, target_end),
        ).fetchall()

    by_date: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_date.setdefault(str(row["trade_date"]), []).append(dict(row))

    # 前一日各连板层级家数，用于计算 promotion_ratio = 当日(k)板数 / 昨日(k-1)板数
    prev_counts: dict[int, int] = {}
    if prev_seed_date != target_start:
        for item in by_date.get(prev_seed_date, []):
            lvl = _clean_int(item.get("limit_times")) or 1
            prev_counts[lvl] = prev_counts.get(lvl, 0) + 1

    ladder_payload: list[tuple[Any, ...]] = []
    for td in target_dates:
        day_items = by_date.get(td, [])
        by_level: dict[int, list[dict[str, Any]]] = {}
        has_tushare = False
        for item in day_items:
            lvl = max(1, _clean_int(item.get("limit_times")) or 1)
            by_level.setdefault(lvl, []).append(item)
            if str(item.get("source") or "").startswith("tushare."):
                has_tushare = True

        src = "aggregate.limit_list_d" if has_tushare else "self_calc.local_backfill"
        cur_counts: dict[int, int] = {}
        for lvl, items in sorted(by_level.items(), key=lambda kv: -kv[0]):
            cur_counts[lvl] = len(items)
            fd_vals = [
                v
                for v in (_clean_float(i.get("fd_amount")) for i in items)
                if v is not None
            ]
            amt_vals = [
                v
                for v in (_clean_float(i.get("amount")) for i in items)
                if v is not None
            ]
            open_vals = [
                v
                for v in (_clean_int(i.get("open_times")) for i in items)
                if v is not None
            ]
            prev_level_count = prev_counts.get(lvl - 1) if lvl > 1 else None
            promo_ratio = (
                round(len(items) / prev_level_count, 4)
                if prev_level_count and prev_level_count > 0
                else None
            )
            symbols_json = json.dumps(
                [
                    {"symbol": i.get("symbol"), "name": i.get("name")}
                    for i in items[:200]
                ],
                ensure_ascii=False,
            )
            ladder_payload.append(
                (
                    td,
                    lvl,
                    len(items),
                    symbols_json,
                    round(sum(fd_vals), 6) if fd_vals else None,
                    round(sum(amt_vals), 6) if amt_vals else None,
                    round(sum(open_vals) / len(open_vals), 4) if open_vals else None,
                    prev_level_count,
                    promo_ratio,
                    src,
                    synced_at,
                )
            )
        prev_counts = cur_counts

    if not ladder_payload:
        return 0

    with pg_connection(dsn) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO limit_ladder_daily (
                    trade_date, ladder_level, stock_count, symbols_json,
                    fd_amount_sum, amount_sum, avg_open_times,
                    prev_level_count, promotion_ratio, source, synced_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(trade_date, ladder_level) DO UPDATE SET
                    stock_count=excluded.stock_count,
                    symbols_json=excluded.symbols_json,
                    fd_amount_sum=excluded.fd_amount_sum,
                    amount_sum=excluded.amount_sum,
                    avg_open_times=excluded.avg_open_times,
                    prev_level_count=excluded.prev_level_count,
                    promotion_ratio=excluded.promotion_ratio,
                    source=excluded.source,
                    synced_at=excluded.synced_at
                """,
                ladder_payload,
            )
    return len(ladder_payload)


# ─── 2. 大盘核心指数 ─────────────────────────────────────────────


def get_market_indices(dsn: str | Path | None, days: int = 60) -> dict[str, Any]:
    """查询 4 大核心指数最新点位、涨跌幅、成交额与近 N 日 sparkline。"""
    resolved = resolve_database_url(dsn)
    limit_days = max(5, min(int(days), 365))
    key = _cache_key(resolved, "indices", limit_days)
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    codes = [code for code, _ in MAJOR_INDICES]
    names = dict(MAJOR_INDICES)

    try:
        with open_readonly(resolved) as conn:
            if not table_exists(conn, "index_daily"):
                return {"trade_date": None, "items": []}
            rows = conn.execute(
                """
                WITH ranked AS (
                    SELECT
                        ts_code, trade_date, open, high, low, close,
                        pre_close, change, pct_chg, volume, amount,
                        ROW_NUMBER() OVER (
                            PARTITION BY ts_code ORDER BY trade_date DESC
                        ) AS rn
                    FROM index_daily
                    WHERE ts_code = ANY(%s)
                )
                SELECT ts_code, trade_date, open, high, low, close,
                       pre_close, change, pct_chg, volume, amount
                FROM ranked
                WHERE rn <= %s
                ORDER BY ts_code ASC, trade_date ASC
                """,
                (codes, limit_days),
            ).fetchall()
    except psycopg.Error as exc:
        log.warning("get_market_indices query failed: %s", exc)
        return {"trade_date": None, "items": []}

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["ts_code"]), []).append(dict(row))

    items: list[dict[str, Any]] = []
    latest_date: str | None = None
    for code, display_name in MAJOR_INDICES:
        series = grouped.get(code)
        if not series:
            continue
        last = series[-1]
        td = str(last["trade_date"])
        if latest_date is None or td > latest_date:
            latest_date = td
        amount = _clean_float(last.get("amount"))
        sparkline = [
            {
                "date": str(r["trade_date"]),
                "close": _clean_float(r.get("close"), 2),
                "pct_chg": _clean_float(r.get("pct_chg"), 2),
            }
            for r in series
        ]
        items.append(
            {
                "ts_code": code,
                "name": names[code],
                "trade_date": td,
                "open": _clean_float(last.get("open"), 2),
                "high": _clean_float(last.get("high"), 2),
                "low": _clean_float(last.get("low"), 2),
                "close": _clean_float(last.get("close"), 2),
                "pre_close": _clean_float(last.get("pre_close"), 2),
                "change": _clean_float(last.get("change"), 2),
                "pct_chg": _clean_float(last.get("pct_chg"), 2),
                "volume": _clean_float(last.get("volume"), 2),
                "amount": amount,
                "amount_yi": round(amount / 1e8, 2) if amount is not None else None,
                "sparkline": sparkline,
            }
        )

    result = _sanitize_json({"trade_date": latest_date, "items": items})
    _CACHE.set(key, result, ttl_seconds=45.0)
    return result


# ─── 3. 全市场涨跌宽度与 11 档直方图 ─────────────────────────────


def _empty_breadth(trade_date: str | None) -> dict[str, Any]:
    return {
        "trade_date": trade_date,
        "total_stocks": 0,
        "up_count": 0,
        "down_count": 0,
        "flat_count": 0,
        "up_ratio": 0.0,
        "limit_up_count": 0,
        "limit_down_count": 0,
        "broken_board_count": 0,
        "broken_board_rate": 0.0,
        "max_board_height": 0,
        "total_amount_yi": 0.0,
        "median_pct_chg": 0.0,
        "distribution": [
            {"bucket": label, "count": 0, "min": lo, "max": hi}
            for label, lo, hi in _BREADTH_BUCKETS
        ],
    }


def _bucket_index(pct: float) -> int:
    if pct < -7.0:
        return 0
    if pct < -5.0:
        return 1
    if pct < -3.0:
        return 2
    if pct < -1.0:
        return 3
    if pct < -1e-9:
        return 4
    if pct <= 1e-9:
        return 5
    if pct <= 1.0:
        return 6
    if pct <= 3.0:
        return 7
    if pct <= 5.0:
        return 8
    if pct <= 7.0:
        return 9
    return 10


def get_market_breadth(
    dsn: str | Path | None,
    trade_date: str | None = None,
) -> dict[str, Any]:
    """基于 ``kline_daily`` + ``limit_board_daily`` 计算全市场涨跌宽度与 11 档分布。"""
    resolved = resolve_database_url(dsn)
    norm_date = _normalize_date_str(trade_date)
    key = _cache_key(resolved, "breadth", norm_date or "latest")
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    try:
        with open_readonly(resolved) as conn:
            if not table_exists(conn, "kline_daily"):
                return _empty_breadth(norm_date)
            if norm_date is None:
                row = conn.execute(
                    "SELECT MAX(trade_date) AS d FROM kline_daily"
                ).fetchone()
                target_date = str(row["d"]) if row and row.get("d") else None
            else:
                target_date = norm_date
            if not target_date:
                return _empty_breadth(None)

            prev_row = conn.execute(
                "SELECT MAX(trade_date) AS d FROM kline_daily WHERE trade_date < %s",
                (target_date,),
            ).fetchone()
            prev_date = str(prev_row["d"]) if prev_row and prev_row.get("d") else None

            has_extras = table_exists(conn, "kline_daily_extras")
            if prev_date and has_extras:
                day_rows = conn.execute(
                    """
                    SELECT t.symbol, t.close, t.amount, p.close AS prev_close,
                           e.up_limit, e.down_limit
                    FROM kline_daily t
                    LEFT JOIN kline_daily p
                        ON p.symbol = t.symbol AND p.trade_date = %s
                    LEFT JOIN kline_daily_extras e
                        ON e.symbol = t.symbol AND e.trade_date = t.trade_date
                    WHERE t.trade_date = %s
                    """,
                    (prev_date, target_date),
                ).fetchall()
            elif prev_date:
                day_rows = conn.execute(
                    """
                    SELECT t.symbol, t.close, t.amount, p.close AS prev_close,
                           NULL::DOUBLE PRECISION AS up_limit,
                           NULL::DOUBLE PRECISION AS down_limit
                    FROM kline_daily t
                    LEFT JOIN kline_daily p
                        ON p.symbol = t.symbol AND p.trade_date = %s
                    WHERE t.trade_date = %s
                    """,
                    (prev_date, target_date),
                ).fetchall()
            elif has_extras:
                day_rows = conn.execute(
                    """
                    SELECT t.symbol, t.close, t.amount,
                           NULL::DOUBLE PRECISION AS prev_close,
                           e.up_limit, e.down_limit
                    FROM kline_daily t
                    LEFT JOIN kline_daily_extras e
                        ON e.symbol = t.symbol AND e.trade_date = t.trade_date
                    WHERE t.trade_date = %s
                    """,
                    (target_date,),
                ).fetchall()
            else:
                day_rows = conn.execute(
                    """
                    SELECT symbol, close, amount,
                           NULL::DOUBLE PRECISION AS prev_close,
                           NULL::DOUBLE PRECISION AS up_limit,
                           NULL::DOUBLE PRECISION AS down_limit
                    FROM kline_daily
                    WHERE trade_date = %s
                    """,
                    (target_date,),
                ).fetchall()

            limit_up = 0
            limit_down = 0
            broken = 0
            max_board_height = 0
            if table_exists(conn, "limit_board_daily"):
                lb_row = conn.execute(
                    """
                    SELECT
                        SUM(CASE WHEN limit_flag = 'U' THEN 1 ELSE 0 END) AS up_cnt,
                        SUM(CASE WHEN limit_flag = 'D' THEN 1 ELSE 0 END) AS down_cnt,
                        SUM(CASE WHEN limit_flag = 'Z' THEN 1 ELSE 0 END) AS broken_cnt,
                        MAX(CASE WHEN limit_flag = 'U' THEN limit_times ELSE NULL END) AS max_h
                    FROM limit_board_daily
                    WHERE trade_date = %s
                    """,
                    (target_date,),
                ).fetchone()
                if lb_row:
                    limit_up = int(lb_row["up_cnt"] or 0)
                    limit_down = int(lb_row["down_cnt"] or 0)
                    broken = int(lb_row["broken_cnt"] or 0)
                    max_board_height = int(lb_row["max_h"] or 0)
    except psycopg.Error as exc:
        log.warning("get_market_breadth query failed: %s", exc)
        return _empty_breadth(norm_date)

    if not day_rows:
        return _empty_breadth(target_date)

    up_count = 0
    down_count = 0
    flat_count = 0
    total_amount = 0.0
    pct_values: list[float] = []
    bucket_counts = [0] * len(_BREADTH_BUCKETS)

    for row in day_rows:
        amt = _clean_float(row.get("amount"))
        if amt is not None and amt > 0:
            total_amount += amt
        close_p = _clean_float(row.get("close"))
        prev_p = _resolve_prev_close(
            trade_date=target_date,
            prev_date=prev_date,
            prev_close=_clean_float(row.get("prev_close")),
            up_limit=_clean_float(row.get("up_limit")),
            down_limit=_clean_float(row.get("down_limit")),
        )
        if close_p is None or prev_p is None or prev_p <= 0:
            continue
        pct = (close_p / prev_p - 1.0) * 100.0
        pct_values.append(pct)
        if pct > 1e-9:
            up_count += 1
        elif pct < -1e-9:
            down_count += 1
        else:
            flat_count += 1
        bucket_counts[_bucket_index(pct)] += 1

    sample = len(pct_values)
    touched = limit_up + broken
    result = _sanitize_json(
        {
            "trade_date": target_date,
            "total_stocks": len(day_rows),
            "up_count": up_count,
            "down_count": down_count,
            "flat_count": flat_count,
            "up_ratio": round(up_count / sample, 4) if sample > 0 else 0.0,
            "limit_up_count": limit_up,
            "limit_down_count": limit_down,
            "broken_board_count": broken,
            "broken_board_rate": round(broken / touched, 4) if touched > 0 else 0.0,
            "max_board_height": max_board_height,
            "total_amount_yi": round(total_amount / 1e8, 2),
            "median_pct_chg": (
                round(statistics.median(pct_values), 2) if pct_values else 0.0
            ),
            "distribution": [
                {
                    "bucket": label,
                    "count": bucket_counts[idx],
                    "min": lo,
                    "max": hi,
                }
                for idx, (label, lo, hi) in enumerate(_BREADTH_BUCKETS)
            ],
        }
    )
    _CACHE.set(key, result, ttl_seconds=45.0)
    return result


# ─── 4. 标准技术指标纯函数 ───────────────────────────────────────


def _compute_sma(values: list[float | None], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    window_sum = 0.0
    valid_count = 0
    for idx, val in enumerate(values):
        if val is not None:
            window_sum += val
            valid_count += 1
        if idx >= period:
            old = values[idx - period]
            if old is not None:
                window_sum -= old
                valid_count -= 1
        if idx >= period - 1 and valid_count == period:
            out[idx] = round(window_sum / period, 4)
    return out


def _compute_macd(
    closes: list[float | None],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> dict[str, list[float | None]]:
    n = len(closes)
    dif: list[float | None] = [None] * n
    dea: list[float | None] = [None] * n
    hist: list[float | None] = [None] * n
    if n == 0:
        return {"dif": dif, "dea": dea, "hist": hist}

    k_fast = 2.0 / (fast + 1.0)
    k_slow = 2.0 / (slow + 1.0)
    k_sig = 2.0 / (signal + 1.0)
    ema_fast: float | None = None
    ema_slow: float | None = None
    ema_sig: float | None = None

    for idx, close in enumerate(closes):
        if close is None:
            continue
        if ema_fast is None or ema_slow is None:
            ema_fast = close
            ema_slow = close
        else:
            ema_fast = ema_fast * (1.0 - k_fast) + close * k_fast
            ema_slow = ema_slow * (1.0 - k_slow) + close * k_slow
        d_val = ema_fast - ema_slow
        if ema_sig is None:
            ema_sig = d_val
        else:
            ema_sig = ema_sig * (1.0 - k_sig) + d_val * k_sig
        h_val = 2.0 * (d_val - ema_sig)
        dif[idx] = round(d_val, 4)
        dea[idx] = round(ema_sig, 4)
        hist[idx] = round(h_val, 4)

    return {"dif": dif, "dea": dea, "hist": hist}


def _compute_rsi(closes: list[float | None], period: int) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= period or period <= 0:
        return out

    gains: list[float] = [0.0] * n
    losses: list[float] = [0.0] * n
    valid_delta = [False] * n
    for i in range(1, n):
        cur = closes[i]
        prev = closes[i - 1]
        if cur is None or prev is None:
            continue
        diff = cur - prev
        gains[i] = diff if diff > 0.0 else 0.0
        losses[i] = -diff if diff < 0.0 else 0.0
        valid_delta[i] = True

    if not all(valid_delta[1 : period + 1]):
        return out

    avg_gain = sum(gains[1 : period + 1]) / period
    avg_loss = sum(losses[1 : period + 1]) / period

    def _to_rsi(g: float, loss: float) -> float:
        if g == 0.0 and loss == 0.0:
            return 50.0
        if loss == 0.0:
            return 100.0
        rs = g / loss
        val = 100.0 - (100.0 / (1.0 + rs))
        return round(max(0.0, min(100.0, val)), 2)

    out[period] = _to_rsi(avg_gain, avg_loss)
    for i in range(period + 1, n):
        if not valid_delta[i]:
            continue
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i] = _to_rsi(avg_gain, avg_loss)
    return out


def _compute_boll(
    closes: list[float | None],
    period: int = 20,
    multiplier: float = 2.0,
) -> dict[str, list[float | None]]:
    n = len(closes)
    upper: list[float | None] = [None] * n
    mid: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    if n < period or period <= 0:
        return {"upper": upper, "mid": mid, "lower": lower}

    for i in range(period - 1, n):
        window = closes[i - period + 1 : i + 1]
        if any(v is None for v in window):
            continue
        nums = [float(v) for v in window if v is not None]
        mean_val = sum(nums) / period
        variance = sum((x - mean_val) ** 2 for x in nums) / period
        std = math.sqrt(variance)
        mid[i] = round(mean_val, 4)
        upper[i] = round(mean_val + multiplier * std, 4)
        lower[i] = round(mean_val - multiplier * std, 4)

    return {"upper": upper, "mid": mid, "lower": lower}


def compute_technical_indicators(
    kline_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """纯函数计算 MA5/10/20/60、MACD(12,26,9)、RSI(6,12,24)、BOLL(20,2)。

    严格无 NaN / Inf 泄露（不足窗口处为 ``None``）。
    """
    dates = [
        str(r.get("date") or r.get("trade_date") or "") for r in kline_rows
    ]
    closes = [_clean_float(r.get("close")) for r in kline_rows]
    return {
        "dates": dates,
        "ma5": _compute_sma(closes, 5),
        "ma10": _compute_sma(closes, 10),
        "ma20": _compute_sma(closes, 20),
        "ma60": _compute_sma(closes, 60),
        "macd": _compute_macd(closes),
        "rsi": {
            "rsi6": _compute_rsi(closes, 6),
            "rsi12": _compute_rsi(closes, 12),
            "rsi24": _compute_rsi(closes, 24),
        },
        "boll": _compute_boll(closes),
    }


def _slice_indicators(indicators: dict[str, Any], tail: int) -> dict[str, Any]:
    if tail <= 0:
        return indicators
    return {
        "dates": indicators["dates"][-tail:],
        "ma5": indicators["ma5"][-tail:],
        "ma10": indicators["ma10"][-tail:],
        "ma20": indicators["ma20"][-tail:],
        "ma60": indicators["ma60"][-tail:],
        "macd": {k: v[-tail:] for k, v in indicators["macd"].items()},
        "rsi": {k: v[-tail:] for k, v in indicators["rsi"].items()},
        "boll": {k: v[-tail:] for k, v in indicators["boll"].items()},
    }


# ─── 5. 极速内存搜股（Cmd+K）──────────────────────────────────────


def _get_stock_search_index(dsn: str) -> list[dict[str, Any]]:
    key = _cache_key(dsn, "search_index")
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    name_map: dict[str, str] = {}
    quote_map: dict[str, dict[str, Any]] = {}
    latest_date: str | None = None

    try:
        with open_readonly(dsn) as conn:
            if table_exists(conn, "symbol_names"):
                for r in conn.execute("SELECT symbol, name FROM symbol_names").fetchall():
                    sym = normalize_symbol(r["symbol"])
                    if sym:
                        name_map[sym] = str(r.get("name") or "")

            if table_exists(conn, "kline_daily"):
                d_row = conn.execute(
                    "SELECT MAX(trade_date) AS d FROM kline_daily"
                ).fetchone()
                latest_date = str(d_row["d"]) if d_row and d_row.get("d") else None
                if latest_date:
                    prev_row = conn.execute(
                        "SELECT MAX(trade_date) AS d FROM kline_daily "
                        "WHERE trade_date < %s",
                        (latest_date,),
                    ).fetchone()
                    prev_date = (
                        str(prev_row["d"]) if prev_row and prev_row.get("d") else None
                    )
                    has_extras = table_exists(conn, "kline_daily_extras")
                    if prev_date and has_extras:
                        q_rows = conn.execute(
                            """
                            SELECT t.symbol, t.close, t.amount, p.close AS prev_close,
                                   e.up_limit, e.down_limit
                            FROM kline_daily t
                            LEFT JOIN kline_daily p
                                ON p.symbol = t.symbol AND p.trade_date = %s
                            LEFT JOIN kline_daily_extras e
                                ON e.symbol = t.symbol AND e.trade_date = t.trade_date
                            WHERE t.trade_date = %s
                            """,
                            (prev_date, latest_date),
                        ).fetchall()
                    elif prev_date:
                        q_rows = conn.execute(
                            """
                            SELECT t.symbol, t.close, t.amount, p.close AS prev_close,
                                   NULL::DOUBLE PRECISION AS up_limit,
                                   NULL::DOUBLE PRECISION AS down_limit
                            FROM kline_daily t
                            LEFT JOIN kline_daily p
                                ON p.symbol = t.symbol AND p.trade_date = %s
                            WHERE t.trade_date = %s
                            """,
                            (prev_date, latest_date),
                        ).fetchall()
                    elif has_extras:
                        q_rows = conn.execute(
                            """
                            SELECT t.symbol, t.close, t.amount,
                                   NULL::DOUBLE PRECISION AS prev_close,
                                   e.up_limit, e.down_limit
                            FROM kline_daily t
                            LEFT JOIN kline_daily_extras e
                                ON e.symbol = t.symbol AND e.trade_date = t.trade_date
                            WHERE t.trade_date = %s
                            """,
                            (latest_date,),
                        ).fetchall()
                    else:
                        q_rows = conn.execute(
                            """
                            SELECT symbol, close, amount,
                                   NULL::DOUBLE PRECISION AS prev_close,
                                   NULL::DOUBLE PRECISION AS up_limit,
                                   NULL::DOUBLE PRECISION AS down_limit
                            FROM kline_daily
                            WHERE trade_date = %s
                            """,
                            (latest_date,),
                        ).fetchall()
                    for r in q_rows:
                        sym = normalize_symbol(r["symbol"])
                        close_p = _clean_float(r.get("close"), 2)
                        prev_p = _resolve_prev_close(
                            trade_date=latest_date,
                            prev_date=prev_date,
                            prev_close=_clean_float(r.get("prev_close")),
                            up_limit=_clean_float(r.get("up_limit")),
                            down_limit=_clean_float(r.get("down_limit")),
                        )
                        amt = _clean_float(r.get("amount"))
                        pct = (
                            round((close_p / prev_p - 1.0) * 100.0, 2)
                            if close_p is not None and prev_p is not None and prev_p > 0
                            else None
                        )
                        quote_map[sym] = {
                            "close": close_p,
                            "pct_chg": pct,
                            "amount_yi": (
                                round(amt / 1e8, 2) if amt is not None else None
                            ),
                            "trade_date": latest_date,
                        }
    except psycopg.Error as exc:
        log.warning("build stock search index failed: %s", exc)
        return []

    all_symbols = sorted(set(name_map) | set(quote_map))
    index: list[dict[str, Any]] = []
    for sym in all_symbols:
        name = name_map.get(sym, "")
        q = quote_map.get(sym) or {}
        index.append(
            {
                "symbol": sym,
                "name": name,
                "_name_lower": name.lower(),
                "close": q.get("close"),
                "pct_chg": q.get("pct_chg"),
                "amount_yi": q.get("amount_yi"),
                "trade_date": q.get("trade_date") or latest_date,
            }
        )

    _CACHE.set(key, index, ttl_seconds=60.0)
    return index


def search_stocks(
    dsn: str | Path | None,
    query: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """基于内存索引按 6 位代码前缀或名称模糊匹配股票，响应 < 2ms。"""
    resolved = resolve_database_url(dsn)
    top_n = max(1, min(int(limit), 50))
    index = _get_stock_search_index(resolved)
    if not index:
        return []

    q = str(query or "").strip()
    q_lower = q.lower()
    if not q:
        ranked = sorted(
            index,
            key=lambda item: (-(item["amount_yi"] or 0.0), item["symbol"]),
        )[:top_n]
        return [
            {k: v for k, v in item.items() if k != "_name_lower"} for item in ranked
        ]

    matches: list[tuple[int, float, str, dict[str, Any]]] = []
    for item in index:
        sym = item["symbol"]
        name_l = item["_name_lower"]
        if sym == q:
            prio = 0
        elif sym.startswith(q):
            prio = 1
        elif name_l and name_l == q_lower:
            prio = 2
        elif name_l and name_l.startswith(q_lower):
            prio = 3
        elif q in sym:
            prio = 4
        elif name_l and q_lower in name_l:
            prio = 5
        else:
            continue
        matches.append((prio, -(item["amount_yi"] or 0.0), sym, item))

    matches.sort(key=lambda t: (t[0], t[1], t[2]))
    return [
        {k: v for k, v in item.items() if k != "_name_lower"}
        for _, _, _, item in matches[:top_n]
    ]


# ─── 6. 个股 360° 全景聚合 ───────────────────────────────────────


def get_stock_profile_360(
    dsn: str | Path | None,
    symbol: str,
    days: int = 120,
    container: Any | None = None,
) -> dict[str, Any]:
    """个股 360° 全景聚合（行情+技术指标+估值+资金流+涨停股性+龙虎榜游资+概念+公告）。"""
    resolved = resolve_database_url(dsn)
    code = normalize_symbol(symbol)
    query_days = max(20, min(int(days), 365))
    warmup_days = query_days + 65

    name = ""
    raw_kline: list[dict[str, Any]] = []
    valuation: dict[str, Any] | None = None
    moneyflow_items: list[dict[str, Any]] = []
    limit_items: list[dict[str, Any]] = []
    dt_records: list[dict[str, Any]] = []
    dt_seats: list[dict[str, Any]] = []

    try:
        with open_readonly(resolved) as conn:
            if table_exists(conn, "symbol_names"):
                nrow = conn.execute(
                    "SELECT name FROM symbol_names WHERE symbol = %s", (code,)
                ).fetchone()
                if nrow and nrow.get("name"):
                    name = str(nrow["name"])

            if table_exists(conn, "kline_daily"):
                krows = conn.execute(
                    """
                    SELECT trade_date, open, high, low, close, volume, amount
                    FROM kline_daily
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT %s
                    """,
                    (code, warmup_days),
                ).fetchall()
                raw_kline = [
                    {
                        "date": str(r["trade_date"]),
                        "open": _clean_float(r.get("open"), 4),
                        "high": _clean_float(r.get("high"), 4),
                        "low": _clean_float(r.get("low"), 4),
                        "close": _clean_float(r.get("close"), 4),
                        "volume": _clean_float(r.get("volume"), 2),
                        "amount": _clean_float(r.get("amount"), 2),
                    }
                    for r in reversed(krows)
                ]

            if table_exists(conn, "kline_daily_extras"):
                erow = conn.execute(
                    """
                    SELECT trade_date, pe_ttm, pb, ps_ttm, turnover_rate,
                           turnover_rate_f, volume_ratio, total_mv, circ_mv,
                           up_limit, down_limit, adj_factor
                    FROM kline_daily_extras
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT 1
                    """,
                    (code,),
                ).fetchone()
                if erow:
                    total_mv = _clean_float(erow.get("total_mv"), 2)
                    circ_mv = _clean_float(erow.get("circ_mv"), 2)
                    valuation = {
                        "trade_date": str(erow["trade_date"]),
                        "pe_ttm": _clean_float(erow.get("pe_ttm"), 4),
                        "pb": _clean_float(erow.get("pb"), 4),
                        "ps_ttm": _clean_float(erow.get("ps_ttm"), 4),
                        "turnover_rate": _clean_float(erow.get("turnover_rate"), 4),
                        "turnover_rate_f": _clean_float(
                            erow.get("turnover_rate_f"), 4
                        ),
                        "volume_ratio": _clean_float(erow.get("volume_ratio"), 4),
                        "total_mv": total_mv,
                        "circ_mv": circ_mv,
                        "total_mv_yi": (
                            round(total_mv / 1e8, 2) if total_mv is not None else None
                        ),
                        "circ_mv_yi": (
                            round(circ_mv / 1e8, 2) if circ_mv is not None else None
                        ),
                        "up_limit": _clean_float(erow.get("up_limit"), 2),
                        "down_limit": _clean_float(erow.get("down_limit"), 2),
                        "adj_factor": _clean_float(erow.get("adj_factor"), 4),
                    }

            if table_exists(conn, "moneyflow_daily"):
                mf_rows = conn.execute(
                    """
                    SELECT trade_date, buy_sm_amount, sell_sm_amount,
                           buy_md_amount, sell_md_amount,
                           buy_lg_amount, sell_lg_amount,
                           buy_elg_amount, sell_elg_amount, net_mf_amount
                    FROM moneyflow_daily
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT 20
                    """,
                    (code,),
                ).fetchall()
                for r in reversed(mf_rows):
                    b_elg = _clean_float(r.get("buy_elg_amount"), 2) or 0.0
                    s_elg = _clean_float(r.get("sell_elg_amount"), 2) or 0.0
                    b_lg = _clean_float(r.get("buy_lg_amount"), 2) or 0.0
                    s_lg = _clean_float(r.get("sell_lg_amount"), 2) or 0.0
                    b_md = _clean_float(r.get("buy_md_amount"), 2) or 0.0
                    s_md = _clean_float(r.get("sell_md_amount"), 2) or 0.0
                    b_sm = _clean_float(r.get("buy_sm_amount"), 2) or 0.0
                    s_sm = _clean_float(r.get("sell_sm_amount"), 2) or 0.0
                    elg_net = round(b_elg - s_elg, 2)
                    lg_net = round(b_lg - s_lg, 2)
                    md_net = round(b_md - s_md, 2)
                    sm_net = round(b_sm - s_sm, 2)
                    main_net = round(elg_net + lg_net, 2)
                    moneyflow_items.append(
                        {
                            "trade_date": str(r["trade_date"]),
                            "main_net_inflow": main_net,
                            "main_net_inflow_wan": round(main_net / 1e4, 2),
                            "elg_net": elg_net,
                            "lg_net": lg_net,
                            "md_net": md_net,
                            "sm_net": sm_net,
                            "net_mf_amount": _clean_float(r.get("net_mf_amount"), 2),
                            "buy_elg_amount": _clean_float(r.get("buy_elg_amount"), 2),
                            "sell_elg_amount": _clean_float(
                                r.get("sell_elg_amount"), 2
                            ),
                            "buy_lg_amount": _clean_float(r.get("buy_lg_amount"), 2),
                            "sell_lg_amount": _clean_float(r.get("sell_lg_amount"), 2),
                            "buy_md_amount": _clean_float(r.get("buy_md_amount"), 2),
                            "sell_md_amount": _clean_float(r.get("sell_md_amount"), 2),
                            "buy_sm_amount": _clean_float(r.get("buy_sm_amount"), 2),
                            "sell_sm_amount": _clean_float(r.get("sell_sm_amount"), 2),
                        }
                    )

            if table_exists(conn, "limit_board_daily"):
                lb_rows = conn.execute(
                    """
                    SELECT trade_date, name, limit_flag, limit_times, first_time,
                           last_time, open_times, fd_amount, amount, turnover_ratio,
                           pct_chg, board_type, theme, limit_reason, source
                    FROM limit_board_daily
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT 60
                    """,
                    (code,),
                ).fetchall()
                for r in lb_rows:
                    if not name and r.get("name"):
                        name = str(r["name"])
                    fd_amt = _clean_float(r.get("fd_amount"), 2)
                    limit_items.append(
                        {
                            "trade_date": str(r["trade_date"]),
                            "limit_flag": str(r.get("limit_flag") or ""),
                            "limit_times": _clean_int(r.get("limit_times")),
                            "first_time": r.get("first_time"),
                            "last_time": r.get("last_time"),
                            "open_times": _clean_int(r.get("open_times")),
                            "fd_amount": fd_amt,
                            "fd_amount_yi": (
                                round(fd_amt / 1e8, 2) if fd_amt is not None else None
                            ),
                            "amount": _clean_float(r.get("amount"), 2),
                            "turnover_ratio": _clean_float(
                                r.get("turnover_ratio"), 2
                            ),
                            "pct_chg": _clean_float(r.get("pct_chg"), 2),
                            "board_type": r.get("board_type"),
                            "theme": r.get("theme"),
                            "limit_reason": r.get("limit_reason"),
                            "source": r.get("source"),
                        }
                    )

            if table_exists(conn, "dragon_tiger_daily"):
                dt_rows = conn.execute(
                    """
                    SELECT trade_date, reason, name, close, pct_change, turnover_rate,
                           amount, l_buy, l_sell, l_amount, net_amount, net_rate,
                           amount_rate, float_values, source
                    FROM dragon_tiger_daily
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT 30
                    """,
                    (code,),
                ).fetchall()
                for r in dt_rows:
                    if not name and r.get("name"):
                        name = str(r["name"])
                    dt_records.append(dict(r))

            if table_exists(conn, "dragon_tiger_seat_daily"):
                seat_rows = conn.execute(
                    """
                    SELECT trade_date, seat_name, side, reason, stock_name,
                           buy_amount, buy_rate, sell_amount, sell_rate,
                           net_amount, seat_count, source
                    FROM dragon_tiger_seat_daily
                    WHERE symbol = %s
                    ORDER BY trade_date DESC, COALESCE(net_amount, 0) DESC
                    LIMIT 60
                    """,
                    (code,),
                ).fetchall()
                dt_seats = [dict(r) for r in seat_rows]
    except psycopg.Error as exc:
        log.warning("get_stock_profile_360 db query failed for %s: %s", code, exc)

    # 计算技术指标并截取最近 query_days 根 K 线
    full_indicators = compute_technical_indicators(raw_kline)
    # 逐日计算相对前收涨跌幅
    full_pct: list[float | None] = [None] * len(raw_kline)
    for i in range(1, len(raw_kline)):
        c_cur = raw_kline[i]["close"]
        c_prev = raw_kline[i - 1]["close"]
        if c_cur is not None and c_prev is not None and c_prev > 0:
            full_pct[i] = round((c_cur / c_prev - 1.0) * 100.0, 2)

    slice_start = max(0, len(raw_kline) - query_days)
    kline_out: list[dict[str, Any]] = []
    for idx in range(slice_start, len(raw_kline)):
        bar = dict(raw_kline[idx])
        bar["pct_chg"] = full_pct[idx]
        bar["ma5"] = full_indicators["ma5"][idx]
        bar["ma10"] = full_indicators["ma10"][idx]
        bar["ma20"] = full_indicators["ma20"][idx]
        bar["ma60"] = full_indicators["ma60"][idx]
        kline_out.append(bar)
    indicators_out = _slice_indicators(full_indicators, len(kline_out))

    latest: dict[str, Any] | None = None
    if raw_kline:
        last_bar = raw_kline[-1]
        prev_bar_date = raw_kline[-2]["date"] if len(raw_kline) >= 2 else None
        raw_prev_close = raw_kline[-2]["close"] if len(raw_kline) >= 2 else None
        val_same_day = (
            valuation is not None and valuation.get("trade_date") == last_bar["date"]
        )
        prev_close = _resolve_prev_close(
            trade_date=last_bar["date"],
            prev_date=prev_bar_date,
            prev_close=raw_prev_close,
            up_limit=valuation.get("up_limit") if val_same_day and valuation else None,
            down_limit=(
                valuation.get("down_limit") if val_same_day and valuation else None
            ),
        )
        close_v = last_bar["close"]
        change_v = (
            round(close_v - prev_close, 4)
            if close_v is not None and prev_close is not None
            else None
        )
        pct_v = (
            round((close_v / prev_close - 1.0) * 100.0, 2)
            if close_v is not None and prev_close is not None and prev_close > 0
            else full_pct[-1]
        )
        if kline_out and pct_v is not None:
            kline_out[-1]["pct_chg"] = pct_v
        amt_v = last_bar["amount"]
        latest = {
            "date": last_bar["date"],
            "open": last_bar["open"],
            "high": last_bar["high"],
            "low": last_bar["low"],
            "close": close_v,
            "prev_close": prev_close,
            "change": change_v,
            "pct_chg": pct_v,
            "volume": last_bar["volume"],
            "amount": amt_v,
            "amount_yi": round(amt_v / 1e8, 2) if amt_v is not None else None,
        }

    # 涨停股性统计
    lu_cnt = sum(1 for item in limit_items if item["limit_flag"] == "U")
    zb_cnt = sum(1 for item in limit_items if item["limit_flag"] == "Z")
    ld_cnt = sum(1 for item in limit_items if item["limit_flag"] == "D")
    max_lt = max(
        (item["limit_times"] or 0 for item in limit_items if item["limit_flag"] == "U"),
        default=0,
    )
    seal_rate = (
        round(lu_cnt / (lu_cnt + zb_cnt), 4) if (lu_cnt + zb_cnt) > 0 else None
    )

    # 游资拆解（仅在有龙虎榜记录时调用，缺数据时优雅返回 None）
    hot_money_analysis: dict[str, Any] | None = None
    latest_dt_date = (
        str(dt_seats[0]["trade_date"])
        if dt_seats
        else (str(dt_records[0]["trade_date"]) if dt_records else None)
    )
    if latest_dt_date:
        try:
            from strategy.daban_hotmoney.follow import explain_stock_hot_money

            hot_money_analysis = explain_stock_hot_money(
                resolved, symbol=code, as_of_date=latest_dt_date
            )
        except Exception as exc:  # noqa: BLE001 — 游资拆解失败优雅降级
            log.debug("explain_stock_hot_money degraded for %s: %s", code, exc)
            hot_money_analysis = None

    # 概念标签与公告（优先从容器漏斗/公告服务读取，缺省空列表）
    concepts: list[Any] = []
    notices: list[dict[str, Any]] = []
    if container is not None:
        funnel_svc = getattr(container, "funnel_service", None)
        if funnel_svc is not None:
            entry = getattr(funnel_svc, "entries", {}).get(code)
            if isinstance(entry, Mapping):
                if not name and entry.get("name"):
                    name = str(entry["name"])
                tags = entry.get("concept_tags") or []
                if isinstance(tags, list):
                    concepts = list(tags)
        notice_svc = getattr(container, "notice_service", None)
        if notice_svc is not None:
            n_entry = getattr(notice_svc, "entries", {}).get(code)
            if isinstance(n_entry, Mapping):
                if not name and n_entry.get("name"):
                    name = str(n_entry["name"])
                raw_notices = n_entry.get("notices") or []
                if isinstance(raw_notices, list) and raw_notices:
                    notices = [
                        {
                            **dict(n),
                            "score": n_entry.get("score"),
                            "pool": n_entry.get("pool"),
                            "reason": n_entry.get("reason", ""),
                        }
                        for n in raw_notices
                        if isinstance(n, Mapping)
                    ]
                elif n_entry.get("title"):
                    notices = [
                        {
                            "title": n_entry.get("title"),
                            "notice_type": n_entry.get("notice_type", ""),
                            "notice_date": n_entry.get("notice_date", ""),
                            "url": n_entry.get("url", ""),
                            "score": n_entry.get("score"),
                            "pool": n_entry.get("pool"),
                            "reason": n_entry.get("reason", ""),
                        }
                    ]

    # 若漏斗无概念标签但涨停板有题材记录，补充提取展示
    if not concepts and limit_items:
        seen_themes: set[str] = set()
        for item in limit_items:
            raw_theme = str(item.get("theme") or "").strip()
            if not raw_theme:
                continue
            for part in raw_theme.replace("，", "、").replace(",", "、").split("、"):
                t = part.strip()
                if t and t not in seen_themes:
                    seen_themes.add(t)
                    concepts.append({"name": t, "source": "limit_board"})
                if len(concepts) >= 6:
                    break
            if len(concepts) >= 6:
                break

    return _sanitize_json(
        {
            "symbol": code,
            "name": name,
            "latest": latest,
            "kline": kline_out,
            "indicators": indicators_out,
            "valuation": valuation,
            "moneyflow": {
                "latest": moneyflow_items[-1] if moneyflow_items else None,
                "items": moneyflow_items,
            },
            "limit_history": {
                "stats": {
                    "window_days": 60,
                    "limit_up_count": lu_cnt,
                    "broken_board_count": zb_cnt,
                    "limit_down_count": ld_cnt,
                    "max_limit_times": max_lt,
                    "seal_success_rate": seal_rate,
                },
                "items": limit_items,
            },
            "dragon_tiger": {
                "records": dt_records,
                "seats": dt_seats,
                "hot_money_analysis": hot_money_analysis,
            },
            "concepts": concepts,
            "notices": notices,
        }
    )


# ─── 7. 情绪周期读取 + 择时仓位计划 ──────────────────────────────


def _parse_sentiment_row(row: Mapping[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    raw_json = row.get("payload_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                payload = parsed
        except (TypeError, ValueError):
            payload = {}

    max_h = _clean_int(row.get("max_board_height"))
    if max_h is None:
        max_h = _clean_int(payload.get("max_consecutive_boards"))
    promo = _clean_float(row.get("promotion_rate"), 4)
    if promo is None:
        promo = _clean_float(payload.get("promotion_rate_1_to_2"), 4)

    return _sanitize_json(
        {
            "trade_date": str(row["trade_date"]),
            "sentiment_score": _clean_float(row.get("sentiment_score"), 2),
            "regime": row.get("regime") or payload.get("regime"),
            "limit_up_count": _clean_int(row.get("limit_up_count")),
            "limit_down_count": _clean_int(row.get("limit_down_count")),
            "broken_board_count": _clean_int(payload.get("broken_board_count")),
            "broken_board_rate": _clean_float(row.get("broken_board_rate"), 4),
            "max_board_height": max_h,
            "first_board_count": _clean_int(row.get("first_board_count")),
            "continuation_count": _clean_int(row.get("continuation_count")),
            "promotion_rate": promo,
            "up_ratio": _clean_float(payload.get("up_ratio"), 4),
            "money_making_effect": _clean_float(
                payload.get("money_making_effect"), 4
            ),
            "yesterday_limit_up_premium_close_mean": _clean_float(
                payload.get("yesterday_limit_up_premium_close_mean"), 4
            ),
            "prev_regime": payload.get("prev_regime"),
            "prev_sentiment_score": _clean_float(
                payload.get("prev_sentiment_score"), 2
            ),
            "updated_at": row.get("updated_at"),
        }
    )


def get_market_sentiment_summary(
    dsn: str | Path | None,
    *,
    history_days: int = 30,
    trade_date: str | None = None,
) -> dict[str, Any]:
    """查询最新情绪快照与近 N 日情绪周期曲线（升序）。"""
    resolved = resolve_database_url(dsn)
    limit_n = max(1, min(int(history_days), 365))
    norm_date = _normalize_date_str(trade_date)
    key = _cache_key(resolved, "sentiment_summary", limit_n, norm_date or "latest")
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    try:
        with open_readonly(resolved) as conn:
            if not table_exists(conn, "market_sentiment_daily"):
                return {"available": False, "latest": None, "history": []}
            if norm_date:
                rows = conn.execute(
                    """
                    SELECT * FROM market_sentiment_daily
                    WHERE trade_date <= %s
                    ORDER BY trade_date DESC
                    LIMIT %s
                    """,
                    (norm_date, limit_n),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM market_sentiment_daily
                    ORDER BY trade_date DESC
                    LIMIT %s
                    """,
                    (limit_n,),
                ).fetchall()
    except psycopg.Error as exc:
        log.warning("get_market_sentiment_summary failed: %s", exc)
        return {"available": False, "latest": None, "history": []}

    history = [_parse_sentiment_row(r) for r in reversed(rows)]
    latest = history[-1] if history else None
    result = {"available": latest is not None, "latest": latest, "history": history}
    _CACHE.set(key, result, ttl_seconds=30.0)
    return result


def get_market_capital_flow_summary(
    dsn: str | Path | None,
    days: int = 20,
) -> dict[str, Any]:
    """查询近 N 日北向/南向资金流序列（升序）。"""
    resolved = resolve_database_url(dsn)
    limit_n = max(1, min(int(days), 365))
    key = _cache_key(resolved, "capital_flow", limit_n)
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    try:
        with open_readonly(resolved) as conn:
            if not table_exists(conn, "market_capital_flow"):
                return {"latest_date": None, "items": []}
            rows = conn.execute(
                """
                SELECT trade_date, hgt, sgt, north_money, south_money
                FROM market_capital_flow
                ORDER BY trade_date DESC
                LIMIT %s
                """,
                (limit_n,),
            ).fetchall()
    except psycopg.Error as exc:
        log.warning("get_market_capital_flow_summary failed: %s", exc)
        return {"latest_date": None, "items": []}

    items: list[dict[str, Any]] = []
    for r in reversed(rows):
        hgt = _clean_float(r.get("hgt"), 2)
        sgt = _clean_float(r.get("sgt"), 2)
        north = _clean_float(r.get("north_money"), 2)
        south = _clean_float(r.get("south_money"), 2)
        items.append(
            {
                "trade_date": str(r["trade_date"]),
                "hgt": hgt,
                "sgt": sgt,
                "north_money": north,
                "south_money": south,
                "hgt_yi": round(hgt / 1e8, 2) if hgt is not None else None,
                "sgt_yi": round(sgt / 1e8, 2) if sgt is not None else None,
                "north_money_yi": round(north / 1e8, 2) if north is not None else None,
                "south_money_yi": round(south / 1e8, 2) if south is not None else None,
            }
        )
    latest_date = items[-1]["trade_date"] if items else None
    result = _sanitize_json({"latest_date": latest_date, "items": items})
    _CACHE.set(key, result, ttl_seconds=45.0)
    return result


def get_limit_board_summary(
    dsn: str | Path | None,
    trade_date: str | None = None,
) -> dict[str, Any]:
    """查询最新日（或指定日）涨停/跌停/炸板汇总与连板天梯。"""
    resolved = resolve_database_url(dsn)
    norm_date = _normalize_date_str(trade_date)
    key = _cache_key(resolved, "limit_board_summary", norm_date or "latest")
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    empty = {
        "trade_date": norm_date,
        "limit_up_count": 0,
        "limit_down_count": 0,
        "broken_board_count": 0,
        "broken_board_rate": 0.0,
        "max_board_height": 0,
        "ladder": [],
    }
    try:
        with open_readonly(resolved) as conn:
            if not table_exists(conn, "limit_board_daily"):
                return empty
            if norm_date is None:
                d_row = conn.execute(
                    "SELECT MAX(trade_date) AS d FROM limit_board_daily"
                ).fetchone()
                target_date = str(d_row["d"]) if d_row and d_row.get("d") else None
            else:
                target_date = norm_date
            if not target_date:
                return empty

            cnt_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN limit_flag = 'U' THEN 1 ELSE 0 END) AS u_cnt,
                    SUM(CASE WHEN limit_flag = 'D' THEN 1 ELSE 0 END) AS d_cnt,
                    SUM(CASE WHEN limit_flag = 'Z' THEN 1 ELSE 0 END) AS z_cnt,
                    MAX(CASE WHEN limit_flag = 'U' THEN limit_times ELSE NULL END) AS max_h
                FROM limit_board_daily
                WHERE trade_date = %s
                """,
                (target_date,),
            ).fetchone()
            u_cnt = int(cnt_row["u_cnt"] or 0) if cnt_row else 0
            d_cnt = int(cnt_row["d_cnt"] or 0) if cnt_row else 0
            z_cnt = int(cnt_row["z_cnt"] or 0) if cnt_row else 0
            max_h = int(cnt_row["max_h"] or 0) if cnt_row else 0

            ladder: list[dict[str, Any]] = []
            if table_exists(conn, "limit_ladder_daily"):
                l_rows = conn.execute(
                    """
                    SELECT trade_date, ladder_level, stock_count, symbols_json,
                           fd_amount_sum, amount_sum, avg_open_times,
                           prev_level_count, promotion_ratio, source, synced_at
                    FROM limit_ladder_daily
                    WHERE trade_date = %s
                    ORDER BY ladder_level DESC
                    """,
                    (target_date,),
                ).fetchall()
                for r in l_rows:
                    try:
                        syms = json.loads(r["symbols_json"] or "[]")
                    except (TypeError, ValueError):
                        syms = []
                    ladder.append(
                        {
                            "trade_date": str(r["trade_date"]),
                            "ladder_level": int(r["ladder_level"]),
                            "stock_count": int(r["stock_count"] or 0),
                            "symbols": syms,
                            "fd_amount_sum": _clean_float(r.get("fd_amount_sum"), 2),
                            "amount_sum": _clean_float(r.get("amount_sum"), 2),
                            "avg_open_times": _clean_float(r.get("avg_open_times"), 2),
                            "prev_level_count": _clean_int(r.get("prev_level_count")),
                            "promotion_ratio": _clean_float(
                                r.get("promotion_ratio"), 4
                            ),
                            "source": r.get("source"),
                            "synced_at": r.get("synced_at"),
                        }
                    )
    except psycopg.Error as exc:
        log.warning("get_limit_board_summary failed: %s", exc)
        return empty

    touched = u_cnt + z_cnt
    result = _sanitize_json(
        {
            "trade_date": target_date,
            "limit_up_count": u_cnt,
            "limit_down_count": d_cnt,
            "broken_board_count": z_cnt,
            "broken_board_rate": round(z_cnt / touched, 4) if touched > 0 else 0.0,
            "max_board_height": max_h,
            "ladder": ladder,
        }
    )
    _CACHE.set(key, result, ttl_seconds=30.0)
    return result


def _derive_allowed_board_types(
    plan_allowed: Sequence[str] | None,
    *,
    allow_new: bool,
    max_board_height: int | None,
) -> list[str]:
    if not allow_new:
        return []
    if plan_allowed is not None:
        return list(plan_allowed)
    if max_board_height == 1:
        return ["首板"]
    if max_board_height == 2:
        return ["首板", "1进2"]
    if max_board_height == 3:
        return ["首板", "1进2", "2进3"]
    return ["首板", "1进2", "2进3", "高位换手板"]


def _risk_level_for(
    *,
    regime: str | None,
    allow_new: bool,
    multiplier: float | None,
) -> str:
    if not allow_new or multiplier is None or multiplier <= 0.0:
        return "halt"
    if regime in ("退潮", "冰点") or multiplier <= 0.25:
        return "high"
    if regime in ("分歧", "高潮") or multiplier <= 0.7:
        return "caution"
    return "normal"


_FORBIDDEN_BOARD_LIMIT_RE = re.compile(
    r"^禁止\s*(?:买入|追)?\s*(\d+)\s*板(?:及以上|以上).*$"
)
_FORBIDDEN_HIGH_BOARD_RE = re.compile(
    r"^禁止(?:追)?高位板(?:（>=?\s*(\d+)\s*板）)?$"
)


def _normalize_timing_forbidden(
    raw_forbidden: Sequence[str],
    *,
    max_board_height: int | None = None,
    ban_high_board: bool = False,
    high_board_height: int | None = None,
) -> list[str]:
    """去重并规范化打板风控红线文案，消除同类板数上限/高位板重复矛盾条。"""
    min_banned_board: int | None = None
    if max_board_height is not None and max_board_height >= 1:
        min_banned_board = max_board_height + 1
    if ban_high_board and high_board_height is not None and high_board_height >= 2:
        min_banned_board = (
            high_board_height
            if min_banned_board is None
            else min(min_banned_board, high_board_height)
        )

    cleaned_items: list[str] = []
    board_clause_index: int | None = None
    for raw in raw_forbidden:
        text = str(raw or "").strip()
        if not text:
            continue
        m_num = _FORBIDDEN_BOARD_LIMIT_RE.match(text)
        if m_num:
            n_val = int(m_num.group(1))
            if n_val >= 2:
                min_banned_board = (
                    n_val if min_banned_board is None else min(min_banned_board, n_val)
                )
            if board_clause_index is None:
                board_clause_index = len(cleaned_items)
            continue
        m_high = _FORBIDDEN_HIGH_BOARD_RE.match(text)
        if m_high:
            if m_high.group(1):
                n_val = int(m_high.group(1))
                if n_val >= 2:
                    min_banned_board = (
                        n_val
                        if min_banned_board is None
                        else min(min_banned_board, n_val)
                    )
            if board_clause_index is None:
                board_clause_index = len(cleaned_items)
            continue
        if text not in cleaned_items:
            cleaned_items.append(text)

    if min_banned_board is not None:
        canonical = f"禁止买入 {min_banned_board} 板及以上高位票"
        # 2 板及以上即全部连板，若同时存在泛指的「禁止追连板」也归并为单条精确红线
        if min_banned_board <= 2 and "禁止追连板" in cleaned_items:
            idx = cleaned_items.index("禁止追连板")
            cleaned_items.pop(idx)
            if board_clause_index is None or idx < board_clause_index:
                board_clause_index = idx
        if canonical not in cleaned_items:
            insert_at = (
                board_clause_index
                if board_clause_index is not None
                and 0 <= board_clause_index <= len(cleaned_items)
                else len(cleaned_items)
            )
            cleaned_items.insert(insert_at, canonical)
    elif board_clause_index is not None:
        canonical = "禁止追高位板"
        if canonical not in cleaned_items:
            cleaned_items.insert(board_clause_index, canonical)

    return cleaned_items


def get_daban_timing_plan(
    dsn: str | Path | None,
    trade_date: str | None = None,
) -> dict[str, Any]:
    """基于最新 ``market_sentiment_daily`` 调用 ``strategy.daban_timing`` 输出当日仓位计划。"""
    from strategy.daban_timing.config import TimingConfig
    from strategy.daban_timing.regime import resolve_regime
    from strategy.daban_timing.timing import build_timing_plan

    resolved = resolve_database_url(dsn)
    norm_date = _normalize_date_str(trade_date)
    key = _cache_key(resolved, "timing_plan", norm_date or "latest")
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    sentiment_row: dict[str, Any] | None = None
    try:
        with open_readonly(resolved) as conn:
            if table_exists(conn, "market_sentiment_daily"):
                if norm_date:
                    row = conn.execute(
                        """
                        SELECT * FROM market_sentiment_daily
                        WHERE trade_date <= %s
                        ORDER BY trade_date DESC
                        LIMIT 1
                        """,
                        (norm_date,),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT * FROM market_sentiment_daily
                        ORDER BY trade_date DESC
                        LIMIT 1
                        """
                    ).fetchone()
                if row:
                    sentiment_row = _parse_sentiment_row(row)
    except psycopg.Error as exc:
        log.warning("get_daban_timing_plan db query failed: %s", exc)
        sentiment_row = None

    if sentiment_row is None or not sentiment_row.get("regime"):
        fallback_date = norm_date or now_cn().date().isoformat()
        neutral_cfg = TimingConfig(unknown_regime_mode="neutral")
        snapshot = resolve_regime(
            {},
            trade_date=fallback_date,
            decision_at=f"{fallback_date} 15:30",
            mode="close",
        )
        plan = build_timing_plan(snapshot, config=neutral_cfg)
        mult = plan.position_multiplier if plan.position_multiplier is not None else 0.5
        result = _sanitize_json(
            {
                "trade_date": fallback_date,
                "available": False,
                "regime": None,
                "regime_label": "中性保守（待回填情绪数据）",
                "regime_source": snapshot.source,
                "sentiment_score": None,
                "allow_new_positions": True,
                "position_multiplier": mult,
                "max_total_position_pct": round(mult * 100.0, 1),
                "max_single_position_pct": round(
                    min(plan.max_position_per_stock, 0.10) * 100.0, 1
                ),
                "max_theme_concentration_pct": round(
                    min(plan.max_theme_concentration, 0.20) * 100.0, 1
                ),
                "max_new_positions": min(plan.max_new_positions, 1),
                "max_hold_positions": min(plan.max_hold_positions, 3),
                "max_board_height": 1,
                "ban_high_board": True,
                "allowed_board_types": ["首板"],
                "required_condition": None,
                "risk_level": "caution",
                "actions": ["仅低位试错", "执行历史情绪回填激活完整择时"],
                "forbidden": ["禁止重仓追高", "禁止追高位连板"],
                "advice": (
                    "暂无市场情绪周期数据，当前按中性保守口径建议总仓位上限 50%、"
                    "单票上限 10%，仅观察低位首板；建议先触发历史情绪回填。"
                ),
                "rule_ids": list(plan.rule_ids),
                "trace": [h.to_dict() for h in plan.trace],
                "missing": list(
                    dict.fromkeys([*plan.missing, "sentiment_data_missing"])
                ),
            }
        )
        _CACHE.set(key, result, ttl_seconds=30.0)
        return result

    row_date = str(sentiment_row["trade_date"])
    snapshot = resolve_regime(
        sentiment_row,
        trade_date=row_date,
        decision_at=f"{row_date} 15:30",
        mode="close",
    )
    plan = build_timing_plan(snapshot, config=TimingConfig())
    mult = plan.position_multiplier if plan.position_multiplier is not None else 0.0
    total_pct = round(mult * 100.0, 1)
    single_pct = round(plan.max_position_per_stock * 100.0, 1)
    theme_pct = round(plan.max_theme_concentration * 100.0, 1)
    allowed_types = _derive_allowed_board_types(
        plan.allowed_board_types,
        allow_new=plan.allow_new_positions,
        max_board_height=plan.max_board_height,
    )
    risk_level = _risk_level_for(
        regime=plan.regime,
        allow_new=plan.allow_new_positions,
        multiplier=plan.position_multiplier,
    )
    action_text = "、".join(plan.actions) if plan.actions else "按纪律控仓"
    advice = (
        f"当前情绪周期【{plan.regime}】（情绪分 {plan.sentiment_score}）："
        f"建议总仓位上限 {total_pct:.0f}%、单票上限 {single_pct:.0f}%、"
        f"单日最多新开 {plan.max_new_positions} 只，核心策略：{action_text}。"
    )
    forbidden_items = _normalize_timing_forbidden(
        plan.forbidden,
        max_board_height=plan.max_board_height,
        ban_high_board=plan.ban_high_board,
        high_board_height=plan.high_board_height,
    )
    result = _sanitize_json(
        {
            "trade_date": row_date,
            "available": True,
            "regime": plan.regime,
            "regime_label": str(plan.regime),
            "regime_source": plan.regime_source,
            "sentiment_score": _clean_float(plan.sentiment_score, 2),
            "allow_new_positions": plan.allow_new_positions,
            "position_multiplier": _clean_float(plan.position_multiplier, 4),
            "max_total_position_pct": total_pct,
            "max_single_position_pct": single_pct,
            "max_theme_concentration_pct": theme_pct,
            "max_new_positions": plan.max_new_positions,
            "max_hold_positions": plan.max_hold_positions,
            "max_board_height": plan.max_board_height,
            "ban_high_board": plan.ban_high_board,
            "allowed_board_types": allowed_types,
            "required_condition": plan.required_condition,
            "risk_level": risk_level,
            "actions": list(plan.actions),
            "forbidden": forbidden_items,
            "advice": advice,
            "rule_ids": list(plan.rule_ids),
            "trace": [h.to_dict() for h in plan.trace],
            "missing": list(plan.missing),
        }
    )
    _CACHE.set(key, result, ttl_seconds=30.0)
    return result


# ─── 8. 游资席位汇总与 T+1 跟随信号 ──────────────────────────────


_NORTHBOUND_SEAT_KEYWORDS: tuple[str, ...] = (
    "沪股通专用",
    "深股通专用",
    "沪股通",
    "深股通",
    "北向",
    "陆股通",
)
_RETAIL_SEAT_KEYWORDS: tuple[str, ...] = (
    "中小投资者",
    "其他自然人",
    "自然人",
)


def _match_hot_money_label(
    seat_name: str,
    org_to_label: Mapping[str, str],
) -> str | None:
    if not seat_name:
        return None
    if seat_name in org_to_label:
        return org_to_label[seat_name]
    for org_key, label in org_to_label.items():
        if org_key and (org_key in seat_name or seat_name in org_key):
            return label
    return None


def _classify_seat_role(
    seat_name: str,
    hot_money_label: str | None,
) -> tuple[str, str | None]:
    """划分龙虎榜席位角色分类并规范化标签。

    返回 ``(seat_category, normalized_hot_money_label)``：
    - ``institution``：机构专用席位（若 ``hot_money_label == seat_name`` 统一规范为 ``机构专用``）
    - ``northbound``：沪股通专用 / 深股通专用 / 北向席位
    - ``retail``：中小投资者 / 自然人 / 其他自然人
    - ``hotmoney``：匹配知名游资名录（非机构/陆股通/自然人）
    - ``broker``：其余券商营业部
    """
    name = str(seat_name or "").strip()
    label = str(hot_money_label).strip() if hot_money_label else None

    if "机构专用" in name or name == "机构":
        if label == name:
            label = "机构专用"
        return "institution", label

    if any(kw in name for kw in _NORTHBOUND_SEAT_KEYWORDS):
        return "northbound", label

    if any(kw in name for kw in _RETAIL_SEAT_KEYWORDS):
        return "retail", label

    if (
        label
        and "机构专用" not in label
        and not any(kw in label for kw in _NORTHBOUND_SEAT_KEYWORDS)
        and not any(kw in label for kw in _RETAIL_SEAT_KEYWORDS)
    ):
        return "hotmoney", label

    return "broker", label


def get_daban_hotmoney_summary(
    dsn: str | Path | None,
    trade_date: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """聚合知名游资名录、最新龙虎榜席位活跃榜与 T+1 跟随/反跟信号。"""
    resolved = resolve_database_url(dsn)
    norm_date = _normalize_date_str(trade_date)
    top_n = max(1, min(int(limit), 100))
    key = _cache_key(resolved, "hotmoney_summary", norm_date or "latest", top_n)
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    famous_seats: list[dict[str, Any]] = []
    seat_dir_count = 0
    dt_rows_count = 0
    seat_rows_count = 0
    target_date = norm_date
    org_to_label: dict[str, str] = {}
    seat_rows: list[dict[str, Any]] = []
    stock_names: dict[str, str] = {}

    try:
        with open_readonly(resolved) as conn:
            if table_exists(conn, "hot_money_seat"):
                cnt_r = conn.execute(
                    "SELECT COUNT(*) AS c FROM hot_money_seat"
                ).fetchone()
                seat_dir_count = int(cnt_r["c"] or 0) if cnt_r else 0
                hm_rows = conn.execute(
                    """
                    SELECT seat_name, org_code, category, description,
                           orgs_json, appear_count, last_trade_date, source
                    FROM hot_money_seat
                    ORDER BY appear_count DESC, seat_name ASC
                    LIMIT 500
                    """
                ).fetchall()
                for idx, r in enumerate(hm_rows):
                    try:
                        orgs = json.loads(r["orgs_json"] or "[]")
                        if not isinstance(orgs, list):
                            orgs = []
                    except (TypeError, ValueError):
                        orgs = []
                    label = str(r["seat_name"] or "").strip()
                    for org in orgs:
                        org_text = str(org or "").strip()
                        if org_text and label:
                            org_to_label.setdefault(org_text, label)
                    if idx < top_n:
                        famous_seats.append(
                            {
                                "seat_name": label,
                                "org_code": r.get("org_code") or "",
                                "category": r.get("category"),
                                "description": r.get("description"),
                                "orgs": orgs,
                                "appear_count": int(r.get("appear_count") or 0),
                                "last_trade_date": r.get("last_trade_date"),
                                "source": r.get("source"),
                            }
                        )

            if table_exists(conn, "dragon_tiger_seat_daily"):
                if target_date is None:
                    d_row = conn.execute(
                        "SELECT MAX(trade_date) AS d FROM dragon_tiger_seat_daily"
                    ).fetchone()
                    target_date = (
                        str(d_row["d"]) if d_row and d_row.get("d") else None
                    )
                if target_date:
                    s_rows = conn.execute(
                        """
                        SELECT symbol, stock_name, seat_name, side,
                               buy_amount, sell_amount, net_amount
                        FROM dragon_tiger_seat_daily
                        WHERE trade_date = %s
                        """,
                        (target_date,),
                    ).fetchall()
                    seat_rows = [dict(r) for r in s_rows]
                    seat_rows_count = len(seat_rows)

            if table_exists(conn, "dragon_tiger_daily"):
                if target_date is None:
                    d_row = conn.execute(
                        "SELECT MAX(trade_date) AS d FROM dragon_tiger_daily"
                    ).fetchone()
                    target_date = (
                        str(d_row["d"]) if d_row and d_row.get("d") else None
                    )
                if target_date:
                    dt_cnt = conn.execute(
                        "SELECT COUNT(*) AS c FROM dragon_tiger_daily "
                        "WHERE trade_date = %s",
                        (target_date,),
                    ).fetchone()
                    dt_rows_count = int(dt_cnt["c"] or 0) if dt_cnt else 0
                    for r in conn.execute(
                        "SELECT symbol, name FROM dragon_tiger_daily "
                        "WHERE trade_date = %s",
                        (target_date,),
                    ).fetchall():
                        if r.get("symbol") and r.get("name"):
                            stock_names[normalize_symbol(r["symbol"])] = str(r["name"])

            if seat_rows and table_exists(conn, "symbol_names"):
                missing_syms = [
                    normalize_symbol(r["symbol"])
                    for r in seat_rows
                    if normalize_symbol(r["symbol"]) not in stock_names
                ]
                if missing_syms:
                    for r in conn.execute(
                        "SELECT symbol, name FROM symbol_names WHERE symbol = ANY(%s)",
                        (sorted(set(missing_syms)),),
                    ).fetchall():
                        stock_names[normalize_symbol(r["symbol"])] = str(
                            r.get("name") or ""
                        )
    except psycopg.Error as exc:
        log.warning("get_daban_hotmoney_summary db query failed: %s", exc)

    # 聚合活跃营业部按净买入排序
    by_seat: dict[str, dict[str, Any]] = {}
    for row in seat_rows:
        seat = str(row.get("seat_name") or "").strip()
        if not seat:
            continue
        sym = normalize_symbol(row["symbol"])
        buy_amt = _clean_float(row.get("buy_amount")) or 0.0
        sell_amt = _clean_float(row.get("sell_amount")) or 0.0
        net_amt = _clean_float(row.get("net_amount"))
        if net_amt is None:
            net_amt = buy_amt - sell_amt

        if seat not in by_seat:
            matched_label = _match_hot_money_label(seat, org_to_label)
            seat_category, norm_label = _classify_seat_role(seat, matched_label)
            by_seat[seat] = {
                "seat_name": seat,
                "hot_money_label": norm_label,
                "seat_category": seat_category,
                "buy_amount": 0.0,
                "sell_amount": 0.0,
                "net_amount": 0.0,
                "_stocks": {},
            }
        agg = by_seat[seat]
        agg["buy_amount"] += buy_amt
        agg["sell_amount"] += sell_amt
        agg["net_amount"] += net_amt
        st_entry = agg["_stocks"].setdefault(
            sym,
            {
                "symbol": sym,
                "name": str(row.get("stock_name") or stock_names.get(sym) or ""),
                "side": str(row.get("side") or ""),
                "net_amount": 0.0,
            },
        )
        st_entry["net_amount"] = round(st_entry["net_amount"] + net_amt, 2)

    active_seats: list[dict[str, Any]] = []
    for agg in sorted(
        by_seat.values(),
        key=lambda x: (
            1 if x["seat_category"] == "retail" else 0,
            -x["net_amount"],
            x["seat_name"],
        ),
    )[:top_n]:
        stocks_list = sorted(
            agg["_stocks"].values(),
            key=lambda s: (-abs(s["net_amount"]), s["symbol"]),
        )[:10]
        active_seats.append(
            {
                "seat_name": agg["seat_name"],
                "hot_money_label": agg["hot_money_label"],
                "seat_category": agg["seat_category"],
                "buy_amount": round(agg["buy_amount"], 2),
                "sell_amount": round(agg["sell_amount"], 2),
                "net_amount": round(agg["net_amount"], 2),
                "net_amount_wan": round(agg["net_amount"] / 1e4, 2),
                "stock_count": len(agg["_stocks"]),
                "stocks": stocks_list,
            }
        )

    # 调用 strategy.daban_hotmoney.follow.build_follow_signals（容错隔离）
    follow_payload: dict[str, Any] = {
        "as_of_date": target_date,
        "accepted": [],
        "avoided": [],
        "rejected_count": 0,
        "summary": {"status": "empty"},
        "disclaimer": "研究口径参考，非投资建议；龙虎榜 T 日盘后披露，最早 T+1 可参考。",
    }
    if target_date and seat_rows_count > 0:
        try:
            from strategy.daban_hotmoney.follow import build_follow_signals

            follow_res = build_follow_signals(resolved, as_of_date=target_date)
            follow_payload = {
                "as_of_date": follow_res.as_of_date,
                "accepted": follow_res.accepted[:top_n],
                "avoided": follow_res.avoided[:top_n],
                "rejected_count": len(follow_res.rejected),
                "summary": follow_res.summary,
                "disclaimer": follow_res.disclaimer,
            }
        except Exception as exc:  # noqa: BLE001 — 信号生成异常优雅降级
            log.debug("build_follow_signals degraded for %s: %s", target_date, exc)
            follow_payload["summary"] = {"status": "degraded"}

    if seat_rows_count > 0 and seat_dir_count > 0:
        cov_status = "ready"
    elif seat_rows_count > 0 or seat_dir_count > 0 or dt_rows_count > 0:
        cov_status = "partial"
    else:
        cov_status = "empty"

    result = _sanitize_json(
        {
            "trade_date": target_date,
            "seat_directory_count": seat_dir_count,
            "famous_seats": famous_seats,
            "active_seats": active_seats,
            "follow_signals": follow_payload,
            "coverage": {
                "dragon_tiger_rows": dt_rows_count,
                "seat_rows": seat_rows_count,
                "hot_money_seat_rows": seat_dir_count,
                "status": cov_status,
            },
        }
    )
    _CACHE.set(key, result, ttl_seconds=45.0)
    return result


# ─── 9. 137 打板因子能力矩阵与单股快照 ───────────────────────────


def get_daban_factors_capability() -> dict[str, Any]:
    """包装 ``strategy.daban_factors.family_capability`` 暴露 137 因子族能力矩阵。"""
    from strategy.daban_factors import family_capability

    raw = family_capability()
    families: dict[str, Any] = {}
    total_factors = 0
    for issue_key, info in raw.items():
        cap = info.get("capability") or {}
        count = int(info.get("factor_count") or cap.get("factor_count") or 0)
        total_factors += count
        families[issue_key] = {
            "issue": int(issue_key),
            "name": _FACTOR_FAMILY_NAMES.get(issue_key, f"因子族#{issue_key}"),
            "module": info.get("module"),
            "status": str(cap.get("status") or "UNKNOWN"),
            "factor_count": count,
            "capability": cap,
        }
    return _sanitize_json({"total_factors": total_factors, "families": families})


def _extract_family_row(
    frame: pd.DataFrame,
    spec_names: Sequence[str],
) -> dict[str, Any]:
    values: dict[str, Any] = {}
    missing_flags: dict[str, int] = {}
    proxy_flags: dict[str, int] = {}
    row_dict: dict[str, Any] = {}
    if frame is not None and not frame.empty:
        row_dict = frame.iloc[-1].to_dict()

    avail = 0
    miss = 0
    proxies = 0
    for name in spec_names:
        val = _sanitize_json(row_dict.get(name)) if name in row_dict else None
        is_miss_col = f"{name}_is_missing"
        if is_miss_col in row_dict and row_dict[is_miss_col] is not None:
            is_miss = int(bool(row_dict[is_miss_col]))
        else:
            is_miss = 1 if val is None else 0
        values[name] = None if is_miss else val
        missing_flags[name] = is_miss
        if is_miss:
            miss += 1
        else:
            avail += 1
        proxy_col = f"{name}_is_proxy"
        if proxy_col in row_dict and row_dict[proxy_col] is not None:
            p_flag = int(bool(row_dict[proxy_col]))
            proxy_flags[name] = p_flag
            if p_flag:
                proxies += 1

    return {
        "total": len(spec_names),
        "available": avail,
        "missing": miss,
        "proxy_count": proxies,
        "values": values,
        "missing_flags": missing_flags,
        "proxy_flags": proxy_flags,
    }


def get_daban_factors_for_symbol(
    dsn: str | Path | None,
    symbol: str,
    trade_date: str | None = None,
) -> dict[str, Any]:
    """计算单股 4 大打板因子族快照（含 ``missing_count`` / ``ready`` 标记，永不 500）。"""
    from strategy.daban_factors.auction_intraday import (
        AUCTION_INTRADAY_FACTOR_NAMES,
        compute_auction_intraday_factors,
    )
    from strategy.daban_factors.capital_flow import (
        build_capital_flow_features,
        capital_flow_spec_names,
    )
    from strategy.daban_factors.chip_event_risk import (
        CHIP_EVENT_FACTOR_NAMES,
        compute_chip_event_risk_factors,
        evaluate_risk_filter,
    )
    from strategy.daban_factors.theme_lifecycle import (
        THEME_FACTOR_NAMES,
        compute_theme_lifecycle_factors,
    )

    resolved = resolve_database_url(dsn)
    code = normalize_symbol(symbol)
    target_date = _normalize_date_str(trade_date)

    # 解析目标交易日与基础上下文行
    name = ""
    kline_pair: list[dict[str, Any]] = []
    extras_row: dict[str, Any] | None = None
    board_rows: list[dict[str, Any]] = []
    minute_rows: list[dict[str, Any]] = []
    sentiment_score: float | None = None

    try:
        with open_readonly(resolved) as conn:
            if target_date is None and table_exists(conn, "kline_daily"):
                r = conn.execute(
                    "SELECT MAX(trade_date) AS d FROM kline_daily WHERE symbol = %s",
                    (code,),
                ).fetchone()
                if r and r.get("d"):
                    target_date = str(r["d"])
                else:
                    r2 = conn.execute(
                        "SELECT MAX(trade_date) AS d FROM kline_daily"
                    ).fetchone()
                    if r2 and r2.get("d"):
                        target_date = str(r2["d"])

            if target_date:
                if table_exists(conn, "symbol_names"):
                    nr = conn.execute(
                        "SELECT name FROM symbol_names WHERE symbol = %s", (code,)
                    ).fetchone()
                    if nr and nr.get("name"):
                        name = str(nr["name"])

                if table_exists(conn, "kline_daily"):
                    kr = conn.execute(
                        """
                        SELECT symbol, trade_date, open, high, low, close, volume, amount
                        FROM kline_daily
                        WHERE symbol = %s AND trade_date <= %s
                        ORDER BY trade_date DESC
                        LIMIT 2
                        """,
                        (code, target_date),
                    ).fetchall()
                    kline_pair = [dict(x) for x in reversed(kr)]

                if table_exists(conn, "kline_daily_extras"):
                    er = conn.execute(
                        """
                        SELECT * FROM kline_daily_extras
                        WHERE symbol = %s AND trade_date = %s
                        """,
                        (code, target_date),
                    ).fetchone()
                    if er:
                        extras_row = dict(er)

                if table_exists(conn, "limit_board_daily"):
                    br = conn.execute(
                        """
                        SELECT symbol, trade_date, name, limit_flag, limit_times,
                               first_time, open_times, fd_amount, amount,
                               close, pct_chg, theme
                        FROM limit_board_daily
                        WHERE trade_date = %s
                        """,
                        (target_date,),
                    ).fetchall()
                    board_rows = [dict(x) for x in br]

                if table_exists(conn, "kline_minute"):
                    mr = conn.execute(
                        """
                        SELECT symbol, trade_date, bar_time, open, high, low,
                               close, volume, amount
                        FROM kline_minute
                        WHERE symbol = %s AND trade_date = %s
                        ORDER BY bar_time ASC
                        """,
                        (code, target_date),
                    ).fetchall()
                    minute_rows = [dict(x) for x in mr]

                if table_exists(conn, "market_sentiment_daily"):
                    sr = conn.execute(
                        "SELECT sentiment_score FROM market_sentiment_daily "
                        "WHERE trade_date = %s",
                        (target_date,),
                    ).fetchone()
                    if sr:
                        sentiment_score = _clean_float(sr.get("sentiment_score"))
    except psycopg.Error as exc:
        log.warning("get_daban_factors_for_symbol context query failed: %s", exc)

    cf_specs = capital_flow_spec_names()
    families: dict[str, dict[str, Any]] = {}
    risk_passed = True
    risk_reasons: list[str] = []

    if not target_date:
        families["capital_flow"] = _extract_family_row(pd.DataFrame(), cf_specs)
        families["theme_lifecycle"] = _extract_family_row(
            pd.DataFrame(), THEME_FACTOR_NAMES
        )
        families["auction_intraday"] = _extract_family_row(
            pd.DataFrame(), AUCTION_INTRADAY_FACTOR_NAMES
        )
        families["chip_event_risk"] = _extract_family_row(
            pd.DataFrame(), CHIP_EVENT_FACTOR_NAMES
        )
    else:
        # 1) #28 资金流与龙虎榜
        try:
            cf_frame = build_capital_flow_features(
                resolved,
                [code],
                target_date,
                as_of_time=f"{target_date} 21:00",
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("capital_flow factor failed for %s: %s", code, exc)
            cf_frame = pd.DataFrame()
        families["capital_flow"] = _extract_family_row(cf_frame, cf_specs)

        # 2) #29 题材与生命周期
        try:
            if board_rows:
                bdf = pd.DataFrame(board_rows)
                bdf["concept"] = bdf["theme"].fillna("").astype(str).map(
                    lambda t: t.replace("，", "、").split("、")[0].strip() if t else ""
                )
                bdf["is_limit_up"] = (bdf["limit_flag"] == "U").astype(int)
                concept_members = bdf[bdf["concept"] != ""][
                    ["symbol", "concept"]
                ].drop_duplicates()
                tf_frame = compute_theme_lifecycle_factors(
                    bdf,
                    concept_members=concept_members if not concept_members.empty else None,
                    trade_date=target_date,
                    regime_score=sentiment_score,
                )
                tf_sub = tf_frame[tf_frame["symbol"] == code]
            else:
                tf_sub = pd.DataFrame()
        except Exception as exc:  # noqa: BLE001
            log.debug("theme_lifecycle factor failed for %s: %s", code, exc)
            tf_sub = pd.DataFrame()
        families["theme_lifecycle"] = _extract_family_row(tf_sub, THEME_FACTOR_NAMES)

        # 3) #30 集合竞价与盘中强度
        try:
            today_bar = (
                kline_pair[-1]
                if kline_pair and str(kline_pair[-1]["trade_date"]) == target_date
                else None
            )
            prev_bar = kline_pair[-2] if len(kline_pair) >= 2 else None
            if today_bar:
                snap_df = pd.DataFrame(
                    [
                        {
                            "symbol": code,
                            "trade_date": target_date,
                            "open": today_bar.get("open"),
                            "high": today_bar.get("high"),
                            "low": today_bar.get("low"),
                            "close": today_bar.get("close"),
                            "volume": today_bar.get("volume"),
                            "amount": today_bar.get("amount"),
                            "pre_close": prev_bar.get("close") if prev_bar else None,
                            "prev_vol": prev_bar.get("volume") if prev_bar else None,
                            "prev_amount": (
                                prev_bar.get("amount") if prev_bar else None
                            ),
                            "prev_high": prev_bar.get("high") if prev_bar else None,
                            "limit_up_price": (
                                extras_row.get("up_limit") if extras_row else None
                            ),
                        }
                    ]
                )
                min_df = pd.DataFrame(minute_rows) if minute_rows else None
                ai_frame = compute_auction_intraday_factors(snap_df, minute_df=min_df)
            else:
                ai_frame = pd.DataFrame()
        except Exception as exc:  # noqa: BLE001
            log.debug("auction_intraday factor failed for %s: %s", code, exc)
            ai_frame = pd.DataFrame()
        families["auction_intraday"] = _extract_family_row(
            ai_frame, AUCTION_INTRADAY_FACTOR_NAMES
        )

        # 4) #31 筹码与事件风险
        try:
            today_bar = (
                kline_pair[-1]
                if kline_pair and str(kline_pair[-1]["trade_date"]) == target_date
                else None
            )
            if today_bar or extras_row:
                tr_pct = (
                    _clean_float(extras_row.get("turnover_rate"))
                    if extras_row
                    else None
                )
                base_df = pd.DataFrame(
                    [
                        {
                            "symbol": code,
                            "trade_date": target_date,
                            "name": name,
                            "close": today_bar.get("close") if today_bar else None,
                            "float_mv": (
                                extras_row.get("circ_mv") if extras_row else None
                            ),
                            "total_mv": (
                                extras_row.get("total_mv") if extras_row else None
                            ),
                            "turnover_rate": (
                                tr_pct / 100.0 if tr_pct is not None else None
                            ),
                            "volume_ratio": (
                                extras_row.get("volume_ratio") if extras_row else None
                            ),
                        }
                    ]
                )
                ce_frame = compute_chip_event_risk_factors(base_df)
                if not ce_frame.empty:
                    risk_passed, risk_reasons = evaluate_risk_filter(
                        ce_frame.iloc[-1].to_dict()
                    )
            else:
                ce_frame = pd.DataFrame()
        except Exception as exc:  # noqa: BLE001
            log.debug("chip_event_risk factor failed for %s: %s", code, exc)
            ce_frame = pd.DataFrame()
        families["chip_event_risk"] = _extract_family_row(
            ce_frame, CHIP_EVENT_FACTOR_NAMES
        )

    total_count = sum(f["total"] for f in families.values())
    available_count = sum(f["available"] for f in families.values())
    missing_count = sum(f["missing"] for f in families.values())
    proxy_count = sum(f["proxy_count"] for f in families.values())

    return _sanitize_json(
        {
            "symbol": code,
            "name": name,
            "trade_date": target_date,
            "ready": available_count > 0,
            "total_count": total_count,
            "available_count": available_count,
            "missing_count": missing_count,
            "proxy_count": proxy_count,
            "families": families,
            "risk_filter": {
                "passed": bool(risk_passed),
                "reasons": list(risk_reasons),
            },
        }
    )


# ─── 10. 打板复盘全景聚合（/api/daban/overview）───────────────────


def get_daban_overview(
    dsn: str | Path | None,
    trade_date: str | None = None,
) -> dict[str, Any]:
    """聚合指定交易日（默认最新）的打板与游资复盘全景数据。"""
    resolved = resolve_database_url(dsn)
    norm_date = _normalize_date_str(trade_date)
    key = _cache_key(resolved, "daban_overview", norm_date or "latest")
    hit, cached = _CACHE.get(key)
    if hit:
        return cached

    available_dates: list[str] = []
    target_date = norm_date
    up_items: list[dict[str, Any]] = []
    broken_items: list[dict[str, Any]] = []
    down_items: list[dict[str, Any]] = []
    dt_items: list[dict[str, Any]] = []
    seats_count = 0
    hsgt_items: list[dict[str, Any]] = []

    try:
        with open_readonly(resolved) as conn:
            if table_exists(conn, "limit_board_daily"):
                d_rows = conn.execute(
                    "SELECT DISTINCT trade_date FROM limit_board_daily "
                    "ORDER BY trade_date DESC LIMIT 60"
                ).fetchall()
                available_dates = [
                    str(r["trade_date"]) for r in d_rows if r and r.get("trade_date")
                ]
            if target_date is None and available_dates:
                target_date = available_dates[0]
            if target_date is None and table_exists(conn, "dragon_tiger_daily"):
                r = conn.execute(
                    "SELECT MAX(trade_date) AS d FROM dragon_tiger_daily"
                ).fetchone()
                if r and r.get("d"):
                    target_date = str(r["d"])

            if target_date:
                if table_exists(conn, "limit_board_daily"):
                    lb_rows = conn.execute(
                        """
                        SELECT symbol, trade_date, name, industry, limit_flag,
                               first_time, last_time, open_times, limit_times,
                               up_stat, fd_amount, amount, turnover_ratio,
                               float_mv, total_mv, close, pct_chg,
                               board_type, theme, limit_reason, source
                        FROM limit_board_daily
                        WHERE trade_date = %s
                        ORDER BY COALESCE(limit_times, 0) DESC,
                                 COALESCE(fd_amount, 0) DESC,
                                 symbol ASC
                        LIMIT 1500
                        """,
                        (target_date,),
                    ).fetchall()
                    for r in lb_rows:
                        item = dict(r)
                        flag = str(item.get("limit_flag") or "").upper()
                        if flag == "U":
                            up_items.append(item)
                        elif flag == "Z":
                            broken_items.append(item)
                        elif flag == "D":
                            down_items.append(item)

                if table_exists(conn, "dragon_tiger_daily"):
                    dt_rows = conn.execute(
                        """
                        SELECT symbol, trade_date, reason, name, close, pct_change,
                               turnover_rate, amount, l_buy, l_sell, l_amount,
                               net_amount, net_rate, amount_rate, float_values, source
                        FROM dragon_tiger_daily
                        WHERE trade_date = %s
                        ORDER BY COALESCE(net_amount, 0) DESC
                        LIMIT 300
                        """,
                        (target_date,),
                    ).fetchall()
                    dt_items = [dict(r) for r in dt_rows]

                if table_exists(conn, "dragon_tiger_seat_daily"):
                    sc_row = conn.execute(
                        "SELECT COUNT(*) AS c FROM dragon_tiger_seat_daily "
                        "WHERE trade_date = %s",
                        (target_date,),
                    ).fetchone()
                    seats_count = int(sc_row["c"] or 0) if sc_row else 0

                if table_exists(conn, "hsgt_top10_daily"):
                    hs_rows = conn.execute(
                        """
                        SELECT trade_date, symbol, market_type, ts_code, name,
                               close, change, rank_no, amount, net_amount,
                               buy_amount, sell_amount, source
                        FROM hsgt_top10_daily
                        WHERE trade_date = %s
                        ORDER BY market_type ASC, COALESCE(rank_no, 0) ASC
                        """,
                        (target_date,),
                    ).fetchall()
                    hsgt_items = [dict(r) for r in hs_rows]
    except psycopg.Error as exc:
        log.warning("get_daban_overview db query failed: %s", exc)

    sentiment = get_market_sentiment_summary(
        resolved, history_days=30, trade_date=target_date
    )
    timing_plan = get_daban_timing_plan(resolved, trade_date=target_date)
    lb_summary = get_limit_board_summary(resolved, trade_date=target_date)
    hotmoney = get_daban_hotmoney_summary(resolved, trade_date=target_date, limit=30)

    result = _sanitize_json(
        {
            "trade_date": target_date,
            "available_dates": available_dates,
            "sentiment": sentiment,
            "timing_plan": timing_plan,
            "limit_board": {
                "trade_date": target_date,
                "counts": {
                    "U": len(up_items),
                    "Z": len(broken_items),
                    "D": len(down_items),
                    "total": len(up_items) + len(broken_items) + len(down_items),
                },
                "up": up_items,
                "broken": broken_items,
                "down": down_items,
            },
            "limit_ladder": lb_summary.get("ladder", []),
            "dragon_tiger": {
                "trade_date": target_date,
                "count": len(dt_items),
                "items": dt_items,
                "seats_count": seats_count,
            },
            "hotmoney_summary": hotmoney,
            "hsgt_top10": {
                "trade_date": target_date,
                "count": len(hsgt_items),
                "items": hsgt_items,
            },
        }
    )
    _CACHE.set(key, result, ttl_seconds=30.0)
    return result


__all__ = [
    "MAJOR_INDICES",
    "backfill_local_daban_and_sentiment",
    "clear_enrichment_cache",
    "compute_and_persist_sentiment_for_date",
    "compute_technical_indicators",
    "get_daban_factors_capability",
    "get_daban_factors_for_symbol",
    "get_daban_hotmoney_summary",
    "get_daban_overview",
    "get_daban_timing_plan",
    "get_limit_board_summary",
    "get_market_breadth",
    "get_market_capital_flow_summary",
    "get_market_indices",
    "get_market_sentiment_summary",
    "get_stock_profile_360",
    "search_stocks",
]
