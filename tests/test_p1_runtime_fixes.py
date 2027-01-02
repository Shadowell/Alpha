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
from app.routers import agent, jobs, kline
from app.services import hermes_runtime
from app.services.hermes_memory import HermesMemory
from app.services.hermes_runtime import (
    HermesRuntime,
    _is_trading_day_cn,
    hermes_scheduler_loop,
    monitor_loop,
)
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


# ── 1. monitor_loop: 兼容历史 naive created_at + 非交易日跳过 ──


def test_monitor_loop_handles_naive_created_at_without_retriggering(
    monkeypatch, pg_dsn: str
):
    """历史 naive created_at 距今未满 interval 时，不应因 TypeError 被吞而狂刷 LLM。"""
    memory = HermesMemory(dsn=pg_dsn)
    memory.save_monitor_config(interval_minutes=10, enabled=True)
    # 写入历史 naive 时间戳（空格分隔，模拟早期迁移入库的历史格式，距当前 10:05 仅 3 分钟）
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            """
            INSERT INTO agent_monitor_messages (content, trigger, created_at)
            VALUES (%s, %s, %s)
            """,
            ("legacy msg", "scheduled", "2026-10-22 10:02:00"),
        )

    tick_calls: list[str] = []

    class _DummyRuntime:
        def __init__(self) -> None:
            self.memory = memory
            self.provider = _FakeProvider(["2026-10-22"])

        async def run_monitor_tick(self, trigger: str = "scheduled") -> dict:
            tick_calls.append(trigger)
            return {"success": True, "message_id": 2, "content": "ok"}

    now = datetime(2026, 10, 22, 10, 5, 0, tzinfo=APP_TZ)  # 周四盘中
    monkeypatch.setattr(hermes_runtime, "now_cn", lambda: now)
    monkeypatch.setattr(hermes_runtime.asyncio, "sleep", _make_sleep_stopper(2))

    with pytest.raises(_StopLoop):
        asyncio.run(monitor_loop(_DummyRuntime()))

    assert tick_calls == []


def test_monitor_loop_skips_weekend_and_holiday(monkeypatch, pg_dsn: str):
    """周末与法定节假日盘中时间均不得触发 monitor_loop。"""
    memory = HermesMemory(dsn=pg_dsn)
    memory.save_monitor_config(interval_minutes=10, enabled=True)
    tick_calls: list[str] = []

    class _DummyRuntime:
        def __init__(self, provider) -> None:
            self.memory = memory
            self.provider = provider

        async def run_monitor_tick(self, trigger: str = "scheduled") -> dict:
            tick_calls.append(trigger)
            return {"success": True, "message_id": 1, "content": "ok"}

    # 周六盘中时段
    saturday = datetime(2026, 10, 24, 10, 15, 0, tzinfo=APP_TZ)
    monkeypatch.setattr(hermes_runtime, "now_cn", lambda: saturday)
    monkeypatch.setattr(hermes_runtime.asyncio, "sleep", _make_sleep_stopper(2))
    with pytest.raises(_StopLoop):
        asyncio.run(monitor_loop(_DummyRuntime(_FakeProvider([]))))
    assert tick_calls == []

    # 周四但为法定节假日（交易日历覆盖到 2026-10-08 且不含 2026-10-01）
    holiday = datetime(2026, 10, 1, 10, 15, 0, tzinfo=APP_TZ)
    monkeypatch.setattr(hermes_runtime, "now_cn", lambda: holiday)
    monkeypatch.setattr(hermes_runtime.asyncio, "sleep", _make_sleep_stopper(2))
    with pytest.raises(_StopLoop):
        asyncio.run(
            monitor_loop(_DummyRuntime(_FakeProvider(["2026-09-30", "2026-10-08"])))
        )
    assert tick_calls == []


