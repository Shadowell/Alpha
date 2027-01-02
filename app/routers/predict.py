"""热门股票 AI 路由。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app.container import ServiceContainer
from app.dependencies import get_container
from app.models import HotStockAIConfigUpdate, MovePoolRequest

router = APIRouter(tags=["热门股票 AI"])


# ── 热门股票智能分析 ──


@router.get("/strategy/hot-stock-ai")
async def get_hot_stock_ai_snapshot(container: ServiceContainer = Depends(get_container)):
    return container.hot_stock_ai_service.get_snapshot()


@router.post("/strategy/hot-stock-ai/run")
async def run_hot_stock_ai(container: ServiceContainer = Depends(get_container)):
    service = container.hot_stock_ai_service
    if service.running:
        raise HTTPException(status_code=409, detail="热门股票智能分析任务已在执行中")
    container.background_tasks.spawn(service.run(trigger="manual"), name="hot-stock-ai-manual")
    return {
        "success": True,
        "message": "热门股票智能分析任务已启动",
        "snapshot": service.get_snapshot(),
    }


@router.post("/strategy/hot-stock-ai/pool/move")
async def move_hot_stock_ai_pool(
    req: MovePoolRequest,
    container: ServiceContainer = Depends(get_container),
):
    try:
        return container.hot_stock_ai_service.move_pool(req.symbol, req.target_pool)
    except KeyError:
        raise HTTPException(status_code=404, detail="symbol not found in hot stock ai pools")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/strategy/hot-stock-ai/config")
async def get_hot_stock_ai_config(container: ServiceContainer = Depends(get_container)):
    return container.hot_stock_ai_service.get_config()


@router.post("/strategy/hot-stock-ai/config")
async def update_hot_stock_ai_config(
    payload: HotStockAIConfigUpdate,
    container: ServiceContainer = Depends(get_container),
):
    patch = payload.model_dump(exclude_unset=True, exclude_none=True)
    cfg = container.hot_stock_ai_service.update_config(patch)
    return {"success": True, "config": cfg}
