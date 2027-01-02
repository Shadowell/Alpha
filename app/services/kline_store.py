from __future__ import annotations

import json
import math
from collections.abc import Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, LiteralString

import psycopg
from psycopg.rows import tuple_row

from app.services.perf_cache import PERF_CACHE
from app.services.pg_migrations import MARKET_PG_MIGRATIONS, migrate_namespace
from app.services.pg_pool import (
    active_search_path,
    pg_connection,
    resolve_database_url,
    ro_connection,
)
from app.services.time_utils import now_cn


class KlineSQLiteStore:
    """PostgreSQL ``market`` Schema 读写入口（保留历史类名并导出 ``KlineStore`` 别名）。

    ``_OVERVIEW_QUERIES`` 是增强/打板数据集的状态看板清单：同步调度
    （``_retry_pending_enrichment``）与只读 API 都以此为唯一真相源，
    新增数据集只需要在这里加一行 + 写一条 ``enrichment_sync_state``。
    """

    _OVERVIEW_QUERIES: tuple[tuple[str, str, LiteralString], ...] = (
        (
            "daily_extras",
            "日频增强",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM kline_daily_extras",
        ),
        (
            "moneyflow",
            "个股资金流",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM moneyflow_daily",
        ),
        (
            "hsgt",
            "北向资金",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM market_capital_flow",
        ),
        (
            "index_daily",
            "基准指数",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM index_daily",
        ),
        (
            "limit_board",
            "涨停/跌停/炸板",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM limit_board_daily",
        ),
        (
            "limit_board_theme",
            "涨停题材/板型",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total "
            "FROM limit_board_daily WHERE theme IS NOT NULL",
        ),
        (
            "limit_ladder",
            "连板天梯",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM limit_ladder_daily",
        ),
        (
            "dragon_tiger",
            "龙虎榜",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM dragon_tiger_daily",
        ),
        (
            "dragon_tiger_seat",
            "龙虎榜席位",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM dragon_tiger_seat_daily",
        ),
        (
            "hot_money_seat",
            "游资席位",
            "SELECT MAX(last_trade_date) AS latest_date, COUNT(*) AS total FROM hot_money_seat",
        ),
        (
            "hsgt_top10",
            "北向十大成交股",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total FROM hsgt_top10_daily",
        ),
        (
            "minute",
            "买入池分钟线",
            "SELECT MAX(trade_date) AS latest_date, COUNT(*) AS total, "
            "MAX(bar_time) AS latest_bar FROM kline_minute",
        ),
    )

    _STATS_TTL_SECONDS: float = 30.0
    _SYMBOLS_TTL_SECONDS: float = 60.0
    _NAMES_TTL_SECONDS: float = 60.0
    _KLINE_SINGLE_TTL_SECONDS: float = 30.0
    _KLINE_BATCH_TTL_SECONDS: float = 60.0
    _MAX_BATCH_CACHE_ROWS: int = 400_000

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        dsn: str | None = None,
    ) -> None:
        self.dsn: str = resolve_database_url(dsn or db_path)
        self.db_path: str | Path | None = db_path
        # Create/upgrade the PostgreSQL market schema once at startup; every
        # query below uses a pooled or read-only connection without DDL.
        migrate_namespace(self.dsn, "market", MARKET_PG_MIGRATIONS)

    def _connect(self) -> AbstractContextManager[psycopg.Connection[Any]]:
        return pg_connection(self.dsn)

    def _ro_connect(self) -> AbstractContextManager[psycopg.Connection[Any]]:
        return ro_connection(self.dsn)

    def _cache_prefix(self) -> tuple[str, str, str]:
        return ("kline_store", self.dsn, active_search_path())

    @staticmethod
    def _clear_db_stats_cache_conn(conn: psycopg.Connection[Any]) -> None:
        conn.execute("DELETE FROM kline_stats_cache WHERE id = 1")

    def _invalidate_kline_cache_mem(self, symbols: Sequence[str] | None = None) -> None:
        prefix = self._cache_prefix()
        PERF_CACHE.invalidate((*prefix, "stats"))
        PERF_CACHE.invalidate((*prefix, "all_symbols"))
        PERF_CACHE.invalidate_prefix((*prefix, "trade_dates"))
        PERF_CACHE.invalidate_prefix((*prefix, "batch_window"))
        PERF_CACHE.invalidate_prefix((*prefix, "kline_batch"))
        if symbols is not None:
            unique_syms = tuple(dict.fromkeys(str(s) for s in symbols if s))
            if len(unique_syms) <= 64:
                for sym in unique_syms:
                    PERF_CACHE.invalidate_prefix((*prefix, "kline", sym))
            else:
                PERF_CACHE.invalidate_prefix((*prefix, "kline"))
        else:
            PERF_CACHE.invalidate_prefix((*prefix, "kline"))

    def invalidate_cache(
        self,
        symbols: Sequence[str] | None = None,
        *,
        clear_db_stats: bool = True,
        include_names: bool = False,
    ) -> None:
        """显式失效 K 线与统计缓存（供写路径、维护脚本或单测调用）。"""
        if clear_db_stats:
            with self._connect() as conn:
                self._clear_db_stats_cache_conn(conn)
        self._invalidate_kline_cache_mem(symbols)
        if include_names:
            PERF_CACHE.invalidate((*self._cache_prefix(), "symbol_names"))

    def upsert_symbol_klines(
        self, symbol: str, rows: list[dict[str, Any]], updated_at: str
    ) -> int:
        if not rows:
            return 0

        payload = [
            (
                symbol,
                str(r.get("trade_date", "")),
                float(r.get("open", 0.0)),
                float(r.get("high", 0.0)),
                float(r.get("low", 0.0)),
                float(r.get("close", 0.0)),
                float(r.get("volume", 0.0)),
                float(r.get("amount", 0.0)),
                str(r.get("source") or "unknown"),
                str(r.get("fallback_reason") or ""),
                updated_at,
            )
            for r in rows
            if str(r.get("trade_date", ""))
        ]
        if not payload:
            return 0

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO kline_daily(
                        symbol, trade_date, open, high, low, close, volume, amount,
                        source, fallback_reason, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        open=excluded.open,
                        high=excluded.high,
                        low=excluded.low,
                        close=excluded.close,
                        volume=excluded.volume,
                        amount=excluded.amount,
                        source=excluded.source,
                        fallback_reason=excluded.fallback_reason,
                        updated_at=excluded.updated_at
                    """,
                    payload,
                )
            self._clear_db_stats_cache_conn(conn)
        self._invalidate_kline_cache_mem([symbol])
        return len(payload)

    def upsert_many_klines(
        self, items: list[tuple[str, dict[str, Any]]], updated_at: str
    ) -> int:
        if not items:
            return 0

        payload = [
            (
                str(symbol),
                str(row.get("trade_date", "")),
                float(row.get("open", 0.0)),
                float(row.get("high", 0.0)),
                float(row.get("low", 0.0)),
                float(row.get("close", 0.0)),
                float(row.get("volume", 0.0)),
                float(row.get("amount", 0.0)),
                str(row.get("source") or "unknown"),
                str(row.get("fallback_reason") or ""),
                updated_at,
            )
            for symbol, row in items
            if str(symbol) and str(row.get("trade_date", ""))
        ]
        if not payload:
            return 0

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO kline_daily(
                        symbol, trade_date, open, high, low, close, volume, amount,
                        source, fallback_reason, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        open=excluded.open,
                        high=excluded.high,
                        low=excluded.low,
                        close=excluded.close,
                        volume=excluded.volume,
                        amount=excluded.amount,
                        source=excluded.source,
                        fallback_reason=excluded.fallback_reason,
                        updated_at=excluded.updated_at
                    """,
                    payload,
                )
            self._clear_db_stats_cache_conn(conn)
        self._invalidate_kline_cache_mem([p[0] for p in payload])
        return len(payload)

    def delete_symbol_klines(
        self,
        symbol: str,
        trade_dates: Sequence[str] | None = None,
    ) -> int:
        """删除单只股票全部或指定日期的日线，并同步失效统计与 K 线缓存。"""
        clean_symbol = str(symbol or "").strip()
        if not clean_symbol:
            return 0
        with self._connect() as conn:
            if trade_dates is not None:
                date_list = [str(d) for d in trade_dates if d]
                if not date_list:
                    return 0
                cur = conn.execute(
                    "DELETE FROM kline_daily WHERE symbol = %s AND trade_date = ANY(%s)",
                    (clean_symbol, date_list),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM kline_daily WHERE symbol = %s",
                    (clean_symbol,),
                )
            deleted = max(0, int(cur.rowcount or 0))
            if deleted > 0:
                self._clear_db_stats_cache_conn(conn)
        if deleted > 0:
            self._invalidate_kline_cache_mem([clean_symbol])
        return deleted

    def get_kline(self, symbol: str, days: int = 30) -> list[dict[str, Any]]:
        query_days = max(1, min(days, 365))
        cache_key = (*self._cache_prefix(), "kline", symbol, query_days)

        def _fetch() -> list[dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor(row_factory=tuple_row) as cur:
                    rows = cur.execute(
                        """
                        SELECT trade_date, open, high, low, close, volume, amount, source, fallback_reason
                        FROM kline_daily
                        WHERE symbol = %s
                        ORDER BY trade_date DESC
                        LIMIT %s
                        """,
                        (symbol, query_days),
                    ).fetchall()

            return [
                {
                    "date": str(trade_date),
                    "open": float(open_val),
                    "high": float(high_val),
                    "low": float(low_val),
                    "close": float(close_val),
                    "volume": float(volume_val),
                    "amount": float(amount_val),
                    "source": str(source or "unknown"),
                    "fallback_reason": str(fallback_reason or ""),
                }
                for (
                    trade_date,
                    open_val,
                    high_val,
                    low_val,
                    close_val,
                    volume_val,
                    amount_val,
                    source,
                    fallback_reason,
                ) in reversed(rows)
            ]

        cached = PERF_CACHE.get_or_compute(
            cache_key,
            _fetch,
            ttl=self._KLINE_SINGLE_TTL_SECONDS,
        )
        return [dict(item) for item in cached]

    def _get_batch_date_window(self, query_days: int) -> tuple[str, str]:
        """利用 ``idx_kline_daily_trade_date`` 递归松散索引扫描取近 N 日起止日期。"""
        window_key = (*self._cache_prefix(), "batch_window", query_days)

        def _fetch_window() -> tuple[str, str]:
            with self._connect() as conn:
                with conn.cursor(row_factory=tuple_row) as cur:
                    rows = cur.execute(
                        """
                        WITH RECURSIVE td(trade_date) AS (
                            SELECT MAX(trade_date) FROM kline_daily
                            UNION ALL
                            SELECT (
                                SELECT MAX(trade_date)
                                FROM kline_daily
                                WHERE trade_date < td.trade_date
                            )
                            FROM td
                            WHERE td.trade_date IS NOT NULL
                        )
                        SELECT trade_date
                        FROM td
                        WHERE trade_date IS NOT NULL
                        LIMIT %s
                        """,
                        (query_days,),
                    ).fetchall()
            if not rows:
                return ("", "")
            return (str(rows[0][0]), str(rows[-1][0]))

        return PERF_CACHE.get_or_compute(
            window_key,
            _fetch_window,
            ttl=self._STATS_TTL_SECONDS,
        )

    @staticmethod
    def _group_kline_rows(
        rows: list[tuple[Any, ...]],
        query_days: int,
    ) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for (
            sym,
            trade_date,
            open_val,
            high_val,
            low_val,
            close_val,
            volume_val,
            amount_val,
            source,
            fallback_reason,
        ) in rows:
            item = {
                "date": str(trade_date),
                "open": float(open_val),
                "high": float(high_val),
                "low": float(low_val),
                "close": float(close_val),
                "volume": float(volume_val),
                "amount": float(amount_val),
                "source": str(source or "unknown"),
                "fallback_reason": str(fallback_reason or ""),
            }
            bucket = grouped.get(sym)
            if bucket is None:
                grouped[sym] = [item]
            else:
                bucket.append(item)

        for sym, bucket in grouped.items():
            if len(bucket) > 1:
                bucket.sort(key=lambda r: r["date"])
            if len(bucket) > query_days:
                grouped[sym] = bucket[-query_days:]
        return grouped

    def get_kline_batch(
        self,
        days: int = 35,
        symbols: Sequence[str] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """单条 SQL 批量拉取近 N 个交易日全市场（或指定标的）日线并按 symbol 分组。

        先经 ``idx_kline_daily_trade_date`` 松散索引扫描取近 N 日最小起算日（<1ms），
        再用单条范围查询拉取并在进程内 ``PERF_CACHE`` 按 ``(dsn, search_path, max_date, days)``
        缓存只读映射；写操作后自动失效。
        """
        query_days = max(1, min(int(days), 365))
        sym_list: list[str] | None = None
        if symbols is not None:
            sym_list = list(dict.fromkeys(str(s) for s in symbols if s))
            if not sym_list:
                return {}

        max_date, cutoff_date = self._get_batch_date_window(query_days)
        if not max_date or not cutoff_date:
            return {}

        batch_key = (*self._cache_prefix(), "kline_batch", max_date, query_days)

        if sym_list is not None:
            full_cached = PERF_CACHE.get(batch_key)
            if isinstance(full_cached, dict):
                return {s: list(full_cached[s]) for s in sym_list if s in full_cached}
            with self._connect() as conn:
                with conn.cursor(row_factory=tuple_row) as cur:
                    rows = cur.execute(
                        """
                        SELECT symbol, trade_date, open, high, low, close, volume, amount, source, fallback_reason
                        FROM kline_daily
                        WHERE trade_date >= %s AND symbol = ANY(%s)
                        """,
                        (cutoff_date, sym_list),
                    ).fetchall()
            return self._group_kline_rows(rows, query_days)

        cached = PERF_CACHE.get(batch_key)
        if isinstance(cached, dict):
            return dict(cached)

        def _fetch_full() -> tuple[dict[str, list[dict[str, Any]]], int]:
            with self._connect() as conn:
                with conn.cursor(row_factory=tuple_row) as cur:
                    rows = cur.execute(
                        """
                        SELECT symbol, trade_date, open, high, low, close, volume, amount, source, fallback_reason
                        FROM kline_daily
                        WHERE trade_date >= %s
                        """,
                        (cutoff_date,),
                    ).fetchall()
            return self._group_kline_rows(rows, query_days), len(rows)

        if query_days <= 90:
            result = PERF_CACHE.get_or_compute(
                batch_key,
                lambda: _fetch_full()[0],
                ttl=self._KLINE_BATCH_TTL_SECONDS,
            )
            return dict(result)

        grouped, total_rows = _fetch_full()
        if total_rows <= self._MAX_BATCH_CACHE_ROWS:
            PERF_CACHE.set(batch_key, grouped, ttl=self._KLINE_BATCH_TTL_SECONDS)
        return dict(grouped)

    def get_kline_range(
        self, symbol: str, start_date: str, end_date: str
    ) -> list[dict[str, Any]]:
        """按闭区间 ``[start_date, end_date]`` 升序读取单只股票日线。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT trade_date, open, high, low, close, volume, amount
                FROM kline_daily
                WHERE symbol = %s AND trade_date >= %s AND trade_date <= %s
                ORDER BY trade_date ASC
                """,
                (symbol, start_date, end_date),
            ).fetchall()
        return [
            {
                "trade_date": row["trade_date"],
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
                "amount": float(row["amount"]),
            }
            for row in rows
        ]

    def set_sync_state(
        self,
        *,
        attempt_trade_date: str,
        success_trade_date: str | None,
        status: str,
        symbol_count: int,
        total_symbols: int = 0,
        synced_symbols: int = 0,
        success_symbols: int = 0,
        failed_symbols: int = 0,
        task_id: str | None = None,
        trigger_mode: str = "auto",
        updated_at: str,
        message: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kline_sync_state (
                    id, last_attempt_trade_date, last_success_trade_date, status, symbol_count,
                    total_symbols, synced_symbols, success_symbols, failed_symbols, task_id, trigger_mode,
                    updated_at, message
                ) VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(id) DO UPDATE SET
                    last_attempt_trade_date=excluded.last_attempt_trade_date,
                    last_success_trade_date=excluded.last_success_trade_date,
                    status=excluded.status,
                    symbol_count=excluded.symbol_count,
                    total_symbols=excluded.total_symbols,
                    synced_symbols=excluded.synced_symbols,
                    success_symbols=excluded.success_symbols,
                    failed_symbols=excluded.failed_symbols,
                    task_id=excluded.task_id,
                    trigger_mode=excluded.trigger_mode,
                    updated_at=excluded.updated_at,
                    message=excluded.message
                """,
                (
                    attempt_trade_date,
                    success_trade_date,
                    status,
                    symbol_count,
                    total_symbols,
                    synced_symbols,
                    success_symbols,
                    failed_symbols,
                    task_id,
                    trigger_mode,
                    updated_at,
                    message,
                ),
            )

    def start_sync_task(
        self,
        *,
        task_id: str,
        trigger_mode: str,
        trade_date: str,
        total_symbols: int,
        started_at: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kline_sync_tasks(
                    task_id, trigger_mode, trade_date, status, total_symbols,
                    synced_symbols, success_symbols, failed_symbols,
                    started_at, finished_at, message
                ) VALUES (%s, %s, %s, 'running', %s, 0, 0, 0, %s, NULL, '开始同步')
                ON CONFLICT(task_id) DO UPDATE SET
                    trigger_mode=excluded.trigger_mode,
                    trade_date=excluded.trade_date,
                    status=excluded.status,
                    total_symbols=excluded.total_symbols,
                    synced_symbols=excluded.synced_symbols,
                    success_symbols=excluded.success_symbols,
                    failed_symbols=excluded.failed_symbols,
                    started_at=excluded.started_at,
                    finished_at=excluded.finished_at,
                    message=excluded.message
                """,
                (task_id, trigger_mode, trade_date, total_symbols, started_at),
            )

    def update_sync_task_progress(
        self,
        *,
        task_id: str,
        synced_symbols: int,
        success_symbols: int,
        failed_symbols: int,
        message: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE kline_sync_tasks
                SET synced_symbols = %s, success_symbols = %s, failed_symbols = %s, message = %s
                WHERE task_id = %s
                """,
                (synced_symbols, success_symbols, failed_symbols, message, task_id),
            )

    def finish_sync_task(
        self, *, task_id: str, status: str, finished_at: str, message: str
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE kline_sync_tasks
                SET status = %s, finished_at = %s, message = %s
                WHERE task_id = %s
                """,
                (status, finished_at, message, task_id),
            )

    def add_sync_task_detail(
        self,
        *,
        task_id: str,
        symbol: str,
        status: str,
        elapsed_ms: int,
        error_message: str,
        data_source: str = "",
        fallback_reason: str = "",
        created_at: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kline_sync_task_details(
                    task_id, symbol, status, elapsed_ms, error_message,
                    data_source, fallback_reason, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    task_id,
                    symbol,
                    status,
                    elapsed_ms,
                    error_message,
                    data_source,
                    fallback_reason,
                    created_at,
                ),
            )

    def add_sync_task_details(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        payload = [
            (
                str(r.get("task_id", "")),
                str(r.get("symbol", "")),
                str(r.get("status", "")),
                int(r.get("elapsed_ms", 0)),
                str(r.get("error_message", "")),
                str(r.get("data_source", "")),
                str(r.get("fallback_reason", "")),
                str(r.get("created_at", "")),
            )
            for r in rows
            if r.get("task_id") and r.get("symbol") and r.get("status")
        ]
        if not payload:
            return
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO kline_sync_task_details(
                        task_id, symbol, status, elapsed_ms, error_message,
                        data_source, fallback_reason, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    payload,
                )

    def record_sync_batch(
        self,
        *,
        kline_items: list[tuple[str, dict[str, Any]]],
        detail_rows: list[dict[str, Any]],
        updated_at: str,
        task_id: str,
        synced_symbols: int,
        success_symbols: int,
        failed_symbols: int,
        attempt_trade_date: str,
        success_trade_date: str | None,
        status: str,
        symbol_count: int,
        total_symbols: int,
        trigger_mode: str,
        message: str,
    ) -> int:
        """Persist one sync batch in a single transaction."""
        kline_payload = [
            (
                str(symbol),
                str(row.get("trade_date", "")),
                float(row.get("open", 0.0)),
                float(row.get("high", 0.0)),
                float(row.get("low", 0.0)),
                float(row.get("close", 0.0)),
                float(row.get("volume", 0.0)),
                float(row.get("amount", 0.0)),
                str(row.get("source") or "unknown"),
                str(row.get("fallback_reason") or ""),
                updated_at,
            )
            for symbol, row in kline_items
            if str(symbol) and str(row.get("trade_date", ""))
        ]
        detail_payload = [
            (
                str(r.get("task_id", "")),
                str(r.get("symbol", "")),
                str(r.get("status", "")),
                int(r.get("elapsed_ms", 0)),
                str(r.get("error_message", "")),
                str(r.get("data_source", "")),
                str(r.get("fallback_reason", "")),
                str(r.get("created_at", "")),
            )
            for r in detail_rows
            if r.get("task_id") and r.get("symbol") and r.get("status")
        ]

        with self._connect() as conn:
            if kline_payload:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO kline_daily(
                            symbol, trade_date, open, high, low, close, volume, amount,
                            source, fallback_reason, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT(symbol, trade_date) DO UPDATE SET
                            open=excluded.open,
                            high=excluded.high,
                            low=excluded.low,
                            close=excluded.close,
                            volume=excluded.volume,
                            amount=excluded.amount,
                            source=excluded.source,
                            fallback_reason=excluded.fallback_reason,
                            updated_at=excluded.updated_at
                        """,
                        kline_payload,
                    )
                self._clear_db_stats_cache_conn(conn)
            if detail_payload:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO kline_sync_task_details(
                            task_id, symbol, status, elapsed_ms, error_message,
                            data_source, fallback_reason, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        detail_payload,
                    )
            conn.execute(
                """
                UPDATE kline_sync_tasks
                SET synced_symbols = %s, success_symbols = %s, failed_symbols = %s, message = %s
                WHERE task_id = %s
                """,
                (synced_symbols, success_symbols, failed_symbols, message, task_id),
            )
            conn.execute(
                """
                INSERT INTO kline_sync_state (
                    id, last_attempt_trade_date, last_success_trade_date, status, symbol_count,
                    total_symbols, synced_symbols, success_symbols, failed_symbols, task_id, trigger_mode,
                    updated_at, message
                ) VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(id) DO UPDATE SET
                    last_attempt_trade_date=excluded.last_attempt_trade_date,
                    last_success_trade_date=excluded.last_success_trade_date,
                    status=excluded.status,
                    symbol_count=excluded.symbol_count,
                    total_symbols=excluded.total_symbols,
                    synced_symbols=excluded.synced_symbols,
                    success_symbols=excluded.success_symbols,
                    failed_symbols=excluded.failed_symbols,
                    task_id=excluded.task_id,
                    trigger_mode=excluded.trigger_mode,
                    updated_at=excluded.updated_at,
                    message=excluded.message
                """,
                (
                    attempt_trade_date,
                    success_trade_date,
                    status,
                    symbol_count,
                    total_symbols,
                    synced_symbols,
                    success_symbols,
                    failed_symbols,
                    task_id,
                    trigger_mode,
                    updated_at,
                    message,
                ),
            )
        if kline_payload:
            self._invalidate_kline_cache_mem([p[0] for p in kline_payload])
        return len(kline_payload)

    def fail_running_sync_tasks(
        self, *, finished_at: str, message: str, task_id: str | None = None
    ) -> int:
        with self._connect() as conn:
            if task_id:
                cur = conn.execute(
                    """
                    UPDATE kline_sync_tasks
                    SET status = 'failed', finished_at = %s, message = %s
                    WHERE status = 'running' AND task_id = %s
                    """,
                    (finished_at, message, task_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE kline_sync_tasks
                    SET status = 'failed', finished_at = %s, message = %s
                    WHERE status = 'running'
                    """,
                    (finished_at, message),
                )
            return max(0, int(cur.rowcount or 0))

    def get_sync_state(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM kline_sync_state WHERE id = 1").fetchone()
            if row is None:
                return {
                    "last_attempt_trade_date": None,
                    "last_success_trade_date": None,
                    "status": "idle",
                    "symbol_count": 0,
                    "total_symbols": 0,
                    "synced_symbols": 0,
                    "success_symbols": 0,
                    "failed_symbols": 0,
                    "task_id": None,
                    "trigger_mode": "auto",
                    "updated_at": "",
                    "message": "",
                }
            total_symbols = int(row["total_symbols"] or 0)
            synced_symbols = int(row["synced_symbols"] or 0)
            return {
                "last_attempt_trade_date": row["last_attempt_trade_date"],
                "last_success_trade_date": row["last_success_trade_date"],
                "status": row["status"],
                "symbol_count": int(row["symbol_count"]),
                "total_symbols": total_symbols,
                "synced_symbols": synced_symbols,
                "success_symbols": int(row["success_symbols"] or 0),
                "failed_symbols": int(row["failed_symbols"] or 0),
                "task_id": row["task_id"],
                "trigger_mode": row["trigger_mode"] or "auto",
                "progress_pct": round((synced_symbols / total_symbols) * 100, 2)
                if total_symbols > 0
                else 0.0,
                "updated_at": row["updated_at"],
                "message": row["message"],
            }

    def list_sync_tasks(self, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        safe_page = max(1, int(page))
        safe_size = max(1, min(int(page_size), 200))
        offset = (safe_page - 1) * safe_size
        with self._connect() as conn:
            total_row = conn.execute(
                "SELECT COUNT(*) AS c FROM kline_sync_tasks"
            ).fetchone()
            total = int(total_row["c"] or 0) if total_row is not None else 0
            rows = conn.execute(
                """
                SELECT task_id, trigger_mode, trade_date, status, total_symbols, synced_symbols, success_symbols, failed_symbols,
                       started_at, finished_at, message
                FROM kline_sync_tasks
                ORDER BY started_at DESC
                LIMIT %s OFFSET %s
                """,
                (safe_size, offset),
            ).fetchall()
        items = [
            {
                "task_id": row["task_id"],
                "trigger_mode": row["trigger_mode"],
                "trade_date": row["trade_date"],
                "status": row["status"],
                "total_symbols": int(row["total_symbols"] or 0),
                "synced_symbols": int(row["synced_symbols"] or 0),
                "success_symbols": int(row["success_symbols"] or 0),
                "failed_symbols": int(row["failed_symbols"] or 0),
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "message": row["message"],
            }
            for row in rows
        ]
        return {
            "page": safe_page,
            "page_size": safe_size,
            "total": total,
            "items": items,
        }

    def get_sync_task_detail(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            task = conn.execute(
                """
                SELECT task_id, trigger_mode, trade_date, status, total_symbols, synced_symbols, success_symbols, failed_symbols,
                       started_at, finished_at, message
                FROM kline_sync_tasks
                WHERE task_id = %s
                """,
                (task_id,),
            ).fetchone()
            if task is None:
                return None
            details = conn.execute(
                """
                SELECT symbol, status, elapsed_ms, error_message, created_at
                FROM kline_sync_task_details
                WHERE task_id = %s
                ORDER BY id ASC
                """,
                (task_id,),
            ).fetchall()
        return {
            "task": {
                "task_id": task["task_id"],
                "trigger_mode": task["trigger_mode"],
                "trade_date": task["trade_date"],
                "status": task["status"],
                "total_symbols": int(task["total_symbols"] or 0),
                "synced_symbols": int(task["synced_symbols"] or 0),
                "success_symbols": int(task["success_symbols"] or 0),
                "failed_symbols": int(task["failed_symbols"] or 0),
                "started_at": task["started_at"],
                "finished_at": task["finished_at"],
                "message": task["message"],
            },
            "items": [
                {
                    "symbol": row["symbol"],
                    "status": row["status"],
                    "elapsed_ms": int(row["elapsed_ms"] or 0),
                    "error_message": row["error_message"] or "",
                    "created_at": row["created_at"],
                }
                for row in details
            ],
        }

    # ── 日频增强 / 资金流 / 指数 / 分钟线 ──────────────────

    @staticmethod
    def _optional_float(row: dict[str, Any], key: str) -> float | None:
        value = row.get(key)
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return None if math.isnan(number) else number

    def upsert_daily_extras(self, rows: list[dict[str, Any]], updated_at: str) -> int:
        payload = [
            (
                str(row.get("symbol", "")),
                str(row.get("trade_date", "")),
                self._optional_float(row, "pe_ttm"),
                self._optional_float(row, "pb"),
                self._optional_float(row, "ps_ttm"),
                self._optional_float(row, "turnover_rate"),
                self._optional_float(row, "turnover_rate_f"),
                self._optional_float(row, "volume_ratio"),
                self._optional_float(row, "total_mv"),
                self._optional_float(row, "circ_mv"),
                self._optional_float(row, "up_limit"),
                self._optional_float(row, "down_limit"),
                self._optional_float(row, "adj_factor"),
                updated_at,
            )
            for row in rows
            if str(row.get("symbol", "")) and str(row.get("trade_date", ""))
        ]
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO kline_daily_extras(
                        symbol, trade_date, pe_ttm, pb, ps_ttm, turnover_rate,
                        turnover_rate_f, volume_ratio, total_mv, circ_mv,
                        up_limit, down_limit, adj_factor, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        pe_ttm=COALESCE(excluded.pe_ttm, kline_daily_extras.pe_ttm),
                        pb=COALESCE(excluded.pb, kline_daily_extras.pb),
                        ps_ttm=COALESCE(excluded.ps_ttm, kline_daily_extras.ps_ttm),
                        turnover_rate=COALESCE(excluded.turnover_rate, kline_daily_extras.turnover_rate),
                        turnover_rate_f=COALESCE(excluded.turnover_rate_f, kline_daily_extras.turnover_rate_f),
                        volume_ratio=COALESCE(excluded.volume_ratio, kline_daily_extras.volume_ratio),
                        total_mv=COALESCE(excluded.total_mv, kline_daily_extras.total_mv),
                        circ_mv=COALESCE(excluded.circ_mv, kline_daily_extras.circ_mv),
                        up_limit=COALESCE(excluded.up_limit, kline_daily_extras.up_limit),
                        down_limit=COALESCE(excluded.down_limit, kline_daily_extras.down_limit),
                        adj_factor=COALESCE(excluded.adj_factor, kline_daily_extras.adj_factor),
                        updated_at=excluded.updated_at
                    """,
                    payload,
                )
        return len(payload)

    def upsert_moneyflow(self, rows: list[dict[str, Any]], updated_at: str) -> int:
        fields = [
            "buy_sm_amount",
            "sell_sm_amount",
            "buy_md_amount",
            "sell_md_amount",
            "buy_lg_amount",
            "sell_lg_amount",
            "buy_elg_amount",
            "sell_elg_amount",
            "net_mf_amount",
        ]
        payload = [
            (
                str(row.get("symbol", "")),
                str(row.get("trade_date", "")),
                *[self._optional_float(row, field) for field in fields],
                updated_at,
            )
            for row in rows
            if str(row.get("symbol", "")) and str(row.get("trade_date", ""))
        ]
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO moneyflow_daily(
                        symbol, trade_date,
                        buy_sm_amount, sell_sm_amount,
                        buy_md_amount, sell_md_amount,
                        buy_lg_amount, sell_lg_amount,
                        buy_elg_amount, sell_elg_amount,
                        net_mf_amount, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        buy_sm_amount=excluded.buy_sm_amount,
                        sell_sm_amount=excluded.sell_sm_amount,
                        buy_md_amount=excluded.buy_md_amount,
                        sell_md_amount=excluded.sell_md_amount,
                        buy_lg_amount=excluded.buy_lg_amount,
                        sell_lg_amount=excluded.sell_lg_amount,
                        buy_elg_amount=excluded.buy_elg_amount,
                        sell_elg_amount=excluded.sell_elg_amount,
                        net_mf_amount=excluded.net_mf_amount,
                        updated_at=excluded.updated_at
                    """,
                    payload,
                )
        return len(payload)

    def upsert_market_capital_flow(
        self, rows: list[dict[str, Any]], updated_at: str
    ) -> int:
        payload = [
            (
                str(row.get("trade_date", "")),
                self._optional_float(row, "hgt"),
                self._optional_float(row, "sgt"),
                self._optional_float(row, "north_money"),
                self._optional_float(row, "south_money"),
                updated_at,
            )
            for row in rows
            if str(row.get("trade_date", ""))
        ]
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO market_capital_flow(
                        trade_date, hgt, sgt, north_money, south_money, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT(trade_date) DO UPDATE SET
                        hgt=excluded.hgt,
                        sgt=excluded.sgt,
                        north_money=excluded.north_money,
                        south_money=excluded.south_money,
                        updated_at=excluded.updated_at
                    """,
                    payload,
                )
        return len(payload)

    def upsert_index_daily(self, rows: list[dict[str, Any]], updated_at: str) -> int:
        payload = [
            (
                str(row.get("ts_code", "")),
                str(row.get("trade_date", "")),
                self._optional_float(row, "open"),
                self._optional_float(row, "high"),
                self._optional_float(row, "low"),
                self._optional_float(row, "close"),
                self._optional_float(row, "pre_close"),
                self._optional_float(row, "change"),
                self._optional_float(row, "pct_chg"),
                self._optional_float(row, "volume"),
                self._optional_float(row, "amount"),
                updated_at,
            )
            for row in rows
            if str(row.get("ts_code", "")) and str(row.get("trade_date", ""))
        ]
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO index_daily(
                        ts_code, trade_date, open, high, low, close, pre_close,
                        change, pct_chg, volume, amount, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(ts_code, trade_date) DO UPDATE SET
                        open=excluded.open,
                        high=excluded.high,
                        low=excluded.low,
                        close=excluded.close,
                        pre_close=excluded.pre_close,
                        change=excluded.change,
                        pct_chg=excluded.pct_chg,
                        volume=excluded.volume,
                        amount=excluded.amount,
                        updated_at=excluded.updated_at
                    """,
                    payload,
                )
        return len(payload)

    def upsert_minute_bars(self, rows: list[dict[str, Any]], updated_at: str) -> int:
        payload = [
            (
                str(row.get("symbol", "")),
                str(row.get("bar_time", "")),
                str(row.get("trade_date", "")),
                self._optional_float(row, "open"),
                self._optional_float(row, "high"),
                self._optional_float(row, "low"),
                self._optional_float(row, "close"),
                self._optional_float(row, "volume"),
                self._optional_float(row, "amount"),
                str(row.get("source") or "tushare.rt_min"),
                updated_at,
            )
            for row in rows
            if str(row.get("symbol", "")) and str(row.get("bar_time", ""))
        ]
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO kline_minute(
                        symbol, bar_time, trade_date, open, high, low, close,
                        volume, amount, source, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(symbol, bar_time) DO UPDATE SET
                        trade_date=excluded.trade_date,
                        open=excluded.open,
                        high=excluded.high,
                        low=excluded.low,
                        close=excluded.close,
                        volume=excluded.volume,
                        amount=excluded.amount,
                        source=excluded.source,
                        updated_at=excluded.updated_at
                    """,
                    payload,
                )
        return len(payload)

    def set_enrichment_state(
        self,
        dataset: str,
        *,
        trade_date: str,
        status: str,
        row_count: int,
        message: str,
        updated_at: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO enrichment_sync_state(
                    dataset, trade_date, status, row_count, message, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT(dataset) DO UPDATE SET
                    trade_date=excluded.trade_date,
                    status=excluded.status,
                    row_count=excluded.row_count,
                    message=excluded.message,
                    updated_at=excluded.updated_at
                """,
                (dataset, trade_date, status, int(row_count), message, updated_at),
            )

    def get_daily_extras(self, symbol: str, days: int = 30) -> list[dict[str, Any]]:
        query_days = max(1, min(days, 365))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT trade_date, pe_ttm, pb, ps_ttm, turnover_rate, turnover_rate_f,
                       volume_ratio, total_mv, circ_mv, up_limit, down_limit, adj_factor
                FROM kline_daily_extras
                WHERE symbol = %s
                ORDER BY trade_date DESC
                LIMIT %s
                """,
                (symbol, query_days),
            ).fetchall()
        return [
            {
                "trade_date": row["trade_date"],
                "pe_ttm": row["pe_ttm"],
                "pb": row["pb"],
                "ps_ttm": row["ps_ttm"],
                "turnover_rate": row["turnover_rate"],
                "turnover_rate_f": row["turnover_rate_f"],
                "volume_ratio": row["volume_ratio"],
                "total_mv": row["total_mv"],
                "circ_mv": row["circ_mv"],
                "up_limit": row["up_limit"],
                "down_limit": row["down_limit"],
                "adj_factor": row["adj_factor"],
            }
            for row in reversed(rows)
        ]

    def get_moneyflow(self, symbol: str, days: int = 30) -> list[dict[str, Any]]:
        query_days = max(1, min(days, 365))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM moneyflow_daily
                WHERE symbol = %s
                ORDER BY trade_date DESC
                LIMIT %s
                """,
                (symbol, query_days),
            ).fetchall()
        return [
            {
                "trade_date": row["trade_date"],
                "buy_sm_amount": row["buy_sm_amount"],
                "sell_sm_amount": row["sell_sm_amount"],
                "buy_md_amount": row["buy_md_amount"],
                "sell_md_amount": row["sell_md_amount"],
                "buy_lg_amount": row["buy_lg_amount"],
                "sell_lg_amount": row["sell_lg_amount"],
                "buy_elg_amount": row["buy_elg_amount"],
                "sell_elg_amount": row["sell_elg_amount"],
                "net_mf_amount": row["net_mf_amount"],
            }
            for row in reversed(rows)
        ]

    def get_market_capital_flow(self, days: int = 30) -> list[dict[str, Any]]:
        query_days = max(1, min(days, 365))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT trade_date, hgt, sgt, north_money, south_money
                FROM market_capital_flow
                ORDER BY trade_date DESC
                LIMIT %s
                """,
                (query_days,),
            ).fetchall()
        return [
            {
                "trade_date": row["trade_date"],
                "hgt": row["hgt"],
                "sgt": row["sgt"],
                "north_money": row["north_money"],
                "south_money": row["south_money"],
            }
            for row in reversed(rows)
        ]

    def get_index_daily(self, ts_code: str, days: int = 30) -> list[dict[str, Any]]:
        query_days = max(1, min(days, 365))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT trade_date, open, high, low, close, pre_close, change,
                       pct_chg, volume, amount
                FROM index_daily
                WHERE ts_code = %s
                ORDER BY trade_date DESC
                LIMIT %s
                """,
                (ts_code, query_days),
            ).fetchall()
        return [
            {
                "trade_date": row["trade_date"],
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "pre_close": row["pre_close"],
                "change": row["change"],
                "pct_chg": row["pct_chg"],
                "volume": row["volume"],
                "amount": row["amount"],
            }
            for row in reversed(rows)
        ]

    def get_minute_bars(
        self,
        symbol: str,
        trade_date: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        query_limit = max(1, min(limit, 2000))
        with self._connect() as conn:
            if trade_date:
                rows = conn.execute(
                    """
                    SELECT bar_time, trade_date, open, high, low, close, volume, amount, source
                    FROM kline_minute
                    WHERE symbol = %s AND trade_date = %s
                    ORDER BY bar_time DESC
                    LIMIT %s
                    """,
                    (symbol, trade_date, query_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT bar_time, trade_date, open, high, low, close, volume, amount, source
                    FROM kline_minute
                    WHERE symbol = %s
                    ORDER BY bar_time DESC
                    LIMIT %s
                    """,
                    (symbol, query_limit),
                ).fetchall()
        return [
            {
                "bar_time": row["bar_time"],
                "trade_date": row["trade_date"],
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "volume": row["volume"],
                "amount": row["amount"],
                "source": row["source"],
            }
            for row in reversed(rows)
        ]

    def get_enrichment_overview(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            states = {
                str(row["dataset"]): dict(row)
                for row in conn.execute(
                    "SELECT * FROM enrichment_sync_state"
                ).fetchall()
            }
            stats = {
                dataset: conn.execute(sql).fetchone()
                for dataset, _, sql in self._OVERVIEW_QUERIES
            }

        overview: list[dict[str, Any]] = []
        for dataset, label, _sql in self._OVERVIEW_QUERIES:
            state = states.get(dataset, {})
            row = stats.get(dataset)
            latest_date = str(row["latest_date"] or "") if row is not None else ""
            item: dict[str, Any] = {
                "dataset": dataset,
                "label": label,
                "trade_date": state.get("trade_date") or "",
                "status": state.get("status") or "none",
                "row_count": int(state.get("row_count") or 0),
                "message": state.get("message") or "",
                "updated_at": state.get("updated_at") or "",
                "latest_trade_date": latest_date,
                "total_rows": int(row["total"] or 0) if row is not None else 0,
            }
            if dataset == "minute" and row is not None:
                item["latest_bar_time"] = str(row["latest_bar"] or "")
            overview.append(item)
        return overview

    # ── 打板核心数据底座（issue #22）──────────────────────────

    @staticmethod
    def _optional_text(row: dict[str, Any], key: str) -> str | None:
        value = row.get(key)
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() in {"nan", "none", "nat"}:
            return None
        return text

    @staticmethod
    def _optional_int(row: dict[str, Any], key: str) -> int | None:
        number = KlineSQLiteStore._optional_float(row, key)
        return None if number is None else int(round(number))

    def upsert_limit_board_daily(
        self, rows: list[dict[str, Any]], synced_at: str
    ) -> int:
        """涨停/跌停/炸板主表；``(symbol, trade_date)`` 幂等 upsert。

        金额单位统一为元；``None`` 表示源数据缺失，重复同步时用 COALESCE
        保留已有值，避免后到的空响应把已定型的封板质量字段擦掉。
        """
        num_fields = [
            "fd_amount",
            "amount",
            "limit_amount",
            "turnover_ratio",
            "float_mv",
            "total_mv",
            "close",
            "pct_chg",
        ]
        payload = []
        for row in rows:
            symbol = str(row.get("symbol") or "").strip()
            trade_date = str(row.get("trade_date") or "").strip()
            if not symbol or not trade_date:
                continue
            payload.append(
                (
                    symbol,
                    trade_date,
                    self._optional_text(row, "ts_code"),
                    self._optional_text(row, "name"),
                    self._optional_text(row, "industry"),
                    # 源字段名是 Tushare 的 ``limit``；列名为 ``limit_flag``（保留字）。
                    self._optional_text(row, "limit")
                    or self._optional_text(row, "limit_flag"),
                    self._optional_text(row, "first_time"),
                    self._optional_text(row, "last_time"),
                    self._optional_int(row, "open_times"),
                    self._optional_int(row, "limit_times"),
                    self._optional_text(row, "up_stat"),
                    *[self._optional_float(row, field) for field in num_fields],
                    str(row.get("source") or "tushare.limit_list_d"),
                    synced_at,
                )
            )
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO limit_board_daily(
                        symbol, trade_date, ts_code, name, industry, limit_flag,
                        first_time, last_time, open_times, limit_times, up_stat,
                        fd_amount, amount, limit_amount, turnover_ratio,
                        float_mv, total_mv, close, pct_chg, source, synced_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        ts_code=COALESCE(excluded.ts_code, limit_board_daily.ts_code),
                        name=COALESCE(excluded.name, limit_board_daily.name),
                        industry=COALESCE(excluded.industry, limit_board_daily.industry),
                        limit_flag=COALESCE(excluded.limit_flag, limit_board_daily.limit_flag),
                        first_time=COALESCE(excluded.first_time, limit_board_daily.first_time),
                        last_time=COALESCE(excluded.last_time, limit_board_daily.last_time),
                        open_times=COALESCE(excluded.open_times, limit_board_daily.open_times),
                        limit_times=COALESCE(excluded.limit_times, limit_board_daily.limit_times),
                        up_stat=COALESCE(excluded.up_stat, limit_board_daily.up_stat),
                        fd_amount=COALESCE(excluded.fd_amount, limit_board_daily.fd_amount),
                        amount=COALESCE(excluded.amount, limit_board_daily.amount),
                        limit_amount=COALESCE(excluded.limit_amount, limit_board_daily.limit_amount),
                        turnover_ratio=COALESCE(excluded.turnover_ratio, limit_board_daily.turnover_ratio),
                        float_mv=COALESCE(excluded.float_mv, limit_board_daily.float_mv),
                        total_mv=COALESCE(excluded.total_mv, limit_board_daily.total_mv),
                        close=COALESCE(excluded.close, limit_board_daily.close),
                        pct_chg=COALESCE(excluded.pct_chg, limit_board_daily.pct_chg),
                        source=COALESCE(excluded.source, limit_board_daily.source),
                        synced_at=excluded.synced_at
                    """,
                    payload,
                )
        return len(payload)

    def update_limit_board_theme(
        self, rows: list[dict[str, Any]], synced_at: str
    ) -> int:
        """用 ``kpl_list`` 回填板型/题材/涨停原因；只更新已存在的行。

        返回被更新的行数（未命中的行不写入，避免造出只有题材没有封板质量的数据）。
        """
        payload = [
            (
                self._optional_text(row, "board_type"),
                self._optional_text(row, "theme"),
                self._optional_text(row, "limit_reason"),
                synced_at,
                str(row.get("symbol") or "").strip(),
                str(row.get("trade_date") or "").strip(),
            )
            for row in rows
            if str(row.get("symbol") or "").strip()
            and str(row.get("trade_date") or "").strip()
        ]
        if not payload:
            return 0
        updated = 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                for params in payload:
                    cur.execute(
                        """
                        UPDATE limit_board_daily
                        SET board_type = COALESCE(%s, board_type),
                            theme = COALESCE(%s, theme),
                            limit_reason = COALESCE(%s, limit_reason),
                            synced_at = %s
                        WHERE symbol = %s AND trade_date = %s
                        """,
                        params,
                    )
                    if cur.rowcount and cur.rowcount > 0:
                        updated += cur.rowcount
        return updated

    def upsert_limit_ladder(self, rows: list[dict[str, Any]], synced_at: str) -> int:
        payload = [
            (
                str(row.get("trade_date") or "").strip(),
                self._optional_int(row, "ladder_level"),
                int(row.get("stock_count") or 0),
                json.dumps(row.get("symbols") or [], ensure_ascii=False),
                self._optional_float(row, "fd_amount_sum"),
                self._optional_float(row, "amount_sum"),
                self._optional_float(row, "avg_open_times"),
                self._optional_int(row, "prev_level_count"),
                self._optional_float(row, "promotion_ratio"),
                str(row.get("source") or "limit_list_d"),
                synced_at,
            )
            for row in rows
            if str(row.get("trade_date") or "").strip()
            and self._optional_int(row, "ladder_level") is not None
        ]
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO limit_ladder_daily(
                        trade_date, ladder_level, stock_count, symbols_json,
                        fd_amount_sum, amount_sum, avg_open_times,
                        prev_level_count, promotion_ratio, source, synced_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(trade_date, ladder_level) DO UPDATE SET
                        stock_count=excluded.stock_count,
                        symbols_json=excluded.symbols_json,
                        fd_amount_sum=COALESCE(excluded.fd_amount_sum, limit_ladder_daily.fd_amount_sum),
                        amount_sum=COALESCE(excluded.amount_sum, limit_ladder_daily.amount_sum),
                        avg_open_times=COALESCE(excluded.avg_open_times, limit_ladder_daily.avg_open_times),
                        prev_level_count=COALESCE(excluded.prev_level_count, limit_ladder_daily.prev_level_count),
                        promotion_ratio=COALESCE(excluded.promotion_ratio, limit_ladder_daily.promotion_ratio),
                        source=excluded.source,
                        synced_at=excluded.synced_at
                    """,
                    payload,
                )
        return len(payload)

    def upsert_dragon_tiger(self, rows: list[dict[str, Any]], synced_at: str) -> int:
        numeric = [
            "close",
            "pct_change",
            "turnover_rate",
            "amount",
            "l_buy",
            "l_sell",
            "l_amount",
            "net_amount",
            "net_rate",
            "amount_rate",
            "float_values",
        ]
        payload = []
        for row in rows:
            symbol = str(row.get("symbol") or "").strip()
            trade_date = str(row.get("trade_date") or "").strip()
            if not symbol or not trade_date:
                continue
            payload.append(
                (
                    symbol,
                    trade_date,
                    str(row.get("reason") or "").strip(),
                    self._optional_text(row, "ts_code"),
                    self._optional_text(row, "name"),
                    *[self._optional_float(row, field) for field in numeric],
                    str(row.get("source") or "tushare.top_list"),
                    synced_at,
                )
            )
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO dragon_tiger_daily(
                        symbol, trade_date, reason, ts_code, name,
                        close, pct_change, turnover_rate, amount,
                        l_buy, l_sell, l_amount, net_amount,
                        net_rate, amount_rate, float_values,
                        source, synced_at
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s
                    )
                    ON CONFLICT(symbol, trade_date, reason) DO UPDATE SET
                        ts_code=COALESCE(excluded.ts_code, dragon_tiger_daily.ts_code),
                        name=COALESCE(excluded.name, dragon_tiger_daily.name),
                        close=COALESCE(excluded.close, dragon_tiger_daily.close),
                        pct_change=COALESCE(excluded.pct_change, dragon_tiger_daily.pct_change),
                        turnover_rate=COALESCE(excluded.turnover_rate, dragon_tiger_daily.turnover_rate),
                        amount=COALESCE(excluded.amount, dragon_tiger_daily.amount),
                        l_buy=COALESCE(excluded.l_buy, dragon_tiger_daily.l_buy),
                        l_sell=COALESCE(excluded.l_sell, dragon_tiger_daily.l_sell),
                        l_amount=COALESCE(excluded.l_amount, dragon_tiger_daily.l_amount),
                        net_amount=COALESCE(excluded.net_amount, dragon_tiger_daily.net_amount),
                        net_rate=COALESCE(excluded.net_rate, dragon_tiger_daily.net_rate),
                        amount_rate=COALESCE(excluded.amount_rate, dragon_tiger_daily.amount_rate),
                        float_values=COALESCE(excluded.float_values, dragon_tiger_daily.float_values),
                        source=excluded.source,
                        synced_at=excluded.synced_at
                    """,
                    payload,
                )
        return len(payload)

    def upsert_dragon_tiger_seats(
        self, rows: list[dict[str, Any]], synced_at: str
    ) -> int:
        """营业部席位；同 ``(date, symbol, seat, side, reason)`` 多席位聚合。"""
        numeric = ["buy_amount", "buy_rate", "sell_amount", "sell_rate", "net_amount"]
        payload = []
        for row in rows:
            symbol = str(row.get("symbol") or "").strip()
            trade_date = str(row.get("trade_date") or "").strip()
            seat_name = str(row.get("seat_name") or "").strip()
            side = str(row.get("side") or "").strip()
            if not symbol or not trade_date or not seat_name or not side:
                continue
            payload.append(
                (
                    trade_date,
                    symbol,
                    seat_name,
                    side,
                    str(row.get("reason") or "").strip(),
                    self._optional_text(row, "ts_code"),
                    self._optional_text(row, "stock_name"),
                    *[self._optional_float(row, field) for field in numeric],
                    int(row.get("seat_count") or 1),
                    str(row.get("source") or "tushare.top_inst"),
                    synced_at,
                )
            )
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO dragon_tiger_seat_daily(
                        trade_date, symbol, seat_name, side, reason,
                        ts_code, stock_name,
                        buy_amount, buy_rate, sell_amount, sell_rate, net_amount,
                        seat_count, source, synced_at
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s
                    )
                    ON CONFLICT(trade_date, symbol, seat_name, side, reason) DO UPDATE SET
                        ts_code=COALESCE(excluded.ts_code, dragon_tiger_seat_daily.ts_code),
                        stock_name=COALESCE(excluded.stock_name, dragon_tiger_seat_daily.stock_name),
                        buy_amount=COALESCE(excluded.buy_amount, dragon_tiger_seat_daily.buy_amount),
                        buy_rate=COALESCE(excluded.buy_rate, dragon_tiger_seat_daily.buy_rate),
                        sell_amount=COALESCE(excluded.sell_amount, dragon_tiger_seat_daily.sell_amount),
                        sell_rate=COALESCE(excluded.sell_rate, dragon_tiger_seat_daily.sell_rate),
                        net_amount=COALESCE(excluded.net_amount, dragon_tiger_seat_daily.net_amount),
                        seat_count=excluded.seat_count,
                        source=excluded.source,
                        synced_at=excluded.synced_at
                    """,
                    payload,
                )
        return len(payload)

    def upsert_hot_money_seats(self, rows: list[dict[str, Any]], synced_at: str) -> int:
        payload = []
        for row in rows:
            seat_name = str(row.get("seat_name") or "").strip()
            if not seat_name:
                continue
            payload.append(
                (
                    seat_name,
                    str(row.get("org_code") or "").strip(),
                    self._optional_text(row, "category"),
                    self._optional_text(row, "description"),
                    json.dumps(row.get("orgs") or [], ensure_ascii=False),
                    int(row.get("appear_count") or 0),
                    self._optional_text(row, "last_trade_date"),
                    str(row.get("source") or "tushare.hm_list"),
                    synced_at,
                )
            )
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO hot_money_seat(
                        seat_name, org_code, category, description, orgs_json,
                        appear_count, last_trade_date, source, synced_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(seat_name, org_code) DO UPDATE SET
                        category=COALESCE(excluded.category, hot_money_seat.category),
                        description=COALESCE(excluded.description, hot_money_seat.description),
                        orgs_json=excluded.orgs_json,
                        appear_count=CASE WHEN excluded.appear_count > 0
                            THEN excluded.appear_count ELSE hot_money_seat.appear_count END,
                        last_trade_date=COALESCE(excluded.last_trade_date, hot_money_seat.last_trade_date),
                        source=excluded.source,
                        synced_at=excluded.synced_at
                    """,
                    payload,
                )
        return len(payload)

    def upsert_hsgt_top10(self, rows: list[dict[str, Any]], synced_at: str) -> int:
        numeric = [
            "close",
            "change",
            "amount",
            "net_amount",
            "buy_amount",
            "sell_amount",
        ]
        payload = []
        for row in rows:
            symbol = str(row.get("symbol") or "").strip()
            trade_date = str(row.get("trade_date") or "").strip()
            market_type = str(row.get("market_type") or "").strip()
            if not symbol or not trade_date or not market_type:
                continue
            payload.append(
                (
                    trade_date,
                    symbol,
                    market_type,
                    self._optional_text(row, "ts_code"),
                    self._optional_text(row, "name"),
                    self._optional_int(row, "rank_no"),
                    *[self._optional_float(row, field) for field in numeric],
                    str(row.get("source") or "tushare.hsgt_top10"),
                    synced_at,
                )
            )
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO hsgt_top10_daily(
                        trade_date, symbol, market_type, ts_code, name, rank_no,
                        close, change, amount, net_amount, buy_amount, sell_amount,
                        source, synced_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s,
                        %s, %s
                    )
                    ON CONFLICT(trade_date, symbol, market_type) DO UPDATE SET
                        ts_code=COALESCE(excluded.ts_code, hsgt_top10_daily.ts_code),
                        name=COALESCE(excluded.name, hsgt_top10_daily.name),
                        rank_no=COALESCE(excluded.rank_no, hsgt_top10_daily.rank_no),
                        close=COALESCE(excluded.close, hsgt_top10_daily.close),
                        change=COALESCE(excluded.change, hsgt_top10_daily.change),
                        amount=COALESCE(excluded.amount, hsgt_top10_daily.amount),
                        net_amount=COALESCE(excluded.net_amount, hsgt_top10_daily.net_amount),
                        buy_amount=COALESCE(excluded.buy_amount, hsgt_top10_daily.buy_amount),
                        sell_amount=COALESCE(excluded.sell_amount, hsgt_top10_daily.sell_amount),
                        source=excluded.source,
                        synced_at=excluded.synced_at
                    """,
                    payload,
                )
        return len(payload)

    def get_limit_board_daily(
        self,
        trade_date: str,
        *,
        board: str | None = None,
        min_limit_times: int | None = None,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        query_limit = max(1, min(int(limit), 3000))
        query: LiteralString = "SELECT * FROM limit_board_daily WHERE trade_date = %s"
        params: list[Any] = [trade_date]
        if board:
            query += " AND limit_flag = %s"
            params.append(board)
        if min_limit_times is not None:
            query += " AND limit_times >= %s"
            params.append(int(min_limit_times))
        query += " ORDER BY COALESCE(fd_amount, 0) DESC LIMIT %s"
        params.append(query_limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def get_limit_ladder(self, trade_date: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT trade_date, ladder_level, stock_count, symbols_json,
                       fd_amount_sum, amount_sum, avg_open_times,
                       prev_level_count, promotion_ratio, source, synced_at
                FROM limit_ladder_daily WHERE trade_date = %s
                ORDER BY ladder_level DESC
                """,
                (trade_date,),
            ).fetchall()
        items = []
        for row in rows:
            try:
                symbols = json.loads(row["symbols_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                symbols = []
            items.append(
                {
                    "trade_date": row["trade_date"],
                    "ladder_level": int(row["ladder_level"]),
                    "stock_count": int(row["stock_count"] or 0),
                    "symbols": symbols,
                    "fd_amount_sum": row["fd_amount_sum"],
                    "amount_sum": row["amount_sum"],
                    "avg_open_times": row["avg_open_times"],
                    "prev_level_count": row["prev_level_count"],
                    "promotion_ratio": row["promotion_ratio"],
                    "source": row["source"],
                    "synced_at": row["synced_at"],
                }
            )
        return items

    def get_dragon_tiger(
        self, trade_date: str, symbol: str | None = None
    ) -> list[dict[str, Any]]:
        query: LiteralString = "SELECT * FROM dragon_tiger_daily WHERE trade_date = %s"
        params: list[Any] = [trade_date]
        if symbol:
            query += " AND symbol = %s"
            params.append(symbol)
        query += " ORDER BY COALESCE(net_amount, 0) DESC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def get_dragon_tiger_seats(
        self,
        trade_date: str,
        symbol: str | None = None,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        query_limit = max(1, min(int(limit), 3000))
        query: LiteralString = (
            "SELECT * FROM dragon_tiger_seat_daily WHERE trade_date = %s"
        )
        params: list[Any] = [trade_date]
        if symbol:
            query += " AND symbol = %s"
            params.append(symbol)
        query += " ORDER BY symbol ASC, COALESCE(net_amount, 0) DESC LIMIT %s"
        params.append(query_limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def get_hot_money_seats(
        self, keyword: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        query_limit = max(1, min(int(limit), 1000))
        query: LiteralString = "SELECT * FROM hot_money_seat"
        params: list[Any] = []
        if keyword:
            query += " WHERE seat_name ILIKE %s OR description ILIKE %s"
            like = f"%{keyword}%"
            params.extend([like, like])
        query += " ORDER BY appear_count DESC, seat_name ASC LIMIT %s"
        params.append(query_limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        items = []
        for row in rows:
            try:
                orgs = json.loads(row["orgs_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                orgs = []
            item = dict(row)
            item["orgs"] = orgs
            item.pop("orgs_json", None)
            items.append(item)
        return items

    def get_hsgt_top10(self, trade_date: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM hsgt_top10_daily WHERE trade_date = %s "
                "ORDER BY market_type ASC, COALESCE(rank_no, 0) ASC",
                (trade_date,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_daily_with_limits(self, trade_date: str) -> list[dict[str, Any]]:
        """日线 + 涨跌停价，供 ``limit_list_d`` 无权限时的自算降级。

        只返回当条记录，不做任何涨停判定（判定集中在服务层，便于单测）。
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT k.symbol,
                       k.trade_date,
                       k.open,
                       k.high,
                       k.low,
                       k.close,
                       k.volume,
                       k.amount,
                       e.up_limit,
                       e.down_limit,
                       e.circ_mv,
                       e.total_mv,
                       e.turnover_rate
                FROM kline_daily k
                LEFT JOIN kline_daily_extras e
                    ON e.symbol = k.symbol AND e.trade_date = k.trade_date
                WHERE k.trade_date = %s
                """,
                (trade_date,),
            ).fetchall()
        return [dict(row) for row in rows]

    def latest_board_trade_date(self) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(trade_date) AS d FROM limit_board_daily"
            ).fetchone()
        return str(row["d"]) if row and row["d"] else ""

    def previous_board_trade_date(self, trade_date: str) -> str:
        """严格早于 ``trade_date`` 的最近一个已有涨停板数据的交易日。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(trade_date) AS d FROM limit_board_daily WHERE trade_date < %s",
                (trade_date,),
            ).fetchone()
        return str(row["d"]) if row and row["d"] else ""

    def get_limit_board_coverage(self, trade_date: str) -> dict[str, Any]:
        """覆盖率统计：行数、涨停/跌停/炸板分布与关键字段非空率。

        ``non_null_ratio`` 以当日全部打板记录为分母；``up_non_null_ratio``
        只以涨停（U）记录为分母 —— issue #22 的验收口径是后者
        （``limit_times``/``first_time``/``open_times``/``fd_amount`` 非空率 ≥ 90%）。
        """
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN limit_flag = 'U' THEN 1 ELSE 0 END) AS up_count,
                    SUM(CASE WHEN limit_flag = 'D' THEN 1 ELSE 0 END) AS down_count,
                    SUM(CASE WHEN limit_flag = 'Z' THEN 1 ELSE 0 END) AS broken_count,
                    COUNT(first_time) AS first_time_rows,
                    COUNT(last_time) AS last_time_rows,
                    COUNT(open_times) AS open_times_rows,
                    COUNT(limit_times) AS limit_times_rows,
                    COUNT(fd_amount) AS fd_amount_rows,
                    COUNT(up_stat) AS up_stat_rows,
                    COUNT(theme) AS theme_rows,
                    MAX(synced_at) AS synced_at
                FROM limit_board_daily WHERE trade_date = %s
                """,
                (trade_date,),
            ).fetchone()
            up_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COUNT(first_time) AS first_time_rows,
                    COUNT(open_times) AS open_times_rows,
                    COUNT(limit_times) AS limit_times_rows,
                    COUNT(fd_amount) AS fd_amount_rows
                FROM limit_board_daily WHERE trade_date = %s AND limit_flag = 'U'
                """,
                (trade_date,),
            ).fetchone()
        total = int(row["total"] or 0) if row is not None else 0
        up_total = int(up_row["total"] or 0) if up_row is not None else 0

        def _ratio(key: str, base: int) -> float | None:
            if not base or row is None:
                return None
            return round(int(row[key] or 0) / base, 4)

        def _up_ratio(key: str) -> float | None:
            if not up_total or up_row is None:
                return None
            return round(int(up_row[key] or 0) / up_total, 4)

        return {
            "trade_date": trade_date,
            "total_rows": total,
            "up_count": int(row["up_count"] or 0) if row is not None else 0,
            "down_count": int(row["down_count"] or 0) if row is not None else 0,
            "broken_count": int(row["broken_count"] or 0) if row is not None else 0,
            "non_null_ratio": {
                "first_time": _ratio("first_time_rows", total),
                "last_time": _ratio("last_time_rows", total),
                "open_times": _ratio("open_times_rows", total),
                "limit_times": _ratio("limit_times_rows", total),
                "fd_amount": _ratio("fd_amount_rows", total),
                "up_stat": _ratio("up_stat_rows", total),
                "theme": _ratio("theme_rows", total),
            },
            "up_non_null_ratio": {
                "first_time": _up_ratio("first_time_rows"),
                "open_times": _up_ratio("open_times_rows"),
                "limit_times": _up_ratio("limit_times_rows"),
                "fd_amount": _up_ratio("fd_amount_rows"),
            },
            "synced_at": (row["synced_at"] or "") if row is not None else "",
        }

    # ── 数据统计 ─────────────────────────────────────────────

    def _recompute_and_store_stats(
        self, conn: psycopg.Connection[Any]
    ) -> dict[str, Any]:
        sym_row = conn.execute(
            """
            WITH RECURSIVE t(symbol) AS (
                SELECT MIN(symbol) FROM kline_daily
                UNION ALL
                SELECT (
                    SELECT MIN(symbol)
                    FROM kline_daily
                    WHERE symbol > t.symbol
                )
                FROM t
                WHERE t.symbol IS NOT NULL
            )
            SELECT COUNT(*) AS symbol_count
            FROM t
            WHERE symbol IS NOT NULL
            """
        ).fetchone()
        agg_row = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM kline_daily) AS row_count,
                (SELECT MIN(trade_date) FROM kline_daily) AS min_date,
                (SELECT MAX(trade_date) FROM kline_daily) AS max_date,
                COALESCE(pg_total_relation_size(to_regclass('kline_daily')), 0) AS size_bytes
            """
        ).fetchone()
        symbol_count = int(sym_row["symbol_count"] or 0) if sym_row is not None else 0
        row_count = int(agg_row["row_count"] or 0) if agg_row is not None else 0
        min_date = str(agg_row["min_date"] or "") if agg_row is not None else ""
        max_date = str(agg_row["max_date"] or "") if agg_row is not None else ""
        db_size_bytes = int(agg_row["size_bytes"] or 0) if agg_row is not None else 0
        updated_at = now_cn().isoformat(timespec="seconds")
        conn.execute(
            """
            INSERT INTO kline_stats_cache (
                id, symbol_count, row_count, min_date, max_date, db_size_bytes, updated_at
            ) VALUES (1, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                symbol_count = excluded.symbol_count,
                row_count = excluded.row_count,
                min_date = excluded.min_date,
                max_date = excluded.max_date,
                db_size_bytes = excluded.db_size_bytes,
                updated_at = excluded.updated_at
            """,
            (
                symbol_count,
                row_count,
                min_date,
                max_date,
                db_size_bytes,
                updated_at,
            ),
        )
        return {
            "symbol_count": symbol_count,
            "row_count": row_count,
            "min_date": min_date,
            "max_date": max_date,
            "db_size_bytes": db_size_bytes,
            "db_size_mb": round(db_size_bytes / (1024 * 1024), 2),
        }

    def _load_or_compute_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT symbol_count, row_count, min_date, max_date, db_size_bytes, updated_at
                FROM kline_stats_cache
                WHERE id = 1
                """
            ).fetchone()
            if row is not None and str(row["updated_at"] or ""):
                db_size_bytes = int(row["db_size_bytes"] or 0)
                return {
                    "symbol_count": int(row["symbol_count"] or 0),
                    "row_count": int(row["row_count"] or 0),
                    "min_date": str(row["min_date"] or ""),
                    "max_date": str(row["max_date"] or ""),
                    "db_size_bytes": db_size_bytes,
                    "db_size_mb": round(db_size_bytes / (1024 * 1024), 2),
                }
            return self._recompute_and_store_stats(conn)

    def get_stats(self, *, force_refresh: bool = False) -> dict[str, Any]:
        cache_key = (*self._cache_prefix(), "stats")
        if force_refresh:
            PERF_CACHE.invalidate(cache_key)
            with self._connect() as conn:
                fresh = self._recompute_and_store_stats(conn)
            PERF_CACHE.set(cache_key, fresh, ttl=self._STATS_TTL_SECONDS)
            return dict(fresh)

        cached = PERF_CACHE.get_or_compute(
            cache_key,
            self._load_or_compute_stats,
            ttl=self._STATS_TTL_SECONDS,
        )
        return dict(cached)

    def get_trade_dates_from_db(self, limit: int = 3000) -> list[str]:
        """从 kline_daily 提取所有不重复的交易日（升序，经松散索引扫描）。"""
        safe_limit = max(1, int(limit))
        cache_key = (*self._cache_prefix(), "trade_dates", safe_limit)

        def _fetch() -> list[str]:
            with self._connect() as conn:
                with conn.cursor(row_factory=tuple_row) as cur:
                    rows = cur.execute(
                        """
                        WITH RECURSIVE td(trade_date) AS (
                            SELECT MIN(trade_date) FROM kline_daily
                            UNION ALL
                            SELECT (
                                SELECT MIN(trade_date)
                                FROM kline_daily
                                WHERE trade_date > td.trade_date
                            )
                            FROM td
                            WHERE td.trade_date IS NOT NULL
                        )
                        SELECT trade_date
                        FROM td
                        WHERE trade_date IS NOT NULL
                        ORDER BY trade_date ASC
                        LIMIT %s
                        """,
                        (safe_limit,),
                    ).fetchall()
            return [str(r[0]) for r in rows]

        cached = PERF_CACHE.get_or_compute(
            cache_key,
            _fetch,
            ttl=self._SYMBOLS_TTL_SECONDS,
        )
        return list(cached)

    def get_all_symbols(self) -> list[str]:
        """从 kline_daily 提取所有不重复的 symbol（主键松散索引扫描 + 内存缓存）。"""
        cache_key = (*self._cache_prefix(), "all_symbols")

        def _fetch() -> list[str]:
            with self._connect() as conn:
                with conn.cursor(row_factory=tuple_row) as cur:
                    rows = cur.execute(
                        """
                        WITH RECURSIVE t(symbol) AS (
                            SELECT MIN(symbol) FROM kline_daily
                            UNION ALL
                            SELECT (
                                SELECT MIN(symbol)
                                FROM kline_daily
                                WHERE symbol > t.symbol
                            )
                            FROM t
                            WHERE t.symbol IS NOT NULL
                        )
                        SELECT symbol
                        FROM t
                        WHERE symbol IS NOT NULL
                        ORDER BY symbol ASC
                        """
                    ).fetchall()
            return [str(r[0]) for r in rows]

        cached = PERF_CACHE.get_or_compute(
            cache_key,
            _fetch,
            ttl=self._SYMBOLS_TTL_SECONDS,
        )
        return list(cached)

    def get_latest_snapshot(
        self, trade_date: str | None = None
    ) -> list[dict[str, Any]]:
        """从 kline_daily 构建最近交易日的类行情快照，用于替代实时接口。"""
        with self._connect() as conn:
            if not trade_date:
                row = conn.execute(
                    "SELECT MAX(trade_date) AS d FROM kline_daily"
                ).fetchone()
                trade_date = row["d"] if row and row["d"] else ""
            if not trade_date:
                return []

            rows = conn.execute(
                """
                WITH latest AS (
                    SELECT symbol, trade_date, open, high, low, close, volume, amount
                    FROM kline_daily WHERE trade_date = %s
                ),
                prev AS (
                    SELECT k.symbol, k.close AS prev_close
                    FROM kline_daily k
                    INNER JOIN (
                        SELECT symbol, MAX(trade_date) AS td
                        FROM kline_daily WHERE trade_date < %s
                        GROUP BY symbol
                    ) p ON k.symbol = p.symbol AND k.trade_date = p.td
                )
                SELECT l.symbol, l.open, l.high, l.low, l.close, l.volume, l.amount,
                       COALESCE(p.prev_close, l.close) AS prev_close
                FROM latest l
                LEFT JOIN prev p ON l.symbol = p.symbol
                """,
                (trade_date, trade_date),
            ).fetchall()

        return [
            {
                "symbol": r["symbol"],
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": float(r["volume"]),
                "amount": float(r["amount"]),
                "prev_close": float(r["prev_close"]),
                "trade_date": trade_date,
            }
            for r in rows
        ]

    def upsert_symbol_names(self, name_map: dict[str, str], updated_at: str) -> int:
        """批量写入股票代码到名称的映射（幂等）。返回写入条数。"""
        if not name_map:
            return 0
        payload = [
            (str(code), str(name), updated_at)
            for code, name in name_map.items()
            if code and name
        ]
        if not payload:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO symbol_names(symbol, name, updated_at)
                    VALUES(%s, %s, %s)
                    ON CONFLICT(symbol) DO UPDATE SET
                        name = excluded.name,
                        updated_at = excluded.updated_at
                    """,
                    payload,
                )
        PERF_CACHE.invalidate((*self._cache_prefix(), "symbol_names"))
        return len(payload)

    def load_symbol_names(self) -> dict[str, str]:
        """读取全部 symbol->name 映射（带进程内 TTL 缓存）。"""
        cache_key = (*self._cache_prefix(), "symbol_names")

        def _fetch() -> dict[str, str]:
            with self._connect() as conn:
                with conn.cursor(row_factory=tuple_row) as cur:
                    rows = cur.execute(
                        "SELECT symbol, name FROM symbol_names"
                    ).fetchall()
            return {str(sym): str(name) for sym, name in rows}

        cached = PERF_CACHE.get_or_compute(
            cache_key,
            _fetch,
            ttl=self._NAMES_TTL_SECONDS,
        )
        return dict(cached)

    def get_existing_pairs(self, trade_dates: list[str]) -> set[tuple[str, str]]:
        """Return set of (symbol, trade_date) that already exist in kline_daily."""
        if not trade_dates:
            return set()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT symbol, trade_date FROM kline_daily WHERE trade_date = ANY(%s)",
                (list(trade_dates),),
            ).fetchall()
        return {(r["symbol"], r["trade_date"]) for r in rows}

    # ── 检查报告持久化 ───────────────────────────────────────

    def save_check_report(self, report: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO kline_check_reports(check_time, report_json) VALUES (%s, %s)",
                (report.get("check_time", ""), json.dumps(report, ensure_ascii=False)),
            )
            conn.execute(
                "DELETE FROM kline_check_reports WHERE id NOT IN (SELECT id FROM kline_check_reports ORDER BY id DESC LIMIT 50)"
            )

    def get_latest_check_report(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT report_json FROM kline_check_reports ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["report_json"])
        except (json.JSONDecodeError, TypeError):
            return None


KlineStore = KlineSQLiteStore
