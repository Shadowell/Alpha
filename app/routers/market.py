"""行情 / 漏斗 / 个股路由。"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query

from app.container import ServiceContainer
from app.dependencies import get_container
from app.models import (
    MarketSessionResponse,
    MovePoolRequest,
    PoolEnrollRequest,
    PoolRemoveRequest,
    RecomputeRequest,
)
from app.services.data_provider import normalize_symbol
from app.services.market_session import resolve_market_session
from app.services.time_utils import now_cn

router = APIRouter(tags=["行情"])


@router.get("/funnel")
async def get_funnel(
    trade_date: str | None = None,
    container: ServiceContainer = Depends(get_container),
):
    return await container.funnel_service.get_funnel(trade_date)


@router.get("/funnel/history/dates")
async def get_funnel_history_dates(
    limit: int = Query(default=60, ge=1, le=365),
    container: ServiceContainer = Depends(get_container),
):
    dates = await asyncio.to_thread(
        container.funnel_service.state_store.list_funnel_history_dates,
        limit,
    )
    return {"dates": dates, "count": len(dates)}


@router.get("/market/hot-concepts")
async def get_hot_concepts(
    trade_date: str | None = None,
    container: ServiceContainer = Depends(get_container),
):
    return await container.funnel_service.get_hot_concepts(trade_date)


@router.get("/market/hot-stocks")
async def get_hot_stocks(
    trade_date: str | None = None,
    container: ServiceContainer = Depends(get_container),
):
    return await container.funnel_service.get_hot_stocks(trade_date)


@router.get("/market/session", response_model=MarketSessionResponse)
async def get_market_session(container: ServiceContainer = Depends(get_container)):
    """#57：服务端统一的交易时段/交易日口径（东八区 aware 时间，含法定节假日日历）。"""
    return await resolve_market_session(container.provider)


@router.get("/stock/{symbol}/detail")
async def get_stock_detail(
    symbol: str,
    trade_date: str | None = None,
    kline_days: int = Query(default=30, ge=1, le=365),
    container: ServiceContainer = Depends(get_container),
):
    try:
        return await container.funnel_service.get_stock_detail(symbol, trade_date, kline_days)
    except KeyError:
        raise HTTPException(status_code=404, detail="symbol not found in funnel")


@router.post("/pool/move")
async def move_pool(
    req: MovePoolRequest,
    container: ServiceContainer = Depends(get_container),
):
    resp = await container.funnel_service.move_pool(req.symbol, req.target_pool, req.note)
    if not resp.success:
        # Issue #56：与 /api/notice/pool/move 一致的 4xx 语义（非法层级/池满/不存在）。
        raise HTTPException(status_code=400, detail=resp.message)
    await container.broadcast_snapshot()
    return resp


@router.post("/pool/enroll")
async def enroll_pool(
    req: PoolEnrollRequest,
    container: ServiceContainer = Depends(get_container),
):
    """#50：策略命中入池 — 写入候选池并按逐级规则尽力推进到目标池。

    失败（跨级非法 / 买入池满 / 池位异常）返回 400，文案与 /api/pool/move 完全一致；
    非法池名与非法 symbol 由 Pydantic 422。
    """
    resp = await container.funnel_service.enroll_pool(
        req.symbol, name=req.name, source=req.source, target_pool=req.target_pool
    )
    if not resp.success:
        raise HTTPException(status_code=400, detail=resp.message)
    await container.broadcast_snapshot()
    return resp


@router.post("/pool/remove")
async def remove_pool(
    req: PoolRemoveRequest,
    container: ServiceContainer = Depends(get_container),
):
    """#50：将误入池或需淘汰的个股移出三池漏斗。"""
    resp = await container.funnel_service.remove_pool(req.symbol, note=req.note)
    if not resp.success:
        raise HTTPException(status_code=400, detail=resp.message)
    await container.broadcast_snapshot()
    return resp


@router.delete("/pool/{symbol}")
async def delete_pool_symbol(
    symbol: str,
    container: ServiceContainer = Depends(get_container),
):
    """#50：RESTful 移出选股池端点。"""
    resp = await container.funnel_service.remove_pool(symbol)
    if not resp.success:
        raise HTTPException(status_code=400, detail=resp.message)
    await container.broadcast_snapshot()
    return resp


@router.post("/score/recompute")
async def recompute(
    req: RecomputeRequest,
    container: ServiceContainer = Depends(get_container),
):
    await container.funnel_service.recompute(req.symbol)
    await container.broadcast_snapshot()
    return {"success": True}


@router.get("/stock/{symbol}/realtime")
async def get_stock_realtime(
    symbol: str,
    container: ServiceContainer = Depends(get_container),
):
    """盘中实时行情（当天 OHLCV），从全市场 snapshot 中过滤。"""
    clean = normalize_symbol(symbol)
    df = await container.provider.get_realtime_snapshot(cache_ttl_seconds=60)
    if df.empty:
        return {"symbol": clean, "found": False}
    row = df[df["代码"] == clean]
    if row.empty:
        return {"symbol": clean, "found": False}
    r = row.iloc[0]
    return {
        "symbol": clean,
        "found": True,
        "date": now_cn().date().isoformat(),
        "open": float(r.get("今开", 0)),
        "high": float(r.get("最高", 0)),
        "low": float(r.get("最低", 0)),
        "close": float(r.get("最新价", 0)),
        "volume": float(r.get("成交量", 0)),
        "amount": float(r.get("成交额", 0)),
        "prev_close": float(r.get("昨收", 0)),
        "change_pct": float(r.get("涨跌幅", 0)),
    }


@router.get("/strategy/profile")
async def get_strategy_profile(container: ServiceContainer = Depends(get_container)):
    return await container.funnel_service.get_strategy_profile()
