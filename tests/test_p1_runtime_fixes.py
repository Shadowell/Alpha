"""P1 运行时、调度、PostgreSQL 热备、request_id 透传与时区口径回归测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import APP_TZ
from app.container import build_container
from app.logging_config import reset_request_id, set_request_id
from app.routers import daban, jobs, kline
from app.services.job_store import JobStore
from app.services.jobs import JobManager
from app.services.kline_cache_service import KlineCacheService
from app.services.kline_store import KlineSQLiteStore
from app.services.pg_migrations import migrate_all
from app.services.pg_pool import get_pool, pg_connection

ROOT = Path(__file__).resolve().parents[1]


class _StopLoop(BaseException):
    """用于测试 while True 后台循环单轮后立即退出。"""


def _make_sleep_stopper(max_sleeps: int = 2):
    calls = 0

    async def _fake_sleep(_seconds: float) -> None:
        nonlocal calls
        calls += 1
        if calls >= max_sleeps:
            raise _StopLoop()

    return _fake_sleep


class _FakeProvider:
    def __init__(self, trade_days: list[str] | None = None, *, fail: bool = False):
        self._trade_days = trade_days
        self._fail = fail

    async def get_trade_days(self, min_days: int = 0) -> pd.DataFrame:
        if self._fail:
            raise RuntimeError("calendar unavailable")
        return pd.DataFrame({"trade_date": list(self._trade_days or [])})


# ── 1. kline_cache_service.is_trading_session_now ──


def test_kline_is_trading_session_now_respects_holiday_and_fallback(pg_dsn: str):
    store = KlineSQLiteStore(dsn=pg_dsn)
    holiday_provider = _FakeProvider(["2026-09-30", "2026-10-08"])
    svc = KlineCacheService(provider=holiday_provider, store=store)  # type: ignore[arg-type]

    # 2026-10-01 是周四但法定节假日，应返回 False
    holiday_open = datetime(2026, 10, 1, 10, 0, tzinfo=APP_TZ)
    assert asyncio.run(svc.is_trading_session_now(now=holiday_open)) is False

    # 正常交易日盘中返回 True
    normal_open = datetime(2026, 10, 8, 10, 0, tzinfo=APP_TZ)
    assert asyncio.run(svc.is_trading_session_now(now=normal_open)) is True

    # provider 异常时退化为本地工作日+时段判断
    broken_svc = KlineCacheService(provider=_FakeProvider(fail=True), store=store)  # type: ignore[arg-type]
    assert asyncio.run(broken_svc.is_trading_session_now(now=normal_open)) is True


def test_minute_sync_loop_uses_async_trading_session_and_no_print(monkeypatch):
    """minute_sync_loop 在非交易时段/节假日不触发同步，且不再包含裸 print。"""
    sync_calls: list[list[str]] = []

    class _FakeKlineSvc:
        _syncing = False

        async def is_trading_session_now(self) -> bool:
            return False

        async def sync_buy_pool_minutes(self, symbols: list[str]) -> dict:
            sync_calls.append(symbols)
            return {"row_count": 1, "trade_date": "2026-10-01"}

    class _FakeFunnel:
        async def get_pool_symbols(self, pool: str) -> list[str]:
            return ["600519"]

    monkeypatch.setattr(kline.asyncio, "sleep", _make_sleep_stopper(2))
    with pytest.raises(_StopLoop):
        asyncio.run(kline.minute_sync_loop(_FakeKlineSvc(), _FakeFunnel()))  # type: ignore[arg-type]
    assert sync_calls == []

    # 确认 minute_sync_loop 函数体不再有 print(
    import inspect

    src = inspect.getsource(kline.minute_sync_loop)
    assert "print(" not in src


# ── 4. PostgreSQL pg_dump 热备与容器全栈 PG 注入 ──


def test_backup_postgres_creates_dump_and_compat_wrapper(
    tmp_path: Path, pg_dsn: str
):
    migrate_all(pg_dsn)
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            """
            INSERT INTO kv_store (key, value_json, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            ("backup_probe", '{"ok": true}', "2026-10-22T20:00:00+08:00"),
        )

    backup_dir = tmp_path / "backups"
    backed_up = kline._backup_postgres(dsn=pg_dsn, backup_dir=backup_dir, keep=3)
    assert len(backed_up) == 1
    dump_file = Path(backed_up[0])
    assert dump_file.parent == backup_dir.resolve()
    assert dump_file.suffix == ".dump"
    assert dump_file.stat().st_size > 0

    compat_backed_up = kline._backup_all_sqlite(
        [tmp_path / "market_kline.db"], dsn=pg_dsn
    )
    assert len(compat_backed_up) == 1
    assert Path(compat_backed_up[0]).stat().st_size > 0


def test_container_wires_postgresql_dsn_and_closes_pools_on_shutdown(
    tmp_path: Path, pg_dsn: str
):
    container = build_container(tmp_path, database_url=pg_dsn)
    assert container.database_url == pg_dsn
    assert container.kline_store.dsn == pg_dsn
    assert container.funnel_service.state_store.dsn == pg_dsn
    assert container.paper_trading.dsn == pg_dsn
    assert container.job_store.dsn == pg_dsn
    assert container.alt_sentiment_store is not None
    assert container.alt_sentiment_store.dsn == pg_dsn
    assert container.tradingagents_adapter.runtime_root == (
        tmp_path.resolve() / "tradingagents_runtime"
    )

    pool = get_pool(pg_dsn)
    assert not pool.closed
    asyncio.run(container.shutdown(SimpleNamespace()))
    assert pool.closed


# ── 5. daban 路由透传 request_id ──


def test_daban_backtest_propagates_request_id(pg_dsn: str):
    migrate_all(pg_dsn)
    store = JobStore(dsn=pg_dsn)
    manager = JobManager(store)

    app = FastAPI()

    @app.middleware("http")
    async def _bind_req_id(request, call_next):
        rid = request.headers.get("X-Request-ID") or "req-fallback"
        token = set_request_id(rid)
        try:
            return await call_next(request)
        finally:
            reset_request_id(token)

    app.include_router(daban.router, prefix="/api")
    app.include_router(jobs.router, prefix="/api")
    app.state.container = SimpleNamespace(
        database_url=pg_dsn,
        job_manager=manager,
        job_store=store,
    )

    with TestClient(app) as client:
        resp = client.post(
            "/api/daban/backtest?async_mode=true",
            json={"signals": [], "mode": "strict", "initial_cash": 500000},
            headers={"X-Request-ID": "trace-daban-999"},
        )
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]
        job_record = store.get(job_id)
        assert job_record is not None
        assert job_record["request_id"] == "trace-daban-999"


# ── 6. 禁止 date.today() 回潮 ──


def test_no_date_today_in_market_and_data_clients():
    for rel in (
        "app/routers/market.py",
        "app/services/market_data_client.py",
        "app/services/tushare_market_data_client.py",
    ):
        content = (ROOT / rel).read_text(encoding="utf-8")
        assert "date.today()" not in content, f"{rel} 仍残留 date.today()"
