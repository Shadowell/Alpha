"""打板研究 / 另类情绪 / 打板数据路由加固回归测试。

覆盖：
1. daban.py 日期参数校验（非法格式/非法日历日/区间倒挂返回 400）、全部端点内部异常脱敏 500、
   get_microstructure_quality 默认查库下放 asyncio.to_thread；
2. alt_sentiment.py trade_date 参数校验 400、store.load_daily 下放 asyncio.to_thread、
   内部异常脱敏；
3. limit_board.py 服务未初始化（None / 缺失）返回 503。
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import alt_sentiment, daban, limit_board
from app.services.alt_sentiment import AltSentimentService, AltSentimentStore
from app.services.sqlite_migrations import MARKET_KLINE_DB_MIGRATIONS, apply_migrations


def _build_app(
    tmp_path: Path,
    *,
    limit_board_service=None,
    kline_db_path: Path | None = None,
    alt_service: AltSentimentService | None = None,
) -> tuple[TestClient, SimpleNamespace]:
    kline_db = kline_db_path or (tmp_path / "market_kline.db")
    if kline_db_path is None:
        with sqlite3.connect(str(kline_db)) as conn:
            apply_migrations(conn, MARKET_KLINE_DB_MIGRATIONS)
            conn.commit()

    alt_store = AltSentimentStore(db_path=str(tmp_path / "alt_sentiment.db"))
    svc = alt_service if alt_service is not None else AltSentimentService(store=alt_store)
    container = SimpleNamespace(
        kline_db_path=kline_db,
        limit_board_service=limit_board_service,
        alt_sentiment_store=alt_store,
        alt_sentiment_service=svc,
    )
    app = FastAPI()
    app.include_router(limit_board.router, prefix="/api")
    app.include_router(alt_sentiment.router, prefix="/api")
    app.include_router(daban.router, prefix="/api")
    app.state.container = container
    return TestClient(app), container


# ── daban.py 日期校验 ───────────────────────────────────────


def test_daban_invalid_dates_and_ranges_return_400(tmp_path: Path):
    client, _ = _build_app(tmp_path)

    # sentiment/compute：非法日期、非法日历日、区间倒挂、非法 scope
    assert client.post(
        "/api/market/sentiment/compute",
        json={"start_date": "bad-date", "end_date": "2026-10-22"},
    ).status_code == 400
    assert client.post(
        "/api/market/sentiment/compute",
        json={"start_date": "2026-02-30", "end_date": "2026-10-22"},
    ).status_code == 400
    assert client.post(
        "/api/market/sentiment/compute",
        json={"start_date": "2026-10-25", "end_date": "2026-10-20"},
    ).status_code == 400
    assert client.post(
        "/api/market/sentiment/compute",
        json={"start_date": "2026-10-20", "end_date": "2026-10-22", "market_scope": "unknown"},
    ).status_code == 400
    # 支持 YYYYMMDD 紧凑日期格式
    ok_compact = client.post(
        "/api/market/sentiment/compute",
        json={"start_date": "20261020", "end_date": "20261022"},
    )
    assert ok_compact.status_code == 200

    # daban/backtest：非法 as_of
    assert client.post(
        "/api/daban/backtest",
        json={"signals": [], "as_of": "2026-13-01", "mode": "strict"},
    ).status_code == 400
    assert client.post(
        "/api/daban/backtest",
        json={"signals": [], "as_of": "20261022", "mode": "strict"},
    ).status_code == 200

    # daban/microstructure/quality：非法 as_of_date
    assert client.get("/api/daban/microstructure/quality?as_of_date=not-a-date").status_code == 400
    assert client.get("/api/daban/microstructure/quality?as_of_date=2026-02-30").status_code == 400

    # daban/labels/build：非法日期、区间倒挂、非法 mode
    assert client.post(
        "/api/daban/labels/build",
        json={"mode": "all_limit_up", "start_date": "2026/10/01"},
    ).status_code == 400
    assert client.post(
        "/api/daban/labels/build",
        json={"mode": "all_limit_up", "start_date": "2026-10-25", "end_date": "2026-10-20"},
    ).status_code == 400
    assert client.post(
        "/api/daban/labels/build",
        json={"mode": "invalid_mode"},
    ).status_code == 400


# ── daban.py 异常脱敏与异步下放 ────────────────────────────


def test_daban_routes_sanitize_internal_exceptions(tmp_path: Path, monkeypatch):
    # 使用不存在表的独立库触发 SQLite 异常，同时对非查库分支 monkeypatch 敏感异常
    broken_db = tmp_path / "broken_empty.db"
    broken_db.write_bytes(b"")
    client, _ = _build_app(tmp_path, kline_db_path=broken_db)

    secret = "sqlite-secret-internal-token-9981"

    def _boom(*args, **kwargs):
        raise RuntimeError(f"internal failure: {secret}")

    # latest / history 缺少 market_sentiment_daily 表 → SQLite OperationalError 必须脱敏
    for path in ("/api/market/sentiment/latest", "/api/market/sentiment/history"):
        resp = client.get(path)
        assert resp.status_code == 500
        body = resp.json()
        assert body["error_id"].startswith("err_")
        assert resp.headers.get("X-Error-ID") == body["error_id"]
        assert "market_sentiment_daily" not in resp.text
        assert "sqlite" not in resp.text.lower()

    # sentiment/compute
    monkeypatch.setattr(daban, "compute_sentiment_frame", _boom)
    resp_comp = client.post(
        "/api/market/sentiment/compute",
        json={"start_date": "2026-10-20", "end_date": "2026-10-22"},
    )
    assert resp_comp.status_code == 500
    assert secret not in resp_comp.text
    assert resp_comp.json()["error_id"].startswith("err_")

    # daban/backtest
    monkeypatch.setattr(daban, "run_limit_up_backtest", _boom)
    resp_bt = client.post("/api/daban/backtest", json={"signals": [], "mode": "strict"})
    assert resp_bt.status_code == 500
    assert secret not in resp_bt.text
    assert resp_bt.json()["error_id"].startswith("err_")

    # daban/microstructure/quality（无 limit_board_daily 表）
    resp_mq = client.get("/api/daban/microstructure/quality?as_of_date=2026-10-22")
    assert resp_mq.status_code == 500
    assert "limit_board_daily" not in resp_mq.text
    assert resp_mq.json()["error_id"].startswith("err_")

    # daban/labels/build
    import strategy.first_limit_alpha.label_engine as label_engine

    monkeypatch.setattr(label_engine, "build_executable_label_dataset", _boom)
    resp_lb = client.post("/api/daban/labels/build", json={"mode": "all_limit_up"})
    assert resp_lb.status_code == 500
    assert secret not in resp_lb.text
    assert resp_lb.json()["error_id"].startswith("err_")

    # daban/validation/run
    import strategy.model_validation.cli as mv_cli

    monkeypatch.setattr(mv_cli, "run_validation", _boom)
    resp_val = client.post(
        "/api/daban/validation/run",
        json={"scenario": "informative_sequence", "n_dates": 60},
    )
    assert resp_val.status_code == 500
    assert secret not in resp_val.text
    assert resp_val.json()["error_id"].startswith("err_")


def test_daban_microstructure_default_query_runs_in_thread(tmp_path: Path, monkeypatch):
    client, _ = _build_app(tmp_path)
    orig_to_thread = asyncio.to_thread
    thread_calls: list[str] = []
    orig_connect = daban.sqlite3.connect
    connect_in_thread: list[bool] = []
    in_to_thread = False

    async def spy_to_thread(func, /, *args, **kwargs):
        nonlocal in_to_thread
        thread_calls.append(getattr(func, "__name__", str(func)))
        in_to_thread = True
        try:
            return await orig_to_thread(func, *args, **kwargs)
        finally:
            in_to_thread = False

    def spy_connect(*args, **kwargs):
        connect_in_thread.append(in_to_thread)
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(daban.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(daban.sqlite3, "connect", spy_connect)

    resp = client.get("/api/daban/microstructure/quality?as_of_date=2026-10-22")
    assert resp.status_code == 200
    assert thread_calls, "microstructure 默认查询与计算必须经由 asyncio.to_thread 执行"
    assert connect_in_thread and all(connect_in_thread), "默认查 limit_board_daily 不得在事件循环中同步执行"


# ── alt_sentiment.py 日期校验、异步下放与异常脱敏 ──────────


def test_alt_sentiment_invalid_trade_date_returns_400(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ALPHA_ALT_SENTIMENT_ENABLED", "true")
    client, _ = _build_app(tmp_path)

    assert client.get("/api/alt-sentiment/factors/000001?trade_date=not-a-date").status_code == 400
    assert client.get("/api/alt-sentiment/factors/000001?trade_date=2026-02-30").status_code == 400
    assert client.get("/api/alt-sentiment/factors/not-a-symbol").status_code == 400
    assert client.get("/api/alt-sentiment/coverage?trade_date=20261301").status_code == 400
    assert client.post(
        "/api/alt-sentiment/sync",
        json={"trade_date": "bad-date", "symbols": ["000001"]},
    ).status_code == 400

    # YYYYMMDD 合法日期应被接受并归一化为 ISO 格式
    ok_fac = client.get("/api/alt-sentiment/factors/000001?trade_date=20261022")
    assert ok_fac.status_code == 200
    assert ok_fac.json()["trade_date"] == "2026-10-22"

    ok_cov = client.get("/api/alt-sentiment/coverage?trade_date=20261022")
    assert ok_cov.status_code == 200
    assert ok_cov.json()["trade_date"] == "2026-10-22"


def test_alt_sentiment_offloads_sqlite_and_sanitizes_errors(tmp_path: Path, monkeypatch):
    client, container = _build_app(tmp_path)
    orig_to_thread = asyncio.to_thread
    offloaded: list[str] = []

    async def spy_to_thread(func, /, *args, **kwargs):
        offloaded.append(getattr(func, "__name__", str(func)))
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(alt_sentiment.asyncio, "to_thread", spy_to_thread)

    assert client.get("/api/alt-sentiment/factors/000001").status_code == 200
    assert client.get("/api/alt-sentiment/coverage").status_code == 200
    assert offloaded == ["load_daily", "load_daily"]

    # 注入包含敏感信息的内部异常，验证 500 脱敏
    secret = "alt-db-secret-path-/private/alt.db"

    def boom_daily(*args, **kwargs):
        raise RuntimeError(f"db broken: {secret}")

    monkeypatch.setattr(container.alt_sentiment_service.store, "load_daily", boom_daily)
    resp_fac = client.get("/api/alt-sentiment/factors/000001?trade_date=2026-10-22")
    assert resp_fac.status_code == 500
    assert secret not in resp_fac.text
    assert resp_fac.json()["error_id"].startswith("err_")

    resp_cov = client.get("/api/alt-sentiment/coverage?trade_date=2026-10-22")
    assert resp_cov.status_code == 500
    assert secret not in resp_cov.text
    assert resp_cov.json()["error_id"].startswith("err_")

    # sync 异常脱敏（503）
    monkeypatch.setenv("ALPHA_ALT_SENTIMENT_ENABLED", "true")

    async def boom_sync(*args, **kwargs):
        raise RuntimeError(f"upstream failed: {secret}")

    monkeypatch.setattr(container.alt_sentiment_service, "run_daily", boom_sync)
    resp_sync = client.post(
        "/api/alt-sentiment/sync",
        json={"trade_date": "2026-10-22", "symbols": ["000001"]},
    )
    assert resp_sync.status_code == 503
    assert secret not in resp_sync.text
    assert resp_sync.json()["error_id"].startswith("err_")

    # sources / offline-report 异常脱敏（500）
    monkeypatch.setattr(container.alt_sentiment_service, "source_assessment", boom_daily)
    for path in ("/api/alt-sentiment/sources", "/api/alt-sentiment/offline-report"):
        resp = client.get(path)
        assert resp.status_code == 500
        assert secret not in resp.text
        assert resp.json()["error_id"].startswith("err_")


# ── limit_board.py 服务未初始化 503 防护 ───────────────────


def test_limit_board_returns_503_when_service_uninitialized(tmp_path: Path):
    client, _ = _build_app(tmp_path, limit_board_service=None)

    endpoints = [
        ("GET", "/api/data/tushare-capabilities"),
        ("GET", "/api/data/limit-board/status"),
        ("POST", "/api/data/limit-board/sync?trade_date=2026-10-21"),
        ("GET", "/api/data/limit-board/2026-10-21"),
        ("GET", "/api/data/dragon-tiger/2026-10-21"),
        ("GET", "/api/data/hot-money/seats"),
    ]
    for method, url in endpoints:
        resp = client.request(method, url)
        assert resp.status_code == 503, f"{method} {url} should return 503"
        assert resp.json()["detail"] == "LimitBoardService 未初始化"
