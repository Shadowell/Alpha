#!/usr/bin/env python3
"""高速、无损、可校验的 SQLite → PostgreSQL 全量数据迁移工具。

全仓库唯一允许直接 ``import sqlite3`` 读取旧 SQLite 源库的脚本。
支持：
* 只读 URI（``file:<path>?mode=ro`` + ``PRAGMA query_only = ON``）读取全部 4 个历史库
  （``funnel_state.db`` / ``market_kline.db`` / ``jobs.db`` / ``alt_sentiment.db``），绝不修改源文件；
* 自动执行 ``migrate_all(dsn)`` 确保 PostgreSQL 4 个 Schema 32 张表结构完整；
* ``psycopg3`` ``COPY ... FROM STDIN`` 按 ``--batch-size``（默认 50,000）流式批量导入，
  清洗文本中的 ``\\x00`` NUL 字节，规范浮点 ``NaN`` / ``Inf`` 为 ``NULL``；
* 导入大表 ``kline_daily`` 前（空表或 ``--truncate`` 模式）自动删除非主键二级索引，
  导入完成后原子重建索引并执行 ``ANALYZE``；
* 支持 ``--truncate`` 幂等重导、``--upsert`` 分批暂存合并、非空保护、``--tables`` 子集迁移；
* 导入后自动重置全部 6 张自增主键表及 ``jobs.seq`` 的 IDENTITY 序列；
* 内置 ``--verify`` / ``--verify-only`` 三层强校验（32 表行数、``kline_daily`` 按年聚合、
  6 张核心状态小表逐行主键与字段/JSON 精确核对），任一不匹配返回非零退出码。
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import math
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any
from urllib.parse import quote

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.pg_migrations import migrate_all  # noqa: E402
from app.services.pg_pool import (  # noqa: E402
    pg_connection,
    redact_dsn,
    resolve_database_url,
    resolve_schema,
    ro_connection,
)

logger = logging.getLogger("migrate_sqlite_to_pg")

DEFAULT_SOURCE_DIR = Path("data")
DEFAULT_BATCH_SIZE = 50_000

_FLOAT_PG_TYPES = frozenset({"double precision", "real", "numeric"})
_INT_PG_TYPES = frozenset({"smallint", "integer", "bigint"})
_NON_FINITE_TOKENS = frozenset(
    {
        "",
        "nan",
        "+nan",
        "-nan",
        "inf",
        "+inf",
        "-inf",
        "infinity",
        "+infinity",
        "-infinity",
    }
)


@dataclass(frozen=True)
class TableSpec:
    """单张业务表的 SQLite → PostgreSQL 映射契约。"""

    db_filename: str
    namespace: str
    table: str
    pk_columns: tuple[str, ...]
    identity_column: str | None = None
    rowid_to_column: str | None = None
    drop_secondary_indexes_on_bulk: bool = False
    is_state_table: bool = False


TABLE_SPECS: tuple[TableSpec, ...] = (
    # ── funnel_state.db (10 tables) ──
    TableSpec(
        "funnel_state.db", "funnel", "funnel_state", ("id",), is_state_table=True
    ),
    TableSpec(
        "funnel_state.db",
        "funnel",
        "strategy_profiles",
        ("id",),
        identity_column="id",
    ),
    TableSpec("funnel_state.db", "funnel", "notice_state", ("id",)),
    TableSpec("funnel_state.db", "funnel", "kv_store", ("key",), is_state_table=True),
    TableSpec(
        "funnel_state.db",
        "funnel",
        "custom_strategies",
        ("id",),
        is_state_table=True,
    ),
    TableSpec(
        "funnel_state.db",
        "funnel",
        "paper_positions",
        ("id",),
        is_state_table=True,
    ),
    TableSpec(
        "funnel_state.db",
        "funnel",
        "paper_trades",
        ("id",),
        is_state_table=True,
    ),
    TableSpec(
        "funnel_state.db",
        "funnel",
        "agent_tasks",
        ("id",),
        identity_column="id",
    ),
    TableSpec("funnel_state.db", "funnel", "agent_monitor_config", ("id",)),
    TableSpec(
        "funnel_state.db",
        "funnel",
        "agent_monitor_messages",
        ("id",),
        identity_column="id",
    ),
    # ── market_kline.db (19 tables) ──
    TableSpec(
        "market_kline.db",
        "market",
        "kline_daily",
        ("symbol", "trade_date"),
        drop_secondary_indexes_on_bulk=True,
    ),
    TableSpec("market_kline.db", "market", "kline_sync_state", ("id",)),
    TableSpec("market_kline.db", "market", "kline_sync_tasks", ("task_id",)),
    TableSpec(
        "market_kline.db",
        "market",
        "kline_sync_task_details",
        ("id",),
        identity_column="id",
    ),
    TableSpec(
        "market_kline.db",
        "market",
        "kline_check_reports",
        ("id",),
        identity_column="id",
    ),
    TableSpec("market_kline.db", "market", "symbol_names", ("symbol",)),
    TableSpec(
        "market_kline.db", "market", "kline_daily_extras", ("symbol", "trade_date")
    ),
    TableSpec("market_kline.db", "market", "moneyflow_daily", ("symbol", "trade_date")),
    TableSpec("market_kline.db", "market", "market_capital_flow", ("trade_date",)),
    TableSpec("market_kline.db", "market", "index_daily", ("ts_code", "trade_date")),
    TableSpec("market_kline.db", "market", "kline_minute", ("symbol", "bar_time")),
    TableSpec("market_kline.db", "market", "enrichment_sync_state", ("dataset",)),
    TableSpec(
        "market_kline.db", "market", "limit_board_daily", ("symbol", "trade_date")
    ),
    TableSpec(
        "market_kline.db",
        "market",
        "limit_ladder_daily",
        ("trade_date", "ladder_level"),
    ),
    TableSpec(
        "market_kline.db",
        "market",
        "dragon_tiger_daily",
        ("symbol", "trade_date", "reason"),
    ),
    TableSpec(
        "market_kline.db",
        "market",
        "dragon_tiger_seat_daily",
        ("trade_date", "symbol", "seat_name", "side", "reason"),
    ),
    TableSpec("market_kline.db", "market", "hot_money_seat", ("seat_name", "org_code")),
    TableSpec(
        "market_kline.db",
        "market",
        "hsgt_top10_daily",
        ("trade_date", "symbol", "market_type"),
    ),
    TableSpec("market_kline.db", "market", "market_sentiment_daily", ("trade_date",)),
    # ── jobs.db (1 table) ──
    TableSpec(
        "jobs.db",
        "jobs",
        "jobs",
        ("id",),
        identity_column="seq",
        rowid_to_column="seq",
        is_state_table=True,
    ),
    # ── alt_sentiment.db (2 tables) ──
    TableSpec(
        "alt_sentiment.db",
        "alt",
        "alt_sentiment_raw",
        ("id",),
        identity_column="id",
    ),
    TableSpec(
        "alt_sentiment.db", "alt", "alt_sentiment_daily", ("symbol", "trade_date")
    ),
)

TABLE_SPEC_MAP: dict[str, TableSpec] = {spec.table: spec for spec in TABLE_SPECS}

DB_FILENAMES: tuple[str, ...] = (
    "funnel_state.db",
    "market_kline.db",
    "jobs.db",
    "alt_sentiment.db",
)

STATE_VERIFY_TABLES: tuple[str, ...] = tuple(
    spec.table for spec in TABLE_SPECS if spec.is_state_table
)

IDENTITY_TABLES: tuple[tuple[str, str, str], ...] = tuple(
    (spec.namespace, spec.table, spec.identity_column)
    for spec in TABLE_SPECS
    if spec.identity_column is not None
)


@dataclass(frozen=True)
class PgColumnInfo:
    name: str
    data_type: str
    is_nullable: bool
    has_default: bool
    is_identity: bool


class SanitizeStats:
    """记录单表迁移清洗计数。"""

    __slots__ = ("nul_count", "nan_count")

    def __init__(self) -> None:
        self.nul_count = 0
        self.nan_count = 0


def _sqlite_quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def open_sqlite_readonly(db_path: Path) -> sqlite3.Connection:
    """严格以只读 URI 模式打开源 SQLite 数据库，绝不写入或创建文件。"""
    resolved = db_path.resolve()
    uri = f"file:{quote(str(resolved), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _sqlite_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({_sqlite_quote_ident(table)})").fetchall()
    return [str(row[1]) for row in rows]


def _sqlite_has_rowid(conn: sqlite3.Connection, table: str) -> bool:
    try:
        conn.execute(f"SELECT rowid FROM {_sqlite_quote_ident(table)} LIMIT 0")
        return True
    except sqlite3.OperationalError:
        return False


def _pg_table_exists(conn: psycopg.Connection[Any], schema: str, table: str) -> bool:
    with conn.cursor(row_factory=tuple_row) as cur:
        row = cur.execute(
            "SELECT to_regclass(%s) IS NOT NULL",
            (f'"{schema}"."{table}"',),
        ).fetchone()
    return bool(row and row[0])


def _pg_columns(
    conn: psycopg.Connection[Any], schema: str, table: str
) -> list[PgColumnInfo]:
    with conn.cursor(row_factory=tuple_row) as cur:
        rows = cur.execute(
            """
            SELECT column_name,
                   data_type,
                   is_nullable = 'YES' AS is_nullable,
                   column_default IS NOT NULL AS has_default,
                   is_identity = 'YES' AS is_identity
            FROM information_schema.columns
            WHERE table_schema = %s AND table_name = %s
            ORDER BY ordinal_position
            """,
            (schema, table),
        ).fetchall()
    return [
        PgColumnInfo(
            name=str(row[0]),
            data_type=str(row[1]),
            is_nullable=bool(row[2]),
            has_default=bool(row[3]),
            is_identity=bool(row[4]),
        )
        for row in rows
    ]


def _pg_row_count(conn: psycopg.Connection[Any], schema: str, table: str) -> int:
    with conn.cursor(row_factory=tuple_row) as cur:
        row = cur.execute(
            sql.SQL("SELECT COUNT(*) FROM {}.{}").format(
                sql.Identifier(schema), sql.Identifier(table)
            )
        ).fetchone()
    return int(row[0]) if row else 0


def _pg_secondary_indexes(
    conn: psycopg.Connection[Any], schema: str, table: str
) -> list[tuple[str, str]]:
    """返回目标表上的所有非主键、非唯一二级索引 ``(index_name, create_sql)``。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        rows = cur.execute(
            """
            SELECT c.relname AS index_name,
                   pg_get_indexdef(i.indexrelid) AS index_def
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_class t ON t.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s
              AND t.relname = %s
              AND NOT i.indisprimary
              AND NOT i.indisunique
            ORDER BY c.relname
            """,
            (schema, table),
        ).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def sanitize_value(
    value: Any,
    pg_type: str,
    stats: SanitizeStats | None = None,
) -> Any:
    """将 SQLite 读取出的单格值按 PostgreSQL 目标列类型规范化。

    * 文本中的 ``\\x00`` NUL 字节直接剔除（PG ``TEXT`` 不允许 NUL 字节）；
    * 浮点 ``NaN`` / ``±Inf``（含 SQLite 动态类型存入的 ``'NaN'`` / ``'Inf'`` 文本）
      统一转为 ``None``（SQL ``NULL``）；
    * ``bytes`` / ``memoryview`` 按 UTF-8 宽容解码并剔除 NUL 字节。
    """
    if value is None:
        return None

    if isinstance(value, memoryview):
        value = value.tobytes()

    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
        if "\x00" in text:
            if stats is not None:
                stats.nul_count += 1
            text = text.replace("\x00", "")
        value = text

    if pg_type in _FLOAT_PG_TYPES:
        if isinstance(value, bool):
            return float(int(value))
        if isinstance(value, int):
            return float(value)
        if isinstance(value, float):
            if math.isnan(value) or math.isinf(value):
                if stats is not None:
                    stats.nan_count += 1
                return None
            return value
        if isinstance(value, str):
            if "\x00" in value:
                if stats is not None:
                    stats.nul_count += 1
                value = value.replace("\x00", "")
            stripped = value.strip()
            if stripped.lower() in _NON_FINITE_TOKENS:
                if stats is not None:
                    stats.nan_count += 1
                return None
            parsed = float(stripped)
            if math.isnan(parsed) or math.isinf(parsed):
                if stats is not None:
                    stats.nan_count += 1
                return None
            return parsed
        return value

    if pg_type in _INT_PG_TYPES:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if math.isnan(value) or math.isinf(value):
                if stats is not None:
                    stats.nan_count += 1
                return None
            return int(value)
        if isinstance(value, str):
            if "\x00" in value:
                if stats is not None:
                    stats.nul_count += 1
                value = value.replace("\x00", "")
            stripped = value.strip()
            if stripped.lower() in _NON_FINITE_TOKENS:
                if stats is not None:
                    stats.nan_count += 1
                return None
            try:
                return int(stripped)
            except ValueError:
                parsed_f = float(stripped)
                if math.isnan(parsed_f) or math.isinf(parsed_f):
                    if stats is not None:
                        stats.nan_count += 1
                    return None
                return int(parsed_f)
        return value

    # TEXT / VARCHAR / other string-like columns
    if isinstance(value, str):
        if "\x00" in value:
            if stats is not None:
                stats.nul_count += 1
            return value.replace("\x00", "")
        return value

    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        if stats is not None:
            stats.nan_count += 1
        return None

    return str(value)


