"""PostgreSQL 底座（pg_pool / pg_migrations / pg_reader）真实数据库集成测试。"""

from __future__ import annotations

import ast
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import psycopg
import pytest

from app.services.pg_migrations import (
    ALT_PG_MIGRATIONS,
    ALT_PG_SCHEMA_VERSION,
    FUNNEL_PG_MIGRATIONS,
    FUNNEL_PG_SCHEMA_VERSION,
    JOBS_PG_MIGRATIONS,
    JOBS_PG_SCHEMA_VERSION,
    MARKET_PG_MIGRATIONS,
    MARKET_PG_SCHEMA_VERSION,
    PgMigration,
    migrate_all,
    migrate_namespace,
)
from app.services.pg_pool import (
    DEFAULT_DATABASE_URL,
    NAMESPACE_SCHEMAS,
    active_search_path,
    check_pg_readable,
    close_all_pools,
    close_pool,
    get_pool,
    pg_connection,
    redact_dsn,
    resolve_database_url,
    resolve_schema,
    ro_connection,
)
from app.services.pg_reader import (
    available_columns,
    open_readonly,
    query_frame,
    resolve_dsn,
    table_exists,
)

EXPECTED_TABLES: set[str] = {
    # funnel (11)
    "funnel_state",
    "funnel_state_history",
    "strategy_profiles",
    "notice_state",
    "kv_store",
    "custom_strategies",
    "paper_positions",
    "paper_trades",
    "agent_tasks",
    "agent_monitor_config",
    "agent_monitor_messages",
    # market (20)
    "kline_daily",
    "kline_stats_cache",
    "kline_sync_state",
    "kline_sync_tasks",
    "kline_sync_task_details",
    "kline_check_reports",
    "symbol_names",
    "kline_daily_extras",
    "moneyflow_daily",
    "market_capital_flow",
    "index_daily",
    "kline_minute",
    "enrichment_sync_state",
    "limit_board_daily",
    "limit_ladder_daily",
    "dragon_tiger_daily",
    "dragon_tiger_seat_daily",
    "hot_money_seat",
    "hsgt_top10_daily",
    "market_sentiment_daily",
    # jobs (1)
    "jobs",
    # alt (2)
    "alt_sentiment_raw",
    "alt_sentiment_daily",
}

EXPECTED_INDEXES: set[str] = {
    # funnel (4)
    "idx_agent_tasks_type",
    "idx_agent_tasks_created",
    "idx_monitor_messages_created",
    "idx_funnel_history_date",
    # market (11: dropped redundant idx_kline_symbol_date, added extras/moneyflow date)
    "idx_kline_sync_tasks_started_at",
    "idx_kline_sync_task_details_task_id",
    "idx_kline_daily_trade_date",
    "idx_daily_extras_date",
    "idx_moneyflow_date",
    "idx_check_reports_time",
    "idx_kline_minute_symbol_date",
    "idx_limit_board_date_limit",
    "idx_limit_board_date_times",
    "idx_dragon_tiger_date",
    "idx_dragon_seat_date",
    # jobs (2)
    "idx_jobs_kind_status",
    "idx_jobs_created_at",
    # alt (3)
    "idx_alt_raw_symbol_date",
    "idx_alt_raw_as_of",
    "idx_alt_daily_date",
}

