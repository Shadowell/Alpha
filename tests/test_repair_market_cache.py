from __future__ import annotations

import json
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row
import pytest

from app.services.pg_migrations import MARKET_PG_MIGRATIONS, migrate_namespace
from app.services.pg_pool import pg_connection, ro_connection
from scripts import repair_market_cache


def _seed_market_database(dsn: str) -> None:
    migrate_namespace(dsn, "market", MARKET_PG_MIGRATIONS)
    with pg_connection(dsn) as conn:
        conn.execute(
            """
            INSERT INTO kline_daily
                (symbol, trade_date, open, high, low, close, volume, amount,
                 source, fallback_reason, updated_at)
            VALUES
                ('000001', '1992-05-04', 1, 1, 1, 1, 1, 1, 'tushare', '', 'now'),
                ('000001', '2026-08-08', 2, 2, 2, 2, 2, 2, 'tushare', '', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO kline_sync_tasks
                (task_id, trigger_mode, trade_date, status, total_symbols,
                 synced_symbols, success_symbols, failed_symbols,
                 started_at, finished_at, message)
            VALUES
                ('bad-task', 'auto', '1992-05-04', 'success', 1, 1, 1, 0, 'now', 'now', ''),
                ('good-task', 'auto', '2026-08-08', 'success', 1, 1, 1, 0, 'now', 'now', '')
            """
        )
        conn.execute(
            """
            INSERT INTO kline_sync_task_details
                (task_id, symbol, status, created_at)
            VALUES
                ('bad-task', '000001', 'success', 'now'),
                ('good-task', '000001', 'success', 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO kline_sync_state
                (id, last_attempt_trade_date, last_success_trade_date, status,
                 symbol_count, total_symbols, synced_symbols, success_symbols,
                 failed_symbols, task_id, trigger_mode, updated_at, message)
            VALUES
                (1, '1992-05-04', '1992-05-04', 'success', 1, 1, 1, 1, 0,
                 'bad-task', 'auto', 'now', 'bad state')
            """
        )
        conn.execute(
            """
            INSERT INTO kline_check_reports (check_time, report_json)
            VALUES
                ('now', '{"trade_date":"1992-05-04"}'),
                ('now', '{"trade_date":"2026-08-08"}')
            """
        )


def _snapshot_market_tables(dsn: str) -> dict[str, list[tuple]]:
    with ro_connection(dsn, dict_rows=False) as conn:
        return {
            "kline_daily": conn.execute(
                "SELECT symbol, trade_date, close FROM kline_daily "
                "ORDER BY symbol, trade_date"
            ).fetchall(),
            "kline_sync_tasks": conn.execute(
                "SELECT task_id, trade_date FROM kline_sync_tasks ORDER BY task_id"
            ).fetchall(),
            "kline_sync_task_details": conn.execute(
                "SELECT task_id, symbol FROM kline_sync_task_details ORDER BY id"
            ).fetchall(),
            "kline_sync_state": conn.execute(
                "SELECT id, last_attempt_trade_date, last_success_trade_date, "
                "status, task_id FROM kline_sync_state ORDER BY id"
            ).fetchall(),
            "kline_check_reports": conn.execute(
                "SELECT id, report_json FROM kline_check_reports ORDER BY id"
            ).fetchall(),
        }


def test_dry_run_reports_without_mutation(pg_dsn: str) -> None:
    _seed_market_database(pg_dsn)
    before = _snapshot_market_tables(pg_dsn)

    report = repair_market_cache.inspect_database(pg_dsn)

    assert report["mode"] == "dry-run"
    assert report["applied"] is False
    assert report["integrity_check"] == "ok"
    assert report["invalid_dates"] == ["1992-05-04"]
    assert report["affected"] == {
        "kline_daily": 1,
        "kline_sync_tasks": 1,
        "kline_sync_task_details": 1,
        "kline_sync_state": 1,
        "kline_check_reports": 1,
    }
    assert _snapshot_market_tables(pg_dsn) == before


