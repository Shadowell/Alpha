"""Backtest helpers used by the custom strategy center."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from app.services.time_utils import now_cn

log = logging.getLogger("backtest")


@dataclass
class BacktestResult:
    strategy: str
    params: dict
    total_signals: int = 0
    wins: int = 0
    losses: int = 0
    total_pnl_pct: float = 0.0
    max_drawdown_pct: float = 0.0
    avg_hold_days: float = 0.0
    hit_rate: float = 0.0
    samples: list[dict] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    generated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "params": self.params,
            "total_signals": self.total_signals,
            "wins": self.wins,
            "losses": self.losses,
            "total_pnl_pct": round(self.total_pnl_pct, 2),
            "max_drawdown_pct": round(self.max_drawdown_pct, 2),
            "avg_hold_days": round(self.avg_hold_days, 2),
            "hit_rate": round(self.hit_rate, 2),
            "samples": self.samples[:50],  # 前端只展示 50 个样本
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "generated_at": self.generated_at,
        }


class BacktestLab:
    """策略回测实验室 — 当前实现"缩量启动"策略。

    规则：
    - 每天把 T 日作为锚点，取 T 前 25 日横盘窗口 + T 日判定突破
    - 若满足"缩量启动 + 放量涨停"形态，作为一次买入信号
    - 按 hold_days (默认 3 天) 或 tp/sl 优先触发，计算收益
    """

    def __init__(self, kline_store: Any, name_lookup=None) -> None:
        self.store = kline_store
        self._name_lookup = name_lookup
        self._running = False
        self._last_result: dict | None = None

    def get_snapshot(self) -> dict | None:
        return self._last_result

    def _load_symbol_name_map(self) -> dict[str, str]:
        loader = getattr(self.store, "load_symbol_names", None)
        if not callable(loader):
            return {}
        try:
            loaded = loader()
            return dict(loaded) if isinstance(loaded, dict) else {}
        except Exception as exc:  # noqa: BLE001
            log.debug("backtest bulk load_symbol_names failed: %s", exc)
            return {}

    def _resolve_name(self, sym: str, name_map: dict[str, str]) -> str:
        name = name_map.get(sym)
        if name is not None:
            return name
        if self._name_lookup is not None:
            try:
                return self._name_lookup(sym) or ""
            except Exception as exc:  # noqa: BLE001
                log.debug("name lookup %s failed: %s", sym, exc)
        return ""

    def _fetch_kline_map(
        self,
        symbols: list[str],
        days: int,
        *,
        use_symbol_filter: bool,
    ) -> dict[str, list[dict[str, Any]]]:
        batch_loader = getattr(self.store, "get_kline_batch", None)
        if callable(batch_loader):
            return batch_loader(
                days=days,
                symbols=symbols if use_symbol_filter else None,
            )
        return {sym: self.store.get_kline(sym, days=days) for sym in symbols}

    async def run(
        self,
        lookback_days: int = 25,
        hold_days: int = 3,
        tp_pct: float = 8.0,
        sl_pct: float = -5.0,
        amp_threshold: float = 0.20,
        vol_cv_threshold: float = 0.40,
        vol_spike_ratio: float = 3.0,
        require_limit_up: bool = True,
        limit: int | None = None,
    ) -> dict:
        import statistics as _st
        from app.services.quiet_breakout_scanner import _limit_pct, _is_a_main

        self._running = True
        t0 = time.perf_counter()
        try:
            def _run_sync() -> list[dict]:
                all_symbols = [s for s in self.store.get_all_symbols() if _is_a_main(s)]
                use_filter = bool(limit and limit > 0)
                symbols = all_symbols[:limit] if use_filter and limit else all_symbols
                if not symbols:
                    return []

                name_map = self._load_symbol_name_map()
                kline_map = self._fetch_kline_map(
                    symbols,
                    days=365,
                    use_symbol_filter=use_filter,
                )

                n = lookback_days
                min_len = n + hold_days + 2
                all_samples: list[dict] = []

                for sym in symbols:
                    try:
                        rows = kline_map.get(sym)
                        if not rows or len(rows) < min_len:
                            continue
                        name = self._resolve_name(sym, name_map)
                        lim_threshold = _limit_pct(sym, name) * 100.0 - 0.3

                        opens = [float(r["open"]) for r in rows]
                        highs = [float(r["high"]) for r in rows]
                        lows = [float(r["low"]) for r in rows]
                        closes = [float(r["close"]) for r in rows]
                        vols = [float(r["volume"]) for r in rows]
                        dates = [str(r.get("date", "")) for r in rows]
                        row_len = len(rows)

                        for anchor in range(n, row_len - hold_days):
                            prev_c = closes[anchor - 1]
                            tc = closes[anchor]
                            tv = vols[anchor]
                            if prev_c <= 0 or tc <= 0 or tv <= 0:
                                continue
                            chg = (tc / prev_c - 1.0) * 100.0
                            is_lu = chg >= lim_threshold
                            if require_limit_up and not is_lu:
                                continue

                            w_start = anchor - n
                            w_vols = vols[w_start:anchor]
                            mean_v = sum(w_vols) / n
                            if mean_v <= 0:
                                continue
                            spike = tv / mean_v
                            if spike < vol_spike_ratio:
                                continue

                            w_closes = closes[w_start:anchor]
                            if min(w_closes) <= 0:
                                continue
                            mean_c = sum(w_closes) / n
                            w_highs = highs[w_start:anchor]
                            w_lows = lows[w_start:anchor]
                            amp = (max(w_highs) - min(w_lows)) / mean_c
                            if amp > amp_threshold:
                                continue

                            vol_cv = _st.pstdev(w_vols) / mean_v
                            if vol_cv > vol_cv_threshold:
                                continue

                            # 模拟：次日开盘买入，hold_days 后收盘卖出，期间先触发 tp/sl
                            entry_price = opens[anchor + 1]
                            if entry_price <= 0:
                                continue
                            exit_price = None
                            exit_day = None
                            exit_reason = "hold_end"
                            for h in range(1, hold_days + 1):
                                idx = anchor + h
                                if idx >= row_len:
                                    break
                                if (highs[idx] - entry_price) / entry_price * 100 >= tp_pct:
                                    exit_price = entry_price * (1 + tp_pct / 100)
                                    exit_day = h
                                    exit_reason = "tp"
                                    break
                                if (lows[idx] - entry_price) / entry_price * 100 <= sl_pct:
                                    exit_price = entry_price * (1 + sl_pct / 100)
                                    exit_day = h
                                    exit_reason = "sl"
                                    break
                                if h == hold_days:
                                    exit_price = closes[idx]
                                    exit_day = h
                                    exit_reason = "hold_end"
                            if exit_price is None or exit_day is None:
                                continue
                            pnl_pct = (exit_price - entry_price) / entry_price * 100.0
                            all_samples.append({
                                "symbol": sym,
                                "name": name,
                                "signal_date": dates[anchor],
                                "entry_date": dates[anchor + 1],
                                "exit_date": dates[anchor + exit_day],
                                "entry_price": round(entry_price, 3),
                                "exit_price": round(exit_price, 3),
                                "hold_days": exit_day,
                                "pnl_pct": round(pnl_pct, 2),
                                "reason": exit_reason,
                                "vol_spike": round(spike, 2),
                                "vol_cv": round(vol_cv, 3),
                                "amp_pct": round(amp * 100, 2),
                                "is_limit_up": bool(is_lu),
                            })
                    except Exception as exc:  # noqa: BLE001 — 单只股票回测失败跳过
                        log.debug("backtest %s failed: %s", sym, exc)
                        continue
                return all_samples

            samples = await asyncio.to_thread(_run_sync)

            # 汇总统计
            wins = [s for s in samples if s["pnl_pct"] > 0]
            losses = [s for s in samples if s["pnl_pct"] <= 0]
            total_pnl = sum(s["pnl_pct"] for s in samples)
            avg_hold = sum(s["hold_days"] for s in samples) / max(len(samples), 1)
            hit_rate = len(wins) / max(len(samples), 1) * 100
            # 最大回撤（按 cumulative pnl）
            sorted_samples = sorted(samples, key=lambda x: x["signal_date"])
            cum = 0.0
            peak = 0.0
            mdd = 0.0
            for s in sorted_samples:
                cum += s["pnl_pct"]
                peak = max(peak, cum)
                mdd = min(mdd, cum - peak)

            sorted_samples.sort(key=lambda x: x["pnl_pct"], reverse=True)

            result = BacktestResult(
                strategy="quiet_breakout",
                params={
                    "lookback_days": lookback_days,
                    "hold_days": hold_days,
                    "tp_pct": tp_pct,
                    "sl_pct": sl_pct,
                    "amp_threshold": amp_threshold,
                    "vol_cv_threshold": vol_cv_threshold,
                    "vol_spike_ratio": vol_spike_ratio,
                    "require_limit_up": require_limit_up,
                },
                total_signals=len(samples),
                wins=len(wins),
                losses=len(losses),
                total_pnl_pct=total_pnl,
                max_drawdown_pct=mdd,
                avg_hold_days=avg_hold,
                hit_rate=hit_rate,
                samples=sorted_samples,
                elapsed_seconds=time.perf_counter() - t0,
                generated_at=now_cn().isoformat(timespec="seconds"),
            )
            self._last_result = result.to_dict()
            return self._last_result
        finally:
            self._running = False

    async def run_custom_strategy(
        self,
        strategy: Any,  # app.services.custom_strategy.CustomStrategy
        *,
        lookback_anchor_margin: int = 30,
        hold_days: int = 3,
        tp_pct: float = 8.0,
        sl_pct: float = -5.0,
        history_days: int = 220,
        limit: int | None = None,
    ) -> dict:
        """用自定义策略规则做历史 T 日信号回测。

        对每只股票：在最近 `history_days` 天内，把每个可取的 T 日当作锚点，用策略的 enabled 规则
        在 T 日及之前的 K 线（截断到 T 日为止）评估；全通过视为一次买入信号；次日开盘进场，
        按 hold_days / tp / sl 退出。
        """
        from app.services.custom_strategy import (
            _RULE_COST_TIER,
            _is_a_main as _is_a_main_fn,
        )
        from app.services.strategy_rules import RULE_REGISTRY as _REG, RuleContext as _RC

        self._running = True
        t0 = time.perf_counter()
        try:
            enabled_refs = [r for r in strategy.rules if r.enabled and r.rule_code in _REG]
            if not enabled_refs:
                result = BacktestResult(
                    strategy=f"custom:{strategy.id}",
                    params={"name": strategy.name, "hold_days": hold_days, "tp_pct": tp_pct, "sl_pct": sl_pct},
                    generated_at=now_cn().isoformat(timespec="seconds"),
                )
                self._last_result = result.to_dict()
                return self._last_result

            # 需要的最小 K 线窗口 = max(rule.min_kline_days) + hold_days + 1（次日进场）+ 余量
            min_needed = max((_REG[r.rule_code].min_kline_days for r in enabled_refs), default=30)
            window = max(min_needed, lookback_anchor_margin) + 5
            need_days = min(history_days + window + hold_days + 3, 365)

            # 按计算开销分层：symbol 级静态过滤（exclude_boards）每只股仅判一次；
            # O(1) 当日规则仅切 2 根 K 线快速剪枝；通过后再做全窗口规则评估。
            static_rules = [
                (r, _REG[r.rule_code])
                for r in enabled_refs
                if r.rule_code == "exclude_boards"
            ]
            fast_rules = [
                (r, _REG[r.rule_code])
                for r in enabled_refs
                if r.rule_code in {"price_range", "limit_up_today", "change_pct_today_range"}
            ]
            window_rules = sorted(
                [
                    (r, _REG[r.rule_code])
                    for r in enabled_refs
                    if r.rule_code
                    not in {"exclude_boards", "price_range", "limit_up_today", "change_pct_today_range"}
                ],
                key=lambda item: _RULE_COST_TIER.get(item[0].rule_code, 3),
            )

            def _run_custom_sync() -> list[dict]:
                all_symbols = [s for s in self.store.get_all_symbols() if _is_a_main_fn(s)]
                use_filter = bool(limit and limit > 0)
                symbols = all_symbols[:limit] if use_filter and limit else all_symbols
                if not symbols:
                    return []

                name_map = self._load_symbol_name_map()
                kline_map = self._fetch_kline_map(
                    symbols,
                    days=need_days,
                    use_symbol_filter=use_filter,
                )

                all_samples: list[dict] = []
                min_len = window + hold_days + 2
                for sym in symbols:
                    try:
                        rows = kline_map.get(sym)
                        if not rows or len(rows) < min_len:
                            continue
                        name = self._resolve_name(sym, name_map)

                        if static_rules:
                            static_ctx = _RC(symbol=sym, name=name, kline=rows[:1])
                            if any(
                                not spec.evaluate(static_ctx, ref.params).passed
                                for ref, spec in static_rules
                            ):
                                continue

                        row_len = len(rows)
                        start_anchor = max(window, row_len - history_days)
                        for anchor in range(start_anchor, row_len - hold_days - 1):
                            trade_date = str(rows[anchor].get("date") or "")
                            if fast_rules:
                                short_ctx = _RC(
                                    symbol=sym,
                                    name=name,
                                    kline=rows[max(0, anchor - 1) : anchor + 1],
                                    trade_date=trade_date,
                                )
                                if any(
                                    not spec.evaluate(short_ctx, ref.params).passed
                                    for ref, spec in fast_rules
                                ):
                                    continue

                            if window_rules:
                                ctx = _RC(
                                    symbol=sym,
                                    name=name,
                                    kline=rows[: anchor + 1],  # 包含 T 日
                                    trade_date=trade_date,
                                )
                                if any(
                                    not spec.evaluate(ctx, ref.params).passed
                                    for ref, spec in window_rules
                                ):
                                    continue

                            entry_bar = rows[anchor + 1]
                            entry_price = float(entry_bar.get("open") or 0)
                            if entry_price <= 0:
                                continue
                            exit_price: float | None = None
                            exit_day: int | None = None
                            exit_reason = "hold_end"
                            for h in range(1, hold_days + 1):
                                idx = anchor + h
                                if idx >= row_len:
                                    break
                                bar = rows[idx]
                                high = float(bar.get("high") or 0)
                                low = float(bar.get("low") or 0)
                                close_b = float(bar.get("close") or 0)
                                if high > 0 and (high - entry_price) / entry_price * 100 >= tp_pct:
                                    exit_price = entry_price * (1 + tp_pct / 100)
                                    exit_day = h
                                    exit_reason = "tp"
                                    break
                                if low > 0 and (low - entry_price) / entry_price * 100 <= sl_pct:
                                    exit_price = entry_price * (1 + sl_pct / 100)
                                    exit_day = h
                                    exit_reason = "sl"
                                    break
                                if h == hold_days and close_b > 0:
                                    exit_price = close_b
                                    exit_day = h
                                    exit_reason = "hold_end"
                            if exit_price is None or exit_day is None:
                                continue
                            pnl_pct = (exit_price - entry_price) / entry_price * 100.0
                            all_samples.append({
                                "symbol": sym,
                                "name": name,
                                "signal_date": trade_date,
                                "entry_date": str(rows[anchor + 1].get("date", "")),
                                "exit_date": str(rows[anchor + exit_day].get("date", "")),
                                "entry_price": round(entry_price, 3),
                                "exit_price": round(exit_price, 3),
                                "hold_days": exit_day,
                                "pnl_pct": round(pnl_pct, 2),
                                "reason": exit_reason,
                            })
                    except Exception as exc:  # noqa: BLE001 — 单只股票回测失败跳过
                        log.debug("custom backtest %s failed: %s", sym, exc)
                        continue
                return all_samples

            samples = await asyncio.to_thread(_run_custom_sync)

            wins = [s for s in samples if s["pnl_pct"] > 0]
            losses = [s for s in samples if s["pnl_pct"] <= 0]
            total_pnl = sum(s["pnl_pct"] for s in samples)
            avg_hold = sum(s["hold_days"] for s in samples) / max(len(samples), 1)
            hit_rate = len(wins) / max(len(samples), 1) * 100
            sorted_samples = sorted(samples, key=lambda x: x["signal_date"])
            cum = 0.0
            peak = 0.0
            mdd = 0.0
            for s in sorted_samples:
                cum += s["pnl_pct"]
                peak = max(peak, cum)
                mdd = min(mdd, cum - peak)
            sorted_samples.sort(key=lambda x: x["pnl_pct"], reverse=True)

            result = BacktestResult(
                strategy=f"custom:{strategy.id}",
                params={
                    "strategy_id": strategy.id,
                    "strategy_name": strategy.name,
                    "rules_count": len(enabled_refs),
                    "history_days": history_days,
                    "hold_days": hold_days,
                    "tp_pct": tp_pct,
                    "sl_pct": sl_pct,
                },
                total_signals=len(samples),
                wins=len(wins),
                losses=len(losses),
                total_pnl_pct=total_pnl,
                max_drawdown_pct=mdd,
                avg_hold_days=avg_hold,
                hit_rate=hit_rate,
                samples=sorted_samples,
                elapsed_seconds=time.perf_counter() - t0,
                generated_at=now_cn().isoformat(timespec="seconds"),
            )
            return result.to_dict()
        finally:
            self._running = False
