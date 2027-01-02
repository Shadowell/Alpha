from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3

from psycopg import sql
import pytest

from app.services.pg_pool import pg_connection, ro_connection
from scripts import migrate_sqlite_to_pg as mig

_FUNNEL_SQLITE_SCHEMA = """
CREATE TABLE funnel_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    trade_date TEXT NOT NULL,
    entries_json TEXT NOT NULL,
    hot_concepts_json TEXT NOT NULL,
    hot_stocks_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    frozen INTEGER NOT NULL DEFAULT 0,
    hot_stocks_updated_at TEXT
);
CREATE TABLE strategy_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    config_json TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE notice_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    trade_date TEXT NOT NULL,
    entries_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    llm_enabled INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT ''
);
CREATE TABLE kv_store (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE custom_strategies (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    rules_json TEXT NOT NULL,
    is_builtin INTEGER NOT NULL DEFAULT 0,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE paper_positions (
    id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT 'long',
    qty INTEGER NOT NULL,
    cost_price REAL NOT NULL,
    current_price REAL NOT NULL DEFAULT 0,
    opened_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    closed_at TEXT,
    close_price REAL,
    buy_fee REAL NOT NULL DEFAULT 0,
    sell_fee REAL NOT NULL DEFAULT 0,
    note TEXT DEFAULT ''
);
CREATE TABLE paper_trades (
    id TEXT PRIMARY KEY,
    position_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    qty INTEGER NOT NULL,
    price REAL NOT NULL,
    fee REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    note TEXT DEFAULT ''
);
CREATE TABLE agent_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_type TEXT NOT NULL,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    input_summary TEXT,
    output_summary TEXT,
    observations TEXT,
    tool_calls TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    elapsed_ms INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE agent_monitor_config (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    system_prompt TEXT NOT NULL,
    interval_minutes INTEGER NOT NULL DEFAULT 10,
    enabled INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE agent_monitor_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'scheduled',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""

_MARKET_SQLITE_SCHEMA = """
CREATE TABLE kline_daily (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    amount REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'unknown',
    fallback_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);
