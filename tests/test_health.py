"""健康检查与指标测试：PostgreSQL ok / degraded / error 分支 + 全应用装配冒烟。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import system
from app.services.observability import collect_health
from app.services.pg_migrations import migrate_all
from app.services.pg_pool import pg_connection, redact_dsn
from app.services.time_utils import now_cn


def _seed_kline_sync_state(dsn: str, latest: str | None) -> None:
    migrate_all(dsn)
    if latest is None:
        return
    with pg_connection(dsn) as conn:
        conn.execute(
            """
            INSERT INTO kline_sync_state (id, last_success_trade_date, status, updated_at)
            VALUES (1, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                last_success_trade_date = excluded.last_success_trade_date,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (latest, "success", now_cn().isoformat()),
        )


def _running_tasks(**overrides: bool | None) -> dict[str, bool | None]:
    keys = (
        "ticker_task",
        "kline_cache_task",
        "minute_sync_task",
        "hermes_task",
        "monitor_task",
        "hot_stock_ai_task",
    )
    states: dict[str, bool | None] = {key: False for key in keys}
    states.update(overrides)
    return states


def test_health_ok(pg_dsn: str):
    _seed_kline_sync_state(pg_dsn, now_cn().date().isoformat())
    payload, status_code = collect_health(
        dsn=pg_dsn,
        job_stats=lambda: {
            "queued": 0,
            "running": 1,
            "succeeded": 2,
            "failed": 0,
            "interrupted": 0,
        },
        task_states=_running_tasks(),
    )
    assert status_code == 200
    assert payload["status"] == "ok"
    assert payload["checks"]["database"]["status"] == "ok"
    assert payload["checks"]["database"]["dsn"] == redact_dsn(pg_dsn)
    assert payload["checks"]["database"]["latency_ms"] >= 0.0
    assert payload["checks"]["database"]["error"] == ""
    assert payload["checks"]["background_tasks"]["status"] == "ok"
    assert len(payload["checks"]["background_tasks"]["tasks"]) == 6
    assert payload["checks"]["background_tasks"]["tasks"]["分钟线同步"] == "running"
    assert payload["checks"]["kline_data"]["status"] == "ok"
    assert set(payload["checks"]) == {
        "database",
        "background_tasks",
        "kline_data",
        "jobs",
    }


def test_health_degraded_for_dead_task(pg_dsn: str):
    _seed_kline_sync_state(pg_dsn, now_cn().date().isoformat())
    payload, status_code = collect_health(
        dsn=pg_dsn,
        job_stats=lambda: {
            "queued": 0,
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "interrupted": 0,
        },
        task_states=_running_tasks(ticker_task=True),
    )
    assert status_code == 200
    assert payload["status"] == "degraded"
    assert payload["checks"]["background_tasks"]["status"] == "degraded"
    assert payload["checks"]["background_tasks"]["not_running"]


def test_health_degraded_for_stale_kline(pg_dsn: str):
    stale = (now_cn() - timedelta(days=30)).date().isoformat()
    _seed_kline_sync_state(pg_dsn, stale)
    payload, status_code = collect_health(
        dsn=pg_dsn,
        job_stats=lambda: {
            "queued": 0,
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "interrupted": 0,
        },
        task_states=_running_tasks(),
    )
    assert status_code == 200
    assert payload["status"] == "degraded"
    assert payload["checks"]["kline_data"]["stale_days"] >= 30


def test_health_error_when_core_db_unavailable():
    bad_dsn = "postgresql://alpha:supersecret@127.0.0.1:1/nonexistent_alpha"
    payload, status_code = collect_health(
        dsn=bad_dsn,
        job_stats=lambda: {
            "queued": 0,
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "interrupted": 0,
        },
        task_states=_running_tasks(),
    )
    assert status_code == 503
    assert payload["status"] == "error"
    assert payload["checks"]["database"]["status"] == "error"
    assert "supersecret" not in payload["checks"]["database"]["dsn"]
    assert "***" in payload["checks"]["database"]["dsn"]
    assert payload["checks"]["database"]["error"] != ""


