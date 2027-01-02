"""PostgreSQL 只读数据查询与元数据工具（供策略层与分析服务共用）。

核心约定：
* 不依赖 SQLAlchemy，直接使用 ``psycopg3`` 游标与 ``pd.DataFrame`` 构造结果，
  彻底避免 pandas 3.x 的 SQLAlchemy UserWarning；
* ``table_exists`` 与 ``available_columns`` 基于 ``to_regclass`` / ``pg_attribute``，
  严格尊重当前连接的 ``search_path``（兼顾生产 4 Schema 与测试隔离 Schema）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg

from app.services.pg_pool import resolve_database_url, ro_connection

_TABLE_REF_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*(\.[a-zA-Z_][a-zA-Z0-9_]*)?$")


def resolve_dsn(db_or_dsn: str | Path | None = None) -> str:
    """将 DSN 或历史路径参数统一解析为 PostgreSQL DSN。"""
    return resolve_database_url(db_or_dsn)


def open_readonly(
    db_or_dsn: str | Path | None = None,
    *,
    dict_rows: bool = True,
) -> AbstractContextManager[psycopg.Connection[Any]]:
    """返回只读 PostgreSQL 连接上下文管理器。"""
    return ro_connection(db_or_dsn, dict_rows=dict_rows)


def _execute_frame(
    conn: psycopg.Connection[Any],
    sql: str,
    params: Sequence[Any] | Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    with conn.cursor() as cur:
        if params is None:
            cur.execute(sql)
        else:
            cur.execute(sql, params)
        desc = cur.description
        if not desc:
            return pd.DataFrame()
        columns = [col.name for col in desc]
        rows = cur.fetchall()
    if not rows:
        return pd.DataFrame(columns=columns)
    return pd.DataFrame(rows, columns=columns)


def query_frame(
    conn_or_dsn: psycopg.Connection[Any] | str | Path | None,
    sql: str,
    params: Sequence[Any] | Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    """执行只读查询并返回 ``pandas.DataFrame``（兼容 ``dict_row`` 与 ``tuple_row``）。"""
    if isinstance(conn_or_dsn, psycopg.Connection):
        return _execute_frame(conn_or_dsn, sql, params)
    with open_readonly(conn_or_dsn, dict_rows=False) as conn:
        return _execute_frame(conn, sql, params)


def _normalize_table_ref(table_name: str) -> str | None:
    cleaned = str(table_name or "").strip()
    if not cleaned or not _TABLE_REF_RE.fullmatch(cleaned):
        return None
    return cleaned


def table_exists(conn: psycopg.Connection[Any], table_name: str) -> bool:
    """在当前连接 ``search_path``（或显式 ``schema.table``）下检查表是否存在。"""
    ref = _normalize_table_ref(table_name)
    if ref is None:
        return False
    row = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (ref,)).fetchone()
    if row is None:
        return False
    if isinstance(row, Mapping):
        return bool(next(iter(row.values())))
    return bool(row[0])


def available_columns(conn: psycopg.Connection[Any], table_name: str) -> set[str]:
    """返回表的有效列名集合（基于 ``pg_attribute`` + ``to_regclass``，尊重 ``search_path``）。"""
    ref = _normalize_table_ref(table_name)
    if ref is None:
        return set()
    rows = conn.execute(
        """
        SELECT a.attname
        FROM pg_attribute a
        WHERE a.attrelid = to_regclass(%s)
          AND a.attnum > 0
          AND NOT a.attisdropped
        """,
        (ref,),
    ).fetchall()
    result: set[str] = set()
    for row in rows:
        if isinstance(row, Mapping):
            result.add(str(row["attname"]))
        else:
            result.add(str(row[0]))
    return result


__all__ = [
    "available_columns",
    "open_readonly",
    "query_frame",
    "resolve_dsn",
    "table_exists",
]
