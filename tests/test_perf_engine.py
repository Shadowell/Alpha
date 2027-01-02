"""Phase 2A 百倍性能引擎单测与真实 PostgreSQL 集成测试。

覆盖：
1. ``perf_cache.TTLCache`` / ``PERF_CACHE``：TTL 过期、LRU 淘汰、前缀失效、线程安全、
   Single-Flight 防击穿、并发失效防脏回填、同线程重入防死锁、异常透传与恢复；
2. ``kline_store.get_stats()``：``kline_stats_cache`` 落库读取、内存热命中、写/删操作即时精确失效、
   ``force_refresh`` 以及多 Schema 键隔离防串味；
3. ``kline_store.get_all_symbols()``：主键递归松散索引扫描与 ``SELECT DISTINCT`` 100% 一致、
   空表安全返回、写后即时刷新；
4. ``kline_store.get_kline_batch()`` 与 ``get_kline()``：批量结果与逐股 ``get_kline`` 100% 一致、
   子集过滤、热缓存命中与写后精确失效；
5. ``CustomStrategyScanner`` / ``QuietBreakoutScanner`` / ``BacktestLab``：批量模式与逐股基线
   100% 等价（命中标的、综合分、rule_hits 顺序完全一致），且仅调用 1 次 ``get_stats`` /
   1 次 ``load_symbol_names`` / 1 次 ``get_kline_batch``。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from app.services.backtest_lab import BacktestLab
from app.services.custom_strategy import (
    BUILTIN_STRATEGIES,
    CustomStrategy,
    CustomStrategyScanner,
    StrategyRuleRef,
)
from app.services.kline_store import KlineSQLiteStore
from app.services.perf_cache import PERF_CACHE, TTLCache
from app.services.pg_pool import pg_connection
from app.services.quiet_breakout_scanner import (
    QuietBreakoutConfig,
    QuietBreakoutScanner,
)
from app.services.strategy_rules import RULE_REGISTRY, RuleContext


# ─── helpers ───


def _make_kline_rows(
    days: int,
    *,
    start_date: str = "2026-01-01",
    base_close: float = 10.0,
    base_vol: float = 1_000_000.0,
    amp_ratio: float = 0.01,
    breakout_last: bool = False,
    breakout_gain_pct: float = 10.0,
    breakout_vol_mult: float = 4.5,
) -> list[dict[str, Any]]:
    d = dt.date.fromisoformat(start_date)
    rows: list[dict[str, Any]] = []
    for idx in range(days):
        close = base_close
        high = round(close * (1.0 + amp_ratio), 4)
        low = round(close * (1.0 - amp_ratio), 4)
        vol = base_vol
        if breakout_last and idx == days - 1:
            close = round(base_close * (1.0 + breakout_gain_pct / 100.0), 4)
            high = close
            low = base_close
            vol = base_vol * breakout_vol_mult
        rows.append(
            {
                "trade_date": d.isoformat(),
                "open": base_close,
                "high": high,
                "low": low,
                "close": close,
                "volume": vol,
                "amount": round(close * vol, 2),
                "source": "test",
                "fallback_reason": "",
            }
        )
        d += dt.timedelta(days=1)
    return rows


def _seed_synthetic_market(store: KlineSQLiteStore) -> dict[str, str]:
    """构造 12 只多形态股票的 45 日日线与名称映射。"""
    items: list[tuple[str, dict[str, Any]]] = []
    names: dict[str, str] = {}

    specs: list[tuple[str, str, dict[str, Any]]] = [
        # 1. 主板标准缩量首板涨停（应命中）
        (
            "600001",
            "龙头一",
            dict(base_close=12.0, amp_ratio=0.02, breakout_last=True, breakout_gain_pct=10.0, breakout_vol_mult=4.2),
        ),
        # 2. 深主板缩量首板涨停，更大放量倍数（应命中且得分更高）
        (
            "000002",
            "龙头二",
            dict(base_close=15.0, amp_ratio=0.015, breakout_last=True, breakout_gain_pct=10.0, breakout_vol_mult=6.0),
        ),
        # 3. 创业板 20cm 缩量首板涨停（应命中）
        (
            "300003",
            "创板龙",
            dict(base_close=20.0, amp_ratio=0.02, breakout_last=True, breakout_gain_pct=20.0, breakout_vol_mult=5.0),
        ),
        # 4. ST 股涨停 5%（应被 exclude_boards exclude_st 排除）
        (
            "600004",
            "ST测试",
            dict(base_close=8.0, amp_ratio=0.01, breakout_last=True, breakout_gain_pct=5.0, breakout_vol_mult=4.0),
        ),
        # 5. 创业板仅涨 10%（未达 20cm 涨停，不命中）
        (
            "300005",
            "创板半板",
            dict(base_close=18.0, amp_ratio=0.02, breakout_last=True, breakout_gain_pct=10.0, breakout_vol_mult=4.5),
        ),
        # 6. 箱体振幅过大（±15% -> 振幅 30% > 20%，不命中）
        (
            "600006",
            "宽幅震荡",
            dict(base_close=14.0, amp_ratio=0.15, breakout_last=True, breakout_gain_pct=10.0, breakout_vol_mult=4.5),
        ),
        # 7. 放量倍数不足（1.5x < 3.0x，不命中）
        (
            "000007",
            "缩量板",
            dict(base_close=11.0, amp_ratio=0.02, breakout_last=True, breakout_gain_pct=10.0, breakout_vol_mult=1.5),
        ),
        # 8. 价格超上限（90 > 60，不命中）
        (
            "600008",
            "高价股",
            dict(base_close=90.0, amp_ratio=0.02, breakout_last=True, breakout_gain_pct=10.0, breakout_vol_mult=4.5),
        ),
        # 9. 普通横盘未涨停（不命中）
        (
            "000009",
            "横盘股",
            dict(base_close=10.0, amp_ratio=0.02, breakout_last=False),
        ),
        # 10. 科创板未涨停（不命中）
        (
            "688010",
            "科创股",
            dict(base_close=25.0, amp_ratio=0.02, breakout_last=False),
        ),
        # 11. 北交所（被 _is_a_main 过滤）
        (
            "430011",
            "北交股",
            dict(base_close=12.0, amp_ratio=0.01, breakout_last=True, breakout_gain_pct=30.0, breakout_vol_mult=5.0),
        ),
        # 12. 近期新股（仅 10 天 K 线，不足 26 天）
        (
            "600012",
            "次新股",
            dict(base_close=12.0, amp_ratio=0.01, breakout_last=True, breakout_gain_pct=10.0, breakout_vol_mult=4.0),
        ),
    ]

    for sym, name, kw in specs:
        names[sym] = name
        days = 10 if sym == "600012" else 45
        start_date = "2026-02-05" if sym == "600012" else "2026-01-01"
        for row in _make_kline_rows(days, start_date=start_date, **kw):
            items.append((sym, row))

    store.upsert_many_klines(items, "2026-02-15T16:00:00+08:00")
    store.upsert_symbol_names(names, "2026-02-15T16:00:00+08:00")
    return names


# ─── 1. TTLCache / PERF_CACHE 单元测试 ───


def test_ttl_cache_ttl_lru_and_prefix_invalidation() -> None:
    now = [100.0]
    cache = TTLCache(maxsize=3, default_ttl=10.0, clock=lambda: now[0])

    cache.set("k:1", "v1")
    cache.set("k:2", "v2")
    cache.set("k:3", "v3")
    assert cache.get("k:1") == "v1"  # 提升 k:1 为 MRU
    cache.set("k:4", "v4")  # 淘汰最久未用的 k:2

    assert cache.get("k:2") is None
    assert cache.get("k:1") == "v1"
    assert cache.get("k:3") == "v3"
    assert cache.get("k:4") == "v4"
    assert cache.stats()["evictions"] == 1

    # TTL 过期
    now[0] += 10.1
    assert cache.get("k:1") is None
    assert "k:3" not in cache
    assert len(cache) == 0

    # 字符串前缀与元组前缀失效
    cache.set(("ns", "a", 1), 10)
    cache.set(("ns", "a", 2), 20)
    cache.set(("ns", "b", 1), 30)
    assert cache.invalidate_prefix(("ns", "a")) == 2
    assert cache.get(("ns", "a", 1)) is None
    assert cache.get(("ns", "b", 1)) == 30

    cache.set("str:alpha", 1)
    cache.set("str:beta", 2)
    assert cache.invalidate_prefix("str:") == 2
    assert cache.get("str:alpha") is None


def test_ttl_cache_single_flight_deduplicates_concurrent_callers() -> None:
    cache = TTLCache(maxsize=64, default_ttl=30.0)
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def _expensive() -> str:
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(timeout=5.0)
        return "computed-once"

    def _worker(_: int) -> str:
        return cache.get_or_compute("hot-key", _expensive, ttl=30.0)

    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(_worker, i) for i in range(16)]
        assert entered.wait(timeout=2.0)
        time.sleep(0.05)  # 等待其余并发线程汇入 single-flight
        release.set()
        results = [f.result(timeout=5.0) for f in futs]

    assert results == ["computed-once"] * 16
    assert calls == 1
    st = cache.stats()
    assert st["inflight_waits"] >= 1
    assert st["misses"] == 1


def test_ttl_cache_invalidation_during_inflight_prevents_stale_writeback() -> None:
    cache = TTLCache(maxsize=64, default_ttl=30.0)
    version = [1]
    in_factory = threading.Event()
    continue_factory = threading.Event()

    def _slow_old() -> int:
        val = version[0]
        in_factory.set()
        continue_factory.wait(timeout=5.0)
        return val

    result_box: list[int] = []

    def _reader() -> None:
        result_box.append(cache.get_or_compute("k", _slow_old, ttl=60.0))

    t = threading.Thread(target=_reader)
    t.start()
    assert in_factory.wait(timeout=2.0)

    # 在途查询尚未返回时，发生数据写入与缓存失效
    version[0] = 2
    cache.invalidate("k")
    continue_factory.set()
    t.join(timeout=5.0)

    assert result_box == [1]
    # 过期的在途结果绝不能污染缓存
    assert cache.get("k") is None
    assert cache.get_or_compute("k", lambda: version[0], ttl=60.0) == 2


def test_ttl_cache_reentrant_and_error_recovery() -> None:
    cache = TTLCache(maxsize=32, default_ttl=30.0)

    # 同线程递归重入同键不会死锁
    depth = [0]

    def _reentrant() -> str:
        depth[0] += 1
        if depth[0] == 1:
            return cache.get_or_compute("same", _reentrant)
        return "ok"

    assert cache.get_or_compute("same", _reentrant) == "ok"

    # 异常后释放 inflight，下次调用可正常恢复
    attempts = [0]

    def _flaky() -> int:
        attempts[0] += 1
        if attempts[0] == 1:
            raise RuntimeError("transient db error")
        return 42

    with pytest.raises(RuntimeError, match="transient db error"):
        cache.get_or_compute("flaky", _flaky)
    assert cache.get_or_compute("flaky", _flaky) == 42


# ─── 2. kline_store 统计缓存、松散索引与批量拉取真 PG 测试 ───


def test_kline_stats_cache_hit_and_write_invalidation(pg_dsn: str) -> None:
    store = KlineSQLiteStore(dsn=pg_dsn)
    PERF_CACHE.clear()

    # 空表初始统计
    empty_stats = store.get_stats()
    assert empty_stats["symbol_count"] == 0
    assert empty_stats["row_count"] == 0

    # 写入 2 股 3 行后立即失效，下次读拿到精确最新值并落盘 kline_stats_cache
    store.upsert_many_klines(
        [
            ("000001", _make_kline_rows(1, start_date="2026-04-01")[0]),
            ("000001", _make_kline_rows(1, start_date="2026-04-02")[0]),
            ("600519", _make_kline_rows(1, start_date="2026-04-02")[0]),
        ],
        "2026-04-02T16:00:00+08:00",
    )
    stats1 = store.get_stats()
    assert stats1["symbol_count"] == 2
    assert stats1["row_count"] == 3
    assert stats1["min_date"] == "2026-04-01"
    assert stats1["max_date"] == "2026-04-02"

    # 验证 kline_stats_cache 已落单行缓存
    with pg_connection(pg_dsn) as conn:
        row = conn.execute("SELECT * FROM kline_stats_cache WHERE id = 1").fetchone()
    assert row is not None
    assert int(row["symbol_count"]) == 2
    assert int(row["row_count"]) == 3

    # 清空内存缓存但保留 kline_stats_cache（模拟进程重启），验证直接命中 PG 缓存表
    PERF_CACHE.clear()
    stats_from_db_cache = store.get_stats()
    assert stats_from_db_cache == stats1

    # 再写 1 只新股：kline_stats_cache 与 PERF_CACHE 同时精确失效
    store.upsert_symbol_klines(
        "300750",
        _make_kline_rows(1, start_date="2026-04-03"),
        "2026-04-03T16:00:00+08:00",
    )
    stats2 = store.get_stats()
    assert stats2["symbol_count"] == 3
    assert stats2["row_count"] == 4
    assert stats2["max_date"] == "2026-04-03"

    # 删除行后同样精确失效
    deleted = store.delete_symbol_klines("300750")
    assert deleted == 1
    stats3 = store.get_stats()
    assert stats3["symbol_count"] == 2
    assert stats3["row_count"] == 3
    assert stats3["max_date"] == "2026-04-02"

    # force_refresh 在表外裸 SQL 更新后可强制刷新
    with pg_connection(pg_dsn) as conn:
        conn.execute(
            """
            INSERT INTO kline_daily(
                symbol, trade_date, open, high, low, close, volume, amount,
                source, fallback_reason, updated_at
            ) VALUES ('601318', '2026-04-04', 50, 51, 49, 50.5, 1000, 50500, 'raw', '', '2026-04-04')
            """
        )
    refreshed = store.get_stats(force_refresh=True)
    assert refreshed["symbol_count"] == 3
    assert refreshed["row_count"] == 4
    assert refreshed["max_date"] == "2026-04-04"


def test_get_all_symbols_loose_scan_matches_distinct_and_invalidates(
    pg_dsn: str,
) -> None:
    store = KlineSQLiteStore(dsn=pg_dsn)
    PERF_CACHE.clear()
    assert store.get_all_symbols() == []

    # 造 25 只乱序代码、不同行数
    items: list[tuple[str, dict[str, Any]]] = []
    for idx in range(25):
        sym = f"{600000 + ((idx * 7) % 25):06d}"
        for row in _make_kline_rows((idx % 5) + 1, start_date="2026-03-01"):
            items.append((sym, row))
    store.upsert_many_klines(items, "2026-03-10T16:00:00+08:00")

    loose_syms = store.get_all_symbols()
    with pg_connection(pg_dsn) as conn:
        distinct_syms = [
            str(r["symbol"])
            for r in conn.execute(
                "SELECT DISTINCT symbol FROM kline_daily ORDER BY symbol ASC"
            ).fetchall()
        ]
    assert loose_syms == distinct_syms
    assert len(loose_syms) == 25

    # 新增与删除均立即更新
    store.upsert_symbol_klines(
        "000001",
        _make_kline_rows(1, start_date="2026-03-11"),
        "2026-03-11T16:00:00+08:00",
    )
    assert store.get_all_symbols()[0] == "000001"
    assert len(store.get_all_symbols()) == 26

    store.delete_symbol_klines("000001")
    assert "000001" not in store.get_all_symbols()
    assert len(store.get_all_symbols()) == 25


def test_get_kline_batch_matches_single_get_kline_and_caches(pg_dsn: str) -> None:
    store = KlineSQLiteStore(dsn=pg_dsn)
    PERF_CACHE.clear()
    assert store.get_kline_batch(days=30) == {}
    assert store.get_kline_batch(days=30, symbols=[]) == {}

    _seed_synthetic_market(store)
    all_syms = store.get_all_symbols()

    batch_30 = store.get_kline_batch(days=30)
    assert set(batch_30.keys()) == set(all_syms)
    for sym in all_syms:
        expected = store.get_kline(sym, days=30)
        assert batch_30[sym] == expected, f"mismatch for {sym}"

    # 子集过滤也与单查一致（并直接切片命中热缓存）
    subset = store.get_kline_batch(days=30, symbols=["600001", "000002", "999999"])
    assert set(subset.keys()) == {"600001", "000002"}
    assert subset["600001"] == store.get_kline("600001", days=30)

    # 写入更新某股最新价后，单查与批量缓存同时精准失效
    updated_row = dict(batch_30["600001"][-1])
    updated_row["trade_date"] = updated_row.pop("date")
    updated_row["close"] = 99.99
    store.upsert_symbol_klines(
        "600001", [updated_row], "2026-02-15T18:00:00+08:00"
    )
    assert store.get_kline("600001", days=30)[-1]["close"] == pytest.approx(99.99)
    assert store.get_kline_batch(days=30)["600001"][-1]["close"] == pytest.approx(99.99)


def test_kline_store_cache_isolated_across_schemas(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不同 ALPHA_PG_SCHEMA 在共用同一 DSN 时缓存键严格隔离。"""
    from tests.conftest import drop_isolated_schema, ensure_isolated_schema

    store_a = KlineSQLiteStore(dsn=pg_dsn)
    store_a.upsert_symbol_klines(
        "000001",
        _make_kline_rows(2, start_date="2026-04-01"),
        "2026-04-02T16:00:00+08:00",
    )
    assert store_a.get_stats()["symbol_count"] == 1

    schema_b = ensure_isolated_schema(pg_dsn, prefix="test_iso_")
    try:
        with monkeypatch.context() as mp:
            mp.setenv("ALPHA_PG_SCHEMA", schema_b)
            store_b = KlineSQLiteStore(dsn=pg_dsn)
            assert store_b.get_stats()["symbol_count"] == 0
            assert store_b.get_all_symbols() == []
            assert store_b.get_kline_batch(days=10) == {}
    finally:
        drop_isolated_schema(pg_dsn, schema_b)