def test_apply_creates_backup_and_repairs_transactionally(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    backup_dir = tmp_path / "backups"
    _seed_market_database(pg_dsn)

    report = repair_market_cache.repair_database(pg_dsn, backup_dir)

    backup_path = Path(report["backup_path"])
    assert backup_path.is_file()
    assert backup_path.suffix == ".sql"
    backup_sql = backup_path.read_text(encoding="utf-8")
    assert "1992-05-04" in backup_sql
    assert "2026-08-08" in backup_sql

    assert report["mode"] == "apply"
    assert report["applied"] is True
    assert report["total_affected_rows"] == 0
    assert report["integrity_check"] == "ok"
    assert report["deleted"] == {
        "kline_sync_task_details": 1,
        "kline_sync_tasks": 1,
        "kline_daily": 1,
        "kline_check_reports": 1,
        "kline_sync_state_reset": 1,
    }

    with ro_connection(pg_dsn, dict_rows=False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM kline_daily").fetchone()[0] == 1
        assert (
            conn.execute("SELECT trade_date FROM kline_daily").fetchone()[0]
            == "2026-08-08"
        )
        assert (
            conn.execute("SELECT task_id FROM kline_sync_tasks").fetchone()[0]
            == "good-task"
        )
        assert (
            conn.execute("SELECT task_id FROM kline_sync_task_details").fetchone()[0]
            == "good-task"
        )
        assert conn.execute(
            "SELECT report_json FROM kline_check_reports"
        ).fetchall() == [('{"trade_date":"2026-08-08"}',)]
        state = conn.execute(
            "SELECT last_attempt_trade_date, last_success_trade_date, status, task_id "
            "FROM kline_sync_state"
        ).fetchone()
        assert state == (None, None, "idle", None)


def test_apply_is_idempotent_and_skips_second_backup(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    backup_dir = tmp_path / "backups"
    _seed_market_database(pg_dsn)

    repair_market_cache.repair_database(pg_dsn, backup_dir)
    second = repair_market_cache.repair_database(pg_dsn, backup_dir)

    assert second["applied"] is True
    assert second["total_affected_rows"] == 0
    assert second["backup_path"] is None
    assert len(list(backup_dir.glob("*.sql"))) == 1


def test_backup_failure_prevents_mutation(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_market_database(pg_dsn)
    before = _snapshot_market_tables(pg_dsn)

    def fail_backup(*args, **kwargs):
        raise OSError("backup unavailable")

    monkeypatch.setattr(repair_market_cache, "create_backup", fail_backup)
    with pytest.raises(OSError, match="backup unavailable"):
        repair_market_cache.repair_database(pg_dsn, tmp_path / "backups")

    assert _snapshot_market_tables(pg_dsn) == before


def test_delete_failure_rolls_back_database(
    pg_dsn: str,
    pg_schema: str,
    tmp_path: Path,
) -> None:
    _seed_market_database(pg_dsn)
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            sql.SQL(
                """
                CREATE OR REPLACE FUNCTION {schema}.block_corrupt_delete_fn()
                RETURNS TRIGGER AS $$
                BEGIN
                    IF OLD.trade_date = '1992-05-04' THEN
                        RAISE EXCEPTION 'blocked for rollback test'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN OLD;
                END;
                $$ LANGUAGE plpgsql;

                CREATE TRIGGER block_corrupt_delete
                BEFORE DELETE ON {schema}.kline_daily
                FOR EACH ROW
                EXECUTE FUNCTION {schema}.block_corrupt_delete_fn();
                """
            ).format(schema=sql.Identifier(pg_schema))
        )

    with pytest.raises(
        psycopg.errors.CheckViolation, match="blocked for rollback test"
    ):
        repair_market_cache.repair_database(pg_dsn, tmp_path / "backups")

    with ro_connection(pg_dsn, dict_rows=False) as conn:
        with conn.cursor(row_factory=tuple_row) as cur:
            assert cur.execute("SELECT COUNT(*) FROM kline_daily").fetchone()[0] == 2
            assert (
                cur.execute("SELECT COUNT(*) FROM kline_sync_tasks").fetchone()[0] == 2
            )
            assert (
                cur.execute("SELECT COUNT(*) FROM kline_sync_task_details").fetchone()[
                    0
                ]
                == 2
            )


def test_cli_dry_run_apply_and_min_year_validation(
    pg_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_market_database(pg_dsn)
    backup_dir = tmp_path / "cli_backups"

    rc = repair_market_cache.main(["--dsn", pg_dsn])
    assert rc == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["mode"] == "dry-run"
    assert dry_payload["total_affected_rows"] == 5

    rc_apply = repair_market_cache.main(
        ["--dsn", pg_dsn, "--backup-dir", str(backup_dir), "--apply"]
    )
    assert rc_apply == 0
    apply_payload = json.loads(capsys.readouterr().out)
    assert apply_payload["applied"] is True
    assert apply_payload["total_affected_rows"] == 0
    assert Path(apply_payload["backup_path"]).is_file()

    with pytest.raises(SystemExit):
        repair_market_cache.main(["--dsn", pg_dsn, "--min-year", "1980"])
