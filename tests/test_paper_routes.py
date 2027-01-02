from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi import HTTPException

import app.routers.paper as paper_routes
from app.models import PaperBuyRequest, PaperSellRequest
from app.services import market_session, time_utils
from app.services.paper_trading import PaperTradingService

CN = ZoneInfo("Asia/Shanghai")


def _hanging_provider():
    async def hanging_snapshot(*args, **kwargs):
        await asyncio.sleep(1)

    return SimpleNamespace(get_realtime_snapshot=hanging_snapshot)


def test_paper_positions_return_db_records_when_realtime_times_out(
    monkeypatch, pg_dsn: str
):
    paper = PaperTradingService(dsn=pg_dsn)
    paper.open_position("600001", "测试持仓", 10.0, qty=100)
    container = SimpleNamespace(paper_trading=paper, provider=_hanging_provider())

    monkeypatch.setattr(paper_routes, "_is_a_market_open", lambda: True)
    monkeypatch.setattr(paper_routes, "PAPER_SNAPSHOT_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(paper_routes, "PAPER_DB_FALLBACK_TIMEOUT_SECONDS", 0.01)

    payload = asyncio.run(paper_routes.paper_positions(container))

    assert len(payload["positions"]) == 1
    assert payload["positions"][0]["symbol"] == "600001"
    assert "timeout" in payload["price_source"]


def test_paper_summary_returns_db_records_when_realtime_times_out(
    monkeypatch, pg_dsn: str
):
    paper = PaperTradingService(dsn=pg_dsn)
    paper.open_position("600002", "测试摘要", 8.0, qty=100)
    container = SimpleNamespace(paper_trading=paper, provider=_hanging_provider())

    monkeypatch.setattr(paper_routes, "_is_a_market_open", lambda: True)
    monkeypatch.setattr(paper_routes, "PAPER_SNAPSHOT_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(paper_routes, "PAPER_DB_FALLBACK_TIMEOUT_SECONDS", 0.01)

    payload = asyncio.run(paper_routes.paper_summary(container))

    assert payload["open_count"] == 1
    assert "timeout" in payload["price_source"]


class _CalendarQuoteProvider:
    realtime_snapshot_source = "em_live"

    def __init__(self, trade_days: list[str], price: float = 10.5):
        self._trade_days = trade_days
        self._price = price

    async def get_trade_days(self):
        return pd.DataFrame({"trade_date": self._trade_days})

    async def get_realtime_snapshot(self, *args, **kwargs):
        return pd.DataFrame({"代码": ["600001"], "最新价": [self._price]})


def test_paper_buy_and_sell_blocked_on_statutory_holiday(monkeypatch, pg_dsn: str):
    # 2026-10-01 为周四（工作日盘中 10:12），但属于国庆法定节假日，不在交易日历内
    holiday_now = datetime(2026, 10, 1, 10, 12, tzinfo=CN)
    monkeypatch.setattr(market_session, "now_cn", lambda: holiday_now)

    paper = PaperTradingService(dsn=pg_dsn)
    existing = paper.open_position("600001", "浦发银行", 10.0, qty=100)
    provider = _CalendarQuoteProvider(
        ["2026-09-29", "2026-09-30", "2026-10-08", "2026-10-09"]
    )
    container = SimpleNamespace(paper_trading=paper, provider=provider)

    with pytest.raises(HTTPException) as buy_exc:
        asyncio.run(
            paper_routes.paper_buy(
                PaperBuyRequest(symbol="600001", name="浦发银行", qty=100),
                container,
            )
        )
    assert buy_exc.value.status_code == 400
    assert "非交易时段" in str(buy_exc.value.detail)
    assert len(paper.get_open_positions()) == 1

    with pytest.raises(HTTPException) as sell_exc:
        asyncio.run(
            paper_routes.paper_sell(
                PaperSellRequest(position_id=existing["id"]),
                container,
            )
        )
    assert sell_exc.value.status_code == 400
    assert "非交易时段" in str(sell_exc.value.detail)
    assert len(paper.get_open_positions()) == 1


def test_paper_buy_and_sell_allowed_on_trading_day_and_degrade_safely(
    monkeypatch, pg_dsn: str
):
    trading_now = datetime(2026, 10, 8, 10, 12, tzinfo=CN)
    monkeypatch.setattr(market_session, "now_cn", lambda: trading_now)

    paper = PaperTradingService(dsn=pg_dsn)
    provider = _CalendarQuoteProvider(["2026-09-30", "2026-10-08", "2026-10-09"])
    container = SimpleNamespace(paper_trading=paper, provider=provider)

    buy_resp = asyncio.run(
        paper_routes.paper_buy(
            PaperBuyRequest(symbol="600001", name="浦发银行", qty=100),
            container,
        )
    )
    assert buy_resp["success"] is True
    pos_id = buy_resp["position"]["id"]

    # 默认开启 A 股 T+1：当日买入当日卖出被 400 拦截
    monkeypatch.delenv("ALPHA_PAPER_ENFORCE_T1", raising=False)
    with pytest.raises(HTTPException) as t1_exc:
        asyncio.run(
            paper_routes.paper_sell(
                PaperSellRequest(position_id=pos_id),
                container,
            )
        )
    assert t1_exc.value.status_code == 400
    assert "T+1" in str(t1_exc.value.detail)

    # 显式关闭 T+1 限制后，交易时段可正常平仓
    monkeypatch.setenv("ALPHA_PAPER_ENFORCE_T1", "0")
    sell_resp = asyncio.run(
        paper_routes.paper_sell(
            PaperSellRequest(position_id=pos_id),
            container,
        )
    )
    assert sell_resp["success"] is True

    # 非 100 股整数倍与资金不足在路由层返回 400
    with pytest.raises(HTTPException) as lot_exc:
        asyncio.run(
            paper_routes.paper_buy(
                PaperBuyRequest(symbol="600001", name="浦发银行", qty=150),
                container,
            )
        )
    assert lot_exc.value.status_code == 400
    assert "100" in str(lot_exc.value.detail)

    with pytest.raises(HTTPException) as cash_exc:
        asyncio.run(
            paper_routes.paper_buy(
                PaperBuyRequest(symbol="600001", name="浦发银行", qty=200_000),
                container,
            )
        )
    assert cash_exc.value.status_code == 400
    assert "可用资金不足" in str(cash_exc.value.detail)

    # provider 无 get_trade_days 时安全退化到 _is_a_market_open()
    monkeypatch.setattr(time_utils, "now_cn", lambda: trading_now)
    assert asyncio.run(paper_routes._is_a_market_open_async(SimpleNamespace())) is True

    weekend_now = datetime(2026, 10, 10, 10, 12, tzinfo=CN)
    monkeypatch.setattr(time_utils, "now_cn", lambda: weekend_now)
    assert asyncio.run(paper_routes._is_a_market_open_async(SimpleNamespace())) is False

    # resolve_market_session 意外报错时安全退化到 _is_a_market_open()
    async def broken_resolve(_provider):
        raise RuntimeError("boom")

    monkeypatch.setattr(market_session, "resolve_market_session", broken_resolve)
    monkeypatch.setattr(time_utils, "now_cn", lambda: trading_now)
    assert asyncio.run(paper_routes._is_a_market_open_async(provider)) is True

    # 同步测试 monkeypatch _is_a_market_open 返回 False 时直接拦截
    monkeypatch.setattr(paper_routes, "_is_a_market_open", lambda: False)
    assert asyncio.run(paper_routes._is_a_market_open_async(provider)) is False
