from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import kline as kline_router
from app.services.data_provider import AkshareDataProvider
from app.services.kline_store import KlineSQLiteStore, KlineStore


def test_kline_store_roundtrip(pg_dsn: str, tmp_path: Path):
    assert KlineStore is KlineSQLiteStore
    legacy_path = tmp_path / "should_not_be_created.db"
    store = KlineStore(legacy_path)
    assert store.dsn == pg_dsn
    assert store.db_path == legacy_path
    assert not legacy_path.exists()

    rows = [
        {
            "trade_date": "2026-04-07",
            "open": 10.1,
            "high": 10.8,
            "low": 9.9,
            "close": 10.5,
            "volume": 1200000,
            "amount": 12800000,
        },
        {
            "trade_date": "2026-04-08",
            "open": 10.6,
            "high": 11.0,
            "low": 10.3,
            "close": 10.9,
            "volume": 1500000,
            "amount": 15800000,
        },
    ]
    n = store.upsert_symbol_klines("000001", rows, "2026-04-09T16:00:00+08:00")
    assert n == 2

    out = store.get_kline("000001", days=30)
    assert len(out) == 2
    assert out[-1]["date"] == "2026-04-08"
    assert out[-1]["close"] == 10.9

    ranged = store.get_kline_range("000001", "2026-04-08", "2026-04-08")
    assert len(ranged) == 1
    assert ranged[0]["trade_date"] == "2026-04-08"
    assert ranged[0]["close"] == 10.9


def test_kline_store_records_sync_batch(pg_dsn: str):
    store = KlineSQLiteStore(dsn=pg_dsn)
    store.start_sync_task(
        task_id="task-1",
        trigger_mode="manual",
        trade_date="2026-04-09",
        total_symbols=2,
        started_at="2026-04-09T15:00:00+08:00",
    )
    # 重复 start_sync_task 走 ON CONFLICT(task_id) DO UPDATE 幂等覆盖
    store.start_sync_task(
        task_id="task-1",
        trigger_mode="auto",
        trade_date="2026-04-09",
        total_symbols=2,
        started_at="2026-04-09T15:00:05+08:00",
    )
    written = store.record_sync_batch(
        kline_items=[
            (
                "000001",
                {
                    "trade_date": "2026-04-09",
                    "open": 10.0,
                    "high": 11.0,
                    "low": 9.8,
                    "close": 10.5,
                    "volume": 1000,
                    "amount": 10000,
                },
            )
        ],
        detail_rows=[
            {
                "task_id": "task-1",
                "symbol": "000001",
                "status": "success",
                "elapsed_ms": 12,
                "error_message": "",
                "created_at": "2026-04-09T15:00:01+08:00",
            },
            {
                "task_id": "task-1",
                "symbol": "000002",
                "status": "failed",
                "elapsed_ms": 20,
                "error_message": "数据为空",
                "created_at": "2026-04-09T15:00:01+08:00",
            },
        ],
        updated_at="2026-04-09T15:00:01+08:00",
        task_id="task-1",
        synced_symbols=2,
        success_symbols=1,
        failed_symbols=1,
        attempt_trade_date="2026-04-09",
        success_trade_date=None,
        status="running",
        symbol_count=1,
        total_symbols=2,
        trigger_mode="manual",
        message="补缺同步 2/2",
    )

    assert written == 1
    assert store.get_kline("000001", days=1)[0]["close"] == 10.5

    state = store.get_sync_state()
    assert state["status"] == "running"
    assert state["synced_symbols"] == 2
    assert state["success_symbols"] == 1
    assert state["failed_symbols"] == 1

    detail = store.get_sync_task_detail("task-1")
    assert detail is not None
    assert detail["task"]["trigger_mode"] == "auto"
    assert detail["task"]["synced_symbols"] == 2
    assert len(detail["items"]) == 2