KEY_DOUBLE_PRECISION_COLUMNS: dict[str, set[str]] = {
    "paper_positions": {
        "cost_price",
        "current_price",
        "close_price",
        "buy_fee",
        "sell_fee",
    },
    "paper_trades": {"price", "fee"},
    "kline_daily": {"open", "high", "low", "close", "volume", "amount"},
    "kline_daily_extras": {
        "pe_ttm",
        "pb",
        "ps_ttm",
        "turnover_rate",
        "turnover_rate_f",
        "volume_ratio",
        "total_mv",
        "circ_mv",
        "up_limit",
        "down_limit",
        "adj_factor",
    },
    "moneyflow_daily": {
        "buy_sm_amount",
        "sell_sm_amount",
        "buy_md_amount",
        "sell_md_amount",
        "buy_lg_amount",
        "sell_lg_amount",
        "buy_elg_amount",
        "sell_elg_amount",
        "net_mf_amount",
    },
    "market_capital_flow": {"hgt", "sgt", "north_money", "south_money"},
    "index_daily": {
        "open",
        "high",
        "low",
        "close",
        "pre_close",
        "change",
        "pct_chg",
        "volume",
        "amount",
    },
    "kline_minute": {"open", "high", "low", "close", "volume", "amount"},
    "limit_board_daily": {
        "fd_amount",
        "amount",
        "limit_amount",
        "turnover_ratio",
        "float_mv",
        "total_mv",
        "close",
        "pct_chg",
    },
    "limit_ladder_daily": {
        "fd_amount_sum",
        "amount_sum",
        "avg_open_times",
        "promotion_ratio",
    },
    "dragon_tiger_daily": {
        "close",
        "pct_change",
        "turnover_rate",
        "amount",
        "l_buy",
        "l_sell",
        "l_amount",
        "net_amount",
        "net_rate",
        "amount_rate",
        "float_values",
    },
    "dragon_tiger_seat_daily": {
        "buy_amount",
        "buy_rate",
        "sell_amount",
        "sell_rate",
        "net_amount",
    },
    "hsgt_top10_daily": {
        "close",
        "change",
        "amount",
        "net_amount",
        "buy_amount",
        "sell_amount",
    },
    "market_sentiment_daily": {
        "sentiment_score",
        "broken_board_rate",
        "promotion_rate",
    },
    "alt_sentiment_daily": {"alt_attention_score"},
}

IDENTITY_COLUMNS: set[tuple[str, str]] = {
    ("strategy_profiles", "id"),
    ("agent_tasks", "id"),
    ("agent_monitor_messages", "id"),
    ("kline_sync_task_details", "id"),
    ("kline_check_reports", "id"),
    ("alt_sentiment_raw", "id"),
    ("jobs", "seq"),
}


# ─── Migrations ───


def test_migrate_all_creates_all_34_tables_indexes_and_double_precision(
    pg_dsn: str,
    pg_schema: str,
) -> None:
    versions = migrate_all(pg_dsn)
    assert versions == {
        "funnel": FUNNEL_PG_SCHEMA_VERSION,
        "market": MARKET_PG_SCHEMA_VERSION,
        "jobs": JOBS_PG_SCHEMA_VERSION,
        "alt": ALT_PG_SCHEMA_VERSION,
    }
    assert versions == {"funnel": 4, "market": 5, "jobs": 1, "alt": 1}

    with ro_connection(pg_dsn) as conn:
        table_rows = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = %s",
            (pg_schema,),
        ).fetchall()
        actual_tables = {row["tablename"] for row in table_rows}
        assert len(EXPECTED_TABLES) == 34
        assert EXPECTED_TABLES <= actual_tables
        assert "schema_migrations" in actual_tables

        index_rows = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = %s",
            (pg_schema,),
        ).fetchall()
        actual_indexes = {row["indexname"] for row in index_rows}
        assert EXPECTED_INDEXES <= actual_indexes
        assert "idx_kline_symbol_date" not in actual_indexes

        # Zero 32-bit REAL columns anywhere in the schema.
        real_cols = conn.execute(
            """
            SELECT table_name, column_name
            FROM information_schema.columns
            WHERE table_schema = %s AND data_type = 'real'
            """,
            (pg_schema,),
        ).fetchall()
        assert real_cols == []

        # Every floating-point column across all tables must be DOUBLE PRECISION.
        col_rows = conn.execute(
            """
            SELECT table_name, column_name, data_type, is_identity, identity_generation
            FROM information_schema.columns
            WHERE table_schema = %s
            """,
            (pg_schema,),
        ).fetchall()
        col_types = {
            (row["table_name"], row["column_name"]): row["data_type"]
            for row in col_rows
        }
        for table, cols in KEY_DOUBLE_PRECISION_COLUMNS.items():
            for col in cols:
                assert col_types[(table, col)] == "double precision", (
                    f"{table}.{col} expected double precision, got {col_types.get((table, col))}"
                )

        # Verify all 6 identity PKs + jobs.seq use BIGINT GENERATED BY DEFAULT AS IDENTITY.
        identity_map = {
            (row["table_name"], row["column_name"]): (
                row["data_type"],
                row["is_identity"],
                row["identity_generation"],
            )
            for row in col_rows
        }
        for pair in IDENTITY_COLUMNS:
            assert identity_map[pair] == ("bigint", "YES", "BY DEFAULT"), (
                f"{pair} unexpected identity metadata: {identity_map.get(pair)}"
            )