CREATE TABLE kline_sync_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    last_attempt_trade_date TEXT,
    last_success_trade_date TEXT,
    status TEXT NOT NULL,
    symbol_count INTEGER NOT NULL DEFAULT 0,
    total_symbols INTEGER NOT NULL DEFAULT 0,
    synced_symbols INTEGER NOT NULL DEFAULT 0,
    success_symbols INTEGER NOT NULL DEFAULT 0,
    failed_symbols INTEGER NOT NULL DEFAULT 0,
    task_id TEXT,
    trigger_mode TEXT NOT NULL DEFAULT 'auto',
    updated_at TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT ''
);
CREATE TABLE kline_sync_tasks (
    task_id TEXT PRIMARY KEY,
    trigger_mode TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    status TEXT NOT NULL,
    total_symbols INTEGER NOT NULL DEFAULT 0,
    synced_symbols INTEGER NOT NULL DEFAULT 0,
    success_symbols INTEGER NOT NULL DEFAULT 0,
    failed_symbols INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    message TEXT NOT NULL DEFAULT ''
);
CREATE TABLE kline_sync_task_details (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    status TEXT NOT NULL,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    data_source TEXT NOT NULL DEFAULT '',
    fallback_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE kline_check_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_time TEXT NOT NULL,
    report_json TEXT NOT NULL
);
CREATE TABLE symbol_names (
    symbol TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE kline_daily_extras (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    pe_ttm REAL,
    pb REAL,
    ps_ttm REAL,
    turnover_rate REAL,
    turnover_rate_f REAL,
    volume_ratio REAL,
    total_mv REAL,
    circ_mv REAL,
    up_limit REAL,
    down_limit REAL,
    adj_factor REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);
CREATE TABLE moneyflow_daily (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    buy_sm_amount REAL,
    sell_sm_amount REAL,
    buy_md_amount REAL,
    sell_md_amount REAL,
    buy_lg_amount REAL,
    sell_lg_amount REAL,
    buy_elg_amount REAL,
    sell_elg_amount REAL,
    net_mf_amount REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);
CREATE TABLE market_capital_flow (
    trade_date TEXT PRIMARY KEY,
    hgt REAL,
    sgt REAL,
    north_money REAL,
    south_money REAL,
    updated_at TEXT NOT NULL
);
CREATE TABLE index_daily (
    ts_code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    pre_close REAL,
    change REAL,
    pct_chg REAL,
    volume REAL,
    amount REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ts_code, trade_date)
);
CREATE TABLE kline_minute (
    symbol TEXT NOT NULL,
    bar_time TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    amount REAL,
    source TEXT NOT NULL DEFAULT 'tushare',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, bar_time)
);
CREATE TABLE enrichment_sync_state (
    dataset TEXT PRIMARY KEY,
    trade_date TEXT,
    status TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE limit_board_daily (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    ts_code TEXT,
    name TEXT,
    industry TEXT,
    limit_flag TEXT,
    first_time TEXT,
    last_time TEXT,
    open_times INTEGER,
    limit_times INTEGER,
    up_stat TEXT,
    fd_amount REAL,
    amount REAL,
    limit_amount REAL,
    turnover_ratio REAL,
    float_mv REAL,
    total_mv REAL,
    close REAL,
    pct_chg REAL,
    board_type TEXT,
    theme TEXT,
    limit_reason TEXT,
    source TEXT NOT NULL DEFAULT 'tushare.limit_list_d',
    synced_at TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);
CREATE TABLE limit_ladder_daily (
    trade_date TEXT NOT NULL,
    ladder_level INTEGER NOT NULL,
    stock_count INTEGER NOT NULL DEFAULT 0,
    symbols_json TEXT NOT NULL DEFAULT '[]',
    fd_amount_sum REAL,
    amount_sum REAL,
    avg_open_times REAL,
    prev_level_count INTEGER,
    promotion_ratio REAL,
    source TEXT NOT NULL DEFAULT 'limit_list_d',
    synced_at TEXT NOT NULL,
    PRIMARY KEY (trade_date, ladder_level)
);
CREATE TABLE dragon_tiger_daily (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    ts_code TEXT,
    name TEXT,
    close REAL,
    pct_change REAL,
    turnover_rate REAL,
    amount REAL,
    l_buy REAL,
    l_sell REAL,
    l_amount REAL,
    net_amount REAL,
    net_rate REAL,
    amount_rate REAL,
    float_values REAL,
    source TEXT NOT NULL DEFAULT 'tushare.top_list',
    synced_at TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date, reason)
);
CREATE TABLE dragon_tiger_seat_daily (
    trade_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    seat_name TEXT NOT NULL,
    side TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    ts_code TEXT,
    stock_name TEXT,
    buy_amount REAL,
    buy_rate REAL,
    sell_amount REAL,
    sell_rate REAL,
    net_amount REAL,
    seat_count INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'tushare.top_inst',
    synced_at TEXT NOT NULL,
    PRIMARY KEY (trade_date, symbol, seat_name, side, reason)
);
CREATE TABLE hot_money_seat (
    seat_name TEXT NOT NULL,
    org_code TEXT NOT NULL DEFAULT '',
    category TEXT,
    description TEXT,
    orgs_json TEXT NOT NULL DEFAULT '[]',
    appear_count INTEGER NOT NULL DEFAULT 0,
    last_trade_date TEXT,
    source TEXT NOT NULL DEFAULT 'tushare.hm_list',
    synced_at TEXT NOT NULL,
    PRIMARY KEY (seat_name, org_code)
);
CREATE TABLE hsgt_top10_daily (
    trade_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    market_type TEXT NOT NULL,
    ts_code TEXT,
    name TEXT,
    close REAL,
    change REAL,
    rank_no INTEGER,
    amount REAL,
    net_amount REAL,
    buy_amount REAL,
    sell_amount REAL,
    source TEXT NOT NULL DEFAULT 'tushare.hsgt_top10',
    synced_at TEXT NOT NULL,
    PRIMARY KEY (trade_date, symbol, market_type)
);
CREATE TABLE market_sentiment_daily (
    trade_date TEXT PRIMARY KEY,
    sentiment_score REAL,
    regime TEXT,
    limit_up_count INTEGER,
    limit_down_count INTEGER,
    broken_board_rate REAL,
    max_board_height INTEGER,
    first_board_count INTEGER,
    continuation_count INTEGER,
    promotion_rate REAL,
    payload_json TEXT,
    updated_at TEXT NOT NULL
);
"""

_JOBS_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    dedupe_key  TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL,
    progress    TEXT NOT NULL DEFAULT '{}',
    params      TEXT NOT NULL DEFAULT '{}',
    result      TEXT,
    error       TEXT,
    request_id  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_kind_status ON jobs(kind, status);
CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at DESC);
"""

