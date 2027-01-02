"""自定义策略 · 数据模型 / 扫描器 / 内置预设。

设计原则：
- 策略 = (元数据) + (规则列表)，其中每条规则引用 `strategy_rules.RULE_REGISTRY` 中的 code 并带独立参数覆盖。
- 扫描：AND 模式。所有 enabled=True 的规则必须通过；任何一条不过则丢弃。
- 综合分 composite_score：命中规则数 × 10 + 辅助分（放量倍数 / 箱体紧密度 / 涨停加分）。
- 与现有 `QuietBreakoutScanner` 并存：前端"策略中心"走本模块；`/api/strategy/quiet-breakout` 老接口后续通过适配器转发。
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.services.strategy_rules import (
    RULE_REGISTRY,
    RuleContext,
    RuleSpec,
)
from app.services.time_utils import now_cn

log = logging.getLogger("custom_strategy")

# AND 模式短路评估开销分层：优先跑 O(1) 过滤规则快速剪枝，最后跑含 pstdev 的重规则；
# 输出 rule_hits 仍严格保持原策略定义顺序，保证结果与分数 100% 等价。
_RULE_COST_TIER: dict[str, int] = {
    "exclude_boards": 0,
    "price_range": 0,
    "limit_up_today": 0,
    "change_pct_today_range": 0,
    "ma_above": 1,
    "ma_bull_stack": 1,
    "break_prior_high": 1,
    "below_prior_high": 1,
    "drawdown_from_high": 1,
    "volume_spike_today": 1,
    "box_consolidation": 1,
    "volume_shrink": 2,
}

# #53：概念标签提供器 — 输入命中 symbol 集合，返回 {symbol: [tag dict]}；
# tag dict 结构与系统候选 concept_tags 同源（concept_engine.build_top_tags）。
ConceptTagger = Callable[[set[str]], Awaitable[dict[str, list[dict[str, Any]]]]]


# ─────────────────────────────── 数据模型 ───────────────────────────────


@dataclass
class StrategyRuleRef:
    """策略内一条规则引用。"""

    rule_code: str
    enabled: bool = True
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"rule_code": self.rule_code, "enabled": self.enabled, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StrategyRuleRef:
        return cls(
            rule_code=str(data.get("rule_code", "")),
            enabled=bool(data.get("enabled", True)),
            params=dict(data.get("params", {}) or {}),
        )


@dataclass
class CustomStrategy:
    """用户定义的选股策略。"""

    id: str
    name: str
    description: str
    rules: list[StrategyRuleRef]
    is_builtin: bool = False
    is_default: bool = False
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "is_builtin": self.is_builtin,
            "is_default": self.is_default,
            "rules": [r.to_dict() for r in self.rules],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CustomStrategy:
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex),
            name=str(data.get("name", "未命名策略")),
            description=str(data.get("description", "")),
            is_builtin=bool(data.get("is_builtin", False)),
            is_default=bool(data.get("is_default", False)),
            rules=[StrategyRuleRef.from_dict(r) for r in (data.get("rules") or [])],
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
        )

    def enabled_rules(self) -> list[StrategyRuleRef]:
        return [r for r in self.rules if r.enabled and r.rule_code in RULE_REGISTRY]


# ─────────────────────────────── 扫描结果 ───────────────────────────────


@dataclass
class StrategyHit:
    symbol: str
    name: str
    trade_date: str
    close: float
    prev_close: float
    change_pct: float
    composite_score: float
    rule_hits: list[dict[str, Any]]   # [{code, title, passed, label, metric, detail}]
    # #53：与系统候选同源的概念标签（name/color/heat/change_pct/limit_up_count...）；
    # 无法取到概念数据时保持空列表，前端按「未带标签」优雅降级。
    concept_tags: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "trade_date": self.trade_date,
            "close": round(self.close, 2),
            "prev_close": round(self.prev_close, 2),
            "change_pct": round(self.change_pct, 2),
            "composite_score": round(self.composite_score, 2),
            "rule_hits": self.rule_hits,
            "concept_tags": self.concept_tags,
        }


# ─────────────────────────────── 内置策略 ───────────────────────────────


def _builtin_strategies_seed() -> list[CustomStrategy]:
    """系统预置的 3 条策略（id 固定，方便幂等写入）。"""
    ts = now_cn().isoformat(timespec="seconds")
    return [
        CustomStrategy(
            id="builtin_quiet_breakout",
            name="缩量启动（内置）",
            description="前 N 天缩量横盘 + 今日放量涨停。适合捕捉底部首板启动。",
            is_builtin=True,
            is_default=True,
            created_at=ts,
            updated_at=ts,
            rules=[
                StrategyRuleRef("exclude_boards", True, {"exclude_st": True, "exclude_bse": True}),
                StrategyRuleRef("price_range", True, {"min": 3.0, "max": 60.0}),
                StrategyRuleRef("box_consolidation", True, {"lookback": 25, "max_amp_pct": 20.0}),
                StrategyRuleRef("volume_shrink", True, {"lookback": 25, "max_cv": 0.40}),
                StrategyRuleRef("volume_spike_today", True, {"lookback": 25, "min_ratio": 3.0}),
                StrategyRuleRef("limit_up_today", True, {"tolerance": 0.3}),
            ],
        ),
        CustomStrategy(
            id="builtin_adjustment_box",
            name="调整期横盘（内置）",
            description="缩量 + 箱体窄幅 + 未破前高，用于发现调整末期。",
            is_builtin=True,
            created_at=ts,
            updated_at=ts,
            rules=[
                StrategyRuleRef("exclude_boards", True, {"exclude_st": True, "exclude_gem": True, "exclude_star": True, "exclude_bse": True}),
                StrategyRuleRef("price_range", True, {"min": 5.0, "max": 80.0}),
                StrategyRuleRef("box_consolidation", True, {"lookback": 20, "max_amp_pct": 18.0}),
                StrategyRuleRef("volume_shrink", True, {"lookback": 20, "max_cv": 0.55}),
                StrategyRuleRef("below_prior_high", True, {"lookback": 20, "buffer": 0.995}),
                StrategyRuleRef("drawdown_from_high", True, {"lookback": 60, "min_pct": 5.0, "max_pct": 25.0}),
            ],
        ),
        CustomStrategy(
            id="builtin_breakout_volume",
            name="放量突破前高（内置）",
            description="均线多头 + 收盘突破 N 日前高 + 放量放大。适合强势趋势跟进。",
            is_builtin=True,
            created_at=ts,
            updated_at=ts,
            rules=[
                StrategyRuleRef("exclude_boards", True, {"exclude_st": True, "exclude_bse": True}),
                StrategyRuleRef("price_range", True, {"min": 5.0, "max": 80.0}),
                StrategyRuleRef("ma_bull_stack", True, {"periods": "5,10,20"}),
                StrategyRuleRef("break_prior_high", True, {"lookback": 30, "buffer": 1.000}),
                StrategyRuleRef("volume_spike_today", True, {"lookback": 20, "min_ratio": 1.8}),
                StrategyRuleRef("change_pct_today_range", True, {"min": 3.0, "max": 9.5}),
            ],
        ),
    ]


BUILTIN_STRATEGIES: list[CustomStrategy] = _builtin_strategies_seed()


# ─────────────────────────────── 扫描器 ───────────────────────────────


def _is_a_main(symbol: str) -> bool:
    s = (symbol or "").strip()
    if len(s) != 6:
        return False
    return s[:2] in ("00", "30", "60", "68")


def _compute_score(rule_hits: list[dict[str, Any]]) -> float:
    """综合分：命中规则数 × 10 + 辅助加分（放量/箱体紧凑/涨停）。"""
    passed = [h for h in rule_hits if h.get("passed")]
    base = len(passed) * 10.0
    bonus = 0.0
    for h in passed:
        code = h.get("code", "")
        m = h.get("metric")
        if m is None:
            continue
        if code == "volume_spike_today":
            bonus += min(float(m) * 1.5, 30.0)
        elif code == "box_consolidation":
            bonus += max(0.0, 20.0 - float(m)) * 0.3
        elif code == "volume_shrink":
            bonus += max(0.0, (0.6 - float(m))) * 20.0
        elif code == "limit_up_today":
            bonus += 8.0
        elif code == "break_prior_high":
            bonus += (float(m) - 1.0) * 100.0 if float(m) > 1.0 else 0.0
    return base + bonus


class CustomStrategyScanner:
    """对全 A 股 K 线库按策略规则筛选，并把最新快照按策略持久化。"""

    _SNAPSHOT_KEY_PREFIX = "custom_strategy_scan:"

    def __init__(
        self,
        kline_store: Any,
        name_lookup=None,
        state_store: Any | None = None,
        concept_tagger: ConceptTagger | None = None,
    ) -> None:
        self.store = kline_store
        self._name_lookup = name_lookup
        self._state_store = state_store
        # #53：可选概念标签提供器；未注入或取数失败时命中保持空标签，前端优雅降级。
        self._concept_tagger = concept_tagger
        self._lock = asyncio.Lock()
        self._last_snapshots: dict[str, dict[str, Any]] = {}  # strategy_id -> payload
        self._running_strategies: set[str] = set()

    def _snapshot_key(self, strategy_id: str) -> str:
        return f"{self._SNAPSHOT_KEY_PREFIX}{strategy_id}"

    def _latest_data_date(self) -> str:
        try:
            return str(self.store.get_stats().get("max_date") or "")
        except Exception as exc:  # noqa: BLE001 — stale 标记失败不应影响返回可用快照
            log.debug("latest scan data date unavailable: %s", exc)
            return ""

    def _load_symbol_name_map(self) -> dict[str, str]:
        loader = getattr(self.store, "load_symbol_names", None)
        if not callable(loader):
            return {}
        try:
            loaded = loader()
            return dict(loaded) if isinstance(loaded, dict) else {}
        except Exception as exc:  # noqa: BLE001
            log.debug("bulk load_symbol_names failed: %s", exc)
            return {}

    def _fetch_kline_map(
        self,
        symbols: list[str],
        need_days: int,
        *,
        use_symbol_filter: bool,
    ) -> dict[str, list[dict[str, Any]]]:
        batch_loader = getattr(self.store, "get_kline_batch", None)
        if callable(batch_loader):
            return batch_loader(
                days=need_days,
                symbols=symbols if use_symbol_filter else None,
            )
        return {sym: self.store.get_kline(sym, days=need_days) for sym in symbols}

    def _decorate_snapshot(
        self,
        payload: dict[str, Any],
        *,
        latest_date: str | None = None,
    ) -> dict[str, Any]:
        decorated = dict(payload)
        resolved_latest = (
            self._latest_data_date() if latest_date is None else latest_date
        )
        snapshot_date = str(decorated.get("data_date") or "")
        decorated["latest_data_date"] = resolved_latest
        decorated["stale"] = bool(
            resolved_latest and snapshot_date and resolved_latest != snapshot_date
        )
        return decorated

    def get_last_snapshot(self, strategy_id: str) -> dict[str, Any] | None:
        cached = self._last_snapshots.get(strategy_id)
        if cached is not None:
            return self._decorate_snapshot(cached)
        if self._state_store is None:
            return None
        try:
            stored = self._state_store.get_kv(self._snapshot_key(strategy_id))
        except Exception as exc:  # noqa: BLE001 — 存储不可用时按未扫描处理
            log.warning("load custom strategy snapshot id=%s failed: %s", strategy_id, exc)
            return None
        if isinstance(stored, dict):
            self._last_snapshots[strategy_id] = stored
            return self._decorate_snapshot(stored)
        return None

    def is_running(self, strategy_id: str) -> bool:
        return strategy_id in self._running_strategies

    def _persist_snapshot(self, strategy_id: str, payload: dict[str, Any]) -> None:
        self._last_snapshots[strategy_id] = payload
        if self._state_store is None:
            return
        try:
            self._state_store.set_kv(self._snapshot_key(strategy_id), payload)
        except Exception as exc:  # noqa: BLE001 — 持久化失败不推翻本次扫描结果
            log.warning("persist custom strategy snapshot id=%s failed: %s", strategy_id, exc)

    async def _attach_concept_tags(self, hits: list[StrategyHit]) -> None:
        """#53：为命中结果附带概念标签（复用系统候选的概念热度来源）。

        任何失败（概念源不可用、超时、返回结构异常）都只降级为空标签，
        绝不阻断扫描主流程，也不向调用方泄漏上游错误细节。
        """
        if self._concept_tagger is None or not hits:
            return
        try:
            symbols = {h.symbol for h in hits}
            tag_map = await self._concept_tagger(symbols)
        except Exception as exc:  # noqa: BLE001 — 概念标签缺失仅降级，不影响扫描结果
            log.warning("attach concept tags skipped: %s", type(exc).__name__)
            return
        if not isinstance(tag_map, dict):
            return
        for hit in hits:
            raw_tags = tag_map.get(hit.symbol) or []
            if isinstance(raw_tags, list):
                hit.concept_tags = [dict(t) for t in raw_tags if isinstance(t, dict)]

    async def scan(
        self,
        strategy: CustomStrategy,
        *,
        limit: int | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        if strategy.id in self._running_strategies:
            raise RuntimeError("该策略扫描正在进行中")
        self._running_strategies.add(strategy.id)
        try:
            async with self._lock:
                return await self._scan_impl(strategy, limit, job_id)
        finally:
            self._running_strategies.discard(strategy.id)

    async def _scan_impl(
        self,
        strategy: CustomStrategy,
        limit: int | None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        enabled_refs = strategy.enabled_rules()
        if not enabled_refs:
            latest_date = await asyncio.to_thread(self._latest_data_date)
            payload = {
                "strategy_id": strategy.id,
                "strategy_name": strategy.name,
                "generated_at": now_cn().isoformat(timespec="seconds"),
                "data_date": latest_date,
                "job_id": job_id,
                "rules": [ref.to_dict() for ref in strategy.rules],
                "total_scanned": 0,
                "total_hits": 0,
                "elapsed_seconds": 0.0,
                "hits": [],
                "rules_count": 0,
                "running": False,
                "message": "未勾选任何规则",
            }
            self._persist_snapshot(strategy.id, payload)
            return self._decorate_snapshot(payload, latest_date=latest_date)

        # 计算需要的 K 线天数
        need_days = (
            max((RULE_REGISTRY[r.rule_code].min_kline_days for r in enabled_refs), default=30)
            + 5
        )
        need_days = max(need_days, 30)

        plan: list[tuple[int, StrategyRuleRef, RuleSpec]] = []
        for idx, ref in enumerate(enabled_refs):
            spec = RULE_REGISTRY.get(ref.rule_code)
            if spec is not None:
                plan.append((idx, ref, spec))
        eval_order = sorted(
            plan,
            key=lambda item: (_RULE_COST_TIER.get(item[1].rule_code, 3), item[0]),
        )
        min_required_bars = max((spec.min_kline_days for _, _, spec in plan), default=1)
        rules_count = len(plan)

        def _run_scan_sync() -> tuple[list[StrategyHit], int, str]:
            latest_date = self._latest_data_date()
            all_symbols = [s for s in self.store.get_all_symbols() if _is_a_main(s)]
            use_filter = bool(limit and limit > 0)
            symbols = all_symbols[:limit] if use_filter and limit else all_symbols
            if not symbols or rules_count == 0:
                return [], len(symbols), latest_date

            # 一次性批量加载名称映射与近 N 日 K 线，彻底消除 5,045 次逐股回退查库。
            name_map = self._load_symbol_name_map()
            kline_map = self._fetch_kline_map(
                symbols,
                need_days,
                use_symbol_filter=use_filter,
            )

            name_lookup = self._name_lookup
            matched: list[StrategyHit] = []
            for sym in symbols:
                try:
                    rows = kline_map.get(sym)
                    if not rows or len(rows) < min_required_bars:
                        continue
                    name = name_map.get(sym)
                    if name is None:
                        if name_lookup is not None:
                            try:
                                name = name_lookup(sym) or ""
                            except Exception:
                                name = ""
                        else:
                            name = ""
                    today = rows[-1]
                    trade_date = str(today.get("date") or "")
                    ctx = RuleContext(
                        symbol=sym,
                        name=name,
                        kline=rows,
                        trade_date=trade_date,
                    )
                    ordered_hits: list[dict[str, Any] | None] = [None] * rules_count
                    passed_all = True
                    for orig_idx, ref, spec in eval_order:
                        res = spec.evaluate(ctx, ref.params)
                        if not res.passed:
                            passed_all = False
                            break
                        ordered_hits[orig_idx] = {
                            "code": spec.code,
                            "title": spec.title,
                            "passed": True,
                            "label": res.label,
                            "metric": res.metric,
                            "detail": res.detail,
                        }
                    if not passed_all:
                        continue
                    rule_hits = [h for h in ordered_hits if h is not None]
                    if not rule_hits:
                        continue
                    prev = rows[-2] if len(rows) >= 2 else today
                    prev_close = float(prev.get("close") or 0)
                    close = float(today.get("close") or 0)
                    chg = ((close / prev_close) - 1.0) * 100.0 if prev_close > 0 else 0.0
                    matched.append(
                        StrategyHit(
                            symbol=sym,
                            name=name,
                            trade_date=trade_date,
                            close=close,
                            prev_close=prev_close,
                            change_pct=chg,
                            composite_score=_compute_score(rule_hits),
                            rule_hits=rule_hits,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    log.debug("scan %s failed: %s", sym, exc)
                    continue

            return matched, len(symbols), latest_date

        hits, total_scanned, latest_date = await asyncio.to_thread(_run_scan_sync)

        hits.sort(key=lambda h: (-h.composite_score, -abs(h.change_pct)))
        await self._attach_concept_tags(hits)
        data_dates = [h.trade_date for h in hits if h.trade_date]
        payload = {
            "strategy_id": strategy.id,
            "strategy_name": strategy.name,
            "generated_at": now_cn().isoformat(timespec="seconds"),
            "data_date": latest_date,
            "latest_hit_date": max(data_dates) if data_dates else "",
            "job_id": job_id,
            "rules": [ref.to_dict() for ref in strategy.rules],
            "total_scanned": total_scanned,
            "total_hits": len(hits),
            "elapsed_seconds": round(time.perf_counter() - t0, 4),
            "rules_count": len(enabled_refs),
            "hits": [h.to_dict() for h in hits],
            "running": False,
        }
        self._persist_snapshot(strategy.id, payload)
        log.info(
            "custom_strategy scan id=%s name=%s scanned=%d hits=%d elapsed=%.3fs",
            strategy.id,
            strategy.name,
            total_scanned,
            len(hits),
            payload["elapsed_seconds"],
        )
        return self._decorate_snapshot(payload, latest_date=latest_date)
