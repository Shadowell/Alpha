"""单元测试：实时打板聚合服务（THS/东财解析、降级 PG、聚合缓存与路由契约）。"""

from __future__ import annotations

import asyncio
import math
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.dependencies import get_container
from app.routers.dashboard import router as dashboard_router
from app.services import realtime_daban_service as svc
from app.services.perf_cache import PERF_CACHE

# ─── Fixtures / Helpers ───────────────────────────────────────────


THS_BIG_DEAL_HTML = """
<table>
  <thead>
    <tr><th>成交时间</th><th>股票代码</th><th>股票简称</th><th>成交价格</th><th>成交量(股)</th><th>成交额(万元)</th><th>大单性质</th><th>涨跌幅</th><th>涨跌额</th><th>详细</th></tr>
  </thead>
  <tbody>
    <tr><td>2026-12-31 14:58:00</td><td>601899</td><td>紫金矿业</td><td>27.05</td><td>100000</td><td>270.50</td><td>买盘</td><td>8.90%</td><td>2.21</td><td>详细</td></tr>
    <tr><td>2026-12-31 14:57:10</td><td>300017</td><td>网宿科技</td><td>23.41</td><td>50000</td><td>117.05</td><td>卖盘</td><td>-2.10%</td><td>-0.50</td><td>详细</td></tr>
    <tr><td>2026-12-31 14:56:00</td><td>000001</td><td>平安银行</td><td>11.20</td><td>20000</td><td>22.40</td><td>中性盘</td><td>0.00%</td><td>0.00</td><td>详细</td></tr>
  </tbody>
</table>
"""

THS_STOCK_FLOW_HTML = """
<table>
  <tbody>
    <tr><td>1</td><td>601899</td><td>紫金矿业</td><td>27.05</td><td>9.98%</td><td>2.39%</td><td>75.10亿</td><td>55.01亿</td><td>20.09亿</td><td>130.10亿</td></tr>
    <tr><td>2</td><td>300017</td><td>网宿科技</td><td>23.41</td><td>19.99%</td><td>10.83%</td><td>33.37亿</td><td>24.66亿</td><td>8.71亿</td><td>58.03亿</td></tr>
    <tr><td>3</td><td>000002</td><td>*ST测试</td><td>5.00</td><td>5.00%</td><td>4.12%</td><td>8500万</td><td>3500万</td><td>5000万</td><td>1.20亿</td></tr>
    <tr><td>4</td><td>600519</td><td>贵州茅台</td><td>1500.00</td><td>1.20%</td><td>0.30%</td><td>10.00亿</td><td>11.20亿</td><td>-1.2亿</td><td>21.20亿</td></tr>
  </tbody>
</table>
"""

THS_CONCEPT_FLOW_HTML = """
<table>
  <tbody>
    <tr><td>1</td><td>融资融券</td><td>1000.00</td><td>1.20%</td><td>5000.00</td><td>4800.00</td><td>200.00</td><td>3200</td><td>测试A</td><td>10.00%</td><td>10.00</td></tr>
    <tr><td>2</td><td>深股通</td><td>1000.00</td><td>1.10%</td><td>2000.00</td><td>1900.00</td><td>100.00</td><td>1200</td><td>测试B</td><td>10.00%</td><td>10.00</td></tr>
    <tr><td>3</td><td>小众宽基测试</td><td>1000.00</td><td>0.50%</td><td>100.00</td><td>90.00</td><td>10.00</td><td>401</td><td>测试C</td><td>5.00%</td><td>10.00</td></tr>
    <tr><td>4</td><td>MSCI概念</td><td>1000.00</td><td>0.80%</td><td>300.00</td><td>290.00</td><td>10.00</td><td>250</td><td>测试D</td><td>5.00%</td><td>10.00</td></tr>
    <tr><td>5</td><td>数据安全</td><td>1144.16</td><td>7.86%</td><td>547.79</td><td>440.68</td><td>107.10</td><td>176</td><td>众诚科技</td><td>29.97%</td><td>27.58</td></tr>
    <tr><td>6</td><td>电子身份证</td><td>1356.32</td><td>7.40%</td><td>117.55</td><td>101.50</td><td>16.05</td><td>40</td><td>国芯科技</td><td>19.99%</td><td>37.88</td></tr>
  </tbody>
</table>
"""

