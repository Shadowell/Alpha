"""数据全景 BFF、市场宽度、个股 360° 与打板研究路由（Phase 2B）。

由 ``app/main.py`` 统一挂载到 ``/api`` 前缀。所有阻塞数据库查询均经
``asyncio.to_thread`` 下放至线程池，所有内部异常经
:func:`app.services.error_response.error_detail` 脱敏返回。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import threading
import time
from collections.abc import Awaitable, Mapping
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from app.container import ServiceContainer
from app.dependencies import get_container
from app.routers.jobs import accepted_response, conflict_response
from app.services.error_response import error_detail
from app.services.jobs import JobConflict, JobContext
from app.services.market_enrichment_service import (
    backfill_local_daban_and_sentiment,
    clear_enrichment_cache,
    get_daban_factors_capability,
    get_daban_factors_for_symbol,
    get_daban_hotmoney_summary,
    get_daban_overview,
    get_daban_timing_plan,
    get_limit_board_summary,
    get_market_breadth,
    get_market_capital_flow_summary,
    get_market_indices,
    get_market_sentiment_summary,
    get_stock_profile_360,
    search_stocks,
)
from app.services.market_session import resolve_market_session
from app.services.pg_pool import active_search_path, resolve_database_url
from app.services.realtime_daban_service import (
    fetch_stock_orderbook,
    fetch_ths_big_deals,
    fetch_ths_concept_flows,
    fetch_ths_industry_flows,
    fetch_ths_stock_flows,
    get_realtime_daban_feed,
)
from app.services.sentiment_factors import normalize_symbol
from app.services.time_utils import now_cn

log = logging.getLogger("routers.dashboard")

router = APIRouter(tags=["数据全景与打板"])

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$|^\d{8}$")
_SYMBOL_6_RE = re.compile(r"^\d{6}$")

_OVERVIEW_CACHE_TTL_SECONDS = 15.0
_OVERVIEW_CACHE_LOCK = threading.Lock()
_OVERVIEW_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


def clear_dashboard_cache() -> None:
    """清空首屏聚合 BFF 进程内热缓存（供回填落库后或单测调用）。"""
    with _OVERVIEW_CACHE_LOCK:
        _OVERVIEW_CACHE.clear()


def _resolve_dsn(container: ServiceContainer) -> str:
    return resolve_database_url(
        getattr(container, "database_url", None)
        or getattr(getattr(container, "kline_store", None), "dsn", None)
    )


def _validate_optional_date(
    value: str | None,
    field_name: str = "trade_date",
) -> str | None:
    """校验可选交易日（YYYY-MM-DD 或 YYYYMMDD），非法直接 400。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _DATE_RE.fullmatch(text):
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} 需为 YYYY-MM-DD 或 YYYYMMDD",
        )
    iso = f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) == 8 else text
    try:
        dt.date.fromisoformat(iso)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} 不是有效日期",
        ) from None
    return iso


def _validate_symbol(symbol: str) -> str:
    """规范化并校验 6 位数字股票代码（允许 600519 / 600519.SH / SH600519），非法 400。"""
    raw = str(symbol or "").strip().upper()
    if raw.startswith(("SH", "SZ", "BJ")) and len(raw) == 8 and raw[2:].isdigit():
        clean = raw[2:]
    else:
        clean = normalize_symbol(raw)
    if not _SYMBOL_6_RE.fullmatch(clean):
        raise HTTPException(
            status_code=400,
            detail="symbol 需为 6 位数字股票代码",
        )
    return clean


