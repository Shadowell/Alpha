"""后台任务持久化 — PostgreSQL ``jobs`` Schema，使用 ``pg_migrations`` 管理迁移。

与 ``funnel`` / ``market`` Schema 解耦：
- 任务生命周期写入落在独立 Schema；
- 使用自增 ``seq`` 列保持与时间并列时的稳定倒序；
- 重启后由 ``JobManager.recover()`` 将 ``queued``/``running`` 标记为 ``interrupted``。
"""
from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.services.pg_migrations import (
    JOBS_PG_MIGRATIONS,
    JOBS_PG_SCHEMA_VERSION,
    migrate_namespace,
)
from app.services.pg_pool import pg_connection, resolve_database_url
from app.services.time_utils import now_cn

SCHEMA_VERSION = JOBS_PG_SCHEMA_VERSION

_ACTIVE_STATUSES = ("queued", "running")
_JOB_FIELDS = {
    "status",
    "progress",
    "result",
    "error",
    "updated_at",
    "finished_at",
}


def _dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


class JobStore:
    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        dsn: str | None = None,
    ) -> None:
        self.dsn = resolve_database_url(dsn or db_path)
        self._lock = threading.Lock()
        self._migrate()

    # ── 迁移 ──

    def _migrate(self) -> None:
        migrate_namespace(self.dsn, "jobs", JOBS_PG_MIGRATIONS)

    # ── 写入 ──

    def create(
        self,
        *,
        job_id: str,
        kind: str,
        dedupe_key: str = "",
        params: dict[str, Any] | None = None,
        request_id: str = "",
    ) -> dict[str, Any]:
        ts = now_cn().isoformat(timespec="seconds")
        with self._lock, pg_connection(self.dsn) as conn:
            row = conn.execute(
                """
                INSERT INTO jobs (
                    id, kind, dedupe_key, status, progress, params,
                    request_id, created_at, updated_at
                )
                VALUES (%s, %s, %s, 'queued', %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    job_id,
                    kind,
                    dedupe_key or "",
                    _dumps({"percent": 0.0, "message": "排队中"}),
                    _dumps(params or {}),
                    request_id or "",
                    ts,
                    ts,
                ),
            ).fetchone()
        job = self._row_to_dict(row)
        assert job is not None
        return job

    def update(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        unknown = set(fields) - _JOB_FIELDS
        if unknown:
            raise ValueError(f"unsupported job fields: {sorted(unknown)}")
        if not fields:
            return self.get(job_id)
        payload: dict[str, Any] = {}
        for key, value in fields.items():
            if key == "progress":
                payload[key] = _dumps(value)
            elif key == "result":
                payload[key] = _dumps(value)
            elif key == "error":
                payload[key] = None if value is None else str(value)
            else:
                payload[key] = value
        payload.setdefault("updated_at", now_cn().isoformat(timespec="seconds"))
        assignments = ", ".join(f"{key} = %s" for key in payload)
        with self._lock, pg_connection(self.dsn) as conn:
            row = conn.execute(
                f"UPDATE jobs SET {assignments} WHERE id = %s RETURNING *",
                (*payload.values(), job_id),
            ).fetchone()
        return self._row_to_dict(row)

    def mark_stale_interrupted(self, message: str) -> int:
        ts = now_cn().isoformat(timespec="seconds")
        progress = _dumps({"percent": 100.0, "message": message})
        with self._lock, pg_connection(self.dsn) as conn:
            cursor = conn.execute(
                """
                UPDATE jobs
                SET status = 'interrupted',
                    error = %s,
                    progress = %s,
                    updated_at = %s,
                    finished_at = %s
                WHERE status IN ('queued', 'running')
                """,
                (message, progress, ts, ts),
            )
            return int(cursor.rowcount or 0)

    def prune(self, max_retained: int = 200) -> int:
        """保留最近 N 条（活跃任务永不删除）。"""
        keep = max(1, int(max_retained))
        with self._lock, pg_connection(self.dsn) as conn:
            cursor = conn.execute(
                """
                DELETE FROM jobs
                WHERE status NOT IN ('queued', 'running')
                  AND id NOT IN (
                      SELECT id FROM jobs ORDER BY created_at DESC, seq DESC LIMIT %s
                  )
                """,
                (keep,),
            )
            return int(cursor.rowcount or 0)

    # ── 查询 ──

    def get(self, job_id: str) -> dict[str, Any] | None:
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE id = %s",
                (job_id,),
            ).fetchone()
        return self._row_to_dict(row)

    def find_active(self, kind: str, dedupe_key: str = "") -> dict[str, Any] | None:
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE kind = %s AND dedupe_key = %s AND status IN ('queued', 'running')
                ORDER BY created_at DESC, seq DESC
                LIMIT 1
                """,
                (kind, dedupe_key or ""),
            ).fetchone()
        return self._row_to_dict(row)

    def list_jobs(
        self, *, kind: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        with pg_connection(self.dsn) as conn:
            if kind:
                rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE kind = %s
                    ORDER BY created_at DESC, seq DESC
                    LIMIT %s
                    """,
                    (kind, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC, seq DESC LIMIT %s",
                    (safe_limit,),
                ).fetchall()
        return [
            item
            for item in (self._row_to_dict(row) for row in rows)
            if item is not None
        ]

    def stats(self) -> dict[str, int]:
        with pg_connection(self.dsn) as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM jobs GROUP BY status"
            ).fetchall()
        counts = {str(row["status"]): int(row["c"]) for row in rows}
        return {
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0),
            "succeeded": counts.get("succeeded", 0),
            "failed": counts.get("failed", 0),
            "interrupted": counts.get("interrupted", 0),
        }

    @staticmethod
    def _row_to_dict(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "id": row["id"],
            "kind": row["kind"],
            "status": row["status"],
            "progress": _loads(row["progress"], {"percent": 0.0, "message": ""}),
            "params": _loads(row["params"], {}),
            "result": _loads(row["result"], None),
            "error": row["error"],
            "request_id": row["request_id"] or "",
            "dedupe_key": row["dedupe_key"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
        }
