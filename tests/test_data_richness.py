"""Phase 2B 十倍数据丰富度、本地自算回填、BFF 路由、盘后串联与 MCP 工具测试。"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import time
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import mcp_server
from app.dependencies import get_container
from app.models import (
    FunnelResponse,
    HotConceptItem,
    HotConceptResponse,
    HotStockItem,
    HotStocksResponse,
)
from app.routers import dashboard as dashboard_router
from app.routers import jobs as jobs_router
from app.services.job_store import JobStore
from app.services.jobs import JobManager
from app.services.kline_cache_service import KlineCacheService
from app.services.kline_store import KlineSQLiteStore
from app.services.market_enrichment_service import (
    backfill_local_daban_and_sentiment,
    clear_enrichment_cache,
    compute_technical_indicators,
    get_daban_hotmoney_summary,
    get_daban_timing_plan,
)
from app.services.market_regime import ALL_REGIMES
from app.services.paper_trading import PaperTradingService
from app.services.pg_migrations import migrate_all
from app.services.pg_pool import pg_connection
from app.services.time_utils import now_cn
from scripts import backfill_local_enrichment as backfill_cli


# ─── 测试数据构造工具 ────────────────────────────────────────────


def _trade_dates(n: int = 25, end: str = "2026-04-30") -> list[str]:
    dates = pd.bdate_range(end=end, periods=n)
    return [d.date().isoformat() for d in dates]


def _round_px(v: float) -> float:
    return math.floor(v * 100.0 + 0.5) / 100.0


def _seed_rich_pg(pg_dsn: str) -> dict[str, Any]:
    """在隔离 PG Schema 上造齐多日 K 线、extras、指数、资金流、涨停板真数据、龙虎榜与游资名录。"""
    migrate_all(pg_dsn)
    store = KlineSQLiteStore(pg_dsn)
    dates = _trade_dates(25, end="2026-04-30")
    d_prev2, d_prev1, d_last = dates[-3], dates[-2], dates[-1]
    now_iso = now_cn().isoformat()

    symbol_names = {
        "600001": "算力龙头",
        "000001": "平安银行",
        "600002": "炸板先锋",
        "600003": "跌停样本",
        "600004": "平稳蓝筹",
        "300001": "创业二十",
        "430001": "北交三十",
        "000002": "ST测试",
    }
    store.upsert_symbol_names(symbol_names, now_iso)

    # 基础价格轨道（前 22 天平稳微幅波动，确保 MA/MACD/RSI/BOLL 与 sentiment exclude_new_days=5 均就绪）
    base_prices: dict[str, float] = {
        "600001": 10.0,
        "000001": 12.0,
        "600002": 15.0,
        "600003": 20.0,
        "600004": 30.0,
        "300001": 25.0,
        "430001": 8.0,
        "000002": 5.0,
    }
    cur_close = dict(base_prices)
    kline_items: list[tuple[str, dict[str, Any]]] = []

    for idx, td in enumerate(dates):
        for sym in symbol_names:
            prev = cur_close[sym]
            if idx < len(dates) - 3:
                # 温和震荡，不触及涨跌停
                step = 1.004 if (idx % 3 != 0) else 0.996
                c = _round_px(prev * step)
                o = _round_px(prev * 1.001)
                h = _round_px(max(o, c) * 1.01)
                l_px = _round_px(min(o, c) * 0.99)
            elif td == d_prev2:
                # D-2：600001 首板涨停（+10%）
                if sym == "600001":
                    c = _round_px(prev * 1.10)
                    o = _round_px(prev * 1.02)
                    h = c
                    l_px = _round_px(prev * 1.01)
                else:
                    c = _round_px(prev * 1.01)
                    o = prev
                    h = _round_px(c * 1.01)
                    l_px = _round_px(prev * 0.99)
            elif td == d_prev1:
                # D-1：600001 2连板；000001 首板；600002 首板
                if sym in ("600001", "000001", "600002"):
                    c = _round_px(prev * 1.10)
                    o = _round_px(prev * 1.03)
                    h = c
                    l_px = _round_px(prev * 1.01)
                else:
                    c = _round_px(prev * 0.99)
                    o = prev
                    h = _round_px(prev * 1.01)
                    l_px = _round_px(c * 0.99)
            else:
                # D（最终日）：
                # - 600001 3连板（且预先写入 Tushare 真数据，验证绝不被覆盖）
                # - 000001 2连板（1进2）
                # - 600002 炸板 Z（最高触及 +10%，收盘 +4%）
                # - 600003 跌停 D（-10%）
                # - 600004 平盘（0%）
                # - 300001 创业板 +20% 涨停（无 extras，验证 20% 规则）
                # - 430001 北交所 +30% 涨停（无 extras，验证 30% 规则）
                # - 000002 ST +5% 涨停（无 extras，验证 ST 5% 规则）
                if sym in ("600001", "000001"):
                    c = _round_px(prev * 1.10)
                    o = _round_px(prev * 1.04)
                    h = c
                    l_px = _round_px(prev * 1.02)
                elif sym == "600002":
                    lim = _round_px(prev * 1.10)
                    c = _round_px(prev * 1.04)
                    o = _round_px(prev * 1.05)
                    h = lim
                    l_px = _round_px(prev * 1.02)
                elif sym == "600003":
                    c = _round_px(prev * 0.90)
                    o = _round_px(prev * 0.96)
                    h = o
                    l_px = c
                elif sym == "600004":
                    c = prev
                    o = prev
                    h = _round_px(prev * 1.005)
                    l_px = _round_px(prev * 0.995)
                elif sym == "300001":
                    c = _round_px(prev * 1.20)
                    o = _round_px(prev * 1.05)
                    h = c
                    l_px = _round_px(prev * 1.04)
                elif sym == "430001":
                    c = _round_px(prev * 1.30)
                    o = _round_px(prev * 1.08)
                    h = c
                    l_px = _round_px(prev * 1.05)
                elif sym == "000002":
                    c = _round_px(prev * 1.05)
                    o = _round_px(prev * 1.02)
                    h = c
                    l_px = _round_px(prev * 1.01)
                else:
                    c = prev
                    o = h = l_px = prev

            cur_close[sym] = c
            vol = 100_000.0 + idx * 1000.0
            amt = round(c * vol * 100.0, 2)  # 单位：元
            kline_items.append(
                (
                    sym,
                    {
                        "trade_date": td,
                        "open": o,
                        "high": h,
                        "low": l_px,
                        "close": c,
                        "volume": vol,
                        "amount": amt,
                        "source": "test_seed",
                    },
                )
            )
    store.upsert_many_klines(kline_items, now_iso)

    # 预先写入最终日 600001 的 Tushare 真数据（验证回填绝对不覆盖）
    store.upsert_limit_board_daily(
        [
            {
                "symbol": "600001",
                "trade_date": d_last,
                "ts_code": "600001.SH",
                "name": "算力龙头",
                "industry": "算力基础设施",
                "limit": "U",
                "first_time": "09:25:00",
                "last_time": "09:25:00",
                "open_times": 0,
                "limit_times": 3,
                "up_stat": "3/3",
                "fd_amount": 123_456_789.0,
                "amount": 500_000_000.0,
                "turnover_ratio": 8.88,
                "float_mv": 5_000_000_000.0,
                "total_mv": 6_000_000_000.0,
                "close": cur_close["600001"],
                "pct_chg": 10.0,
                "source": "tushare.limit_list_d",
            }
        ],
        now_iso,
    )
    store.update_limit_board_theme(
        [
            {
                "symbol": "600001",
                "trade_date": d_last,
                "board_type": "3连板",
                "theme": "AI算力、国产替代",
                "limit_reason": "算力订单爆发",
            }
        ],
        now_iso,
    )

    # 4 大指数（近 5 日）
    idx_rows = []
    for code, base_v in (
        ("000001.SH", 3400.0),
        ("399001.SZ", 11000.0),
        ("399006.SZ", 2200.0),
        ("000300.SH", 4000.0),
    ):
        for offset, td in enumerate(dates[-5:]):
            c_v = round(base_v * (1.0 + 0.005 * offset), 2)
            p_v = round(base_v * (1.0 + 0.005 * max(0, offset - 1)), 2)
            idx_rows.append(
                {
                    "ts_code": code,
                    "trade_date": td,
                    "open": p_v,
                    "high": round(c_v * 1.005, 2),
                    "low": round(p_v * 0.995, 2),
                    "close": c_v,
                    "pre_close": p_v,
                    "change": round(c_v - p_v, 2),
                    "pct_chg": round((c_v / p_v - 1.0) * 100.0, 2),
                    "volume": 300_000_000.0,
                    "amount": 500_000_000_000.0,
                }
            )
    store.upsert_index_daily(idx_rows, now_iso)

    # kline_daily_extras（仅给主板股写入，留 300001/430001/000002 无 extras 以测推导逻辑）
    store.upsert_daily_extras(
        [
            {
                "symbol": "600001",
                "trade_date": d_last,
                "pe_ttm": 28.5,
                "pb": 3.2,
                "ps_ttm": 4.1,
                "turnover_rate": 8.88,
                "turnover_rate_f": 11.2,
                "volume_ratio": 2.35,
                "total_mv": 6_000_000_000.0,
                "circ_mv": 5_000_000_000.0,
                "up_limit": cur_close["600001"],
                "down_limit": _round_px(cur_close["600001"] / 1.10 * 0.90),
                "adj_factor": 1.0,
            },
            {
                "symbol": "000001",
                "trade_date": d_last,
                "pe_ttm": 5.2,
                "pb": 0.48,
                "turnover_rate": 1.25,
                "volume_ratio": 1.12,
                "total_mv": 220_000_000_000.0,
                "circ_mv": 210_000_000_000.0,
                "up_limit": cur_close["000001"],
                "down_limit": _round_px(cur_close["000001"] / 1.10 * 0.90),
                "adj_factor": 142.0,
            },
        ],
        now_iso,
    )

    # moneyflow_daily
    mf_rows = []
    for td in dates[-5:]:
        mf_rows.append(
            {
                "symbol": "600001",
                "trade_date": td,
                "buy_sm_amount": 5_000_000.0,
                "sell_sm_amount": 8_000_000.0,
                "buy_md_amount": 12_000_000.0,
                "sell_md_amount": 10_000_000.0,
                "buy_lg_amount": 35_000_000.0,
                "sell_lg_amount": 15_000_000.0,
                "buy_elg_amount": 60_000_000.0,
                "sell_elg_amount": 20_000_000.0,
                "net_mf_amount": 59_000_000.0,
            }
        )
    store.upsert_moneyflow(mf_rows, now_iso)

    # market_capital_flow（北向资金）
    store.upsert_market_capital_flow(
        [
            {
                "trade_date": td,
                "hgt": 1_500_000_000.0,
                "sgt": 2_000_000_000.0,
                "north_money": 3_500_000_000.0,
                "south_money": 1_200_000_000.0,
            }
            for td in dates[-5:]
        ],
        now_iso,
    )

    # hsgt_top10_daily
    store.upsert_hsgt_top10(
        [
            {
                "trade_date": d_last,
                "symbol": "600001",
                "market_type": "1",
                "ts_code": "600001.SH",
                "name": "算力龙头",
                "close": cur_close["600001"],
                "change": 10.0,
                "rank_no": 1,
                "amount": 900_000_000.0,
                "net_amount": 320_000_000.0,
                "buy_amount": 610_000_000.0,
                "sell_amount": 290_000_000.0,
                "source": "tushare.hsgt_top10",
            }
        ],
        now_iso,
    )

    # 游资名录 + 龙虎榜 + 席位
    store.upsert_hot_money_seats(
        [
            {
                "seat_name": "章盟主",
                "org_code": "HM001",
                "category": "顶级游资",
                "description": "擅长主线核心大容量标的",
                "orgs": ["国泰君安证券上海江苏路证券营业部"],
                "appear_count": 42,
                "last_trade_date": d_last,
                "source": "tushare.hm_list",
            },
            {
                "seat_name": "消闲派",
                "org_code": "HM002",
                "category": "一线游资",
                "description": "聚焦连板接力",
                "orgs": ["国泰君安证券宜昌珍珠路证券营业部"],
                "appear_count": 30,
                "last_trade_date": d_last,
                "source": "tushare.hm_list",
            },
        ],
        now_iso,
    )
    store.upsert_dragon_tiger(
        [
            {
                "symbol": "600001",
                "trade_date": d_last,
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "name": "算力龙头",
                "close": cur_close["600001"],
                "pct_change": 10.0,
                "turnover_rate": 8.88,
                "amount": 500_000_000.0,
                "l_buy": 120_000_000.0,
                "l_sell": 40_000_000.0,
                "l_amount": 160_000_000.0,
                "net_amount": 80_000_000.0,
                "net_rate": 16.0,
                "amount_rate": 32.0,
                "float_values": 5_000_000_000.0,
                "source": "tushare.top_list",
            }
        ],
        now_iso,
    )
    store.upsert_dragon_tiger_seats(
        [
            {
                "trade_date": d_last,
                "symbol": "600001",
                "seat_name": "国泰君安证券上海江苏路证券营业部",
                "side": "buy",
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "stock_name": "算力龙头",
                "buy_amount": 80_000_000.0,
                "buy_rate": 16.0,
                "sell_amount": 0.0,
                "sell_rate": 0.0,
                "net_amount": 80_000_000.0,
                "source": "tushare.top_inst",
            },
            {
                "trade_date": d_last,
                "symbol": "600001",
                "seat_name": "东方财富证券拉萨团结路第二证券营业部",
                "side": "sell",
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "stock_name": "算力龙头",
                "buy_amount": 5_000_000.0,
                "buy_rate": 1.0,
                "sell_amount": 30_000_000.0,
                "sell_rate": 6.0,
                "net_amount": -25_000_000.0,
                "source": "tushare.top_inst",
            },
        ],
        now_iso,
    )

    return {
        "dates": dates,
        "d_prev2": d_prev2,
        "d_prev1": d_prev1,
        "d_last": d_last,
        "store": store,
    }


class _StubProvider:
    async def get_trade_days(self, min_days: int = 0) -> pd.DataFrame:
        return pd.DataFrame({"trade_date": _trade_dates(30, end="2026-04-30")})


class _StubFunnelService:
    def __init__(self, *, fail_concepts: bool = False) -> None:
        self.fail_concepts = fail_concepts
        self.entries = {
            "600001": {
                "symbol": "600001",
                "name": "算力龙头",
                "concept_tags": [
                    {
                        "name": "AI算力",
                        "rank": 1,
                        "color": "#F43F5E",
                        "heat": 95.0,
                        "change_pct": 5.2,
                        "limit_up_count": 8,
                        "up_count": 45,
                        "down_count": 3,
                        "leader": "算力龙头",
                    }
                ],
            }
        }

    async def get_funnel(self, trade_date: str | None = None) -> FunnelResponse:
        return FunnelResponse(
            trade_date="2026-04-30",
            updated_at=now_cn().isoformat(),
            pools={"candidate": [], "focus": [], "buy": []},
            stats={"candidate": 5, "focus": 2, "buy": 1},
        )

    async def get_hot_concepts(
        self, trade_date: str | None = None
    ) -> HotConceptResponse:
        if self.fail_concepts:
            raise RuntimeError("simulated upstream failure")
        return HotConceptResponse(
            trade_date="2026-04-30",
            updated_at=now_cn().isoformat(),
            frozen=False,
            items=[
                HotConceptItem(
                    name="AI算力",
                    heat=95.0,
                    change_pct=5.2,
                    limit_up_count=8,
                    up_count=45,
                    down_count=3,
                    leader="算力龙头",
                    selected_count=1,
                )
            ],
        )

    async def get_hot_stocks(
        self, trade_date: str | None = None
    ) -> HotStocksResponse:
        return HotStocksResponse(
            trade_date="2026-04-30",
            updated_at=now_cn().isoformat(),
            frozen=False,
            items=[
                HotStockItem(
                    rank=1,
                    symbol="600001",
                    name="算力龙头",
                    latest_price=13.5,
                    change_pct=10.0,
                    change_amount=1.23,
                    cumulative_10d_pct=35.0,
                )
            ],
        )


class _StubNoticeService:
    def __init__(self) -> None:
        self.entries = {
            "600001": {
                "symbol": "600001",
                "name": "算力龙头",
                "pool": "buy",
                "score": 88.0,
                "reason": "重大合同",
                "notices": [
                    {
                        "title": "关于签订10亿元算力中心重大合同的公告",
                        "notice_type": "重大合同",
                        "notice_date": "2026-04-30",
                        "url": "https://example.com/notice/1",
                    }
                ],
            }
        }


def _build_test_app(
    pg_dsn: str,
    *,
    migrate: bool = True,
    fail_concepts: bool = False,
) -> FastAPI:
    if migrate:
        migrate_all(pg_dsn)
        kline_store = KlineSQLiteStore(pg_dsn)
        paper_trading = PaperTradingService(dsn=pg_dsn)
        job_store = JobStore(dsn=pg_dsn)
        job_manager = JobManager(job_store)
        kline_cache_service = SimpleNamespace(get_stats=kline_store.get_stats)
    else:
        # 零表极端场景：连 migrate_all 都不运行，验证只读端点永不 500
        kline_store = SimpleNamespace(dsn=pg_dsn)
        paper_trading = SimpleNamespace(
            get_summary=lambda: {"open_count": 0, "closed_count": 0, "total_asset": 1_000_000}
        )
        job_manager = SimpleNamespace(
            submit=None, get_job=lambda _id: None, list_jobs=lambda **_kw: []
        )
        kline_cache_service = SimpleNamespace(
            get_stats=lambda: {
                "symbol_count": 0,
                "row_count": 0,
                "min_date": "",
                "max_date": "",
            }
        )

    container = SimpleNamespace(
        database_url=pg_dsn,
        provider=_StubProvider(),
        kline_store=kline_store,
        kline_cache_service=kline_cache_service,
        funnel_service=_StubFunnelService(fail_concepts=fail_concepts),
        notice_service=_StubNoticeService(),
        paper_trading=paper_trading,
        job_manager=job_manager,
    )

    app = FastAPI()
    app.include_router(dashboard_router.router, prefix="/api")
    app.include_router(jobs_router.router, prefix="/api")
    app.dependency_overrides[get_container] = lambda: container
    clear_enrichment_cache()
    dashboard_router.clear_dashboard_cache()
    return app


# ─── 1. 本地自算回填测试 ─────────────────────────────────────────


def test_backfill_local_daban_and_sentiment_preserves_tushare_and_computes_ladder_and_sentiment(
    pg_dsn: str,
) -> None:
    seeded = _seed_rich_pg(pg_dsn)
    d_prev2, d_prev1, d_last = seeded["d_prev2"], seeded["d_prev1"], seeded["d_last"]
    store: KlineSQLiteStore = seeded["store"]

    res = backfill_local_daban_and_sentiment(pg_dsn, lookback_days=25)
    assert res["status"] == "ok"
    assert res["trade_dates_processed"] == 25
    assert res["limit_board_preserved"] == 1
    assert res["limit_board_inserted"] >= 8
    assert res["limit_ladder_upserted"] >= 3
    assert res["sentiment_upserted"] >= 20

    # 1) 验证既有 Tushare 真数据（600001 @ d_last）丝毫未被覆盖
    d_last_rows = {
        r["symbol"]: r for r in store.get_limit_board_daily(d_last, limit=500)
    }
    ts_row = d_last_rows["600001"]
    assert ts_row["source"] == "tushare.limit_list_d"
    assert ts_row["first_time"] == "09:25:00"
    assert ts_row["fd_amount"] == pytest.approx(123_456_789.0)
    assert ts_row["theme"] == "AI算力、国产替代"
    assert ts_row["limit_times"] == 3

    # 2) 验证主板/创业板/北交所/ST 涨跌停与炸板推导正确 + 连板高度递推正确
    assert d_last_rows["000001"]["limit_flag"] == "U"
    assert d_last_rows["000001"]["limit_times"] == 2  # D-1 首板 -> D 2连板
    assert d_last_rows["600002"]["limit_flag"] == "Z"  # 炸板
    assert d_last_rows["600003"]["limit_flag"] == "D"  # 跌停
    assert d_last_rows["300001"]["limit_flag"] == "U"  # 创业板 ±20%
    assert d_last_rows["430001"]["limit_flag"] == "U"  # 北交所 ±30%
    assert d_last_rows["000002"]["limit_flag"] == "U"  # ST ±5%
    assert "600004" not in d_last_rows

    d_prev1_rows = {r["symbol"]: r for r in store.get_limit_board_daily(d_prev1)}
    assert d_prev1_rows["600001"]["limit_times"] == 2
    assert d_prev1_rows["000001"]["limit_times"] == 1
    assert d_prev1_rows["600002"]["limit_times"] == 1

    d_prev2_rows = {r["symbol"]: r for r in store.get_limit_board_daily(d_prev2)}
    assert d_prev2_rows["600001"]["limit_times"] == 1

    # 3) 验证连板天梯与真实晋级率：
    # D-1 有 2 个 1 板(000001, 600002) 和 1 个 2 板(600001)；
    # D 有 1 个 2 板(000001) 和 1 个 3 板(600001) -> 1进2=1/2=0.5, 2进3=1/1=1.0
    ladder_last = {item["ladder_level"]: item for item in store.get_limit_ladder(d_last)}
    assert ladder_last[3]["stock_count"] == 1
    assert ladder_last[3]["prev_level_count"] == 1
    assert ladder_last[3]["promotion_ratio"] == pytest.approx(1.0)
    assert ladder_last[3]["fd_amount_sum"] == pytest.approx(123_456_789.0)
    assert ladder_last[2]["stock_count"] == 1
    assert ladder_last[2]["prev_level_count"] == 2
    assert ladder_last[2]["promotion_ratio"] == pytest.approx(0.5)

    # 4) 验证 market_sentiment_daily 落库正确（含六阶段情绪周期与非空分数）
    with pg_connection(pg_dsn) as conn:
        s_row = conn.execute(
            "SELECT * FROM market_sentiment_daily WHERE trade_date = %s",
            (d_last,),
        ).fetchone()
    assert s_row is not None
    assert s_row["regime"] in ALL_REGIMES
    assert 0.0 <= float(s_row["sentiment_score"]) <= 100.0
    assert s_row["max_board_height"] == 3
    assert s_row["limit_up_count"] >= 3

    # 5) 幂等性：再次执行回填不重复插入且继续保留 Tushare 真数据
    res2 = backfill_local_daban_and_sentiment(pg_dsn, lookback_days=25)
    assert res2["limit_board_inserted"] == 0
    ts_row_after = {
        r["symbol"]: r for r in store.get_limit_board_daily(d_last, limit=500)
    }["600001"]
    assert ts_row_after["first_time"] == "09:25:00"
    assert ts_row_after["fd_amount"] == pytest.approx(123_456_789.0)


# ─── 2. 技术指标纯函数数值准确性与零 NaN 校验 ─────────────────────


def test_compute_technical_indicators_accuracy_and_no_nan() -> None:
    rows = []
    base_d = dt.date(2026, 1, 1)
    for i in range(70):
        # 构造带轻微波动的上升序列
        close = round(10.0 + i * 0.2 + (0.3 if i % 2 == 0 else -0.1), 4)
        rows.append(
            {
                "date": (base_d + dt.timedelta(days=i)).isoformat(),
                "open": close - 0.1,
                "high": close + 0.2,
                "low": close - 0.2,
                "close": close,
                "volume": 10000.0,
            }
        )
    ind = compute_technical_indicators(rows)
    # 严格 JSON 无 NaN/Inf
    dumped = json.dumps(ind, allow_nan=False)
    assert "NaN" not in dumped and "Infinity" not in dumped

    assert len(ind["dates"]) == 70
    assert ind["ma5"][:4] == [None, None, None, None]
    expected_ma5_last = round(sum(r["close"] for r in rows[-5:]) / 5.0, 4)
    assert ind["ma5"][-1] == pytest.approx(expected_ma5_last)

    expected_ma20_last = round(sum(r["close"] for r in rows[-20:]) / 20.0, 4)
    assert ind["ma20"][-1] == pytest.approx(expected_ma20_last)
    assert ind["ma60"][58] is None
    assert ind["ma60"][59] is not None

    # BOLL(20, 2) 严格满足 upper >= mid >= lower，且 mid == ma20
    assert ind["boll"]["mid"][-1] == pytest.approx(expected_ma20_last)
    assert ind["boll"]["upper"][-1] > ind["boll"]["mid"][-1] > ind["boll"]["lower"][-1]

    # MACD 与 RSI 数值区间有效
    assert ind["macd"]["dif"][-1] is not None
    assert ind["macd"]["dea"][-1] is not None
    assert ind["macd"]["hist"][-1] == pytest.approx(
        round(2.0 * (ind["macd"]["dif"][-1] - ind["macd"]["dea"][-1]), 4),
        abs=1e-3,
    )
    for key in ("rsi6", "rsi12", "rsi24"):
        val = ind["rsi"][key][-1]
        assert val is not None and 0.0 <= val <= 100.0

    # 边界：空序列与平盘序列不崩溃、不产出 NaN
    empty_ind = compute_technical_indicators([])
    assert empty_ind["dates"] == []
    flat_rows = [{"date": f"2026-01-{i + 1:02d}", "close": 10.0} for i in range(15)]
    flat_ind = compute_technical_indicators(flat_rows)
    assert flat_ind["rsi"]["rsi6"][-1] == 50.0
    json.dumps(flat_ind, allow_nan=False)


# ─── 3. 全部 REST API 端点完整契约与性能测试 ───────────────────────


def test_all_dashboard_and_daban_endpoints_with_seeded_data(pg_dsn: str) -> None:
    seeded = _seed_rich_pg(pg_dsn)
    d_last = seeded["d_last"]
    backfill_local_daban_and_sentiment(pg_dsn, lookback_days=25)

    app = _build_test_app(pg_dsn)
    with TestClient(app) as client:
        # 1) GET /api/dashboard/overview
        resp = client.get("/api/dashboard/overview")
        assert resp.status_code == 200
        ov = resp.json()
        json.dumps(ov, allow_nan=False)
        for field in (
            "server_time",
            "market_session",
            "is_trading_day",
            "indices",
            "breadth",
            "sentiment",
            "capital_flow",
            "hot_concepts",
            "hot_stocks",
            "funnel_stats",
            "limit_board_summary",
            "paper_summary",
            "kline_stats",
            "timing_plan",
        ):
            assert field in ov, f"missing field in overview: {field}"
        assert ov["degraded_sections"] == []
        assert len(ov["indices"]["items"]) == 4
        assert ov["sentiment"]["available"] is True
        assert ov["sentiment"]["latest"]["regime"] in ALL_REGIMES
        assert len(ov["capital_flow"]["items"]) == 5
        assert ov["funnel_stats"]["total"] == 8
        assert ov["limit_board_summary"]["limit_up_count"] >= 4
        assert ov["timing_plan"]["available"] is True

        # 2) GET /api/market/indices
        r_idx = client.get("/api/market/indices?days=30")
        assert r_idx.status_code == 200
        idx_data = r_idx.json()
        assert idx_data["trade_date"] == d_last
        assert [i["ts_code"] for i in idx_data["items"]] == [
            "000001.SH",
            "399001.SZ",
            "399006.SZ",
            "000300.SH",
        ]
        assert len(idx_data["items"][0]["sparkline"]) == 5

        # 3) GET /api/market/breadth
        r_br = client.get(f"/api/market/breadth?trade_date={d_last}")
        assert r_br.status_code == 200
        br = r_br.json()
        assert br["trade_date"] == d_last
        assert br["total_stocks"] == 8
        assert br["up_count"] + br["down_count"] + br["flat_count"] == 8
        assert len(br["distribution"]) == 11
        assert sum(b["count"] for b in br["distribution"]) == 8
        assert br["limit_up_count"] == 5
        assert br["limit_down_count"] == 1
        assert br["broken_board_count"] == 1
        assert br["max_board_height"] == 3
        assert br["total_amount_yi"] > 0

        # 4) GET /api/stock/{symbol}/profile
        r_prof = client.get("/api/stock/600001/profile?days=25")
        assert r_prof.status_code == 200
        prof = r_prof.json()
        json.dumps(prof, allow_nan=False)
        assert prof["symbol"] == "600001"
        assert prof["name"] == "算力龙头"
        assert prof["latest"] is not None
        assert len(prof["kline"]) == 25
        assert "ma5" in prof["kline"][-1]
        assert "macd" in prof["indicators"] and "rsi" in prof["indicators"]
        assert prof["valuation"]["pe_ttm"] == pytest.approx(28.5)
        assert len(prof["moneyflow"]["items"]) == 5
        assert prof["moneyflow"]["latest"]["main_net_inflow"] == pytest.approx(
            60_000_000.0
        )
        assert prof["limit_history"]["stats"]["limit_up_count"] == 3
        assert len(prof["dragon_tiger"]["records"]) == 1
        assert len(prof["dragon_tiger"]["seats"]) == 2
        assert prof["dragon_tiger"]["hot_money_analysis"] is not None
        assert len(prof["concepts"]) >= 1
        assert len(prof["notices"]) == 1

        # 5) GET /api/stocks/search（含热查询响应速度验证）
        r_s1 = client.get("/api/stocks/search?q=600001")
        assert r_s1.status_code == 200
        assert r_s1.json()["items"][0]["symbol"] == "600001"

        t0 = time.perf_counter()
        r_s2 = client.get("/api/stocks/search?q=平安")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert r_s2.status_code == 200
        assert r_s2.json()["items"][0]["symbol"] == "000001"
        assert elapsed_ms < 200.0

        # 6) GET /api/daban/overview
        r_db = client.get("/api/daban/overview")
        assert r_db.status_code == 200
        db_ov = r_db.json()
        assert db_ov["trade_date"] == d_last
        assert db_ov["limit_board"]["counts"]["U"] == 5
        assert db_ov["limit_board"]["counts"]["Z"] == 1
        assert db_ov["limit_board"]["counts"]["D"] == 1
        assert len(db_ov["limit_ladder"]) >= 2
        assert db_ov["dragon_tiger"]["count"] == 1
        assert db_ov["hsgt_top10"]["count"] == 1

        # 7) GET /api/daban/timing/plan
        r_tp = client.get("/api/daban/timing/plan")
        assert r_tp.status_code == 200
        tp = r_tp.json()
        assert tp["available"] is True
        assert tp["regime"] in ALL_REGIMES
        assert 0.0 <= tp["max_total_position_pct"] <= 100.0
        assert 0.0 <= tp["max_single_position_pct"] <= 100.0
        assert tp["risk_level"] in ("normal", "caution", "high", "halt")
        assert len(tp["forbidden"]) == len(set(tp["forbidden"]))
        assert not (
            "禁止 3 板以上" in tp["forbidden"] and "禁止买入 3 板及以上" in tp["forbidden"]
        )

        # 8) GET /api/daban/hotmoney/summary
        r_hm = client.get("/api/daban/hotmoney/summary")
        assert r_hm.status_code == 200
        hm = r_hm.json()
        assert hm["seat_directory_count"] == 2
        assert len(hm["active_seats"]) == 2
        assert hm["active_seats"][0]["hot_money_label"] == "章盟主"
        assert hm["active_seats"][0]["seat_category"] == "hotmoney"
        assert hm["active_seats"][1]["seat_category"] == "broker"
        assert hm["coverage"]["status"] == "ready"

        # 9) GET /api/daban/factors/capability & GET /api/daban/factors/{symbol}
        r_cap = client.get("/api/daban/factors/capability")
        assert r_cap.status_code == 200
        cap = r_cap.json()
        assert cap["total_factors"] == 137
        assert set(cap["families"].keys()) == {"28", "29", "30", "31"}

        r_fac = client.get("/api/daban/factors/600001")
        assert r_fac.status_code == 200
        fac = r_fac.json()
        json.dumps(fac, allow_nan=False)
        assert fac["symbol"] == "600001"
        assert fac["total_count"] == 137
        assert fac["ready"] is True
        assert fac["available_count"] > 0
        assert fac["available_count"] + fac["missing_count"] == 137

        # 10) POST /api/jobs/daban-backfill（sync=true & 异步 202）
        r_sync = client.post("/api/jobs/daban-backfill?days=10&sync=true")
        assert r_sync.status_code == 200
        assert r_sync.json()["status"] == "ok"

        r_async = client.post("/api/jobs/daban-backfill?days=10")
        assert r_async.status_code == 202
        job_id = r_async.json()["job_id"]
        assert r_async.json()["poll_url"] == f"/api/jobs/{job_id}"
        # 轮询至任务完成
        final_status = ""
        for _ in range(60):
            jr = client.get(f"/api/jobs/{job_id}")
            assert jr.status_code == 200
            final_status = jr.json()["status"]
            if final_status in ("succeeded", "failed"):
                break
            time.sleep(0.05)
        assert final_status == "succeeded"

        # 11) 非法参数 400 校验
        assert client.get("/api/market/breadth?trade_date=bad-date").status_code == 400
        assert client.get("/api/stock/NOTCODE/profile").status_code == 400
        assert client.get("/api/daban/factors/abc").status_code == 400
        assert (
            client.get("/api/daban/overview?trade_date=2026-99-99").status_code == 400
        )


def test_dashboard_overview_partial_degradation_still_200(pg_dsn: str) -> None:
    _seed_rich_pg(pg_dsn)
    app = _build_test_app(pg_dsn, fail_concepts=True)
    client = TestClient(app)

    resp = client.get("/api/dashboard/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert "hot_concepts" in body["degraded_sections"]
    assert body["hot_concepts"]["items"] == []
    # 其余正常区块未受拖累
    assert len(body["indices"]["items"]) == 4


# ─── 4. 空库与缺表极端场景优雅降级（全 200 永不 500）──────────────


@pytest.mark.parametrize("migrate", [True, False])
def test_all_endpoints_graceful_degradation_on_empty_or_missing_tables(
    pg_dsn: str,
    migrate: bool,
) -> None:
    app = _build_test_app(pg_dsn, migrate=migrate)
    client = TestClient(app)

    endpoints = [
        "/api/dashboard/overview",
        "/api/market/indices",
        "/api/market/breadth",
        "/api/stock/000001/profile",
        "/api/stocks/search?q=000001",
        "/api/daban/overview",
        "/api/daban/timing/plan",
        "/api/daban/hotmoney/summary",
        "/api/daban/factors/capability",
        "/api/daban/factors/000001",
    ]
    for path in endpoints:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} failed with {resp.status_code}: {resp.text}"
        body = resp.json()
        json.dumps(body, allow_nan=False)

    tp = client.get("/api/daban/timing/plan").json()
    assert tp["available"] is False
    assert tp["risk_level"] == "caution"
    assert tp["max_total_position_pct"] == 50.0


# ─── 5. 盘后自动串联：_run_limit_board_safely 自动落库情绪周期 ─────


def test_kline_cache_service_post_close_hook_computes_sentiment_and_isolates_error(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded = _seed_rich_pg(pg_dsn)
    d_last = seeded["d_last"]
    store: KlineSQLiteStore = seeded["store"]

    class _FakeLimitBoardService:
        def __init__(self) -> None:
            self.called_dates: list[str] = []

        async def sync_trade_date(
            self, trade_date: str, trigger_mode: str = "auto"
        ) -> dict[str, Any]:
            self.called_dates.append(trade_date)
            return {"status": "ok"}

    lb_svc = _FakeLimitBoardService()
    cache_svc = KlineCacheService(
        provider=_StubProvider(),  # type: ignore[arg-type]
        store=store,
        limit_board_service=lb_svc,
    )

    asyncio.run(cache_svc._run_limit_board_safely(d_last, "auto"))
    assert lb_svc.called_dates == [d_last]

    with pg_connection(pg_dsn) as conn:
        row = conn.execute(
            "SELECT * FROM market_sentiment_daily WHERE trade_date = %s",
            (d_last,),
        ).fetchone()
    assert row is not None
    assert row["regime"] in ALL_REGIMES

    # 情绪计算抛出异常时必须被完全隔离，绝不向上传播
    import app.services.market_enrichment_service as mes

    monkeypatch.setattr(
        mes,
        "compute_and_persist_sentiment_for_date",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    asyncio.run(cache_svc._run_limit_board_safely(d_last, "auto"))


# ─── 6. CLI 脚本与 MCP 新工具测试 ────────────────────────────────


def test_backfill_cli_entrypoint(pg_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_rich_pg(pg_dsn)
    rc = backfill_cli.main(["--days", "25", "--dsn", pg_dsn])
    assert rc == 0
    out = capsys.readouterr().out
    assert "limit_board_preserved=1" in out
    assert "sentiment_upserted=" in out


def test_mcp_server_new_read_only_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any] | None]] = []

    async def _fake_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        calls.append((path, params))
        if path == "/api/market/sentiment/latest":
            return {"available": True, "latest": {"regime": "发酵", "sentiment_score": 68.0}}
        if path == "/api/market/sentiment/history":
            return {"count": 1, "items": [{"trade_date": "2026-04-30", "regime": "发酵"}]}
        return {"ok": True, "path": path, "params": params}

    monkeypatch.setattr(mcp_server, "_get", _fake_get)

    s_out = json.loads(asyncio.run(mcp_server.get_market_sentiment(limit=15)))
    assert s_out["available"] is True
    assert s_out["latest"]["regime"] == "发酵"
    assert len(s_out["history"]) == 1

    b_out = json.loads(asyncio.run(mcp_server.get_market_breadth("2026-04-30")))
    assert b_out["path"] == "/api/market/breadth"
    assert b_out["params"] == {"trade_date": "2026-04-30"}

    d_out = json.loads(asyncio.run(mcp_server.get_daban_overview("2026-04-30")))
    assert d_out["path"] == "/api/daban/overview"

    p360 = json.loads(asyncio.run(mcp_server.get_stock_profile_360("000001", days=90)))
    assert p360["path"] == "/api/stock/000001/profile"
    assert p360["params"] == {"days": 90}

    ps = json.loads(asyncio.run(mcp_server.get_paper_summary()))
    assert ps["path"] == "/api/paper/summary"

    # 非法股票代码必须被 _check_symbol 拦截
    with pytest.raises(ValueError):
        asyncio.run(mcp_server.get_stock_profile_360("../etc"))


# ─── 7. 打板风控红线去重与龙虎榜席位角色分层回归测试 ─────────────


def test_daban_timing_plan_forbidden_dedup_across_all_regimes(pg_dsn: str) -> None:
    """全部六阶段情绪周期的 forbidden 均无重复或边界冲突，退潮期仅输出单条准确板数红线。"""
    migrate_all(pg_dsn)
    now_iso = now_cn().isoformat()

    expected_board_clause = {
        "冰点": "禁止买入 2 板及以上高位票",
        "修复": "禁止买入 2 板及以上高位票",
        "发酵": "禁止买入 4 板及以上高位票",
        "高潮": "禁止买入 4 板及以上高位票",
        "分歧": "禁止买入 3 板及以上高位票",
        "退潮": "禁止买入 3 板及以上高位票",
    }

    with pg_connection(pg_dsn) as conn:
        for idx, regime in enumerate(ALL_REGIMES):
            td = f"2026-05-{idx + 1:02d}"
            payload = {"trade_date": td, "regime": regime, "sentiment_score": 45.0}
            conn.execute(
                """
                INSERT INTO market_sentiment_daily (
                    trade_date, sentiment_score, regime, limit_up_count,
                    limit_down_count, broken_board_rate, max_board_height,
                    first_board_count, continuation_count, promotion_rate,
                    payload_json, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(trade_date) DO UPDATE SET
                    regime=excluded.regime,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (
                    td,
                    45.0,
                    regime,
                    30,
                    5,
                    0.2,
                    3,
                    20,
                    10,
                    0.25,
                    json.dumps(payload, ensure_ascii=False),
                    now_iso,
                ),
            )

    clear_enrichment_cache()
    for idx, regime in enumerate(ALL_REGIMES):
        td = f"2026-05-{idx + 1:02d}"
        plan = get_daban_timing_plan(pg_dsn, trade_date=td)
        assert plan["available"] is True
        assert plan["regime"] == regime
        forbidden = plan["forbidden"]

        # 严格无重复，绝不出现「禁止 3 板以上」与「禁止买入 3 板及以上」并存
        assert len(forbidden) == len(set(forbidden))
        assert "禁止 3 板以上" not in forbidden
        assert "禁止买入 3 板及以上" not in forbidden
        assert expected_board_clause[regime] in forbidden

        # 板数/高位板约束条款严格收敛为 1 条
        board_clauses = [
            item
            for item in forbidden
            if ("板以上" in item or "板及以上" in item or "高位板" in item)
        ]
        assert board_clauses == [expected_board_clause[regime]], (
            f"regime={regime} 存在重复/冲突板数红线: {forbidden}"
        )

    # 重点核对退潮期文案
    ebb_plan = get_daban_timing_plan(
        pg_dsn, trade_date=f"2026-05-{list(ALL_REGIMES).index('退潮') + 1:02d}"
    )
    assert ebb_plan["forbidden"] == ["禁止新开仓", "禁止买入 3 板及以上高位票"]


