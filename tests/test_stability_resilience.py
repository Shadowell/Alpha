"""Phase 2C 十倍稳定性加固：混沌注入、行锁防双平、历史归档与高并发压测套件。

覆盖：
1. LoopSupervisor 异常自动指数退避重启、心跳与 CancelledError 退出；
2. pg_pool 连接参数（statement_timeout / idle_in_transaction_session_timeout）、
   pool_stats()（脱敏 DSN）与慢事务日志/计数；
3. 模拟盘现金不足拦截、非 100 股整数倍拦截、T+1 当日卖出拦截、
   多线程并发 close_position 行锁防双平与并发 open_position 现金防超支；
4. 三池跨日自动归档、盘后冻结归档、get_funnel(trade_date=历史日) 还原与
   GET /api/funnel/history/dates；
5. GZipMiddleware 大响应压缩与首页 dist / legacy 路由回退；
6. first_limit_alpha / daban ?async_mode=true 返回 202、经 /api/jobs/{id} 收口、
   409 并发去重与同步异常脱敏；
7. 40 路并发压测 /api/health + /api/funnel + /api/paper/summary + /api/metrics 全 200 无死锁。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.main as main_mod
from app.routers import daban, first_limit_alpha, jobs, market, paper, system
from app.services import funnel_service as funnel_mod
from app.services.funnel_service import FunnelService
from app.services.job_store import JobStore
from app.services.jobs import JobManager
from app.services.observability import METRICS, LoopSupervisor
from app.services.paper_trading import PaperTradingService
from app.services.pg_migrations import migrate_all
from app.services.pg_pool import (
    close_all_pools,
    pg_connection,
    pool_stats,
    redact_dsn,
)
from app.services.time_utils import now_cn

CN = ZoneInfo("Asia/Shanghai")


# ─────────────────────── 1. LoopSupervisor 自愈测试 ───────────────────────


def test_loop_supervisor_restarts_with_exponential_backoff_and_heartbeats():
    supervisor = LoopSupervisor()
    timestamps: list[float] = []
    ready = asyncio.Event()

    async def _run_scenario() -> None:
        attempts = 0

        async def _flaky_loop() -> None:
            nonlocal attempts
            attempts += 1
            timestamps.append(time.monotonic())
            supervisor.heartbeat("chaos_loop")
            if attempts <= 2:
                raise RuntimeError(f"injected crash #{attempts}")
            ready.set()
            await asyncio.sleep(10)

        task = supervisor.spawn(
            "chaos_loop",
            _flaky_loop,
            base_backoff=0.03,
            max_backoff=0.2,
            task_name="chaos-loop",
        )
        await asyncio.wait_for(ready.wait(), timeout=3.0)
        snap = supervisor.snapshot()
        assert "chaos_loop" in snap
        info = snap["chaos_loop"]
        assert info["state"] == "running"
        assert info["restart_count"] == 2
        assert "injected crash #2" in info["last_error"]
        assert info["last_heartbeat_at"] != ""

        # 验证退避时间递增（第 2 次退避 >= 第 1 次）
        assert len(timestamps) == 3
        gap1 = timestamps[1] - timestamps[0]
        gap2 = timestamps[2] - timestamps[1]
        assert gap1 >= 0.025
        assert gap2 >= 0.05

        counters = METRICS.snapshot()["counters"]
        assert counters.get("degraded.loop_restart.chaos_loop", 0) >= 2

        # 取消循环应干净退出，不再重启
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert supervisor.snapshot()["chaos_loop"]["state"] == "cancelled"

    asyncio.run(_run_scenario())


# ─────────────────────── 2. PG 连接池与慢查询监控 ───────────────────────


def test_pg_pool_timeouts_stats_and_slow_tx_logging(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    close_all_pools()
    monkeypatch.setenv("ALPHA_PG_STATEMENT_TIMEOUT_MS", "12345")
    monkeypatch.setenv("ALPHA_PG_IDLE_IN_TX_TIMEOUT_MS", "45000")
    monkeypatch.setenv("ALPHA_PG_SLOW_QUERY_MS", "10")

    before_stats = pool_stats()
    before_slow = int(before_stats["slow_query_count"])

    with caplog.at_level(logging.WARNING, logger="pg_pool"):
        with pg_connection(pg_dsn) as conn:
            st = conn.execute("SHOW statement_timeout").fetchone()
            idle = conn.execute("SHOW idle_in_transaction_session_timeout").fetchone()
            assert st is not None and st["statement_timeout"] == "12345ms"
            assert idle is not None and idle["idle_in_transaction_session_timeout"] == "45s"
            conn.execute("SELECT pg_sleep(0.025)").fetchone()

    stats = pool_stats()
    assert stats["pool_count"] >= 1
    assert stats["pool_size"] >= 1
    assert stats["pool_available"] >= 1
    assert stats["requests_waiting"] == 0
    assert stats["connections_num"] >= 1
    assert stats["slow_query_count"] == before_slow + 1
    assert stats["max_tx_ms"] >= 20.0
    assert stats["last_slow_tx_ms"] >= 20.0
    assert stats["last_slow_tx_at"] != ""
    assert any(p["dsn"] == redact_dsn(pg_dsn) for p in stats["pools"])
    assert any("slow pg transaction detected" in rec.message for rec in caplog.records)


# ─────────────────────── 3. 模拟盘风控与行锁防双平 ───────────────────────


def test_paper_trading_rules_cash_lot_t1_and_concurrent_close(pg_dsn: str):
    svc = PaperTradingService(dsn=pg_dsn)
    svc.update_settings(
        commission_rate=0.00025,
        min_commission=5.0,
        stamp_tax_rate=0.0005,
        slippage_rate=0.0,
    )

    assert svc.get_available_cash() == pytest.approx(1_000_000.0)

    # 非 100 股整数倍拦截
    for bad_qty in (50, 150, 99):
        with pytest.raises(ValueError, match="100 股"):
            svc.open_position(
                "600519", "贵州茅台", 10.0, qty=bad_qty, enforce_rules=True
            )

    # 资金不足拦截（200,000 股 * 10 元 = 200 万 > 100 万可用资金）
    with pytest.raises(ValueError, match="可用资金不足"):
        svc.open_position(
            "600519", "贵州茅台", 10.0, qty=200_000, enforce_rules=True
        )

    # 合法开仓 10,000 股 * 10 元 = 100,000 元 + 25 元佣金
    pos = svc.open_position(
        "600519", "贵州茅台", 10.0, qty=10_000, enforce_rules=True
    )
    assert svc.get_available_cash() == pytest.approx(1_000_000.0 - 100_000.0 - 25.0)
    summary = svc.get_summary()
    assert summary["available_cash"] == pytest.approx(svc.get_available_cash())
    assert summary["cash_utilization_pct"] == pytest.approx(10.0, abs=0.2)

    # T+1 当日买入当日卖出拦截
    with pytest.raises(ValueError, match="T\\+1"):
        svc.close_position(pos["id"], 11.0, enforce_t1=True)

    # 模拟昨日开仓 → 次日允许卖出
    yesterday_iso = (now_cn() - timedelta(days=1)).isoformat(timespec="seconds")
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            "UPDATE paper_positions SET opened_at = %s WHERE id = %s",
            (yesterday_iso, pos["id"]),
        )

    # 12 线程并发同时平仓同一持仓 → SELECT ... FOR UPDATE 保证仅成功 1 次
    n_threads = 12
    barrier = threading.Barrier(n_threads)

    def _close_worker() -> dict | None:
        barrier.wait(timeout=5.0)
        return svc.close_position(pos["id"], 11.0, enforce_t1=True)

    with ThreadPoolExecutor(max_workers=n_threads) as ex:
        results = list(ex.map(lambda _: _close_worker(), range(n_threads)))

    succeeded = [r for r in results if r is not None]
    assert len(succeeded) == 1
    assert len([r for r in results if r is None]) == n_threads - 1

    # 确认 paper_trades 中仅落库 1 条 sell 记录，且可用资金精确回流
    trades = svc.get_trades(limit=50)
    sell_trades = [t for t in trades if t["action"] == "sell" and t["position_id"] == pos["id"]]
    assert len(sell_trades) == 1
    assert svc.get_available_cash() > 1_000_000.0


def test_paper_trading_concurrent_open_prevents_cash_overspend(pg_dsn: str):
    svc = PaperTradingService(dsn=pg_dsn)
    svc.update_settings(
        commission_rate=0.0,
        min_commission=0.0,
        stamp_tax_rate=0.0,
        slippage_rate=0.0,
    )

    # 2 个线程各买 600,000 元，100 万现金只能放行 1 笔
    barrier = threading.Barrier(2)

    def _buy_worker(sym: str) -> str:
        barrier.wait(timeout=5.0)
        try:
            svc.open_position(sym, sym, 10.0, qty=60_000, enforce_rules=True)
            return "ok"
        except ValueError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as ex:
        outcomes = list(ex.map(_buy_worker, ["600001", "600002"]))

    assert sorted(outcomes) == ["ok", "rejected"]
    assert svc.get_available_cash() == pytest.approx(400_000.0)


# ─────────────────────── 4. 三池跨日与盘后归档回看 ───────────────────────


class _StubProvider:
    kline_store = None
    realtime_snapshot_cache = None
    realtime_snapshot_source = "stub"

    async def get_all_concepts(self, cache_seconds=30):
        return pd.DataFrame()

    async def get_concept_constituents(self, concept_name):
        return pd.DataFrame()

    async def get_hot_stocks(self, top_n=10, **kwargs):
        return pd.DataFrame(
            columns=["rank", "symbol", "name", "latest_price", "change_amount", "change_pct"]
        )

    async def get_realtime_snapshot(self, **kwargs):
        return pd.DataFrame()

    async def get_symbol_name_map(self, cache_ttl_seconds=3600):
        return {}

    async def get_trade_days(self, min_days=0):
        return pd.DataFrame({"trade_date": [now_cn().date().isoformat()]})


def test_funnel_cross_day_archive_freeze_and_history_dates_api(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
):
    svc = FunnelService(
        provider=_StubProvider(),
        persist_db_path=None,
        legacy_json_path=None,
        dsn=pg_dsn,
    )
    yesterday = (now_cn().date() - timedelta(days=1)).isoformat()
    svc.trade_date = yesterday
    svc.updated_at = f"{yesterday}T15:05:00+08:00"
    svc.hot_stocks_updated_at = svc.updated_at
    svc.entries = {
        "600000": {
            "symbol": "600000",
            "name": "浦发银行",
            "pool": "candidate",
            "score": 72.5,
            "prev_score": 70.0,
            "updated_at": svc.updated_at,
            "metrics": {"volume_ratio": 1.6, "pct_change": 3.2},
            "concept_tags": [],
            "reasons": [],
            "warnings": [],
            "trigger_log": [],
        },
        "000001": {
            "symbol": "000001",
            "name": "平安银行",
            "pool": "buy",
            "score": 91.0,
            "prev_score": 88.0,
            "updated_at": svc.updated_at,
            "metrics": {"volume_ratio": 2.4, "pct_change": 6.5},
            "concept_tags": [],
            "reasons": [],
            "warnings": [],
            "trigger_log": [],
        },
    }
    svc.hot_concepts = [
        {
            "name": "算力",
            "heat": 95.0,
            "change_pct": 4.2,
            "limit_up_count": 6,
            "up_count": 32,
            "down_count": 4,
            "leader": "平安银行",
            "selected_count": 1,
        }
    ]
    svc.hot_stocks = [
        {
            "rank": 1,
            "symbol": "000001",
            "name": "平安银行",
            "latest_price": 12.5,
            "change_pct": 6.5,
            "change_amount": 0.76,
            "cumulative_10d_pct": 14.0,
        }
    ]
    svc._save_state()

    # 跨日滚转：自动将昨日三池写入 funnel_state_history 再清空当日内存
    asyncio.run(svc.roll_to_current_trade_date())
    today = now_cn().date().isoformat()
    assert svc.trade_date == today
    assert svc.entries == {}

    # 查询昨日历史三池与热门面板均完整还原
    hist_funnel = asyncio.run(svc.get_funnel(yesterday))
    assert hist_funnel.trade_date == yesterday
    assert hist_funnel.stats == {"candidate": 1, "focus": 0, "buy": 1}
    assert hist_funnel.pools["buy"][0].symbol == "000001"
    assert hist_funnel.pools["candidate"][0].symbol == "600000"

    hist_concepts = asyncio.run(svc.get_hot_concepts(yesterday))
    assert len(hist_concepts.items) == 1
    assert hist_concepts.items[0].name == "算力"

    hist_stocks = asyncio.run(svc.get_hot_stocks(yesterday))
    assert len(hist_stocks.items) == 1
    assert hist_stocks.items[0].symbol == "000001"

    # 未归档日期保持返回空池
    missing = asyncio.run(svc.get_funnel("2019-01-02"))
    assert missing.stats == {"candidate": 0, "focus": 0, "buy": 0}

    # 盘后冻结时同步归档当日快照
    svc.entries = {
        "600519": {
            "symbol": "600519",
            "name": "贵州茅台",
            "pool": "focus",
            "score": 85.0,
            "prev_score": 82.0,
            "updated_at": now_cn().isoformat(),
            "metrics": {},
            "concept_tags": [],
            "reasons": [],
            "warnings": [],
            "trigger_log": [],
        }
    }
    svc.frozen = False
    after_close_dt = datetime(
        now_cn().year, now_cn().month, now_cn().day, 15, 30, tzinfo=CN
    )
    monkeypatch.setattr(funnel_mod, "now_cn", lambda: after_close_dt)
    monkeypatch.setattr(funnel_mod, "is_after_close", lambda _dt: True)
    asyncio.run(svc.tick())
    assert svc.frozen is True

    # 通过 REST API 获取已归档历史日期列表（倒序）
    app = FastAPI()
    app.include_router(market.router, prefix="/api")
    app.state.container = SimpleNamespace(funnel_service=svc, provider=_StubProvider())
    with TestClient(app) as client:
        resp = client.get("/api/funnel/history/dates")
        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] >= 2
        assert today in body["dates"]
        assert yesterday in body["dates"]
        assert body["dates"].index(today) < body["dates"].index(yesterday)


# ─────────────────────── 5. GZip 与 dist / legacy 路由 ───────────────────────


def test_gzip_middleware_and_dist_legacy_static_routes(
    tmp_path: Path, pg_dsn: str, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    with TestClient(main_mod.app) as client:
        resp = client.get(
            "/api/health",
            headers={
                "Accept-Encoding": "gzip",
                "X-Request-ID": "gzip-check-01",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("content-encoding") == "gzip"
        assert resp.headers.get("X-Request-ID") == "gzip-check-01"
        assert resp.json()["status"] in ("ok", "degraded")

        legacy_resp = client.get("/legacy")
        assert legacy_resp.status_code == 200
        assert "html" in legacy_resp.headers.get("content-type", "").lower()

        # 模拟 Phase 3 构建产物 dist/index.html 存在时 `/` 自动切换新首页、`/legacy` 保留旧版
        fake_dist = tmp_path / "dist_index.html"
        fake_dist.write_text("<!doctype html><html><body>ALPHA_V2_DIST</body></html>", encoding="utf-8")
        monkeypatch.setattr(main_mod, "DIST_INDEX", fake_dist)
        dist_resp = client.get("/")
        assert dist_resp.status_code == 200
        assert "ALPHA_V2_DIST" in dist_resp.text
        still_legacy = client.get("/legacy")
        assert still_legacy.status_code == 200
        assert "ALPHA_V2_DIST" not in still_legacy.text


# ─────────────────────── 6. 重耗时路由 async_mode 202 收口 ───────────────────────


def _wait_job(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200
        body = resp.json()
        if body["status"] in ("succeeded", "failed", "interrupted"):
            return body
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


def test_first_limit_alpha_and_daban_async_mode_202_and_409_dedupe(pg_dsn: str):
    migrate_all(pg_dsn)
    job_store = JobStore(dsn=pg_dsn)
    job_manager = JobManager(job_store)

    gate = threading.Event()
    secret_token = "fla-secret-internal-key-42"

    class _FakeFirstLimitService:
        def get_status(self) -> dict:
            return {"ok": True}

        async def build_dataset(self, **kwargs) -> dict:
            return {"ok": True, "sample_count": 12, "start_date": kwargs.get("start_date")}

        def build_features(self, **kwargs) -> dict:
            gate.wait(timeout=3.0)
            return {"ok": True, "feature_count": 48}

        def train_baseline(self, **kwargs) -> dict:
            return {"ok": True, "model": "baseline"}

        def train_sequence(self, **kwargs) -> dict:
            return {"ok": True, "model": "sequence"}

        def run_inference(self, **kwargs) -> dict:
            if kwargs.get("trade_date") == "explode":
                raise RuntimeError(f"boom {secret_token}")
            return {"ok": True, "count": 5}

        def backtest_latest(self, **kwargs) -> dict:
            return {"ok": True, "sharpe": 1.8}

    app = FastAPI()
    app.include_router(first_limit_alpha.router, prefix="/api")
    app.include_router(daban.router, prefix="/api")
    app.include_router(jobs.router, prefix="/api")
    app.state.container = SimpleNamespace(
        database_url=pg_dsn,
        kline_db_path=pg_dsn,
        job_manager=job_manager,
        job_store=job_store,
        first_limit_alpha_service=_FakeFirstLimitService(),
    )

    with TestClient(app) as client:
        # 1) first_limit_alpha async_mode=true -> 202 + /api/jobs/{id} 收口
        r_ds = client.post("/api/strategy/first-limit-alpha/dataset/build?async_mode=true&start_date=2026-01-01")
        assert r_ds.status_code == 202
        ds_job = _wait_job(client, r_ds.json()["job_id"])
        assert ds_job["status"] == "succeeded"
        assert ds_job["result"]["sample_count"] == 12

        # 2) 并发重复提交返回 409 并携带原 job_id
        r_f1 = client.post("/api/strategy/first-limit-alpha/features/build?async_mode=true")
        assert r_f1.status_code == 202
        r_f2 = client.post("/api/strategy/first-limit-alpha/features/build?async_mode=true")
        assert r_f2.status_code == 409
        assert r_f2.json()["job_id"] == r_f1.json()["job_id"]
        gate.set()
        assert _wait_job(client, r_f1.json()["job_id"])["status"] == "succeeded"

        # 3) 其余 first_limit_alpha 异步端点全部 202 收口
        for path in (
            "/api/strategy/first-limit-alpha/train/baseline?async_mode=true",
            "/api/strategy/first-limit-alpha/train/sequence?async_mode=true",
            "/api/strategy/first-limit-alpha/inference/run?async_mode=true",
            "/api/strategy/first-limit-alpha/backtest?async_mode=true",
        ):
            res = client.post(path)
            assert res.status_code == 202
            done = _wait_job(client, res.json()["job_id"])
            assert done["status"] == "succeeded"
            assert done["result"]["ok"] is True

        # 4) 同步异常脱敏（不泄露内部异常文本）
        r_err = client.post("/api/strategy/first-limit-alpha/inference/run?trade_date=explode")
        assert r_err.status_code == 500
        assert secret_token not in r_err.text
        assert r_err.json()["error_id"].startswith("err_")

        # 5) daban 3 个重计算端点 ?async_mode=true -> 202 收口
        r_bt = client.post(
            "/api/daban/backtest?async_mode=true",
            json={"signals": [], "mode": "strict", "initial_cash": 500000},
        )
        assert r_bt.status_code == 202
        bt_job = _wait_job(client, r_bt.json()["job_id"])
        assert bt_job["status"] == "succeeded"
        assert bt_job["result"]["engine"] == "limit_up_backtest/v1"

        r_lb = client.post(
            "/api/daban/labels/build?async_mode=true",
            json={"mode": "all_limit_up"},
        )
        assert r_lb.status_code == 202
        lb_job = _wait_job(client, r_lb.json()["job_id"])
        assert lb_job["status"] == "succeeded"
        assert "row_count" in lb_job["result"]

        r_val = client.post(
            "/api/daban/validation/run?async_mode=true",
            json={"scenario": "informative_sequence", "n_dates": 40},
        )
        assert r_val.status_code == 202
        val_job = _wait_job(client, r_val.json()["job_id"])
        assert val_job["status"] == "succeeded"
        assert "overall_decision" in val_job["result"]


# ─────────────────────── 7. 40 路并发高负载无死锁压测 ───────────────────────


def test_concurrent_40_requests_health_funnel_paper_no_deadlock(pg_dsn: str):
    migrate_all(pg_dsn)
    provider = _StubProvider()
    funnel_svc = FunnelService(
        provider=provider,
        persist_db_path=None,
        legacy_json_path=None,
        dsn=pg_dsn,
    )
    paper_svc = PaperTradingService(dsn=pg_dsn)
    paper_svc.open_position("600001", "浦发银行", 10.0, qty=100, enforce_rules=True)
    job_store = JobStore(dsn=pg_dsn)
    job_manager = JobManager(job_store)
    supervisor = LoopSupervisor()
    for key in (
        "ticker_task",
        "kline_cache_task",
        "minute_sync_task",
        "hermes_task",
        "monitor_task",
        "hot_stock_ai_task",
    ):
        supervisor.heartbeat(key, state="running")

    app = FastAPI()
    for r in (system.router, market.router, paper.router):
        app.include_router(r, prefix="/api")
    app.state.container = SimpleNamespace(
        database_url=pg_dsn,
        provider=provider,
        funnel_service=funnel_svc,
        paper_trading=paper_svc,
        job_manager=job_manager,
        loop_supervisor=supervisor,
    )

    class _AliveTask:
        def done(self) -> bool:
            return False

    for key in (
        "ticker_task",
        "kline_cache_task",
        "minute_sync_task",
        "hermes_task",
        "monitor_task",
        "hot_stock_ai_task",
    ):
        setattr(app.state, key, _AliveTask())

    endpoints = [
        "/api/health",
        "/api/funnel",
        "/api/paper/summary",
        "/api/metrics",
    ]
    targets = [endpoints[i % len(endpoints)] for i in range(40)]

    with TestClient(app) as client:
        started = time.perf_counter()

        def _hit(path: str) -> tuple[str, int]:
            resp = client.get(path)
            return path, resp.status_code

        with ThreadPoolExecutor(max_workers=16) as ex:
            results = list(ex.map(_hit, targets))
        elapsed = time.perf_counter() - started

    assert len(results) == 40
    assert all(code == 200 for _, code in results), f"non-200 responses: {results}"
    assert elapsed < 15.0, f"40 concurrent requests took too long: {elapsed:.2f}s"