def test_identity_defaults_and_agent_shanghai_defaults_work(pg_dsn: str) -> None:
    migrate_all(pg_dsn)
    with pg_connection(pg_dsn) as conn:
        # Auto-generated and explicit IDs both work on GENERATED BY DEFAULT AS IDENTITY.
        row_auto = conn.execute(
            """
            INSERT INTO agent_tasks (task_type, trigger, status, started_at)
            VALUES (%s, %s, %s, %s)
            RETURNING id, created_at
            """,
            ("daily_review", "scheduled", "running", "2026-01-05T15:30:00+08:00"),
        ).fetchone()
        assert row_auto is not None
        assert int(row_auto["id"]) >= 1
        assert row_auto["created_at"]

        row_explicit = conn.execute(
            """
            INSERT INTO strategy_profiles (id, name, config_json, is_active, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id
            """,
            (42, "imported", "{}", 1, "2026-01-05T15:30:00+08:00"),
        ).fetchone()
        assert row_explicit is not None
        assert int(row_explicit["id"]) == 42

        # jobs.seq auto-increments to break created_at ties.
        j1 = conn.execute(
            """
            INSERT INTO jobs (id, kind, status, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING seq
            """,
            (
                "job-1",
                "sync",
                "queued",
                "2026-01-05T15:30:00+08:00",
                "2026-01-05T15:30:00+08:00",
            ),
        ).fetchone()
        j2 = conn.execute(
            """
            INSERT INTO jobs (id, kind, status, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING seq
            """,
            (
                "job-2",
                "sync",
                "queued",
                "2026-01-05T15:30:00+08:00",
                "2026-01-05T15:30:00+08:00",
            ),
        ).fetchone()
        assert j1 is not None and j2 is not None
        assert int(j2["seq"]) > int(j1["seq"])

        # agent_monitor_config default updated_at works.
        cfg = conn.execute(
            """
            INSERT INTO agent_monitor_config (id, system_prompt)
            VALUES (1, 'prompt')
            RETURNING updated_at
            """
        ).fetchone()
        assert cfg is not None and cfg["updated_at"]


def test_migrate_all_is_idempotent(pg_dsn: str) -> None:
    first = migrate_all(pg_dsn)
    with ro_connection(pg_dsn) as conn:
        count_before = conn.execute(
            "SELECT COUNT(*) AS c FROM schema_migrations"
        ).fetchone()

    second = migrate_all(pg_dsn)
    with ro_connection(pg_dsn) as conn:
        count_after = conn.execute(
            "SELECT COUNT(*) AS c FROM schema_migrations"
        ).fetchone()

    assert first == second
    assert count_before == count_after
    assert count_after is not None and int(count_after["c"]) == (
        len(FUNNEL_PG_MIGRATIONS)
        + len(MARKET_PG_MIGRATIONS)
        + len(JOBS_PG_MIGRATIONS)
        + len(ALT_PG_MIGRATIONS)
    )


def test_incremental_funnel_v1_to_v4_backfills_hot_stocks_updated_at(
    pg_dsn: str,
) -> None:
    assert migrate_namespace(pg_dsn, "funnel", FUNNEL_PG_MIGRATIONS[:1]) == 1
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            """
            INSERT INTO funnel_state
                (id, trade_date, entries_json, hot_concepts_json, hot_stocks_json, updated_at, frozen)
            VALUES (1, '2026-01-05', '{}', '[]', '[]', '2026-01-05T16:00:00+08:00', 0)
            """
        )

    assert migrate_namespace(pg_dsn, "funnel", FUNNEL_PG_MIGRATIONS) == 4
    with ro_connection(pg_dsn) as conn:
        row = conn.execute(
            "SELECT hot_stocks_updated_at FROM funnel_state WHERE id = 1"
        ).fetchone()
        assert row is not None
        assert row["hot_stocks_updated_at"] == "2026-01-05T16:00:00+08:00"
        assert table_exists(conn, "agent_tasks")
        assert table_exists(conn, "funnel_state_history")


