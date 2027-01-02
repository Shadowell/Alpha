#!/usr/bin/env python3
"""Phase 2A 百倍性能引擎压测与验证脚本。

在目标 PostgreSQL 库（默认本机 ``postgresql://127.0.0.1:5432/alpha``）上实测：
1. ``kline_store.get_stats()``（冷算回填 / PG 缓存表读取 / 进程内热命中）；
2. ``kline_store.get_all_symbols()``（主键松散索引扫描冷查 / 热命中 + 精确性核对）；
3. ``kline_store.get_kline(symbol, 30)``（单股冷查 / 热命中）；
4. ``kline_store.get_kline_batch(35)``（全市场单 SQL 批量冷查 / 热命中）；
5. ``CustomStrategyScanner.scan(builtin_quiet_breakout)`` 全市场 5,045 股（冷态 / 热态）；
6. ``QuietBreakoutScanner.scan()`` 全市场（热态）；
7. 输出结构化对比表格与 JSON，计算相对基线（1180ms / 250ms / 3647ms）的提速倍数。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.custom_strategy import BUILTIN_STRATEGIES, CustomStrategyScanner  # noqa: E402
from app.services.kline_store import KlineSQLiteStore  # noqa: E402
from app.services.perf_cache import PERF_CACHE  # noqa: E402
from app.services.pg_pool import (  # noqa: E402
    active_search_path,
    pg_connection,
    resolve_database_url,
    resolve_schema,
)
from app.services.quiet_breakout_scanner import QuietBreakoutScanner  # noqa: E402

# 来自基线实测（board #52）的 Before 基准耗时（ms）
BASELINES_MS: dict[str, float] = {
    "get_stats": 1180.0,
    "get_all_symbols": 250.0,
    "get_kline_batch_35": 1300.0,
    "custom_strategy_scan": 3647.0,
    "custom_strategy_scan_cold_names": 14600.0,
    "quiet_breakout_scan": 1500.0,
}


def _ms(elapsed_seconds: float) -> float:
    return round(elapsed_seconds * 1000.0, 3)


def _speedup(baseline_ms: float, actual_ms: float) -> float:
    if actual_ms <= 0:
        return 0.0
    return round(baseline_ms / actual_ms, 1)


def _inspect_pg_indexes(dsn: str) -> dict[str, Any]:
    market_schema = resolve_schema("market")
    with pg_connection(dsn) as conn:
        idx_rows = conn.execute(
            """
            SELECT schemaname, tablename, indexname,
                   pg_relation_size(quote_ident(schemaname) || '.' || quote_ident(indexname)) AS size_bytes
            FROM pg_indexes
            WHERE schemaname = %s
              AND tablename IN ('kline_daily', 'kline_daily_extras', 'moneyflow_daily', 'kline_stats_cache')
            ORDER BY tablename, indexname
            """,
            (market_schema,),
        ).fetchall()
        table_size = conn.execute(
            "SELECT COALESCE(pg_total_relation_size(to_regclass('kline_daily')), 0) AS bytes"
        ).fetchone()

    names = [str(r["indexname"]) for r in idx_rows]
    return {
        "kline_daily_total_mb": round(
            int(table_size["bytes"] or 0) / (1024 * 1024), 2
        )
        if table_size
        else 0.0,
        "redundant_idx_kline_symbol_date_present": "idx_kline_symbol_date" in names,
        "idx_daily_extras_date_present": "idx_daily_extras_date" in names,
        "idx_moneyflow_date_present": "idx_moneyflow_date" in names,
        "indexes": [
            {
                "table": str(r["tablename"]),
                "index": str(r["indexname"]),
                "size_mb": round(int(r["size_bytes"] or 0) / (1024 * 1024), 2),
            }
            for r in idx_rows
        ],
    }


def run_benchmark(dsn: str, *, runs: int = 3) -> dict[str, Any]:
    resolved_dsn = resolve_database_url(dsn)
    store = KlineSQLiteStore(dsn=resolved_dsn)
    PERF_CACHE.clear()
    PERF_CACHE.reset_stats()

    # 1. get_stats: 冷回算 -> PG kline_stats_cache 读 -> PERF_CACHE 热命中
    store.invalidate_cache(clear_db_stats=True)
    t0 = time.perf_counter()
    stats_cold_recompute = store.get_stats()
    stats_cold_recompute_ms = _ms(time.perf_counter() - t0)

    # 清内存但保留 PG kline_stats_cache（模拟进程重启后首次读）
    PERF_CACHE.clear()
    db_cache_times: list[float] = []
    for _ in range(runs):
        PERF_CACHE.clear()
        t0 = time.perf_counter()
        _ = store.get_stats()
        db_cache_times.append(_ms(time.perf_counter() - t0))
    stats_db_cache_ms = round(sum(db_cache_times) / len(db_cache_times), 3)

    # 热内存命中
    hot_times: list[float] = []
    for _ in range(max(runs, 10)):
        t0 = time.perf_counter()
        _ = store.get_stats()
        hot_times.append(_ms(time.perf_counter() - t0))
    stats_hot_ms = round(sum(hot_times) / len(hot_times), 4)

    # 2. get_all_symbols: 冷松散索引扫描 -> 热命中
    sym_cold_times: list[float] = []
    symbols: list[str] = []
    for _ in range(runs):
        PERF_CACHE.invalidate((*store._cache_prefix(), "all_symbols"))
        t0 = time.perf_counter()
        symbols = store.get_all_symbols()
        sym_cold_times.append(_ms(time.perf_counter() - t0))
    symbols_cold_ms = round(sum(sym_cold_times) / len(sym_cold_times), 3)

    sym_hot_times: list[float] = []
    for _ in range(max(runs, 10)):
        t0 = time.perf_counter()
        _ = store.get_all_symbols()
        sym_hot_times.append(_ms(time.perf_counter() - t0))
    symbols_hot_ms = round(sum(sym_hot_times) / len(sym_hot_times), 4)

    # 3. 单股 get_kline(30): 冷 -> 热
    sample_symbol = symbols[0] if symbols else "000001"
    PERF_CACHE.invalidate_prefix((*store._cache_prefix(), "kline", sample_symbol))
    t0 = time.perf_counter()
    sample_rows = store.get_kline(sample_symbol, days=30)
    kline_single_cold_ms = _ms(time.perf_counter() - t0)

    single_hot_times: list[float] = []
    for _ in range(max(runs, 10)):
        t0 = time.perf_counter()
        _ = store.get_kline(sample_symbol, days=30)
        single_hot_times.append(_ms(time.perf_counter() - t0))
    kline_single_hot_ms = round(sum(single_hot_times) / len(single_hot_times), 4)

    # 4. get_kline_batch(35): 冷单 SQL -> 热命中
    PERF_CACHE.invalidate_prefix((*store._cache_prefix(), "batch_window"))
    PERF_CACHE.invalidate_prefix((*store._cache_prefix(), "kline_batch"))
    t0 = time.perf_counter()
    batch_35 = store.get_kline_batch(days=35)
    batch_35_cold_ms = _ms(time.perf_counter() - t0)

    batch_hot_times: list[float] = []
    for _ in range(max(runs, 5)):
        t0 = time.perf_counter()
        _ = store.get_kline_batch(days=35)
        batch_hot_times.append(_ms(time.perf_counter() - t0))
    batch_35_hot_ms = round(sum(batch_hot_times) / len(batch_hot_times), 4)
    batch_35_total_rows = sum(len(v) for v in batch_35.values())

    # 5. CustomStrategyScanner.scan(builtin_quiet_breakout) 全市场冷态 / 热态
    strategy = BUILTIN_STRATEGIES[0]
    scanner = CustomStrategyScanner(kline_store=store)

    # 冷态：清空内存缓存（保留 PG kline_stats_cache）
    PERF_CACHE.clear()
    t0 = time.perf_counter()
    scan_cold = asyncio.run(scanner.scan(strategy))
    scan_cold_ms = _ms(time.perf_counter() - t0)

    # 热态：PERF_CACHE 命中
    scan_hot_times: list[float] = []
    scan_hot: dict[str, Any] = scan_cold
    for _ in range(runs):
        t0 = time.perf_counter()
        scan_hot = asyncio.run(scanner.scan(strategy))
        scan_hot_times.append(_ms(time.perf_counter() - t0))
    scan_hot_ms = round(sum(scan_hot_times) / len(scan_hot_times), 3)

    # 6. QuietBreakoutScanner.scan() 全市场冷态 / 热态
    qb_scanner = QuietBreakoutScanner(kline_store=store)
    PERF_CACHE.clear()
    t0 = time.perf_counter()
    qb_cold = asyncio.run(qb_scanner.scan())
    qb_cold_ms = _ms(time.perf_counter() - t0)

    t0 = time.perf_counter()
    qb_hot = asyncio.run(qb_scanner.scan())
    qb_hot_ms = _ms(time.perf_counter() - t0)

    pg_meta = _inspect_pg_indexes(resolved_dsn)

    metrics = {
        "get_stats": {
            "baseline_ms": BASELINES_MS["get_stats"],
            "cold_recompute_ms": stats_cold_recompute_ms,
            "warm_db_cache_ms": stats_db_cache_ms,
            "hot_mem_ms": stats_hot_ms,
            "speedup_warm_db_x": _speedup(BASELINES_MS["get_stats"], stats_db_cache_ms),
            "speedup_hot_mem_x": _speedup(BASELINES_MS["get_stats"], stats_hot_ms),
            "symbol_count": stats_cold_recompute["symbol_count"],
            "row_count": stats_cold_recompute["row_count"],
            "min_date": stats_cold_recompute["min_date"],
            "max_date": stats_cold_recompute["max_date"],
        },
        "get_all_symbols": {
            "baseline_ms": BASELINES_MS["get_all_symbols"],
            "cold_loose_scan_ms": symbols_cold_ms,
            "hot_mem_ms": symbols_hot_ms,
            "speedup_cold_x": _speedup(BASELINES_MS["get_all_symbols"], symbols_cold_ms),
            "speedup_hot_x": _speedup(BASELINES_MS["get_all_symbols"], symbols_hot_ms),
            "count": len(symbols),
        },
        "get_kline_single": {
            "symbol": sample_symbol,
            "rows": len(sample_rows),
            "cold_ms": kline_single_cold_ms,
            "hot_ms": kline_single_hot_ms,
        },
        "get_kline_batch_35": {
            "baseline_ms": BASELINES_MS["get_kline_batch_35"],
            "cold_ms": batch_35_cold_ms,
            "hot_ms": batch_35_hot_ms,
            "speedup_cold_x": _speedup(
                BASELINES_MS["get_kline_batch_35"], batch_35_cold_ms
            ),
            "speedup_hot_x": _speedup(
                BASELINES_MS["get_kline_batch_35"], batch_35_hot_ms
            ),
            "symbols": len(batch_35),
            "rows": batch_35_total_rows,
        },
        "custom_strategy_scan": {
            "strategy_id": strategy.id,
            "baseline_ms": BASELINES_MS["custom_strategy_scan"],
            "baseline_cold_names_ms": BASELINES_MS["custom_strategy_scan_cold_names"],
            "cold_ms": scan_cold_ms,
            "hot_ms": scan_hot_ms,
            "speedup_cold_x": _speedup(
                BASELINES_MS["custom_strategy_scan"], scan_cold_ms
            ),
            "speedup_hot_x": _speedup(
                BASELINES_MS["custom_strategy_scan"], scan_hot_ms
            ),
            "speedup_vs_cold_names_hot_x": _speedup(
                BASELINES_MS["custom_strategy_scan_cold_names"], scan_hot_ms
            ),
            "total_scanned": scan_hot["total_scanned"],
            "total_hits": scan_hot["total_hits"],
            "hits_consistent": [h["symbol"] for h in scan_cold["hits"]]
            == [h["symbol"] for h in scan_hot["hits"]],
        },
        "quiet_breakout_scan": {
            "baseline_ms": BASELINES_MS["quiet_breakout_scan"],
            "cold_ms": qb_cold_ms,
            "hot_ms": qb_hot_ms,
            "speedup_hot_x": _speedup(BASELINES_MS["quiet_breakout_scan"], qb_hot_ms),
            "total_scanned": qb_hot["total_scanned"],
            "total_hits": qb_hot["total_hits"],
            "hits_consistent": [h["symbol"] for h in qb_cold["hits"]]
            == [h["symbol"] for h in qb_hot["hits"]],
        },
    }

    return {
        "search_path": active_search_path(),
        "runs": runs,
        "pg_indexes": pg_meta,
        "perf_cache": PERF_CACHE.stats(),
        "benchmarks": metrics,
    }


def _print_table(report: dict[str, Any]) -> None:
    b = report["benchmarks"]
    rows = [
        (
            "get_stats() [PG缓存表]",
            f"{b['get_stats']['baseline_ms']:.1f} ms",
            f"{b['get_stats']['warm_db_cache_ms']:.2f} ms",
            f"{b['get_stats']['speedup_warm_db_x']:.1f}x",
        ),
        (
            "get_stats() [内存热命中]",
            f"{b['get_stats']['baseline_ms']:.1f} ms",
            f"{b['get_stats']['hot_mem_ms']:.4f} ms",
            f"{b['get_stats']['speedup_hot_mem_x']:.1f}x",
        ),
        (
            "get_all_symbols() [冷松散扫描]",
            f"{b['get_all_symbols']['baseline_ms']:.1f} ms",
            f"{b['get_all_symbols']['cold_loose_scan_ms']:.2f} ms",
            f"{b['get_all_symbols']['speedup_cold_x']:.1f}x",
        ),
        (
            "get_all_symbols() [内存热命中]",
            f"{b['get_all_symbols']['baseline_ms']:.1f} ms",
            f"{b['get_all_symbols']['hot_mem_ms']:.4f} ms",
            f"{b['get_all_symbols']['speedup_hot_x']:.1f}x",
        ),
        (
            "get_kline_batch(35) [冷单SQL]",
            f"{b['get_kline_batch_35']['baseline_ms']:.1f} ms",
            f"{b['get_kline_batch_35']['cold_ms']:.2f} ms",
            f"{b['get_kline_batch_35']['speedup_cold_x']:.1f}x",
        ),
        (
            "get_kline_batch(35) [内存热命中]",
            f"{b['get_kline_batch_35']['baseline_ms']:.1f} ms",
            f"{b['get_kline_batch_35']['hot_ms']:.4f} ms",
            f"{b['get_kline_batch_35']['speedup_hot_x']:.1f}x",
        ),
        (
            f"CustomStrategyScanner({b['custom_strategy_scan']['total_scanned']}) [冷态]",
            f"{b['custom_strategy_scan']['baseline_ms']:.1f} ms",
            f"{b['custom_strategy_scan']['cold_ms']:.2f} ms",
            f"{b['custom_strategy_scan']['speedup_cold_x']:.1f}x",
        ),
        (
            f"CustomStrategyScanner({b['custom_strategy_scan']['total_scanned']}) [热态]",
            f"{b['custom_strategy_scan']['baseline_ms']:.1f} ms",
            f"{b['custom_strategy_scan']['hot_ms']:.2f} ms",
            f"{b['custom_strategy_scan']['speedup_hot_x']:.1f}x",
        ),
        (
            f"QuietBreakoutScanner({b['quiet_breakout_scan']['total_scanned']}) [热态]",
            f"{b['quiet_breakout_scan']['baseline_ms']:.1f} ms",
            f"{b['quiet_breakout_scan']['hot_ms']:.2f} ms",
            f"{b['quiet_breakout_scan']['speedup_hot_x']:.1f}x",
        ),
    ]
    print("\n=== Phase 2A 百倍性能引擎压测报告 ===")
    print(
        f"数据规模: {b['get_stats']['symbol_count']} 股 / "
        f"{b['get_stats']['row_count']:,} 行 "
        f"({b['get_stats']['min_date']} ~ {b['get_stats']['max_date']}) | "
        f"kline_daily={report['pg_indexes']['kline_daily_total_mb']} MB"
    )
    print(
        f"冗余索引 idx_kline_symbol_date 已删除: "
        f"{not report['pg_indexes']['redundant_idx_kline_symbol_date_present']} | "
        f"extras日期索引: {report['pg_indexes']['idx_daily_extras_date_present']} | "
        f"moneyflow日期索引: {report['pg_indexes']['idx_moneyflow_date_present']}"
    )
    print("-" * 82)
    print(f"{'指标':<42} {'基线(Before)':>14} {'实测(After)':>14} {'提速倍数':>10}")
    print("-" * 82)
    for name, base, after, sp in rows:
        print(f"{name:<42} {base:>14} {after:>14} {sp:>10}")
    print("-" * 82)
    print(
        f"CustomStrategy hits={b['custom_strategy_scan']['total_hits']} "
        f"(cold==hot: {b['custom_strategy_scan']['hits_consistent']}) | "
        f"QuietBreakout hits={b['quiet_breakout_scan']['total_hits']}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Alpha Phase 2A 性能压测脚本")
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL DSN（默认读取 DATABASE_URL 或 postgresql://127.0.0.1:5432/alpha）",
    )
    parser.add_argument("--runs", type=int, default=3, help="每项重复测量次数")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_only",
        help="仅输出结构化 JSON（便于脚本/CI 采集）",
    )
    parser.add_argument("--output", default=None, help="可选：将 JSON 报告写入指定文件")
    args = parser.parse_args()

    dsn = args.dsn or resolve_database_url("postgresql://127.0.0.1:5432/alpha")
    report = run_benchmark(dsn, runs=max(1, int(args.runs)))

    if args.output:
        Path(args.output).write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    if args.json_only:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_table(report)
        print("\nJSON Summary:")
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
