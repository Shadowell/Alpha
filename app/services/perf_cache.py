"""轻量线程安全 TTL + LRU + Single-Flight 进程内内存缓存底座。

供 ``kline_store`` / ``dashboard`` / ``market_enrichment`` 等热点只读路径复用：
- O(1) LRU 淘汰（基于 ``collections.OrderedDict``）；
- 单调时钟 TTL 过期（不受系统校时影响）；
- Single-Flight 防缓存击穿（同键并发未命中仅执行一次 ``factory``，其余等待复用结果）；
- 失效代数隔离：若在 ``factory`` 执行期间发生 ``invalidate`` / ``invalidate_prefix`` / ``clear``，
  该次过期的在途计算结果绝不会回填污染缓存，且后续请求立刻开启新航班读取最新数据。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

T = TypeVar("T")

_MISSING = object()


@dataclass(slots=True)
class _CacheEntry:
    value: Any
    expires_at: float


@dataclass(slots=True)
class _InFlight:
    owner_thread: int
    event: threading.Event = field(default_factory=threading.Event)
    value: Any = None
    error: BaseException | None = None
    invalidated: bool = False


def _matches_prefix(key: Any, prefix: str | tuple[Any, ...]) -> bool:
    if isinstance(prefix, str):
        return isinstance(key, str) and key.startswith(prefix)
    if isinstance(prefix, tuple):
        return (
            isinstance(key, tuple)
            and len(key) >= len(prefix)
            and key[: len(prefix)] == prefix
        )
    return bool(key == prefix)


class TTLCache:
    """线程安全 TTL + LRU + Single-Flight 内存缓存。"""

    def __init__(
        self,
        maxsize: int = 2048,
        default_ttl: float = 30.0,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if maxsize <= 0:
            raise ValueError("maxsize must be positive")
        if default_ttl < 0:
            raise ValueError("default_ttl must be non-negative")
        self._maxsize = int(maxsize)
        self._default_ttl = float(default_ttl)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: OrderedDict[Any, _CacheEntry] = OrderedDict()
        self._inflight: dict[Any, _InFlight] = {}

        # 运行指标
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._invalidations = 0
        self._inflight_waits = 0

    def _evict_expired_locked(self, now: float) -> None:
        expired_keys = [
            key for key, entry in self._entries.items() if entry.expires_at <= now
        ]
        for key in expired_keys:
            self._entries.pop(key, None)

    def _put_locked(self, key: Any, value: Any, ttl: float, now: float) -> None:
        if ttl <= 0:
            self._entries.pop(key, None)
            return
        expires_at = now + ttl
        if key in self._entries:
            self._entries.move_to_end(key)
            self._entries[key] = _CacheEntry(value=value, expires_at=expires_at)
            return
        if len(self._entries) >= self._maxsize:
            self._evict_expired_locked(now)
        while len(self._entries) >= self._maxsize:
            self._entries.popitem(last=False)
            self._evictions += 1
        self._entries[key] = _CacheEntry(value=value, expires_at=expires_at)

    def get(self, key: Any, default: Any = None) -> Any:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return default
            if entry.expires_at <= now:
                self._entries.pop(key, None)
                self._misses += 1
                return default
            self._entries.move_to_end(key)
            self._hits += 1
            return entry.value

    def set(self, key: Any, value: Any, ttl: float | None = None) -> None:
        effective_ttl = self._default_ttl if ttl is None else float(ttl)
        now = self._clock()
        with self._lock:
            inflight = self._inflight.pop(key, None)
            if inflight is not None:
                inflight.invalidated = True
            self._put_locked(key, value, effective_ttl, now)

    def invalidate(self, key: Any) -> bool:
        with self._lock:
            removed = self._entries.pop(key, _MISSING) is not _MISSING
            inflight = self._inflight.pop(key, None)
            if inflight is not None:
                inflight.invalidated = True
            if removed or inflight is not None:
                self._invalidations += 1
            return removed

    def invalidate_prefix(self, prefix: str | tuple[Any, ...]) -> int:
        with self._lock:
            matched_keys = [
                key for key in self._entries if _matches_prefix(key, prefix)
            ]
            for key in matched_keys:
                self._entries.pop(key, None)

            matched_inflight = [
                key for key in self._inflight if _matches_prefix(key, prefix)
            ]
            for key in matched_inflight:
                inflight = self._inflight.pop(key)
                inflight.invalidated = True

            removed = len(matched_keys)
            if removed or matched_inflight:
                self._invalidations += removed + len(matched_inflight)
            return removed

    def clear(self) -> int:
        with self._lock:
            removed = len(self._entries)
            self._entries.clear()
            for inflight in self._inflight.values():
                inflight.invalidated = True
            inflight_count = len(self._inflight)
            self._inflight.clear()
            if removed or inflight_count:
                self._invalidations += removed + inflight_count
            return removed

    def get_or_compute(
        self,
        key: Any,
        factory: Callable[[], T],
        *,
        ttl: float | None = None,
        cache_none: bool = True,
    ) -> T:
        effective_ttl = self._default_ttl if ttl is None else float(ttl)
        tid = threading.get_ident()
        now = self._clock()

        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                if entry.expires_at > now:
                    self._entries.move_to_end(key)
                    self._hits += 1
                    return entry.value  # type: ignore[no-any-return]
                self._entries.pop(key, None)

            existing_flight = self._inflight.get(key)
            if existing_flight is not None:
                if existing_flight.owner_thread == tid:
                    # 防止同一线程递归重入同键死锁：直接计算不缓存覆盖。
                    self._misses += 1
                    reentrant = True
                    flight = None
                else:
                    self._inflight_waits += 1
                    reentrant = False
                    flight = existing_flight
                    is_leader = False
            else:
                self._misses += 1
                reentrant = False
                flight = _InFlight(owner_thread=tid)
                self._inflight[key] = flight
                is_leader = True

        if reentrant:
            return factory()

        assert flight is not None
        if not is_leader:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value  # type: ignore[no-any-return]

        try:
            value = factory()
        except BaseException as exc:
            flight.error = exc
            with self._lock:
                if self._inflight.get(key) is flight:
                    self._inflight.pop(key, None)
            flight.event.set()
            raise

        flight.value = value
        with self._lock:
            if self._inflight.get(key) is flight:
                self._inflight.pop(key, None)
            if not flight.invalidated and (cache_none or value is not None):
                self._put_locked(key, value, effective_ttl, self._clock())
        flight.event.set()
        return value

    def stats(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            total = self._hits + self._misses
            hit_rate = round(self._hits / total, 4) if total > 0 else 0.0
            return {
                "size": len(self._entries),
                "maxsize": self._maxsize,
                "default_ttl": self._default_ttl,
                "inflight": len(self._inflight),
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "invalidations": self._invalidations,
                "inflight_waits": self._inflight_waits,
                "hit_rate": hit_rate,
            }

    def reset_stats(self) -> None:
        with self._lock:
            self._hits = 0
            self._misses = 0
            self._evictions = 0
            self._invalidations = 0
            self._inflight_waits = 0

    def __len__(self) -> int:
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            return len(self._entries)

    def __contains__(self, key: Any) -> bool:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False
            if entry.expires_at <= now:
                self._entries.pop(key, None)
                return False
            return True


PERF_CACHE = TTLCache(maxsize=2048, default_ttl=30.0)

__all__ = ["PERF_CACHE", "TTLCache"]
