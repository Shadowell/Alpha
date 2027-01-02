"""PostgreSQL 连接池、Schema 路由与健康探活底座。

职责：
* 统一解析 ``DATABASE_URL``（并兼容旧代码传入的 ``Path`` / ``.db`` 路径回退）；
* 统一管理 4 个业务 Schema（``funnel`` / ``market`` / ``jobs`` / ``alt``）与测试隔离 Schema
  （通过 ``ALPHA_PG_SCHEMA`` 环境变量将所有业务与元数据表隔离到单测专属 Schema）；
* 按 ``(resolved_dsn, search_path)`` 维护线程安全的进程内 ``psycopg_pool.ConnectionPool``；
* 提供事务读写上下文 ``pg_connection()``、防污染独立只读上下文 ``ro_connection()``，
  以及脱敏探活函数 ``check_pg_readable()`` / ``redact_dsn()``。
"""

from __future__ import annotations

import atexit
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg import sql
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import ConnectionPool

DEFAULT_DATABASE_URL = "postgresql://alpha:alpha@127.0.0.1:5432/alpha"

NAMESPACE_SCHEMAS: dict[str, str] = {
    "funnel": "funnel",
    "market": "market",
    "jobs": "jobs",
    "alt": "alt",
    "meta": "public",
}

_DEFAULT_SEARCH_PATH = "market,funnel,jobs,alt,public"
_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_CONNINFO_PASSWORD_RE = re.compile(r"(?i)(\bpassword\s*=\s*)(?:'(?:\\.|[^'])*'|\S+)")

_POOL_LOCK = threading.Lock()
_POOLS: dict[tuple[str, str], ConnectionPool] = {}


def _validate_identifier(value: str, *, label: str = "identifier") -> str:
    if not _IDENT_RE.fullmatch(value):
        raise ValueError(f"Invalid PostgreSQL {label}: {value!r}")
    return value


def _search_path_override() -> str | None:
    raw = os.getenv("ALPHA_PG_SCHEMA", "").strip()
    if not raw:
        return None
    return _validate_identifier(raw, label="ALPHA_PG_SCHEMA")


def resolve_schema(namespace: str) -> str:
    """解析业务命名空间对应的 PostgreSQL Schema 名。

    当环境变量 ``ALPHA_PG_SCHEMA`` 非空时（测试隔离模式），返回经标识符校验的隔离
    Schema；否则返回 :data:`NAMESPACE_SCHEMAS` 中登记的固定业务 Schema。
    """
    if namespace not in NAMESPACE_SCHEMAS:
        raise KeyError(f"Unknown PostgreSQL namespace: {namespace!r}")
    override = _search_path_override()
    if override is not None:
        return override
    return NAMESPACE_SCHEMAS[namespace]


def active_search_path() -> str:
    """返回当前生效的 ``search_path`` 逗号分隔列表。"""
    override = _search_path_override()
    if override is not None:
        return f"{override},public"
    return _DEFAULT_SEARCH_PATH


def _set_search_path_sql(search_path: str) -> sql.Composed:
    parts = [
        _validate_identifier(part.strip(), label="schema")
        for part in search_path.split(",")
        if part.strip()
    ]
    if not parts:
        raise ValueError("search_path must contain at least one schema")
    return sql.SQL("SET search_path TO {}").format(
        sql.SQL(", ").join(sql.Identifier(part) for part in parts)
    )


def resolve_database_url(dsn: str | Path | None = None) -> str:
    """解析有效的 PostgreSQL DSN。

    若显式传入以 ``postgresql://`` 或 ``postgres://`` 开头的字符串，则直接返回；
    否则回退到环境变量 ``DATABASE_URL``，再回落到 :data:`DEFAULT_DATABASE_URL`。
    传入历史 ``Path`` 或 ``.db`` 路径字符串时同样安全回退，不抛异常。
    """
    if isinstance(dsn, str):
        candidate = dsn.strip()
        if candidate.startswith(("postgresql://", "postgres://")):
            return candidate
    env_url = os.getenv("DATABASE_URL", "").strip()
    if env_url:
        return env_url
    return DEFAULT_DATABASE_URL


def redact_dsn(dsn: str) -> str:
    """隐藏 DSN 中的密码信息，安全用于日志与健康检查输出。"""
    text = str(dsn or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    if parsed.scheme in ("postgresql", "postgres") and parsed.netloc:
        netloc = parsed.netloc
        if parsed.password is not None:
            user = parsed.username or ""
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port = f":{parsed.port}" if parsed.port is not None else ""
            netloc = f"{user}:***@{host}{port}"
        query = parsed.query
        if query:
            pairs = parse_qsl(query, keep_blank_values=True)
            if any(k.lower() == "password" for k, _ in pairs):
                redacted_pairs = [
                    (k, "***" if k.lower() == "password" else v) for k, v in pairs
                ]
                query = urlencode(redacted_pairs, safe="*")
        return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))
    return _CONNINFO_PASSWORD_RE.sub(r"\1***", text)


