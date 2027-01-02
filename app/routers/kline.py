"""K 线同步模块 — 缓存同步、定时任务。

路由前缀: /api  (由 main.py include 时指定)
服务通过 app.state.container 依赖注入；`init_kline_router()` 保留给外部/测试兼容。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, status

from app.container import ServiceContainer
from app.dependencies import get_container
from app.services.data_provider import AkshareDataProvider, normalize_symbol
from app.services.kline_cache_service import KlineCacheService
from app.services.pg_pool import (
    check_pg_readable,
    redact_dsn,
    resolve_database_url,
    resolve_schema,
)

_CONNINFO_PASSWORD_RE = re.compile(
    r"(?i)(?:^|\s)password\s*=\s*(?:'((?:\\.|[^'])*)'|(\S+))"
)

log = logging.getLogger("routers.kline")

router = APIRouter(tags=["K线同步"])

# 兼容外部显式注入（旧 main.py / 脚本）
_provider: AkshareDataProvider | None = None
_kline_cache_service: KlineCacheService | None = None


def init_kline_router(
    provider: AkshareDataProvider,
    kline_cache_service: KlineCacheService,
) -> APIRouter:
    """注入依赖并返回 router（兼容旧调用方式）。"""
    global _provider, _kline_cache_service
    _provider = provider
    _kline_cache_service = kline_cache_service
    return router


def _service(container: ServiceContainer) -> KlineCacheService:
    return _kline_cache_service or container.kline_cache_service


# ── 同步任务路由 ──────────────────────────────────────────


def _prepare_pg_for_shutdown(dsn: str | Path | None = None) -> dict[str, Any]:
    health = check_pg_readable(dsn)
    return {
        "engine": "postgresql",
        "status": "ok" if health["ok"] else "failed",
        **health,
    }


@router.post("/admin/shutdown-prepare")
async def admin_shutdown_prepare(
    reason: str = "restart",
    container: ServiceContainer = Depends(get_container),
):
    dsn = getattr(container, "database_url", None) or getattr(
        getattr(container, "kline_store", None), "dsn", None
    )
    database = await asyncio.to_thread(_prepare_pg_for_shutdown, dsn)
    return {
        "success": True,
        "reason": reason,
        "database": database,
        "sqlite": [],
    }


@router.post("/jobs/kline-cache/sync", status_code=status.HTTP_202_ACCEPTED)
async def run_kline_cache_sync(
    trade_date: str | None = None,
    force: bool = False,
    trigger_mode: str = "manual",
    window_days: int | None = None,
    container: ServiceContainer = Depends(get_container),
):
    return _service(container).enqueue_sync_trade_date(
        trade_date=trade_date, force=force, trigger_mode=trigger_mode, window_days=window_days,
    )


@router.post("/jobs/kline-cache/incremental-sync", status_code=status.HTTP_202_ACCEPTED)
async def run_kline_incremental_sync(
    trade_date: str | None = None,
    trigger_mode: str = "manual",
    container: ServiceContainer = Depends(get_container),
):
    return _service(container).enqueue_incremental_sync(
        trade_date=trade_date, trigger_mode=trigger_mode,
    )


@router.post("/jobs/kline-cache/batch-incremental-sync", status_code=status.HTTP_202_ACCEPTED)
async def run_kline_batch_incremental_sync(
    start_date: str,
    end_date: str,
    trigger_mode: str = "manual",
    container: ServiceContainer = Depends(get_container),
):
    payload = await _service(container).enqueue_incremental_range(
        start_date=start_date,
        end_date=end_date,
        trigger_mode=trigger_mode,
    )
    if not payload.get("success"):
        raise HTTPException(status_code=400, detail=payload.get("message", "批量同步提交失败"))
    return payload


@router.post("/jobs/kline-cache/initialize", status_code=status.HTTP_202_ACCEPTED)
async def initialize_kline_cache(
    window_days: int = 120,
    container: ServiceContainer = Depends(get_container),
):
    """冷启动一键初始化：回补全市场近 N 个自然日的K线历史。"""
    service = _service(container)
    try:
        stats = await asyncio.to_thread(service.get_stats)
    except Exception:  # noqa: BLE001 — 统计失败不阻断初始化
        stats = {}
    window = max(30, min(int(window_days), 1095))
    payload = service.enqueue_sync_trade_date(
        trade_date=None,
        force=True,
        trigger_mode="initialize",
        window_days=window,
    )
    return {
        "already_initialized": int(stats.get("row_count") or 0) > 0,
        "window_days": window,
        **payload,
    }


@router.get("/jobs/kline-cache/status")
async def get_kline_cache_status(container: ServiceContainer = Depends(get_container)):
    return _service(container).get_sync_state()


@router.get("/jobs/kline-cache/data-source")
async def get_kline_data_source_status(container: ServiceContainer = Depends(get_container)):
    return _service(container).get_data_source_status()


@router.get("/jobs/kline-cache/progress")
async def get_kline_cache_progress(container: ServiceContainer = Depends(get_container)):
    service = _service(container)
    payload = service.get_sync_progress()
    task = service._queue_task
    payload.update(
        {
            "queue_size": len(service._queue),
            "syncing": service._syncing,
            "queue_task": str(task) if task is not None else "",
            "queue_task_done": bool(task is not None and task.done()),
            "event_loop_tasks": len(asyncio.all_tasks()),
        }
    )
    return payload


@router.get("/jobs/kline-cache/logs")
async def get_kline_cache_logs(
    page: int = 1,
    page_size: int = 20,
    container: ServiceContainer = Depends(get_container),
):
    return _service(container).list_sync_logs(page=page, page_size=page_size)


@router.get("/jobs/kline-cache/logs/{task_id}")
async def get_kline_cache_log_detail(
    task_id: str,
    container: ServiceContainer = Depends(get_container),
):
    payload = _service(container).get_sync_log_detail(task_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="task not found")
    return payload


@router.get("/jobs/kline-cache/stats")
async def get_kline_cache_stats(container: ServiceContainer = Depends(get_container)):
    return _service(container).get_stats()


@router.post("/jobs/kline-cache/check")
async def run_kline_data_check(container: ServiceContainer = Depends(get_container)):
    return await _service(container).check_data_integrity(days=30)


@router.get("/jobs/kline-cache/report")
async def get_kline_check_report(container: ServiceContainer = Depends(get_container)):
    report = _service(container).get_latest_check_report()
    if report is None:
        return {"status": "none", "message": "暂无检查报告"}
    return report


# ── K 线查询路由 ──────────────────────────────────────────


@router.get("/kline/{symbol}")
async def get_cached_kline(
    symbol: str,
    days: int = 30,
    container: ServiceContainer = Depends(get_container),
):
    clean_symbol = normalize_symbol(symbol)
    items = _service(container).get_kline(symbol=clean_symbol, days=days)
    return {
        "symbol": clean_symbol,
        "days": max(1, min(days, 365)),
        "count": len(items),
        "items": items,
    }


@router.get("/kline/{symbol}/extras")
async def get_cached_kline_extras(
    symbol: str,
    days: int = 30,
    container: ServiceContainer = Depends(get_container),
):
    clean_symbol = normalize_symbol(symbol)
    service = _service(container)
    items = await asyncio.to_thread(
        service.store.get_daily_extras, clean_symbol, days
    )
    return {
        "symbol": clean_symbol,
        "days": max(1, min(days, 365)),
        "count": len(items),
        "items": items,
    }


@router.get("/kline/{symbol}/moneyflow")
async def get_cached_kline_moneyflow(
    symbol: str,
    days: int = 30,
    container: ServiceContainer = Depends(get_container),
):
    clean_symbol = normalize_symbol(symbol)
    service = _service(container)
    items = await asyncio.to_thread(
        service.store.get_moneyflow, clean_symbol, days
    )
    return {
        "symbol": clean_symbol,
        "days": max(1, min(days, 365)),
        "count": len(items),
        "items": items,
    }


@router.get("/kline/{symbol}/minute")
async def get_cached_kline_minute(
    symbol: str,
    trade_date: str | None = None,
    limit: int = 500,
    container: ServiceContainer = Depends(get_container),
):
    clean_symbol = normalize_symbol(symbol)
    service = _service(container)
    query_date = ""
    if trade_date:
        query_date = service._normalize_trade_date(trade_date)
        if not query_date:
            raise HTTPException(status_code=400, detail="trade_date 需为 YYYY-MM-DD 或 YYYYMMDD")
    items = await asyncio.to_thread(
        service.store.get_minute_bars,
        clean_symbol,
        query_date or None,
        limit,
    )
    return {
        "symbol": clean_symbol,
        "trade_date": query_date,
        "count": len(items),
        "items": items,
    }


@router.get("/market/capital-flow")
async def get_market_capital_flow(
    days: int = 30,
    container: ServiceContainer = Depends(get_container),
):
    service = _service(container)
    items = await asyncio.to_thread(
        service.store.get_market_capital_flow, days
    )
    return {"days": max(1, min(days, 365)), "count": len(items), "items": items}


@router.get("/market/index-daily")
async def get_market_index_daily(
    ts_code: str = "000001.SH",
    days: int = 30,
    container: ServiceContainer = Depends(get_container),
):
    service = _service(container)
    items = await asyncio.to_thread(
        service.store.get_index_daily, ts_code, days
    )
    return {
        "ts_code": ts_code,
        "days": max(1, min(days, 365)),
        "count": len(items),
        "items": items,
    }


@router.get("/jobs/kline-cache/enrichment-status")
async def get_enrichment_status(
    container: ServiceContainer = Depends(get_container),
):
    service = _service(container)
    items = await asyncio.to_thread(service.store.get_enrichment_overview)
    return {"count": len(items), "items": items}


@router.post("/jobs/kline-cache/enrichment-sync")
async def run_enrichment_sync(
    trade_date: str | None = None,
    container: ServiceContainer = Depends(get_container),
):
    result = await _service(container).sync_enrichment(
        trade_date=trade_date, trigger_mode="manual"
    )
    return result


# ── 后台定时同步任务 ──────────────────────────────────────


async def kline_cache_loop(
    kline_cache_service: KlineCacheService,
    db_paths: Sequence[str | Path] | None = None,
    *,
    dsn: str | Path | None = None,
    backup_dir: str | Path | None = None,
) -> None:
    """后台循环：每 10 分钟检测是否需要自动同步 K 线；每天 20 点后自动执行 PostgreSQL 热备。"""
    await asyncio.sleep(10)
    last_backup_date: str = ""
    resolved_dsn = dsn or getattr(
        getattr(kline_cache_service, "store", None), "dsn", None
    )
    resolved_backup_dir: Path | None = (
        Path(backup_dir) if backup_dir is not None else None
    )
    if resolved_backup_dir is None and db_paths:
        resolved_backup_dir = Path(db_paths[0]).parent / "backups"
    while True:
        try:
            result = await kline_cache_service.run_if_due()
            if result is not None:
                log.info("daily sync completed: %s", result.get("message"))
                try:
                    report = await kline_cache_service.check_data_integrity(days=30)
                    log.info(
                        "integrity check: %s coverage=%s%%",
                        report.get("status"),
                        report.get("coverage_pct"),
                    )
                except Exception as chk_exc:  # noqa: BLE001 — 完整性检查失败不阻断同步
                    log.warning("integrity check failed: %s", chk_exc)
        except Exception as exc:  # noqa: BLE001 — 循环必须存活
            log.exception("kline cache loop error: %s", exc)

        # 每日 20:00 后对 PostgreSQL 数据库做一次 pg_dump -Fc 热备，保留最近 7 份。
        try:
            from app.services.time_utils import now_cn as _now_cn

            today = _now_cn().date().isoformat()
            if _now_cn().hour >= 20 and last_backup_date != today:
                done = await asyncio.to_thread(
                    _backup_postgres,
                    resolved_dsn,
                    resolved_backup_dir,
                )
                last_backup_date = today
                if done:
                    log.info("daily postgres backup done: %s", done)
        except Exception as exc:  # noqa: BLE001 — 备份失败不影响主循环
            log.warning("daily backup failed: %s", exc)

        await asyncio.sleep(600)


async def minute_sync_loop(
    kline_cache_service: KlineCacheService,
    funnel_service: object,
) -> None:
    """交易时段每分钟同步一次买入池分钟线；非交易时段空转。"""
    from app.config import POOL_BUY

    await asyncio.sleep(20)
    while True:
        try:
            if (
                await kline_cache_service.is_trading_session_now()
                and not kline_cache_service._syncing
            ):
                symbols = await funnel_service.get_pool_symbols(POOL_BUY)
                if symbols:
                    result = await kline_cache_service.sync_buy_pool_minutes(symbols)
                    if result.get("row_count"):
                        log.info(
                            "minute sync %s: %s bars for %d symbols",
                            result.get("trade_date"),
                            result.get("row_count"),
                            len(symbols),
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("minute sync error: %r", exc)
        await asyncio.sleep(60)


def _split_dsn_password(dsn: str) -> tuple[str, str | None]:
    """剥离 DSN 中的明文密码（URI ``user:pass@``、query ``password=`` 及 conninfo），改由 ``PGPASSWORD`` 传递。"""
    text = str(dsn or "").strip()
    if not text:
        return "", None
    parsed = urlsplit(text)
    if parsed.scheme in ("postgresql", "postgres") and parsed.netloc:
        password: str | None = None
        netloc = parsed.netloc
        if parsed.password is not None:
            password = unquote(parsed.password)
            userinfo, _, hostport = netloc.rpartition("@")
            user_part = userinfo.split(":", 1)[0]
            netloc = f"{user_part}@{hostport}" if user_part else hostport

        query = parsed.query
        if query:
            pairs = parse_qsl(query, keep_blank_values=True)
            kept: list[tuple[str, str]] = []
            for key, value in pairs:
                if key.lower() == "password":
                    password = value
                else:
                    kept.append((key, value))
            query = urlencode(kept)

        safe_dsn = urlunsplit(
            (parsed.scheme, netloc, parsed.path, query, parsed.fragment)
        )
        return safe_dsn, password

    # 兼容 libpq keyword=value 连接串
    found_password: str | None = None

    def _capture(match: re.Match[str]) -> str:
        nonlocal found_password
        quoted, bare = match.group(1), match.group(2)
        if quoted is not None:
            found_password = re.sub(r"\\(.)", r"\1", quoted)
        elif bare is not None:
            found_password = bare
        return ""

    stripped = _CONNINFO_PASSWORD_RE.sub(_capture, text)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped, found_password


def _backup_postgres(
    dsn: str | Path | None = None,
    backup_dir: str | Path | None = None,
    *,
    timeout_seconds: int = 300,
    keep: int = 7,
) -> list[str]:
    """使用 ``pg_dump -Fc`` 执行 PostgreSQL 热备，保留最近 ``keep`` 份 ``.dump`` 文件。"""
    from app.services.paths import DATA_DIR
    from app.services.time_utils import now_cn

    pg_dump_bin = shutil.which("pg_dump")
    if not pg_dump_bin:
        log.warning("pg_dump binary not found in PATH; skipping PostgreSQL backup")
        return []

    resolved_dsn = resolve_database_url(dsn)
    redacted_dsn = redact_dsn(resolved_dsn)
    safe_dsn, password = _split_dsn_password(resolved_dsn)
    if backup_dir is not None:
        target_dir = Path(backup_dir).expanduser().resolve()
    else:
        env_dir = os.getenv("ALPHA_DATA_DIR", "").strip()
        base_dir = Path(env_dir).expanduser().resolve() if env_dir else DATA_DIR
        target_dir = base_dir / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)

    timestamp = now_cn().strftime("%Y%m%d-%H%M%S")
    dump_path = target_dir / f"alpha-{timestamp}.dump"
    suffix = 1
    while dump_path.exists():
        dump_path = target_dir / f"alpha-{timestamp}_{suffix:02d}.dump"
        suffix += 1

    cmd = [
        pg_dump_bin,
        "-Fc",
        "--no-owner",
        "--no-acl",
    ]
    if os.getenv("ALPHA_PG_SCHEMA", "").strip():
        schema = resolve_schema("market")
        cmd.extend(["-n", schema])
    cmd.extend([safe_dsn, "-f", str(dump_path)])

    proc_env = os.environ.copy()
    if password is not None:
        proc_env["PGPASSWORD"] = password

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=proc_env,
            timeout=max(1, int(timeout_seconds)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        log.warning("pg_dump timed out after %ss for %s", timeout_seconds, redacted_dsn)
        try:
            dump_path.unlink(missing_ok=True)
        except OSError:
            pass
        return []
    except Exception as exc:  # noqa: BLE001 — 备份失败不崩溃主循环
        log.warning("pg_dump failed for %s: %s", redacted_dsn, exc)
        try:
            dump_path.unlink(missing_ok=True)
        except OSError:
            pass
        return []

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        if resolved_dsn:
            err_msg = err_msg.replace(resolved_dsn, redacted_dsn)
        if password:
            err_msg = err_msg.replace(password, "***")
        log.warning(
            "pg_dump exited with code %s for %s: %s",
            proc.returncode,
            redacted_dsn,
            err_msg,
        )
        try:
            dump_path.unlink(missing_ok=True)
        except OSError:
            pass
        return []

    if not dump_path.exists() or dump_path.stat().st_size == 0:
        log.warning("pg_dump produced empty file: %s", dump_path)
        try:
            dump_path.unlink(missing_ok=True)
        except OSError:
            pass
        return []

    keep_count = max(1, int(keep))
    olds = sorted(target_dir.glob("alpha-*.dump"))
    for old in olds[:-keep_count]:
        try:
            old.unlink()
        except OSError:
            pass
    return [str(dump_path)]


def _backup_all_sqlite(
    db_paths: Sequence[str | Path] | str | Path | None = None,
    *,
    dsn: str | Path | None = None,
    backup_dir: str | Path | None = None,
) -> list[str]:
    """兼容封装：转发至 PostgreSQL ``_backup_postgres`` 热备。"""
    resolved_dsn = dsn
    resolved_backup_dir = backup_dir
    if isinstance(db_paths, str) and db_paths.strip().startswith(
        ("postgresql://", "postgres://")
    ):
        resolved_dsn = resolved_dsn or db_paths
    elif isinstance(db_paths, Path):
        resolved_backup_dir = resolved_backup_dir or (db_paths.parent / "backups")
    elif isinstance(db_paths, Sequence) and not isinstance(db_paths, (str, bytes)):
        if db_paths and resolved_backup_dir is None:
            resolved_backup_dir = Path(db_paths[0]).parent / "backups"
    return _backup_postgres(dsn=resolved_dsn, backup_dir=resolved_backup_dir)
