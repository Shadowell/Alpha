#!/usr/bin/env python3
"""本地零外网历史打板底座与市场情绪周期回填 CLI。

从本地 PostgreSQL ``kline_daily`` + ``kline_daily_extras`` 批量计算近 N 个交易日的：
1. ``limit_board_daily``（使用 ``ON CONFLICT DO NOTHING``，绝不覆写既有 Tushare 真数据）；
2. ``limit_ladder_daily``（逐级连板家数与真实连板晋级率）；
3. ``market_sentiment_daily``（六阶段情绪周期曲线）。

Usage:
    python3 scripts/backfill_local_enrichment.py --days 180
    python3 scripts/backfill_local_enrichment.py --days 180 --dsn postgresql://127.0.0.1:5432/alpha
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.market_enrichment_service import backfill_local_daban_and_sentiment  # noqa: E402
from app.services.pg_pool import redact_dsn, resolve_database_url  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="基于本地 PG K 线数据零外网回填涨停板、连板天梯与六阶段情绪周期。"
    )
    parser.add_argument(
        "--days",
        type=int,
        default=180,
        help="回填最近 N 个交易日（默认 180）",
    )
    parser.add_argument(
        "--dsn",
        type=str,
        default=None,
        help="PostgreSQL 连接串（缺省读取 DATABASE_URL 或默认本地库）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dsn = resolve_database_url(args.dsn)
    print(f"[backfill] target={redact_dsn(dsn)} lookback_days={args.days}")
    result = backfill_local_daban_and_sentiment(dsn, lookback_days=args.days)
    print(
        "[backfill] done: "
        f"dates={result['trade_dates_processed']} "
        f"({result['start_date']}..{result['end_date']}) "
        f"limit_board_inserted={result['limit_board_inserted']} "
        f"limit_board_preserved={result['limit_board_preserved']} "
        f"limit_ladder_upserted={result['limit_ladder_upserted']} "
        f"sentiment_upserted={result['sentiment_upserted']} "
        f"elapsed_ms={result['elapsed_ms']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