THS_INDUSTRY_FLOW_HTML = """
<table>
  <tbody>
    <tr><td>1</td><td>软件开发</td><td>1870.02</td><td>7.71%</td><td>315.24</td><td>243.58</td><td>71.66</td><td>139</td><td>众诚科技</td><td>29.97%</td><td>27.58</td></tr>
    <tr><td>2</td><td>IT服务</td><td>10640.7</td><td>5.21%</td><td>226.74</td><td>184.91</td><td>41.83</td><td>129</td><td>博睿数据</td><td>19.99%</td><td>79.88</td></tr>
  </tbody>
</table>
"""


class _FakeConn:
    """极简 Mock PG 连接，按 SQL 关键字返回预设数据。"""

    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses

    def execute(self, sql: str, params: Any = None) -> SimpleNamespace:
        if "to_regclass" in sql:
            table_name = params[0] if params else ""
            exists = table_name in self._responses.get("tables", set())
            return SimpleNamespace(fetchone=lambda: {"exists": exists}, fetchall=lambda: [])
        if "MAX(trade_date)" in sql:
            for tbl in ("limit_board_daily", "moneyflow_daily", "kline_daily"):
                if tbl in sql:
                    val = self._responses.get(f"max_date_{tbl}")
                    return SimpleNamespace(fetchone=lambda v=val: {"d": v} if v else None, fetchall=lambda: [])
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
        if "FROM moneyflow_daily" in sql and "WHERE m.trade_date" in sql:
            rows = self._responses.get("moneyflow_rows", [])
            return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)
        if "FROM moneyflow_daily" in sql:
            rows = self._responses.get("orderbook_moneyflow", [])
            return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)
        if "FROM limit_board_daily" in sql:
            rows = self._responses.get("limit_board_rows", [])
            return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)
        if "FROM symbol_names" in sql:
            row = self._responses.get("symbol_name_row")
            return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [row] if row else [])
        if "FROM kline_daily_extras" in sql:
            row = self._responses.get("extras_row")
            return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [row] if row else [])
        if "FROM kline_daily" in sql:
            rows = self._responses.get("kline_rows", [])
            return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)
        return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])


def _make_fake_open_readonly(responses: dict[str, Any]):
    @contextmanager
    def _ctx(_dsn: str | None = None, *, dict_rows: bool = True):
        yield _FakeConn(responses)

    return _ctx


def _make_test_client() -> TestClient:
    app = FastAPI()
    app.include_router(dashboard_router, prefix="/api")
    dummy_container = SimpleNamespace(database_url="postgresql://alpha:alpha@127.0.0.1:5432/alpha")
    app.dependency_overrides[get_container] = lambda: dummy_container
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_daban_cache() -> None:
    PERF_CACHE.invalidate_prefix(("daban_realtime",))
    PERF_CACHE.invalidate_prefix(("daban_kpl_concept",))


# ─── 中文金额 / 百分比 / 时间解析 ─────────────────────────────────


def test_parse_cn_amount_and_pct_and_time() -> None:
    assert svc.parse_cn_amount("75.10亿", target_unit="yi") == 75.1
    assert svc.parse_cn_amount("-1.2亿", target_unit="yi") == -1.2
    assert svc.parse_cn_amount("8500万", target_unit="yi") == 0.85
    assert svc.parse_cn_amount("8500万", target_unit="wan") == 8500.0
    assert svc.parse_cn_amount("12345", target_unit="wan", default_unit="yuan") == 1.2345
    assert svc.parse_cn_amount("547.79", target_unit="yi", default_unit="yi") == 547.79
    assert svc.parse_cn_amount("1.5万亿", target_unit="yi") == 15000.0
    assert svc.parse_cn_amount("--", target_unit="yi") is None
    assert svc.parse_cn_amount("", target_unit="yi") is None
    assert svc.parse_cn_amount(None, target_unit="yi") is None
    assert svc.parse_cn_amount(float("nan"), target_unit="yi") is None
    assert svc.parse_cn_amount(float("inf"), target_unit="yi") is None

    assert svc.parse_pct("7.86%") == 7.86
    assert svc.parse_pct("-3.21%") == -3.21
    assert svc.parse_pct("--") is None
    assert svc.parse_pct(float("nan")) is None

    assert svc.format_em_time(92500) == "09:25:00"
    assert svc.format_em_time(145517) == "14:55:17"
    assert svc.format_em_time(0) == ""
    assert svc.format_em_time(None) == ""
    assert svc.format_em_time("09:30:05") == "09:30:05"