def _parse_pool_size(env_name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, value)


def _build_configure_callback(
    search_path: str,
) -> Callable[[psycopg.Connection[Any]], None]:
    stmt = _set_search_path_sql(search_path)

    def _configure(conn: psycopg.Connection[Any]) -> None:
        with conn.cursor() as cur:
            cur.execute(stmt)
        if not conn.autocommit:
            conn.commit()

    return _configure


def get_pool(dsn: str | Path | None = None) -> ConnectionPool:
    """获取或创建按 ``(resolved_dsn, search_path)`` 缓存的线程安全连接池。"""
    resolved_dsn = resolve_database_url(dsn)
    search_path = active_search_path()
    key = (resolved_dsn, search_path)

    with _POOL_LOCK:
        existing = _POOLS.get(key)
        if existing is not None and not existing.closed:
            return existing

        min_size = _parse_pool_size("ALPHA_PG_MIN_SIZE", 1, minimum=1)
        max_size = max(
            min_size,
            _parse_pool_size("ALPHA_PG_MAX_SIZE", 20, minimum=1),
        )
        pool = ConnectionPool(
            conninfo=resolved_dsn,
            min_size=min_size,
            max_size=max_size,
            open=True,
            kwargs={
                "row_factory": dict_row,
                "connect_timeout": 5,
            },
            configure=_build_configure_callback(search_path),
        )
        _POOLS[key] = pool
        return pool


@contextmanager
def pg_connection(
    dsn: str | Path | None = None,
) -> Iterator[psycopg.Connection[Any]]:
    """从连接池借出事务连接；正常退出提交，异常回滚，结束归还池。"""
    pool = get_pool(dsn)
    with pool.connection() as conn:
        try:
            yield conn
            if not conn.autocommit:
                conn.commit()
        except BaseException:
            if not conn.autocommit and not conn.closed:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise


@contextmanager
def ro_connection(
    dsn: str | Path | None = None,
    *,
    dict_rows: bool = True,
    connect_timeout: int = 5,
) -> Iterator[psycopg.Connection[Any]]:
    """打开独立的只读短连接（``autocommit=True`` + ``READ ONLY`` + 正确 ``search_path``）。

    采用独立连接并在退出时关闭，既彻底隔离连接池不被只读会话状态污染，
    又避免只读查询单条缺表报错后落入 ``InFailedSqlTransaction``。
    """
    resolved_dsn = resolve_database_url(dsn)
    search_path = active_search_path()
    row_factory = dict_row if dict_rows else tuple_row
    conn = psycopg.connect(
        resolved_dsn,
        autocommit=True,
        connect_timeout=connect_timeout,
        row_factory=row_factory,
    )
    try:
        conn.execute(_set_search_path_sql(search_path))
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        yield conn
    finally:
        conn.close()


def close_pool(dsn: str | Path | None = None) -> None:
    """线程安全地关闭并移除指定 DSN 对应的连接池。"""
    resolved_dsn = resolve_database_url(dsn)
    to_close: list[ConnectionPool] = []
    with _POOL_LOCK:
        matched_keys = [key for key in _POOLS if key[0] == resolved_dsn]
        for key in matched_keys:
            to_close.append(_POOLS.pop(key))
    for pool in to_close:
        try:
            pool.close()
        except Exception:
            pass


def close_all_pools() -> None:
    """线程安全地关闭并清空进程内全部连接池。"""
    with _POOL_LOCK:
        to_close = list(_POOLS.values())
        _POOLS.clear()
    for pool in to_close:
        try:
            pool.close()
        except Exception:
            pass


def check_pg_readable(
    dsn: str | Path | None = None,
    timeout_seconds: float = 2.0,
) -> dict[str, Any]:
    """轻量探活 PostgreSQL 可读性，返回脱敏 DSN、状态、耗时与错误信息。"""
    resolved_dsn = resolve_database_url(dsn)
    redacted = redact_dsn(resolved_dsn)
    started = time.perf_counter()
    error = ""
    connect_timeout = max(1, int(math.ceil(timeout_seconds)))
    statement_timeout_ms = max(100, int(timeout_seconds * 1000))
    try:
        conn = psycopg.connect(
            resolved_dsn,
            autocommit=True,
            connect_timeout=connect_timeout,
        )
        try:
            conn.execute(
                sql.SQL("SET statement_timeout = {}").format(
                    sql.Literal(statement_timeout_ms)
                )
            )
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    return {
        "dsn": redacted,
        "ok": not error,
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "error": error,
    }


atexit.register(close_all_pools)
