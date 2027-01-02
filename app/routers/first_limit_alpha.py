"""FirstLimit Alpha 研究路由（训练/推理/回测）。"""
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.container import ServiceContainer
from app.dependencies import get_container
from app.logging_config import current_request_id
from app.routers.jobs import accepted_response, conflict_response
from app.services.error_response import error_detail
from app.services.first_limit_alpha_service import FirstLimitAlphaService
from app.services.jobs import JobConflict
from strategy.first_limit_alpha import (
    BacktestConfig,
    FeatureConfig,
    LabelConfig,
    SampleBuildConfig,
    SequenceConfig,
    TrainingConfig,
)

log = logging.getLogger("routers.first_limit_alpha")

router = APIRouter(tags=["FirstLimit Alpha"])

# 兼容外部显式注入
_service: FirstLimitAlphaService | None = None


def init_first_limit_alpha_router(service: FirstLimitAlphaService) -> APIRouter:
    global _service
    _service = service
    return router


def _service_of(container: ServiceContainer) -> FirstLimitAlphaService:
    if _service is not None:
        return _service
    return container.first_limit_alpha_service


async def _run(fn: Callable[..., Any], /, **kwargs: Any) -> Any:
    """训练/推理为同步重 CPU 调用（torch/lightgbm），统一下放线程避免阻塞事件循环；协程函数直接 await。"""
    if inspect.iscoroutinefunction(fn):
        return await fn(**kwargs)
    result = await asyncio.to_thread(lambda: fn(**kwargs))
    if inspect.isawaitable(result):
        return await result
    return result


async def _dispatch(
    *,
    container: ServiceContainer,
    async_mode: bool,
    kind: str,
    dedupe_key: str,
    params: dict[str, Any],
    error_message: str,
    context: str,
    work: Callable[[], Awaitable[Any]],
    timeout_seconds: float = 600.0,
) -> Any:
    if async_mode:
        job_manager = getattr(container, "job_manager", None)
        if job_manager is None:
            raise HTTPException(status_code=503, detail="JobManager 未初始化")

        async def runner(ctx: Any) -> Any:
            ctx.progress(10.0, f"{kind} 已启动")
            result = await work()
            ctx.progress(95.0, "整理任务结果")
            return result

        req_id = current_request_id()
        try:
            job = await job_manager.submit(
                kind=kind,
                runner=runner,
                dedupe_key=dedupe_key,
                params=params,
                timeout_seconds=timeout_seconds,
                request_id="" if req_id == "-" else req_id,
            )
        except JobConflict as exc:
            return conflict_response(exc)
        return accepted_response(job)

    try:
        return await work()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            error_message,
            exc,
            status_code=500,
            logger=log,
            context=context,
        )


@router.get("/strategy/first-limit-alpha/status")
async def get_first_limit_alpha_status(container: ServiceContainer = Depends(get_container)):
    return _service_of(container).get_status()


@router.post("/strategy/first-limit-alpha/dataset/build")
async def build_first_limit_alpha_dataset(
    start_date: str | None = None,
    end_date: str | None = None,
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
):
    svc = _service_of(container)
    return await _dispatch(
        container=container,
        async_mode=async_mode,
        kind="first_limit_dataset_build",
        dedupe_key=f"{start_date or ''}:{end_date or ''}",
        params={"start_date": start_date, "end_date": end_date},
        error_message="首板数据集构建失败，请稍后重试",
        context="first_limit_alpha dataset build failed",
        work=lambda: _run(
            svc.build_dataset,
            start_date=start_date,
            end_date=end_date,
            build_cfg=SampleBuildConfig(),
            label_cfg=LabelConfig(),
        ),
    )


@router.post("/strategy/first-limit-alpha/features/build")
async def build_first_limit_alpha_features(
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
):
    svc = _service_of(container)
    return await _dispatch(
        container=container,
        async_mode=async_mode,
        kind="first_limit_features_build",
        dedupe_key="default",
        params={},
        error_message="首板特征构建失败，请稍后重试",
        context="first_limit_alpha features build failed",
        work=lambda: _run(svc.build_features, feature_cfg=FeatureConfig()),
    )


@router.post("/strategy/first-limit-alpha/train/baseline")
async def train_first_limit_alpha_baseline(
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
):
    svc = _service_of(container)
    return await _dispatch(
        container=container,
        async_mode=async_mode,
        kind="first_limit_train_baseline",
        dedupe_key="default",
        params={},
        error_message="首板基线模型训练失败，请稍后重试",
        context="first_limit_alpha train baseline failed",
        work=lambda: _run(svc.train_baseline, training_cfg=TrainingConfig()),
    )


@router.post("/strategy/first-limit-alpha/train/sequence")
async def train_first_limit_alpha_sequence(
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
):
    svc = _service_of(container)
    return await _dispatch(
        container=container,
        async_mode=async_mode,
        kind="first_limit_train_sequence",
        dedupe_key="default",
        params={},
        error_message="首板序列模型训练失败，请稍后重试",
        context="first_limit_alpha train sequence failed",
        work=lambda: _run(svc.train_sequence, sequence_cfg=SequenceConfig()),
    )


@router.post("/strategy/first-limit-alpha/inference/run")
async def run_first_limit_alpha_inference(
    trade_date: str | None = None,
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
):
    svc = _service_of(container)
    return await _dispatch(
        container=container,
        async_mode=async_mode,
        kind="first_limit_inference_run",
        dedupe_key=trade_date or "latest",
        params={"trade_date": trade_date},
        error_message="首板模型推理失败，请稍后重试",
        context="first_limit_alpha inference failed",
        work=lambda: _run(svc.run_inference, trade_date=trade_date),
    )


@router.post("/strategy/first-limit-alpha/backtest")
async def run_first_limit_alpha_backtest(
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
):
    svc = _service_of(container)
    return await _dispatch(
        container=container,
        async_mode=async_mode,
        kind="first_limit_backtest",
        dedupe_key="latest",
        params={},
        error_message="首板模型回测失败，请稍后重试",
        context="first_limit_alpha backtest failed",
        work=lambda: _run(svc.backtest_latest, config=BacktestConfig()),
    )