def test_incremental_market_v4_to_v5_drops_redundant_index_and_adds_cache(
    pg_dsn: str,
    pg_schema: str,
) -> None:
    assert migrate_namespace(pg_dsn, "market", MARKET_PG_MIGRATIONS[:4]) == 4
    with ro_connection(pg_dsn) as conn:
        before_indexes = {
            row["indexname"]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = %s",
                (pg_schema,),
            ).fetchall()
        }
        assert "idx_kline_symbol_date" in before_indexes
        assert table_exists(conn, "kline_stats_cache") is False

    assert migrate_namespace(pg_dsn, "market", MARKET_PG_MIGRATIONS) == 5
    with ro_connection(pg_dsn) as conn:
        after_indexes = {
            row["indexname"]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = %s",
                (pg_schema,),
            ).fetchall()
        }
        assert "idx_kline_symbol_date" not in after_indexes
        assert "idx_daily_extras_date" in after_indexes
        assert "idx_moneyflow_date" in after_indexes
        assert table_exists(conn, "kline_stats_cache") is True


def test_concurrent_migrate_all_with_8_threads_has_zero_errors(
    pg_dsn: str,
) -> None:
    def _run(_: int) -> dict[str, int]:
        return migrate_all(pg_dsn)

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(_run, range(8)))

    expected = {"funnel": 4, "market": 5, "jobs": 1, "alt": 1}
    assert results == [expected] * 8


def test_future_schema_version_raises_runtime_error(pg_dsn: str) -> None:
    migrate_namespace(pg_dsn, "funnel", FUNNEL_PG_MIGRATIONS)
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            """
            INSERT INTO schema_migrations (namespace, version, description, applied_at)
            VALUES (%s, %s, %s, %s)
            """,
            ("funnel", 999, "future version", "2026-01-05T16:00:00+08:00"),
        )

    with pytest.raises(RuntimeError, match="newer"):
        migrate_namespace(pg_dsn, "funnel", FUNNEL_PG_MIGRATIONS)


def test_failed_migration_rolls_back_atomically(pg_dsn: str) -> None:
    def _boom(conn: psycopg.Connection) -> None:
        conn.execute("CREATE TABLE should_not_exist (id INTEGER PRIMARY KEY)")
        raise RuntimeError("simulated ddl failure")

    broken = (PgMigration(1, "broken migration", _boom),)
    with pytest.raises(RuntimeError, match="simulated ddl failure"):
        migrate_namespace(pg_dsn, "jobs", broken)

    with ro_connection(pg_dsn) as conn:
        assert table_exists(conn, "should_not_exist") is False
        assert table_exists(conn, "jobs") is False


# ─── pg_pool ───


def test_resolve_schema_and_search_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALPHA_PG_SCHEMA", raising=False)
    for ns, expected in NAMESPACE_SCHEMAS.items():
        assert resolve_schema(ns) == expected
    assert active_search_path() == "market,funnel,jobs,alt,public"

    with pytest.raises(KeyError):
        resolve_schema("nonexistent")

    monkeypatch.setenv("ALPHA_PG_SCHEMA", "test_iso_01")
    assert resolve_schema("market") == "test_iso_01"
    assert resolve_schema("meta") == "test_iso_01"
    assert active_search_path() == "test_iso_01,public"

    monkeypatch.setenv("ALPHA_PG_SCHEMA", "bad; DROP TABLE users;--")
    with pytest.raises(ValueError):
        resolve_schema("market")
    with pytest.raises(ValueError):
        active_search_path()


