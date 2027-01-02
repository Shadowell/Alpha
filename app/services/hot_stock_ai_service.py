from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import date, timedelta
from typing import Any

import pandas as pd

from app.services.data_provider import AkshareDataProvider, normalize_symbol
from app.services.kline_store import KlineSQLiteStore
from app.services.kronos_predict_service import KronosPredictService
from app.services.pool_transition import buy_pool_full_message, validate_pool_transition
from app.services.sqlite_store import SQLiteStateStore
from app.services.time_utils import now_cn, parse_cn_datetime
from app.services.trading_day_utils import (
    count_missing_trading_days,
    latest_trade_date_on_or_before,
    normalize_trade_days,
)
from app.services.tradingagents_adapter import (
    DEFAULT_DEEP_MODEL,
    DEFAULT_QUICK_MODEL,
    DEEPSEEK_PROVIDER,
    TradingAgentsAdapter,
)

log = logging.getLogger(__name__)

POOL_CANDIDATE = "candidate"
POOL_FOCUS = "focus"
POOL_BUY = "buy"
VALID_POOLS = (POOL_CANDIDATE, POOL_FOCUS, POOL_BUY)
STATE_KEY = "hot_stock_ai"
DISCUSSION_STATE_KEY = "hot_stock_ai_tradingagents_discussions"
DISCUSSION_CACHE_MAX_AGE_DAYS = 7
DISCUSSION_CACHE_MAX_ITEMS = 200

# Issue #51：仅允许「缓存恰好差决策当日一个交易日」且实时 bar 可验证时追加合成当日 bar；
# 其余落后情形（>1 个交易日、或昨收校验不过）直接跳过该股并计入 skipped_stale，绝不混算。
APPENDABLE_LAG_TRADING_DAYS = 1
REALTIME_PREV_CLOSE_TOLERANCE_PCT = 2.0

DEFAULT_CONFIG: dict[str, Any] = {
    "top_n": 20,
    "lookback": 90,
    "horizon": 3,
    "threshold_candidate": 8.0,
    "threshold_focus": 11.5,
    "threshold_buy": 14.5,
    "max_buy_pool_size": 5,
    "auto_refresh_enabled": True,
    "refresh_interval_minutes": 5,
    "use_kronos": True,
    "tradingagents_enabled": True,
    "tradingagents_top_n": 20,
    "tradingagents_timeout_seconds": 240,
    "tradingagents_provider": DEEPSEEK_PROVIDER,
    "tradingagents_quick_model": DEFAULT_QUICK_MODEL,
    "tradingagents_deep_model": DEFAULT_DEEP_MODEL,
}

AUTO_LIGHT_TOP_N = 12


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _safe_pct(numerator: float, denominator: float) -> float:
    if abs(denominator) < 1e-8:
        return 0.0
    return (numerator / denominator) * 100.0


class StaleKlineError(Exception):
    """Issue #51：本地 K 线相对决策交易日陈旧到不可安全混算。"""

    def __init__(
        self,
        symbol: str,
        name: str,
        kline_max_date: str,
        target_trade_date: str,
        lag_trading_days: int,
        reason: str,
    ) -> None:
        super().__init__(f"stale kline for {symbol}: {reason}")
        self.symbol = symbol
        self.name = name
        self.kline_max_date = kline_max_date
        self.target_trade_date = target_trade_date
        self.lag_trading_days = lag_trading_days
        self.reason = reason