def test_hermes_scheduler_loop_skips_non_trading_day(monkeypatch, pg_dsn: str):
    """非交易日 15:35 与 21:05 均应跳过 daily_review 与 notice_review。"""
    memory = HermesMemory(dsn=pg_dsn)
    dispatched: list[str] = []

    class _DummyRuntime:
        def __init__(self) -> None:
            self.memory = memory
            self.provider = _FakeProvider(["2026-09-30", "2026-10-08"])

        async def run_task(self, task_type: str, trigger: str = "manual", params=None):
            dispatched.append(task_type)
            return {"success": True}

    for dt_val in (
        datetime(2026, 10, 1, 15, 35, 0, tzinfo=APP_TZ),  # 节假日 15:35
        datetime(2026, 10, 1, 21, 5, 0, tzinfo=APP_TZ),  # 节假日 21:05
        datetime(2026, 10, 24, 15, 35, 0, tzinfo=APP_TZ),  # 周六 15:35
    ):
        monkeypatch.setattr(hermes_runtime, "now_cn", lambda v=dt_val: v)
        monkeypatch.setattr(hermes_runtime.asyncio, "sleep", _make_sleep_stopper(2))
        with pytest.raises(_StopLoop):
            asyncio.run(hermes_scheduler_loop(_DummyRuntime()))

    assert dispatched == []


def test_is_trading_day_cn_fallback_on_provider_error():
    weekday = datetime(2026, 10, 22, 10, 0, tzinfo=APP_TZ)  # 周四
    weekend = datetime(2026, 10, 24, 10, 0, tzinfo=APP_TZ)  # 周六
    broken = _FakeProvider(fail=True)

    assert asyncio.run(_is_trading_day_cn(broken, now=weekday)) is True
    assert asyncio.run(_is_trading_day_cn(broken, now=weekend)) is False


# ── 2. HermesRuntime 并发 _running 计数、动态 URL 与 CLI 超时回收 ──


def test_hermes_runtime_concurrent_running_counter(pg_dsn: str):
    """两个并发任务中先结束一个时，_running 必须保持 True 直到全部完成。"""
    memory = HermesMemory(dsn=pg_dsn)
    runtime = HermesRuntime(
        memory=memory,
        funnel_service=SimpleNamespace(),
        notice_service=SimpleNamespace(),
        kline_cache_service=SimpleNamespace(),
    )

    async def _scenario() -> None:
        both_entered = asyncio.Event()
        release_first = asyncio.Event()
        release_second = asyncio.Event()
        entered = 0

        async def _fake_dispatch(task_type, task_id, tool_calls, params):
            nonlocal entered
            entered += 1
            if entered == 2:
                both_entered.set()
            if task_type == "daily_review":
                await release_first.wait()
            else:
                await release_second.wait()
            return {"summary": {"task": task_type}, "observations": {}}

        runtime._dispatch = _fake_dispatch  # type: ignore[method-assign]

        assert runtime._running is False
        assert runtime._active_tasks == 0

        t1 = asyncio.create_task(runtime.run_task("daily_review"))
        t2 = asyncio.create_task(runtime.run_task("notice_review"))
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)

        assert runtime._active_tasks == 2
        assert runtime._running is True

        release_first.set()
        r1 = await t1
        assert r1["success"] is True
        assert runtime._active_tasks == 1
        assert runtime._running is True

        release_second.set()
        r2 = await t2
        assert r2["success"] is True
        assert runtime._active_tasks == 0
        assert runtime._running is False

    asyncio.run(_scenario())


def test_hermes_agent_base_reads_env_dynamically(monkeypatch, pg_dsn: str):
    memory = HermesMemory(dsn=pg_dsn)
    runtime = HermesRuntime(memory, None, None, None)

    monkeypatch.delenv("HERMES_AGENT_URL", raising=False)
    assert runtime._HERMES_AGENT_BASE == "http://127.0.0.1:8642/v1"

    monkeypatch.setenv("HERMES_AGENT_URL", "http://10.0.0.9:9999/v1")
    assert runtime._HERMES_AGENT_BASE == "http://10.0.0.9:9999/v1"