_ALT_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS alt_sentiment_raw (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    symbol TEXT NOT NULL,
    external_id TEXT,
    event_time TEXT,
    as_of_time TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    title TEXT,
    text TEXT,
    url TEXT,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    meta_json TEXT NOT NULL DEFAULT '{}',
    fetched_at TEXT,
    content_hash TEXT NOT NULL,
    UNIQUE(source, symbol, content_hash)
);
CREATE TABLE IF NOT EXISTS alt_sentiment_daily (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    as_of_time TEXT NOT NULL,
    first_seen_as_of TEXT,
    values_json TEXT NOT NULL DEFAULT '{}',
    availability_json TEXT NOT NULL DEFAULT '{}',
    sources_json TEXT NOT NULL DEFAULT '[]',
    alt_attention_score REAL,
    record_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    notes_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_full_sqlite_fixture(
    source_dir: Path,
    *,
    kline_rows_per_year: int = 800,
) -> dict[str, Path]:
    """在临时目录构造全部 4 个 SQLite 源库（覆盖 32 表、NUL 字节、NaN/Inf、自增 ID、批量 K 线）。"""
    source_dir.mkdir(parents=True, exist_ok=True)

    # 1. funnel_state.db (10 tables)
    funnel_db = source_dir / "funnel_state.db"
    with sqlite3.connect(funnel_db) as conn:
        conn.executescript(_FUNNEL_SQLITE_SCHEMA)
        conn.execute(
            """
            INSERT INTO funnel_state
                (id, trade_date, entries_json, hot_concepts_json, hot_stocks_json,
                 updated_at, frozen, hot_stocks_updated_at)
            VALUES (1, '2026-04-17', '{"count": 2, "items": ["600519", "000001"]}',
                    '["AI算力", "低空经济"]', '[{"symbol": "600519"}]',
                    '2026-04-17T15:30:00+08:00', 0, '2026-04-17T15:25:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO strategy_profiles (id, name, config_json, is_active, updated_at)
            VALUES
                (10, '动量主线', '{"top_k": 20}', 1, '2026-04-17T15:00:00+08:00'),
                (25, '保守防守', '{"top_k": 5}', 0, '2026-04-17T15:05:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO notice_state
                (id, trade_date, entries_json, updated_at, llm_enabled, source)
            VALUES (1, '2026-04-17', '[{"title": "业绩预增"}]',
                    '2026-04-17T16:00:00+08:00', 1, 'cninfo')
            """
        )
        conn.execute(
            """
            INSERT INTO kv_store (key, value_json, updated_at)
            VALUES
                ('alpha.config', '{"env": "prod", "note": "clean"}', '2026-04-17T15:00:00+08:00'),
                ('dirty.nul', ?, '2026-04-17T15:01:00+08:00')
            """,
            ('{"msg": "before\x00after"}',),
        )
        conn.execute(
            """
            INSERT INTO custom_strategies
                (id, name, description, rules_json, is_builtin, is_default, created_at, updated_at)
            VALUES
                ('strat-1', '首板精选', '过滤ST与一字板', '{"min_score": 0.75}',
                 0, 1, '2026-04-01T09:00:00+08:00', '2026-04-17T15:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO paper_positions
                (id, symbol, name, direction, qty, cost_price, current_price,
                 opened_at, status, closed_at, close_price, buy_fee, sell_fee, note)
            VALUES
                ('pos-1', '600519', '贵州茅台', 'long', 100, 1512.3456, 1588.88,
                 '2026-04-10T10:00:00+08:00', 'open', NULL, ?, 15.12, 0.0, ?),
                ('pos-2', '000001', '平安银行', 'long', 1000, 11.25, 11.80,
                 '2026-04-11T10:00:00+08:00', 'closed', '2026-04-15T14:30:00+08:00',
                 'NaN', 5.0, 11.8, 'normal note')
            """,
            (float("inf"), "contains\x00nul"),
        )
        conn.execute(
            """
            INSERT INTO paper_trades
                (id, position_id, symbol, name, action, qty, price, fee, created_at, note)
            VALUES
                ('trd-1', 'pos-1', '600519', '贵州茅台', 'buy', 100, 1512.3456, 15.12,
                 '2026-04-10T10:00:00+08:00', '建仓')
            """
        )
        conn.execute(
            """
            INSERT INTO agent_tasks
                (id, task_type, trigger, status, input_summary, output_summary,
                 observations, tool_calls, error_message, started_at, finished_at,
                 elapsed_ms, created_at)
            VALUES
                (100, 'daily_review', 'scheduled', 'done', ?, 'summary ok',
                 '[]', '[]', NULL, '2026-04-17T15:30:00+08:00',
                 '2026-04-17T15:31:00+08:00', 1200, '2026-04-17T15:30:00+08:00'),
                (105, 'monitor', 'manual', 'done', 'check', 'ok',
                 '[]', '[]', NULL, '2026-04-17T15:35:00+08:00',
                 '2026-04-17T15:35:05+08:00', 500, '2026-04-17T15:35:00+08:00')
            """,
            ("input\x00with\x00nuls",),
        )
        conn.execute(
            """
            INSERT INTO agent_monitor_config
                (id, system_prompt, interval_minutes, enabled, updated_at)
            VALUES (1, '监控盘面异动', 15, 1, '2026-04-17T09:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO agent_monitor_messages (id, content, trigger, created_at)
            VALUES
                (7, '早盘资金净流入', 'scheduled', '2026-04-17T09:40:00+08:00'),
                (12, '午盘板块轮动', 'scheduled', '2026-04-17T13:15:00+08:00')
            """
        )
        conn.commit()

    # 2. market_kline.db (19 tables + 1 legacy ignored table)
    market_db = source_dir / "market_kline.db"
    with sqlite3.connect(market_db) as conn:
        conn.executescript(_MARKET_SQLITE_SCHEMA)
        kline_rows = []
        years = ("2024", "2025", "2026")
        for year in years:
            for idx in range(kline_rows_per_year):
                symbol = f"{idx % 40:06d}"
                month = (idx // 40) % 12 + 1
                day = (idx % 28) + 1
                trade_date = f"{year}-{month:02d}-{day:02d}"
                close_px = round(10.12345 + (idx % 97) * 0.13575, 5)
                amount_val = round(1_250_000.255 + idx * 9876.545, 3)
                kline_rows.append(
                    (
                        symbol,
                        trade_date,
                        close_px - 0.1,
                        close_px + 0.2,
                        close_px - 0.3,
                        close_px,
                        10000.0 + idx * 10.0,
                        amount_val,
                        "tushare",
                        "",
                        f"{year}-12-31T16:00:00+08:00",
                    )
                )
        conn.executemany(
            """
            INSERT OR REPLACE INTO kline_daily
                (symbol, trade_date, open, high, low, close, volume, amount,
                 source, fallback_reason, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            kline_rows,
        )
        conn.execute(
            """
            INSERT INTO kline_sync_state
                (id, last_attempt_trade_date, last_success_trade_date, status,
                 symbol_count, total_symbols, synced_symbols, success_symbols,
                 failed_symbols, task_id, trigger_mode, updated_at, message)
            VALUES (1, '2026-04-17', '2026-04-17', 'success', 40, 40, 40, 40, 0,
                    'sync-1', 'auto', '2026-04-17T16:00:00+08:00', 'ok')
            """
        )
        conn.execute(
            """
            INSERT INTO kline_sync_tasks
                (task_id, trigger_mode, trade_date, status, total_symbols,
                 synced_symbols, success_symbols, failed_symbols,
                 started_at, finished_at, message)
            VALUES ('sync-1', 'auto', '2026-04-17', 'success', 40, 40, 40, 0,
                    '2026-04-17T15:50:00+08:00', '2026-04-17T16:00:00+08:00', 'ok')
            """
        )
        conn.execute(
            """
            INSERT INTO kline_sync_task_details
                (id, task_id, symbol, status, elapsed_ms, error_message,
                 data_source, fallback_reason, created_at)
            VALUES
                (50, 'sync-1', '000001', 'success', 12, '', 'tushare', '', '2026-04-17T15:51:00+08:00'),
                (99, 'sync-1', '000002', 'success', 15, '', 'tushare', '', '2026-04-17T15:52:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO kline_check_reports (id, check_time, report_json)
            VALUES
                (30, '2026-04-16T16:00:00+08:00', '{"ok": true}'),
                (88, '2026-04-17T16:00:00+08:00', ?)
            """,
            ('{"ok": true, "note": "nul\x00cleaned"}',),
        )
        conn.execute(
            "INSERT INTO symbol_names VALUES ('000001', '平安银行', '2026-04-17T16:00:00+08:00')"
        )
        conn.execute(
            """
            INSERT INTO kline_daily_extras
                (symbol, trade_date, pe_ttm, pb, ps_ttm, turnover_rate,
                 turnover_rate_f, volume_ratio, total_mv, circ_mv,
                 up_limit, down_limit, adj_factor, updated_at)
            VALUES ('000001', '2026-04-17', ?, ?, 'NaN', 1.25,
                    1.5, 1.1, 200000000000.0, 190000000000.0,
                    12.5, 10.2, 1.0, '2026-04-17T16:00:00+08:00')
            """,
            (float("inf"), float("-inf")),
        )
        conn.execute(
            """
            INSERT INTO moneyflow_daily
                (symbol, trade_date, buy_sm_amount, sell_sm_amount, net_mf_amount, updated_at)
            VALUES ('000001', '2026-04-17', 100.5, 80.25, 20.25, '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO market_capital_flow
                (trade_date, hgt, sgt, north_money, south_money, updated_at)
            VALUES ('2026-04-17', 12.3, 45.6, 57.9, 10.0, '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO index_daily
                (ts_code, trade_date, open, high, low, close, volume, amount, updated_at)
            VALUES ('000001.SH', '2026-04-17', 3200.0, 3250.0, 3190.0, 3240.5,
                    100000.0, 500000000.0, '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO kline_minute
                (symbol, bar_time, trade_date, open, high, low, close, volume, amount, source, updated_at)
            VALUES ('000001', '2026-04-17 09:35:00', '2026-04-17', 11.2, 11.3, 11.1, 11.25,
                    5000.0, 56250.0, 'tushare', '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO enrichment_sync_state
                (dataset, trade_date, status, row_count, message, updated_at)
            VALUES ('daily_basic', '2026-04-17', 'success', 1, 'ok', '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO limit_board_daily
                (symbol, trade_date, name, limit_flag, limit_times, close, pct_chg, synced_at)
            VALUES ('000001', '2026-04-17', '平安银行', 'U', 2, 12.5, 10.0, '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO limit_ladder_daily
                (trade_date, ladder_level, stock_count, symbols_json, synced_at)
            VALUES ('2026-04-17', 2, 1, '["000001"]', '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO dragon_tiger_daily
                (symbol, trade_date, reason, name, net_amount, synced_at)
            VALUES ('000001', '2026-04-17', '日涨幅偏离值达7%', '平安银行',
                    50000000.0, '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO dragon_tiger_seat_daily
                (trade_date, symbol, seat_name, side, reason, buy_amount, seat_count, synced_at)
            VALUES ('2026-04-17', '000001', '机构专用', 'buy', '日涨幅偏离值达7%',
                    60000000.0, 2, '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO hot_money_seat
                (seat_name, org_code, category, appear_count, last_trade_date, synced_at)
            VALUES ('方新侠', 'ORG01', '顶级游资', 15, '2026-04-17', '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO hsgt_top10_daily
                (trade_date, symbol, market_type, name, rank_no, net_amount, synced_at)
            VALUES ('2026-04-17', '600519', '1', '贵州茅台', 1, 800000000.0, '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO market_sentiment_daily
                (trade_date, sentiment_score, regime, limit_up_count, updated_at)
            VALUES ('2026-04-17', 'NaN', 'heating', 65, '2026-04-17T16:00:00+08:00')
            """
        )
        conn.execute("CREATE TABLE legacy_unused_cache (k TEXT, v TEXT)")
        conn.execute("INSERT INTO legacy_unused_cache VALUES ('old', 'data')")
        conn.commit()

    # 3. jobs.db (1 table, non-contiguous rowid 1, 3, 5)
    jobs_db = source_dir / "jobs.db"
    with sqlite3.connect(jobs_db) as conn:
        conn.executescript(_JOBS_SQLITE_SCHEMA)
        for rowid, jid, status in (
            (1, "job-001", "completed"),
            (3, "job-002", "failed"),
            (5, "job-003", "completed"),
        ):
            conn.execute(
                """
                INSERT INTO jobs
                    (rowid, id, kind, dedupe_key, status, progress, params, result,
                     error, request_id, created_at, updated_at, finished_at)
                VALUES (?, ?, 'kline_sync', '', ?, '{"percent": 100}',
                        '{"days": 30}', '{"ok": true}', NULL, 'req-1',
                        '2026-04-17T15:00:00+08:00', '2026-04-17T15:01:00+08:00',
                        '2026-04-17T15:01:00+08:00')
                """,
                (rowid, jid, status),
            )
        conn.commit()

    # 4. alt_sentiment.db (2 tables)
    alt_db = source_dir / "alt_sentiment.db"
    with sqlite3.connect(alt_db) as conn:
        conn.executescript(_ALT_SQLITE_SCHEMA)
        conn.execute(
            """
            INSERT INTO alt_sentiment_raw
                (id, source, symbol, external_id, event_time, as_of_time, trade_date,
                 title, text, url, metrics_json, meta_json, fetched_at, content_hash)
            VALUES
                (200, 'eastmoney', '000001', 'ext-1', '2026-04-17T10:00:00+08:00',
                 '2026-04-17T10:05:00+08:00', '2026-04-17', '标题', ?,
                 'https://example.invalid/1', '{"likes": 10}', '{}',
                 '2026-04-17T10:05:00+08:00', 'hash-1'),
                (215, 'xueqiu', '600519', 'ext-2', '2026-04-17T11:00:00+08:00',
                 '2026-04-17T11:05:00+08:00', '2026-04-17', '研报', '正常内容',
                 'https://example.invalid/2', '{"likes": 99}', '{}',
                 '2026-04-17T11:05:00+08:00', 'hash-2')
            """,
            ("含NUL\x00文本",),
        )
        conn.execute(
            """
            INSERT INTO alt_sentiment_daily
                (symbol, trade_date, as_of_time, first_seen_as_of, values_json,
                 availability_json, sources_json, alt_attention_score, record_count,
                 status, notes_json, updated_at)
            VALUES
                ('000001', '2026-04-17', '2026-04-17T15:00:00+08:00',
                 '2026-04-17T10:05:00+08:00', '{"buzz": 0.8}', '{"eastmoney": true}',
                 '["eastmoney"]', ?, 1, 'ok', '{}', '2026-04-17T15:00:00+08:00')
            """,
            (float("inf"),),
        )
        conn.commit()

    return {
        "funnel_state.db": funnel_db,
        "market_kline.db": market_db,
        "jobs.db": jobs_db,
        "alt_sentiment.db": alt_db,
    }


def test_full_migration_sanitization_verify_and_identity_sequences(
    pg_dsn: str,
    pg_schema: str,
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "sqlite_data"
    dbs = _create_full_sqlite_fixture(source_dir, kline_rows_per_year=800)
    before_hashes = {name: _sha256(path) for name, path in dbs.items()}

    report = mig.migrate_sqlite_to_pg(
        source_dir=source_dir,
        dsn=pg_dsn,
        batch_size=350,
        verify=True,
    )

    assert report["ok"] is True
    assert report["mode"] == "migrate+verify"
    assert report["migrations"] == {"funnel": 4, "market": 5, "jobs": 1, "alt": 1}
    assert report["databases"]["market_kline.db"]["ignored_source_tables"] == [
        "legacy_unused_cache"
    ]

    # 源 SQLite 文件绝未被改动
    for name, path in dbs.items():
        assert _sha256(path) == before_hashes[name]

    # 大表 kline_daily 导入前卸载并重建了非主键二级索引
    kline_stats = report["tables"]["kline_daily"]
    assert "idx_kline_daily_trade_date" in kline_stats["dropped_indexes"]
    assert "idx_kline_symbol_date" not in kline_stats["dropped_indexes"]
    assert set(kline_stats["rebuilt_indexes"]) == set(kline_stats["dropped_indexes"])

    # 验证清洗统计（NUL 与 NaN/Inf）
    assert report["tables"]["kv_store"]["sanitized_nul_count"] == 1
    assert report["tables"]["paper_positions"]["sanitized_nul_count"] == 1
    assert report["tables"]["paper_positions"]["sanitized_nan_count"] == 2
    assert report["tables"]["agent_tasks"]["sanitized_nul_count"] == 1
    assert report["tables"]["kline_check_reports"]["sanitized_nul_count"] == 1
    assert report["tables"]["kline_daily_extras"]["sanitized_nan_count"] == 3
    assert report["tables"]["market_sentiment_daily"]["sanitized_nan_count"] == 1
    assert report["tables"]["alt_sentiment_raw"]["sanitized_nul_count"] == 1
    assert report["tables"]["alt_sentiment_daily"]["sanitized_nan_count"] == 1

    # 验证三层强校验全部全绿
    verification = report["verification"]
    assert verification["ok"] is True
    assert verification["failures"] == []
    assert len(verification["row_counts"]) == 32
    assert all(entry["ok"] for entry in verification["row_counts"].values())
    assert verification["kline_daily_yearly"]["ok"] is True
    assert verification["kline_daily_yearly"]["years_checked"] == 3
    assert set(verification["state_tables"]) == {
        "funnel_state",
        "kv_store",
        "custom_strategies",
        "paper_positions",
        "paper_trades",
        "jobs",
    }
    assert all(entry["ok"] for entry in verification["state_tables"].values())

    # 验证 PG 实际清洗结果、索引重建与 jobs.seq 顺序保留
    with ro_connection(pg_dsn) as conn:
        kv_row = conn.execute(
            "SELECT value_json FROM kv_store WHERE key = 'dirty.nul'"
        ).fetchone()
        assert kv_row is not None
        assert kv_row["value_json"] == '{"msg": "beforeafter"}'

        extras_row = conn.execute(
            "SELECT pe_ttm, pb, ps_ttm FROM kline_daily_extras "
            "WHERE symbol = '000001' AND trade_date = '2026-04-17'"
        ).fetchone()
        assert extras_row == {"pe_ttm": None, "pb": None, "ps_ttm": None}

        pos_rows = conn.execute(
            "SELECT id, close_price, note FROM paper_positions ORDER BY id"
        ).fetchall()
        assert pos_rows[0]["close_price"] is None
        assert pos_rows[0]["note"] == "containsnul"
        assert pos_rows[1]["close_price"] is None

        job_seqs = [
            int(r["seq"])
            for r in conn.execute("SELECT seq FROM jobs ORDER BY seq").fetchall()
        ]
        assert job_seqs == [1, 3, 5]

        indexes = {
            r["indexname"]
            for r in conn.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = %s AND tablename = 'kline_daily'",
                (pg_schema,),
            ).fetchall()
        }
        assert "idx_kline_daily_trade_date" in indexes
        assert "idx_kline_symbol_date" not in indexes

    # 核心校验：导入后立即往全部 6 张自增主键表与 jobs 写入新行，绝不报主键/序列冲突
    with pg_connection(pg_dsn) as conn:
        sp_id = conn.execute(
            "INSERT INTO strategy_profiles (name, config_json, is_active, updated_at) "
            "VALUES ('new', '{}', 0, '2026-04-18') RETURNING id"
        ).fetchone()["id"]
        assert int(sp_id) == 26

        at_id = conn.execute(
            "INSERT INTO agent_tasks (task_type, trigger, status, started_at) "
            "VALUES ('review', 'manual', 'queued', '2026-04-18') RETURNING id"
        ).fetchone()["id"]
        assert int(at_id) == 106

        msg_id = conn.execute(
            "INSERT INTO agent_monitor_messages (content) "
            "VALUES ('new alert') RETURNING id"
        ).fetchone()["id"]
        assert int(msg_id) == 13

        det_id = conn.execute(
            "INSERT INTO kline_sync_task_details (task_id, symbol, status, created_at) "
            "VALUES ('sync-1', '000003', 'success', '2026-04-18') RETURNING id"
        ).fetchone()["id"]
        assert int(det_id) == 100

        rep_id = conn.execute(
            "INSERT INTO kline_check_reports (check_time, report_json) "
            "VALUES ('2026-04-18', '{}') RETURNING id"
        ).fetchone()["id"]
        assert int(rep_id) == 89

        alt_id = conn.execute(
            "INSERT INTO alt_sentiment_raw "
            "(source, symbol, as_of_time, trade_date, content_hash) "
            "VALUES ('eastmoney', '000001', '2026-04-18', '2026-04-18', 'hash-new') "
            "RETURNING id"
        ).fetchone()["id"]
        assert int(alt_id) == 216

        job_seq = conn.execute(
            "INSERT INTO jobs (id, kind, status, created_at, updated_at) "
            "VALUES ('job-004', 'sync', 'queued', '2026-04-18', '2026-04-18') "
            "RETURNING seq"
        ).fetchone()["seq"]
        assert int(job_seq) == 6


def test_non_empty_protection_truncate_idempotency_and_upsert(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "sqlite_data"
    _create_full_sqlite_fixture(source_dir, kline_rows_per_year=120)

    first = mig.migrate_sqlite_to_pg(source_dir, pg_dsn, batch_size=50, verify=True)
    assert first["ok"] is True

    # 未传 --truncate / --upsert 时必须给出清晰保护错误
    with pytest.raises(RuntimeError, match="already contain data"):
        mig.migrate_sqlite_to_pg(source_dir, pg_dsn, batch_size=50)

    # --truncate 幂等全量重导且校验通过、序列继续有效
    reloaded = mig.migrate_sqlite_to_pg(
        source_dir, pg_dsn, batch_size=50, truncate=True, verify=True
    )
    assert reloaded["ok"] is True
    assert reloaded["verification"]["ok"] is True

    # 更新源 SQLite 后执行 --upsert 合并，再次校验通过
    with sqlite3.connect(source_dir / "funnel_state.db") as conn:
        conn.execute(
            'UPDATE kv_store SET value_json = \'{"env": "updated"}\' '
            "WHERE key = 'alpha.config'"
        )
        conn.execute(
            "INSERT INTO kv_store (key, value_json, updated_at) "
            "VALUES ('extra.key', '{\"v\": 2}', '2026-04-18T09:00:00+08:00')"
        )
        conn.commit()

    upserted = mig.migrate_sqlite_to_pg(
        source_dir,
        pg_dsn,
        batch_size=50,
        upsert=True,
        verify=True,
        tables=["kv_store"],
    )
    assert upserted["ok"] is True
    assert upserted["verification"]["ok"] is True
    with ro_connection(pg_dsn) as conn:
        val = conn.execute(
            "SELECT value_json FROM kv_store WHERE key = 'alpha.config'"
        ).fetchone()
        assert val is not None and val["value_json"] == '{"env": "updated"}'


def test_verify_only_detects_mismatches_and_returns_nonzero_exit_code(
    pg_dsn: str,
    pg_schema: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_dir = tmp_path / "sqlite_data"
    _create_full_sqlite_fixture(source_dir, kline_rows_per_year=80)

    assert (
        mig.main(
            [
                "--source-dir",
                str(source_dir),
                "--dsn",
                pg_dsn,
                "--batch-size",
                "40",
                "--verify",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    # 纯 --verify-only 全绿返回 0
    assert (
        mig.main(["--source-dir", str(source_dir), "--dsn", pg_dsn, "--verify-only"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 1) 篡改 kline_daily 单行 close（行数不变，但按年汇总金额偏差）
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            sql.SQL(
                "UPDATE {}.kline_daily SET close = close + 5.0 "
                "WHERE ctid = (SELECT ctid FROM {}.kline_daily LIMIT 1)"
            ).format(sql.Identifier(pg_schema), sql.Identifier(pg_schema))
        )
    rc_kline = mig.main(
        [
            "--source-dir",
            str(source_dir),
            "--dsn",
            pg_dsn,
            "--verify-only",
            "--tables",
            "kline_daily",
        ]
    )
    assert rc_kline == 1
    payload_kline = json.loads(capsys.readouterr().out)
    assert payload_kline["ok"] is False
    assert payload_kline["verification"]["kline_daily_yearly"]["ok"] is False

    # 2) 篡改状态小表 kv_store JSON 内容（行数不变，但逐行内容不匹配）
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            "UPDATE kv_store SET value_json = '{\"tampered\": true}' "
            "WHERE key = 'alpha.config'"
        )
    rc_state = mig.main(
        [
            "--source-dir",
            str(source_dir),
            "--dsn",
            pg_dsn,
            "--verify-only",
            "--tables",
            "kv_store",
        ]
    )
    assert rc_state == 1
    payload_state = json.loads(capsys.readouterr().out)
    assert payload_state["ok"] is False
    assert payload_state["verification"]["state_tables"]["kv_store"]["ok"] is False
    assert (
        payload_state["verification"]["state_tables"]["kv_store"][
            "value_mismatch_count"
        ]
        == 1
    )

    # 3) 删除一行触发行数不匹配
    with pg_connection(pg_dsn) as conn:
        conn.execute("DELETE FROM jobs WHERE id = 'job-001'")
    rc_count = mig.main(
        [
            "--source-dir",
            str(source_dir),
            "--dsn",
            pg_dsn,
            "--verify-only",
            "--tables",
            "jobs",
        ]
    )
    assert rc_count == 1
    payload_count = json.loads(capsys.readouterr().out)
    assert payload_count["ok"] is False
    assert payload_count["verification"]["row_counts"]["jobs"]["ok"] is False


def test_missing_dbs_legacy_missing_columns_and_empty_identity_sequences(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "legacy_data"
    source_dir.mkdir(parents=True, exist_ok=True)

    # 仅存在旧版 funnel_state.db（缺少 hot_stocks_updated_at 列、多出遗留列 legacy_flag、agent_tasks 空表）
    legacy_funnel = source_dir / "funnel_state.db"
    with sqlite3.connect(legacy_funnel) as conn:
        conn.executescript(
            """
            CREATE TABLE funnel_state (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                trade_date TEXT NOT NULL,
                entries_json TEXT NOT NULL,
                hot_concepts_json TEXT NOT NULL,
                hot_stocks_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                frozen INTEGER NOT NULL DEFAULT 0,
                legacy_flag TEXT DEFAULT 'old'
            );
            CREATE TABLE agent_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_type TEXT NOT NULL,
                trigger TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL
            );
            INSERT INTO funnel_state VALUES
                (1, '2026-01-10', '{}', '[]', '[]', '2026-01-10T15:00:00', 0, 'legacy');
            """
        )
        conn.commit()

    report = mig.migrate_sqlite_to_pg(source_dir, pg_dsn, verify=True)
    assert report["ok"] is True
    assert report["databases"]["market_kline.db"]["status"] == "skipped_missing_db"
    assert report["databases"]["jobs.db"]["status"] == "skipped_missing_db"
    assert report["databases"]["alt_sentiment.db"]["status"] == "skipped_missing_db"
    assert report["tables"]["funnel_state"]["ignored_source_columns"] == ["legacy_flag"]
    assert report["tables"]["kv_store"]["status"] == "skipped_missing_table"
    assert report["verification"]["ok"] is True

    # 空的 IDENTITY 表重置后，新插入从 1 开始
    with pg_connection(pg_dsn) as conn:
        first_id = conn.execute(
            "INSERT INTO agent_tasks (task_type, trigger, status, started_at) "
            "VALUES ('review', 'manual', 'queued', '2026-01-11') RETURNING id"
        ).fetchone()["id"]
        assert int(first_id) == 1

    # 未知 --tables 参数直接报错
    with pytest.raises(ValueError, match="Unknown table"):
        mig.migrate_sqlite_to_pg(source_dir, pg_dsn, tables=["nonexistent_table"])
