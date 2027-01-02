"""核心接口无锁并发、国内行情绕代理、网络故障熔断与 PG 降级回归测试。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from datetime import timedelta
from pathlib import Path

import pandas as pd
import pytest
import requests.utils

from app.services import data_provider as provider_mod
from app.services.blocking_io import (
    ExternalCircuitOpenError,
    external_io_stats,
    is_network_error,
    reset_external_io_state,
    run_blocking,
)
from app.services.data_provider import (
    DOMESTIC_MARKET_NO_PROXY_DOMAINS,
    AkshareDataProvider,
)
from app.services.funnel_service import FunnelService
from app.services.kline_store import KlineSQLiteStore
from app.services.time_utils import now_cn

ROOT = Path(__file__).resolve().parents[1]


class _FakeProxyError(Exception):
    """模拟 requests/urllib3 的 ProxyError（通过类名识别，不硬依赖第三方类型）。"""


_FakeProxyError.__name__ = "ProxyError"


class _FakeRemoteDisconnected(Exception):
    pass


_FakeRemoteDisconnected.__name__ = "RemoteDisconnected"


class _SlowHotStocksProvider:
    kline_store = None

    def __init__(self, delay_seconds: float = 2.0) -> None:
        self.delay_seconds = delay_seconds
        self.hot_stocks_calls = 0
        self.concepts_calls = 0
        self.snapshot_calls = 0
        self.hot_stocks_started = asyncio.Event()

    async def get_hot_stocks(self, top_n: int = 30, **kwargs) -> pd.DataFrame:
        self.hot_stocks_calls += 1
        self.hot_stocks_started.set()
        await asyncio.sleep(self.delay_seconds)
        return pd.DataFrame(
            [
                {
                    "rank": 1,
                    "symbol": "600111",
                    "name": "北方稀土",
                    "latest_price": 24.1,
                    "change_amount": 0.9,
                    "change_pct": 3.88,
                    "change_10d_pct": 12.5,
                }
            ]
        )

    async def get_all_concepts(self, cache_seconds: int = 300) -> pd.DataFrame:
        self.concepts_calls += 1
        await asyncio.sleep(self.delay_seconds)
        return pd.DataFrame(
            [
                {
                    "板块名称": "稀土永磁",
                    "涨跌幅": 3.5,
                    "上涨家数": 20,
                    "下跌家数": 5,
                    "领涨股票": "北方稀土(3.88%)",
                }
            ]
        )

    async def get_concept_constituents(self, concept_name: str, **kwargs) -> pd.DataFrame:
        return pd.DataFrame()

    async def get_realtime_snapshot(self, **kwargs) -> pd.DataFrame:
        self.snapshot_calls += 1
        await asyncio.sleep(self.delay_seconds)
        return pd.DataFrame(
            [
                {
                    "代码": "600111",
                    "名称": "北方稀土",
                    "最新价": 24.1,
                    "涨跌幅": 3.88,
                }
            ]
        )

    async def get_trade_days(self, min_days: int = 0) -> pd.DataFrame:
        return pd.DataFrame({"trade_date": [now_cn().date().isoformat()]})

    async def get_symbol_name_map(self, cache_ttl_seconds: int = 3600) -> dict[str, str]:
        return {"600111": "北方稀土"}


@pytest.fixture(autouse=True)
def _clean_breaker_state(monkeypatch):
    monkeypatch.setenv("ALPHA_EXTERNAL_BREAKER_ENABLED", "true")
    monkeypatch.setenv("ALPHA_EXTERNAL_BREAKER_THRESHOLD", "3")
    monkeypatch.setenv("ALPHA_EXTERNAL_BREAKER_COOLDOWN_SECONDS", "30")
    reset_external_io_state()
    yield
    reset_external_io_state()


def test_slow_hot_stocks_does_not_block_get_funnel_and_strategy_profile(pg_dsn):
    """① 外部 get_hot_stocks 慢 2 秒时，并发 get_funnel / get_strategy_profile 必须在 < 0.2s 返回。"""
    provider = _SlowHotStocksProvider(delay_seconds=2.0)
    service = FunnelService(
        provider=provider,
        persist_db_path=pg_dsn,
        legacy_json_path=None,
    )

    async def _run():
        # 启动一个慢速热门股刷新任务（模拟后台 tick 或首次前台请求）
        slow_task = asyncio.create_task(service.get_hot_stocks())
        await asyncio.wait_for(provider.hot_stocks_started.wait(), timeout=0.5)

        t0 = time.monotonic()
        funnel_resp, profile_resp = await asyncio.gather(
            service.get_funnel(),
            service.get_strategy_profile(),
        )
        read_elapsed = time.monotonic() - t0

        # 同时验证 tick() 慢拉取期间同样不阻塞读接口
        slow_task.cancel()
        try:
            await slow_task
        except asyncio.CancelledError:
            pass
        return funnel_resp, profile_resp, read_elapsed

    funnel_resp, profile_resp, read_elapsed = asyncio.run(_run())

    assert read_elapsed < 0.2, f"读路径被慢外部拉取阻塞: {read_elapsed:.3f}s"
    assert funnel_resp.trade_date == service.trade_date
    assert isinstance(profile_resp, dict) and "config" in profile_resp


def test_slow_tick_hot_stocks_does_not_block_reads_and_concepts_timeout(pg_dsn, monkeypatch):
    """后台 tick() 拉取慢速热门股时，并发读路径 < 0.2s 返回；慢速概念拉取在前台超时内降级。"""
    monkeypatch.setenv("ALPHA_FOREGROUND_REFRESH_TIMEOUT_SECONDS", "0.25")
    provider = _SlowHotStocksProvider(delay_seconds=2.0)
    service = FunnelService(
        provider=provider,
        persist_db_path=pg_dsn,
        legacy_json_path=None,
    )

    async def _run():
        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(provider.hot_stocks_started.wait(), timeout=0.5)

        t0 = time.monotonic()
        funnel_resp, profile_resp = await asyncio.gather(
            service.get_funnel(),
            service.get_strategy_profile(),
        )
        read_elapsed = time.monotonic() - t0

        t1 = time.monotonic()
        concepts_resp = await service.get_hot_concepts()
        concepts_elapsed = time.monotonic() - t1

        tick_task.cancel()
        try:
            await tick_task
        except asyncio.CancelledError:
            pass
        return funnel_resp, profile_resp, read_elapsed, concepts_resp, concepts_elapsed

    funnel_resp, profile_resp, read_elapsed, concepts_resp, concepts_elapsed = asyncio.run(_run())

    assert read_elapsed < 0.2, f"tick 期间读路径被阻塞: {read_elapsed:.3f}s"
    assert funnel_resp.trade_date == service.trade_date
    assert "config" in profile_resp
    assert concepts_elapsed < 0.7, f"get_hot_concepts 未在紧凑超时内降级: {concepts_elapsed:.3f}s"
    assert concepts_resp.items == []


def test_foreground_hot_stocks_timeout_and_single_flight(pg_dsn, monkeypatch):
    """前台并发 get_hot_stocks 共享 single-flight，并在紧凑超时内降级返回缓存/空结构。"""
    monkeypatch.setenv("ALPHA_FOREGROUND_REFRESH_TIMEOUT_SECONDS", "0.25")
    provider = _SlowHotStocksProvider(delay_seconds=1.5)
    service = FunnelService(
        provider=provider,
        persist_db_path=pg_dsn,
        legacy_json_path=None,
    )

    async def _run():
        t0 = time.monotonic()
        r1, r2 = await asyncio.gather(
            service.get_hot_stocks(),
            service.get_hot_stocks(),
        )
        elapsed = time.monotonic() - t0
        return r1, r2, elapsed

    r1, r2, elapsed = asyncio.run(_run())

    assert elapsed < 0.7, f"前台超时未生效: {elapsed:.3f}s"
    assert provider.hot_stocks_calls == 1, "并发请求应复用 single-flight，不得重复打上游"
    assert r1.items == []
    assert r2.items == []


def test_foreground_hot_stocks_returns_stale_snapshot_while_bg_refreshing(pg_dsn):
    """已有缓存且后台正在刷新时，前台 get_hot_stocks 立即返回现有缓存而不等待。"""
    provider = _SlowHotStocksProvider(delay_seconds=1.5)
    service = FunnelService(
        provider=provider,
        persist_db_path=pg_dsn,
        legacy_json_path=None,
    )
    service.hot_stocks = [
        {
            "rank": 1,
            "symbol": "000001",
            "name": "平安银行",
            "latest_price": 12.3,
            "change_pct": 1.2,
            "change_amount": 0.15,
            "cumulative_10d_pct": 3.4,
        }
    ]
    service.hot_stocks_updated_at = (now_cn() - timedelta(minutes=10)).isoformat()

    async def _run():
        bg = asyncio.create_task(service._refresh_hot_stocks(force=True))
        await asyncio.wait_for(provider.hot_stocks_started.wait(), timeout=0.5)

        t0 = time.monotonic()
        resp = await service.get_hot_stocks()
        elapsed = time.monotonic() - t0

        bg.cancel()
        try:
            await bg
        except asyncio.CancelledError:
            pass
        return resp, elapsed

    resp, elapsed = asyncio.run(_run())

    assert elapsed < 0.2
    assert len(resp.items) == 1
    assert resp.items[0].symbol == "000001"
    assert provider.hot_stocks_calls == 1


def test_blocking_io_proxy_error_trips_circuit_breaker(monkeypatch):
    """② blocking_io 连续收到 ProxyError 达到阈值后触发熔断进入 ExternalCircuitOpenError。"""
    monkeypatch.setenv("ALPHA_EXTERNAL_BREAKER_THRESHOLD", "3")
    monkeypatch.setenv("ALPHA_EXTERNAL_BREAKER_COOLDOWN_SECONDS", "30")
    calls = 0

    def fail_proxy():
        nonlocal calls
        calls += 1
        raise _FakeProxyError("Cannot connect to proxy 127.0.0.1:7897")

    for _ in range(3):
        with pytest.raises(_FakeProxyError):
            asyncio.run(run_blocking(fail_proxy, name="unit.proxy_breaker"))

    with pytest.raises(ExternalCircuitOpenError):
        asyncio.run(run_blocking(fail_proxy, name="unit.proxy_breaker"))

    assert calls == 3, "熔断打开后不应继续调用底层函数"
    stats = external_io_stats()["unit.proxy_breaker"]
    assert stats["errors"] == 3
    assert stats["breaker_trips"] == 1
    assert stats["circuit_open"] == 1


def test_blocking_io_chained_network_error_and_non_network_reset(monkeypatch):
    """异常链中的 RemoteDisconnected 应触发熔断；业务解析类 ValueError 重置连续计数。"""
    monkeypatch.setenv("ALPHA_EXTERNAL_BREAKER_THRESHOLD", "2")
    monkeypatch.setenv("ALPHA_EXTERNAL_BREAKER_COOLDOWN_SECONDS", "30")

    def fail_chained():
        try:
            raise _FakeRemoteDisconnected("Remote end closed connection")
        except Exception as inner:
            raise RuntimeError("wrapped disconnect") from inner

    def fail_parse():
        raise ValueError("unexpected payload schema")

    assert is_network_error(OSError("network unreachable")) is True
    assert is_network_error(ValueError("bad value")) is False

    # 1 次网络故障 + 1 次非网络解析错误 -> 计数重置，不熔断
    with pytest.raises(RuntimeError):
        asyncio.run(run_blocking(fail_chained, name="unit.chained"))
    with pytest.raises(ValueError):
        asyncio.run(run_blocking(fail_parse, name="unit.chained"))
    assert external_io_stats()["unit.chained"].get("breaker_trips", 0) == 0

    # 连续 2 次链式网络故障 -> 触发熔断
    for _ in range(2):
        with pytest.raises(RuntimeError):
            asyncio.run(run_blocking(fail_chained, name="unit.chained"))
    with pytest.raises(ExternalCircuitOpenError):
        asyncio.run(run_blocking(fail_chained, name="unit.chained"))
    assert external_io_stats()["unit.chained"]["breaker_trips"] == 1


def test_data_provider_merges_domestic_domains_into_no_proxy(monkeypatch):
    """③ AkshareDataProvider 启动时自动合并国内行情域名至 NO_PROXY/no_proxy，保留外网代理。"""
    monkeypatch.setenv("ALPHA_MARKET_NO_PROXY", "1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:7897")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7897")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,custom.internal")
    monkeypatch.delenv("no_proxy", raising=False)

    AkshareDataProvider()

    upper = os.environ.get("NO_PROXY", "")
    lower = os.environ.get("no_proxy", "")
    assert upper == lower
    entries = {item.strip() for item in upper.split(",") if item.strip()}
    assert {"localhost", "127.0.0.1", "custom.internal"}.issubset(entries)
    for domain in DOMESTIC_MARKET_NO_PROXY_DOMAINS:
        assert domain in entries, f"缺少国内行情绕代理域名: {domain}"

    # 验证 requests 实际判断：国内行情直连，外网 OpenAI 仍走代理
    assert requests.utils.should_bypass_proxies("https://push2.eastmoney.com/api/qt/clist/get", None) is True
    assert requests.utils.should_bypass_proxies("https://82.push2.eastmoney.com/api/qt/clist/get", None) is True
    assert requests.utils.should_bypass_proxies("https://hq.sinajs.cn/list=sh600519", None) is True
    assert requests.utils.should_bypass_proxies("https://q.10jqka.com.cn/", None) is True
    assert requests.utils.should_bypass_proxies("https://api.tushare.pro/", None) is True
    assert requests.utils.should_bypass_proxies("https://api.openai.com/v1/models", None) is False


def test_data_provider_respects_alpha_market_no_proxy_opt_out(monkeypatch):
    """ALPHA_MARKET_NO_PROXY=0 时不修改进程 NO_PROXY/no_proxy。"""
    monkeypatch.setenv("ALPHA_MARKET_NO_PROXY", "0")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.delenv("no_proxy", raising=False)

    AkshareDataProvider()

    assert os.environ.get("NO_PROXY") == "localhost"
    assert "no_proxy" not in os.environ


def test_get_hot_stocks_falls_back_to_local_pg_on_external_failures(pg_dsn, monkeypatch):
    """④ 外部热门股接口全失败时，get_hot_stocks 快速降级本地 PG 数据并返回非空 Top N。"""
    store = KlineSQLiteStore(dsn=pg_dsn)
    now_iso = now_cn().isoformat()
    dates = [f"2026-04-{day:02d}" for day in range(1, 13)]

    def _make_klines(base_close: float, last_close: float, amount: float) -> list[dict]:
        rows = []
        for idx, td in enumerate(dates):
            if idx == len(dates) - 1:
                close = last_close
            elif idx == len(dates) - 2:
                close = base_close
            else:
                close = 10.0
            rows.append(
                {
                    "trade_date": td,
                    "open": close,
                    "high": close * 1.01,
                    "low": close * 0.99,
                    "close": close,
                    "volume": 100000.0,
                    "amount": amount,
                    "source": "pg_seed",
                }
            )
        return rows

    # 600111: +10% 高成交额（应排第一）；000001: +10% 低成交额（第二）；300001: +3% 中成交额（第三）
    # 600222: ST 股应被过滤
    store.upsert_symbol_klines("600111", _make_klines(10.0, 11.0, 5e8), now_iso)
    store.upsert_symbol_klines("000001", _make_klines(10.0, 11.0, 5e7), now_iso)
    store.upsert_symbol_klines("300001", _make_klines(10.0, 10.3, 2e8), now_iso)
    store.upsert_symbol_klines("600222", _make_klines(10.0, 11.5, 9e8), now_iso)
    store.upsert_symbol_names(
        {
            "600111": "北方稀土",
            "000001": "平安银行",
            "300001": "特锐德",
            "600222": "*ST测试",
        },
        now_iso,
    )

    call_counts = {"em": 0, "sina": 0, "ths_cxg": 0, "ths_lxsz": 0}

    def _proxy_fail(key: str):
        def _inner(*args, **kwargs):
            call_counts[key] += 1
            raise _FakeProxyError(f"proxy error for {key}")

        return _inner

    monkeypatch.setenv("ENABLE_LIVE_MARKET_DATA", "true")
    monkeypatch.setattr(provider_mod.ak, "stock_zh_a_spot_em", _proxy_fail("em"))
    monkeypatch.setattr(provider_mod.ak, "stock_zh_a_spot", _proxy_fail("sina"))
    monkeypatch.setattr(provider_mod.ak, "stock_rank_cxg_ths", _proxy_fail("ths_cxg"))
    monkeypatch.setattr(provider_mod.ak, "stock_rank_lxsz_ths", _proxy_fail("ths_lxsz"))

    provider = AkshareDataProvider(kline_store=store)
    t0 = time.monotonic()
    df = asyncio.run(provider.get_hot_stocks(top_n=3, retries=2, retry_wait_seconds=1.0))
    elapsed = time.monotonic() - t0

    assert elapsed < 1.0, f"ProxyError 应快速失败并降级 PG，不应 sleep 重试: {elapsed:.3f}s"
    assert call_counts["em"] == 1
    assert call_counts["sina"] == 0, "em 命中 ProxyError 后应跳过 sina"
    assert call_counts["ths_cxg"] == 1
    assert call_counts["ths_lxsz"] == 0, "同花顺 cxg 命中 ProxyError 后应跳过 lxsz"

    assert len(df) == 3
    assert provider.hot_stocks_source == "db_fallback"
    for col in ("rank", "symbol", "name", "latest_price", "change_amount", "change_pct", "change_10d_pct"):
        assert col in df.columns
    assert list(df["symbol"]) == ["600111", "000001", "300001"]
    assert list(df["name"]) == ["北方稀土", "平安银行", "特锐德"]
    assert df.iloc[0]["change_pct"] == pytest.approx(10.0)
    assert df.iloc[0]["change_10d_pct"] == pytest.approx(10.0)
    assert df.iloc[0]["source"] == "db_fallback"


def test_realtime_snapshot_skips_retries_on_proxy_error_and_open_circuit(pg_dsn, monkeypatch):
    """get_realtime_snapshot 遇到 ProxyError 或熔断已打开时直接快速降级本地 PG，不 sleep 重撞。"""
    store = KlineSQLiteStore(dsn=pg_dsn)
    now_iso = now_cn().isoformat()
    store.upsert_symbol_klines(
        "600111",
        [
            {"trade_date": "2026-04-10", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0, "volume": 1000, "amount": 10000, "source": "pg"},
            {"trade_date": "2026-04-11", "open": 10.1, "high": 10.6, "low": 10.0, "close": 10.5, "volume": 1200, "amount": 12600, "source": "pg"},
        ],
        now_iso,
    )

    monkeypatch.setenv("ALPHA_EXTERNAL_BREAKER_THRESHOLD", "1")
    calls = {"em": 0, "sina": 0}

    def _fail_em(*args, **kwargs):
        calls["em"] += 1
        raise _FakeProxyError("proxy down")

    def _fail_sina(*args, **kwargs):
        calls["sina"] += 1
        raise _FakeProxyError("proxy down")

    monkeypatch.setattr(provider_mod.ak, "stock_zh_a_spot_em", _fail_em)
    monkeypatch.setattr(provider_mod.ak, "stock_zh_a_spot", _fail_sina)

    provider = AkshareDataProvider(kline_store=store)
    t0 = time.monotonic()
    snap1 = asyncio.run(provider.get_realtime_snapshot(prefer_live=True, retries=2, retry_wait_seconds=1.0))
    elapsed1 = time.monotonic() - t0

    assert elapsed1 < 0.8
    assert calls["em"] == 1
    assert calls["sina"] == 0
    assert not snap1.empty
    assert provider.realtime_snapshot_source == "db_fallback"

    # 清空缓存再查一次：熔断已打开，应 0 次调用 em 直接走 PG 降级
    provider.realtime_snapshot_cache = None
    t1 = time.monotonic()
    snap2 = asyncio.run(provider.get_realtime_snapshot(prefer_live=True, retries=2, retry_wait_seconds=1.0))
    elapsed2 = time.monotonic() - t1

    assert elapsed2 < 0.5
    assert calls["em"] == 1
    assert not snap2.empty
    assert provider.realtime_snapshot_source == "db_fallback"


def test_start_sh_syntax_and_no_proxy_merge_block():
    """校验 start.sh 语法正确，且内含国内行情 NO_PROXY 合并逻辑。"""
    proc = subprocess.run(
        ["bash", "-n", str(ROOT / "start.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    content = (ROOT / "start.sh").read_text(encoding="utf-8")
    assert "ALPHA_MARKET_NO_PROXY" in content
    for domain in ("eastmoney.com", "10jqka.com.cn", "sina.com.cn", "sinajs.cn", "tushare.pro"):
        assert domain in content


def test_snapshot_and_hot_stocks_resolve_multi_month_gap_without_false_surge(pg_dsn, monkeypatch):
    """跨月断档（如 2026-10-23 -> 2026-12-31）必须按 A/B/C/D 优先级还原真实单日涨跌幅，绝不误报跨月暴涨。"""
    store = KlineSQLiteStore(dsn=pg_dsn)
    now_iso = now_cn().isoformat()

    # 优先 C：002268 存在 69 天断档（2026-10-23 close=15.19 -> 2026-12-31 close=33.04），
    # 伴随 kline_daily_extras up_limit=34.32, down_limit=28.08 -> 真实昨收 31.20，单日涨幅 +5.90%（而非 +117.51%）
    store.upsert_symbol_klines(
        "002268",
        [
            {
                "trade_date": "2026-10-23",
                "open": 15.00,
                "high": 15.40,
                "low": 14.90,
                "close": 15.19,
                "volume": 100_000.0,
                "amount": 1.5e8,
                "source": "pg_seed",
            },
            {
                "trade_date": "2026-12-31",
                "open": 31.50,
                "high": 33.60,
                "low": 31.20,
                "close": 33.04,
                "volume": 200_000.0,
                "amount": 6.6e8,
                "source": "pg_seed",
            },
        ],
        now_iso,
    )
    store.upsert_daily_extras(
        [
            {
                "symbol": "002268",
                "trade_date": "2026-12-31",
                "up_limit": 34.32,
                "down_limit": 28.08,
            }
        ],
        now_iso,
    )

    # 优先 B：600111 存在 69 天断档，同时 limit_board_daily 有真实单日 pct_chg=10.0
    store.upsert_symbol_klines(
        "600111",
        [
            {
                "trade_date": "2026-10-23",
                "open": 9.80,
                "high": 10.20,
                "low": 9.70,
                "close": 10.00,
                "volume": 80_000.0,
                "amount": 8.0e7,
                "source": "pg_seed",
            },
            {
                "trade_date": "2026-12-31",
                "open": 25.00,
                "high": 26.40,
                "low": 24.80,
                "close": 26.40,
                "volume": 180_000.0,
                "amount": 4.7e8,
                "source": "pg_seed",
            },
        ],
        now_iso,
    )
    store.upsert_limit_board_daily(
        [
            {
                "symbol": "600111",
                "trade_date": "2026-12-31",
                "ts_code": "600111.SH",
                "name": "北方稀土",
                "limit": "U",
                "close": 26.40,
                "pct_chg": 10.0,
                "source": "tushare.limit_list_d",
            }
        ],
        now_iso,
    )

    # 优先 D：000001 存在 69 天断档，既无 limit_board_daily 也无 kline_daily_extras -> 退化为日内开收涨幅
    store.upsert_symbol_klines(
        "000001",
        [
            {
                "trade_date": "2026-10-23",
                "open": 7.90,
                "high": 8.10,
                "low": 7.85,
                "close": 8.00,
                "volume": 50_000.0,
                "amount": 4.0e7,
                "source": "pg_seed",
            },
            {
                "trade_date": "2026-12-31",
                "open": 20.00,
                "high": 20.80,
                "low": 19.90,
                "close": 20.60,
                "volume": 120_000.0,
                "amount": 2.4e8,
                "source": "pg_seed",
            },
        ],
        now_iso,
    )

    # 优先 A：300001 正常相邻交易日（间隔 1 天 <= 15 天）-> 直接按前一日收盘价算
    store.upsert_symbol_klines(
        "300001",
        [
            {
                "trade_date": "2026-12-30",
                "open": 9.90,
                "high": 10.10,
                "low": 9.85,
                "close": 10.00,
                "volume": 60_000.0,
                "amount": 6.0e7,
                "source": "pg_seed",
            },
            {
                "trade_date": "2026-12-31",
                "open": 10.20,
                "high": 10.60,
                "low": 10.10,
                "close": 10.50,
                "volume": 90_000.0,
                "amount": 9.4e7,
                "source": "pg_seed",
            },
        ],
        now_iso,
    )

    store.upsert_symbol_names(
        {
            "002268": "电科网安",
            "600111": "北方稀土",
            "000001": "平安银行",
            "300001": "特锐德",
        },
        now_iso,
    )

    provider = AkshareDataProvider(kline_store=store)

    # 1) 验证 _snapshot_from_db()
    snap = provider._snapshot_from_db()
    assert not snap.empty
    by_code = {str(r["代码"]): r for _, r in snap.iterrows()}

    # 002268（优先 C）
    assert by_code["002268"]["昨收"] == pytest.approx(31.20)
    assert by_code["002268"]["涨跌幅"] == pytest.approx(5.90)
    assert by_code["002268"]["涨跌额"] == pytest.approx(1.84)

    # 600111（优先 B）
    assert by_code["600111"]["昨收"] == pytest.approx(24.00)
    assert by_code["600111"]["涨跌幅"] == pytest.approx(10.00)
    assert by_code["600111"]["涨跌额"] == pytest.approx(2.40)

    # 000001（优先 D：退化为日内开收，而非跨月 +157.5%）
    assert by_code["000001"]["昨收"] == pytest.approx(20.00)
    assert by_code["000001"]["涨跌幅"] == pytest.approx(3.00)
    assert by_code["000001"]["涨跌额"] == pytest.approx(0.60)

    # 300001（优先 A：正常相邻交易日）
    assert by_code["300001"]["昨收"] == pytest.approx(10.00)
    assert by_code["300001"]["涨跌幅"] == pytest.approx(5.00)
    assert by_code["300001"]["涨跌额"] == pytest.approx(0.50)

    # 2) 验证 get_hot_stocks() 本地降级路径口径 100% 一致
    monkeypatch.setenv("ENABLE_LIVE_MARKET_DATA", "false")
    hot_df = asyncio.run(provider.get_hot_stocks(top_n=10))
    assert provider.hot_stocks_source == "db_fallback"
    assert len(hot_df) == 4
    hot_by_sym = {str(r["symbol"]): r for _, r in hot_df.iterrows()}
    assert hot_by_sym["002268"]["change_pct"] == pytest.approx(5.90)
    assert hot_by_sym["002268"]["change_amount"] == pytest.approx(1.84)
    assert hot_by_sym["600111"]["change_pct"] == pytest.approx(10.00)
    assert hot_by_sym["000001"]["change_pct"] == pytest.approx(3.00)
    assert hot_by_sym["300001"]["change_pct"] == pytest.approx(5.00)
    assert (hot_df["change_pct"].abs() <= 30.5).all()
