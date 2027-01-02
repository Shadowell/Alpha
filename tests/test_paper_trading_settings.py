from __future__ import annotations

import json
import math
from datetime import datetime

import pytest

from app.services.paper_trading import (
    DEFAULT_COMMISSION_RATE,
    DEFAULT_MIN_COMMISSION,
    DEFAULT_SLIPPAGE_RATE,
    DEFAULT_STAMP_TAX_RATE,
    SETTINGS_KV_KEY,
    PaperTradingService,
)
from app.services.pg_pool import pg_connection


@pytest.fixture()
def service(pg_dsn: str) -> PaperTradingService:
    return PaperTradingService(dsn=pg_dsn)


def test_defaults_are_unchanged(service):
    assert service.get_settings() == {
        "commission_rate": DEFAULT_COMMISSION_RATE,
        "min_commission": DEFAULT_MIN_COMMISSION,
        "stamp_tax_rate": DEFAULT_STAMP_TAX_RATE,
        "slippage_rate": DEFAULT_SLIPPAGE_RATE,
    }


def test_valid_boundaries_are_accepted(service):
    service.update_settings(
        commission_rate=1.0,
        min_commission=100.0,
        stamp_tax_rate=0.0,
        slippage_rate=0.1,
    )
    settings = service.get_settings()
    assert settings["commission_rate"] == 1.0
    assert settings["min_commission"] == 100.0
    assert settings["stamp_tax_rate"] == 0.0
    assert settings["slippage_rate"] == 0.1

    service.update_settings(
        commission_rate=0.0,
        min_commission=0.0,
        stamp_tax_rate=1.0,
        slippage_rate=0.0,
    )
    settings = service.get_settings()
    assert settings["commission_rate"] == 0.0
    assert settings["min_commission"] == 0.0
    assert settings["stamp_tax_rate"] == 1.0
    assert settings["slippage_rate"] == 0.0


@pytest.mark.parametrize(
    "name,value",
    [
        ("commission_rate", -0.0001),
        ("commission_rate", 1.0001),
        ("commission_rate", 10),
        ("min_commission", -1),
        ("min_commission", 100.01),
        ("stamp_tax_rate", -0.01),
        ("stamp_tax_rate", 2),
        ("slippage_rate", -0.0001),
        ("slippage_rate", 0.1001),
        ("slippage_rate", 1),
    ],
)
def test_out_of_range_values_are_rejected(service, name, value):
    before = service.get_settings()
    with pytest.raises(ValueError, match=name):
        service.update_settings(**{name: value})
    assert service.get_settings() == before


@pytest.mark.parametrize("value", ["abc", None, object()])
def test_non_numeric_values_are_rejected(service, value):
    with pytest.raises(ValueError, match="commission_rate"):
        service.update_settings(commission_rate=value)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_non_finite_values_are_rejected(service, value):
    with pytest.raises(ValueError, match="commission_rate"):
        service.update_settings(commission_rate=value)


def test_invalid_field_rolls_back_the_whole_update(service):
    before = service.get_settings()

    with pytest.raises(ValueError, match="slippage_rate"):
        service.update_settings(commission_rate=0.001, slippage_rate=0.5)

    assert service.get_settings() == before


def test_valid_partial_update_only_changes_supplied_fields(service):
    service.update_settings(commission_rate=0.001)

    settings = service.get_settings()
    assert settings["commission_rate"] == pytest.approx(0.001)
    assert settings["min_commission"] == DEFAULT_MIN_COMMISSION
    assert settings["stamp_tax_rate"] == DEFAULT_STAMP_TAX_RATE
    assert settings["slippage_rate"] == DEFAULT_SLIPPAGE_RATE


def test_unknown_keys_are_ignored_for_backward_compatibility(service):
    service.update_settings(unknown_field=123, commission_rate=0.002)

    assert service.get_settings()["commission_rate"] == pytest.approx(0.002)


def test_summary_total_asset_does_not_double_count_fees(pg_dsn: str):
    svc = PaperTradingService(dsn=pg_dsn)
    svc.update_settings(
        commission_rate=0.001,
        min_commission=5.0,
        stamp_tax_rate=0.001,
        slippage_rate=0.0,
    )

    # 持仓 1（已平仓）：10 元买 1000 股（buy_fee=10），12 元卖 1000 股（sell_fee=12+12=24）
    # realized_pnl = (12 - 10) * 1000 - (10 + 24) = 1966.0
    pos1 = svc.open_position("600001", "已平仓样本", 10.0, qty=1000)
    closed1 = svc.close_position(pos1["id"], 12.0)
    assert closed1 is not None
    assert closed1["realized_pnl"] == pytest.approx(1966.0)

    # 持仓 2（未平仓）：20 元买 500 股（buy_fee=10），最新价 22 元（est_sell_fee=11+11=22）
    # float_pnl = (22 - 20) * 500 - (10 + 22) = 968.0
    svc.open_position("600002", "持仓中样本", 20.0, qty=500)
    svc.update_prices({"600002": 22.0})

    summary = svc.get_summary()
    assert summary["total_realized_pnl"] == pytest.approx(1966.0)
    assert summary["total_float_pnl"] == pytest.approx(968.0)
    assert summary["total_fee"] == pytest.approx(66.0)
    assert summary["total_asset"] == pytest.approx(
        summary["initial_capital"] + 1966.0 + 968.0
    )
    expected_cash = round(summary["initial_capital"] + 1966.0 - (20.0 * 500 + 10.0), 2)
    assert summary["available_cash"] == pytest.approx(expected_cash)
    assert svc.get_available_cash() == pytest.approx(expected_cash)
    assert summary["cash_utilization_pct"] > 0.0