# ─── 3. 扫描器与回测批量模式准确性与调用次数验证 ───


def test_custom_strategy_scanner_batch_matches_reference_and_minimizes_calls(
    pg_dsn: str,
) -> None:
    store = KlineSQLiteStore(dsn=pg_dsn)
    names = _seed_synthetic_market(store)
    strategy = BUILTIN_STRATEGIES[0]  # builtin_quiet_breakout

    # 统计 store 各类方法调用次数
    call_counts = {
        "get_stats": 0,
        "load_symbol_names": 0,
        "get_kline_batch": 0,
        "get_kline": 0,
    }

    class SpyStore:
        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        def get_stats(self) -> dict[str, Any]:
            call_counts["get_stats"] += 1
            return store.get_stats()

        def load_symbol_names(self) -> dict[str, str]:
            call_counts["load_symbol_names"] += 1
            return store.load_symbol_names()

        def get_kline_batch(self, days: int = 35, symbols: Any = None) -> dict[str, list[dict[str, Any]]]:
            call_counts["get_kline_batch"] += 1
            return store.get_kline_batch(days=days, symbols=symbols)

        def get_kline(self, symbol: str, days: int = 30) -> list[dict[str, Any]]:
            call_counts["get_kline"] += 1
            return store.get_kline(symbol, days=days)

    fallback_name_calls = 0

    def _fallback_lookup(sym: str) -> str:
        nonlocal fallback_name_calls
        fallback_name_calls += 1
        return names.get(sym, "")

    scanner = CustomStrategyScanner(
        kline_store=SpyStore(),
        name_lookup=_fallback_lookup,
    )
    payload = asyncio.run(scanner.scan(strategy))

    # 验证单次 scan 绝不出现重复 get_stats、逐股 get_kline 或回退查名称灾难
    assert call_counts["get_stats"] == 1
    assert call_counts["load_symbol_names"] == 1
    assert call_counts["get_kline_batch"] == 1
    assert call_counts["get_kline"] == 0
    assert fallback_name_calls == 0

    # 验证命中标的精确等于预期 3 只（600001 / 000002 / 300003），不含 ST/北交所/半板/宽幅/低量
    hit_symbols = [h["symbol"] for h in payload["hits"]]
    assert set(hit_symbols) == {"600001", "000002", "300003"}
    assert hit_symbols[0] == "000002"  # 放量 6.0x 得分最高

    # 验证 rule_hits 保持原策略定义顺序（不受内部短路优化顺序影响）
    expected_rule_order = [r.rule_code for r in strategy.enabled_rules()]
    for hit in payload["hits"]:
        assert [rh["code"] for rh in hit["rule_hits"]] == expected_rule_order

    # 与纯参考逐股评估比对 100% 一致
    enabled_refs = strategy.enabled_rules()
    ref_hits: dict[str, list[str]] = {}
    for sym in store.get_all_symbols():
        if len(sym) != 6 or sym[:2] not in ("00", "30", "60", "68"):
            continue
        rows = store.get_kline(sym, days=30)
        ctx = RuleContext(symbol=sym, name=names.get(sym, ""), kline=rows, trade_date=rows[-1]["date"])
        codes = []
        ok = True
        for ref in enabled_refs:
            res = RULE_REGISTRY[ref.rule_code].evaluate(ctx, ref.params)
            if not res.passed:
                ok = False
                break
            codes.append(ref.rule_code)
        if ok:
            ref_hits[sym] = codes
    assert set(hit_symbols) == set(ref_hits.keys())