def resolve_selected_specs(tables: Sequence[str] | None) -> list[TableSpec]:
    """按 ``--tables`` 过滤待处理表清单，遇到未知表名直接抛错。"""
    if not tables:
        return list(TABLE_SPECS)

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in tables:
        for item in raw.split(","):
            name = item.strip()
            if name and name not in seen:
                cleaned.append(name)
                seen.add(name)

    if not cleaned:
        return list(TABLE_SPECS)

    unknown = [name for name in cleaned if name not in TABLE_SPEC_MAP]
    if unknown:
        raise ValueError(
            f"Unknown table name(s) in --tables: {', '.join(unknown)}. "
            f"Valid tables: {', '.join(sorted(TABLE_SPEC_MAP))}"
        )
    return [spec for spec in TABLE_SPECS if spec.table in seen]


def _resolve_column_plan(
    sqlite_conn: sqlite3.Connection,
    pg_cols: list[PgColumnInfo],
    spec: TableSpec,
) -> tuple[list[str], list[str], list[str], list[str], bool]:
    """计算 SQLite 源表与 PG 目标表的列交集。

    返回 ``(sqlite_select_exprs, target_pg_cols, target_pg_types, ignored_sqlite_cols, order_by_rowid)``。
    """
    sqlite_cols = _sqlite_columns(sqlite_conn, spec.table)
    sqlite_col_set = set(sqlite_cols)
    pg_col_map = {col.name: col for col in pg_cols}

    common_cols = [col.name for col in pg_cols if col.name in sqlite_col_set]
    ignored_sqlite_cols = [col for col in sqlite_cols if col not in pg_col_map]

    select_exprs = [_sqlite_quote_ident(col) for col in common_cols]
    target_cols = list(common_cols)
    order_by_rowid = False

    # jobs.seq 承接 SQLite 隐式 rowid 以保持历史任务创建顺序
    if (
        spec.rowid_to_column is not None
        and spec.rowid_to_column in pg_col_map
        and spec.rowid_to_column not in sqlite_col_set
        and _sqlite_has_rowid(sqlite_conn, spec.table)
    ):
        select_exprs.insert(0, f"rowid AS {_sqlite_quote_ident(spec.rowid_to_column)}")
        target_cols.insert(0, spec.rowid_to_column)
        order_by_rowid = True

    missing_required = [
        col.name
        for col in pg_cols
        if col.name not in target_cols
        and not col.is_nullable
        and not col.has_default
        and not col.is_identity
    ]
    if missing_required:
        raise ValueError(
            f"SQLite table {spec.table!r} is missing required NOT NULL PostgreSQL "
            f"column(s) without default: {', '.join(missing_required)}"
        )

    target_types = [pg_col_map[col].data_type for col in target_cols]
    return select_exprs, target_cols, target_types, ignored_sqlite_cols, order_by_rowid