# ─── 同花顺 HTML 解析 ────────────────────────────────────────────


def test_parse_ths_big_deals_and_stock_flows() -> None:
    deals = svc.parse_ths_big_deals_html(THS_BIG_DEAL_HTML, limit=10)
    assert len(deals) == 3
    assert deals[0]["symbol"] == "601899"
    assert deals[0]["direction"] == "buy"
    assert deals[0]["amount_wan"] == 270.5
    assert deals[1]["direction"] == "sell"
    assert deals[2]["direction"] == "neutral"

    flows = svc.parse_ths_stock_flows_html(THS_STOCK_FLOW_HTML, limit=10)
    assert len(flows) == 4
    assert flows[0]["inflow_yi"] == 75.1
    assert flows[0]["net_yi"] == 20.09
    assert flows[0]["is_limit_up"] is True
    assert flows[1]["is_limit_up"] is True  # 创业板 19.99%
    assert flows[2]["inflow_yi"] == 0.85  # 8500万 -> 0.85亿
    assert flows[2]["is_limit_up"] is True  # ST 5.00%
    assert flows[3]["net_yi"] == -1.2
    assert flows[3]["is_limit_up"] is False


def test_parse_ths_stock_flows_wan_to_yi_precision() -> None:
    flows = svc.parse_ths_stock_flows_html(THS_STOCK_FLOW_HTML, limit=10)
    # 8500万 = 0.85亿
    assert flows[2]["inflow_yi"] == 0.85
    assert flows[2]["outflow_yi"] == 0.35
    assert flows[2]["net_yi"] == 0.5


def test_parse_ths_concept_broad_filter_and_zt_map() -> None:
    concepts = svc.parse_ths_board_flows_html(
        THS_CONCEPT_FLOW_HTML,
        limit=25,
        filter_broad=True,
        zt_map={"数据安全": 12},
    )
    names = [c["name"] for c in concepts]
    assert names == ["数据安全", "电子身份证"]
    assert concepts[0]["zt_num"] == 12
    assert concepts[0]["inflow_yi"] == 547.79
    assert concepts[0]["leader"] == "众诚科技"
    assert concepts[0]["leader_pct_chg"] == 29.97
    assert concepts[1]["zt_num"] is None

    industries = svc.parse_ths_board_flows_html(THS_INDUSTRY_FLOW_HTML, limit=20, filter_broad=False)
    assert [i["name"] for i in industries] == ["软件开发", "IT服务"]


# ─── hexin-v 线程安全与重建 ───────────────────────────────────────


def test_hexin_v_rebuild_once_on_failure() -> None:
    bad_ctx = MagicMock()
    bad_ctx.call.side_effect = RuntimeError("v8 crash")
    good_ctx = MagicMock()
    good_ctx.call.return_value = "mock-hexin-v-token"

    with (
        patch.object(svc, "_THS_CTX", bad_ctx),
        patch.object(svc, "_build_ths_ctx", return_value=good_ctx) as mock_build,
    ):
        token = svc._generate_hexin_v()

    assert token == "mock-hexin-v-token"
    assert mock_build.call_count == 1
    assert bad_ctx.call.call_count == 1
    assert good_ctx.call.call_count == 1


# ─── 东财四池（厘->元、封成比/封流比、休市日期回退） ──────────────


