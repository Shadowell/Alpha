#!/usr/bin/env python3
"""Safely inspect and repair invalid dates in Alpha's PostgreSQL market cache."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date, datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.pg_migrations import (  # noqa: E402
    MARKET_PG_MIGRATIONS,
    migrate_namespace,
)
from app.services.pg_pool import (  # noqa: E402
    pg_connection,
    redact_dsn,
    resolve_database_url,
    resolve_schema,
    ro_connection,
)
from app.services.pg_reader import table_exists  # noqa: E402

DEFAULT_BACKUP_DIR = Path("data/backups")
DEFAULT_MIN_YEAR = 2000

REPAIR_TABLES: tuple[str, ...] = (
    "kline_daily",
    "kline_sync_state",
    "kline_sync_tasks",
    "kline_sync_task_details",
    "kline_check_reports",
)

_PG_DUMP_FALLBACKS: tuple[str, ...] = (
    "/opt/homebrew/opt/postgresql@17/bin/pg_dump",
    "/opt/homebrew/opt/postgresql@16/bin/pg_dump",
    "/opt/homebrew/bin/pg_dump",
    "/usr/local/bin/pg_dump",
    "/usr/bin/pg_dump",
)


def _market_table_exists(
    conn: psycopg.Connection[Any], schema: str, table: str
) -> bool:
    return table_exists(conn, f"{schema}.{table}")


def _is_invalid_trade_date(value: str | None, min_year: int) -> bool:
    if value is None or not str(value).strip():
        return False
    try:
        parsed = date.fromisoformat(str(value))
    except ValueError:
        return True
    return parsed.year < min_year


def _invalid_dates(
    conn: psycopg.Connection[Any],
    schema: str,
    table: str,
    column: str,
    min_year: int,
) -> list[str]:
    if not _market_table_exists(conn, schema, table):
        return []
    with conn.cursor(row_factory=tuple_row) as cur:
        values = cur.execute(
            sql.SQL(
                "SELECT DISTINCT {col} FROM {schema}.{table} WHERE {col} IS NOT NULL"
            ).format(
                col=sql.Identifier(column),
                schema=sql.Identifier(schema),
                table=sql.Identifier(table),
            )
        ).fetchall()
    return sorted(
        {str(row[0]) for row in values if _is_invalid_trade_date(row[0], min_year)}
    )


def check_pg_integrity(conn: psycopg.Connection[Any], schema: str) -> str:
    """检查目标 market Schema 下的索引有效性与约束完整性。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT 1").fetchone()
        invalid_indexes = [
            str(row[0])
            for row in cur.execute(
                """
                SELECT c.relname
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_class t ON t.oid = i.indrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                WHERE n.nspname = %s
                  AND t.relname = ANY(%s)
                  AND (NOT i.indisvalid OR NOT i.indisready)
                ORDER BY c.relname
                """,
                (schema, list(REPAIR_TABLES)),
            ).fetchall()
        ]
        unvalidated_constraints = [
            str(row[0])
            for row in cur.execute(
                """
                SELECT con.conname
                FROM pg_constraint con
                JOIN pg_class t ON t.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                WHERE n.nspname = %s
                  AND t.relname = ANY(%s)
                  AND NOT con.convalidated
                ORDER BY con.conname
                """,
                (schema, list(REPAIR_TABLES)),
            ).fetchall()
        ]

    issues: list[str] = []
    if invalid_indexes:
        issues.append(f"invalid_indexes={invalid_indexes}")
    if unvalidated_constraints:
        issues.append(f"unvalidated_constraints={unvalidated_constraints}")
    return "; ".join(issues) if issues else "ok"