def _reset_identity_sequence(
    cur: psycopg.Cursor[Any],
    schema: str,
    table: str,
    identity_col: str,
) -> int:
    """将 IDENTITY 序列同步至当前表内最大值（空表重置为下一值 1）。"""
    qualified = f'"{schema}"."{table}"'
    row = cur.execute(
        sql.SQL(
            """
            SELECT setval(
                pg_get_serial_sequence(%s, %s),
                COALESCE(max_val, 1),
                max_val IS NOT NULL
            )
            FROM (SELECT MAX({col}) AS max_val FROM {schema}.{table}) AS s
            """
        ).format(
            col=sql.Identifier(identity_col),
            schema=sql.Identifier(schema),
            table=sql.Identifier(table),
        ),
        (qualified, identity_col),
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else 1


def _upsert_stage_to_target(
    cur: psycopg.Cursor[Any],
    schema: str,
    spec: TableSpec,
    target_cols: list[str],
    stage_name: str,
) -> None:
    col_idents = sql.SQL(", ").join(sql.Identifier(c) for c in target_cols)
    pk_idents = sql.SQL(", ").join(sql.Identifier(c) for c in spec.pk_columns)
    non_pk_cols = [c for c in target_cols if c not in spec.pk_columns]

    if non_pk_cols:
        assignments = sql.SQL(", ").join(
            sql.SQL("{col} = EXCLUDED.{col}").format(col=sql.Identifier(c))
            for c in non_pk_cols
        )
        conflict_clause = sql.SQL("ON CONFLICT ({pk}) DO UPDATE SET {sets}").format(
            pk=pk_idents, sets=assignments
        )
    else:
        conflict_clause = sql.SQL("ON CONFLICT ({pk}) DO NOTHING").format(pk=pk_idents)

    cur.execute(
        sql.SQL(
            "INSERT INTO {schema}.{table} ({cols}) "
            "SELECT {cols} FROM {stage} {conflict}"
        ).format(
            schema=sql.Identifier(schema),
            table=sql.Identifier(spec.table),
            cols=col_idents,
            stage=sql.Identifier(stage_name),
            conflict=conflict_clause,
        )
    )


def _migrate_single_table(
    sqlite_conn: sqlite3.Connection,
    dsn: str,
    spec: TableSpec,
    *,
    batch_size: int,
    truncate: bool,
    upsert: bool,
) -> dict[str, Any]:
    started = time.perf_counter()
    schema = resolve_schema(spec.namespace)
    stats = SanitizeStats()

    sqlite_count_row = sqlite_conn.execute(
        f"SELECT COUNT(*) FROM {_sqlite_quote_ident(spec.table)}"
    ).fetchone()
    sqlite_row_count = int(sqlite_count_row[0]) if sqlite_count_row else 0

    dropped_indexes: list[str] = []
    rebuilt_indexes: list[str] = []
    sequence_value: int | None = None
    rows_migrated = 0

    with pg_connection(dsn) as pg_conn:
        pg_cols = _pg_columns(pg_conn, schema, spec.table)
        (
            select_exprs,
            target_cols,
            target_types,
            ignored_cols,
            order_by_rowid,
        ) = _resolve_column_plan(sqlite_conn, pg_cols, spec)

        existing_pg_count = _pg_row_count(pg_conn, schema, spec.table)
        if existing_pg_count > 0 and not truncate and not upsert:
            raise RuntimeError(
                f"Target table {schema}.{spec.table} already contains "
                f"{existing_pg_count} rows; re-run with --truncate or --upsert."
            )

        with pg_conn.cursor(row_factory=tuple_row) as cur:
            if truncate:
                cur.execute(
                    sql.SQL("TRUNCATE TABLE {}.{}").format(
                        sql.Identifier(schema), sql.Identifier(spec.table)
                    )
                )
                existing_pg_count = 0

            # 大表空表导入前临时卸载非主键二级索引，导完同事务重建
            index_defs: list[tuple[str, str]] = []
            if (
                spec.drop_secondary_indexes_on_bulk
                and not upsert
                and existing_pg_count == 0
                and sqlite_row_count > 0
            ):
                index_defs = _pg_secondary_indexes(pg_conn, schema, spec.table)
                for idx_name, _ in index_defs:
                    cur.execute(
                        sql.SQL("DROP INDEX IF EXISTS {}.{}").format(
                            sql.Identifier(schema), sql.Identifier(idx_name)
                        )
                    )
                    dropped_indexes.append(idx_name)

            order_clause = " ORDER BY rowid ASC" if order_by_rowid else ""
            select_sql = (
                f"SELECT {', '.join(select_exprs)} "
                f"FROM {_sqlite_quote_ident(spec.table)}{order_clause}"
            )
            sqlite_cur = sqlite_conn.execute(select_sql)
            try:
                if sqlite_row_count > 0:
                    col_idents = sql.SQL(", ").join(
                        sql.Identifier(c) for c in target_cols
                    )
                    if upsert:
                        stage_name = f"_mig_stage_{spec.table}"
                        cur.execute(
                            sql.SQL(
                                "CREATE TEMP TABLE {stage} ON COMMIT DROP AS "
                                "SELECT {cols} FROM {schema}.{table} WITH NO DATA"
                            ).format(
                                stage=sql.Identifier(stage_name),
                                cols=col_idents,
                                schema=sql.Identifier(schema),
                                table=sql.Identifier(spec.table),
                            )
                        )
                        copy_sql = sql.SQL("COPY {stage} ({cols}) FROM STDIN").format(
                            stage=sql.Identifier(stage_name), cols=col_idents
                        )
                        batch_index = 0
                        while True:
                            batch = sqlite_cur.fetchmany(batch_size)
                            if not batch:
                                break
                            if batch_index > 0:
                                cur.execute(
                                    sql.SQL("TRUNCATE TABLE {}").format(
                                        sql.Identifier(stage_name)
                                    )
                                )
                            with cur.copy(copy_sql) as copy:
                                for row in batch:
                                    copy.write_row(
                                        tuple(
                                            sanitize_value(val, pg_type, stats)
                                            for val, pg_type in zip(row, target_types)
                                        )
                                    )
                            _upsert_stage_to_target(
                                cur, schema, spec, target_cols, stage_name
                            )
                            rows_migrated += len(batch)
                            batch_index += 1
                    else:
                        copy_sql = sql.SQL(
                            "COPY {schema}.{table} ({cols}) FROM STDIN"
                        ).format(
                            schema=sql.Identifier(schema),
                            table=sql.Identifier(spec.table),
                            cols=col_idents,
                        )
                        with cur.copy(copy_sql) as copy:
                            while True:
                                batch = sqlite_cur.fetchmany(batch_size)
                                if not batch:
                                    break
                                for row in batch:
                                    copy.write_row(
                                        tuple(
                                            sanitize_value(val, pg_type, stats)
                                            for val, pg_type in zip(row, target_types)
                                        )
                                    )
                                rows_migrated += len(batch)
            finally:
                sqlite_cur.close()

            for idx_name, idx_def in index_defs:
                cur.execute(idx_def)
                rebuilt_indexes.append(idx_name)

            if spec.identity_column is not None:
                sequence_value = _reset_identity_sequence(
                    cur, schema, spec.table, spec.identity_column
                )

    # 独立执行 ANALYZE 更新统计信息
    with pg_connection(dsn) as pg_conn:
        pg_conn.execute(
            sql.SQL("ANALYZE {}.{}").format(
                sql.Identifier(schema), sql.Identifier(spec.table)
            )
        )

    duration_ms = round((time.perf_counter() - started) * 1000, 2)
    logger.info(
        "migrated %s.%s: %d rows in %.1f ms (nul=%d, nan=%d)",
        schema,
        spec.table,
        rows_migrated,
        duration_ms,
        stats.nul_count,
        stats.nan_count,
    )
    return {
        "status": "migrated",
        "schema": schema,
        "table": spec.table,
        "source_db": spec.db_filename,
        "sqlite_rows": sqlite_row_count,
        "rows_migrated": rows_migrated,
        "columns_migrated": target_cols,
        "ignored_source_columns": ignored_cols,
        "sanitized_nul_count": stats.nul_count,
        "sanitized_nan_count": stats.nan_count,
        "dropped_indexes": dropped_indexes,
        "rebuilt_indexes": rebuilt_indexes,
        "sequence_reset": (
            {"column": spec.identity_column, "value": sequence_value}
            if spec.identity_column is not None
            else None
        ),
        "duration_ms": duration_ms,
    }


def _check_non_empty_targets(
    dsn: str,
    source_dir: Path,
    selected_specs: list[TableSpec],
) -> None:
    """未开启 ``--truncate`` / ``--upsert`` 时，在写入前统一拦截非空目标表。"""
    non_empty: list[str] = []
    specs_by_db: dict[str, list[TableSpec]] = {}
    for spec in selected_specs:
        specs_by_db.setdefault(spec.db_filename, []).append(spec)

    with ro_connection(dsn, dict_rows=False) as pg_conn:
        for db_filename, specs in specs_by_db.items():
            db_path = source_dir / db_filename
            if not db_path.is_file():
                continue
            sconn = open_sqlite_readonly(db_path)
            try:
                existing_sqlite_tables = _sqlite_tables(sconn)
            finally:
                sconn.close()
            for spec in specs:
                if spec.table not in existing_sqlite_tables:
                    continue
                schema = resolve_schema(spec.namespace)
                count = _pg_row_count(pg_conn, schema, spec.table)
                if count > 0:
                    non_empty.append(f"{schema}.{spec.table} ({count} rows)")

    if non_empty:
        raise RuntimeError(
            "Target PostgreSQL table(s) already contain data: "
            + ", ".join(non_empty)
            + ". Re-run with --truncate to replace or --upsert to merge."
        )


def _float_close(
    a: float | None,
    b: float | None,
    *,
    rel_tol: float,
    abs_tol: float,
) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return math.isclose(float(a), float(b), rel_tol=rel_tol, abs_tol=abs_tol)


_QUANT_CLOSE = Decimal("0.0001")
_QUANT_AMOUNT = Decimal("0.01")


def _pg_numeric_round(value: Any, quantum: Decimal) -> Decimal | None:
    """与 PostgreSQL ``ROUND(float8::numeric, n)`` 完全一致的精确十进制舍入。

    PostgreSQL 将 ``double precision`` 转为 ``numeric`` 时按 ``DBL_DIG=15`` 有效数字
    输出十进制，再执行 half-away-from-zero（``ROUND_HALF_UP``）舍入；直接比对可消除
    SQLite ``ROUND()`` 的银行家舍入与浮点累加漂移。
    """
    sanitized = sanitize_value(value, "double precision")
    if sanitized is None:
        return None
    return Decimal(f"{float(sanitized):.15g}").quantize(quantum, rounding=ROUND_HALF_UP)


def _verify_kline_daily_yearly(
    sqlite_conn: sqlite3.Connection,
    pg_conn: psycopg.Connection[Any],
    schema: str,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    sqlite_by_year: dict[str, dict[str, Any]] = {}
    sqlite_cur = sqlite_conn.execute(
        "SELECT trade_date, close, amount FROM kline_daily"
    )
    try:
        while True:
            batch = sqlite_cur.fetchmany(batch_size)
            if not batch:
                break
            for trade_date, close_val, amount_val in batch:
                td = "" if trade_date is None else str(trade_date)
                year = td[:4]
                bucket = sqlite_by_year.get(year)
                if bucket is None:
                    bucket = {
                        "row_count": 0,
                        "min_trade_date": None,
                        "max_trade_date": None,
                        "sum_close": None,
                        "sum_amount": None,
                    }
                    sqlite_by_year[year] = bucket
                bucket["row_count"] += 1
                if trade_date is not None:
                    if (
                        bucket["min_trade_date"] is None
                        or td < bucket["min_trade_date"]
                    ):
                        bucket["min_trade_date"] = td
                    if (
                        bucket["max_trade_date"] is None
                        or td > bucket["max_trade_date"]
                    ):
                        bucket["max_trade_date"] = td
                rounded_close = _pg_numeric_round(close_val, _QUANT_CLOSE)
                if rounded_close is not None:
                    bucket["sum_close"] = (
                        rounded_close
                        if bucket["sum_close"] is None
                        else bucket["sum_close"] + rounded_close
                    )
                rounded_amount = _pg_numeric_round(amount_val, _QUANT_AMOUNT)
                if rounded_amount is not None:
                    bucket["sum_amount"] = (
                        rounded_amount
                        if bucket["sum_amount"] is None
                        else bucket["sum_amount"] + rounded_amount
                    )
    finally:
        sqlite_cur.close()

    with pg_conn.cursor(row_factory=tuple_row) as cur:
        pg_rows = cur.execute(
            sql.SQL(
                """
                SELECT substr(trade_date, 1, 4) AS year,
                       COUNT(*) AS row_count,
                       MIN(trade_date) AS min_trade_date,
                       MAX(trade_date) AS max_trade_date,
                       SUM(ROUND(close::numeric, 4)) AS sum_close,
                       SUM(ROUND(amount::numeric, 2)) AS sum_amount
                FROM {}.kline_daily
                GROUP BY substr(trade_date, 1, 4)
                ORDER BY year
                """
            ).format(sql.Identifier(schema))
        ).fetchall()

    pg_by_year = {
        str(r[0]): {
            "row_count": int(r[1]),
            "min_trade_date": r[2],
            "max_trade_date": r[3],
            "sum_close": r[4],
            "sum_amount": r[5],
        }
        for r in pg_rows
    }

    def _serialize_year(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "row_count": row["row_count"],
            "min_trade_date": row["min_trade_date"],
            "max_trade_date": row["max_trade_date"],
            "sum_close": (
                str(row["sum_close"]) if row["sum_close"] is not None else None
            ),
            "sum_amount": (
                str(row["sum_amount"]) if row["sum_amount"] is not None else None
            ),
        }

    all_years = sorted(set(sqlite_by_year) | set(pg_by_year))
    years_report: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []

    for year in all_years:
        s_row = sqlite_by_year.get(year)
        p_row = pg_by_year.get(year)
        if s_row is None or p_row is None:
            mismatch = {
                "year": year,
                "reason": "year_missing",
                "sqlite": _serialize_year(s_row),
                "pg": _serialize_year(p_row),
            }
            mismatches.append(mismatch)
            years_report.append({"year": year, "ok": False, **mismatch})
            continue

        year_ok = (
            s_row["row_count"] == p_row["row_count"]
            and s_row["min_trade_date"] == p_row["min_trade_date"]
            and s_row["max_trade_date"] == p_row["max_trade_date"]
            and s_row["sum_close"] == p_row["sum_close"]
            and s_row["sum_amount"] == p_row["sum_amount"]
        )
        entry = {
            "year": year,
            "ok": year_ok,
            "sqlite": _serialize_year(s_row),
            "pg": _serialize_year(p_row),
        }
        years_report.append(entry)
        if not year_ok:
            mismatches.append(entry)

    return {
        "ok": len(mismatches) == 0,
        "years_checked": len(all_years),
        "years": years_report,
        "mismatches": mismatches,
    }


def _preview(value: Any, limit: int = 120) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "...(truncated)"
    return value


def _verify_state_table(
    sqlite_conn: sqlite3.Connection,
    pg_conn: psycopg.Connection[Any],
    schema: str,
    spec: TableSpec,
) -> dict[str, Any]:
    pg_cols = _pg_columns(pg_conn, schema, spec.table)
    sqlite_cols = set(_sqlite_columns(sqlite_conn, spec.table))
    common_cols = [col for col in pg_cols if col.name in sqlite_cols]
    col_names = [col.name for col in common_cols]
    col_types = [col.data_type for col in common_cols]
    pk_indices = [col_names.index(pk) for pk in spec.pk_columns]

    sqlite_select = ", ".join(_sqlite_quote_ident(c) for c in col_names)
    sqlite_order = ", ".join(_sqlite_quote_ident(c) for c in spec.pk_columns)
    sqlite_rows = sqlite_conn.execute(
        f"SELECT {sqlite_select} FROM {_sqlite_quote_ident(spec.table)} "
        f"ORDER BY {sqlite_order}"
    ).fetchall()

    pg_select = sql.SQL(", ").join(sql.Identifier(c) for c in col_names)
    pg_order = sql.SQL(", ").join(sql.Identifier(c) for c in spec.pk_columns)
    with pg_conn.cursor(row_factory=tuple_row) as cur:
        pg_rows = cur.execute(
            sql.SQL("SELECT {cols} FROM {schema}.{table} ORDER BY {order}").format(
                cols=pg_select,
                schema=sql.Identifier(schema),
                table=sql.Identifier(spec.table),
                order=pg_order,
            )
        ).fetchall()

    sqlite_map: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for row in sqlite_rows:
        sanitized = tuple(
            sanitize_value(val, pg_type) for val, pg_type in zip(row, col_types)
        )
        pk = tuple(sanitized[i] for i in pk_indices)
        sqlite_map[pk] = sanitized

    pg_map: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for row in pg_rows:
        pk = tuple(row[i] for i in pk_indices)
        pg_map[pk] = tuple(row)

    missing_in_pg = sorted(set(sqlite_map) - set(pg_map))
    extra_in_pg = sorted(set(pg_map) - set(sqlite_map))

    value_mismatches: list[dict[str, Any]] = []
    total_value_mismatches = 0
    for pk in sorted(set(sqlite_map) & set(pg_map)):
        s_row = sqlite_map[pk]
        p_row = pg_map[pk]
        for col_name, pg_type, s_val, p_val in zip(col_names, col_types, s_row, p_row):
            if pg_type in _FLOAT_PG_TYPES:
                matched = _float_close(s_val, p_val, rel_tol=1e-12, abs_tol=1e-12)
            else:
                matched = s_val == p_val
            if not matched:
                total_value_mismatches += 1
                if len(value_mismatches) < 20:
                    value_mismatches.append(
                        {
                            "pk": list(pk),
                            "column": col_name,
                            "sqlite": _preview(s_val),
                            "pg": _preview(p_val),
                        }
                    )

    ok = (
        len(missing_in_pg) == 0
        and len(extra_in_pg) == 0
        and total_value_mismatches == 0
    )
    return {
        "ok": ok,
        "schema": schema,
        "table": spec.table,
        "columns_checked": col_names,
        "rows_checked": len(sqlite_map),
        "pg_rows": len(pg_map),
        "missing_in_pg": [list(pk) for pk in missing_in_pg[:20]],
        "missing_in_pg_count": len(missing_in_pg),
        "extra_in_pg": [list(pk) for pk in extra_in_pg[:20]],
        "extra_in_pg_count": len(extra_in_pg),
        "value_mismatches": value_mismatches,
        "value_mismatch_count": total_value_mismatches,
    }


def verify_migration(
    source_dir: Path = DEFAULT_SOURCE_DIR,
    dsn: str | Path | None = None,
    *,
    tables: Sequence[str] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """只读执行三层强校验并返回结构化结果报告。"""
    resolved_dsn = resolve_database_url(dsn)
    selected_specs = resolve_selected_specs(tables)
    specs_by_db: dict[str, list[TableSpec]] = {}
    for spec in selected_specs:
        specs_by_db.setdefault(spec.db_filename, []).append(spec)

    row_counts: dict[str, dict[str, Any]] = {}
    kline_daily_yearly: dict[str, Any] | None = None
    state_tables: dict[str, dict[str, Any]] = {}
    failures: list[str] = []

    with ro_connection(resolved_dsn, dict_rows=False) as pg_conn:
        for db_filename in DB_FILENAMES:
            specs = specs_by_db.get(db_filename)
            if not specs:
                continue
            db_path = source_dir / db_filename
            if not db_path.is_file():
                for spec in specs:
                    row_counts[spec.table] = {
                        "status": "skipped_missing_db",
                        "source_db": db_filename,
                        "schema": resolve_schema(spec.namespace),
                        "sqlite_count": None,
                        "pg_count": None,
                        "ok": True,
                    }
                continue

            sconn = open_sqlite_readonly(db_path)
            try:
                sqlite_table_set = _sqlite_tables(sconn)
                for spec in specs:
                    schema = resolve_schema(spec.namespace)
                    if not _pg_table_exists(pg_conn, schema, spec.table):
                        row_counts[spec.table] = {
                            "status": "missing_pg_table",
                            "source_db": db_filename,
                            "schema": schema,
                            "sqlite_count": None,
                            "pg_count": None,
                            "ok": False,
                        }
                        failures.append(f"PG table missing: {schema}.{spec.table}")
                        continue

                    pg_count = _pg_row_count(pg_conn, schema, spec.table)
                    if spec.table not in sqlite_table_set:
                        ok = pg_count == 0
                        row_counts[spec.table] = {
                            "status": (
                                "skipped_missing_source_table" if ok else "mismatch"
                            ),
                            "source_db": db_filename,
                            "schema": schema,
                            "sqlite_count": 0,
                            "pg_count": pg_count,
                            "ok": ok,
                        }
                        if not ok:
                            failures.append(
                                f"Table {spec.table} missing in {db_filename} "
                                f"but PG {schema}.{spec.table} has {pg_count} rows"
                            )
                        continue

                    sqlite_count = int(
                        sconn.execute(
                            f"SELECT COUNT(*) FROM {_sqlite_quote_ident(spec.table)}"
                        ).fetchone()[0]
                    )
                    count_ok = sqlite_count == pg_count
                    row_counts[spec.table] = {
                        "status": "ok" if count_ok else "mismatch",
                        "source_db": db_filename,
                        "schema": schema,
                        "sqlite_count": sqlite_count,
                        "pg_count": pg_count,
                        "ok": count_ok,
                    }
                    if not count_ok:
                        failures.append(
                            f"Row count mismatch for {schema}.{spec.table}: "
                            f"sqlite={sqlite_count}, pg={pg_count}"
                        )

                    if spec.table == "kline_daily":
                        kline_daily_yearly = _verify_kline_daily_yearly(
                            sconn, pg_conn, schema, batch_size=batch_size
                        )
                        if not kline_daily_yearly["ok"]:
                            failures.append(
                                f"kline_daily yearly aggregate mismatch: "
                                f"{len(kline_daily_yearly['mismatches'])} year(s) differ"
                            )

                    if spec.is_state_table:
                        st_result = _verify_state_table(sconn, pg_conn, schema, spec)
                        state_tables[spec.table] = st_result
                        if not st_result["ok"]:
                            failures.append(
                                f"State table mismatch for {schema}.{spec.table}: "
                                f"missing={st_result['missing_in_pg_count']}, "
                                f"extra={st_result['extra_in_pg_count']}, "
                                f"value_diffs={st_result['value_mismatch_count']}"
                            )
            finally:
                sconn.close()

    return {
        "ok": len(failures) == 0,
        "row_counts": row_counts,
        "kline_daily_yearly": kline_daily_yearly,
        "state_tables": state_tables,
        "failures": failures,
    }


def migrate_sqlite_to_pg(
    source_dir: Path = DEFAULT_SOURCE_DIR,
    dsn: str | Path | None = None,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    truncate: bool = False,
    upsert: bool = False,
    verify: bool = False,
    verify_only: bool = False,
    tables: Sequence[str] | None = None,
) -> dict[str, Any]:
    """执行 SQLite → PostgreSQL 全量/子集迁移与（可选）自动化强校验。"""
    if batch_size <= 0:
        raise ValueError("--batch-size must be a positive integer")
    if truncate and upsert:
        raise ValueError("--truncate and --upsert are mutually exclusive")
    if verify_only and (truncate or upsert):
        raise ValueError("--verify-only cannot be combined with --truncate or --upsert")

    started = time.perf_counter()
    resolved_dsn = resolve_database_url(dsn)
    selected_specs = resolve_selected_specs(tables)

    mode = "verify-only" if verify_only else ("migrate+verify" if verify else "migrate")
    schemas = {ns: resolve_schema(ns) for ns in ("funnel", "market", "jobs", "alt")}

    report: dict[str, Any] = {
        "ok": True,
        "mode": mode,
        "source_dir": str(source_dir),
        "dsn": redact_dsn(resolved_dsn),
        "batch_size": batch_size,
        "truncate": truncate,
        "upsert": upsert,
        "selected_tables": [spec.table for spec in selected_specs],
        "schemas": schemas,
        "migrations": None,
        "databases": {},
        "tables": {},
        "total_rows_migrated": 0,
        "verification": None,
    }

    if verify_only:
        verification = verify_migration(
            source_dir, resolved_dsn, tables=tables, batch_size=batch_size
        )
        report["verification"] = verification
        report["ok"] = bool(verification["ok"])
        report["duration_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return report

    # 1. 确保目标库 4 Schema 32 表结构就绪
    report["migrations"] = migrate_all(resolved_dsn)

    # 2. 非空表保护（未传 --truncate 且未传 --upsert）
    if not truncate and not upsert:
        _check_non_empty_targets(resolved_dsn, source_dir, selected_specs)

    specs_by_db: dict[str, list[TableSpec]] = {}
    for spec in selected_specs:
        specs_by_db.setdefault(spec.db_filename, []).append(spec)

    # 3. 逐源库只读打开并流式导入
    total_rows = 0
    for db_filename in DB_FILENAMES:
        specs = specs_by_db.get(db_filename)
        if not specs:
            continue
        db_path = source_dir / db_filename
        if not db_path.is_file():
            logger.info("source db not found, skipping: %s", db_path)
            report["databases"][db_filename] = {
                "status": "skipped_missing_db",
                "path": str(db_path),
                "ignored_source_tables": [],
            }
            for spec in specs:
                report["tables"][spec.table] = {
                    "status": "skipped_missing_db",
                    "schema": resolve_schema(spec.namespace),
                    "table": spec.table,
                    "source_db": db_filename,
                    "rows_migrated": 0,
                }
            continue

        sconn = open_sqlite_readonly(db_path)
        try:
            sqlite_table_set = _sqlite_tables(sconn)
            known_for_db = {
                s.table for s in TABLE_SPECS if s.db_filename == db_filename
            }
            ignored_tables = sorted(
                t
                for t in sqlite_table_set
                if t not in known_for_db and not t.startswith("sqlite_")
            )
            report["databases"][db_filename] = {
                "status": "found",
                "path": str(db_path),
                "ignored_source_tables": ignored_tables,
            }

            for spec in specs:
                if spec.table not in sqlite_table_set:
                    schema = resolve_schema(spec.namespace)
                    if truncate:
                        with pg_connection(resolved_dsn) as pg_conn:
                            with pg_conn.cursor(row_factory=tuple_row) as cur:
                                cur.execute(
                                    sql.SQL("TRUNCATE TABLE {}.{}").format(
                                        sql.Identifier(schema),
                                        sql.Identifier(spec.table),
                                    )
                                )
                                if spec.identity_column is not None:
                                    _reset_identity_sequence(
                                        cur, schema, spec.table, spec.identity_column
                                    )
                    report["tables"][spec.table] = {
                        "status": "skipped_missing_table",
                        "schema": schema,
                        "table": spec.table,
                        "source_db": db_filename,
                        "rows_migrated": 0,
                    }
                    continue

                table_report = _migrate_single_table(
                    sconn,
                    resolved_dsn,
                    spec,
                    batch_size=batch_size,
                    truncate=truncate,
                    upsert=upsert,
                )
                report["tables"][spec.table] = table_report
                total_rows += int(table_report["rows_migrated"])
        finally:
            sconn.close()

    report["total_rows_migrated"] = total_rows

    # 4. 可选自动化强校验
    if verify:
        verification = verify_migration(
            source_dir, resolved_dsn, tables=tables, batch_size=batch_size
        )
        report["verification"] = verification
        report["ok"] = bool(verification["ok"])

    report["duration_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "High-speed lossless SQLite -> PostgreSQL migration and verification tool "
            "for Alpha's 4 databases (32 tables)."
        )
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=DEFAULT_SOURCE_DIR,
        help="Directory containing legacy SQLite .db files (default: data)",
    )
    parser.add_argument(
        "--dsn",
        type=str,
        default=None,
        help="Target PostgreSQL DSN (defaults to DATABASE_URL / resolve_database_url)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Rows fetched per streaming COPY batch (default: {DEFAULT_BATCH_SIZE})",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--truncate",
        action="store_true",
        help="TRUNCATE target tables before importing for idempotent full reload",
    )
    mode_group.add_argument(
        "--upsert",
        action="store_true",
        help="Stage batches into TEMP tables and upsert by primary key",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Run strong post-migration verification (row counts, yearly kline, state tables)",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Skip import and only run read-only verification against PostgreSQL",
    )
    parser.add_argument(
        "--tables",
        type=str,
        default=None,
        help="Optional comma-separated subset of table names to migrate/verify",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable progress logs on stderr",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stderr,
    )
    tables = [args.tables] if args.tables else None
    try:
        report = migrate_sqlite_to_pg(
            source_dir=args.source_dir,
            dsn=args.dsn,
            batch_size=args.batch_size,
            truncate=args.truncate,
            upsert=args.upsert,
            verify=args.verify,
            verify_only=args.verify_only,
            tables=tables,
        )
    except Exception as exc:
        error_report = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
        print(json.dumps(error_report, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