def test_fetch_em_live_pools_conversion_and_date_fallback() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        date_param = request.url.params.get("date", "")
        calls.append(f"{request.url.path}:{date_param}")
        if date_param == "20270102":
            return httpx.Response(200, json={"data": {"qdate": 20270102, "pool": []}})
        if request.url.path.endswith("getTopicZTPool"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "qdate": 20261231,
                        "pool": [
                            {
                                "c": "002912",
                                "m": 0,
                                "n": "中新赛克",
                                "p": 31280,
                                "ztp": 31280,
                                "zdp": 9.99,
                                "amount": 200_000_000,
                                "ltsz": 5_000_000_000,
                                "tshare": 6_000_000_000,
                                "hs": 4.0,
                                "lbc": 3,
                                "fbt": 92500,
                                "lbt": 93015,
                                "fund": 100_000_000,
                                "zbc": 1,
                                "hybk": "计算机设备",
                                "zttj": {"days": 3, "ct": 3},
                            }
                        ],
                    }
                },
            )
        return httpx.Response(200, json={"data": {"qdate": 20261231, "pool": []}})

    transport = httpx.MockTransport(handler)
    with patch.object(svc, "_pg_latest_trade_date", return_value="20261231"):
        async def _run():
            async with httpx.AsyncClient(transport=transport) as client:
                return await svc.fetch_em_live_pools("20270102", None, client=client)

        res = asyncio.run(_run())

    assert res["source"] == "em_live"
    assert res["trade_date"] == "2026-12-31"
    assert len(res["zt"]) == 1
    zt = res["zt"][0]
    assert zt["price"] == 31.28
    assert zt["limit_price"] == 31.28
    assert zt["amount_yi"] == 2.0
    assert zt["float_mv_yi"] == 50.0
    assert zt["seal_yi"] == 1.0
    assert zt["seal_to_amount_pct"] == 50.0
    assert zt["seal_to_mv_pct"] == 2.0
    assert zt["first_seal_time"] == "09:25:00"
    assert zt["last_seal_time"] == "09:30:15"
    assert zt["board_count"] == 3
    assert any(":20261231" in c for c in calls)


def test_parse_em_intraday_alerts() -> None:
    payload = {
        "data": {
            "allstock": [
                {"tm": 145538, "c": "600131", "n": "国网信通", "t": 4, "i": "15.220000,272093,15.22,0.0997"},
                {"tm": 145510, "c": "000001", "n": "平安银行", "t": 8, "i": "11.10,-100,11.10,-0.025"},
            ]
        }
    }
    items = svc.parse_em_intraday_alerts(payload, limit=10)
    assert len(items) == 2
    assert items[0]["time"] == "14:55:38"
    assert items[0]["type_label"] == "封涨停板"
    assert items[0]["sentiment"] == "bull"
    assert items[0]["pct_chg"] == 9.97
    assert items[1]["type_label"] == "高台跳水"
    assert items[1]["sentiment"] == "bear"


# ─── 五档盘口解析 ────────────────────────────────────────────────


def test_parse_em_orderbook_payload() -> None:
    data = {
        "f57": "002912",
        "f58": "中新赛克",
        "f43": 31.28,
        "f44": 31.28,
        "f45": 30.00,
        "f46": 30.50,
        "f47": 120000,
        "f48": 370_000_000,
        "f49": 80000,
        "f161": 40000,
        "f50": 1.85,
        "f51": 31.28,
        "f52": 25.59,
        "f60": 28.44,
        "f168": 6.5,
        "f170": 9.99,
        "f191": 100.0,
        "f192": 50000,
        "f137": 120_000_000,
        "f193": 32.4,
        "f140": 90_000_000,
        "f143": 30_000_000,
        "f19": 31.28, "f20": 50000,
        "f17": 31.27, "f18": 1000,
        "f15": 31.26, "f16": 500,
        "f13": 31.25, "f14": 300,
        "f11": 31.24, "f12": 200,
        "f31": "-", "f32": "-",
        "f33": "-", "f34": "-",
        "f35": "-", "f36": "-",
        "f37": "-", "f38": "-",
        "f39": "-", "f40": "-",
    }
    ob = svc.parse_em_orderbook_payload("002912", data)
    assert ob["main_net_inflow_wan"] == 12000.0
    assert ob["super_large_net_wan"] == 9000.0
    assert ob["large_net_wan"] == 3000.0
    assert ob["bid1_seal_yi"] == round(31.28 * 50000 * 100 / 1e8, 4)
    assert ob["dist_to_limit_pct"] == 0.0
    assert [b["level"] for b in ob["bids"]] == [1, 2, 3, 4, 5]
    assert [a["level"] for a in ob["asks"]] == [5, 4, 3, 2, 1]
    assert ob["asks"][0]["price"] is None