def test_call_hermes_cli_waits_after_kill_on_timeout(monkeypatch, pg_dsn: str):
    memory = HermesMemory(dsn=pg_dsn)
    runtime = HermesRuntime(memory, None, None, None)

    events: list[str] = []

    class _FakeProc:
        returncode = -9

        async def communicate(self):
            raise asyncio.TimeoutError()

        def kill(self) -> None:
            events.append("kill")

        async def wait(self) -> int:
            events.append("wait")
            return -9

    async def _fake_exec(*args, **kwargs):
        return _FakeProc()

    monkeypatch.setattr(hermes_runtime.asyncio, "create_subprocess_exec", _fake_exec)
    result = asyncio.run(runtime._call_hermes_cli("sys", "user"))

    assert result is None
    assert events == ["kill", "wait"]


# ── 3. kline_cache_service.is_trading_session_now ──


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


def test_predict_funnel_scheduler_loop_skips_non_trading_day(
    monkeypatch, tmp_path: Path, pg_dsn: str
):
    """predict_funnel_scheduler_loop 在法定节假日与周末 16:20 不应触发预测扫描。"""
    import app.container as container_mod

    run_calls: list[str] = []

    class _FakePredictService:
        def get_config(self) -> dict:
            return {"auto_after_close": True}

        def get_snapshot(self) -> dict:
            return {"trade_date": "2026-09-30", "entries": []}

        async def run(self, trigger: str = "auto") -> dict:
            run_calls.append(trigger)
            return {"ok": True}

    container = build_container(tmp_path, database_url=pg_dsn)
    container.provider = _FakeProvider(["2026-09-30", "2026-10-08"])  # type: ignore[assignment]
    container.predict_funnel_service = _FakePredictService()  # type: ignore[assignment]

    holiday_1620 = datetime(2026, 10, 1, 16, 20, tzinfo=APP_TZ)
    monkeypatch.setattr(container_mod, "now_cn", lambda: holiday_1620)
    monkeypatch.setattr(container_mod.asyncio, "sleep", _make_sleep_stopper(2))

    with pytest.raises(_StopLoop):
        asyncio.run(container.predict_funnel_scheduler_loop())

    assert run_calls == []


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
    assert container.hermes_memory.dsn == pg_dsn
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


# ── 5. agent 路由透传 request_id ──


def test_agent_run_propagates_request_id(pg_dsn: str):
    store = JobStore(dsn=pg_dsn)
    manager = JobManager(store)

    class _OkRuntime:
        async def run_task(self, task_type, trigger="manual", params=None):
            return {"success": True, "task_id": 1, "summary": {"task": task_type}}

    app = FastAPI()

    @app.middleware("http")
    async def _bind_req_id(request, call_next):
        rid = request.headers.get("X-Request-ID") or "req-fallback"
        token = set_request_id(rid)
        try:
            return await call_next(request)
        finally:
            reset_request_id(token)

    app.include_router(agent.router, prefix="/api")
    app.include_router(jobs.router, prefix="/api")
    app.state.container = SimpleNamespace(
        job_manager=manager,
        job_store=store,
        hermes_runtime=_OkRuntime(),
    )

    with TestClient(app) as client:
        resp = client.post(
            "/api/agent/run",
            json={"task_type": "daily_review"},
            headers={"X-Request-ID": "trace-agent-999"},
        )
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]
        job_record = store.get(job_id)
        assert job_record is not None
        assert job_record["request_id"] == "trace-agent-999"


# ── 6. 禁止 date.today() 回潮 ──


def test_no_date_today_in_market_and_data_clients():
    for rel in (
        "app/routers/market.py",
        "app/services/market_data_client.py",
        "app/services/tushare_market_data_client.py",
    ):
        content = (ROOT / rel).read_text(encoding="utf-8")
        assert "date.today()" not in content, f"{rel} 仍残留 date.today()"