def _to_plain_dict(obj: Any) -> Any:
    if obj is None:
        return None
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        return _to_plain_dict(dump())
    if isinstance(obj, (dt.datetime, dt.date)):
        return obj.isoformat()
    if isinstance(obj, Mapping):
        return {str(k): _to_plain_dict(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_plain_dict(v) for v in obj]
    return obj


# ─── 首屏超级聚合 BFF ────────────────────────────────────────────


@router.get("/dashboard/overview")
async def get_dashboard_overview(
    refresh: bool = Query(False, description="跳过 15s 热缓存强制重算"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """首屏超级聚合 BFF：并发拉取市场全景数据，单子项异常局部降级绝不拖垮整页。"""
    dsn = _resolve_dsn(container)
    cache_key = (dsn, active_search_path())
    if not refresh:
        now_mono = time.monotonic()
        with _OVERVIEW_CACHE_LOCK:
            cached = _OVERVIEW_CACHE.get(cache_key)
            if cached is not None and now_mono < cached[0]:
                return cached[1]

    degraded_sections: list[str] = []

    async def _safe(name: str, coro: Awaitable[Any], fallback: Any) -> Any:
        try:
            return await coro
        except Exception as exc:  # noqa: BLE001 — 单子项局部降级隔离
            log.warning("dashboard section %s degraded: %s", name, type(exc).__name__)
            degraded_sections.append(name)
            return fallback

    async def _get_funnel_stats() -> dict[str, Any]:
        funnel = await container.funnel_service.get_funnel()
        data = _to_plain_dict(funnel) or {}
        stats = data.get("stats") or {}
        c = int(stats.get("candidate") or 0)
        f = int(stats.get("focus") or 0)
        b = int(stats.get("buy") or 0)
        return {
            "trade_date": data.get("trade_date", ""),
            "updated_at": data.get("updated_at", ""),
            "candidate": c,
            "focus": f,
            "buy": b,
            "total": c + f + b,
        }

    async def _get_hot_concepts() -> dict[str, Any]:
        resp = await container.funnel_service.get_hot_concepts()
        return _to_plain_dict(resp)

    async def _get_hot_stocks() -> dict[str, Any]:
        resp = await container.funnel_service.get_hot_stocks()
        return _to_plain_dict(resp)

    async def _get_paper_summary() -> dict[str, Any]:
        summary = await asyncio.to_thread(container.paper_trading.get_summary)
        return _to_plain_dict(summary)

    async def _get_kline_stats() -> dict[str, Any]:
        stats = await asyncio.to_thread(container.kline_cache_service.get_stats)
        return _to_plain_dict(stats)

    empty_session = {
        "market_session": "closed",
        "is_trading_day": False,
        "china_time": now_cn().isoformat(),
    }

    (
        session_info,
        indices,
        breadth,
        sentiment,
        capital_flow,
        hot_concepts,
        hot_stocks,
        funnel_stats,
        limit_board_summary,
        paper_summary,
        kline_stats,
        timing_plan,
    ) = await asyncio.gather(
        _safe("market_session", resolve_market_session(container.provider), empty_session),
        _safe("indices", asyncio.to_thread(get_market_indices, dsn, 60), {"trade_date": None, "items": []}),
        _safe("breadth", asyncio.to_thread(get_market_breadth, dsn), {"trade_date": None, "total_stocks": 0, "distribution": []}),
        _safe("sentiment", asyncio.to_thread(get_market_sentiment_summary, dsn, history_days=30), {"available": False, "latest": None, "history": []}),
        _safe("capital_flow", asyncio.to_thread(get_market_capital_flow_summary, dsn, 20), {"latest_date": None, "items": []}),
        _safe("hot_concepts", _get_hot_concepts(), {"trade_date": "", "updated_at": "", "frozen": False, "items": []}),
        _safe("hot_stocks", _get_hot_stocks(), {"trade_date": "", "updated_at": "", "frozen": False, "items": []}),
        _safe("funnel_stats", _get_funnel_stats(), {"trade_date": "", "updated_at": "", "candidate": 0, "focus": 0, "buy": 0, "total": 0}),
        _safe("limit_board_summary", asyncio.to_thread(get_limit_board_summary, dsn), {"trade_date": None, "limit_up_count": 0, "limit_down_count": 0, "broken_board_count": 0, "broken_board_rate": 0.0, "max_board_height": 0, "ladder": []}),
        _safe("paper_summary", _get_paper_summary(), {"open_count": 0, "closed_count": 0, "total_asset": 1_000_000}),
        _safe("kline_stats", _get_kline_stats(), {"symbol_count": 0, "row_count": 0, "min_date": "", "max_date": ""}),
        _safe("timing_plan", asyncio.to_thread(get_daban_timing_plan, dsn), {"available": False, "regime": None, "risk_level": "caution"}),
    )

    payload: dict[str, Any] = {
        "server_time": now_cn().isoformat(),
        "market_session": session_info.get("market_session", "closed"),
        "is_trading_day": bool(session_info.get("is_trading_day", False)),
        "degraded_sections": degraded_sections,
        "indices": indices,
        "breadth": breadth,
        "sentiment": sentiment,
        "capital_flow": capital_flow,
        "hot_concepts": hot_concepts,
        "hot_stocks": hot_stocks,
        "funnel_stats": funnel_stats,
        "limit_board_summary": limit_board_summary,
        "paper_summary": paper_summary,
        "kline_stats": kline_stats,
        "timing_plan": timing_plan,
    }

    if not degraded_sections:
        with _OVERVIEW_CACHE_LOCK:
            _OVERVIEW_CACHE[cache_key] = (
                time.monotonic() + _OVERVIEW_CACHE_TTL_SECONDS,
                payload,
            )
    return payload


# ─── 指数 / 宽度 / 搜股 / 个股 360° ──────────────────────────────


@router.get("/market/indices")
async def api_market_indices(
    days: int = Query(60, ge=5, le=365, description="返回近 N 日走势 sparkline"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """获取上证/深证/创业板/沪深300四大指数最新行情与近 N 日走势。"""
    dsn = _resolve_dsn(container)
    try:
        return await asyncio.to_thread(get_market_indices, dsn, days)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "大盘指数数据暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="market indices query failed",
        )


@router.get("/market/breadth")
async def api_market_breadth(
    trade_date: str | None = Query(None, description="交易日 YYYY-MM-DD，默认最新"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """获取全市场涨跌宽度与 11 档涨跌幅分布直方图。"""
    norm_date = _validate_optional_date(trade_date, "trade_date")
    dsn = _resolve_dsn(container)
    try:
        return await asyncio.to_thread(get_market_breadth, dsn, norm_date)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "市场宽度数据暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="market breadth query failed",
        )


@router.get("/stock/{symbol}/profile")
async def api_stock_profile_360(
    symbol: str,
    days: int = Query(120, ge=20, le=365, description="历史 K 线天数"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """个股 360° 全景聚合（行情/MA/MACD/RSI/BOLL/估值/资金流/涨停股性/龙虎榜/概念/公告）。"""
    code = _validate_symbol(symbol)
    dsn = _resolve_dsn(container)
    try:
        return await asyncio.to_thread(
            get_stock_profile_360, dsn, code, days, container
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "个股全景数据暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="stock profile 360 query failed",
        )


@router.get("/stocks/search")
async def api_stocks_search(
    q: str = Query("", max_length=64, description="6 位代码前缀或股票名称关键词"),
    limit: int = Query(20, ge=1, le=50),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """全局极速搜股（Cmd+K），基于内存缓存支持代码前缀与名称模糊匹配。"""
    dsn = _resolve_dsn(container)
    try:
        items = await asyncio.to_thread(search_stocks, dsn, q, limit)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "股票搜索暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="stocks search failed",
        )
    return {"query": q.strip(), "count": len(items), "items": items}


# ─── 打板研究与游资择时只读 API ──────────────────────────────────


@router.get("/daban/overview")
async def api_daban_overview(
    trade_date: str | None = Query(None, description="交易日 YYYY-MM-DD，默认最新"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """打板与游资复盘总览（情绪+择时+涨停/炸板/跌停+天梯+龙虎榜+游资+北向十大）。"""
    norm_date = _validate_optional_date(trade_date, "trade_date")
    dsn = _resolve_dsn(container)
    try:
        return await asyncio.to_thread(get_daban_overview, dsn, norm_date)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "打板全景数据暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="daban overview query failed",
        )


@router.get("/daban/timing/plan")
async def api_daban_timing_plan(
    trade_date: str | None = Query(None, description="交易日 YYYY-MM-DD，默认最新"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """基于情绪周期计算当日打板择时与仓位风控计划。"""
    norm_date = _validate_optional_date(trade_date, "trade_date")
    dsn = _resolve_dsn(container)
    try:
        return await asyncio.to_thread(get_daban_timing_plan, dsn, norm_date)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "打板择时计划暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="daban timing plan query failed",
        )


@router.get("/daban/hotmoney/summary")
async def api_daban_hotmoney_summary(
    trade_date: str | None = Query(None, description="交易日 YYYY-MM-DD，默认最新"),
    limit: int = Query(30, ge=1, le=100),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """游资名录、最新龙虎榜席位净买入活跃榜与 T+1 跟随/反跟信号汇总。"""
    norm_date = _validate_optional_date(trade_date, "trade_date")
    dsn = _resolve_dsn(container)
    try:
        return await asyncio.to_thread(
            get_daban_hotmoney_summary, dsn, norm_date, limit
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "游资席位汇总暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="daban hotmoney summary query failed",
        )


@router.get("/daban/factors/capability")
async def api_daban_factors_capability() -> Any:
    """暴露 137 项打板因子族能力矩阵与数据就绪状态。"""
    try:
        return await asyncio.to_thread(get_daban_factors_capability)
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "因子能力矩阵暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="daban factors capability failed",
        )


@router.get("/daban/factors/{symbol}")
async def api_daban_factors_for_symbol(
    symbol: str,
    trade_date: str | None = Query(None, description="交易日 YYYY-MM-DD，默认最新"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """计算单股 4 大打板因子族快照（含 missing_count / ready 标记）。"""
    code = _validate_symbol(symbol)
    norm_date = _validate_optional_date(trade_date, "trade_date")
    dsn = _resolve_dsn(container)
    try:
        return await asyncio.to_thread(
            get_daban_factors_for_symbol, dsn, code, norm_date
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "个股打板因子计算暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="daban symbol factors failed",
        )


# ─── 实时打板作战台与同花顺资金流 API ─────────────────────────────


@router.get("/daban/realtime-feed")
async def api_daban_realtime_feed(
    trade_date: str | None = Query(None, description="交易日 YYYY-MM-DD 或 YYYYMMDD，默认最新"),
    min_big_deal_wan: float = Query(0.0, ge=0, description="大单过滤下限（万元），仅影响返回列表"),
    only_buy: bool = Query(False, description="仅返回买盘大单（仅影响返回列表）"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """短线打板一屏作战台实时聚合（同花顺资金流/大单 + 东财四池/异动 + 择时情绪）。"""
    norm_date = _validate_optional_date(trade_date, "trade_date")
    dsn = _resolve_dsn(container)

    async def _safe_timing() -> dict[str, Any] | None:
        try:
            return await asyncio.to_thread(get_daban_timing_plan, dsn, norm_date)
        except Exception as exc:  # noqa: BLE001 — 局部降级隔离
            log.warning("realtime feed timing_plan degraded: %s", type(exc).__name__)
            return None

    async def _safe_sentiment_latest() -> dict[str, Any] | None:
        try:
            res = await asyncio.to_thread(get_market_sentiment_summary, dsn, history_days=30)
            latest = res.get("latest") if isinstance(res, Mapping) else None
            return dict(latest) if isinstance(latest, Mapping) else None
        except Exception as exc:  # noqa: BLE001 — 局部降级隔离
            log.warning("realtime feed sentiment degraded: %s", type(exc).__name__)
            return None

    try:
        timing_plan, sentiment_latest = await asyncio.gather(
            _safe_timing(),
            _safe_sentiment_latest(),
        )
        return await get_realtime_daban_feed(
            dsn,
            trade_date=norm_date,
            min_big_deal_wan=min_big_deal_wan,
            only_buy=only_buy,
            timing_plan=timing_plan,
            sentiment_latest=sentiment_latest,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "实时打板作战台数据暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="daban realtime feed failed",
        )


@router.get("/daban/ths-flows")
async def api_daban_ths_flows(
    kind: Literal["stock", "concept", "industry", "big_deal"] = Query(
        "stock", description="数据类型：stock / concept / industry / big_deal"
    ),
    limit: int = Query(50, ge=1, le=100, description="返回条数上限"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """同花顺实时资金流与大单追踪直查接口（支持 Tushare 与本地 PG 降级）。"""
    dsn = _resolve_dsn(container)
    try:
        if kind == "big_deal":
            result = await fetch_ths_big_deals(limit=limit, dsn=dsn)
        elif kind == "concept":
            result = await fetch_ths_concept_flows(limit=limit, dsn=dsn)
        elif kind == "industry":
            result = await fetch_ths_industry_flows(limit=limit, dsn=dsn)
        else:
            result = await fetch_ths_stock_flows(limit=limit, dsn=dsn)
        items = result.get("items") or []
        return {
            "kind": kind,
            "source": str(result.get("source") or "empty"),
            "count": len(items),
            "items": items,
        }
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "同花顺资金流数据暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="daban ths flows failed",
        )


@router.get("/stock/{symbol}/orderbook")
async def api_stock_orderbook(
    symbol: str,
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """获取个股实时五档盘口与主力/超大单净流入快照（严格 6 位代码校验）。"""
    clean = str(symbol or "").strip()
    if not _SYMBOL_6_RE.fullmatch(clean):
        raise HTTPException(
            status_code=400,
            detail="symbol 需为 6 位数字股票代码",
        )
    dsn = _resolve_dsn(container)
    try:
        return await fetch_stock_orderbook(clean, dsn)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "个股五档盘口数据暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="stock orderbook failed",
        )


# ─── 本地历史打板与情绪回填任务触发 ──────────────────────────────


@router.post("/jobs/daban-backfill")
async def post_daban_backfill(
    days: int = Query(180, ge=1, le=500, description="回填最近 N 个交易日"),
    sync: bool = Query(False, description="是否同步等待执行完成"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """触发本地零外网历史涨停板/连板天梯/情绪周期回填（默认 202 异步 JobManager）。"""
    dsn = _resolve_dsn(container)

    def _run_backfill() -> dict[str, Any]:
        result = backfill_local_daban_and_sentiment(dsn, lookback_days=days)
        clear_enrichment_cache()
        clear_dashboard_cache()
        return result

    if sync:
        try:
            return await asyncio.to_thread(_run_backfill)
        except Exception as exc:  # noqa: BLE001
            return error_detail(
                "历史打板与情绪回填失败，请稍后重试",
                exc,
                status_code=500,
                logger=log,
                context="sync daban backfill failed",
            )

    async def _runner(ctx: JobContext) -> dict[str, Any]:
        ctx.progress(15.0, f"开始本地自算回填近 {days} 个交易日打板与情绪数据...")
        result = await asyncio.to_thread(_run_backfill)
        ctx.progress(95.0, "回填完成，正在刷新缓存...")
        return result

    try:
        job = await container.job_manager.submit(
            kind="daban_backfill",
            dedupe_key="daban_backfill",
            params={"days": days},
            runner=_runner,
            timeout_seconds=600.0,
        )
    except JobConflict as exc:
        return conflict_response(exc)
    except Exception as exc:  # noqa: BLE001
        return error_detail(
            "提交历史回填任务失败",
            exc,
            status_code=500,
            logger=log,
            context="submit daban backfill job failed",
        )
    return accepted_response(job)