def test_daban_hotmoney_active_seats_categories_and_sorting(pg_dsn: str) -> None:
    """active_seats 正确标注 5 类 seat_category，规范机构标签，并将 retail 排在机构/游资/北向/券商之后。"""
    migrate_all(pg_dsn)
    store = KlineSQLiteStore(pg_dsn)
    now_iso = now_cn().isoformat()
    td = "2026-12-31"

    store.upsert_hot_money_seats(
        [
            {
                "seat_name": "章盟主",
                "org_code": "HM001",
                "category": "顶级游资",
                "description": "主线龙头",
                "orgs": ["国泰君安证券上海江苏路证券营业部"],
                "appear_count": 40,
                "last_trade_date": td,
                "source": "tushare.hm_list",
            },
            {
                "seat_name": "某特殊机构专用",
                "org_code": "HM099",
                "category": "机构",
                "description": "用于验证 hot_money_label == seat_name 规范化",
                "orgs": ["某特殊机构专用"],
                "appear_count": 20,
                "last_trade_date": td,
                "source": "tushare.hm_list",
            },
        ],
        now_iso,
    )
    store.upsert_dragon_tiger_seats(
        [
            {
                "trade_date": td,
                "symbol": "600001",
                "seat_name": "中小投资者",
                "side": "buy",
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "stock_name": "算力龙头",
                "buy_amount": 300_000_000.0,
                "sell_amount": 0.0,
                "net_amount": 300_000_000.0,
                "source": "tushare.top_inst",
            },
            {
                "trade_date": td,
                "symbol": "600001",
                "seat_name": "其他自然人",
                "side": "buy",
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "stock_name": "算力龙头",
                "buy_amount": 150_000_000.0,
                "sell_amount": 0.0,
                "net_amount": 150_000_000.0,
                "source": "tushare.top_inst",
            },
            {
                "trade_date": td,
                "symbol": "600001",
                "seat_name": "某特殊机构专用",
                "side": "buy",
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "stock_name": "算力龙头",
                "buy_amount": 90_000_000.0,
                "sell_amount": 0.0,
                "net_amount": 90_000_000.0,
                "source": "tushare.top_inst",
            },
            {
                "trade_date": td,
                "symbol": "600001",
                "seat_name": "沪股通专用",
                "side": "buy",
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "stock_name": "算力龙头",
                "buy_amount": 70_000_000.0,
                "sell_amount": 0.0,
                "net_amount": 70_000_000.0,
                "source": "tushare.top_inst",
            },
            {
                "trade_date": td,
                "symbol": "600001",
                "seat_name": "国泰君安证券上海江苏路证券营业部",
                "side": "buy",
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "stock_name": "算力龙头",
                "buy_amount": 50_000_000.0,
                "sell_amount": 0.0,
                "net_amount": 50_000_000.0,
                "source": "tushare.top_inst",
            },
            {
                "trade_date": td,
                "symbol": "600001",
                "seat_name": "中信证券北京总部证券营业部",
                "side": "buy",
                "reason": "日涨幅偏离值达7%",
                "ts_code": "600001.SH",
                "stock_name": "算力龙头",
                "buy_amount": 20_000_000.0,
                "sell_amount": 0.0,
                "net_amount": 20_000_000.0,
                "source": "tushare.top_inst",
            },
        ],
        now_iso,
    )

    clear_enrichment_cache()
    hm = get_daban_hotmoney_summary(pg_dsn, trade_date=td, limit=20)
    seats = hm["active_seats"]
    assert len(seats) == 6

    by_name = {s["seat_name"]: s for s in seats}
    assert by_name["某特殊机构专用"]["seat_category"] == "institution"
    assert by_name["某特殊机构专用"]["hot_money_label"] == "机构专用"
    assert by_name["沪股通专用"]["seat_category"] == "northbound"
    assert by_name["国泰君安证券上海江苏路证券营业部"]["seat_category"] == "hotmoney"
    assert by_name["国泰君安证券上海江苏路证券营业部"]["hot_money_label"] == "章盟主"
    assert by_name["中信证券北京总部证券营业部"]["seat_category"] == "broker"
    assert by_name["中小投资者"]["seat_category"] == "retail"
    assert by_name["其他自然人"]["seat_category"] == "retail"

    # 所有非 retail 席位必须排在 retail 之前（即便 retail 净买入额更大）
    categories = [s["seat_category"] for s in seats]
    assert categories == [
        "institution",
        "northbound",
        "hotmoney",
        "broker",
        "retail",
        "retail",
    ]
