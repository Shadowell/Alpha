from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

import pandas as pd

from app.config import POOL_BUY, POOL_CANDIDATE, POOL_FOCUS, StrategyConfig, VALID_POOLS
from app.models import (
    FunnelResponse,
    HotConceptResponse,
    HotStocksResponse,
    MovePoolResponse,
    PoolEnrollResponse,
    StockCard,
    StockDetailResponse,
)
from app.services.concept_engine import (
    build_concept_heat,
    build_hot_concepts_payload,
    build_top_tags,
    map_stock_concepts,
)
from app.services.data_provider import AkshareDataProvider, normalize_symbol
from app.services.market_session import build_session_payload, resolve_market_session
from app.services.pool_transition import (
    INVALID_TARGET_MESSAGE,
    MISSING_ENTRY_MESSAGE,
    buy_pool_full_message,
    record_pool_move,
    validate_pool_transition,
)
from app.services.strategy_engine import apply_transition_rules, compute_intraday_score, get_last_n_trade_window
from app.services.sqlite_store import SQLiteStateStore
from app.services.time_utils import elapsed_market_ratio, is_after_close, now_cn, parse_cn_datetime

logger = logging.getLogger("alpha.funnel")

DEFAULT_FOREGROUND_REFRESH_TIMEOUT_SECONDS = 4.0


def _foreground_refresh_timeout_seconds() -> float:
    raw = os.getenv("ALPHA_FOREGROUND_REFRESH_TIMEOUT_SECONDS")
    if raw is None or not str(raw).strip():
        return DEFAULT_FOREGROUND_REFRESH_TIMEOUT_SECONDS
    try:
        return max(0.05, min(float(str(raw).strip()), 30.0))
    except ValueError:
        return DEFAULT_FOREGROUND_REFRESH_TIMEOUT_SECONDS


