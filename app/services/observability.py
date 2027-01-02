"""可观测性基础设施 — 内存指标、后台任务注册表、健康检查。

设计原则：
- 指标只保存在进程内存（无外部依赖），通过 /api/metrics 与 /api/health 暴露。
- 后台任务统一注册，避免 create_task 引用丢失，并在 shutdown 时可控取消。
- 健康检查为纯函数 `collect_health()`，依赖以参数注入，便于单元测试。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import date, datetime
from pathlib import Path
from typing import Any

from psycopg import sql

from app.services.pg_pool import check_pg_readable, resolve_database_url
from app.services.pg_reader import open_readonly
from app.services.time_utils import now_cn

log = logging.getLogger("observability")


# ─────────────────────────────── 指标 ───────────────────────────────


class Metrics:
    """线程安全的内存计数器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: Counter[str] = Counter()
        self._started_at = now_cn().isoformat(timespec="seconds")

    def inc(self, name: str, amount: float = 1) -> None:
        with self._lock:
            self._counters[name] += amount

    # 语义化快捷方法
    def inc_timeout(self, component: str) -> None:
        self.inc(f"timeouts.{component}")

    def inc_degraded(self, component: str) -> None:
        self.inc(f"degraded.{component}")

    def inc_job_failure(self, kind: str) -> None:
        self.inc(f"job_failures.{kind}")

    def inc_job_timeout(self, kind: str) -> None:
        self.inc(f"job_timeouts.{kind}")

    def record_request(self, *, method: str, path: str, status_code: int, duration_ms: float) -> None:
        self.inc("requests_total")
        self.inc("request_duration_ms_total", round(duration_ms, 3))
        if status_code >= 500:
            self.inc("request_errors_total")
        if status_code >= 400:
            self.inc("request_client_errors_total")
        self.inc(f"requests.{method.upper()}")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
        return {
            "started_at": self._started_at,
            "counters": counters,
        }


METRICS = Metrics()


# ─────────────────────────── 后台散任务注册表 ───────────────────────────


class BackgroundTaskRegistry:
    """持引用 + 统一取消，防止 asyncio.create_task 被 GC 且 shutdown 可等待。"""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro, *, name: str | None = None) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                log.error("background task failed: %s", exc, exc_info=exc)

        self._tasks.add(task)
        task.add_done_callback(_done)
        return task

    @property
    def size(self) -> int:
        return len(self._tasks)

    async def shutdown(self, timeout: float = 20.0) -> None:
        tasks = list(self._tasks)
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks, timeout=timeout)
        self._tasks.clear()


# ─────────────────────── 后台循环自愈 Supervisor ───────────────────────