# ─── 上游失败降级本地 PG ─────────────────────────────────────────


def test_upstream_failures_fallback_to_pg() -> None:
    responses = {
        "tables": {"moneyflow_daily", "symbol_names", "kline_daily", "kline_daily_extras", "limit_board_daily"},
        "max_date_moneyflow_daily": "2026-12-31",
        "max_date_limit_board_daily": "2026-12-31",
        "moneyflow_rows": [
            {
                "trade_date": "2026-12-31",
                "symbol": "601899",
                "name": "紫金矿业",
                "price": 27.05,
                "volume": 1000000,
                "big_net_yuan": 500_000_000.0,
                "inflow_yuan": 800_000_000.0,
                "outflow_yuan": 300_000_000.0,
                "net_yuan": 500_000_000.0,
                "amount_yuan": 5_000_000_000.0,
                "turnover_rate": 2.3,
            }
        ],
        "limit_board_rows": [
            {
                "symbol": "002912",
                "name": "中新赛克",
                "disp_name": "中新赛克",
                "limit_flag": "U",
                "limit_times": 3,
                "first_time": "09:25:00",
                "last_time": "09:25:00",
                "open_times": 0,
                "fd_amount": 100_000_000.0,
                "amount": 200_000_000.0,
                "turnover_ratio": 2.8,
                "float_mv": 5_000_000_000.0,
                "total_mv": 5_500_000_000.0,
                "close": 31.28,
                "pct_chg": 9.99,
                "industry": "计算机设备",
                "grp": "数据安全",
            }
        ],
        "symbol_name_row": {"name": "中新赛克"},
        "kline_rows": [
            {"trade_date": "2026-12-31", "open": 30.0, "high": 31.28, "low": 29.8, "close": 31.28, "volume": 100000, "amount": 300_000_000.0},
            {"trade_date": "2026-12-30", "open": 28.0, "high": 28.5, "low": 27.8, "close": 28.44, "volume": 80000, "amount": 220_000_000.0},
        ],
        "extras_row": {"trade_date": "2026-12-31", "turnover_rate": 4.2, "volume_ratio": 1.6, "up_limit": 31.28, "down_limit": 25.59},
        "orderbook_moneyflow": [{"buy_elg_amount": 50_000_000.0, "sell_elg_amount": 10_000_000.0, "buy_lg_amount": 20_000_000.0, "sell_lg_amount": 5_000_000.0}],
    }

    with (
        patch.object(svc, "open_readonly", _make_fake_open_readonly(responses)),
        patch.object(svc, "_fetch_ths_html", new_callable=AsyncMock, side_effect=httpx.ConnectTimeout("timeout")),
        patch.object(svc, "_tushare_enabled", return_value=False),
        patch.object(svc, "_fetch_all_em_pools_once", new_callable=AsyncMock, side_effect=httpx.ConnectError("down")),
    ):
        deals = asyncio.run(svc.fetch_ths_big_deals(30, dsn="postgresql://test"))
        stocks = asyncio.run(svc.fetch_ths_stock_flows(50, dsn="postgresql://test"))
        concepts = asyncio.run(svc.fetch_ths_concept_flows(25, dsn="postgresql://test"))
        pools = asyncio.run(svc.fetch_em_live_pools("20261231", "postgresql://test"))
        ob = asyncio.run(svc.fetch_stock_orderbook("002912", "postgresql://test"))

    assert deals["source"] == "pg_fallback"
    assert deals["items"][0]["amount_wan"] == 50000.0
    assert deals["items"][0]["direction"] == "buy"
    assert stocks["source"] == "pg_fallback"
    assert stocks["items"][0]["net_yi"] == 5.0
    assert concepts["source"] == "pg_fallback"
    assert concepts["items"][0]["zt_num"] == 1
    assert pools["source"] == "pg_fallback"
    assert len(pools["zt"]) == 1
    assert ob["source"] == "pg_fallback"
    assert ob["main_net_inflow_wan"] == 5500.0
    assert ob["super_large_net_wan"] == 4000.0
    assert ob["large_net_wan"] == 1500.0