def inspect_connection(
    conn: psycopg.Connection[Any],
    min_year: int = DEFAULT_MIN_YEAR,
    *,
    schema: str | None = None,
) -> dict[str, Any]:
    target_schema = schema or resolve_schema("market")

    kline_dates = _invalid_dates(
        conn, target_schema, "kline_daily", "trade_date", min_year
    )
    task_dates = _invalid_dates(
        conn, target_schema, "kline_sync_tasks", "trade_date", min_year
    )
    state_dates = sorted(
        set(
            _invalid_dates(
                conn,
                target_schema,
                "kline_sync_state",
                "last_attempt_trade_date",
                min_year,
            )
        )
        | set(
            _invalid_dates(
                conn,
                target_schema,
                "kline_sync_state",
                "last_success_trade_date",
                min_year,
            )
        )
    )
    all_invalid_dates = sorted(set(kline_dates) | set(task_dates) | set(state_dates))

    with conn.cursor(row_factory=tuple_row) as cur:
        kline_rows = 0
        if kline_dates:
            row = cur.execute(
                sql.SQL(
                    "SELECT COUNT(*) FROM {}.kline_daily WHERE trade_date = ANY(%s)"
                ).format(sql.Identifier(target_schema)),
                (kline_dates,),
            ).fetchone()
            kline_rows = int(row[0]) if row else 0

        invalid_task_ids: list[str] = []
        if task_dates:
            invalid_task_ids = [
                str(row[0])
                for row in cur.execute(
                    sql.SQL(
                        "SELECT task_id FROM {}.kline_sync_tasks "
                        "WHERE trade_date = ANY(%s) ORDER BY task_id"
                    ).format(sql.Identifier(target_schema)),
                    (task_dates,),
                ).fetchall()
            ]

        detail_rows = 0
        if invalid_task_ids and _market_table_exists(
            conn, target_schema, "kline_sync_task_details"
        ):
            row = cur.execute(
                sql.SQL(
                    "SELECT COUNT(*) FROM {}.kline_sync_task_details "
                    "WHERE task_id = ANY(%s)"
                ).format(sql.Identifier(target_schema)),
                (invalid_task_ids,),
            ).fetchone()
            detail_rows = int(row[0]) if row else 0

        state_rows = 0
        if _market_table_exists(conn, target_schema, "kline_sync_state"):
            invalid_task_id_set = set(invalid_task_ids)
            for row in cur.execute(
                sql.SQL(
                    "SELECT last_attempt_trade_date, last_success_trade_date, task_id "
                    "FROM {}.kline_sync_state"
                ).format(sql.Identifier(target_schema))
            ).fetchall():
                if (
                    _is_invalid_trade_date(row[0], min_year)
                    or _is_invalid_trade_date(row[1], min_year)
                    or (row[2] is not None and str(row[2]) in invalid_task_id_set)
                ):
                    state_rows += 1

        report_ids: list[int] = []
        if all_invalid_dates and _market_table_exists(
            conn, target_schema, "kline_check_reports"
        ):
            clauses = sql.SQL(" OR ").join(
                sql.SQL("strpos(report_json, %s) > 0") for _ in all_invalid_dates
            )
            report_ids = [
                int(row[0])
                for row in cur.execute(
                    sql.SQL(
                        "SELECT id FROM {}.kline_check_reports WHERE {} ORDER BY id"
                    ).format(sql.Identifier(target_schema), clauses),
                    all_invalid_dates,
                ).fetchall()
            ]

    affected = {
        "kline_daily": int(kline_rows),
        "kline_sync_tasks": len(invalid_task_ids),
        "kline_sync_task_details": int(detail_rows),
        "kline_sync_state": int(state_rows),
        "kline_check_reports": len(report_ids),
    }
    return {
        "min_year": min_year,
        "schema": target_schema,
        "invalid_dates": all_invalid_dates,
        "invalid_task_ids": invalid_task_ids,
        "invalid_report_ids": report_ids,
        "affected": affected,
        "total_affected_rows": sum(affected.values()),
    }


def inspect_database(
    dsn: str | Path | None = None,
    min_year: int = DEFAULT_MIN_YEAR,
) -> dict[str, Any]:
    resolved_dsn = resolve_database_url(dsn)
    schema = resolve_schema("market")
    with ro_connection(resolved_dsn, dict_rows=False) as conn:
        report = inspect_connection(conn, min_year, schema=schema)
        report["integrity_check"] = check_pg_integrity(conn, schema)
    report["database"] = redact_dsn(resolved_dsn)
    report["mode"] = "dry-run"
    report["applied"] = False
    report["backup_path"] = None
    return report


