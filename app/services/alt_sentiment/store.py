"""另类情绪数据落库（issue #33，PostgreSQL ``alt`` Schema）。

Schema 迁移统一托管在 ``app.services.pg_migrations.ALT_PG_MIGRATIONS``
（``alt_sentiment_raw`` / ``alt_sentiment_daily`` 两表）。

一致性要点：

* 原始条目按 ``(source, symbol, content_hash)`` 去重，重复同步是幂等 no-op；
* 因子行按 ``(symbol, trade_date)`` upsert，保留最早 ``first_seen_as_of``；
* 支持按标的 / 来源 / 日期区间物理删除（可审计、可删除）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.alt_sentiment.records import (
    AltRecord,
    AltSentimentDaily,
    as_cn_datetime,
)
from app.services.pg_migrations import ALT_PG_MIGRATIONS, migrate_namespace
from app.services.pg_pool import pg_connection, redact_dsn, resolve_database_url
from app.services.time_utils import now_cn

RAW_TABLE = "alt_sentiment_raw"
DAILY_TABLE = "alt_sentiment_daily"


class AltSentimentStore:
    """基于 PostgreSQL 连接池的另类情绪存储（读路径不执行 DDL）。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        dsn: str | None = None,
        timeout: float = 5.0,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self.dsn = resolve_database_url(dsn or db_path)
        self.timeout = timeout
        self.busy_timeout_ms = max(0, int(busy_timeout_ms))
        self._migrate()

    # ─── 迁移与生命周期 ───

    def _migrate(self) -> None:
        migrate_namespace(self.dsn, "alt", ALT_PG_MIGRATIONS)

    def checkpoint(self) -> None:
        """兼容历史运维调用接口；PostgreSQL 服务端自主管理 WAL checkpoint。"""
        return None

    # ─── 原始记录 ───

    def upsert_records(self, records: Sequence[AltRecord]) -> dict[str, int]:
        """幂等写入原始条目，返回 ``{"inserted": n, "skipped": m}``。"""
        if not records:
            return {"inserted": 0, "skipped": 0}
        inserted = 0
        with pg_connection(self.dsn) as conn:
            for record in records:
                row = record.to_row()
                returned = conn.execute(
                    f"""
                    INSERT INTO {RAW_TABLE} (
                        source, symbol, external_id, event_time, as_of_time, trade_date,
                        title, text, url, metrics_json, meta_json, fetched_at, content_hash
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(source, symbol, content_hash) DO NOTHING
                    RETURNING id
                    """,
                    (
                        row["source"],
                        row["symbol"],
                        row["external_id"],
                        row["event_time"],
                        row["as_of_time"],
                        row["trade_date"],
                        row["title"],
                        row["text"],
                        row["url"],
                        json.dumps(row["metrics"], ensure_ascii=False),
                        json.dumps(row["meta"], ensure_ascii=False),
                        row["fetched_at"],
                        row["content_hash"],
                    ),
                ).fetchone()
                if returned is not None:
                    inserted += 1
        return {"inserted": inserted, "skipped": len(records) - inserted}

    def load_records(
        self,
        *,
        symbol: str | None = None,
        source: str | None = None,
        trade_date: str | None = None,
        until_as_of: datetime | str | None = None,
        limit: int = 5000,
    ) -> list[AltRecord]:
        """按 Point-in-Time 读取：``until_as_of`` 之后的记录一律不可见。"""
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = %s")
            params.append(symbol)
        if source:
            clauses.append("source = %s")
            params.append(source)
        if trade_date:
            clauses.append("trade_date = %s")
            params.append(trade_date)
        cutoff = as_cn_datetime(until_as_of) if until_as_of else None
        if cutoff is not None:
            clauses.append("as_of_time <= %s")
            params.append(cutoff.isoformat())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql_stmt = (
            f"SELECT * FROM {RAW_TABLE} {where} ORDER BY as_of_time ASC LIMIT %s"
        )
        with pg_connection(self.dsn) as conn:
            rows = conn.execute(sql_stmt, (*params, int(limit))).fetchall()
        return [self._row_to_record(row) for row in rows]

    @staticmethod
    def _row_to_record(row: Mapping[str, Any]) -> AltRecord:
        return AltRecord(
            source=str(row["source"]),
            symbol=str(row["symbol"]),
            event_time=as_cn_datetime(row["event_time"]),
            as_of_time=as_cn_datetime(row["as_of_time"]),
            title=row["title"],
            text=row["text"],
            url=row["url"],
            external_id=row["external_id"],
            metrics=_load_json(row["metrics_json"], expected=dict),
            meta=_load_json(row["meta_json"], expected=dict),
            fetched_at=as_cn_datetime(row["fetched_at"]),
        )

    def delete_records(
        self,
        *,
        symbol: str | None = None,
        source: str | None = None,
        before_date: str | None = None,
        after_date: str | None = None,
    ) -> int:
        """物理删除（合规要求：数据可删除、可审计）。无过滤条件时拒绝执行。"""
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = %s")
            params.append(symbol)
        if source:
            clauses.append("source = %s")
            params.append(source)
        if before_date:
            clauses.append("trade_date < %s")
            params.append(before_date)
        if after_date:
            clauses.append("trade_date > %s")
            params.append(after_date)
        if not clauses:
            raise ValueError("delete_records requires at least one filter")
        with pg_connection(self.dsn) as conn:
            cursor = conn.execute(
                f"DELETE FROM {RAW_TABLE} WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            return int(cursor.rowcount or 0)

    def record_audit(
        self, *, symbol: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """审计视图：只返回结构与时间，不返回正文，避免日志泄漏。"""
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = %s")
            params.append(symbol)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with pg_connection(self.dsn) as conn:
            rows = conn.execute(
                f"""
                SELECT source, symbol, trade_date, as_of_time, event_time, url,
                       fetched_at, content_hash
                FROM {RAW_TABLE} {where}
                ORDER BY as_of_time DESC LIMIT %s
                """,
                (*params, int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]

    # ─── 因子行 ───

    def upsert_daily(self, rows: Sequence[AltSentimentDaily]) -> int:
        if not rows:
            return 0
        written = 0
        with pg_connection(self.dsn) as conn:
            for row in rows:
                payload = row.to_row()
                conn.execute(
                    f"""
                    INSERT INTO {DAILY_TABLE} (
                        symbol, trade_date, as_of_time, first_seen_as_of, values_json,
                        availability_json, sources_json, alt_attention_score,
                        record_count, status, notes_json, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        as_of_time = excluded.as_of_time,
                        first_seen_as_of = COALESCE({DAILY_TABLE}.first_seen_as_of,
                                                    excluded.first_seen_as_of),
                        values_json = excluded.values_json,
                        availability_json = excluded.availability_json,
                        sources_json = excluded.sources_json,
                        alt_attention_score = excluded.alt_attention_score,
                        record_count = excluded.record_count,
                        status = excluded.status,
                        notes_json = excluded.notes_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        payload["symbol"],
                        payload["trade_date"],
                        payload["as_of_time"],
                        payload["as_of_time"],
                        json.dumps(payload["values"], ensure_ascii=False),
                        json.dumps(payload["availability"], ensure_ascii=False),
                        json.dumps(payload["sources"], ensure_ascii=False),
                        payload["values"].get("alt_attention_score"),
                        payload["record_count"],
                        payload["status"],
                        json.dumps(payload["notes"], ensure_ascii=False),
                        now_cn().isoformat(),
                    ),
                )
                written += 1
        return written

    def load_daily(
        self,
        *,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 5000,
    ) -> list[AltSentimentDaily]:
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = %s")
            params.append(symbol)
        if start_date:
            clauses.append("trade_date >= %s")
            params.append(start_date)
        if end_date:
            clauses.append("trade_date <= %s")
            params.append(end_date)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with pg_connection(self.dsn) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {DAILY_TABLE} {where}
                ORDER BY trade_date ASC, symbol ASC LIMIT %s
                """,
                (*params, int(limit)),
            ).fetchall()
        out: list[AltSentimentDaily] = []
        for row in rows:
            values = _load_json(row["values_json"], expected=dict)
            availability = _load_json(row["availability_json"], expected=dict)
            as_of = as_cn_datetime(row["as_of_time"])
            if as_of is None:
                continue
            out.append(
                AltSentimentDaily(
                    symbol=str(row["symbol"]),
                    trade_date=str(row["trade_date"]),
                    as_of_time=as_of,
                    values=values,
                    availability=availability,
                    sources=list(_load_json(row["sources_json"], expected=list) or []),
                    record_count=int(row["record_count"] or 0),
                    status=str(row["status"] or "ok"),
                    notes=_load_json(row["notes_json"], expected=dict),
                    updated_at=as_cn_datetime(row["updated_at"]),
                )
            )
        return out

    def delete_daily(
        self, *, symbol: str | None = None, before_date: str | None = None
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = %s")
            params.append(symbol)
        if before_date:
            clauses.append("trade_date < %s")
            params.append(before_date)
        if not clauses:
            raise ValueError("delete_daily requires at least one filter")
        with pg_connection(self.dsn) as conn:
            cursor = conn.execute(
                f"DELETE FROM {DAILY_TABLE} WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            return int(cursor.rowcount or 0)

    def coverage(self, trade_date: str, symbols: Sequence[str]) -> dict[str, Any]:
        """另类数据对候选池的覆盖率（验收标准：≥80% 涨停候选）。"""
        unique = [str(s) for s in dict.fromkeys(symbols) if s]
        if not unique:
            return {"trade_date": trade_date, "total": 0, "covered": 0, "ratio": None}
        placeholders = ",".join("%s" for _ in unique)
        with pg_connection(self.dsn) as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT symbol FROM {DAILY_TABLE}
                WHERE trade_date = %s AND record_count > 0 AND symbol IN ({placeholders})
                """,
                (trade_date, *unique),
            ).fetchall()
        covered = {str(row["symbol"]) for row in rows}
        return {
            "trade_date": trade_date,
            "total": len(unique),
            "covered": len(covered),
            "ratio": round(len(covered) / len(unique), 6),
            "missing_symbols": sorted(set(unique) - covered),
        }

    def stats(self) -> dict[str, Any]:
        with pg_connection(self.dsn) as conn:
            raw = conn.execute(
                f"SELECT source, COUNT(*) AS n, MIN(trade_date) AS first_date,"
                f" MAX(trade_date) AS last_date FROM {RAW_TABLE} GROUP BY source"
            ).fetchall()
            daily = (
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS rows, COUNT(DISTINCT trade_date) AS dates,
                           MAX(trade_date) AS last_date
                    FROM {DAILY_TABLE}
                    """
                ).fetchone()
                or {}
            )
        return {
            "dsn": redact_dsn(self.dsn),
            "raw_by_source": [
                {
                    "source": str(row["source"]),
                    "count": int(row["n"]),
                    "first_date": row["first_date"],
                    "last_date": row["last_date"],
                }
                for row in raw
            ],
            "daily_rows": int(daily.get("rows") or 0),
            "daily_dates": int(daily.get("dates") or 0),
            "daily_last_date": daily.get("last_date"),
        }


def _load_json(raw: Any, *, expected: type) -> Any:
    if raw is None or str(raw).strip() == "":
        return expected()
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return expected()
    return loaded if isinstance(loaded, expected) else expected()