# ─── 主聚合交叉补齐 + 过滤口径 + 缓存 ────────────────────────────


def test_get_realtime_daban_feed_enrichment_filter_and_cache() -> None:
    mock_snapshot = AsyncMock(
        return_value={
            "trade_date": "2026-12-31",
            "sources": {
                "ths_big_deals": "ths_live",
                "ths_stock_flows": "ths_live",
                "ths_concept_flows": "ths_live",
                "ths_industry_flows": "ths_live",
                "em_live_pools": "em_live",
                "em_intraday_alerts": "em_live",
            },
            "ths_concept_flows": [{"name": "数据安全", "pct_chg": 7.86, "net_yi": 107.1, "zt_num": 12}],
            "ths_industry_flows": [{"name": "软件开发", "pct_chg": 7.71, "net_yi": 71.66}],
            "ths_stock_flows": [{"symbol": "002912", "name": "中新赛克", "net_yi": 6.5}],
            "ths_big_deals_raw": [
                {"symbol": "002912", "amount_wan": 600.0, "direction": "buy"},
                {"symbol": "002912", "amount_wan": 200.0, "direction": "sell"},
                {"symbol": "600519", "amount_wan": 200.0, "direction": "buy"},
            ],
            "live_pools": svc._enrich_pools_with_ths(
                {
                    "trade_date": "2026-12-31",
                    "source": "em_live",
                    "zt": [{"symbol": "002912", "name": "中新赛克", "board_count": 3}],
                    "zb": [{"symbol": "600519", "name": "贵州茅台", "board_count": 1}],
                    "qs": [],
                    "dt": [],
                },
                [{"symbol": "002912", "name": "中新赛克", "net_yi": 6.5}],
                [
                    {"symbol": "002912", "amount_wan": 600.0, "direction": "buy"},
                    {"symbol": "002912", "amount_wan": 200.0, "direction": "sell"},
                    {"symbol": "600519", "amount_wan": 200.0, "direction": "buy"},
                ],
            ),
            "intraday_alerts": [{"symbol": "002912", "type_label": "封涨停板", "sentiment": "bull"}],
        }
    )

    with (
        patch.object(svc, "_build_unfiltered_realtime_snapshot", mock_snapshot),
        patch.object(svc, "build_session_payload", return_value={"market_session": "open", "is_trading_day": True}),
    ):
        full = asyncio.run(
            svc.get_realtime_daban_feed(
                "postgresql://alpha:alpha@127.0.0.1:5432/alpha",
                timing_plan={"regime": "fermentation", "risk_level": "normal", "suggested_position": 0.5},
                sentiment_latest={"sentiment_score": 72.3, "phase": "fermentation"},
            )
        )
        filtered = asyncio.run(
            svc.get_realtime_daban_feed(
                "postgresql://alpha:alpha@127.0.0.1:5432/alpha",
                min_big_deal_wan=300.0,
                only_buy=True,
            )
        )

    assert mock_snapshot.call_count == 1  # 命中 PERF_CACHE
    assert full["is_live"] is True
    assert full["live_pools"]["zt"][0]["ths_net_yi"] == 6.5
    assert full["live_pools"]["zt"][0]["big_deal_hits"] == 2
    assert full["live_pools"]["zb"][0]["big_deal_hits"] == 1
    assert full["warroom_metrics"]["big_deal_buy_ratio_pct"] == 80.0
    assert full["warroom_metrics"]["broken_board_rate"] == 50.0
    assert full["warroom_metrics"]["max_board_height"] == 3
    assert full["warroom_metrics"]["sentiment_score"] == 72.3
    assert full["warroom_metrics"]["timing_regime"] == "fermentation"

    # 过滤仅影响 ths_big_deals，不影响 buy_ratio_pct
    assert len(filtered["ths_big_deals"]) == 1
    assert filtered["ths_big_deals"][0]["symbol"] == "002912"
    assert filtered["warroom_metrics"]["big_deal_buy_ratio_pct"] == 80.0