class FunnelService:
    def __init__(
        self,
        provider: AkshareDataProvider,
        config: StrategyConfig | None = None,
        kline_cache_service: Any | None = None,
        persist_db_path: str | Path | None = "data/funnel_state.db",
        legacy_json_path: str | Path | None = "data/funnel_state.json",
        *,
        dsn: str | None = None,
    ) -> None:
        self.provider = provider
        self.config = config or StrategyConfig()
        self.kline_cache_service = kline_cache_service
        self.state_store = SQLiteStateStore(persist_db_path, dsn=dsn)
        self.legacy_json_file = Path(legacy_json_path) if legacy_json_path else None

        self.lock = asyncio.Lock()
        # 外部行情刷新独立串行/防重入锁与 single-flight 任务，严禁在持有 self.lock 时做任何外部 I/O
        self._market_refresh_lock = asyncio.Lock()
        self._hot_stocks_refresh_lock = asyncio.Lock()
        self._concepts_refresh_lock = asyncio.Lock()
        self._hot_stocks_refresh_task: asyncio.Task[bool] | None = None
        self._concepts_refresh_task: asyncio.Task[bool] | None = None
        self.trade_date = now_cn().date().isoformat()
        self.entries: dict[str, dict[str, Any]] = {}
        self.hot_concepts: list[dict[str, Any]] = []
        self.hot_stocks: list[dict[str, Any]] = []
        self.updated_at = now_cn().isoformat()
        self.hot_stocks_updated_at = self.updated_at
        self.frozen = False

        self.strategy_profile = self._ensure_strategy_profile()
        self._load_state()

    def _archive_current_state_unlocked(self) -> bool:
        """将当前交易日非空三池/热门快照归档到 funnel_state_history，防止跨日覆写丢失。"""
        if not self.trade_date:
            return False
        if not (self.entries or self.hot_concepts or self.hot_stocks):
            return False
        pools_raw = self._build_pool_lists()
        payload = {
            "trade_date": self.trade_date,
            "entries": self.entries,
            "hot_concepts": self.hot_concepts,
            "hot_stocks": self.hot_stocks,
            "stats": {
                "candidate": len(pools_raw[POOL_CANDIDATE]),
                "focus": len(pools_raw[POOL_FOCUS]),
                "buy": len(pools_raw[POOL_BUY]),
            },
            "updated_at": self.updated_at or now_cn().isoformat(),
        }
        try:
            self.state_store.save_funnel_history(self.trade_date, payload)
            return True
        except Exception as exc:  # noqa: BLE001 — 归档失败不阻断主状态流转
            logger.warning("archive funnel history failed for %s: %s", self.trade_date, exc)
            return False

    def _reset_state(self, trade_date: str) -> None:
        if self.trade_date and self.trade_date != trade_date:
            self._archive_current_state_unlocked()
        self.trade_date = trade_date
        self.entries = {}
        self.hot_concepts = []
        self.hot_stocks = []
        self.updated_at = now_cn().isoformat()
        self.hot_stocks_updated_at = self.updated_at
        self.frozen = False

    def _load_state(self) -> None:
        payload = self.state_store.load_state()
        if (
            payload is None
            and self.legacy_json_file is not None
            and self.legacy_json_file.exists()
        ):
            try:
                payload = json.loads(self.legacy_json_file.read_text(encoding="utf-8"))
                self.state_store.save_state(payload)
            except Exception:
                payload = None
        if payload is None:
            return
        try:
            prev_date = str(payload.get("trade_date") or "").strip()
            if prev_date != self.trade_date:
                if prev_date and (
                    payload.get("entries")
                    or payload.get("hot_concepts")
                    or payload.get("hot_stocks")
                ):
                    try:
                        self.state_store.save_funnel_history(prev_date, payload)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "archive stale funnel state failed for %s: %s",
                            prev_date,
                            exc,
                        )
                return
            self.entries = payload.get("entries", {})
            self.hot_concepts = payload.get("hot_concepts", [])
            self.hot_stocks = payload.get("hot_stocks", [])
            self.updated_at = payload.get("updated_at", self.updated_at)
            self.hot_stocks_updated_at = payload.get("hot_stocks_updated_at", self.updated_at)
            self.frozen = bool(payload.get("frozen", False))
        except Exception:
            return

    def _ensure_strategy_profile(self) -> dict[str, Any]:
        profile = self.state_store.get_active_strategy_profile()
        if profile is not None:
            saved_config = profile.get("config", {})
            if saved_config:
                self.config = self.config.merge(saved_config)
            return {**profile, "config": self.config.to_dict()}
        config_payload = self.config.to_dict()
        return self.state_store.upsert_single_active_strategy_profile(
            name="alpha_rule_engine",
            config=config_payload,
            updated_at=now_cn().isoformat(),
        )

    def _save_state(self) -> None:
        payload = {
            "trade_date": self.trade_date,
            "entries": self.entries,
            "hot_concepts": self.hot_concepts,
            "hot_stocks": self.hot_stocks,
            "updated_at": self.updated_at,
            "hot_stocks_updated_at": self.hot_stocks_updated_at,
            "frozen": self.frozen,
        }
        self.state_store.save_state(payload)

    def _is_hot_stocks_stale(self, ttl_seconds: int = 300) -> bool:
        try:
            refreshed_at = parse_cn_datetime(self.hot_stocks_updated_at)
        except Exception:
            return True
        return (now_cn() - refreshed_at).total_seconds() >= ttl_seconds

    def _record_trigger(self, entry: dict[str, Any], note: str, level: str = "info") -> None:
        logs = entry.setdefault("trigger_log", [])
        logs.append({"time": now_cn().isoformat(), "level": level, "note": note})
        if len(logs) > 120:
            del logs[:-120]

    def _snapshot_index(self, snapshot: pd.DataFrame) -> dict[str, dict[str, Any]]:
        if snapshot.empty:
            return {}
        index: dict[str, dict[str, Any]] = {}
        for _, row in snapshot.iterrows():
            code = str(row.get("代码", "")).strip()
            if code:
                index[code] = row.to_dict()
        return index

    def _build_pool_lists(self) -> dict[str, list[dict[str, Any]]]:
        pools = {POOL_CANDIDATE: [], POOL_FOCUS: [], POOL_BUY: []}
        for entry in self.entries.values():
            pools[entry["pool"]].append(entry)

        for pool_name in pools:
            pools[pool_name].sort(key=lambda x: x.get("score", 0), reverse=True)
        return pools

    async def get_pool_symbols(self, pool: str) -> list[str]:
        async with self.lock:
            return [
                str(entry.get("symbol"))
                for entry in self.entries.values()
                if entry.get("pool") == pool and entry.get("symbol")
            ]

    def _is_historical_read(self, trade_date: str | None) -> bool:
        requested = (trade_date or "").strip()
        return bool(requested) and requested != self.trade_date

    async def roll_to_current_trade_date(self) -> None:
        """仅供后台收盘/跨日流程显式推进交易日，读取接口不得调用。"""
        async with self.lock:
            today = now_cn().date().isoformat()
            if today != self.trade_date:
                self._reset_state(today)
                self._save_state()

    async def _warmup_name_cache(self) -> None:
        """预热股票代码→名称映射：优先 provider 缓存；不足时从 entries 补齐（不在持锁期间做外部 I/O）。"""
        try:
            name_map = await self.provider.get_symbol_name_map(cache_ttl_seconds=3600)
        except Exception:
            name_map = {}

        merged: dict[str, str] = dict(name_map or {})
        async with self.lock:
            for symbol, entry in self.entries.items():
                n = entry.get("name", "")
                if n and n != symbol and symbol not in merged:
                    merged[symbol] = n

        if merged:
            self.provider.symbol_name_cache = (now_cn(), merged)

    async def backfill_names(self) -> int:
        """刷新名称缓存，并把缺名 entries 回填。返回被回填数量。"""
        await self._warmup_name_cache()
        name_map: dict[str, str] = {}
        if self.provider.symbol_name_cache is not None:
            _, name_map = self.provider.symbol_name_cache
        if not name_map:
            return 0
        filled = 0
        async with self.lock:
            for symbol, entry in self.entries.items():
                current = entry.get("name", "")
                if (not current or current == symbol) and symbol in name_map:
                    entry["name"] = name_map[symbol]
                    filled += 1
            if filled > 0:
                self._save_state()
        return filled

    def _apply_snapshot_scores_unlocked(self, snapshot: pd.DataFrame, symbol: str | None = None) -> bool:
        """纯内存评分与自动迁池计算。调用方必须持有 self.lock，且不执行任何外部 I/O。"""
        if snapshot.empty or not self.entries:
            return False

        snap_idx = self._snapshot_index(snapshot)
        elapsed_ratio = elapsed_market_ratio(now_cn())

        symbols = [symbol] if symbol else list(self.entries.keys())
        for s in symbols:
            entry = self.entries.get(s)
            if not entry:
                continue
            market_row = snap_idx.get(s)
            if not market_row:
                continue

            prev_score = float(entry.get("score", 0.0))
            old_pool = str(entry.get("pool", POOL_CANDIDATE))
            score, breakdown, metrics, warnings = compute_intraday_score(entry, market_row, elapsed_ratio, self.config)
            entry["prev_score"] = prev_score
            entry["score"] = round(score, 2)
            entry["score_breakdown"] = breakdown
            entry["metrics"] = metrics
            entry["warnings"] = warnings
            entry["updated_at"] = now_cn().isoformat()

            transitions_result = apply_transition_rules(entry, self.config)
            entry["recommended_pool"] = transitions_result["recommended_pool"]

            for note in transitions_result["trigger_notes"]:
                self._record_trigger(entry, note)

            auto_move_to = transitions_result.get("auto_move_to")
            if auto_move_to and auto_move_to != entry["pool"]:
                if auto_move_to == POOL_BUY:
                    buy_count = sum(1 for e in self.entries.values() if e.get("pool") == POOL_BUY)
                    if buy_count >= self.config.buy_pool_max_size:
                        entry["recommended_pool"] = POOL_BUY
                        self._record_trigger(entry, "买入池已满，保留升池建议", "warn")
                    else:
                        entry["pool"] = auto_move_to
                        entry["recommended_pool"] = None
                        self._record_trigger(entry, f"自动迁池: {old_pool} -> {auto_move_to}", "info")
                else:
                    entry["pool"] = auto_move_to
                    entry["recommended_pool"] = None
                    self._record_trigger(entry, f"自动迁池: {old_pool} -> {auto_move_to}", "info")

        self.updated_at = now_cn().isoformat()
        self._save_state()
        return True

    async def refresh_scores(self, symbol: str | None = None, force_concept_refresh: bool = False) -> None:
        async with self.lock:
            if not self.entries:
                return
            snapshot_trade_date = self.trade_date

        # 无锁执行外部实时快照拉取，绝不阻塞 /api/funnel、/api/strategy/profile 等读路径
        snapshot = await self.provider.get_realtime_snapshot()
        if snapshot is None or snapshot.empty:
            return

        async with self.lock:
            if self.trade_date != snapshot_trade_date or not self.entries:
                return
            applied = self._apply_snapshot_scores_unlocked(snapshot, symbol=symbol)
        if not applied:
            return

        await self.refresh_market_panels(force=force_concept_refresh)

    async def _refresh_concepts_unlocked(self, force: bool = False) -> None:
        """历史兼容入口（仅供外部已持锁单测调用）；内部请一律使用无锁 ``_refresh_concepts``。"""
        if self.frozen and is_after_close(now_cn()) and not force:
            return

        concept_heat_df = await build_concept_heat(self.provider, top_n=120)
        if concept_heat_df.empty:
            print("[funnel] concept refresh skipped: empty concept source")
            return

        data_source = str(concept_heat_df.get("数据源", pd.Series(["em"])).iloc[0]).lower()
        symbols = set(self.entries.keys())
        stock_map: dict[str, list[dict[str, Any]]]
        if data_source == "em":
            stock_map = await map_stock_concepts(self.provider, symbols, concept_heat_df)
            for symbol, entry in self.entries.items():
                concepts = stock_map.get(symbol, [])
                entry["concept_candidates"] = concepts
                entry["concept_tags"] = build_top_tags(concepts, top_k=3)
        else:
            stock_map = {s: self.entries.get(s, {}).get("concept_candidates", []) for s in symbols}

        selected_symbols = {s for s, e in self.entries.items() if e.get("pool") in VALID_POOLS}
        self.hot_concepts = build_hot_concepts_payload(concept_heat_df, selected_symbols, stock_map, top_n=10)

    def _build_hot_stock_items(self, hot_df: pd.DataFrame) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        has_10d_col = "change_10d_pct" in hot_df.columns
        for _, row in hot_df.iterrows():
            symbol = str(row.get("symbol", ""))
            latest_price = float(row.get("latest_price", 0.0))
            if has_10d_col and pd.notna(row.get("change_10d_pct")):
                cum_10d = round(float(row.get("change_10d_pct", 0.0)), 2)
            else:
                cum_10d = self._calc_hot_stock_10d_pct(symbol, latest_price)
            items.append(
                {
                    "rank": int(row.get("rank", 0)),
                    "symbol": symbol,
                    "name": str(row.get("name", "")),
                    "latest_price": latest_price,
                    "change_pct": float(row.get("change_pct", 0.0)),
                    "change_amount": float(row.get("change_amount", 0.0)),
                    "cumulative_10d_pct": cum_10d,
                }
            )
        return items

    def _calc_hot_stock_10d_pct(self, symbol: str, latest_price: float) -> float:
        store = getattr(self.provider, "kline_store", None)
        if store is None:
            return 0.0
        try:
            rows = store.get_kline(symbol, days=12)
        except Exception:
            return 0.0
        if not rows or len(rows) < 11:
            return 0.0
        try:
            base = float(rows[-11].get("close") or 0.0)
            current = float(latest_price or rows[-1].get("close") or 0.0)
            if base <= 0 or current <= 0:
                return 0.0
            return round(((current / base) - 1.0) * 100.0, 2)
        except Exception:
            return 0.0

    def _is_task_active(self, task: asyncio.Task[bool] | None) -> bool:
        if task is None or task.done():
            return False
        try:
            return task.get_loop() is asyncio.get_running_loop()
        except RuntimeError:
            return False

    async def _do_refresh_concepts(self, force: bool = False) -> bool:
        """短锁读取状态 → 无锁拉取概念热度 → 短锁原子写回。"""
        async with self.lock:
            if self.frozen and is_after_close(now_cn()) and not force:
                return False
            snapshot_trade_date = self.trade_date
            symbols = set(self.entries.keys())
            existing_candidates = {
                s: list(e.get("concept_candidates", []))
                for s, e in self.entries.items()
            }

        concept_heat_df = await build_concept_heat(self.provider, top_n=120)
        if concept_heat_df is None or concept_heat_df.empty:
            print("[funnel] concept refresh skipped: empty concept source")
            return False

        data_source = str(concept_heat_df.get("数据源", pd.Series(["em"])).iloc[0]).lower()
        if data_source == "em":
            stock_map = await map_stock_concepts(self.provider, symbols, concept_heat_df)
        else:
            stock_map = existing_candidates

        async with self.lock:
            if self.trade_date != snapshot_trade_date:
                return False
            if data_source == "em":
                for symbol, entry in self.entries.items():
                    if symbol in stock_map:
                        concepts = stock_map[symbol]
                        entry["concept_candidates"] = concepts
                        entry["concept_tags"] = build_top_tags(concepts, top_k=3)
            current_stock_map = {
                s: (
                    stock_map[s]
                    if (data_source == "em" and s in stock_map)
                    else e.get("concept_candidates", [])
                )
                for s, e in self.entries.items()
            }
            selected_symbols = {s for s, e in self.entries.items() if e.get("pool") in VALID_POOLS}
            self.hot_concepts = build_hot_concepts_payload(
                concept_heat_df, selected_symbols, current_stock_map, top_n=10
            )
            self.updated_at = now_cn().isoformat()
            self._save_state()
        return True

    async def _do_refresh_hot_stocks(self, force: bool = False) -> bool:
        """短锁检查过期 → 无锁拉取热门股并计算 10 日涨幅 → 短锁原子写回。"""
        async with self.lock:
            if not force and self.hot_stocks and not self._is_hot_stocks_stale(ttl_seconds=300):
                return False
            snapshot_trade_date = self.trade_date

        hot_df = await self.provider.get_hot_stocks(top_n=30, cache_ttl_seconds=300)
        if hot_df is None or hot_df.empty:
            return False
        items = await asyncio.to_thread(self._build_hot_stock_items, hot_df)
        if not items:
            return False

        async with self.lock:
            if self.trade_date != snapshot_trade_date:
                return False
            self.hot_stocks = items
            self.hot_stocks_updated_at = now_cn().isoformat()
            self._save_state()
        return True

    def _ensure_concepts_refresh_task(self, force: bool = False) -> asyncio.Task[bool]:
        if self._is_task_active(self._concepts_refresh_task):
            assert self._concepts_refresh_task is not None
            return self._concepts_refresh_task

        async def _runner() -> bool:
            try:
                async with self._concepts_refresh_lock:
                    return await self._do_refresh_concepts(force=force)
            except Exception as exc:
                logger.warning("concepts refresh failed: %s", exc)
                return False
            finally:
                if self._concepts_refresh_task is asyncio.current_task():
                    self._concepts_refresh_task = None

        task = asyncio.create_task(_runner(), name="funnel-refresh-concepts")
        self._concepts_refresh_task = task
        return task

    def _ensure_hot_stocks_refresh_task(self, force: bool = False) -> asyncio.Task[bool]:
        if self._is_task_active(self._hot_stocks_refresh_task):
            assert self._hot_stocks_refresh_task is not None
            return self._hot_stocks_refresh_task

        async def _runner() -> bool:
            try:
                async with self._hot_stocks_refresh_lock:
                    return await self._do_refresh_hot_stocks(force=force)
            except Exception as exc:
                logger.warning("hot_stocks refresh failed: %s", exc)
                return False
            finally:
                if self._hot_stocks_refresh_task is asyncio.current_task():
                    self._hot_stocks_refresh_task = None

        task = asyncio.create_task(_runner(), name="funnel-refresh-hot-stocks")
        self._hot_stocks_refresh_task = task
        return task

    async def _refresh_concepts(self, force: bool = False) -> bool:
        async with self.lock:
            if not force and self.frozen and is_after_close(now_cn()):
                return False
        task = self._ensure_concepts_refresh_task(force=force)
        return await asyncio.shield(task)

    async def _refresh_hot_stocks(self, force: bool = False) -> bool:
        async with self.lock:
            if not force and self.hot_stocks and not self._is_hot_stocks_stale(ttl_seconds=300):
                return False
        task = self._ensure_hot_stocks_refresh_task(force=force)
        return await asyncio.shield(task)

    async def _refresh_market_panels_unlocked(self, force: bool = False) -> None:
        """历史兼容签名：委托给无锁面板刷新实现。"""
        await self._refresh_concepts(force=force)
        await self._refresh_hot_stocks(force=force)

    async def refresh_market_panels(self, force: bool = False) -> None:
        if "_refresh_market_panels_unlocked" in self.__dict__:
            await self._refresh_market_panels_unlocked(force=force)
            return
        async with self._market_refresh_lock:
            await self._refresh_concepts(force=force)
            await self._refresh_hot_stocks(force=force)

    async def _refresh_market_panels_bounded(self, force: bool = True) -> None:
        """前台写操作后触发面板刷新：施加紧凑超时，超时降级为后台继续完成，不拖死接口。"""
        if "_refresh_market_panels_unlocked" in self.__dict__:
            await self._refresh_market_panels_unlocked(force=force)
            return
        timeout = _foreground_refresh_timeout_seconds()
        tasks = [
            self._ensure_concepts_refresh_task(force=force),
            self._ensure_hot_stocks_refresh_task(force=force),
        ]
        try:
            await asyncio.wait_for(
                asyncio.gather(*(asyncio.shield(t) for t in tasks), return_exceptions=True),
                timeout=timeout,
            )
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "market panels foreground refresh timed out after %.2fs; continuing in background",
                timeout,
            )

    async def move_pool(self, symbol: str, target_pool: str, note: str | None = None) -> MovePoolResponse:
        async with self.lock:
            if str(target_pool or "").strip() not in VALID_POOLS:
                return MovePoolResponse(success=False, message=INVALID_TARGET_MESSAGE, symbol=symbol, pool=POOL_CANDIDATE)

            entry = self.entries.get(symbol)
            current_pool = str(entry.get("pool", POOL_CANDIDATE)) if entry else POOL_CANDIDATE
            if not entry:
                return MovePoolResponse(success=False, message=MISSING_ENTRY_MESSAGE, symbol=symbol, pool=current_pool)

            decision = validate_pool_transition(current_pool, target_pool)
            if not decision.allowed:
                return MovePoolResponse(success=False, message=decision.message, symbol=symbol, pool=current_pool)

            if target_pool == POOL_BUY and current_pool != POOL_BUY:
                buy_count = sum(1 for e in self.entries.values() if e.get("pool") == POOL_BUY)
                if buy_count >= self.config.buy_pool_max_size:
                    return MovePoolResponse(
                        success=False,
                        message=buy_pool_full_message(self.config.buy_pool_max_size),
                        symbol=symbol,
                        pool=current_pool,
                    )

            entry["pool"] = target_pool
            entry["recommended_pool"] = None
            entry["updated_at"] = now_cn().isoformat()
            self._record_trigger(entry, note or decision.reason)
            self.updated_at = now_cn().isoformat()
            self._save_state()

        await self._refresh_market_panels_bounded(force=True)
        return MovePoolResponse(success=True, message="迁移成功", symbol=symbol, pool=target_pool)

    def _build_enroll_entry(
        self, symbol: str, name: str, source: str
    ) -> dict[str, Any]:
        """#50：入池条目模板 — 字段与系统候选条目同构，附带来源审计（enroll_source + trigger_log）。"""
        return {
            "symbol": symbol,
            "name": name,
            "pool": POOL_CANDIDATE,
            "score": 0.0,
            "prev_score": 0.0,
            "breakout_level": 0.0,
            "recommended_pool": None,
            "metrics": {},
            "concept_tags": [],
            "concept_candidates": [],
            "reasons": [],
            "warnings": [],
            "trigger_log": [],
            "transitions": {
                "above60_count": 0,
                "breakout_confirm_count": 0,
                "below65_count": 0,
            },
            "enroll_source": source,
            "updated_at": now_cn().isoformat(),
        }

    async def _lookup_symbol_name_unlocked(self, symbol: str) -> str:
        try:
            name_map = await self.provider.get_symbol_name_map(cache_ttl_seconds=3600)
            return str((name_map or {}).get(symbol) or "")
        except Exception:
            return ""

    async def enroll_pool(
        self,
        symbol: str,
        name: str | None = None,
        source: str = "manual",
        target_pool: str | None = None,
    ) -> PoolEnrollResponse:
        """#50：把策略命中（或手工指定）个股写入候选池，并尽力推进到目标池。

        迁池语义与 ``move_pool`` / ``/api/notice/pool/move`` 共享 ``pool_transition``
        校验器：新入池起点恒为候选池，逐级晋升合法、跨级非法、降级/同级幂等，
        买入池容量上限同源（``StrategyConfig.buy_pool_max_size``）；错误文案逐字一致。
        """
        clean_symbol = normalize_symbol(symbol)
        clean_target = str(target_pool or "").strip() or None
        if clean_target is not None and clean_target not in VALID_POOLS:
            return PoolEnrollResponse(
                success=False,
                message=INVALID_TARGET_MESSAGE,
                symbol=clean_symbol,
                pool=POOL_CANDIDATE,
            )

        # 第一步：短锁预检，确认是否需要无锁查询股票字典
        async with self.lock:
            need_name_lookup = clean_symbol not in self.entries
            if need_name_lookup:
                gate = validate_pool_transition(
                    POOL_CANDIDATE, clean_target or POOL_CANDIDATE
                )
                if not gate.allowed:
                    return PoolEnrollResponse(
                        success=False,
                        message=gate.message,
                        symbol=clean_symbol,
                        pool=POOL_CANDIDATE,
                    )

        # 第二步：无锁查询股票名称字典（避免阻塞 self.lock）
        name_map: dict[str, str] = {}
        if need_name_lookup:
            try:
                raw_map = await self.provider.get_symbol_name_map(
                    cache_ttl_seconds=3600
                )
                name_map = dict(raw_map or {})
            except Exception:
                name_map = {}

        # 第三步：短锁原子入池与迁池落盘
        async with self.lock:
            entry = self.entries.get(clean_symbol)
            created = False
            if entry is None:
                gate = validate_pool_transition(
                    POOL_CANDIDATE, clean_target or POOL_CANDIDATE
                )
                if not gate.allowed:
                    return PoolEnrollResponse(
                        success=False,
                        message=gate.message,
                        symbol=clean_symbol,
                        pool=POOL_CANDIDATE,
                    )
                if name_map and clean_symbol not in name_map:
                    return PoolEnrollResponse(
                        success=False,
                        message=f"标的不存在或未在股票字典中: {clean_symbol}",
                        symbol=clean_symbol,
                        pool=POOL_CANDIDATE,
                    )
                display_name = (name or "").strip()[:64] or str(
                    name_map.get(clean_symbol) or ""
                ).strip()[:64]
                if not display_name:
                    return PoolEnrollResponse(
                        success=False,
                        message=f"无法解析股票名称，拒绝入池: {clean_symbol}",
                        symbol=clean_symbol,
                        pool=POOL_CANDIDATE,
                    )
                entry = self._build_enroll_entry(clean_symbol, display_name, source)
                self.entries[clean_symbol] = entry
                created = True
                self._record_trigger(entry, f"入池: {source}")

            current_pool = str(entry.get("pool", POOL_CANDIDATE))
            moved = False
            if clean_target is None:
                final_pool = current_pool
                message = "入池成功" if created else "已在选股池（幂等入池）"
            else:
                decision = validate_pool_transition(current_pool, clean_target)
                if not decision.allowed:
                    return PoolEnrollResponse(
                        success=False,
                        message=decision.message,
                        symbol=clean_symbol,
                        pool=current_pool,
                    )
                if decision.code != "ok_idempotent":
                    if clean_target == POOL_BUY:
                        buy_count = sum(
                            1
                            for e in self.entries.values()
                            if e.get("pool") == POOL_BUY
                        )
                        if buy_count >= self.config.buy_pool_max_size:
                            return PoolEnrollResponse(
                                success=False,
                                message=buy_pool_full_message(
                                    self.config.buy_pool_max_size
                                ),
                                symbol=clean_symbol,
                                pool=current_pool,
                            )
                    entry["pool"] = clean_target
                    entry["recommended_pool"] = None
                    record_pool_move(
                        entry,
                        f"{decision.reason} · source={source}",
                        now_cn().isoformat(),
                    )
                    moved = True
                final_pool = clean_target
                message = "迁移成功" if moved else "已在目标池（幂等成功）"

            entry["updated_at"] = now_cn().isoformat()
            self.updated_at = now_cn().isoformat()
            self._save_state()

        if created or moved:
            await self._refresh_market_panels_bounded(force=True)
        return PoolEnrollResponse(
            success=True,
            message=message,
            symbol=clean_symbol,
            pool=final_pool,
            created=created,
            moved=moved,
        )

    async def remove_pool(
        self, symbol: str, note: str | None = None
    ) -> MovePoolResponse:
        """#50：将个股移出三池漏斗，并持久化状态。"""
        clean_symbol = normalize_symbol(symbol)
        async with self.lock:
            entry = self.entries.get(clean_symbol)
            if entry is None:
                return MovePoolResponse(
                    success=False,
                    message=MISSING_ENTRY_MESSAGE,
                    symbol=clean_symbol,
                    pool=POOL_CANDIDATE,
                )
            prev_pool = str(entry.get("pool", POOL_CANDIDATE))
            if prev_pool not in VALID_POOLS:
                prev_pool = POOL_CANDIDATE
            self.entries.pop(clean_symbol, None)
            self.updated_at = now_cn().isoformat()
            self._save_state()
            return MovePoolResponse(
                success=True,
                message=f"已移出选股池（原池：{prev_pool}）",
                symbol=clean_symbol,
                pool=prev_pool,
            )

    async def recompute(self, symbol: str | None = None) -> None:
        async with self.lock:
            force_refresh = not (self.frozen and is_after_close(now_cn()))
        await self.refresh_scores(symbol=symbol, force_concept_refresh=force_refresh)

    async def _resolve_market_session_fast(self) -> dict[str, Any]:
        """无锁解析交易时段，带紧凑超时兜底，避免外部交易日历拖慢 /api/funnel。"""
        budget = min(_foreground_refresh_timeout_seconds(), 2.0)
        try:
            return await asyncio.wait_for(resolve_market_session(self.provider), timeout=budget)
        except Exception as exc:
            logger.warning("resolve_market_session degraded to local fallback: %s", exc)
            return build_session_payload()

    def _build_funnel_cards(
        self,
        entries_map: dict[str, dict[str, Any]],
        fallback_updated_at: str,
    ) -> tuple[dict[str, list[StockCard]], dict[str, int]]:
        pools_raw: dict[str, list[dict[str, Any]]] = {
            POOL_CANDIDATE: [],
            POOL_FOCUS: [],
            POOL_BUY: [],
        }
        for entry in entries_map.values():
            pool_name = str(entry.get("pool") or "")
            if pool_name in pools_raw:
                pools_raw[pool_name].append(entry)
        for pool_name in pools_raw:
            pools_raw[pool_name].sort(key=lambda x: x.get("score", 0), reverse=True)

        pools: dict[str, list[StockCard]] = {
            POOL_CANDIDATE: [],
            POOL_FOCUS: [],
            POOL_BUY: [],
        }
        for pool_name, entries in pools_raw.items():
            pools[pool_name] = [
                StockCard(
                    symbol=e["symbol"],
                    name=e["name"],
                    pool=e["pool"],
                    score=round(float(e.get("score", 0)), 2),
                    score_delta=round(
                        float(e.get("score", 0)) - float(e.get("prev_score", 0)), 2
                    ),
                    recommended_pool=e.get("recommended_pool"),
                    breakout_level=round(float(e.get("breakout_level", 0)), 3),
                    volume_ratio=round(
                        float(e.get("metrics", {}).get("volume_ratio", 0)), 3
                    ),
                    pct_change=round(
                        float(e.get("metrics", {}).get("pct_change", 0)), 3
                    ),
                    concept_tags=e.get("concept_tags", []),
                    reasons=e.get("reasons", []),
                    warnings=e.get("warnings", []),
                    updated_at=e.get("updated_at", fallback_updated_at),
                )
                for e in entries
            ]

        stats = {
            "candidate": len(pools[POOL_CANDIDATE]),
            "focus": len(pools[POOL_FOCUS]),
            "buy": len(pools[POOL_BUY]),
        }
        return pools, stats

    async def get_funnel(self, trade_date: str | None = None) -> FunnelResponse:
        async with self.lock:
            is_historical = self._is_historical_read(trade_date)
            if not is_historical:
                pools, stats = self._build_funnel_cards(self.entries, self.updated_at)
                current_trade_date = self.trade_date
                current_updated_at = self.updated_at

        if is_historical:
            requested = (trade_date or "").strip()
            archived = await asyncio.to_thread(
                self.state_store.load_funnel_history, requested
            )
            if archived is None:
                return FunnelResponse(
                    trade_date=requested,
                    updated_at="",
                    pools={POOL_CANDIDATE: [], POOL_FOCUS: [], POOL_BUY: []},
                    stats={"candidate": 0, "focus": 0, "buy": 0},
                )
            archived_entries = archived.get("entries") or {}
            archived_updated_at = str(archived.get("updated_at") or "")
            pools, stats = self._build_funnel_cards(
                archived_entries, archived_updated_at
            )
            return FunnelResponse(
                trade_date=requested,
                updated_at=archived_updated_at,
                pools=pools,
                stats=stats,
            )

        # #57：释放 self.lock 后再解析服务端统一时段口径，避免外部日历调用阻塞锁。
        session = await self._resolve_market_session_fast()
        return FunnelResponse(
            trade_date=current_trade_date,
            updated_at=current_updated_at,
            pools=pools,
            stats=stats,
            market_session=session["market_session"],
            is_trading_day=session["is_trading_day"],
            china_time=session["china_time"],
        )

    async def get_strategy_profile(self) -> dict[str, Any]:
        async with self.lock:
            self.strategy_profile = self._ensure_strategy_profile()
            return self.strategy_profile

    async def get_hot_concepts(self, trade_date: str | None = None) -> HotConceptResponse:
        async with self.lock:
            is_historical = self._is_historical_read(trade_date)
            if not is_historical:
                if len(self.hot_concepts) > 10:
                    self.hot_concepts = self.hot_concepts[:10]
                    self.updated_at = now_cn().isoformat()
                    self._save_state()
                if self.hot_concepts:
                    return HotConceptResponse(
                        trade_date=self.trade_date,
                        updated_at=self.updated_at,
                        frozen=self.frozen,
                        items=list(self.hot_concepts),
                    )

        if is_historical:
            requested = (trade_date or "").strip()
            archived = await asyncio.to_thread(
                self.state_store.load_funnel_history, requested
            )
            if archived is None:
                return HotConceptResponse(
                    trade_date=requested,
                    updated_at="",
                    frozen=False,
                    items=[],
                )
            return HotConceptResponse(
                trade_date=requested,
                updated_at=str(archived.get("updated_at") or ""),
                frozen=True,
                items=list((archived.get("hot_concepts") or [])[:10]),
            )

        # 内存中尚无概念快照时，无锁单飞触发刷新并施加紧凑超时（绝不阻塞 self.lock 或拖死前端 10s 超时）
        task = self._ensure_concepts_refresh_task(force=True)
        timeout = _foreground_refresh_timeout_seconds()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "get_hot_concepts foreground refresh timed out after %.2fs; returning cached snapshot",
                timeout,
            )

        async with self.lock:
            return HotConceptResponse(
                trade_date=self.trade_date,
                updated_at=self.updated_at,
                frozen=self.frozen,
                items=list(self.hot_concepts[:10]),
            )

    async def get_hot_stocks(self, trade_date: str | None = None) -> HotStocksResponse:
        async with self.lock:
            is_historical = self._is_historical_read(trade_date)
            if not is_historical:
                has_items = bool(self.hot_stocks)
                is_stale = (not has_items) or self._is_hot_stocks_stale(ttl_seconds=300)
                if has_items and (not is_stale or self._is_task_active(self._hot_stocks_refresh_task)):
                    return HotStocksResponse(
                        trade_date=self.trade_date,
                        updated_at=self.hot_stocks_updated_at,
                        frozen=self.frozen,
                        items=list(self.hot_stocks),
                    )
                cached_count = len(self.hot_stocks)

        if is_historical:
            requested = (trade_date or "").strip()
            archived = await asyncio.to_thread(
                self.state_store.load_funnel_history, requested
            )
            if archived is None:
                return HotStocksResponse(
                    trade_date=requested,
                    updated_at="",
                    frozen=False,
                    items=[],
                )
            return HotStocksResponse(
                trade_date=requested,
                updated_at=str(archived.get("updated_at") or ""),
                frozen=True,
                items=list(archived.get("hot_stocks") or []),
            )

        # 无锁单飞触发刷新，并施加紧凑超时，超时立即返回已有缓存/空结构并记录降级
        task = self._ensure_hot_stocks_refresh_task(force=True)
        timeout = _foreground_refresh_timeout_seconds()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "get_hot_stocks foreground refresh timed out after %.2fs; returning cached snapshot (count=%d)",
                timeout,
                cached_count,
            )

        async with self.lock:
            return HotStocksResponse(
                trade_date=self.trade_date,
                updated_at=self.hot_stocks_updated_at,
                frozen=self.frozen,
                items=list(self.hot_stocks),
            )

    async def _get_latest_trade_date(self) -> str | None:
        try:
            df = await self.provider.get_trade_days()
            if df.empty:
                return now_cn().date().isoformat()
            today = pd.Timestamp(now_cn().date())
            df["trade_date"] = pd.to_datetime(df["trade_date"])
            valid = df[df["trade_date"] <= today]["trade_date"]
            if valid.empty:
                return now_cn().date().isoformat()
            return valid.iloc[-1].strftime("%Y-%m-%d")
        except Exception:
            return now_cn().date().isoformat()

    async def _build_today_bar(self, symbol: str) -> dict | None:
        """从 DB 缓存的 K 线取最后一天作为当日柱，不再调用实时接口。"""
        if self.kline_cache_service is None:
            return None
        try:
            rows = self.kline_cache_service.get_kline(symbol, 1)
            if rows:
                r = rows[-1]
                return {
                    "date": str(r.get("date", "")),
                    "open": float(r.get("open", 0)),
                    "high": float(r.get("high", 0)),
                    "low": float(r.get("low", 0)),
                    "close": float(r.get("close", 0)),
                    "volume": float(r.get("volume", 0)),
                }
        except Exception:
            pass
        return None

    async def get_stock_detail(
        self, symbol: str, trade_date: str | None = None, kline_days: int = 30
    ) -> StockDetailResponse:
        async with self.lock:
            if self._is_historical_read(trade_date):
                # 当前版本不保存历史池快照；历史日期明确返回 404，不能重置当前状态。
                raise KeyError(symbol)
            entry = self.entries.get(symbol)
            entry_copy = dict(entry) if entry else None
            current_trade_date = self.trade_date

        if entry_copy is None:
            # 股票不在漏斗池内：无锁解析名称并退化为基础详情（供缩量启动/热门个股等场景使用）
            name = ""
            try:
                name_map = await self.provider.get_symbol_name_map()
                name = name_map.get(symbol, "")
            except Exception:
                pass
            entry_copy = {
                "symbol": symbol,
                "name": name or symbol,
                "pool": "candidate",  # 非漏斗内：用 candidate 占位
                "score": 0.0,
                "recommended_pool": None,
                "score_breakdown": {},
                "metrics": {"external": True},
                "concept_tags": [],
                "concept_candidates": [],
                "trigger_log": [],
            }

        trade_days = await self.provider.get_trade_days()
        try:
            days = max(10, min(kline_days, 365))
            start_date, end_date = get_last_n_trade_window(trade_days, current_trade_date, days)
            hist = await self.provider.get_hist(symbol, start_date, end_date)
        except ValueError:
            hist = pd.DataFrame()

        kline = []
        if self.kline_cache_service is not None:
            try:
                cached_rows = self.kline_cache_service.get_kline(symbol, days)
            except Exception:
                cached_rows = []
            if cached_rows:
                kline = [
                    {
                        "date": str(r.get("date", "")),
                        "open": float(r.get("open", 0)),
                        "high": float(r.get("high", 0)),
                        "low": float(r.get("low", 0)),
                        "close": float(r.get("close", 0)),
                        "volume": float(r.get("volume", 0)),
                    }
                    for r in cached_rows
                ]

        if not kline and not hist.empty:
            for _, row in hist.tail(days).iterrows():
                kline.append(
                    {
                        "date": str(row.get("日期", "")),
                        "open": float(row.get("开盘", 0)),
                        "high": float(row.get("最高", 0)),
                        "low": float(row.get("最低", 0)),
                        "close": float(row.get("收盘", 0)),
                        "volume": float(row.get("成交量", 0)),
                    }
                )

        today_bar = await self._build_today_bar(symbol)
        if today_bar:
            if kline and kline[-1]["date"] == today_bar["date"]:
                kline[-1] = today_bar
            else:
                kline.append(today_bar)

        return StockDetailResponse(
            symbol=entry_copy["symbol"],
            name=entry_copy["name"],
            pool=entry_copy["pool"],
            score=round(float(entry_copy.get("score", 0)), 2),
            recommended_pool=entry_copy.get("recommended_pool"),
            score_breakdown=entry_copy.get("score_breakdown", {}),
            metrics=entry_copy.get("metrics", {}),
            concept_tags=entry_copy.get("concept_tags", []),
            concept_candidates=entry_copy.get("concept_candidates", []),
            trigger_log=entry_copy.get("trigger_log", []),
            kline=kline,
        )

    async def tick(self) -> bool:
        async with self.lock:
            today = now_cn().date().isoformat()
            if today != self.trade_date:
                self._reset_state(today)
                self._save_state()
            need_hot_stocks = (not self.hot_stocks) or self._is_hot_stocks_stale(ttl_seconds=300)
            has_entries = bool(self.entries)
            is_frozen = self.frozen

        hot_stocks_refreshed = False
        if need_hot_stocks:
            hot_stocks_refreshed = await self._refresh_hot_stocks(force=True)

        if not has_entries and is_after_close(now_cn()):
            return hot_stocks_refreshed

        if not has_entries:
            await self.refresh_market_panels(force=False)
            async with self.lock:
                self.updated_at = now_cn().isoformat()
                self._save_state()
            return hot_stocks_refreshed

        if is_after_close(now_cn()):
            if not is_frozen:
                await self.recompute()
                async with self.lock:
                    self.frozen = True
                    self.updated_at = now_cn().isoformat()
                    self._save_state()
                    self._archive_current_state_unlocked()
                return True
            return hot_stocks_refreshed

        await self.recompute()
        return True