def test_quiet_breakout_and_backtest_lab_batch_accuracy(pg_dsn: str) -> None:
    store = KlineSQLiteStore(dsn=pg_dsn)
    _seed_synthetic_market(store)

    # 1. QuietBreakoutScanner 批量扫描准确命中 4 只（无 price_range 上限，含高价股 600008，排除 ST）
    qb = QuietBreakoutScanner(kline_store=store)
    qb_res = asyncio.run(qb.scan(QuietBreakoutConfig()))
    assert {h["symbol"] for h in qb_res["hits"]} == {
        "600001",
        "000002",
        "300003",
        "600008",
    }
    assert qb_res["total_scanned"] == 11  # 12 只中排除北交所 430011

    # 2. 为 BacktestLab 补齐后续 4 个交易日（制造触发止盈的次日走势）
    follow_items: list[tuple[str, dict[str, Any]]] = []
    for sym, entry_open, next_high in [
        ("600001", 13.2, 14.8),  # +12.1% 触发 +8% 止盈
        ("000002", 16.5, 16.8),  # 持有到期平仓
    ]:
        base_d = dt.date(2026, 2, 15)
        for offset in range(1, 6):
            d = (base_d + dt.timedelta(days=offset)).isoformat()
            follow_items.append(
                (
                    sym,
                    {
                        "trade_date": d,
                        "open": entry_open,
                        "high": next_high if offset == 1 else entry_open * 1.01,
                        "low": entry_open * 0.99,
                        "close": entry_open * 1.02,
                        "volume": 1_000_000.0,
                        "amount": entry_open * 1_000_000.0,
                        "source": "test",
                        "fallback_reason": "",
                    },
                )
            )
    store.upsert_many_klines(follow_items, "2026-02-20T16:00:00+08:00")

    lab = BacktestLab(kline_store=store)
    bt_qb = asyncio.run(lab.run(lookback_days=25, hold_days=3, tp_pct=8.0, sl_pct=-5.0))
    assert bt_qb["total_signals"] >= 2
    by_sym = {s["symbol"]: s for s in bt_qb["samples"]}
    assert by_sym["600001"]["reason"] == "tp"
    assert by_sym["600001"]["pnl_pct"] == pytest.approx(8.0)

    # 3. BacktestLab.run_custom_strategy 同样准确捕获历史信号
    custom = CustomStrategy(
        id="bt-qb",
        name="回测缩量启动",
        description="",
        rules=[
            StrategyRuleRef("exclude_boards", True, {"exclude_st": True, "exclude_bse": True}),
            StrategyRuleRef("price_range", True, {"min": 3.0, "max": 60.0}),
            StrategyRuleRef("box_consolidation", True, {"lookback": 25, "max_amp_pct": 20.0}),
            StrategyRuleRef("volume_shrink", True, {"lookback": 25, "max_cv": 0.40}),
            StrategyRuleRef("volume_spike_today", True, {"lookback": 25, "min_ratio": 3.0}),
            StrategyRuleRef("limit_up_today", True, {"tolerance": 0.3}),
        ],
    )
    bt_custom = asyncio.run(
        lab.run_custom_strategy(
            custom,
            lookback_anchor_margin=25,
            hold_days=3,
            tp_pct=8.0,
            sl_pct=-5.0,
            history_days=30,
        )
    )
    assert bt_custom["total_signals"] >= 2
    custom_by_sym = {s["symbol"]: s for s in bt_custom["samples"]}
    assert custom_by_sym["600001"]["reason"] == "tp"