def test_kline_store_pg_queries_stats_ilike_and_snapshot(pg_dsn: str):
    store = KlineSQLiteStore(pg_dsn)
    store.upsert_many_klines(
        [
            (
                "000001",
                {
                    "trade_date": "2026-04-07",
                    "open": 10.0,
                    "high": 10.4,
                    "low": 9.8,
                    "close": 10.2,
                    "volume": 1000,
                    "amount": 10200,
                },
            ),
            (
                "000001",
                {
                    "trade_date": "2026-04-08",
                    "open": 10.3,
                    "high": 11.0,
                    "low": 10.1,
                    "close": 10.8,
                    "volume": 1500,
                    "amount": 16200,
                },
            ),
            (
                "600519",
                {
                    "trade_date": "2026-04-08",
                    "open": 1500.0,
                    "high": 1520.0,
                    "low": 1490.0,
                    "close": 1510.0,
                    "volume": 200,
                    "amount": 302000,
                },
            ),
        ],
        "2026-04-08T16:00:00+08:00",
    )

    stats = store.get_stats()
    assert stats["symbol_count"] == 2
    assert stats["row_count"] == 3
    assert stats["min_date"] == "2026-04-07"
    assert stats["max_date"] == "2026-04-08"
    assert stats["db_size_bytes"] > 0
    assert stats["db_size_mb"] >= 0.0

    assert store.get_existing_pairs([]) == set()
    assert store.get_existing_pairs(["2026-04-07", "2026-04-08"]) == {
        ("000001", "2026-04-07"),
        ("000001", "2026-04-08"),
        ("600519", "2026-04-08"),
    }
    assert store.get_trade_dates_from_db() == ["2026-04-07", "2026-04-08"]
    assert store.get_all_symbols() == ["000001", "600519"]
    batch = store.get_kline_batch(days=5)
    assert set(batch.keys()) == {"000001", "600519"}
    assert batch["000001"] == store.get_kline("000001", days=5)
    assert batch["600519"] == store.get_kline("600519", days=5)

    snap = {item["symbol"]: item for item in store.get_latest_snapshot()}
    assert snap["000001"]["prev_close"] == 10.2
    assert snap["000001"]["close"] == 10.8
    assert snap["600519"]["prev_close"] == 1510.0

    # 游资席位 ILIKE 大小写不敏感匹配
    store.upsert_hot_money_seats(
        [
            {
                "seat_name": "AlphaCapitalSeat",
                "org_code": "ORG1",
                "description": "Quantitative Desk",
                "orgs": ["Branch A"],
                "appear_count": 5,
            }
        ],
        "2026-04-08T18:00:00+08:00",
    )
    assert len(store.get_hot_money_seats(keyword="alphacapital")) == 1
    assert len(store.get_hot_money_seats(keyword="DESK")) == 1

    # 股票名称与检查报告读写
    assert (
        store.upsert_symbol_names(
            {"000001": "平安银行", "600519": "贵州茅台"},
            "2026-04-08T18:00:00+08:00",
        )
        == 2
    )
    assert store.load_symbol_names() == {"000001": "平安银行", "600519": "贵州茅台"}

    store.save_check_report(
        {
            "check_time": "2026-04-08T19:00:00+08:00",
            "status": "ok",
            "coverage_pct": 99.5,
        }
    )
    report = store.get_latest_check_report()
    assert report is not None
    assert report["status"] == "ok"


def test_data_provider_get_hist_reads_from_pg_without_sqlite(pg_dsn: str):
    store = KlineSQLiteStore(pg_dsn)
    store.upsert_symbol_klines(
        "000001",
        [
            {
                "trade_date": "2026-04-07",
                "open": 10.0,
                "high": 10.5,
                "low": 9.9,
                "close": 10.4,
                "volume": 1000,
                "amount": 10400,
            },
            {
                "trade_date": "2026-04-08",
                "open": 10.4,
                "high": 11.0,
                "low": 10.2,
                "close": 10.9,
                "volume": 2000,
                "amount": 21800,
            },
        ],
        "2026-04-08T16:00:00+08:00",
    )

    provider = AkshareDataProvider(kline_store=store)
    frame = asyncio.run(provider.get_hist("000001", "20260407", "20260408"))
    assert len(frame) == 2
    assert list(frame["日期"]) == ["2026-04-07", "2026-04-08"]
    assert float(frame.iloc[-1]["收盘"]) == 10.9

    # 仅持有 dsn 的轻量 store 也会通过 pg_reader.open_readonly 查询 PG
    dsn_only_provider = AkshareDataProvider(kline_store=SimpleNamespace(dsn=pg_dsn))
    frame2 = asyncio.run(
        dsn_only_provider.get_hist("000001", "2026-04-08", "2026-04-08")
    )
    assert len(frame2) == 1
    assert float(frame2.iloc[0]["收盘"]) == 10.9


def test_shutdown_prepare_reports_pg_health_and_keeps_sqlite_compat(pg_dsn: str):
    store = KlineSQLiteStore(pg_dsn)
    app = FastAPI()
    app.include_router(kline_router.router, prefix="/api")
    app.state.container = SimpleNamespace(kline_store=store)

    with TestClient(app) as client:
        resp = client.post("/api/admin/shutdown-prepare?reason=deploy")

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["reason"] == "deploy"
    assert body["sqlite"] == []
    assert body["database"]["engine"] == "postgresql"
    assert body["database"]["ok"] is True
    assert body["database"]["status"] == "ok"


