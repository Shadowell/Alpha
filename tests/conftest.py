"""Pytest 全局路径与 PostgreSQL Schema 级测试隔离夹具。"""

from __future__ import annotations

import os
import re
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_DEFAULT_TEST_DATABASE_URL = "postgresql://127.0.0.1:5432/alpha_test"
_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _resolve_test_dsn() -> str:
    """解析测试用 PostgreSQL DSN：优先 ``TEST_DATABASE_URL``，其次 ``DATABASE_URL``。"""
    explicit = os.getenv("TEST_DATABASE_URL", "").strip()
    if explicit:
        return explicit
    env_dsn = os.getenv("DATABASE_URL", "").strip()
    if env_dsn.startswith(("postgresql://", "postgres://")):
        return env_dsn
    return _DEFAULT_TEST_DATABASE_URL


def ensure_isolated_schema(dsn: str, *, prefix: str = "test_") -> str:
    """在目标测试库上创建一个唯一临时 Schema 并返回其名称。"""
    import psycopg
    from psycopg import sql

    schema = f"{prefix}{uuid.uuid4().hex[:12]}"
    if not _IDENT_RE.fullmatch(schema):
        raise ValueError(f"Invalid isolated schema name: {schema!r}")
    conn = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
    try:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    finally:
        conn.close()
    return schema


def drop_isolated_schema(dsn: str, schema: str) -> None:
    """释放连接池并级联删除临时测试 Schema。"""
    import psycopg
    from psycopg import sql

    from app.services.pg_pool import close_all_pools

    if not _IDENT_RE.fullmatch(schema):
        raise ValueError(f"Invalid isolated schema name: {schema!r}")
    close_all_pools()
    conn = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
    try:
        conn.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
        )
    finally:
        conn.close()


@pytest.fixture()
def pg_schema(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """为单个测试函数分配独立的 PostgreSQL 隔离 Schema，并在结束时彻底清理。"""
    dsn = _resolve_test_dsn()
    schema = ensure_isolated_schema(dsn)
    monkeypatch.setenv("ALPHA_PG_SCHEMA", schema)
    monkeypatch.setenv("DATABASE_URL", dsn)
    try:
        yield schema
    finally:
        drop_isolated_schema(dsn, schema)


@pytest.fixture()
def pg_dsn(pg_schema: str) -> str:
    """返回已绑定临时隔离 Schema 的 PostgreSQL DSN。"""
    _ = pg_schema
    return _resolve_test_dsn()


@pytest.fixture(autouse=True)
def _auto_pg_isolation(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """仅在 ``ALPHA_PG_AUTO_ISOLATE=1`` 时自动启用 PG Schema 隔离，不影响现有纯单测。"""
    if os.getenv("ALPHA_PG_AUTO_ISOLATE", "").strip() != "1":
        yield
        return
    if "pg_dsn" in request.fixturenames or "pg_schema" in request.fixturenames:
        yield
        return
    dsn = _resolve_test_dsn()
    schema = ensure_isolated_schema(dsn)
    monkeypatch.setenv("ALPHA_PG_SCHEMA", schema)
    monkeypatch.setenv("DATABASE_URL", dsn)
    try:
        yield
    finally:
        drop_isolated_schema(dsn, schema)
