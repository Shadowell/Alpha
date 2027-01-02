"""打板研究与回测路由（#23 标签 / #24 微观结构 / #25 市场情绪 / #26 回测 / #36 增量验证）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Any

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.container import ServiceContainer
from app.dependencies import get_container
from app.logging_config import current_request_id
from app.routers.jobs import accepted_response, conflict_response
from app.services.error_response import error_detail
from app.services.jobs import JobConflict
from app.services.limit_up_backtest import run_limit_up_backtest
from app.services.pg_pool import pg_connection
from app.services.pg_reader import open_readonly, resolve_dsn
from app.services.sentiment_factors import VALID_MARKET_SCOPES, compute_sentiment_frame
from app.services.time_utils import now_cn

log = logging.getLogger("routers.daban")

router = APIRouter(tags=["打板研究"])

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$|^\d{8}$")


def _safe_float(val: Any) -> float | None:
    if val is None or pd.isna(val):
        return None
    f = float(val)
    return f if pd.notna(f) else None


def _safe_int(val: Any) -> int | None:
    if val is None or pd.isna(val):
        return None
    return int(val)


def _resolve_market_dsn(container: ServiceContainer) -> str:
    return resolve_dsn(
        getattr(container, "database_url", None)
        or getattr(container, "kline_db_path", None)
    )


def _parse_optional_date(value: str | None, field_name: str) -> str | None:
    """校验可选日期参数（YYYY-MM-DD / YYYYMMDD）并归一化为 ISO 格式；非法直接 400。"""
    if value is None:
        return None
    text = str(value).strip()
    if not _DATE_RE.match(text):
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} 需为 YYYY-MM-DD 或 YYYYMMDD",
        )
    iso = f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) == 8 else text
    try:
        date.fromisoformat(iso)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} 不是有效日期",
        ) from None
    return iso


class SentimentComputeRequest(BaseModel):
    start_date: str | None = None
    end_date: str | None = None
    market_scope: str = "all"
    persist: bool = True


@router.post("/market/sentiment/compute")
async def compute_market_sentiment(
    req: SentimentComputeRequest,
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """#25：计算（并可选落库至 market_sentiment_daily）市场情绪周期与连板梯队因子。"""
    end_d = _parse_optional_date(req.end_date, "end_date") or now_cn().date().isoformat()
    start_d = _parse_optional_date(req.start_date, "start_date") or (
        date.fromisoformat(end_d) - timedelta(days=30)
    ).isoformat()
    if start_d > end_d:
        raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")
    if req.market_scope not in VALID_MARKET_SCOPES:
        raise HTTPException(
            status_code=400,
            detail=f"market_scope 仅支持: {', '.join(VALID_MARKET_SCOPES)}",
        )

    dsn = _resolve_market_dsn(container)

    def _run() -> list[dict[str, Any]]:
        frame = compute_sentiment_frame(
            dsn, start_d, end_d, market_scope=req.market_scope
        )
        if frame.empty:
            return []
        records: list[dict[str, Any]] = []
        ts = now_cn().isoformat()
        for _, row in frame.iterrows():
            rec = {k: (None if pd.isna(v) else v) for k, v in row.to_dict().items()}
            records.append(rec)

        if req.persist:
            with pg_connection(dsn) as conn:
                for rec in records:
                    conn.execute(
                        """
                        INSERT INTO market_sentiment_daily (
                            trade_date, sentiment_score, regime, limit_up_count,
                            limit_down_count, broken_board_rate, max_board_height,
                            first_board_count, continuation_count, promotion_rate,
                            payload_json, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT(trade_date) DO UPDATE SET
                            sentiment_score=excluded.sentiment_score,
                            regime=excluded.regime,
                            limit_up_count=excluded.limit_up_count,
                            limit_down_count=excluded.limit_down_count,
                            broken_board_rate=excluded.broken_board_rate,
                            max_board_height=excluded.max_board_height,
                            first_board_count=excluded.first_board_count,
                            continuation_count=excluded.continuation_count,
                            promotion_rate=excluded.promotion_rate,
                            payload_json=excluded.payload_json,
                            updated_at=excluded.updated_at
                        """,
                        (
                            str(rec.get("trade_date", "")),
                            _safe_float(rec.get("sentiment_score")),
                            str(rec.get("regime", "")),
                            _safe_int(rec.get("limit_up_count")),
                            _safe_int(rec.get("limit_down_count")),
                            _safe_float(rec.get("broken_board_rate")),
                            _safe_int(rec.get("max_board_height")),
                            _safe_int(rec.get("first_board_count")),
                            _safe_int(rec.get("continuation_count")),
                            _safe_float(rec.get("promotion_rate")),
                            json.dumps(rec, ensure_ascii=False, default=str),
                            ts,
                        ),
                    )
        return records

    try:
        items = await asyncio.to_thread(_run)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "市场情绪计算暂时不可用，请稍后重试",
            exc,
            status_code=500,
            logger=log,
            context="compute market sentiment failed",
        )
    return {"status": "ok", "count": len(items), "items": items[-10:]}