def test_backup_postgres_handles_missing_binary_and_retention(
    pg_dsn: str, pg_schema: str, tmp_path: Path, monkeypatch
):
    backup_dir = tmp_path / "backups"

    # 1. 环境缺失 pg_dump 时记录日志不崩溃并返回空列表
    monkeypatch.setattr(kline_router.shutil, "which", lambda _name: None)
    assert kline_router._backup_postgres(pg_dsn, backup_dir) == []

    # 2. 模拟 pg_dump 产出 .dump 文件，验证仅保留最近 7 份
    monkeypatch.setattr(kline_router.shutil, "which", lambda _name: "/usr/bin/pg_dump")

    def _fake_run(cmd, **kwargs):
        out_idx = cmd.index("-f") + 1
        Path(cmd[out_idx]).write_bytes(b"PGDMP-fake-content")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(kline_router.subprocess, "run", _fake_run)
    for _ in range(9):
        result = kline_router._backup_postgres(pg_dsn, backup_dir, keep=7)
        assert len(result) == 1
    dumps = sorted(backup_dir.glob("alpha-*.dump"))
    assert len(dumps) == 7

    # 3. 兼容封装 _backup_all_sqlite 可按历史路径推导备份目录
    compat = kline_router._backup_all_sqlite([tmp_path / "market_kline.db"])
    assert len(compat) == 1
    assert Path(compat[0]).parent == backup_dir

    # 4. 密码剥离到 PGPASSWORD，且 ALPHA_PG_SCHEMA 非空时附加 -n <schema>
    captured: list[tuple[list[str], dict[str, str]]] = []

    def _capture_run(cmd, **kwargs):
        captured.append((list(cmd), dict(kwargs.get("env") or {})))
        out_idx = cmd.index("-f") + 1
        Path(cmd[out_idx]).write_bytes(b"PGDMP-secret-safe")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(kline_router.subprocess, "run", _capture_run)
    secret_dsn = "postgresql://alpha:p%40ss_word@127.0.0.1:5432/alpha?sslmode=disable&password=q_secret"
    assert len(kline_router._backup_postgres(secret_dsn, backup_dir)) == 1
    cmd_iso, env_iso = captured[-1]
    assert "p%40ss_word" not in " ".join(cmd_iso)
    assert "p@ss_word" not in " ".join(cmd_iso)
    assert "q_secret" not in " ".join(cmd_iso)
    assert "password=" not in " ".join(cmd_iso).lower()
    assert env_iso.get("PGPASSWORD") == "q_secret"
    assert "-n" in cmd_iso
    assert cmd_iso[cmd_iso.index("-n") + 1] == pg_schema

    # 仅 URI user:pass@ 密码也剥离到 PGPASSWORD；未设 ALPHA_PG_SCHEMA 时不传 -n
    with monkeypatch.context() as mp:
        mp.delenv("ALPHA_PG_SCHEMA", raising=False)
        uri_dsn = "postgresql://alpha:p%40ss_word@127.0.0.1:5432/alpha?sslmode=disable"
        assert len(kline_router._backup_postgres(uri_dsn, backup_dir)) == 1
        cmd_prod, env_prod = captured[-1]
        assert "p%40ss_word" not in " ".join(cmd_prod)
        assert "p@ss_word" not in " ".join(cmd_prod)
        assert "postgresql://alpha@127.0.0.1:5432/alpha?sslmode=disable" in cmd_prod
        assert env_prod.get("PGPASSWORD") == "p@ss_word"
        assert "-n" not in cmd_prod

    # 5. 超时或失败时不遗留坏文件
    def _timeout_run(cmd, **kwargs):
        out_idx = cmd.index("-f") + 1
        Path(cmd[out_idx]).write_bytes(b"partial")
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(kline_router.subprocess, "run", _timeout_run)
    before = set(backup_dir.glob("alpha-*.dump"))
    assert kline_router._backup_postgres(pg_dsn, backup_dir, timeout_seconds=1) == []
    assert set(backup_dir.glob("alpha-*.dump")) == before


def test_backup_postgres_real_pg_dump_smoke(pg_dsn: str, tmp_path: Path):
    if not shutil.which("pg_dump"):
        return
    KlineSQLiteStore(pg_dsn)
    backup_dir = tmp_path / "real_backups"
    created = kline_router._backup_postgres(pg_dsn, backup_dir, timeout_seconds=30)
    assert len(created) == 1
    dump_file = Path(created[0])
    assert dump_file.exists()
    assert dump_file.suffix == ".dump"
    assert dump_file.stat().st_size > 0