def test_resolve_database_url_and_redact_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert resolve_database_url() == DEFAULT_DATABASE_URL
    assert resolve_database_url(Path("data/market_kline.db")) == DEFAULT_DATABASE_URL
    assert resolve_database_url("data/funnel_state.db") == DEFAULT_DATABASE_URL

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db:5432/prod")
    assert resolve_database_url() == "postgresql://u:p@db:5432/prod"
    assert resolve_database_url(Path("data/jobs.db")) == "postgresql://u:p@db:5432/prod"
    assert (
        resolve_database_url("postgres://custom@127.0.0.1:5432/x")
        == "postgres://custom@127.0.0.1:5432/x"
    )

    assert (
        redact_dsn("postgresql://alpha:s3cr3t@127.0.0.1:5432/alpha?sslmode=disable")
        == "postgresql://alpha:***@127.0.0.1:5432/alpha?sslmode=disable"
    )
    assert (
        redact_dsn("postgresql://alpha@127.0.0.1:5432/alpha")
        == "postgresql://alpha@127.0.0.1:5432/alpha"
    )
    assert (
        redact_dsn("postgresql://alpha:pw@[::1]:5432/alpha")
        == "postgresql://alpha:***@[::1]:5432/alpha"
    )
    assert (
        redact_dsn("postgresql://127.0.0.1:5432/alpha?password=secret&sslmode=prefer")
        == "postgresql://127.0.0.1:5432/alpha?password=***&sslmode=prefer"
    )
    assert (
        redact_dsn("host=127.0.0.1 user=alpha password=secret dbname=alpha")
        == "host=127.0.0.1 user=alpha password=*** dbname=alpha"
    )


def test_pg_connection_commits_and_rolls_back_on_exception(pg_dsn: str) -> None:
    migrate_namespace(pg_dsn, "funnel", FUNNEL_PG_MIGRATIONS)

    with pg_connection(pg_dsn) as conn:
        conn.execute(
            """
            INSERT INTO kv_store (key, value_json, updated_at)
            VALUES (%s, %s, %s)
            """,
            ("committed", '{"ok": true}', "2026-01-05T16:00:00+08:00"),
        )

    with pytest.raises(RuntimeError, match="boom"):
        with pg_connection(pg_dsn) as conn:
            conn.execute(
                """
                INSERT INTO kv_store (key, value_json, updated_at)
                VALUES (%s, %s, %s)
                """,
                ("rolled_back", '{"ok": false}', "2026-01-05T16:00:00+08:00"),
            )
            raise RuntimeError("boom")

    with ro_connection(pg_dsn) as conn:
        rows = conn.execute("SELECT key FROM kv_store ORDER BY key").fetchall()
    assert [row["key"] for row in rows] == ["committed"]


def test_ro_connection_rejects_writes_and_recovers_after_missing_table(
    pg_dsn: str,
) -> None:
    migrate_namespace(pg_dsn, "funnel", FUNNEL_PG_MIGRATIONS)

    with ro_connection(pg_dsn) as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute(
                """
                INSERT INTO kv_store (key, value_json, updated_at)
                VALUES ('k', '{}', 'now')
                """
            )
        # Missing-table query in autocommit mode must not wedge the connection.
        with pytest.raises(psycopg.errors.UndefinedTable):
            conn.execute("SELECT 1 FROM definitely_missing_table_xyz")
        row = conn.execute("SELECT 1 AS alive").fetchone()
        assert row is not None and row["alive"] == 1


def test_check_pg_readable_and_pool_lifecycle(pg_dsn: str) -> None:
    ok_result = check_pg_readable(pg_dsn, timeout_seconds=2.0)
    assert ok_result["ok"] is True
    assert ok_result["error"] == ""
    assert ok_result["latency_ms"] >= 0.0
    assert ok_result["dsn"] == redact_dsn(pg_dsn)

    bad_dsn = "postgresql://alpha:topsecret@127.0.0.1:1/nonexistent_db"
    bad_result = check_pg_readable(bad_dsn, timeout_seconds=1.0)
    assert bad_result["ok"] is False
    assert bad_result["error"] != ""
    assert "topsecret" not in bad_result["dsn"]
    assert "***" in bad_result["dsn"]

    pool_a = get_pool(pg_dsn)
    assert not pool_a.closed
    close_pool(pg_dsn)
    assert pool_a.closed

    pool_b = get_pool(pg_dsn)
    assert pool_b is not pool_a
    assert not pool_b.closed
    close_all_pools()
    assert pool_b.closed