# ─── FastAPI 路由 TestClient 测试 ─────────────────────────────────


def test_dashboard_realtime_routes() -> None:
    client = _make_test_client()

    with (
        patch(
            "app.routers.dashboard.get_realtime_daban_feed",
            new_callable=AsyncMock,
            return_value={
                "trade_date": "2026-12-31",
                "server_time": "2026-12-31T14:55:00+08:00",
                "market_session": "open",
                "is_live": True,
                "sources": {},
                "warroom_metrics": {},
                "ths_concept_flows": [],
                "ths_industry_flows": [],
                "ths_stock_flows": [],
                "ths_big_deals": [],
                "live_pools": {"zt": [], "zb": [], "qs": [], "dt": []},
                "intraday_alerts": [],
            },
        ),
        patch("app.routers.dashboard.get_daban_timing_plan", return_value={"regime": "launch"}),
        patch("app.routers.dashboard.get_market_sentiment_summary", return_value={"latest": {"sentiment_score": 68.0}}),
    ):
        resp = client.get("/api/daban/realtime-feed?min_big_deal_wan=500&only_buy=true")
        assert resp.status_code == 200
        assert resp.json()["trade_date"] == "2026-12-31"

    assert client.get("/api/daban/realtime-feed?trade_date=bad-date").status_code == 400

    with (
        patch("app.routers.dashboard.fetch_ths_stock_flows", new_callable=AsyncMock, return_value={"source": "ths_live", "items": [{"symbol": "601899"}]}),
        patch("app.routers.dashboard.fetch_ths_concept_flows", new_callable=AsyncMock, return_value={"source": "ths_live", "items": [{"name": "数据安全"}]}),
        patch("app.routers.dashboard.fetch_ths_industry_flows", new_callable=AsyncMock, return_value={"source": "ths_live", "items": [{"name": "软件开发"}]}),
        patch("app.routers.dashboard.fetch_ths_big_deals", new_callable=AsyncMock, return_value={"source": "ths_live", "items": [{"symbol": "601899"}]}),
    ):
        for kind in ("stock", "concept", "industry", "big_deal"):
            r = client.get(f"/api/daban/ths-flows?kind={kind}&limit=20")
            assert r.status_code == 200
            body = r.json()
            assert body["kind"] == kind
            assert body["source"] == "ths_live"
            assert body["count"] == 1
    assert client.get("/api/daban/ths-flows?kind=invalid").status_code == 422

    with patch(
        "app.routers.dashboard.fetch_stock_orderbook",
        new_callable=AsyncMock,
        return_value={"symbol": "002912", "source": "em_live", "bids": [], "asks": []},
    ):
        ok = client.get("/api/stock/002912/orderbook")
        assert ok.status_code == 200
        assert ok.json()["symbol"] == "002912"

    assert client.get("/api/stock/ABC/orderbook").status_code == 400
    assert client.get("/api/stock/12345/orderbook").status_code == 400
    assert client.get("/api/stock/600519.SH/orderbook").status_code == 400


def test_parse_em_orderbook_sanitizes_nan() -> None:
    res = svc.parse_em_orderbook_payload("000001", {"f43": float("nan"), "f57": "000001", "f58": "平安银行"})
    clean = svc._sanitize_json(res)
    assert clean["price"] is None
    assert not any(isinstance(v, float) and not math.isfinite(v) for v in clean.values())