@router.get("/market/sentiment/latest")
async def get_latest_market_sentiment(
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """#25：读取最新一日市场情绪周期快照。"""
    dsn = _resolve_market_dsn(container)

    def _query() -> dict[str, Any] | None:
        with open_readonly(dsn) as conn:
            row = conn.execute(
                "SELECT * FROM market_sentiment_daily ORDER BY trade_date DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row is not None else None

    try:
        latest = await asyncio.to_thread(_query)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "市场情绪快照暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="latest market sentiment query failed",
        )
    return {"available": latest is not None, "latest": latest}


@router.get("/market/sentiment/history")
async def get_market_sentiment_history(
    limit: int = Query(30, ge=1, le=500),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """#25：读取历史市场情绪周期序列。"""
    dsn = _resolve_market_dsn(container)

    def _query() -> list[dict[str, Any]]:
        with open_readonly(dsn) as conn:
            rows = conn.execute(
                "SELECT * FROM market_sentiment_daily ORDER BY trade_date DESC LIMIT %s",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    try:
        items = await asyncio.to_thread(_query)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "市场情绪历史暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="market sentiment history query failed",
        )
    return {"count": len(items), "items": items}


async def _submit_daban_job(
    *,
    container: ServiceContainer,
    kind: str,
    dedupe_key: str,
    params: dict[str, Any],
    work: Callable[[], Awaitable[Any]],
    timeout_seconds: float = 300.0,
) -> Any:
    job_manager = getattr(container, "job_manager", None)
    if job_manager is None:
        raise HTTPException(status_code=503, detail="JobManager 未初始化")

    async def runner(ctx: Any) -> Any:
        ctx.progress(10.0, f"{kind} 已启动")
        res = await work()
        ctx.progress(95.0, "整理任务结果")
        return res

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


class LimitUpBacktestRequest(BaseModel):
    signals: list[dict[str, Any]] = Field(default_factory=list)
    as_of: str | None = None
    mode: str = "strict"
    initial_cash: float = Field(default=1_000_000.0, gt=0)


@router.post("/daban/backtest")
async def post_daban_backtest(
    req: LimitUpBacktestRequest,
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """#26：打板可成交性、容量与真实交易约束回测入口。"""
    if req.mode not in ("strict", "loose"):
        raise HTTPException(status_code=400, detail="mode 仅支持 strict / loose")
    as_of = _parse_optional_date(req.as_of, "as_of")
    dsn = _resolve_market_dsn(container)

    async def _execute() -> Any:
        return await asyncio.to_thread(
            run_limit_up_backtest,
            req.signals,
            db_path=dsn,
            as_of=as_of,
            mode=req.mode,
            initial_capital=req.initial_cash,
        )

    if async_mode:
        return await _submit_daban_job(
            container=container,
            kind="daban_backtest",
            dedupe_key=f"{req.mode}:{as_of or 'latest'}",
            params={
                "mode": req.mode,
                "as_of": as_of,
                "initial_cash": req.initial_cash,
                "signal_count": len(req.signals),
            },
            work=_execute,
        )

    try:
        result = await _execute()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "打板回测执行失败，请稍后重试",
            exc,
            status_code=500,
            logger=log,
            context="daban backtest failed",
        )
    return result


@router.get("/daban/microstructure/quality")
async def get_microstructure_quality(
    as_of_date: str | None = Query(default=None),
    symbols: str | None = Query(default=None, description="逗号分隔股票代码"),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """#24：涨停微观结构与股性因子质量报告。"""
    dt = _parse_optional_date(as_of_date, "as_of_date") or now_cn().date().isoformat()
    sym_list = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else []
    dsn = _resolve_market_dsn(container)

    def _run() -> dict[str, Any]:
        from strategy.first_limit_alpha.microstructure_features import (
            microstructure_quality_report,
        )

        target_symbols = list(sym_list)
        if not target_symbols:
            with open_readonly(dsn) as conn:
                rows = conn.execute(
                    "SELECT symbol FROM limit_board_daily "
                    "GROUP BY symbol ORDER BY MAX(trade_date) DESC LIMIT 50"
                ).fetchall()
                target_symbols = [
                    str(r["symbol"]) for r in rows if r and r.get("symbol")
                ]
        return microstructure_quality_report(dsn, target_symbols, dt)

    try:
        report = await asyncio.to_thread(_run)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "微观结构质量报告暂时不可用",
            exc,
            status_code=500,
            logger=log,
            context="microstructure quality failed",
        )
    return report


class LabelBuildRequest(BaseModel):
    mode: str = "all_limit_up"
    start_date: str | None = None
    end_date: str | None = None
    symbols: list[str] | None = None


@router.post("/daban/labels/build")
async def post_daban_labels_build(
    req: LabelBuildRequest,
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """#23：构建打板可执行标签数据集并返回分布报告。"""
    start_d = _parse_optional_date(req.start_date, "start_date")
    end_d = _parse_optional_date(req.end_date, "end_date")
    if start_d and end_d and start_d > end_d:
        raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")

    from strategy.first_limit_alpha.label_engine import (
        SAMPLE_MODES,
        build_executable_label_dataset,
    )

    if req.mode not in SAMPLE_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"mode 仅支持: {', '.join(SAMPLE_MODES)}",
        )

    dsn = _resolve_market_dsn(container)

    async def _execute() -> dict[str, Any]:
        res = await asyncio.to_thread(
            build_executable_label_dataset,
            dsn,
            None,
            mode=req.mode,
            start_date=start_d,
            end_date=end_d,
            symbols=req.symbols,
        )
        summary = {k: v for k, v in res.items() if k != "frame"}
        frame = res.get("frame")
        summary["row_count"] = int(len(frame)) if isinstance(frame, pd.DataFrame) else 0
        return summary

    if async_mode:
        return await _submit_daban_job(
            container=container,
            kind="daban_labels_build",
            dedupe_key=f"{req.mode}:{start_d or ''}:{end_d or ''}",
            params={
                "mode": req.mode,
                "start_date": start_d,
                "end_date": end_d,
            },
            work=_execute,
        )

    try:
        return await _execute()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "打板标签构建失败，请稍后重试",
            exc,
            status_code=500,
            logger=log,
            context="daban labels build failed",
        )


class ValidationRunRequest(BaseModel):
    scenario: str = "informative_sequence"
    n_dates: int = Field(default=60, ge=30, le=300)


@router.post("/daban/validation/run")
async def post_daban_validation_run(
    req: ValidationRunRequest,
    async_mode: bool = Query(default=False),
    container: ServiceContainer = Depends(get_container),
) -> Any:
    """#36：运行序列与多模态模型增量验证（基于 Synthetic/Panel 契约）。"""
    from strategy.model_validation.cli import (
        GateConfig,
        ModelSpec,
        ROLE_BASELINE,
        ROLE_CANDIDATE,
        SCENARIOS,
        SyntheticConfig,
        ValidationConfig,
        WalkForwardConfig,
        make_synthetic_panel,
        run_validation,
    )

    if req.scenario not in SCENARIOS:
        raise HTTPException(
            status_code=400, detail=f"scenario 仅支持: {', '.join(SCENARIOS)}"
        )

    def _run() -> dict[str, Any]:
        panel = make_synthetic_panel(
            SyntheticConfig(scenario=req.scenario, n_dates=req.n_dates)  # type: ignore[arg-type]
        )
        cfg = ValidationConfig(
            seed=42,
            label_horizon=2,
            top_k=5,
            walk_forward=WalkForwardConfig(
                test_size=6, train_size=20, embargo=1, max_folds=3
            ),
            gate=GateConfig(min_windows=3),
            models=(
                ModelSpec(
                    "tabular_baseline",
                    ROLE_BASELINE,
                    "RidgeTabularModel",
                    {"name": "tabular_baseline"},
                ),
                ModelSpec(
                    "sequence_candidate",
                    ROLE_CANDIDATE,
                    "SequenceTemporalModel",
                    {"name": "sequence_candidate"},
                ),
            ),
            data_version=f"synthetic:{req.scenario}",
            feature_version="synthetic:v0",
        )
        report = run_validation(panel, cfg)
        return {
            "scenario": req.scenario,
            "overall_decision": getattr(report, "overall_decision", "reject"),
            "keep": getattr(report, "overall_decision", "") == "keep",
            "blockers": list(getattr(report, "blockers", [])),
        }

    async def _execute() -> dict[str, Any]:
        return await asyncio.to_thread(_run)

    if async_mode:
        return await _submit_daban_job(
            container=container,
            kind="daban_validation_run",
            dedupe_key=f"{req.scenario}:{req.n_dates}",
            params={"scenario": req.scenario, "n_dates": req.n_dates},
            work=_execute,
        )

    try:
        return await _execute()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 脱敏内部异常
        return error_detail(
            "模型增量验证执行失败，请稍后重试",
            exc,
            status_code=500,
            logger=log,
            context="daban validation run failed",
        )