class LoopSupervisor:
    """线程/协程安全的常驻后台循环自愈监督器。

    - 包装任意异步循环 `coro_factory()`，捕获除 `asyncio.CancelledError` 外的一切异常；
    - 异常后记录错误、递增 `restart_count` 与 `METRICS.inc_degraded(f"loop_restart.{name}")`，
      按指数退避（base_backoff -> max_backoff）自动拉起循环，永不静默死亡；
    - 每次启动/重启或循环内部主动上报均刷新 `last_heartbeat_at` 时间戳，供 `/api/health`
      与 `/api/metrics` 实时观测。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    def heartbeat(self, name: str, *, state: str | None = None) -> None:
        """记录指定循环的最新心跳时间戳（线程安全）。"""
        ts = now_cn().isoformat(timespec="seconds")
        with self._lock:
            entry = self._states.setdefault(
                name,
                {
                    "state": state or "running",
                    "restart_count": 0,
                    "last_heartbeat_at": ts,
                    "last_error": "",
                },
            )
            entry["last_heartbeat_at"] = ts
            if state is not None:
                entry["state"] = state

    def _record_crash(self, name: str, error_text: str) -> int:
        ts = now_cn().isoformat(timespec="seconds")
        with self._lock:
            entry = self._states.setdefault(
                name,
                {
                    "state": "backing_off",
                    "restart_count": 0,
                    "last_heartbeat_at": ts,
                    "last_error": "",
                },
            )
            entry["state"] = "backing_off"
            entry["restart_count"] = int(entry.get("restart_count", 0)) + 1
            entry["last_error"] = error_text
            entry["last_heartbeat_at"] = ts
            return int(entry["restart_count"])

    async def run(
        self,
        name: str,
        coro_factory: Callable[[], Awaitable[Any]],
        base_backoff: float = 2.0,
        max_backoff: float = 60.0,
    ) -> None:
        """以自愈与指数退避方式运行常驻异步循环。"""
        base = max(0.01, float(base_backoff))
        cap = max(base, float(max_backoff))
        backoff = base

        while True:
            self.heartbeat(name, state="running")
            attempt_started = time.monotonic()
            try:
                await coro_factory()
            except asyncio.CancelledError:
                self.heartbeat(name, state="cancelled")
                raise
            except Exception as exc:  # noqa: BLE001 — 常驻循环必须捕获未知异常并自愈
                elapsed = time.monotonic() - attempt_started
                if elapsed >= cap:
                    backoff = base
                err_text = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                restarts = self._record_crash(name, err_text)
                METRICS.inc_degraded(f"loop_restart.{name}")
                log.exception(
                    "supervised loop %s crashed (restart #%d), retrying in %.2fs: %s",
                    name,
                    restarts,
                    backoff,
                    err_text,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, cap)
            else:
                self.heartbeat(name, state="stopped")
                return

    def spawn(
        self,
        name: str,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        base_backoff: float = 2.0,
        max_backoff: float = 60.0,
        task_name: str | None = None,
    ) -> asyncio.Task[Any]:
        """创建并登记受监督的后台任务，返回兼容原 `app.state.<task_key>` 的 asyncio.Task。"""
        self.heartbeat(name, state="starting")
        task = asyncio.create_task(
            self.run(
                name,
                coro_factory,
                base_backoff=base_backoff,
                max_backoff=max_backoff,
            ),
            name=task_name or name,
        )
        with self._lock:
            self._tasks[name] = task

        def _cleanup(finished: asyncio.Task[Any]) -> None:
            with self._lock:
                if self._tasks.get(name) is finished:
                    self._tasks.pop(name, None)

        task.add_done_callback(_cleanup)
        return task

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """返回各后台循环状态、重启计数、最近心跳与最后错误的深拷贝快照。"""
        with self._lock:
            return {
                name: {
                    "state": str(info.get("state", "unknown")),
                    "restart_count": int(info.get("restart_count", 0)),
                    "last_heartbeat_at": str(info.get("last_heartbeat_at", "")),
                    "last_error": str(info.get("last_error", "")),
                }
                for name, info in self._states.items()
            }

    async def shutdown(self, timeout: float = 10.0) -> None:
        """取消并等待所有仍在运行的受监督任务。"""
        with self._lock:
            tasks = list(self._tasks.values())
        if not tasks:
            return
        for task in tasks:
            if not task.done():
                task.cancel()
        with suppress(Exception):
            await asyncio.wait(tasks, timeout=timeout)
        with self._lock:
            self._tasks.clear()


# ─────────────────────────────── 健康检查 ───────────────────────────────

_TASK_LABELS = {
    "ticker_task": "行情 ticker",
    "kline_cache_task": "K 线缓存调度",
    "minute_sync_task": "分钟线同步",
    "hermes_task": "Hermes 调度",
    "monitor_task": "智能监控",
    "hot_stock_ai_task": "热门股票 AI 调度",
}


def read_kline_latest_date(
    dsn: str | Path | None, timeout_seconds: float = 1.0
) -> tuple[str, str]:
    """读取 K 线同步状态中的最近成功交易日（避免全表 MAX 扫描大表）。"""
    statement_timeout_ms = max(100, int(timeout_seconds * 1000))
    try:
        with open_readonly(dsn) as conn:
            conn.execute(
                sql.SQL("SET statement_timeout = {}").format(
                    sql.Literal(statement_timeout_ms)
                )
            )
            row = conn.execute(
                "SELECT last_success_trade_date FROM kline_sync_state WHERE id = 1"
            ).fetchone()
        if not row:
            return "", ""
        value = (
            row["last_success_trade_date"]
            if isinstance(row, Mapping)
            else row[0]
        )
        return (str(value) if value else ""), ""
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"


def _kline_check(
    dsn: str | Path | None, now: datetime, max_stale_days: int = 10
) -> dict[str, Any]:
    latest, error = read_kline_latest_date(dsn)
    if error:
        return {"status": "degraded", "latest_date": "", "stale_days": None, "error": error}
    if not latest:
        return {
            "status": "degraded",
            "latest_date": "",
            "stale_days": None,
            "error": "尚无成功同步记录",
        }
    try:
        stale_days = (now.date() - date.fromisoformat(latest[:10])).days
    except ValueError:
        return {"status": "degraded", "latest_date": latest, "stale_days": None, "error": "日期格式异常"}
    status = "ok" if stale_days <= max_stale_days else "degraded"
    return {"status": status, "latest_date": latest, "stale_days": stale_days, "error": ""}


def collect_health(
    *,
    dsn: str | Path | None,
    job_stats: Callable[[], dict[str, int]],
    task_states: dict[str, bool | None],
    supervisor_snapshot: dict[str, dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], int]:
    """聚合健康状态。返回 (payload, http_status)。

    - PostgreSQL 不可连通 → status=error, HTTP 503
    - 后台任务退出 / K 线过旧 / 任务统计失败 → status=degraded, HTTP 200
    """
    current = now or now_cn()
    checks: dict[str, Any] = {}

    resolved_dsn = resolve_database_url(dsn)
    db_probe = check_pg_readable(resolved_dsn)
    checks["database"] = {
        "status": "ok" if db_probe["ok"] else "error",
        "dsn": db_probe["dsn"],
        "latency_ms": db_probe["latency_ms"],
        "error": db_probe["error"],
    }

    task_items: dict[str, str] = {}
    not_running: list[str] = []
    for key, label in _TASK_LABELS.items():
        done = task_states.get(key)
        if done is None:
            task_items[label] = "missing"
            not_running.append(label)
        elif done:
            task_items[label] = "done"
            not_running.append(label)
        else:
            task_items[label] = "running"
    checks["background_tasks"] = {
        "status": "ok" if not not_running else "degraded",
        "tasks": task_items,
        "not_running": not_running,
    }

    if not db_probe["ok"]:
        checks["kline_data"] = {
            "status": "degraded",
            "latest_date": "",
            "stale_days": None,
            "error": db_probe["error"],
        }
    else:
        checks["kline_data"] = _kline_check(resolved_dsn, current)

    try:
        stats = job_stats()
        checks["jobs"] = {"status": "ok", **stats}
    except Exception as exc:
        log.warning("job stats unavailable: %s", exc)
        checks["jobs"] = {"status": "degraded", "error": f"{type(exc).__name__}: {exc}"}

    statuses = [checks[key]["status"] for key in checks]
    if "error" in statuses:
        overall = "error"
        http_status = 503
    elif "degraded" in statuses:
        overall = "degraded"
        http_status = 200
    else:
        overall = "ok"
        http_status = 200
    if overall != "ok":
        METRICS.inc_degraded(f"health.{overall}")

    loops_info = dict(supervisor_snapshot) if supervisor_snapshot is not None else {}
    restarts_total = sum(
        int(item.get("restart_count", 0))
        for item in loops_info.values()
        if isinstance(item, Mapping)
    )
    return {
        "status": overall,
        "timestamp": current.isoformat(timespec="seconds"),
        "checks": checks,
        "supervisor": {
            "loops": loops_info,
            "restarts_total": restarts_total,
        },
        "metrics": METRICS.snapshot(),
    }, http_status
