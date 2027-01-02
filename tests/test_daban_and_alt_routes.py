"""#22/#23/#24/#25/#26/#33/#36 容器装配、迁移与打板/另类情绪 API 路由集成测试。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import alt_sentiment, daban, limit_board
from app.services.alt_sentiment import AltSentimentService, AltSentimentStore
from app.services.pg_migrations import MARKET_PG_MIGRATIONS, migrate_namespace
from app.services.pg_pool import pg_connection


def _build_client(tmp_path, pg_dsn: str) -> TestClient:
    migrate_namespace(pg_dsn, "market", MARKET_PG_MIGRATIONS)

    alt_store = AltSentimentStore(db_path=str(tmp_path / "alt_sentiment.db"))
    alt_service = AltSentimentService(store=alt_store)

    class _FakeLimitBoardService:
        is_enabled = True
        capability_snapshot = {"apis": [], "enabled": True}

        async def sync_trade_date(
            self, trade_date=None, *, datasets=None, trigger_mode="manual", force=False
        ):
            return {
                "trade_date": trade_date or "2026-10-22",
                "trigger_mode": trigger_mode,
                "force": force,
                "datasets": {},
            }

    container = SimpleNamespace(
        kline_db_path=pg_dsn,
        limit_board_service=_FakeLimitBoardService(),
        alt_sentiment_store=alt_store,
        alt_sentiment_service=alt_service,
    )
    app = FastAPI()
    app.include_router(limit_board.router, prefix="/api")
    app.include_router(alt_sentiment.router, prefix="/api")
    app.include_router(daban.router, prefix="/api")
    app.state.container = container
    return TestClient(app)


def test_limit_board_manual_sync_route(tmp_path, pg_dsn):
    client = _build_client(tmp_path, pg_dsn)
    resp = client.post("/api/data/limit-board/sync?trade_date=2026-10-22&force=true")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["result"]["trigger_mode"] == "manual"
    assert body["result"]["force"] is True


def test_market_sentiment_routes_and_migration(tmp_path, pg_dsn):
    client = _build_client(tmp_path, pg_dsn)
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            """
            INSERT INTO kline_daily(
                symbol, trade_date, open, high, low, close, volume, amount,
                source, fallback_reason, updated_at
            ) VALUES
                ('600001', '2026-10-20', 10.0, 10.0, 10.0, 10.0, 1000.0, 10000.0, 'test', '', '2026-10-22T16:00:00+08:00'),
                ('600001', '2026-10-21', 10.2, 11.0, 10.1, 11.0, 2000.0, 22000.0, 'test', '', '2026-10-22T16:00:00+08:00'),
                ('600001', '2026-10-22', 11.2, 12.1, 11.1, 12.1, 2500.0, 30250.0, 'test', '', '2026-10-22T16:00:00+08:00')
            """
        )
        conn.execute(
            """
            INSERT INTO limit_board_daily(
                symbol, trade_date, limit_flag, limit_times, fd_amount, amount,
                float_mv, close, pct_chg, source, synced_at
            ) VALUES
                ('600001', '2026-10-21', 'U', 1, 50000000.0, 220000000.0, 3000000000.0, 11.0, 10.0, 'tushare.limit_list_d', '2026-10-22T16:00:00+08:00'),
                ('600001', '2026-10-22', 'U', 2, 80000000.0, 302500000.0, 3300000000.0, 12.1, 10.0, 'tushare.limit_list_d', '2026-10-22T16:00:00+08:00')
            """
        )

    for _ in range(2):  # 两次写入验证 INSERT + ON CONFLICT(trade_date) DO UPDATE 幂等
        comp = client.post(
            "/api/market/sentiment/compute",
            json={"start_date": "2026-10-20", "end_date": "2026-10-22", "persist": True},
        )
        assert comp.status_code == 200
        assert comp.json()["status"] == "ok"
        assert comp.json()["count"] == 3

    latest = client.get("/api/market/sentiment/latest")
    assert latest.status_code == 200
    assert latest.json()["available"] is True
    assert latest.json()["latest"]["trade_date"] == "2026-10-22"

    hist = client.get("/api/market/sentiment/history?limit=10")
    assert hist.status_code == 200
    assert hist.json()["count"] == 3

    # 验证默认查库 GROUP BY symbol ORDER BY MAX(trade_date) DESC LIMIT 50 在有数据时正常工作
    mq = client.get("/api/daban/microstructure/quality?as_of_date=2026-10-22")
    assert mq.status_code == 200
    assert mq.json()["symbol_count"] == 1


def test_alt_sentiment_routes_gated_by_default(tmp_path, pg_dsn, monkeypatch):
    monkeypatch.delenv("ALPHA_ALT_SENTIMENT_ENABLED", raising=False)
    client = _build_client(tmp_path, pg_dsn)

    src = client.get("/api/alt-sentiment/sources")
    assert src.status_code == 200
    assert src.json()["enabled"] is False

    sync_denied = client.post("/api/alt-sentiment/sync", json={"symbols": ["000001"]})
    assert sync_denied.status_code == 403

    cov = client.get("/api/alt-sentiment/coverage")
    assert cov.status_code == 200
    assert cov.json()["daily_rows"] == 0

    fac = client.get("/api/alt-sentiment/factors/000001")
    assert fac.status_code == 200
    assert fac.json()["symbol"] == "000001"

    rep = client.get("/api/alt-sentiment/offline-report")
    assert rep.status_code == 200
    assert "markdown" in rep.json()


def test_daban_research_backtest_and_validation_routes(tmp_path, pg_dsn):
    client = _build_client(tmp_path, pg_dsn)

    bt = client.post(
        "/api/daban/backtest",
        json={"signals": [], "mode": "strict", "initial_cash": 500000},
    )
    assert bt.status_code == 200
    assert bt.json()["engine"] == "limit_up_backtest/v1"

    mq = client.get("/api/daban/microstructure/quality?as_of_date=2026-10-22")
    assert mq.status_code == 200

    lb = client.post("/api/daban/labels/build", json={"mode": "all_limit_up"})
    assert lb.status_code == 200
    assert "row_count" in lb.json()

    val = client.post(
        "/api/daban/validation/run",
        json={"scenario": "informative_sequence", "n_dates": 60},
    )
    assert val.status_code == 200
    assert "overall_decision" in val.json()