def _find_pg_dump() -> str:
    found = shutil.which("pg_dump")
    if found:
        return found
    for candidate in _PG_DUMP_FALLBACKS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise FileNotFoundError(
        "pg_dump executable not found in PATH; install postgresql client tools "
        "before running --apply."
    )


def _split_dsn_password(dsn: str) -> tuple[str, str | None]:
    """将密码从命令行 URI 中剥离并改由 ``PGPASSWORD`` 传递，避免进程列表泄露口令。"""
    parsed = urlsplit(dsn)
    if parsed.scheme not in ("postgresql", "postgres"):
        return dsn, None

    password: str | None = None
    netloc = parsed.netloc
    if parsed.password is not None:
        password = unquote(parsed.password)
        user = parsed.username or ""
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        auth = f"{user}@" if user else ""
        netloc = f"{auth}{host}{port}"

    query = parsed.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        filtered: list[tuple[str, str]] = []
        for k, v in pairs:
            if k.lower() == "password":
                if password is None:
                    password = v
            else:
                filtered.append((k, v))
        query = urlencode(filtered)

    sanitized_dsn = urlunsplit(
        (parsed.scheme, netloc, parsed.path, query, parsed.fragment)
    )
    return sanitized_dsn, password


def create_backup(
    dsn: str | Path | None,
    backup_dir: Path,
) -> Path:
    """使用 ``pg_dump`` 为 market 修复涉及的表创建原子备份（``.sql``）。"""
    resolved_dsn = resolve_database_url(dsn)
    schema = resolve_schema("market")
    pg_dump_bin = _find_pg_dump()

    existing_tables: list[str] = []
    with ro_connection(resolved_dsn, dict_rows=False) as conn:
        for table in REPAIR_TABLES:
            if _market_table_exists(conn, schema, table):
                existing_tables.append(table)

    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S-%f")
    backup_path = backup_dir / f"market-{schema}-{stamp}.sql"
    temporary_path = backup_path.with_suffix(".sql.tmp")
    if backup_path.exists() or temporary_path.exists():
        raise FileExistsError(f"backup path already exists: {backup_path}")

    cmd_dsn, password = _split_dsn_password(resolved_dsn)
    cmd = [
        pg_dump_bin,
        "--dbname",
        cmd_dsn,
        "--no-owner",
        "--no-privileges",
        "--format=plain",
        "--file",
        str(temporary_path),
    ]
    if existing_tables:
        for table in existing_tables:
            cmd.extend(["--table", f'"{schema}"."{table}"'])
    else:
        cmd.extend(["--schema", schema])

    env = os.environ.copy()
    if password is not None:
        env["PGPASSWORD"] = password

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        if result.returncode != 0:
            err_msg = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(
                f"pg_dump failed (rc={result.returncode}) for "
                f"{redact_dsn(resolved_dsn)}: {err_msg}"
            )
        if not temporary_path.is_file() or temporary_path.stat().st_size == 0:
            raise RuntimeError("pg_dump produced an empty backup file")
        os.replace(temporary_path, backup_path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    return backup_path


def repair_database(
    dsn: str | Path | None = None,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    min_year: int = DEFAULT_MIN_YEAR,
) -> dict[str, Any]:
    resolved_dsn = resolve_database_url(dsn)
    schema = resolve_schema("market")

    # 确保 market 命名空间表结构完整
    migrate_namespace(resolved_dsn, "market", MARKET_PG_MIGRATIONS)

    initial = inspect_database(resolved_dsn, min_year)
    if initial["integrity_check"] != "ok":
        raise RuntimeError(
            f"source integrity_check failed: {initial['integrity_check']}"
        )
    if initial["total_affected_rows"] == 0:
        initial["mode"] = "apply"
        initial["applied"] = True
        return initial

    backup_path = create_backup(resolved_dsn, backup_dir)
    deleted: dict[str, int] = {}

    with pg_connection(resolved_dsn) as conn:
        with conn.cursor(row_factory=tuple_row) as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"{schema}:repair_market_cache",),
            )
            current = inspect_connection(conn, min_year, schema=schema)

            task_ids = current["invalid_task_ids"]
            if task_ids and _market_table_exists(
                conn, schema, "kline_sync_task_details"
            ):
                cur.execute(
                    sql.SQL(
                        "DELETE FROM {}.kline_sync_task_details WHERE task_id = ANY(%s)"
                    ).format(sql.Identifier(schema)),
                    (task_ids,),
                )
                deleted["kline_sync_task_details"] = int(cur.rowcount or 0)
            if task_ids and _market_table_exists(conn, schema, "kline_sync_tasks"):
                cur.execute(
                    sql.SQL(
                        "DELETE FROM {}.kline_sync_tasks WHERE task_id = ANY(%s)"
                    ).format(sql.Identifier(schema)),
                    (task_ids,),
                )
                deleted["kline_sync_tasks"] = int(cur.rowcount or 0)

            invalid_dates = current["invalid_dates"]
            if invalid_dates and _market_table_exists(conn, schema, "kline_daily"):
                cur.execute(
                    sql.SQL(
                        "DELETE FROM {}.kline_daily WHERE trade_date = ANY(%s)"
                    ).format(sql.Identifier(schema)),
                    (invalid_dates,),
                )
                deleted["kline_daily"] = int(cur.rowcount or 0)

            report_ids = current["invalid_report_ids"]
            if report_ids and _market_table_exists(conn, schema, "kline_check_reports"):
                cur.execute(
                    sql.SQL(
                        "DELETE FROM {}.kline_check_reports WHERE id = ANY(%s)"
                    ).format(sql.Identifier(schema)),
                    (report_ids,),
                )
                deleted["kline_check_reports"] = int(cur.rowcount or 0)

            if current["affected"]["kline_sync_state"]:
                cur.execute(
                    sql.SQL(
                        """
                        UPDATE {}.kline_sync_state
                        SET last_attempt_trade_date = NULL,
                            last_success_trade_date = NULL,
                            status = 'idle',
                            symbol_count = 0,
                            total_symbols = 0,
                            synced_symbols = 0,
                            success_symbols = 0,
                            failed_symbols = 0,
                            task_id = NULL,
                            trigger_mode = 'maintenance',
                            updated_at = %s,
                            message = 'Market cache repaired; refill required'
                        """
                    ).format(sql.Identifier(schema)),
                    (datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),),
                )
                deleted["kline_sync_state_reset"] = int(cur.rowcount or 0)

            remaining = inspect_connection(conn, min_year, schema=schema)
            if remaining["total_affected_rows"] != 0:
                raise RuntimeError(f"repair postcondition failed: {remaining}")
            integrity = check_pg_integrity(conn, schema)
            if integrity != "ok":
                raise RuntimeError(f"post-repair integrity_check failed: {integrity}")

    final = inspect_database(resolved_dsn, min_year)
    final.update(
        {
            "mode": "apply",
            "applied": True,
            "backup_path": str(backup_path),
            "deleted": deleted,
            "initial": initial,
        }
    )
    return final


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect or repair invalid trade dates in PostgreSQL market cache"
    )
    parser.add_argument(
        "--dsn",
        type=str,
        default=None,
        help="PostgreSQL DSN (defaults to DATABASE_URL / resolve_database_url)",
    )
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--min-year", type=int, default=DEFAULT_MIN_YEAR)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="create a verified pg_dump backup and apply the transactional repair",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.min_year < 1990 or args.min_year > date.today().year:
        raise SystemExit("--min-year must be between 1990 and the current year")
    report = (
        repair_database(args.dsn, args.backup_dir, args.min_year)
        if args.apply
        else inspect_database(args.dsn, args.min_year)
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