def test_summary_max_drawdown_uses_chronological_close_order(pg_dsn: str, monkeypatch):
    svc = PaperTradingService(dsn=pg_dsn)
    svc.update_settings(
        commission_rate=0.0,
        min_commission=0.0,
        stamp_tax_rate=0.0,
        slippage_rate=0.0,
    )

    trades = [
        (
            "600001",
            10.0,
            15.0,
            "2026-10-12T10:00:00+08:00",
        ),  # +5000, cum=5000, peak=5000
        ("600002", 10.0, 8.5, "2026-10-13T10:00:00+08:00"),  # -1500, cum=3500, dd=1500
        (
            "600003",
            10.0,
            13.0,
            "2026-10-14T10:00:00+08:00",
        ),  # +3000, cum=6500, peak=6500
        ("600004", 10.0, 6.0, "2026-10-15T10:00:00+08:00"),  # -4000, cum=2500, dd=4000
        ("600005", 10.0, 8.0, "2026-10-16T10:00:00+08:00"),  # -2000, cum=500,  dd=6000
        ("600006", 10.0, 11.0, "2026-10-17T10:00:00+08:00"),  # +1000, cum=1500, dd=5000
    ]
    closed_updates: list[tuple[str, str]] = []
    for symbol, buy_px, sell_px, closed_at in trades:
        pos = svc.open_position(symbol, symbol, buy_px, qty=1000)
        svc.close_position(pos["id"], sell_px)
        closed_updates.append((closed_at, pos["id"]))

    with pg_connection(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                "UPDATE paper_positions SET closed_at = %s WHERE id = %s",
                closed_updates,
            )

    closed = svc.get_closed_positions(limit=10)
    assert [p["closed_at"] for p in closed] == [t[3] for t in reversed(trades)]

    summary = svc.get_summary()
    assert summary["total_realized_pnl"] == pytest.approx(1500.0)
    assert summary["max_drawdown"] == pytest.approx(6000.0)

    # 即使上游返回顺序错乱，也必须按 closed_at 正序计算：
    # 正序 [+2000, -3000, -1000] -> peak=2000, 最低=-2000 -> max_drawdown=4000
    # （若未排序按 [-1000, +2000, -3000] 算会错得 3000）
    unordered = [
        {"closed_at": "2026-10-03T10:00:00+08:00", "realized_pnl": -1000.0},
        {"closed_at": "2026-10-01T10:00:00+08:00", "realized_pnl": 2000.0},
        {"closed_at": "2026-10-02T10:00:00+08:00", "realized_pnl": -3000.0},
    ]
    monkeypatch.setattr(svc, "get_closed_positions", lambda limit=50: unordered)
    assert svc.get_summary()["max_drawdown"] == pytest.approx(4000.0)


def test_settings_persist_across_instances_and_fallback_on_invalid_kv(pg_dsn: str):
    svc1 = PaperTradingService(dsn=pg_dsn)
    svc1.update_settings(
        commission_rate=0.0005,
        min_commission=8.0,
        stamp_tax_rate=0.001,
        slippage_rate=0.002,
    )

    with pg_connection(pg_dsn) as conn:
        row = conn.execute(
            "SELECT value_json, updated_at FROM kv_store WHERE key = %s",
            (SETTINGS_KV_KEY,),
        ).fetchone()
    assert row is not None
    assert json.loads(row["value_json"]) == {
        "commission_rate": 0.0005,
        "min_commission": 8.0,
        "stamp_tax_rate": 0.001,
        "slippage_rate": 0.002,
    }
    parsed_ts = datetime.fromisoformat(row["updated_at"])
    assert parsed_ts.tzinfo is not None

    # 跨新建实例加载
    svc2 = PaperTradingService(dsn=pg_dsn)
    assert svc2.get_settings() == svc1.get_settings()

    # 部分更新同样持久化，且非法更新不污染 kv_store
    svc2.update_settings(commission_rate=0.0008)
    with pytest.raises(ValueError, match="slippage_rate"):
        svc2.update_settings(commission_rate=0.003, slippage_rate=0.9)

    svc3 = PaperTradingService(dsn=pg_dsn)
    assert svc3.get_settings() == {
        "commission_rate": 0.0008,
        "min_commission": 8.0,
        "stamp_tax_rate": 0.001,
        "slippage_rate": 0.002,
    }

    # kv_store 写入非法 JSON 时回退默认值
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            "UPDATE kv_store SET value_json = %s WHERE key = %s",
            ("{invalid-json", SETTINGS_KV_KEY),
        )
    svc_bad_json = PaperTradingService(dsn=pg_dsn)
    assert svc_bad_json.get_settings() == {
        "commission_rate": DEFAULT_COMMISSION_RATE,
        "min_commission": DEFAULT_MIN_COMMISSION,
        "stamp_tax_rate": DEFAULT_STAMP_TAX_RATE,
        "slippage_rate": DEFAULT_SLIPPAGE_RATE,
    }

    # kv_store 中个别字段越界或类型非法时，非法字段回退默认值，合法字段正常加载
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            "UPDATE kv_store SET value_json = %s WHERE key = %s",
            (
                json.dumps(
                    {
                        "commission_rate": -0.5,
                        "min_commission": 12.0,
                        "stamp_tax_rate": "not-a-number",
                        "slippage_rate": True,
                    }
                ),
                SETTINGS_KV_KEY,
            ),
        )
    svc_partial_invalid = PaperTradingService(dsn=pg_dsn)
    assert svc_partial_invalid.get_settings() == {
        "commission_rate": DEFAULT_COMMISSION_RATE,
        "min_commission": 12.0,
        "stamp_tax_rate": DEFAULT_STAMP_TAX_RATE,
        "slippage_rate": DEFAULT_SLIPPAGE_RATE,
    }
