"""#33 另类情绪因子路由（受 ALPHA_ALT_SENTIMENT_ENABLED 开关门控，默认 false）。"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.container import ServiceContainer
from app.dependencies import get_container
from app.services.alt_sentiment.normalize import normalize_symbol
from app.services.alt_sentiment.service import AltSentimentService
from app.services.error_response import error_detail

log = logging.getLogger("routers.alt_sentiment")

router = APIRouter(prefix="/alt-sentiment", tags=["另类情绪"])

_TRADE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$|^\d{8}$")


def _is_enabled() -> bool:
    return os.getenv("ALPHA_ALT_SENTIMENT_ENABLED", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _service(container: ServiceContainer) -> AltSentimentService:
    svc = getattr(container, "alt_sentiment_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="AltSentimentService 未初始化")
    return svc


def _normalize_optional_trade_date(value: str | None) -> str | None:
    """校验可选交易日（YYYY-MM-DD / YYYYMMDD）并归一化为 ISO 格式；非法直接 400。"""
    if value is None:
        return None
    text = str(value).strip()
    if not _TRADE_DATE_RE.match(text):
        raise HTTPException(
            status_code=400, detail="trade_date 需为 YYYY-MM-DD 或 YYYYMMDD"
        )
    iso = f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) == 8 else text
    try:
        dt.date.fromisoformat(iso)
    except ValueError:
        raise HTTPException(status_code=400, detail="trade_date 不是有效日期") from None
    return iso


class AltSyncRequest(BaseModel):
    trade_date: str | None = Field(default=None, max_length=16)
    symbols: list[str] = Field(default_factory=list, max_length=200)
    include_market_comment: bool = True
    include_irm: bool = True


@router.get("/sources")
async def get_alt_sources(container: ServiceContainer = Depends(get_container)) -> Any:
    svc = _service(container)
    try:
        assessment = svc.source_assessment()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "另类情绪数据源评估暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="alt sentiment sources failed",
        )
    return {
        "enabled": _is_enabled(),
        "assessment": assessment,
    }


@router.post("/sync")
async def sync_alt_sentiment(
    req: AltSyncRequest,
    container: ServiceContainer = Depends(get_container),
) -> Any:
    if not _is_enabled():
        raise HTTPException(
            status_code=403,
            detail="另类情绪采集未启用（需设置 ALPHA_ALT_SENTIMENT_ENABLED=true）",
        )
    norm_date = _normalize_optional_trade_date(req.trade_date)
    svc = _service(container)
    try:
        res = await svc.run_daily(
            req.symbols,
            trade_date=norm_date,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "另类情绪同步失败，请稍后重试",
            exc,
            status_code=503,
            logger=log,
            context="alt sentiment sync failed",
        )
    return {"status": "ok", "result": res}


@router.get("/factors/{symbol}")
async def get_alt_factors(
    symbol: str,
    trade_date: str | None = Query(default=None),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    norm_date = _normalize_optional_trade_date(trade_date)
    svc = _service(container)
    if svc.store is None:
        raise HTTPException(status_code=503, detail="AltSentimentStore 未初始化")
    norm = normalize_symbol(symbol)
    if not norm:
        raise HTTPException(status_code=400, detail="symbol 需包含有效 6 位股票代码")
    try:
        rows = await asyncio.to_thread(
            svc.store.load_daily,
            symbol=norm,
            start_date=norm_date,
            end_date=norm_date,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "另类情绪因子暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="alt sentiment factors query failed",
        )
    items = [r.to_dict() if hasattr(r, "to_dict") else r for r in rows]
    return {"symbol": norm, "trade_date": norm_date, "count": len(items), "items": items}


@router.get("/coverage")
async def get_alt_coverage(
    trade_date: str | None = Query(default=None),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    norm_date = _normalize_optional_trade_date(trade_date)
    svc = _service(container)
    if svc.store is None:
        raise HTTPException(status_code=503, detail="AltSentimentStore 未初始化")
    try:
        rows = await asyncio.to_thread(
            svc.store.load_daily,
            start_date=norm_date,
            end_date=norm_date,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "另类情绪覆盖率暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="alt sentiment coverage query failed",
        )
    return {
        "enabled": _is_enabled(),
        "trade_date": norm_date,
        "daily_rows": len(rows),
        "symbols": sorted(
            {str(getattr(r, "symbol", "")) for r in rows if getattr(r, "symbol", None)}
        ),
    }


@router.get("/offline-report")
async def get_alt_offline_report(
    container: ServiceContainer = Depends(get_container),
) -> Any:
    svc = _service(container)
    try:
        assessment = svc.source_assessment()
        markdown = svc.report_markdown()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "另类情绪离线报告暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="alt sentiment offline report failed",
        )
    return {
        "enabled": _is_enabled(),
        "assessment": assessment,
        "markdown": markdown,
    }