# ─── pg_reader ───


def test_pg_reader_query_frame_table_exists_and_available_columns(
    pg_dsn: str,
    pg_schema: str,
) -> None:
    migrate_namespace(pg_dsn, "market", MARKET_PG_MIGRATIONS)
    assert resolve_dsn(pg_dsn) == pg_dsn
    assert resolve_dsn(Path("data/market_kline.db")) == pg_dsn

    with pg_connection(pg_dsn) as conn:
        conn.execute(
            """
            INSERT INTO kline_daily
                (symbol, trade_date, open, high, low, close, volume, amount, source, fallback_reason, updated_at)
            VALUES
                ('600519', '2026-01-05', 1500.125, 1520.5, 1495.0, 1518.75, 10000.0, 15187500.0, 'tushare', '', '2026-01-05T16:00:00')
            """
        )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")

        # 1) Query via dict_row connection
        with open_readonly(pg_dsn, dict_rows=True) as conn:
            assert table_exists(conn, "kline_daily") is True
            assert table_exists(conn, f"{pg_schema}.kline_daily") is True
            assert table_exists(conn, "no_such_table") is False
            assert table_exists(conn, "bad;name") is False

            cols = available_columns(conn, "kline_daily")
            assert {
                "symbol",
                "trade_date",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "amount",
                "source",
                "fallback_reason",
                "updated_at",
            } == cols
            assert available_columns(conn, "no_such_table") == set()

            df_dict = query_frame(
                conn,
                "SELECT symbol, trade_date, close FROM kline_daily WHERE symbol = %s",
                ("600519",),
            )
            df_empty = query_frame(
                conn,
                "SELECT symbol, close FROM kline_daily WHERE symbol = %s",
                ("000000",),
            )

        # 2) Query via tuple_row connection
        with open_readonly(pg_dsn, dict_rows=False) as conn_tuple:
            assert table_exists(conn_tuple, "kline_daily") is True
            assert "close" in available_columns(conn_tuple, "kline_daily")
            df_tuple = query_frame(
                conn_tuple,
                "SELECT symbol, trade_date, close FROM kline_daily WHERE symbol = %s",
                ("600519",),
            )

        # 3) Query directly via DSN string
        df_dsn = query_frame(
            pg_dsn,
            "SELECT symbol, close FROM kline_daily WHERE trade_date = %s",
            ("2026-01-05",),
        )

    sqlalchemy_warnings = [w for w in caught if "sqlalchemy" in str(w.message).lower()]
    assert sqlalchemy_warnings == []

    for df in (df_dict, df_tuple):
        assert isinstance(df, pd.DataFrame)
        assert list(df.columns) == ["symbol", "trade_date", "close"]
        assert len(df) == 1
        assert df.iloc[0]["symbol"] == "600519"
        assert float(df.iloc[0]["close"]) == pytest.approx(1518.75)

    assert list(df_empty.columns) == ["symbol", "close"]
    assert df_empty.empty
    assert len(df_dsn) == 1
    assert float(df_dsn.iloc[0]["close"]) == pytest.approx(1518.75)


# ─── Architecture Guard ───


def test_app_and_strategy_have_zero_sqlite3_imports() -> None:
    """架构守卫：扫描 app/ 与 strategy/ 全部源码，严禁回退引入 sqlite3。"""
    repo_root = Path(__file__).resolve().parents[1]
    assert not (repo_root / "app" / "services" / "sqlite_migrations.py").exists()

    offenders: list[str] = []
    for base in (repo_root / "app", repo_root / "strategy"):
        for py_file in sorted(base.rglob("*.py")):
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    if any(
                        alias.name == "sqlite3" or alias.name.startswith("sqlite3.")
                        for alias in node.names
                    ):
                        offenders.append(
                            f"{py_file.relative_to(repo_root)}:{node.lineno}"
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "sqlite3" or mod.startswith("sqlite3."):
                        offenders.append(
                            f"{py_file.relative_to(repo_root)}:{node.lineno}"
                        )

    assert offenders == [], f"Unexpected sqlite3 imports found: {offenders}"