def test_health_degraded_when_job_stats_fail(pg_dsn: str):
    _seed_kline_sync_state(pg_dsn, now_cn().date().isoformat())

    def broken_stats():
        raise RuntimeError("jobs query failed")

    payload, status_code = collect_health(
        dsn=pg_dsn,
        job_stats=broken_stats,
        task_states=_running_tasks(),
    )
    assert status_code == 200
    assert payload["checks"]["jobs"]["status"] == "degraded"


class _FakeTask:
    def __init__(self, done: bool) -> None:
        self._done = done

    def done(self) -> bool:
        return self._done


def _health_app(dsn: str) -> TestClient:
    container = SimpleNamespace(
        database_url=dsn,
        job_manager=SimpleNamespace(
            stats=lambda: {
                "queued": 1,
                "running": 0,
                "succeeded": 0,
                "failed": 0,
                "interrupted": 0,
            }
        ),
    )
    app = FastAPI()
    app.include_router(system.router, prefix="/api")
    app.state.container = container
    for key in (
        "ticker_task",
        "kline_cache_task",
        "minute_sync_task",
        "hermes_task",
        "monitor_task",
        "hot_stock_ai_task",
    ):
        setattr(app.state, key, _FakeTask(key == "ticker_task"))
    return TestClient(app)


def test_health_route_returns_200_when_degraded(pg_dsn: str):
    migrate_all(pg_dsn)
    with _health_app(pg_dsn) as client:
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json()["status"] == "degraded"


def test_health_route_returns_503_on_db_error():
    bad_dsn = "postgresql://alpha:secret@127.0.0.1:1/nonexistent_alpha"
    with _health_app(bad_dsn) as client:
        response = client.get("/api/health")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "error"
        assert body["checks"]["database"]["status"] == "error"
        assert "secret" not in body["checks"]["database"]["dsn"]


def test_metrics_route_exposes_counters(pg_dsn: str):
    migrate_all(pg_dsn)
    with _health_app(pg_dsn) as client:
        response = client.get("/api/metrics")
        assert response.status_code == 200
        payload = response.json()
        assert "metrics" in payload and "counters" in payload["metrics"]
        assert payload["jobs"]["queued"] == 1
        assert "external_io" in payload and isinstance(payload["external_io"], dict)
        assert "pg_pools" in payload and isinstance(payload["pg_pools"], dict)
        assert "loops" in payload and isinstance(payload["loops"], dict)


def test_metrics_records_timeout_degraded_and_job_failure():
    from app.services.observability import METRICS

    METRICS.inc_timeout("unit")
    METRICS.inc_degraded("unit")
    METRICS.inc_job_failure("unit")
    counters = METRICS.snapshot()["counters"]
    assert counters["timeouts.unit"] >= 1
    assert counters["degraded.unit"] >= 1
    assert counters["job_failures.unit"] >= 1


def test_full_app_health_and_request_id(monkeypatch, tmp_path: Path, pg_dsn: str):
    monkeypatch.setenv("ALPHA_DATA_DIR", str(tmp_path))
    import app.main as main

    with TestClient(main.app) as client:
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.headers.get("X-Request-ID")
        payload = response.json()
        assert payload["status"] in ("ok", "degraded")
        assert payload["checks"]["database"]["status"] == "ok"
        assert payload["checks"]["database"]["dsn"] == redact_dsn(pg_dsn)
        assert payload["checks"]["database"]["latency_ms"] >= 0.0
        assert len(payload["checks"]["background_tasks"]["tasks"]) == 6
        assert "分钟线同步" in payload["checks"]["background_tasks"]["tasks"]
        assert set(payload["checks"]) == {
            "database",
            "background_tasks",
            "kline_data",
            "jobs",
        }
        assert "supervisor" in payload
        assert len(payload["supervisor"]["loops"]) == 6
        assert payload["supervisor"]["restarts_total"] == 0
        metrics_resp = client.get("/api/metrics")
        assert metrics_resp.status_code == 200
        metrics_body = metrics_resp.json()
        assert metrics_body["pg_pools"]["pool_count"] >= 1
        assert len(metrics_body["loops"]) == 6
        custom_header = client.get(
            "/api/health", headers={"X-Request-ID": "trace-123"}
        )
        assert custom_header.headers.get("X-Request-ID") == "trace-123"
    assert getattr(main.app.state, "container", None) is None