class HotStockAIService:
    def __init__(
        self,
        provider: AkshareDataProvider,
        kline_store: KlineSQLiteStore,
        kronos_service: KronosPredictService,
        state_store: SQLiteStateStore,
        tradingagents_adapter: TradingAgentsAdapter | None = None,
        realtime_trade_date: str | None = None,
    ) -> None:
        self.provider = provider
        self.kline_store = kline_store
        self.kronos = kronos_service
        self.state_store = state_store
        self.tradingagents = tradingagents_adapter
        # Issue #51：可注入的「决策交易日」（测试/回放用）；为空时按交易日历取 <= 今日 的最近交易日。
        self._trade_date_override = str(realtime_trade_date).strip()[:10] if realtime_trade_date else None
        self.lock = asyncio.Lock()
        self.running = False
        self.progress: dict[str, Any] = {
            "phase": "idle",
            "current": 0,
            "total": 0,
            "detail": "",
            "started_at": None,
            "finished_at": None,
        }
        self._snapshot: dict[str, Any] = self._load_state() or {
            "trade_date": "",
            "updated_at": "",
            "config": dict(DEFAULT_CONFIG),
            "pools": {POOL_CANDIDATE: [], POOL_FOCUS: [], POOL_BUY: []},
            "entries": [],
            "meta": {},
        }

    def _load_state(self) -> dict[str, Any] | None:
        try:
            raw = self.state_store.get_kv(STATE_KEY)
            if raw:
                return raw
        except Exception as exc:
            log.warning("[hot_stock_ai] load state failed: %s", exc)
        return None

    def _save_state(self) -> None:
        try:
            self.state_store.set_kv(STATE_KEY, self._snapshot)
        except Exception as exc:
            log.warning("[hot_stock_ai] save state failed: %s", exc)

    def get_config(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(self._snapshot.get("config", {}))
        return cfg

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        cfg = self.get_config()
        for key, value in (patch or {}).items():
            if key not in DEFAULT_CONFIG:
                continue
            cfg[key] = value
        cfg["top_n"] = max(5, min(int(cfg["top_n"]), 30))
        cfg["lookback"] = max(30, min(int(cfg["lookback"]), 240))
        cfg["horizon"] = max(1, min(int(cfg["horizon"]), 5))
        cfg["threshold_candidate"] = float(cfg["threshold_candidate"])
        cfg["threshold_focus"] = max(cfg["threshold_candidate"], float(cfg["threshold_focus"]))
        cfg["threshold_buy"] = max(cfg["threshold_focus"], float(cfg["threshold_buy"]))
        cfg["max_buy_pool_size"] = max(1, min(int(cfg["max_buy_pool_size"]), 10))
        cfg["refresh_interval_minutes"] = max(1, min(int(cfg["refresh_interval_minutes"]), 60))
        cfg["auto_refresh_enabled"] = bool(cfg["auto_refresh_enabled"])
        cfg["use_kronos"] = bool(cfg["use_kronos"])
        cfg["tradingagents_enabled"] = bool(cfg["tradingagents_enabled"])
        cfg["tradingagents_top_n"] = max(0, min(int(cfg["tradingagents_top_n"]), 20))
        cfg["tradingagents_timeout_seconds"] = max(30, min(int(cfg["tradingagents_timeout_seconds"]), 900))
        cfg["tradingagents_provider"] = DEEPSEEK_PROVIDER
        cfg["tradingagents_quick_model"] = str(cfg.get("tradingagents_quick_model") or DEFAULT_QUICK_MODEL).strip() or DEFAULT_QUICK_MODEL
        cfg["tradingagents_deep_model"] = str(cfg.get("tradingagents_deep_model") or DEFAULT_DEEP_MODEL).strip() or DEFAULT_DEEP_MODEL
        self._snapshot["config"] = cfg
        self._save_state()
        return cfg

    def get_snapshot(self) -> dict[str, Any]:
        payload = dict(self._snapshot)
        payload["progress"] = dict(self.progress)
        payload["running"] = self.running
        return payload

    def move_pool(self, symbol: str, target_pool: str) -> dict[str, Any]:
        clean_symbol = normalize_symbol(symbol)
        target = str(target_pool or "").strip()
        if target not in VALID_POOLS:
            decision = validate_pool_transition(POOL_CANDIDATE, target)
            raise ValueError(decision.message)

        pools = self._snapshot.setdefault(
            "pools",
            {POOL_CANDIDATE: [], POOL_FOCUS: [], POOL_BUY: []},
        )
        for pool_name in VALID_POOLS:
            pools.setdefault(pool_name, [])

        current_pool: str | None = None
        moved: dict[str, Any] | None = None
        for pool_name in VALID_POOLS:
            for item in pools.get(pool_name, []):
                if normalize_symbol(item.get("symbol", "")) == clean_symbol:
                    current_pool = pool_name
                    moved = dict(item)
                    break
            if moved is not None:
                break

        if moved is None:
            for item in self._snapshot.get("entries", []):
                if normalize_symbol(item.get("symbol", "")) == clean_symbol:
                    moved = dict(item)
                    current_pool = str(item.get("pool") or POOL_CANDIDATE).strip()
                    break

        if moved is None:
            raise KeyError(clean_symbol)

        decision = validate_pool_transition(current_pool, target)
        if not decision.allowed:
            raise ValueError(decision.message)

        cfg = self.get_config()
        max_buy = int(cfg["max_buy_pool_size"])
        if target == POOL_BUY and current_pool != POOL_BUY:
            if len(pools[POOL_BUY]) >= max_buy:
                raise ValueError(buy_pool_full_message(max_buy))

        for pool_name in VALID_POOLS:
            pools[pool_name] = [
                item
                for item in pools.get(pool_name, [])
                if normalize_symbol(item.get("symbol", "")) != clean_symbol
            ]

        moved_at = now_cn().isoformat()
        moved["pool"] = target
        moved["manual_pool"] = target
        moved["manual_moved_at"] = moved_at
        pools[target].append(moved)
        pools[target].sort(key=lambda item: float(item.get("score", 0.0)), reverse=True)

        for item in self._snapshot.get("entries", []):
            if normalize_symbol(item.get("symbol", "")) == clean_symbol:
                item["pool"] = target
                item["manual_pool"] = target
                item["manual_moved_at"] = moved_at
                break

        self._snapshot["updated_at"] = moved_at
        self._snapshot.setdefault("meta", {})["manual_pool_moves"] = int(
            self._snapshot.get("meta", {}).get("manual_pool_moves", 0)
        ) + 1
        self._save_state()
        return {"success": True, "message": decision.message, "snapshot": self.get_snapshot()}

    def is_stale(self) -> bool:
        cfg = self.get_config()
        updated_at = str(self._snapshot.get("updated_at") or "").strip()
        if not updated_at:
            return True
        try:
            ts = parse_cn_datetime(updated_at)
        except Exception:
            return True
        age = (now_cn() - ts).total_seconds()
        return age >= int(cfg["refresh_interval_minutes"]) * 60

    async def run(self, trigger: str = "manual") -> dict[str, Any]:
        if self.running:
            return {"ok": False, "error": "已有热门股票智能分析任务在执行", "snapshot": self.get_snapshot()}
        async with self.lock:
            self.running = True
            self.progress = {
                "phase": "init",
                "current": 0,
                "total": 0,
                "detail": "准备热门前 20 个股",
                "started_at": now_cn().isoformat(),
                "finished_at": None,
            }
            try:
                self._snapshot = await self._execute(trigger)
                self._save_state()
            finally:
                self.progress["finished_at"] = now_cn().isoformat()
                self.progress["phase"] = "done" if not self.progress.get("error") else "error"
                self.running = False
        return {"ok": True, "snapshot": self.get_snapshot()}

    async def _fetch_trade_days(self) -> list[str]:
        getter = getattr(self.provider, "get_trade_days", None)
        if getter is None:
            return []
        try:
            df = await getter()
        except Exception as exc:
            log.info("[hot_stock_ai] trade calendar unavailable: %s", exc)
            return []
        if df is None or getattr(df, "empty", True) or "trade_date" not in getattr(df, "columns", []):
            return []
        return [str(v)[:10] for v in df["trade_date"].tolist()]

    def _resolve_realtime_trade_date(self, trade_days: list[str]) -> str:
        if self._trade_date_override:
            return self._trade_date_override
        days = normalize_trade_days(trade_days)
        return latest_trade_date_on_or_before(now_cn().date(), days).isoformat()

    async def _execute(self, trigger: str) -> dict[str, Any]:
        cfg = self.get_config()
        runtime_cfg = self._resolve_runtime_config(cfg, trigger=trigger)
        trade_days = await self._fetch_trade_days()
        realtime_trade_date = self._resolve_realtime_trade_date(trade_days)
        runtime_cfg["realtime_trade_date"] = realtime_trade_date
        runtime_cfg["trade_days"] = trade_days
        t0 = time.time()
        self.progress.update(phase="fetch", detail=f"拉取热门股票 Top{runtime_cfg['top_n']}")
        hot_df = await self.provider.get_hot_stocks(top_n=int(runtime_cfg["top_n"]), cache_ttl_seconds=300)
        if hot_df is None or hot_df.empty:
            self.progress["error"] = "热门股票接口返回为空"
            return {
                "trade_date": realtime_trade_date,
                "updated_at": now_cn().isoformat(),
                "config": cfg,
                "pools": {POOL_CANDIDATE: [], POOL_FOCUS: [], POOL_BUY: []},
                "entries": [],
                "meta": {
                    "error": "hot stocks unavailable",
                    "trigger": trigger,
                    "realtime_trade_date": realtime_trade_date,
                    "kline_max_date": None,
                    "stale_kline_count": 0,
                    "skipped_stale": [],
                    "prediction_enabled": bool(runtime_cfg["use_kronos"]),
                    "prediction_available": False,
                    "pred_missing_count": 0,
                    "pool_tier_mode": "absolute",
                },
            }

        hot_df = hot_df.head(int(runtime_cfg["top_n"])).copy()
        total = len(hot_df)
        self.progress.update(phase="analyze", current=0, total=total, detail=f"开始逐股分析 {total} 只")

        entries: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        skipped_stale: list[dict[str, Any]] = []
        seen_kline_dates: list[str] = []
        for idx, (_, row) in enumerate(hot_df.iterrows(), start=1):
            symbol = normalize_symbol(row.get("symbol", ""))
            name = str(row.get("name", "") or symbol)
            self.progress.update(current=idx, detail=f"{idx}/{total} {name}")
            try:
                analyzed = await self._analyze_symbol(row.to_dict(), runtime_cfg)
                if analyzed is None:
                    failed.append({"symbol": symbol, "name": name, "reason": "insufficient_history"})
                    continue
                entries.append(analyzed)
                seen_kline_dates.append(str(analyzed.get("kline_max_date") or ""))
            except StaleKlineError as exc:
                skipped_stale.append(
                    {
                        "symbol": exc.symbol,
                        "name": exc.name,
                        "kline_max_date": exc.kline_max_date,
                        "realtime_trade_date": exc.target_trade_date,
                        "lag_trading_days": exc.lag_trading_days,
                        "stale_kline": True,
                        "reason": exc.reason,
                    }
                )
                seen_kline_dates.append(str(exc.kline_max_date or ""))
            except Exception as exc:
                failed.append({"symbol": symbol, "name": name, "reason": str(exc)})
                log.info("[hot_stock_ai] analyze fail %s: %s", symbol, exc)

        entries.sort(key=lambda item: item.get("score", 0.0), reverse=True)
        discussion_meta = await self._attach_tradingagents_discussions(entries, runtime_cfg, trigger=trigger)
        entries.sort(key=lambda item: item.get("score", 0.0), reverse=True)

        prediction_enabled = bool(runtime_cfg["use_kronos"])
        prediction_available = any(item.get("predicted_kline") for item in entries)
        pred_missing_count = sum(1 for item in entries if not item.get("predicted_kline"))
        pools = self._build_pools(entries, cfg, prediction_available=prediction_available)
        manual_overrides = self._extract_manual_pool_overrides(realtime_trade_date)
        if manual_overrides:
            pools = self._apply_manual_pool_overrides(
                pools,
                entries,
                manual_overrides,
                max_buy=int(cfg["max_buy_pool_size"]),
            )
        valid_kline_dates = [d for d in seen_kline_dates if d]
        kline_max_date = max(valid_kline_dates) if valid_kline_dates else None
        trade_date = realtime_trade_date
        avg_score = round(sum(float(item["score"]) for item in entries) / max(len(entries), 1), 2) if entries else 0.0
        ta_runtime = (
            self.tradingagents.describe_runtime()
            if self.tradingagents is not None and hasattr(self.tradingagents, "describe_runtime")
            else {}
        )
        self.progress.update(phase="done", current=total, total=total, detail=f"完成分析 {len(entries)} 只")
        return {
            "trade_date": trade_date,
            "updated_at": now_cn().isoformat(),
            "config": cfg,
            "pools": pools,
            "entries": entries,
            "meta": {
                "trigger": trigger,
                "entries_count": len(entries),
                "stocks_scanned": total,
                "failed_count": len(failed),
                "failed_symbols": failed[:8],
                "stale_kline_count": len(skipped_stale),
                "skipped_stale": skipped_stale[:8],
                "realtime_trade_date": realtime_trade_date,
                "kline_max_date": kline_max_date,
                "realtime_bar_appended_count": sum(1 for item in entries if item.get("realtime_bar_appended")),
                "elapsed_sec": round(time.time() - t0, 2),
                "avg_score": avg_score,
                "prediction_enabled": prediction_enabled,
                "prediction_available": prediction_available,
                "pred_missing_count": pred_missing_count,
                "pool_tier_mode": "absolute" if prediction_available else "quantile_degraded",
                "pool_tier_reason": (
                    "" if prediction_available else "prediction_unavailable：Kronos 未启用或全部标的无预测结果，改用分位数降级分层"
                ),
                "kronos_enabled": bool(cfg["use_kronos"]),
                "runtime_kronos_enabled": bool(runtime_cfg["use_kronos"]),
                "kronos_loaded": self.kronos.is_loaded(),
                "kronos_device": self.kronos.get_device(),
                "tradingagents_enabled": bool(cfg["tradingagents_enabled"]),
                "runtime_tradingagents_enabled": bool(runtime_cfg["tradingagents_enabled"]),
                "tradingagents_discussed": discussion_meta.get("discussed_count", 0),
                "tradingagents_cache_hits": discussion_meta.get("cache_hits", 0),
                "tradingagents_failures": discussion_meta.get("failed", 0),
                "tradingagents_backend": "TradingAgents + DeepSeek" if self.tradingagents is not None else "disabled",
                "tradingagents_repo_path": ta_runtime.get("repo_path", ""),
                "tradingagents_provider": ta_runtime.get("provider", DEEPSEEK_PROVIDER),
                "tradingagents_backend_url": ta_runtime.get("backend_url", ""),
                "tradingagents_command_example": (
                    "uv run python -m cli.main analyze "
                    "--ticker NVDA --date 2026-04-22 --provider deepseek "
                    "--quick-model deepseek-chat --deep-model deepseek-reasoner"
                ),
                "execution_mode": "light_auto" if trigger == "auto" else "full_manual",
                "runtime_top_n": int(runtime_cfg["top_n"]),
                "thresholds": {
                    "candidate": cfg["threshold_candidate"],
                    "focus": cfg["threshold_focus"],
                    "buy": cfg["threshold_buy"],
                },
            },
        }

    @staticmethod
    def _resolve_runtime_config(cfg: dict[str, Any], *, trigger: str) -> dict[str, Any]:
        runtime_cfg = dict(cfg)
        if trigger == "auto":
            runtime_cfg["top_n"] = min(int(runtime_cfg.get("top_n", 20)), AUTO_LIGHT_TOP_N)
            runtime_cfg["use_kronos"] = False
            runtime_cfg["tradingagents_enabled"] = False
        return runtime_cfg

    def _load_discussion_cache(self) -> dict[str, Any]:
        try:
            payload = self.state_store.get_kv(DISCUSSION_STATE_KEY)
            return payload if isinstance(payload, dict) else {}
        except Exception:
            return {}

    def _save_discussion_cache(
        self,
        payload: dict[str, Any],
        *,
        reference_date: date | None = None,
    ) -> None:
        if not isinstance(payload, dict):
            return
        anchor_date = reference_date or now_cn().date()
        pruned = self._prune_discussion_cache(payload, reference_date=anchor_date)
        try:
            self.state_store.set_kv(DISCUSSION_STATE_KEY, pruned)
        except Exception:
            pass

    @staticmethod
    def _prune_discussion_cache(
        payload: dict[str, Any],
        *,
        reference_date: date,
        max_age_days: int = DISCUSSION_CACHE_MAX_AGE_DAYS,
        max_items: int = DISCUSSION_CACHE_MAX_ITEMS,
    ) -> dict[str, Any]:
        cutoff = reference_date - timedelta(days=max_age_days)
        kept: list[tuple[str, int, str, Any]] = []
        for idx, (raw_key, value) in enumerate(payload.items()):
            key = str(raw_key)
            prefix = key.split(":", 1)[0].strip()
            sort_date = ""
            try:
                key_date = date.fromisoformat(prefix)
            except ValueError:
                key_date = None
            if key_date is not None:
                if key_date < cutoff:
                    continue
                sort_date = key_date.isoformat()
            kept.append((sort_date, idx, key, value))
        if len(kept) > max_items:
            kept.sort(key=lambda item: (item[0], item[1]))
            kept = kept[-max_items:]
        return {key: value for _, _, key, value in kept}

    def _extract_manual_pool_overrides(
        self,
        realtime_trade_date: str,
    ) -> dict[str, tuple[str, str]]:
        prev_snapshot = self._snapshot if isinstance(self._snapshot, dict) else {}
        if str(prev_snapshot.get("trade_date") or "").strip() != realtime_trade_date:
            return {}
        overrides: dict[str, tuple[str, str]] = {}
        for item in prev_snapshot.get("entries", []) or []:
            if not isinstance(item, dict):
                continue
            sym = normalize_symbol(item.get("symbol", ""))
            manual_pool = str(item.get("manual_pool") or "").strip()
            if sym and manual_pool in VALID_POOLS:
                overrides[sym] = (manual_pool, str(item.get("manual_moved_at") or ""))
        prev_pools = prev_snapshot.get("pools") or {}
        if isinstance(prev_pools, dict):
            for pool_name in VALID_POOLS:
                for item in prev_pools.get(pool_name, []) or []:
                    if not isinstance(item, dict):
                        continue
                    sym = normalize_symbol(item.get("symbol", ""))
                    manual_pool = str(item.get("manual_pool") or "").strip()
                    if sym and manual_pool in VALID_POOLS:
                        existing_moved_at = overrides[sym][1] if sym in overrides else ""
                        moved_at = str(item.get("manual_moved_at") or "") or existing_moved_at
                        overrides[sym] = (manual_pool, moved_at)
        return overrides

    @staticmethod
    def _apply_manual_pool_overrides(
        pools: dict[str, list[dict[str, Any]]],
        entries: list[dict[str, Any]],
        manual_overrides: dict[str, tuple[str, str]],
        *,
        max_buy: int,
    ) -> dict[str, list[dict[str, Any]]]:
        matched_entries: list[tuple[dict[str, Any], str, str]] = []
        matched_symbols: set[str] = set()
        for entry in entries:
            sym = normalize_symbol(entry.get("symbol", ""))
            if sym in manual_overrides:
                target_pool, moved_at = manual_overrides[sym]
                matched_entries.append((entry, target_pool, moved_at))
                matched_symbols.add(sym)

        if not matched_entries:
            return pools

        for pool_name in VALID_POOLS:
            pools[pool_name] = [
                item
                for item in pools.get(pool_name, [])
                if normalize_symbol(item.get("symbol", "")) not in matched_symbols
            ]

        # 先恢复降级或迁入 candidate / focus 的标的，避免占用买入池配额
        buy_requests: list[tuple[dict[str, Any], str]] = []
        for entry, target_pool, moved_at in matched_entries:
            if target_pool == POOL_BUY:
                buy_requests.append((entry, moved_at))
                continue
            entry["pool"] = target_pool
            entry["manual_pool"] = target_pool
            if moved_at:
                entry["manual_moved_at"] = moved_at
            pools[target_pool].append(entry)

        # 再按 entries 排序（高分优先）恢复买入池，遵守 max_buy_pool_size，超限降回 focus
        for entry, moved_at in buy_requests:
            effective_pool = POOL_BUY if len(pools[POOL_BUY]) < max_buy else POOL_FOCUS
            entry["pool"] = effective_pool
            entry["manual_pool"] = effective_pool
            if moved_at:
                entry["manual_moved_at"] = moved_at
            pools[effective_pool].append(entry)

        for pool_name in VALID_POOLS:
            pools[pool_name].sort(key=lambda item: float(item.get("score", 0.0)), reverse=True)
        return pools

    async def _attach_tradingagents_discussions(
        self,
        entries: list[dict[str, Any]],
        cfg: dict[str, Any],
        *,
        trigger: str,
    ) -> dict[str, int]:
        if not entries:
            return {"discussed_count": 0, "cache_hits": 0, "failed": 0}
        if not cfg.get("tradingagents_enabled") or self.tradingagents is None:
            for item in entries:
                item["tradingagents"] = {"status": "disabled"}
            return {"discussed_count": 0, "cache_hits": 0, "failed": 0}

        cache = self._load_discussion_cache()
        trade_date = str(entries[0].get("trade_date") or now_cn().date().isoformat())
        discussed_count = 0
        cache_hits = 0
        failed = 0
        top_n = int(cfg.get("tradingagents_top_n", 0))
        selected_symbols = {item["symbol"] for item in entries[:top_n]}

        for item in entries:
            cache_key = (
                f"{trade_date}:{item['symbol']}:"
                f"{cfg['tradingagents_provider']}:{cfg['tradingagents_quick_model']}:{cfg['tradingagents_deep_model']}"
            )
            cached = cache.get(cache_key)
            if cached:
                cache_hits += 1
                self._apply_tradingagents_result(item, cached, source="cache")
                continue
            if item["symbol"] not in selected_symbols:
                item["tradingagents"] = {"status": "skipped", "reason": "not in discussion top n"}
                continue

            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        self.tradingagents.analyze,
                        item["symbol"],
                        trade_date,
                        provider=str(cfg["tradingagents_provider"]),
                        quick_model=str(cfg["tradingagents_quick_model"]),
                        deep_model=str(cfg["tradingagents_deep_model"]),
                        selected_analysts=["market", "news", "fundamentals"],
                        output_language="Chinese",
                    ),
                    timeout=float(cfg["tradingagents_timeout_seconds"]),
                )
                discussed_count += 1
                cache[cache_key] = result
                self._apply_tradingagents_result(item, result, source="fresh")
            except Exception as exc:
                failed += 1
                item["tradingagents"] = {"status": "failed", "error": str(exc)}

        try:
            ref_date = date.fromisoformat(trade_date[:10])
        except ValueError:
            ref_date = now_cn().date()
        self._save_discussion_cache(cache, reference_date=ref_date)
        return {"discussed_count": discussed_count, "cache_hits": cache_hits, "failed": failed}

    @staticmethod
    def _apply_tradingagents_result(item: dict[str, Any], result: dict[str, Any], *, source: str) -> None:
        ta_payload = dict(result)
        ta_payload["status"] = "ok"
        ta_payload["source"] = source
        item["tradingagents"] = ta_payload
        item["evaluation_action"] = result.get("decision_action", "watch")
        item["evaluation_text"] = result.get("decision_action_text", "观望")
        item["base_score"] = round(float(item.get("score", 0.0)), 2)
        bonus = float(result.get("score_bonus", 0.0))
        item["tradingagents_bonus"] = round(bonus, 2)
        item["score"] = round(_clamp(float(item["base_score"]) + bonus, 0.0, 20.0), 2)

    async def _analyze_symbol(self, row: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any] | None:
        symbol = normalize_symbol(row.get("symbol", ""))
        if not symbol:
            return None
        name = str(row.get("name", "") or symbol)
        history_rows = self.kline_store.get_kline(symbol, days=max(int(cfg["lookback"]) + 20, 80))
        if len(history_rows) < 35:
            return None
        hist = pd.DataFrame(history_rows)
        for col in ["open", "high", "low", "close", "volume", "amount"]:
            hist[col] = pd.to_numeric(hist[col], errors="coerce").fillna(0.0)

        kline_max_date = str(hist["date"].iloc[-1])[:10]
        realtime_trade_date = str(cfg.get("realtime_trade_date") or kline_max_date)
        trade_days = normalize_trade_days(cfg.get("trade_days") or [])
        # Issue #51：新鲜度校验——统一决策时点基期。缓存恰好缺当日且实时口径可验证时
        # 追加当日 bar；落后超过容忍窗口（或无法验证）直接判陈旧跳过，禁止实时价与陈旧窗口混算。
        lag_days = count_missing_trading_days(kline_max_date, realtime_trade_date, trade_days)
        if lag_days < 0:
            raise StaleKlineError(symbol, name, kline_max_date, realtime_trade_date, lag_days, "undecidable_trade_date")
        if lag_days > APPENDABLE_LAG_TRADING_DAYS:
            raise StaleKlineError(symbol, name, kline_max_date, realtime_trade_date, lag_days, "beyond_tolerance")

        latest_price = float(row.get("latest_price") or 0.0)
        change_pct = float(row.get("change_pct") or 0.0)
        appended_bar: dict[str, Any] | None = None
        if lag_days == APPENDABLE_LAG_TRADING_DAYS:
            if latest_price <= 0:
                raise StaleKlineError(symbol, name, kline_max_date, realtime_trade_date, lag_days, "realtime_price_missing")
            derived_prev_close = latest_price / (1.0 + change_pct / 100.0)
            cache_last_close = float(hist["close"].iloc[-1])
            prev_close_dev_pct = abs(derived_prev_close - cache_last_close) / cache_last_close * 100.0 if cache_last_close > 0 else 100.0
            if prev_close_dev_pct > REALTIME_PREV_CLOSE_TOLERANCE_PCT:
                raise StaleKlineError(
                    symbol, name, kline_max_date, realtime_trade_date, lag_days, "realtime_prev_close_mismatch"
                )
            # 合成当日 bar 仅补价格维度（开=昨收推导值，高/低取昨收与现价的可达边界），
            # 成交量/成交额无真实数据，不伪造——量能类因子继续使用最近一条真实 K 线。
            appended_bar = {
                "date": realtime_trade_date,
                "open": derived_prev_close,
                "high": max(derived_prev_close, latest_price),
                "low": min(derived_prev_close, latest_price),
                "close": latest_price,
                "volume": 0.0,
                "amount": 0.0,
            }

        price_df = (
            hist
            if appended_bar is None
            else pd.concat([hist, pd.DataFrame([appended_bar])], ignore_index=True)
        )
        closes = price_df["close"]
        highs = price_df["high"]
        lows = price_df["low"]

        rank = int(float(row.get("rank") or 0))
        current_close = float(closes.iloc[-1])
        if latest_price <= 0:
            latest_price = current_close
        ma5 = float(closes.tail(5).mean())
        ma10 = float(closes.tail(10).mean())
        ma20 = float(closes.tail(20).mean())
        high20 = float(highs.tail(20).max())
        low20 = float(lows.tail(20).min())
        avg_amount20 = float(hist["amount"].tail(20).mean())
        today_amount = float(hist["amount"].iloc[-1])
        amount_ratio20 = today_amount / avg_amount20 if avg_amount20 > 0 else 0.0
        ret5 = _safe_pct(latest_price - float(closes.iloc[-6]), float(closes.iloc[-6])) if len(closes) > 6 else 0.0
        dist_ma20 = _safe_pct(latest_price - ma20, ma20)
        dist_high20 = _safe_pct(latest_price - high20, high20)
        pullback_from_high20 = _safe_pct(high20 - latest_price, high20)
        swing20 = _safe_pct(high20 - low20, low20)

        pred_max_high_pct = 0.0
        pred_last_close_pct = 0.0
        pred_avg_close_pct = 0.0
        predicted = []
        if cfg.get("use_kronos", True):
            pred = await self.kronos.predict(symbol, lookback=int(cfg["lookback"]), horizon=int(cfg["horizon"]))
            predicted = pred.get("predicted_kline") or []
            if predicted:
                highs = [float(item.get("high", 0.0)) for item in predicted]
                closes = [float(item.get("close", 0.0)) for item in predicted]
                pred_max_high_pct = _safe_pct(max(highs) - current_close, current_close)
                pred_last_close_pct = _safe_pct(closes[-1] - current_close, current_close)
                pred_avg_close_pct = _safe_pct((sum(closes) / len(closes)) - current_close, current_close)

        popularity_score = _clamp(4.8 - max(rank - 1, 0) * 0.19, 0.6, 4.8)
        momentum_score = _clamp(max(change_pct, 0.0) * 0.22, 0.0, 3.4)
        trend_score = 0.0
        trend_score += 0.8 if latest_price >= ma5 else 0.0
        trend_score += 0.9 if latest_price >= ma10 else 0.0
        trend_score += 1.1 if latest_price >= ma20 else 0.0
        trend_score += 0.7 if dist_high20 >= -3.0 else 0.0
        trend_score += _clamp(ret5 * 0.08, -0.4, 0.8)

        liquidity_score = _clamp((amount_ratio20 - 0.8) * 1.35, 0.0, 2.2)
        if avg_amount20 >= 150_000_000:
            liquidity_score += 0.5

        prediction_score = 0.0
        prediction_score += _clamp(pred_max_high_pct * 0.33, -0.6, 2.4)
        prediction_score += _clamp(pred_last_close_pct * 0.28, -0.8, 1.6)
        prediction_score += _clamp(pred_avg_close_pct * 0.24, -0.7, 1.4)

        risk_penalty = 0.0
        if change_pct >= 9.8:
            risk_penalty += min((change_pct - 9.8) * 0.35, 1.4)
        if dist_ma20 >= 12.0:
            risk_penalty += min((dist_ma20 - 12.0) * 0.18, 1.5)
        if pred_last_close_pct < 0:
            risk_penalty += min(abs(pred_last_close_pct) * 0.25, 1.8)
        if latest_price < ma10:
            risk_penalty += 0.8
        if amount_ratio20 < 0.85:
            risk_penalty += 0.6

        raw_score = popularity_score + momentum_score + trend_score + liquidity_score + prediction_score - risk_penalty
        score = round(_clamp(raw_score, 0.0, 20.0), 2)

        tags: list[str] = []
        if rank <= 3:
            tags.append("热度龙头")
        elif rank <= 8:
            tags.append("热度靠前")
        if latest_price >= ma20 and dist_high20 >= -2.5:
            tags.append("强趋势")
        if amount_ratio20 >= 1.3:
            tags.append("量能放大")
        if pred_max_high_pct >= 4.0:
            tags.append("Kronos看多")
        if pred_last_close_pct < 0:
            tags.append("预测回撤")
        if dist_ma20 >= 10.0:
            tags.append("高位偏离")

        analysis_parts = [
            f"热度排名第{max(rank, 0)}",
            f"当日涨幅{change_pct:+.2f}%",
            f"距20日高{dist_high20:+.2f}%",
            f"量额比20日均值{amount_ratio20:.2f}倍",
        ]
        if appended_bar is not None:
            analysis_parts.append(f"当日指标基于实时价补算（K线缓存至{kline_max_date}）")
        if cfg.get("use_kronos", True) and predicted:
            analysis_parts.append(f"Kronos 3日高点{pred_max_high_pct:+.2f}%")
            analysis_parts.append(f"末日收盘{pred_last_close_pct:+.2f}%")

        return {
            "symbol": symbol,
            "name": name,
            "trade_date": str(price_df["date"].iloc[-1])[:10],
            "kline_max_date": kline_max_date,
            "realtime_trade_date": realtime_trade_date,
            "stale_kline": appended_bar is not None,
            "realtime_bar_appended": appended_bar is not None,
            "amount_base_date": kline_max_date,
            "rank": rank,
            "score": score,
            "latest_price": round(latest_price, 3),
            "change_pct": round(change_pct, 2),
            "amount_ratio_20d": round(amount_ratio20, 2),
            "avg_amount_20d": round(avg_amount20, 2),
            "dist_ma20_pct": round(dist_ma20, 2),
            "dist_high20_pct": round(dist_high20, 2),
            "pullback_from_high20_pct": round(pullback_from_high20, 2),
            "ret5_pct": round(ret5, 2),
            "swing20_pct": round(swing20, 2),
            "pred_max_high_pct": round(pred_max_high_pct, 2),
            "pred_last_close_pct": round(pred_last_close_pct, 2),
            "pred_avg_close_pct": round(pred_avg_close_pct, 2),
            "predicted_kline": predicted,
            "base_score": score,
            "tradingagents_bonus": 0.0,
            "tradingagents": {"status": "pending"},
            "score_breakdown": {
                "popularity": round(popularity_score, 2),
                "momentum": round(momentum_score, 2),
                "trend": round(trend_score, 2),
                "liquidity": round(liquidity_score, 2),
                "prediction": round(prediction_score, 2),
                "risk_penalty": round(risk_penalty, 2),
            },
            "tags": tags,
            "analysis": " · ".join(analysis_parts),
        }

    @staticmethod
    def _build_pools(
        entries: list[dict[str, Any]],
        cfg: dict[str, Any],
        *,
        prediction_available: bool = True,
    ) -> dict[str, list[dict[str, Any]]]:
        if not prediction_available:
            # Issue #52：无任何预测分量时，绝对阈值（focus 11.5 / buy 14.5）实际不可达，
            # 改用「排名分位数 + 候选阈值下限」的降级分层，避免重点/买入池静默恒空。
            return HotStockAIService._build_pools_quantile(entries, cfg)
        pools = {POOL_CANDIDATE: [], POOL_FOCUS: [], POOL_BUY: []}
        max_buy = int(cfg["max_buy_pool_size"])
        for item in entries:
            score = float(item.get("score", 0.0))
            if score >= float(cfg["threshold_buy"]):
                if len(pools[POOL_BUY]) < max_buy:
                    item["pool"] = POOL_BUY
                    pools[POOL_BUY].append(item)
                else:
                    item["pool"] = POOL_FOCUS
                    pools[POOL_FOCUS].append(item)
            elif score >= float(cfg["threshold_focus"]):
                item["pool"] = POOL_FOCUS
                pools[POOL_FOCUS].append(item)
            elif score >= float(cfg["threshold_candidate"]):
                item["pool"] = POOL_CANDIDATE
                pools[POOL_CANDIDATE].append(item)
            elif item.get("tradingagents", {}).get("status") == "ok":
                item["pool"] = POOL_CANDIDATE
                pools[POOL_CANDIDATE].append(item)
        return pools

    @staticmethod
    def _build_pools_quantile(entries: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        pools = {POOL_CANDIDATE: [], POOL_FOCUS: [], POOL_BUY: []}
        ordered = sorted(entries, key=lambda item: float(item.get("score", 0.0)), reverse=True)
        total = len(ordered)
        max_buy = int(cfg["max_buy_pool_size"])
        floor = float(cfg["threshold_candidate"])
        # 分位数边界：买入 top 10%（至少 3 只样本才启用，受池容量约束），重点 top 30%。
        buy_take = min(max_buy, max(1, math.ceil(total * 0.10))) if total >= 3 else 0
        focus_end = min(total, max(buy_take + 1, math.ceil(total * 0.30))) if total >= 3 else buy_take
        for idx, item in enumerate(ordered):
            score = float(item.get("score", 0.0))
            if score < floor:
                if item.get("tradingagents", {}).get("status") == "ok":
                    item["pool"] = POOL_CANDIDATE
                    pools[POOL_CANDIDATE].append(item)
                continue
            if idx < buy_take:
                item["pool"] = POOL_BUY
                pools[POOL_BUY].append(item)
            elif idx < focus_end:
                item["pool"] = POOL_FOCUS
                pools[POOL_FOCUS].append(item)
            else:
                item["pool"] = POOL_CANDIDATE
                pools[POOL_CANDIDATE].append(item)
        return pools
