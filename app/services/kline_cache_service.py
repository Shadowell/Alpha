from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, time
import uuid
import time as pytime
from typing import Any

import pandas as pd

from app.services.data_provider import AkshareDataProvider, to_float
from app.services.kline_store import KlineSQLiteStore
from app.services.market_data_client import EastmoneyMarketDataClient
from app.services.market_session import resolve_market_session
from app.services.time_utils import now_cn, parse_cn_datetime


_CONCURRENCY = 8
_FETCH_BATCH_SIZE = 200

# D1：当日日K收盘定型时刻——此前盘中把未完成行情写成正式 bar 且永不修复
_EOD_SETTLE_TIME = time(15, 5)
# D2：封账（写入 last_success_trade_date）所需的最低补缺比例；
#     未达标记为 partial，次日自动补缺可自愈，不再被"部分成功即封账"卡死
_FILL_SUCCESS_RATIO = 0.9
# D2：同一交易日未封账时的自动重试节流，防止调度循环高频重试打爆上游
_ATTEMPT_RETRY_COOLDOWN_SEC = 1800


class KlineCacheService:
    def __init__(
        self,
        provider: AkshareDataProvider,
        store: KlineSQLiteStore | None = None,
        market_data_client: Any | None = None,
        schedule_after: time = time(15, 20),
        window_days: int = 180,
        limit_board_service: Any | None = None,
    ) -> None:
        self.provider = provider
        self.store = store or KlineSQLiteStore()
        self.market_data_client = market_data_client or EastmoneyMarketDataClient(
            store=self.store
        )
        self.schedule_after = schedule_after
        self.window_days = max(10, min(window_days, 1095))  # 最长回溯 3 年
        # 打板数据底座（issue #22）：只在收盘后随增强数据一起同步，
        # 失败完全隔离，绝不回抛给主 K 线封账流程。
        self.limit_board_service = limit_board_service
        self._syncing = False
        self._queue: list[tuple[str, dict[str, Any]]] = []
        self._queue_task: asyncio.Task | None = None

    def enqueue_sync_trade_date(
        self,
        trade_date: str | None = None,
        force: bool = False,
        trigger_mode: str = "manual",
        window_days: int | None = None,
    ) -> dict[str, Any]:
        return self._enqueue_job(
            "full",
            {
                "trade_date": trade_date,
                "force": force,
                "trigger_mode": trigger_mode,
                "window_days": window_days,
            },
        )

    def enqueue_incremental_sync(
        self,
        trade_date: str | None = None,
        trigger_mode: str = "manual",
    ) -> dict[str, Any]:
        return self._enqueue_job(
            "incremental",
            {
                "trade_date": trade_date,
                "trigger_mode": trigger_mode,
            },
        )

    async def enqueue_incremental_range(
        self,
        start_date: str,
        end_date: str,
        trigger_mode: str = "manual",
    ) -> dict[str, Any]:
        dates = self._weekdays_between(start_date, end_date)
        if not dates:
            return {
                "success": False,
                "accepted": False,
                "message": "日期范围内没有可同步日期",
                "submitted": 0,
                "queue_size": len(self._queue),
            }
        # D5：入队前按交易日历过滤法定节假日/临时休市日，
        # 避免为节假日整轮抓取全市场、全部失败并污染任务统计。
        # 日历不可用时降级为原行为（仅排周末）。
        skipped_holidays = 0
        try:
            cal_df = await self.provider.get_trade_days(min_days=1)
            raw_days = (
                cal_df["trade_date"].tolist()
                if cal_df is not None and not cal_df.empty
                else []
            )
            trade_days = {str(v)[:10] for v in raw_days}
            if trade_days:
                filtered = [d for d in dates if d in trade_days]
                skipped_holidays = len(dates) - len(filtered)
                if not filtered:
                    return {
                        "success": False,
                        "accepted": False,
                        "message": f"范围内 {len(dates)} 个工作日均非交易日（节假日/休市）",
                        "submitted": 0,
                        "queue_size": len(self._queue),
                    }
                dates = filtered
        except Exception as exc:
            print(
                f"[kline-cache] trade calendar unavailable, fallback to weekdays only: {exc}"
            )
        for item in dates:
            self._queue.append(
                ("incremental", {"trade_date": item, "trigger_mode": trigger_mode})
            )
        queue_size = len(self._queue)
        if self._queue_task is None or self._queue_task.done():
            self._queue_task = asyncio.create_task(self._run_queue())
        return {
            "success": True,
            "accepted": True,
            "status": "queued"
            if self._syncing or queue_size > len(dates)
            else "running",
            "submitted": len(dates),
            "skipped_holidays": skipped_holidays,
            "start_date": dates[0],
            "end_date": dates[-1],
            "queue_size": queue_size,
            "message": f"已提交{len(dates)}个日期到后台同步队列",
        }

    def _enqueue_job(self, job_type: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        self._queue.append((job_type, kwargs))
        queue_size = len(self._queue)
        created = self._queue_task is None or self._queue_task.done()
        if created:
            self._queue_task = asyncio.create_task(self._run_queue())
        print(
            f"[kline-cache] enqueue {job_type} kwargs={kwargs} "
            f"queue_size={queue_size} syncing={self._syncing} "
            f"task_created={created} task={self._queue_task}"
        )
        return {
            "success": True,
            "accepted": True,
            "status": "queued" if self._syncing or queue_size > 1 else "running",
            "queue_size": queue_size,
            "message": "同步任务已提交后台执行",
        }

    async def _run_queue(self) -> None:
        print(f"[kline-cache] queue worker start size={len(self._queue)}")
        while self._queue:
            job_type, kwargs = self._queue.pop(0)
            print(f"[kline-cache] queue run {job_type} kwargs={kwargs}")
            try:
                if job_type == "incremental":
                    result = await self.incremental_sync(**kwargs)
                else:
                    result = await self.sync_trade_date(**kwargs)
                print(f"[kline-cache] queue done {job_type} result={result}")
            except Exception as exc:
                print(f"[kline-cache] queued {job_type} sync failed: {exc}")
                self._fail_stale_running_tasks(f"同步异常中断: {str(exc)[:160]}")
        print("[kline-cache] queue worker end")

    @staticmethod
    def _weekdays_between(
        start_date: str, end_date: str, max_days: int = 180
    ) -> list[str]:
        try:
            start = datetime.strptime(start_date, "%Y-%m-%d").date()
            end = datetime.strptime(end_date, "%Y-%m-%d").date()
        except ValueError:
            return []
        if start > end:
            return []
        dates: list[str] = []
        cur = start
        while cur <= end and len(dates) < max_days:
            if cur.weekday() < 5:
                dates.append(cur.isoformat())
            cur += timedelta(days=1)
        return dates

    @staticmethod
    def _normalize_trade_date(value: Any) -> str:
        """把 YYYYMMDD / YYYY-MM-DD 统一成 ISO 日期，供日期比较与落库使用。

        调用方（含 API 查询参数）可能传紧凑格式；直接与 `date().isoformat()`
        做字符串比较会把历史日期误判成"未收盘"，导致同步任务静默跳过。
        """
        text = str(value or "").strip().replace("-", "").replace("/", "")
        if len(text) >= 8 and text[:8].isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
        return ""

    @staticmethod
    def _date_settled(trade_date: str, now: datetime | None = None) -> bool:
        """D1：目标交易日的日K是否已收盘定型。

        目标日早于今天 → 历史已定型；目标日为当天时，需上海本地时间 ≥ 15:05。
        盘中/盘前 spot 与分时K均为未完成数据，落库会被 (symbol, trade_date)
        唯一键永久固化，故一律拒绝。
        """
        now = now or now_cn()
        normalized = KlineCacheService._normalize_trade_date(trade_date) or str(
            trade_date
        )
        if normalized < now.date().isoformat():
            return True
        return now.timetz().replace(tzinfo=None) >= _EOD_SETTLE_TIME

    async def run_if_due(self) -> dict[str, Any] | None:
        """检查是否到达自动同步时间，到达则执行同步并返回结果 dict，未触发返回 None。"""
        now = now_cn()
        cur_time = now.timetz().replace(tzinfo=None)
        if cur_time < self.schedule_after:
            return None

        trade_date = await self._resolve_latest_trade_date(now.date().isoformat())
        if not trade_date:
            return None

        state = self.store.get_sync_state()
        if state.get("last_success_trade_date") == trade_date:
            await self._retry_pending_enrichment(trade_date)
            return None

        # D2：当日已尝试且未封账（partial/failed）时按冷却节流，避免调度循环高频重试；
        # 手动 force 路径不经过这里，不受影响。
        if state.get("attempt_trade_date") == trade_date:
            updated_raw = str(state.get("updated_at") or "")
            try:
                last_attempt = parse_cn_datetime(updated_raw)
                elapsed = (now - last_attempt).total_seconds()
                if 0 <= elapsed < _ATTEMPT_RETRY_COOLDOWN_SEC:
                    return None
            except (ValueError, TypeError):
                pass

        # D1：未收盘定型时不发起自动同步
        if not self._date_settled(trade_date, now):
            return None

        return await self.incremental_sync(trade_date=trade_date, trigger_mode="auto")

    async def sync_trade_date(
        self,
        trade_date: str | None = None,
        force: bool = False,
        trigger_mode: str = "manual",
        window_days: int | None = None,
    ) -> dict[str, Any]:
        if self._syncing:
            return {
                "success": False,
                "message": "同步任务正在执行中",
                "trade_date": trade_date or "",
                "symbol_count": 0,
            }
        self._syncing = True
        try:
            return await self._do_sync(
                trade_date=trade_date,
                force=force,
                trigger_mode=trigger_mode,
                window_days=window_days,
            )
        finally:
            self._syncing = False

    async def _do_sync(
        self,
        trade_date: str | None = None,
        force: bool = False,
        trigger_mode: str = "manual",
        window_days: int | None = None,
    ) -> dict[str, Any]:
        t0 = pytime.time()
        target_trade_date = self._normalize_trade_date(
            trade_date
        ) or await self._resolve_latest_trade_date(now_cn().date().isoformat())
        if not target_trade_date:
            return {
                "success": False,
                "message": "无法确定交易日",
                "trade_date": "",
                "symbol_count": 0,
            }

        state = self.store.get_sync_state()
        if not force and state.get("last_success_trade_date") == target_trade_date:
            return {
                "success": True,
                "message": "当日已完成缓存",
                "trade_date": target_trade_date,
                "symbol_count": int(state.get("symbol_count", 0)),
            }

        self.store.set_sync_state(
            attempt_trade_date=target_trade_date,
            success_trade_date=state.get("last_success_trade_date"),
            status="running",
            symbol_count=0,
            total_symbols=0,
            synced_symbols=0,
            success_symbols=0,
            failed_symbols=0,
            task_id=None,
            trigger_mode=trigger_mode,
            updated_at=now_cn().isoformat(),
            message="检查数据缺失...",
        )

        symbols = await self._load_symbol_list()
        if not symbols:
            self.store.set_sync_state(
                attempt_trade_date=target_trade_date,
                success_trade_date=state.get("last_success_trade_date"),
                status="failed",
                symbol_count=0,
                total_symbols=0,
                synced_symbols=0,
                success_symbols=0,
                failed_symbols=0,
                task_id=None,
                trigger_mode=trigger_mode,
                updated_at=now_cn().isoformat(),
                message="股票列表为空",
            )
            return {
                "success": False,
                "message": "股票列表为空",
                "trade_date": target_trade_date,
                "symbol_count": 0,
            }

        effective_window = max(
            10, min(window_days if window_days is not None else self.window_days, 1095)
        )
        trade_dates_list = await self._resolve_trade_dates(
            target_trade_date, effective_window
        )
        if not trade_dates_list:
            self.store.set_sync_state(
                attempt_trade_date=target_trade_date,
                success_trade_date=state.get("last_success_trade_date"),
                status="failed",
                symbol_count=0,
                total_symbols=0,
                synced_symbols=0,
                success_symbols=0,
                failed_symbols=0,
                task_id=None,
                trigger_mode=trigger_mode,
                updated_at=now_cn().isoformat(),
                message="交易窗口计算失败",
            )
            return {
                "success": False,
                "message": "交易窗口计算失败",
                "trade_date": target_trade_date,
                "symbol_count": 0,
            }

        # P3：全市场×窗口的既有对查询可能返回数十万行，放线程避免阻塞事件循环
        existing_pairs = await asyncio.to_thread(
            self.store.get_existing_pairs, trade_dates_list
        )
        # D1：未收盘定型的日期不参与本轮落库，留给盘后自动同步
        unsettled_dates = {td for td in trade_dates_list if not self._date_settled(td)}
        missing_by_date: dict[str, list[str]] = {}
        for td in trade_dates_list:
            if td in unsettled_dates:
                continue
            missing_symbols = [s for s in symbols if (s, td) not in existing_pairs]
            if missing_symbols:
                missing_by_date[td] = missing_symbols

        unsettled_skipped = len(unsettled_dates)

        total_missing = sum(len(v) for v in missing_by_date.values())
        if total_missing == 0:
            self.store.set_sync_state(
                attempt_trade_date=target_trade_date,
                success_trade_date=target_trade_date,
                status="success",
                symbol_count=len(symbols),
                total_symbols=len(symbols),
                synced_symbols=0,
                success_symbols=0,
                failed_symbols=0,
                task_id=None,
                trigger_mode=trigger_mode,
                updated_at=now_cn().isoformat(),
                message="数据完整，无需同步",
            )
            return {
                "success": True,
                "message": "数据完整，无需同步",
                "trade_date": target_trade_date,
                "symbol_count": len(symbols),
                "total_symbols": len(symbols),
                "synced_symbols": 0,
                "success_symbols": 0,
                "failed_symbols": 0,
                "missing_filled": 0,
                "elapsed_sec": round(pytime.time() - t0, 1),
            }

        unique_missing_symbols = sorted(
            {s for syms in missing_by_date.values() for s in syms}
        )
        start_date = min(missing_by_date.keys()).replace("-", "")
        end_date = max(missing_by_date.keys()).replace("-", "")

        task_id = uuid.uuid4().hex
        started_at = now_cn().isoformat()
        total = len(unique_missing_symbols)
        self.store.set_sync_state(
            attempt_trade_date=target_trade_date,
            success_trade_date=state.get("last_success_trade_date"),
            status="running",
            symbol_count=0,
            total_symbols=total,
            synced_symbols=0,
            success_symbols=0,
            failed_symbols=0,
            task_id=task_id,
            trigger_mode=trigger_mode,
            updated_at=now_cn().isoformat(),
            message=f"补缺 {total_missing} 条({len(missing_by_date)}天×{total}股)",
        )
        self.store.start_sync_task(
            task_id=task_id,
            trigger_mode=trigger_mode,
            trade_date=target_trade_date,
            total_symbols=total,
            started_at=started_at,
        )
        result = await self._concurrent_fetch(
            symbols=unique_missing_symbols,
            start_date=start_date,
            end_date=end_date,
            task_id=task_id,
            target_trade_date=target_trade_date,
            state=state,
            trigger_mode=trigger_mode,
            total=total,
            label="补缺同步",
            force_remote=True,
        )
        completed, success_count, failed_count = result

        filled = await self._count_filled(existing_pairs, missing_by_date)
        unfillable = total_missing - filled
        # D2：按补缺比例封账——completed>0 就封账会让大面积失败被永久固化，
        # 自动补缺从此失效。未达 90% 记 partial，不写 last_success_trade_date。
        final_status, sealed = self._seal_decision(completed, total)
        if sealed:
            final_status = "success"
            parts = [f"补缺同步完成(补入{filled}/{total_missing}条)"]
            if unfillable > 0 and filled == 0:
                parts = [f"补缺同步完成({total_missing}条缺失均为停牌/未上市)"]
            elif unfillable > 0:
                parts.append(f" {unfillable}条停牌/未上市无数据")
            if unsettled_skipped:
                parts.append(f"；跳过未收盘 {unsettled_skipped} 天")
            final_msg = "".join(parts)
        elif completed > 0:
            final_status = "partial"
            final_msg = f"补缺部分成功(补入{filled}/{total_missing}条，未达{int(_FILL_SUCCESS_RATIO * 100)}%封账线)，将自动重试"
        else:
            final_status = "failed"
            final_msg = "补缺同步失败"
        self.store.finish_sync_task(
            task_id=task_id,
            status=final_status,
            finished_at=now_cn().isoformat(),
            message=final_msg,
        )
        # D1×D2 交互修正：目标日本身未收盘定型时（本轮被 skipped），
        # 即使比例达标也不能封账到 target——否则当晚 run_if_due 会误判
        # "今日已完成"而跳过盘后同步，当天K线永久缺失。
        seal_target = sealed and target_trade_date not in unsettled_dates
        self.store.set_sync_state(
            attempt_trade_date=target_trade_date,
            success_trade_date=target_trade_date
            if seal_target
            else state.get("last_success_trade_date"),
            status=final_status,
            symbol_count=completed,
            total_symbols=total,
            synced_symbols=success_count + failed_count,
            success_symbols=success_count,
            failed_symbols=failed_count,
            task_id=task_id,
            trigger_mode=trigger_mode,
            updated_at=now_cn().isoformat(),
            message=final_msg,
        )
        if sealed:
            self._spawn_auto_recheck()
            await self._run_enrichment_safely(target_trade_date, trigger_mode)
        return {
            "success": completed > 0,
            "sealed": sealed,
            "message": final_msg,
            "trade_date": target_trade_date,
            "symbol_count": completed,
            "task_id": task_id,
            "total_symbols": total,
            "synced_symbols": success_count + failed_count,
            "success_symbols": success_count,
            "failed_symbols": failed_count,
            "missing_total": total_missing,
            "missing_filled": filled,
            "missing_unfillable": unfillable,
            "elapsed_sec": round(pytime.time() - t0, 1),
        }

    async def incremental_sync(
        self,
        trade_date: str | None = None,
        trigger_mode: str = "manual",
    ) -> dict[str, Any]:
        """增量同步：只同步指定交易日（默认当天）的 K 线数据。"""
        if self._syncing:
            return {
                "success": False,
                "message": "同步任务正在执行中",
                "trade_date": trade_date or "",
                "symbol_count": 0,
            }
        self._syncing = True
        try:
            return await self._do_incremental_sync(
                trade_date=trade_date, trigger_mode=trigger_mode
            )
        finally:
            self._syncing = False

    _auto_check_task: asyncio.Task | None = None

    def _spawn_auto_recheck(self) -> None:
        """sealed 同步完成后自动重检数据完整性（30 天窗口）。

        此前只有每日自动同步路径会重检，手动/初始化同步后报告停留在同步前，
        数据中心会拿旧报告显示"严重缺失"误报。任务引用挂在实例上防止被 GC。
        """
        if self._auto_check_task is not None and not self._auto_check_task.done():
            return

        async def _run() -> None:
            await asyncio.sleep(2)  # 让同步状态先落库
            try:
                report = await self.check_data_integrity(days=30)
                print(
                    f"[kline-cache] auto integrity check: coverage={report.get('coverage_pct')}% "
                    f"missing={report.get('total_missing')}"
                )
            except Exception as exc:
                print(f"[kline-cache] auto integrity check failed: {exc}")

        self._auto_check_task = asyncio.create_task(_run())

    @staticmethod
    def _seal_decision(completed: int, total: int) -> tuple[str, bool]:
        """D2：按补缺比例决定任务终态与是否封账。

        返回 (status, sealed)。completed>0 但未达线记 partial——旧逻辑
        completed>0 即 success 并写 last_success_trade_date，导致大面积
        失败被永久固化、自动补缺从此失效。
        """
        sealed = total > 0 and (completed / total) >= _FILL_SUCCESS_RATIO
        if sealed:
            return "success", True
        if completed > 0:
            return "partial", False
        return "failed", False

    async def _do_incremental_sync(
        self,
        trade_date: str | None = None,
        trigger_mode: str = "manual",
    ) -> dict[str, Any]:
        target_trade_date = self._normalize_trade_date(
            trade_date
        ) or await self._resolve_latest_trade_date(now_cn().date().isoformat())
        if not target_trade_date:
            return {
                "success": False,
                "message": "无法确定交易日",
                "trade_date": "",
                "symbol_count": 0,
            }

        # D1：目标日未收盘定型（盘中/盘前）时拒绝增量落库——
        # spot 最新价、当日分时K都是未完成数据，写进 (symbol, trade_date)
        # 唯一键后会被后续"已存在即跳过"逻辑永久固化。
        if not self._date_settled(target_trade_date):
            return {
                "success": False,
                "skipped_intraday": True,
                "message": f"{target_trade_date} 尚未收盘定型(需≥15:05)，盘中不写当日K线，盘后自动同步",
                "trade_date": target_trade_date,
                "symbol_count": 0,
            }

        state = self.store.get_sync_state()
        self.store.set_sync_state(
            attempt_trade_date=target_trade_date,
            success_trade_date=state.get("last_success_trade_date"),
            status="running",
            symbol_count=0,
            total_symbols=0,
            synced_symbols=0,
            success_symbols=0,
            failed_symbols=0,
            task_id=None,
            trigger_mode=trigger_mode,
            updated_at=now_cn().isoformat(),
            message=f"增量同步 {target_trade_date} 检查缺失中...",
        )

        symbols = await self._load_symbol_list()
        if not symbols:
            self.store.set_sync_state(
                attempt_trade_date=target_trade_date,
                success_trade_date=state.get("last_success_trade_date"),
                status="failed",
                symbol_count=0,
                total_symbols=0,
                synced_symbols=0,
                success_symbols=0,
                failed_symbols=0,
                task_id=None,
                trigger_mode=trigger_mode,
                updated_at=now_cn().isoformat(),
                message="股票列表为空",
            )
            return {
                "success": False,
                "message": "股票列表为空",
                "trade_date": target_trade_date,
                "symbol_count": 0,
            }

        # P3：全市场 symbol×日期对查询放线程执行
        existing_pairs = await asyncio.to_thread(
            self.store.get_existing_pairs, [target_trade_date]
        )
        missing_symbols = [
            s for s in symbols if (s, target_trade_date) not in existing_pairs
        ]

        if not missing_symbols:
            self.store.set_sync_state(
                attempt_trade_date=target_trade_date,
                success_trade_date=target_trade_date,
                status="success",
                symbol_count=len(symbols),
                total_symbols=len(symbols),
                synced_symbols=0,
                success_symbols=0,
                failed_symbols=0,
                task_id=None,
                trigger_mode=trigger_mode,
                updated_at=now_cn().isoformat(),
                message=f"增量同步 {target_trade_date} 数据完整，无需同步",
            )
            return {
                "success": True,
                "message": f"{target_trade_date} 数据已完整({len(symbols)}只)，无需同步",
                "trade_date": target_trade_date,
                "symbol_count": len(symbols),
                "total_symbols": len(symbols),
                "synced_symbols": 0,
                "missing_filled": 0,
                "mode": "incremental",
            }

        td_fmt = target_trade_date.replace("-", "")
        task_id = uuid.uuid4().hex
        started_at = now_cn().isoformat()
        total = len(missing_symbols)
        self.store.set_sync_state(
            attempt_trade_date=target_trade_date,
            success_trade_date=state.get("last_success_trade_date"),
            status="running",
            symbol_count=0,
            total_symbols=total,
            synced_symbols=0,
            success_symbols=0,
            failed_symbols=0,
            task_id=task_id,
            trigger_mode=trigger_mode,
            updated_at=now_cn().isoformat(),
            message=f"增量补缺 {target_trade_date} 缺失{total}只(共{len(symbols)}只)",
        )
        self.store.start_sync_task(
            task_id=task_id,
            trigger_mode=trigger_mode,
            trade_date=target_trade_date,
            total_symbols=total,
            started_at=started_at,
        )
        completed = 0
        success_count = 0
        failed_count = 0
        fallback_symbols = missing_symbols

        latest_trade_date = await self._resolve_latest_trade_date(
            now_cn().date().isoformat()
        )
        if target_trade_date == latest_trade_date:
            batch_result = await self._batch_fill_from_spot(
                symbols=missing_symbols,
                trade_date=target_trade_date,
                task_id=task_id,
                target_trade_date=target_trade_date,
                state=state,
                trigger_mode=trigger_mode,
                total=total,
            )
            completed += batch_result["completed"]
            success_count += batch_result["success_count"]
            fallback_symbols = batch_result["remaining_symbols"]

        if fallback_symbols and hasattr(
            self.market_data_client, "fetch_daily_by_trade_date"
        ):
            batch_result = await self._batch_fill_from_market_daily(
                symbols=fallback_symbols,
                trade_date=target_trade_date,
                task_id=task_id,
                target_trade_date=target_trade_date,
                state=state,
                trigger_mode=trigger_mode,
                total=total,
                initial_completed=completed,
                initial_success_count=success_count,
            )
            completed = batch_result["completed"]
            success_count = batch_result["success_count"]
            fallback_symbols = batch_result["remaining_symbols"]

        if fallback_symbols:
            result = await self._concurrent_fetch(
                symbols=fallback_symbols,
                start_date=td_fmt,
                end_date=td_fmt,
                task_id=task_id,
                target_trade_date=target_trade_date,
                state=state,
                trigger_mode=trigger_mode,
                total=total,
                label="增量补缺",
                force_remote=True,
                initial_completed=completed,
                initial_success_count=success_count,
                initial_failed_count=failed_count,
            )
            completed, success_count, failed_count = result

        # D2：比例封账（同全量同步路径，见 _seal_decision）
        final_status, sealed = self._seal_decision(completed, total)
        if sealed:
            final_msg = (
                f"增量补缺完成 {target_trade_date} 补缺{completed}只(原缺失{total}只)"
            )
        elif final_status == "partial":
            final_msg = f"增量补缺部分成功 {target_trade_date} 补缺{completed}/{total}只(未达{int(_FILL_SUCCESS_RATIO * 100)}%封账线)，将自动重试"
        else:
            final_msg = f"增量同步失败 {target_trade_date}"
        self.store.finish_sync_task(
            task_id=task_id,
            status=final_status,
            finished_at=now_cn().isoformat(),
            message=final_msg,
        )
        self.store.set_sync_state(
            attempt_trade_date=target_trade_date,
            success_trade_date=target_trade_date
            if sealed
            else state.get("last_success_trade_date"),
            status=final_status,
            symbol_count=completed,
            total_symbols=total,
            synced_symbols=success_count + failed_count,
            success_symbols=success_count,
            failed_symbols=failed_count,
            task_id=task_id,
            trigger_mode=trigger_mode,
            updated_at=now_cn().isoformat(),
            message=final_msg,
        )
        if sealed:
            self._spawn_auto_recheck()
            await self._run_enrichment_safely(target_trade_date, trigger_mode)
        return {
            "success": completed > 0,
            "sealed": sealed,
            "message": final_msg,
            "trade_date": target_trade_date,
            "symbol_count": completed,
            "task_id": task_id,
            "total_symbols": total,
            "synced_symbols": success_count + failed_count,
            "missing_filled": completed,
            "mode": "incremental",
        }

    # ── Tushare 增强数据（日频/资金流/指数/分钟线）────────────

    @staticmethod
    def _is_trading_session(now: datetime | None = None) -> bool:
        cur = now or now_cn()
        if cur.weekday() >= 5:
            return False
        current = cur.timetz().replace(tzinfo=None)
        return (time(9, 30) <= current <= time(11, 30)) or (
            time(13, 0) <= current <= time(15, 0)
        )

    async def is_trading_session_now(self, now: datetime | None = None) -> bool:
        """基于交易日历判定当前是否处于开盘时段（识别法定节假日，失败回退本地时段判断）。"""
        cur = now or now_cn()
        try:
            session = await resolve_market_session(self.provider, now=cur)
            return session.get("market_session") == "open"
        except Exception:
            return self._is_trading_session(cur)

    async def _run_enrichment_safely(self, trade_date: str, trigger_mode: str) -> None:
        try:
            await self.sync_enrichment(trade_date, trigger_mode=trigger_mode)
        except Exception as exc:
            print(f"[kline-cache] enrichment failed: {exc!r}")
        await self._run_limit_board_safely(trade_date, trigger_mode)

    async def _run_limit_board_safely(self, trade_date: str, trigger_mode: str) -> None:
        """打板数据底座同步（issue #22）+ 情绪周期落库；异常一律吞掉，主 K 线语义不变。"""
        service = self.limit_board_service
        if service is None:
            return
        try:
            await service.sync_trade_date(trade_date, trigger_mode=trigger_mode)
        except Exception as exc:
            print(f"[kline-cache] limit board sync failed: {type(exc).__name__}")
            return
        try:
            from app.services.market_enrichment_service import (
                compute_and_persist_sentiment_for_date,
            )

            target_date = self._normalize_trade_date(trade_date) or trade_date
            dsn = getattr(self.store, "dsn", None)
            await asyncio.to_thread(
                compute_and_persist_sentiment_for_date, dsn, target_date
            )
        except Exception as exc:
            print(f"[kline-cache] sentiment compute failed: {type(exc).__name__}")

    async def _retry_pending_enrichment(self, trade_date: str) -> None:
        if not getattr(self.market_data_client, "is_ready", False):
            return
        try:
            overview = await asyncio.to_thread(self.store.get_enrichment_overview)
        except Exception as exc:
            print(f"[kline-cache] enrichment overview failed: {exc!r}")
            return
        pending = [
            item["dataset"]
            for item in overview
            if item["dataset"] != "minute"
            and not self._dataset_satisfied(item, trade_date)
        ]
        if pending:
            await self._run_enrichment_safely(trade_date, "auto")

    @staticmethod
    def _dataset_satisfied(item: dict[str, Any], trade_date: str) -> bool:
        """数据集是否已给出结论。

        打板数据集（issue #22）在无权限时会记录 ``skipped`` / ``degraded`` /
        ``not_configured`` 这类终态 —— 已经按降级路径处理完毕，
        不该每轮调度都再打一次必然失败的接口。
        """
        from app.services.limit_board_service import (
            DATASET_ORDER as _LIMIT_DATASETS,
            TERMINAL_STATUSES as _TERMINAL,
        )

        status = str(item.get("status") or "")
        date_ok = item.get("trade_date") == trade_date
        if item.get("dataset") in _LIMIT_DATASETS:
            return date_ok and status in _TERMINAL
        return date_ok and status == "success"

    async def _run_enrichment_dataset(
        self,
        dataset: str,
        fetch: Any,
        store_method: Any,
        trade_date: str,
        updated_at: str,
    ) -> dict[str, Any]:
        try:
            frame = await fetch()
            if frame is None or frame.empty:
                raise RuntimeError("tushare_empty_response")
            rows = await asyncio.to_thread(
                store_method, frame.to_dict("records"), updated_at
            )
            status = "success"
            message = "ok"
        except Exception as exc:
            rows = 0
            status = "failed"
            message = f"{type(exc).__name__}: {exc}"[:300]
        self.store.set_enrichment_state(
            dataset,
            trade_date=trade_date,
            status=status,
            row_count=rows,
            message=message,
            updated_at=updated_at,
        )
        return {
            "dataset": dataset,
            "status": status,
            "rows": rows,
            "message": message,
        }

    async def sync_enrichment(
        self,
        trade_date: str | None = None,
        trigger_mode: str = "manual",
    ) -> dict[str, Any]:
        target = self._normalize_trade_date(
            trade_date
        ) or await self._resolve_latest_trade_date(now_cn().date().isoformat())
        if not target:
            return {"success": False, "message": "无法确定交易日", "trade_date": ""}
        if not self._date_settled(target):
            return {
                "success": False,
                "skipped_intraday": True,
                "message": f"{target} 尚未收盘定型，暂不写入增强数据",
                "trade_date": target,
            }
        if not getattr(self.market_data_client, "is_ready", False):
            return {
                "success": False,
                "message": "Tushare 未配置，跳过增强数据同步",
                "trade_date": target,
            }

        updated_at = now_cn().isoformat()
        results: list[dict[str, Any]] = []

        extra_rows = 0
        extra_errors: list[str] = []
        for dataset, method_name in (
            ("daily_basic", "fetch_daily_basic_by_trade_date"),
            ("price_limits", "fetch_price_limits_by_trade_date"),
            ("adj_factor", "fetch_adj_factors_by_trade_date"),
        ):
            try:
                method = getattr(self.market_data_client, method_name, None)
                if method is None:
                    raise RuntimeError("unsupported")
                frame = await method(target)
                if frame is None or frame.empty:
                    raise RuntimeError("tushare_empty_response")
                extra_rows += await asyncio.to_thread(
                    self.store.upsert_daily_extras, frame.to_dict("records"), updated_at
                )
            except Exception as exc:
                extra_errors.append(f"{dataset}:{type(exc).__name__}")
        extra_status = (
            "success" if not extra_errors else ("partial" if extra_rows else "failed")
        )
        extra_message = "ok" if not extra_errors else ",".join(extra_errors)
        self.store.set_enrichment_state(
            "daily_extras",
            trade_date=target,
            status=extra_status,
            row_count=extra_rows,
            message=extra_message,
            updated_at=updated_at,
        )
        results.append(
            {
                "dataset": "daily_extras",
                "status": extra_status,
                "rows": extra_rows,
                "message": extra_message,
            }
        )

        results.append(
            await self._run_enrichment_dataset(
                "moneyflow",
                lambda: self.market_data_client.fetch_moneyflow_by_trade_date(target),
                self.store.upsert_moneyflow,
                target,
                updated_at,
            )
        )
        results.append(
            await self._run_enrichment_dataset(
                "hsgt",
                lambda: self.market_data_client.fetch_moneyflow_hsgt(target, target),
                self.store.upsert_market_capital_flow,
                target,
                updated_at,
            )
        )
        results.append(
            await self._run_enrichment_dataset(
                "index_daily",
                lambda: self.market_data_client.fetch_index_daily(target),
                self.store.upsert_index_daily,
                target,
                updated_at,
            )
        )

        success = all(item["status"] == "success" for item in results)
        return {
            "success": success,
            "trade_date": target,
            "trigger_mode": trigger_mode,
            "datasets": results,
        }

    async def sync_buy_pool_minutes(
        self,
        symbols: list[str],
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        now = now_cn()
        trade_date = now.date().isoformat()
        unique = sorted(
            {str(symbol).strip() for symbol in symbols if str(symbol).strip()}
        )
        if not unique:
            return {
                "success": False,
                "message": "买入池为空",
                "trade_date": trade_date,
                "row_count": 0,
            }
        if not force and not self._is_trading_session(now):
            return {
                "success": False,
                "skipped_off_hours": True,
                "message": "非交易时段，跳过分钟线同步",
                "trade_date": trade_date,
                "row_count": 0,
            }
        if not getattr(self.market_data_client, "is_ready", False):
            return {
                "success": False,
                "message": "Tushare 未配置，跳过分钟线同步",
                "trade_date": trade_date,
                "row_count": 0,
            }

        updated_at = now.isoformat()
        semaphore = asyncio.Semaphore(2)
        errors: list[str] = []

        async def fetch_one(symbol: str) -> int:
            async with semaphore:
                try:
                    frame = await self.market_data_client.fetch_rt_min(symbol)
                    rows: list[dict[str, Any]] = []
                    if frame is not None and not frame.empty:
                        rows = frame.to_dict("records")
                    else:
                        quote = await self.market_data_client.fetch_realtime_quote(
                            symbol
                        )
                        if quote and quote.get("bar_time") and quote.get("price"):
                            rows = [
                                {
                                    "symbol": quote["symbol"],
                                    "bar_time": quote["bar_time"],
                                    "trade_date": quote["bar_time"][:10],
                                    "open": quote["price"],
                                    "high": quote["price"],
                                    "low": quote["price"],
                                    "close": quote["price"],
                                    "volume": 0.0,
                                    "amount": 0.0,
                                    "source": quote["source"],
                                }
                            ]
                    if not rows:
                        errors.append(f"{symbol}:empty")
                        return 0
                    return await asyncio.to_thread(
                        self.store.upsert_minute_bars, rows, updated_at
                    )
                except Exception as exc:
                    errors.append(f"{symbol}:{type(exc).__name__}")
                    return 0

        written = sum(await asyncio.gather(*(fetch_one(symbol) for symbol in unique)))
        if written and not errors:
            status = "success"
        elif written:
            status = "partial"
        else:
            status = "failed"
        message = "ok" if not errors else ",".join(errors)[:300]
        self.store.set_enrichment_state(
            "minute",
            trade_date=trade_date,
            status=status,
            row_count=written,
            message=message,
            updated_at=updated_at,
        )
        return {
            "success": written > 0,
            "trade_date": trade_date,
            "symbols": unique,
            "row_count": written,
            "errors": errors,
            "status": status,
        }

    async def _batch_fill_from_market_daily(
        self,
        *,
        symbols: list[str],
        trade_date: str,
        task_id: str,
        target_trade_date: str,
        state: dict,
        trigger_mode: str,
        total: int,
        initial_completed: int,
        initial_success_count: int,
    ) -> dict[str, Any]:
        t0 = pytime.time()
        wanted = set(symbols)
        try:
            snapshot = await self.market_data_client.fetch_daily_by_trade_date(
                trade_date
            )
        except Exception as exc:
            print(f"[kline-cache] market daily batch failed: {exc!r}")
            return {
                "completed": initial_completed,
                "success_count": initial_success_count,
                "remaining_symbols": symbols,
            }
        if snapshot is None or snapshot.empty or "代码" not in snapshot.columns:
            return {
                "completed": initial_completed,
                "success_count": initial_success_count,
                "remaining_symbols": symbols,
            }

        source = str(snapshot.attrs.get("data_source") or "tushare")
        fallback_reason = str(snapshot.attrs.get("fallback_reason") or "")
        rows: list[tuple[str, dict[str, Any]]] = []
        valid_symbols: set[str] = set()
        for _, item in snapshot.iterrows():
            symbol = str(item.get("代码") or "").strip()
            if symbol not in wanted:
                continue
            normalized = self._normalize_hist(pd.DataFrame([item]))
            if (
                not normalized
                or normalized[0]["close"] <= 0
                or normalized[0]["open"] <= 0
                or normalized[0]["high"] <= 0
            ):
                continue
            normalized[0]["source"] = source
            normalized[0]["fallback_reason"] = fallback_reason
            rows.append((symbol, normalized[0]))
            valid_symbols.add(symbol)

        if not rows:
            return {
                "completed": initial_completed,
                "success_count": initial_success_count,
                "remaining_symbols": symbols,
            }

        now_iso = now_cn().isoformat()
        elapsed_ms = int((pytime.time() - t0) * 1000)
        completed = initial_completed + len(valid_symbols)
        success_count = initial_success_count + len(valid_symbols)
        await asyncio.to_thread(
            self.store.record_sync_batch,
            kline_items=rows,
            detail_rows=[
                {
                    "task_id": task_id,
                    "symbol": symbol,
                    "status": "success",
                    "elapsed_ms": elapsed_ms,
                    "error_message": "",
                    "data_source": source,
                    "fallback_reason": fallback_reason,
                    "created_at": now_iso,
                }
                for symbol in sorted(valid_symbols)
            ],
            updated_at=now_iso,
            task_id=task_id,
            synced_symbols=success_count,
            success_symbols=success_count,
            failed_symbols=0,
            attempt_trade_date=target_trade_date,
            success_trade_date=state.get("last_success_trade_date"),
            status="running",
            symbol_count=completed,
            total_symbols=total,
            trigger_mode=trigger_mode,
            message=f"Tushare 日线批量补缺 {completed}/{total}",
        )
        remaining = [s for s in symbols if s not in valid_symbols]
        return {
            "completed": completed,
            "success_count": success_count,
            "remaining_symbols": remaining,
        }

    async def _batch_fill_from_spot(
        self,
        *,
        symbols: list[str],
        trade_date: str,
        task_id: str,
        target_trade_date: str,
        state: dict,
        trigger_mode: str,
        total: int,
    ) -> dict[str, Any]:
        t0 = pytime.time()
        wanted = set(symbols)
        try:
            snapshot = await self.market_data_client.fetch_spot()
        except Exception as exc:
            print(f"[kline-cache] batch spot fetch failed: {exc!r}")
            return {"completed": 0, "success_count": 0, "remaining_symbols": symbols}
        if snapshot is None or snapshot.empty or "代码" not in snapshot.columns:
            return {"completed": 0, "success_count": 0, "remaining_symbols": symbols}

        source = str(snapshot.attrs.get("data_source") or "eastmoney")
        fallback_reason = str(snapshot.attrs.get("fallback_reason") or "")
        rows: list[tuple[str, dict[str, Any]]] = []
        valid_symbols: set[str] = set()
        for _, item in snapshot.iterrows():
            symbol = str(item.get("代码") or "").strip()
            if symbol not in wanted:
                continue
            close = to_float(item.get("最新价"))
            if close <= 0:
                continue
            open_price = to_float(item.get("今开")) or close
            high = to_float(item.get("最高")) or max(open_price, close)
            low = to_float(item.get("最低")) or min(open_price, close)
            rows.append(
                (
                    symbol,
                    {
                        "trade_date": trade_date,
                        "open": open_price,
                        "high": high,
                        "low": low,
                        "close": close,
                        "volume": to_float(item.get("成交量")),
                        "amount": to_float(item.get("成交额")),
                        "source": source,
                        "fallback_reason": fallback_reason,
                    },
                )
            )
            valid_symbols.add(symbol)

        if not rows:
            print("[kline-cache] batch spot returned no usable kline rows")
            return {"completed": 0, "success_count": 0, "remaining_symbols": symbols}

        now_iso = now_cn().isoformat()
        elapsed_ms = int((pytime.time() - t0) * 1000)
        completed = len(valid_symbols)
        await asyncio.to_thread(
            self.store.record_sync_batch,
            kline_items=rows,
            detail_rows=[
                {
                    "task_id": task_id,
                    "symbol": symbol,
                    "status": "success",
                    "elapsed_ms": elapsed_ms,
                    "error_message": "",
                    "data_source": source,
                    "fallback_reason": fallback_reason,
                    "created_at": now_iso,
                }
                for symbol in sorted(valid_symbols)
            ],
            updated_at=now_iso,
            task_id=task_id,
            synced_symbols=completed,
            success_symbols=completed,
            failed_symbols=0,
            attempt_trade_date=target_trade_date,
            success_trade_date=state.get("last_success_trade_date"),
            status="running",
            symbol_count=completed,
            total_symbols=total,
            trigger_mode=trigger_mode,
            message=f"批量行情补缺 {completed}/{total}",
        )
        remaining = [s for s in symbols if s not in valid_symbols]
        print(
            f"[kline-cache] batch spot filled {completed}/{total}, fallback={len(remaining)}"
        )
        return {
            "completed": completed,
            "success_count": completed,
            "remaining_symbols": remaining,
        }

    async def _concurrent_fetch(
        self,
        symbols: list[str],
        start_date: str,
        end_date: str,
        task_id: str,
        target_trade_date: str,
        state: dict,
        trigger_mode: str,
        total: int,
        label: str = "同步",
        force_remote: bool = False,
        initial_completed: int = 0,
        initial_success_count: int = 0,
        initial_failed_count: int = 0,
    ) -> tuple[int, int, int]:
        sem = asyncio.Semaphore(_CONCURRENCY)
        completed = initial_completed
        success_count = initial_success_count
        failed_count = initial_failed_count

        async def _fetch_one(symbol: str) -> dict[str, Any]:
            error_message = ""
            async with sem:
                t0 = pytime.time()
                try:
                    hist = await self.market_data_client.fetch_hist(
                        symbol, start_date, end_date, adjust="qfq"
                    )
                except Exception as exc:
                    hist = pd.DataFrame()
                    error_message = str(exc)[:200]
                rows = self._normalize_hist(hist)
                source = str(hist.attrs.get("data_source") or "unknown")
                fallback_reason = str(hist.attrs.get("fallback_reason") or "")
                elapsed = int((pytime.time() - t0) * 1000)

            return {
                "symbol": symbol,
                "rows": rows,
                "elapsed_ms": elapsed,
                "error_message": error_message,
                "data_source": source,
                "fallback_reason": fallback_reason,
            }

        for i in range(0, len(symbols), _FETCH_BATCH_SIZE):
            batch = symbols[i : i + _FETCH_BATCH_SIZE]
            results = await asyncio.gather(*[_fetch_one(s) for s in batch])
            now_iso = now_cn().isoformat()
            kline_items: list[tuple[str, dict[str, Any]]] = []
            detail_rows: list[dict[str, Any]] = []
            for item in results:
                symbol = str(item["symbol"])
                rows = item["rows"]
                if rows:
                    completed += 1
                    success_count += 1
                    kline_items.extend((symbol, row) for row in rows)
                    status = "success"
                    error_message = ""
                else:
                    failed_count += 1
                    status = "failed"
                    error_message = item["error_message"] or "数据为空"
                detail_rows.append(
                    {
                        "task_id": task_id,
                        "symbol": symbol,
                        "status": status,
                        "elapsed_ms": int(item["elapsed_ms"] or 0),
                        "error_message": error_message,
                        "data_source": item["data_source"],
                        "fallback_reason": item["fallback_reason"],
                        "created_at": now_iso,
                    }
                )

            synced = success_count + failed_count
            await asyncio.to_thread(
                self.store.record_sync_batch,
                kline_items=kline_items,
                detail_rows=detail_rows,
                updated_at=now_iso,
                task_id=task_id,
                synced_symbols=synced,
                success_symbols=success_count,
                failed_symbols=failed_count,
                attempt_trade_date=target_trade_date,
                success_trade_date=state.get("last_success_trade_date"),
                status="running",
                symbol_count=completed,
                total_symbols=total,
                trigger_mode=trigger_mode,
                message=f"{label} {synced}/{total}",
            )

        return completed, success_count, failed_count

    def get_kline(self, symbol: str, days: int = 30) -> list[dict[str, Any]]:
        clean_symbol = str(symbol).strip()
        return self.store.get_kline(clean_symbol, days)

    def get_sync_state(self) -> dict[str, Any]:
        state = self.store.get_sync_state()
        if state.get("status") == "running" and not self._has_active_work():
            self.store.fail_running_sync_tasks(
                finished_at=now_cn().isoformat(),
                message="上次同步中断，请重新提交同步任务",
            )
            self.store.set_sync_state(
                attempt_trade_date=state.get("last_attempt_trade_date") or "",
                success_trade_date=state.get("last_success_trade_date"),
                status="failed",
                symbol_count=int(state.get("symbol_count") or 0),
                total_symbols=int(state.get("total_symbols") or 0),
                synced_symbols=int(state.get("synced_symbols") or 0),
                success_symbols=int(state.get("success_symbols") or 0),
                failed_symbols=int(state.get("failed_symbols") or 0),
                task_id=state.get("task_id"),
                trigger_mode=state.get("trigger_mode") or "manual",
                updated_at=now_cn().isoformat(),
                message="上次同步中断，请重新提交同步任务",
            )
            state = self.store.get_sync_state()
        return state

    def _has_active_work(self) -> bool:
        return self._syncing or (
            self._queue_task is not None and not self._queue_task.done()
        )

    def _fail_stale_running_tasks(self, message: str) -> None:
        state = self.store.get_sync_state()
        if state.get("status") != "running":
            return
        now_iso = now_cn().isoformat()
        self.store.fail_running_sync_tasks(finished_at=now_iso, message=message)
        self.store.set_sync_state(
            attempt_trade_date=state.get("last_attempt_trade_date") or "",
            success_trade_date=state.get("last_success_trade_date"),
            status="failed",
            symbol_count=int(state.get("symbol_count") or 0),
            total_symbols=int(state.get("total_symbols") or 0),
            synced_symbols=int(state.get("synced_symbols") or 0),
            success_symbols=int(state.get("success_symbols") or 0),
            failed_symbols=int(state.get("failed_symbols") or 0),
            task_id=state.get("task_id"),
            trigger_mode=state.get("trigger_mode") or "manual",
            updated_at=now_iso,
            message=message,
        )

    def get_sync_progress(self) -> dict[str, Any]:
        return self.store.get_sync_state()

    def list_sync_logs(self, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return self.store.list_sync_tasks(page=page, page_size=page_size)

    def get_sync_log_detail(self, task_id: str) -> dict[str, Any] | None:
        return self.store.get_sync_task_detail(task_id)

    # ── 数据完整性检查 ─────────────────────────────────────

    async def check_data_integrity(self, days: int = 30) -> dict[str, Any]:
        """交叉比对交易日历×股票列表与实际DB记录，生成完整性报告。"""
        check_time = now_cn().isoformat()

        base_date = await self._resolve_latest_trade_date(now_cn().date().isoformat())
        if not base_date:
            return {
                "check_time": check_time,
                "status": "error",
                "message": "无法确定交易日",
            }

        trade_dates_list = await self._resolve_trade_dates(base_date, days)
        if not trade_dates_list:
            return {
                "check_time": check_time,
                "status": "error",
                "message": "交易日历为空",
            }

        symbols = await self._load_symbol_list()
        if not symbols:
            return {
                "check_time": check_time,
                "status": "error",
                "message": "股票列表为空",
            }

        symbol_set = set(symbols)
        total_expected = len(trade_dates_list) * len(symbols)
        existing_pairs = await asyncio.to_thread(
            self.store.get_existing_pairs, trade_dates_list
        )
        total_actual = len(existing_pairs)
        total_missing = total_expected - total_actual

        missing_by_date: list[dict[str, Any]] = []
        symbol_miss_count: dict[str, int] = {}

        for td in trade_dates_list:
            missing_symbols = [s for s in symbols if (s, td) not in existing_pairs]
            if missing_symbols:
                missing_by_date.append(
                    {
                        "date": td,
                        "missing_count": len(missing_symbols),
                        "total": len(symbols),
                        "coverage_pct": round(
                            (1 - len(missing_symbols) / len(symbols)) * 100, 2
                        ),
                    }
                )
                for s in missing_symbols:
                    symbol_miss_count[s] = symbol_miss_count.get(s, 0) + 1

        worst_symbols = sorted(symbol_miss_count.items(), key=lambda x: -x[1])[:20]
        coverage_pct = (
            round((total_actual / total_expected) * 100, 2)
            if total_expected > 0
            else 100.0
        )
        status = "complete" if total_missing == 0 else "incomplete"

        report: dict[str, Any] = {
            "check_time": check_time,
            "trade_days_checked": len(trade_dates_list),
            "total_symbols": len(symbols),
            "total_expected": total_expected,
            "total_actual": total_actual,
            "total_missing": total_missing,
            "coverage_pct": coverage_pct,
            "status": status,
            "missing_by_date": missing_by_date,
            "missing_dates_summary": [d["date"] for d in missing_by_date],
            "worst_symbols": [
                {"symbol": s, "missing_days": c} for s, c in worst_symbols
            ],
        }

        self.store.save_check_report(report)
        return report

    def get_latest_check_report(self) -> dict[str, Any] | None:
        return self.store.get_latest_check_report()

    def get_stats(self) -> dict[str, Any]:
        return self.store.get_stats()

    # ── 日期工具 ─────────────────────────────────────────────

    async def _resolve_trade_dates(self, trade_date: str, days: int) -> list[str]:
        """返回截至 trade_date 最近 days 个交易日的 ISO 日期列表。"""
        trade_days = await self.market_data_client.fetch_trade_days(min_days=days)
        if trade_days.empty or "trade_date" not in trade_days.columns:
            return []
        dates = (
            pd.to_datetime(trade_days["trade_date"], errors="coerce").dropna().dt.date
        )
        target = pd.to_datetime(trade_date).date()
        selected = dates[dates <= target].tail(days)
        return [d.isoformat() for d in selected]

    async def _resolve_latest_trade_date(self, base_date: str) -> str:
        trade_days = await self.market_data_client.fetch_trade_days()
        if trade_days.empty or "trade_date" not in trade_days.columns:
            return ""
        days = (
            pd.to_datetime(trade_days["trade_date"], errors="coerce").dropna().dt.date
        )
        target = pd.to_datetime(base_date).date()
        valid = days[days <= target]
        if valid.empty:
            return ""
        return valid.iloc[-1].isoformat()

    async def _resolve_window(self, trade_date: str, days: int) -> tuple[str, str]:
        trade_days = await self.market_data_client.fetch_trade_days(min_days=days)
        if trade_days.empty or "trade_date" not in trade_days.columns:
            return "", ""
        dates = (
            pd.to_datetime(trade_days["trade_date"], errors="coerce").dropna().dt.date
        )
        target = pd.to_datetime(trade_date).date()
        selected = dates[dates <= target].tail(days)
        if len(selected) < days:
            return "", ""
        return selected.iloc[0].strftime("%Y%m%d"), selected.iloc[-1].strftime("%Y%m%d")

    async def _load_symbol_list(self) -> list[str]:
        """加载待同步 symbol 列表。

        权威源：全市场 symbol->name 映射（东财 spot，5300+）
        兜底：DB 已有 symbol（冷启动、全市场接口故障时用）
        过滤：主板/创业板/科创板（00/30/60/68 前缀）+ 剔除 ST/退市
        """
        symbols: set[str] = set()

        name_map: dict[str, str] = {}
        try:
            if self.provider.symbol_name_cache is not None:
                _, cached_names = self.provider.symbol_name_cache
                name_map = dict(cached_names or {})
        except Exception:
            name_map = {}

        if not name_map:
            try:
                name_map = self.store.load_symbol_names()
                if name_map:
                    # 兼容边界：provider 缓存仍按 naive 时间比较，待其迁移后改 now_cn()。
                    self.provider.symbol_name_cache = (now_cn(), dict(name_map))
            except Exception as exc:
                print(f"[kline_cache] load_symbol_names failed: {exc}")
                name_map = {}

        if not name_map:
            fetch_symbol_names = getattr(
                self.market_data_client, "fetch_symbol_names", None
            )
            if fetch_symbol_names is not None:
                try:
                    name_map = await fetch_symbol_names()
                    if name_map:
                        # 兼容边界：provider 缓存仍按 naive 时间比较，待其迁移后改 now_cn()。
                        self.provider.symbol_name_cache = (now_cn(), dict(name_map))
                        self.store.upsert_symbol_names(name_map, now_cn().isoformat())
                except Exception as exc:
                    print(
                        f"[kline_cache] fetch symbol names from primary source failed: {exc}"
                    )

        if not name_map:
            try:
                snapshot = await self.market_data_client.fetch_spot()
                if (
                    not snapshot.empty
                    and "代码" in snapshot.columns
                    and "名称" in snapshot.columns
                ):
                    name_map = {
                        str(r["代码"]): str(r["名称"])
                        for _, r in snapshot.iterrows()
                        if r.get("代码") and r.get("名称")
                    }
                    if name_map:
                        # 兼容边界：provider 缓存仍按 naive 时间比较，待其迁移后改 now_cn()。
                        self.provider.symbol_name_cache = (now_cn(), dict(name_map))
                        self.store.upsert_symbol_names(name_map, now_cn().isoformat())
            except Exception as exc:
                print(f"[kline_cache] fetch symbol names from eastmoney failed: {exc}")
                name_map = {}

        for code, name in (name_map or {}).items():
            if not code or not code.startswith(("00", "30", "60", "68")):
                continue
            n = str(name or "").upper()
            if "ST" in n or "退" in n:
                continue
            symbols.add(code)

        # 合并 DB 已知 symbol（兜底 + 去除已退市）
        for s in self.store.get_all_symbols():
            if s and s.startswith(("00", "30", "60", "68")):
                symbols.add(s)

        return sorted(symbols)

    async def _count_filled(
        self,
        old_existing: set[tuple[str, str]],
        missing_by_date: dict[str, list[str]],
    ) -> int:
        """补缺后复验：统计 missing_by_date 中实际被填上的条数。"""
        check_dates = sorted(missing_by_date.keys())
        new_existing = await asyncio.to_thread(
            self.store.get_existing_pairs, check_dates
        )
        filled = 0
        for td, syms in missing_by_date.items():
            for s in syms:
                if (s, td) not in old_existing and (s, td) in new_existing:
                    filled += 1
        return filled

    @staticmethod
    def _normalize_hist(hist: pd.DataFrame) -> list[dict[str, Any]]:
        if hist is None or hist.empty:
            return []

        source = str(hist.attrs.get("data_source") or "unknown")
        fallback_reason = str(hist.attrs.get("fallback_reason") or "")
        rows: list[dict[str, Any]] = []
        for _, row in hist.iterrows():
            trade_date = str(row.get("日期", "")).strip()
            if not trade_date:
                continue
            # D3：上游对停牌股返回 "-" 占位，经 to_float 变 0.0；
            # 合法日K四价必为正数，全零/负值行直接丢弃
            o = to_float(row.get("开盘"))
            h = to_float(row.get("最高"))
            l = to_float(row.get("最低"))
            c = to_float(row.get("收盘"))
            if o <= 0 or h <= 0 or l <= 0 or c <= 0:
                continue
            rows.append(
                {
                    "trade_date": trade_date,
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": to_float(row.get("成交量")),
                    "amount": to_float(row.get("成交额")),
                    "source": source,
                    "fallback_reason": fallback_reason,
                }
            )
        return rows

    def get_data_source_status(self) -> dict[str, Any]:
        describe = getattr(self.market_data_client, "describe", None)
        if describe is not None:
            return describe()
        return {
            "primary": "eastmoney",
            "fallback": "sina/sqlite",
            "realtime": "eastmoney",
            "enabled": True,
            "configured": True,
            "ready": True,
            "last_operation": {},
        }
