from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime
import math
import os
import re
import threading
from typing import Any

import akshare as ak
import pandas as pd

from app.services.blocking_io import (
    ExternalCircuitOpenError,
    ExternalTimeoutError,
    external_timeout_seconds,
    is_circuit_open,
    is_network_error,
    run_blocking,
)
from app.services.time_utils import now_cn

DOMESTIC_MARKET_NO_PROXY_DOMAINS: tuple[str, ...] = (
    "eastmoney.com",
    ".eastmoney.com",
    "push2.eastmoney.com",
    "82.push2.eastmoney.com",
    "10jqka.com.cn",
    ".10jqka.com.cn",
    "sina.com.cn",
    ".sina.com.cn",
    "sinajs.cn",
    ".sinajs.cn",
    "tushare.pro",
    ".tushare.pro",
    "gtimg.cn",
    ".gtimg.cn",
)

_no_proxy_lock = threading.Lock()


def _market_no_proxy_enabled() -> bool:
    raw = os.getenv("ALPHA_MARKET_NO_PROXY")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def ensure_domestic_market_no_proxy() -> str:
    """将国内行情域名合并进进程 ``NO_PROXY`` / ``no_proxy``（线程安全，不影响外网代理）。"""
    if not _market_no_proxy_enabled():
        return os.environ.get("NO_PROXY", "") or os.environ.get("no_proxy", "")
    with _no_proxy_lock:
        existing_entries: list[str] = []
        seen: set[str] = set()
        for key in ("NO_PROXY", "no_proxy"):
            raw = os.environ.get(key, "")
            for part in raw.split(","):
                item = part.strip()
                if not item:
                    continue
                lowered = item.lower()
                if lowered not in seen:
                    seen.add(lowered)
                    existing_entries.append(item)
        if existing_entries == ["*"]:
            return "*"
        for domain in DOMESTIC_MARKET_NO_PROXY_DOMAINS:
            lowered = domain.lower()
            if lowered not in seen:
                seen.add(lowered)
                existing_entries.append(domain)
        merged = ",".join(existing_entries)
        os.environ["NO_PROXY"] = merged
        os.environ["no_proxy"] = merged
        return merged


def _is_proxy_error(exc: BaseException) -> bool:
    """识别异常链中的 ProxyError，便于快速失败不再无意义重试或撞同一代理。"""
    visited: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        obj_id = id(cur)
        if obj_id in visited:
            continue
        visited.add(obj_id)
        for cls in type(cur).__mro__:
            if cls.__name__ == "ProxyError":
                return True
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
        for arg in getattr(cur, "args", ()):
            if isinstance(arg, BaseException):
                stack.append(arg)
    return False


def _live_market_data_enabled() -> bool:
    return os.getenv("ENABLE_LIVE_MARKET_DATA", "true").strip().lower() not in {
        "0", "false", "no", "off"
    }


def _is_trading_hours(dt: datetime | None = None) -> bool:
    """判断当前是否在 A 股连续竞价时段（±5 分钟缓冲）。"""
    cur = dt or now_cn()
    if cur.weekday() >= 5:
        return False
    t = cur.time()
    return (dtime(9, 25) <= t <= dtime(11, 35)) or (dtime(12, 55) <= t <= dtime(15, 5))


_MAX_ADJACENT_TRADE_GAP_DAYS = 15


def _to_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _calendar_gap_days(earlier: Any, later: Any) -> int | None:
    if not earlier or not later:
        return None
    try:
        d1 = date.fromisoformat(str(earlier).strip()[:10])
        d2 = date.fromisoformat(str(later).strip()[:10])
        return (d2 - d1).days
    except ValueError:
        return None


def _resolve_snapshot_daily_change(
    *,
    close: float,
    open_price: float,
    trade_date: Any = None,
    prev_close: Any = None,
    prev_trade_date: Any = None,
    limit_pct_chg: Any = None,
    up_limit: Any = None,
    down_limit: Any = None,
) -> tuple[float, float, float]:
    """按严格优先级解析单日 (prev_close, change_amount, change_pct)，杜绝跨月断档失真。

    优先级：
    A) 存在相邻正常交易日（日期间隔 <= 15 自然日）→ 直接用 prev_close 算单日涨跌幅；
    B) 存在 >15 天断档（或无前日 K 线）且 limit_board_daily.pct_chg 非空 →
       直接用该单日涨跌幅并反推 prev_close = close / (1 + pct_chg / 100)；
    C) 存在 >15 天断档且有 kline_daily_extras.up_limit / down_limit > 0 →
       用 A 股对称涨跌停中点推导昨收 prev_close = round((up_limit + down_limit) / 2, 2)；
    D) 均不可用 → 退化为日内开收涨幅（prev_close = open），绝不拿跨月断档收盘价当昨收。
    """
    prev_val = _to_finite_float(prev_close)
    gap_days = _calendar_gap_days(prev_trade_date, trade_date)

    # 优先 A：相邻正常交易日（或无日期元信息的单测 mock 行）
    has_adjacent_prev = (
        prev_val is not None
        and prev_val > 0
        and (
            (gap_days is not None and 0 < gap_days <= _MAX_ADJACENT_TRADE_GAP_DAYS)
            or (trade_date is None and prev_trade_date is None)
        )
    )
    if has_adjacent_prev:
        assert prev_val is not None
        if close <= 0:
            return prev_val, 0.0, 0.0
        pct = ((close - prev_val) / prev_val) * 100.0
        return prev_val, round(close - prev_val, 4), round(pct, 2)

    # 优先 B：存在 >15 天断档或无前日 K 线时，优先使用 limit_board_daily.pct_chg
    lb_pct = _to_finite_float(limit_pct_chg)
    if lb_pct is not None and close > 0 and (1.0 + lb_pct / 100.0) > 0.01:
        eff_prev = round(close / (1.0 + lb_pct / 100.0), 2)
        if eff_prev > 0:
            return eff_prev, round(close - eff_prev, 4), round(lb_pct, 2)

    # 优先 C：利用 A 股对称涨跌停价中点推导真实昨收
    up_val = _to_finite_float(up_limit)
    down_val = _to_finite_float(down_limit)
    if (
        up_val is not None
        and down_val is not None
        and up_val > 0
        and down_val > 0
        and up_val > down_val
    ):
        eff_prev = round((up_val + down_val) / 2.0, 2)
        if eff_prev > 0:
            if close <= 0:
                return eff_prev, 0.0, 0.0
            pct = ((close - eff_prev) / eff_prev) * 100.0
            return eff_prev, round(close - eff_prev, 4), round(pct, 2)

    # 优先 D：退化为日内开收涨幅（prev_close = open）
    open_val = _to_finite_float(open_price)
    if open_val is not None and open_val > 0:
        if close <= 0:
            return open_val, 0.0, 0.0
        pct = ((close - open_val) / open_val) * 100.0
        return open_val, round(close - open_val, 4), round(pct, 2)

    return close, 0.0, 0.0


@dataclass
class AkshareDataProvider:
    concept_constituents_cache: dict[str, pd.DataFrame] = field(default_factory=dict)
    concept_snapshot_cache: tuple[datetime, pd.DataFrame] | None = None
    realtime_snapshot_cache: tuple[datetime, pd.DataFrame] | None = None
    realtime_snapshot_source: str = "none"  # em_live / db_fallback / stale_cache / none
    hot_stocks_cache: tuple[datetime, pd.DataFrame] | None = None
    hot_stocks_source: str = "none"  # em_live / ths_cxg / ths_lxsz / db_fallback / stale_cache / none
    symbol_name_cache: tuple[datetime, dict[str, str]] | None = None
    kline_store: Any = None
    realtime_snapshot_timed_out: bool = False
    realtime_snapshot_fast_failed: bool = False
    hot_stocks_fast_failed: bool = False

    def __post_init__(self) -> None:
        # 启动时一次性线程安全合并国内行情域名到 NO_PROXY / no_proxy，避免国内行情误走本机外网代理
        ensure_domestic_market_no_proxy()

    def _load_snapshot_rows_from_pg(self) -> list[dict[str, Any]] | None:
        """从本地 PG 联查最新 K 线、前一日日期/收盘价、涨跌停表与日频增强表。"""
        target = getattr(self.kline_store, "dsn", None) or getattr(
            self.kline_store, "db_path", None
        )
        if not target:
            return None
        from app.services.pg_reader import open_readonly, table_exists

        with open_readonly(target) as conn:
            if not table_exists(conn, "kline_daily"):
                return []
            date_row = conn.execute(
                "SELECT MAX(trade_date) AS d FROM kline_daily"
            ).fetchone()
            trade_date = (
                str(date_row["d"]) if date_row and date_row.get("d") else ""
            )
            if not trade_date:
                return []

            has_limit_board = table_exists(conn, "limit_board_daily")
            has_extras = table_exists(conn, "kline_daily_extras")

            lb_select = (
                "lb.pct_chg AS limit_pct_chg"
                if has_limit_board
                else "NULL::DOUBLE PRECISION AS limit_pct_chg"
            )
            lb_join = (
                "LEFT JOIN limit_board_daily lb "
                "ON lb.symbol = l.symbol AND lb.trade_date = l.trade_date"
                if has_limit_board
                else ""
            )
            ext_select = (
                "e.up_limit AS up_limit, e.down_limit AS down_limit"
                if has_extras
                else "NULL::DOUBLE PRECISION AS up_limit, "
                "NULL::DOUBLE PRECISION AS down_limit"
            )
            ext_join = (
                "LEFT JOIN kline_daily_extras e "
                "ON e.symbol = l.symbol AND e.trade_date = l.trade_date"
                if has_extras
                else ""
            )

            sql = f"""
                WITH latest AS (
                    SELECT symbol, trade_date, open, high, low, close, volume, amount
                    FROM kline_daily
                    WHERE trade_date = %s
                )
                SELECT
                    l.symbol,
                    l.trade_date,
                    l.open,
                    l.high,
                    l.low,
                    l.close,
                    l.volume,
                    l.amount,
                    p.prev_close,
                    p.prev_trade_date,
                    {lb_select},
                    {ext_select}
                FROM latest l
                LEFT JOIN LATERAL (
                    SELECT k2.close AS prev_close, k2.trade_date AS prev_trade_date
                    FROM kline_daily k2
                    WHERE k2.symbol = l.symbol AND k2.trade_date < l.trade_date
                    ORDER BY k2.trade_date DESC
                    LIMIT 1
                ) p ON TRUE
                {lb_join}
                {ext_join}
            """
            rows = conn.execute(sql, (trade_date,)).fetchall()
            return [dict(r) for r in rows]

    def _snapshot_from_db(self) -> pd.DataFrame:
        """从本地 K 线数据库构建类行情快照（仅用于盘后或实时接口不可用时）。"""
        if self.kline_store is None:
            return pd.DataFrame()
        try:
            rows = self._load_snapshot_rows_from_pg()
            if rows is None:
                rows = self.kline_store.get_latest_snapshot()
            if not rows:
                return pd.DataFrame()
            name_map: dict[str, str] = {}
            if self.symbol_name_cache is not None:
                _, name_map = self.symbol_name_cache
            elif hasattr(self.kline_store, "load_symbol_names"):
                try:
                    loaded = self.kline_store.load_symbol_names() or {}
                    if loaded:
                        name_map = dict(loaded)
                        self.symbol_name_cache = (now_cn(), name_map)
                except Exception:
                    name_map = {}
            items = []
            for r in rows:
                s = str(r["symbol"])
                close = float(r["close"])
                open_px = float(r["open"])
                prev, change_amt, pct = _resolve_snapshot_daily_change(
                    close=close,
                    open_price=open_px,
                    trade_date=r.get("trade_date"),
                    prev_close=r.get("prev_close"),
                    prev_trade_date=r.get("prev_trade_date"),
                    limit_pct_chg=r.get("limit_pct_chg"),
                    up_limit=r.get("up_limit"),
                    down_limit=r.get("down_limit"),
                )
                items.append({
                    "代码": s,
                    "名称": name_map.get(s, s),
                    "最新价": close,
                    "涨跌额": change_amt,
                    "涨跌幅": pct,
                    "昨收": prev,
                    "今开": open_px,
                    "最高": float(r["high"]),
                    "最低": float(r["low"]),
                    "成交量": float(r["volume"]),
                    "成交额": float(r["amount"]),
                    "总市值": pd.NA,
                })
            return pd.DataFrame(items)
        except Exception as exc:
            print(f"[data_provider] snapshot_from_db failed: {exc}")
            return pd.DataFrame()

    @staticmethod
    def _spot_timeout() -> float:
        """实时快照对延迟最敏感：单次上限取配置值与 8s 的较小者。"""
        return min(external_timeout_seconds(), 8.0)

    async def _fetch_spot_em(self) -> pd.DataFrame:
        """拉取东财全市场 spot 快照（真正的实时接口），失败自动降级到 sina。

        东财超时、熔断打开或命中 ProxyError 说明上游/代理不可用，此时不再级联尝试新浪，
        由调用方直接走 DB/stale cache 降级。
        """
        self.realtime_snapshot_timed_out = False
        self.realtime_snapshot_fast_failed = False
        try:
            df = await run_blocking(
                ak.stock_zh_a_spot_em,
                timeout=self._spot_timeout(),
                name="akshare.stock_zh_a_spot_em",
            )
            payload = self._normalize_snapshot(df)
            if not payload.empty:
                await self._ensure_names_from_snapshot(payload)
                return payload
        except ExternalTimeoutError as exc:
            self.realtime_snapshot_timed_out = True
            self.realtime_snapshot_fast_failed = True
            print(f"[data_provider] _fetch_spot_em timeout/circuit_open, skip sina fallback: {exc}")
            return pd.DataFrame()
        except Exception as exc:
            print(f"[data_provider] _fetch_spot_em failed: {exc}")
            if _is_proxy_error(exc):
                self.realtime_snapshot_fast_failed = True
                return pd.DataFrame()
        # 兜底：新浪 spot（同样受超时与熔断保护）
        if is_circuit_open("akshare.stock_zh_a_spot"):
            self.realtime_snapshot_fast_failed = True
            return pd.DataFrame()
        try:
            df = await run_blocking(
                ak.stock_zh_a_spot,
                timeout=self._spot_timeout(),
                name="akshare.stock_zh_a_spot",
            )
            payload = self._normalize_snapshot(df)
            if not payload.empty:
                await self._ensure_names_from_snapshot(payload)
            return payload
        except ExternalTimeoutError as exc:
            self.realtime_snapshot_timed_out = True
            self.realtime_snapshot_fast_failed = True
            print(f"[data_provider] _fetch_spot_sina timeout/circuit_open: {exc}")
            return pd.DataFrame()
        except Exception as exc:
            if is_network_error(exc):
                self.realtime_snapshot_fast_failed = True
            print(f"[data_provider] _fetch_spot_sina failed: {exc}")
            return pd.DataFrame()

    async def _ensure_names_from_snapshot(self, snapshot: pd.DataFrame) -> None:
        """从 spot snapshot 中自动提取 symbol->name 写入 cache + DB。"""
        try:
            if snapshot.empty or "代码" not in snapshot.columns or "名称" not in snapshot.columns:
                return
            name_map = {
                str(r["代码"]): str(r["名称"])
                for _, r in snapshot.iterrows()
                if r.get("代码") and r.get("名称")
            }
            if not name_map:
                return
            self.symbol_name_cache = (now_cn(), name_map)
            if self.kline_store is not None:
                try:
                    await asyncio.to_thread(
                        self.kline_store.upsert_symbol_names, name_map, now_cn().isoformat()
                    )
                except Exception as exc:
                    print(f"[data_provider] persist symbol_names failed: {exc}")
        except Exception as exc:
            print(f"[data_provider] ensure_names_from_snapshot failed: {exc}")

    async def get_realtime_snapshot(
        self,
        retries: int = 2,
        retry_wait_seconds: float = 1.0,
        cache_ttl_seconds: int = 300,
        prefer_live: bool | None = None,
    ) -> pd.DataFrame:
        """全市场实时/准实时行情快照。

        策略：
        - 缓存命中（TTL 内） → 直接返回
        - prefer_live=True（默认盘中自动判断） → 调东财 spot
        - live 失败或盘后 → 从 DB 构建快照
        - DB 也空 → 返回 stale cache / 空
        """
        if prefer_live is None:
            prefer_live = _is_trading_hours()

        # 1) 缓存命中优先
        if self.realtime_snapshot_cache is not None:
            ts, cached = self.realtime_snapshot_cache
            age = (now_cn() - ts).total_seconds()
            if age <= max(1, cache_ttl_seconds) and not cached.empty:
                return cached.copy()

        # 2) 尝试实时源（熔断已开或命中超时/ProxyError/网络故障时快速失败不再 sleep 重撞）
        if prefer_live and not is_circuit_open("akshare.stock_zh_a_spot_em"):
            last_exc: Exception | None = None
            for idx in range(retries + 1):
                try:
                    df = await self._fetch_spot_em()
                    if not df.empty:
                        self.realtime_snapshot_cache = (now_cn(), df)
                        self.realtime_snapshot_source = "em_live"
                        return df.copy()
                except Exception as exc:
                    last_exc = exc
                    if isinstance(exc, ExternalTimeoutError) or is_network_error(exc):
                        break
                if self.realtime_snapshot_timed_out or self.realtime_snapshot_fast_failed:
                    break
                if idx < retries:
                    await asyncio.sleep(retry_wait_seconds * (idx + 1))
            if last_exc is not None:
                print(f"[data_provider] realtime spot failed: {last_exc}")

        # 3) DB fallback
        db_df = await asyncio.to_thread(self._snapshot_from_db)
        if not db_df.empty:
            self.realtime_snapshot_cache = (now_cn(), db_df)
            self.realtime_snapshot_source = "db_fallback"
            return db_df.copy()

        # 4) stale cache
        if self.realtime_snapshot_cache is not None:
            _, cached = self.realtime_snapshot_cache
            if not cached.empty:
                self.realtime_snapshot_source = "stale_cache"
                return cached.copy()
        self.realtime_snapshot_source = "none"
        return pd.DataFrame()

    def _normalize_snapshot(self, df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()

        code_col = "代码" if "代码" in df.columns else ("symbol" if "symbol" in df.columns else None)
        name_col = "名称" if "名称" in df.columns else ("name" if "name" in df.columns else None)
        if code_col is None or name_col is None:
            return pd.DataFrame()

        payload = pd.DataFrame()
        payload["代码"] = df[code_col].apply(normalize_symbol)
        payload["名称"] = df[name_col].astype(str)
        payload["最新价"] = pd.to_numeric(df["最新价"], errors="coerce").fillna(0.0) if "最新价" in df.columns else 0.0
        payload["涨跌额"] = pd.to_numeric(df["涨跌额"], errors="coerce").fillna(0.0) if "涨跌额" in df.columns else 0.0
        payload["涨跌幅"] = pd.to_numeric(df["涨跌幅"], errors="coerce").fillna(0.0) if "涨跌幅" in df.columns else 0.0
        payload["昨收"] = pd.to_numeric(df["昨收"], errors="coerce").fillna(0.0) if "昨收" in df.columns else 0.0
        payload["今开"] = pd.to_numeric(df["今开"], errors="coerce").fillna(payload["昨收"]) if "今开" in df.columns else 0.0
        payload["最高"] = pd.to_numeric(df["最高"], errors="coerce").fillna(payload["最新价"]) if "最高" in df.columns else payload[
            "最新价"
        ]
        payload["最低"] = pd.to_numeric(df["最低"], errors="coerce").fillna(payload["最新价"]) if "最低" in df.columns else payload[
            "最新价"
        ]
        payload["成交量"] = pd.to_numeric(df["成交量"], errors="coerce").fillna(0.0) if "成交量" in df.columns else 0.0
        payload["成交额"] = pd.to_numeric(df["成交额"], errors="coerce").fillna(0.0) if "成交额" in df.columns else 0.0
        if "总市值" in df.columns:
            payload["总市值"] = pd.to_numeric(df["总市值"], errors="coerce")
        else:
            payload["总市值"] = pd.NA
        return payload.reset_index(drop=True)

    async def get_snapshot_em(
        self,
        retries: int = 2,
        retry_wait_seconds: float = 1.0,
        cache_ttl_seconds: int = 300,
    ) -> pd.DataFrame:
        if self.realtime_snapshot_cache is not None:
            ts, cached = self.realtime_snapshot_cache
            age = (now_cn() - ts).total_seconds()
            if age <= cache_ttl_seconds:
                return cached.copy()

        last_exc: Exception | None = None
        for idx in range(retries + 1):
            try:
                df = await run_blocking(ak.stock_zh_a_spot_em, name="akshare.stock_zh_a_spot_em")
                payload = self._normalize_snapshot(df)
                if not payload.empty:
                    self.realtime_snapshot_cache = (now_cn(), payload)
                    return payload
            except Exception as exc:
                last_exc = exc
                if isinstance(exc, ExternalTimeoutError) or is_network_error(exc):
                    break
                if idx < retries:
                    await asyncio.sleep(retry_wait_seconds * (idx + 1))

        if self.realtime_snapshot_cache is not None:
            ts, cached = self.realtime_snapshot_cache
            print("[data_provider] realtime snapshot fallback to stale cache")
            return cached.copy()

        if last_exc is not None:
            print(f"[data_provider] get_realtime_snapshot failed: {last_exc}")
        return pd.DataFrame()

    async def get_snapshot_spot(
        self,
        retries: int = 1,
        retry_wait_seconds: float = 1.0,
        cache_ttl_seconds: int = 300,
    ) -> pd.DataFrame:
        return await self.get_realtime_snapshot(cache_ttl_seconds=cache_ttl_seconds)

    async def get_trade_days(self, min_days: int = 0) -> pd.DataFrame:
        """返回交易日列表。
        min_days>0 时，若 DB 返回的日期不足 min_days，则回退到远端完整日历；否则优先 DB。
        """
        db_dates: list[str] = []
        if self.kline_store is not None:
            try:
                db_dates = await asyncio.to_thread(self.kline_store.get_trade_dates_from_db) or []
            except Exception:
                db_dates = []
        if db_dates and (min_days <= 0 or len(db_dates) >= min_days):
            return pd.DataFrame({"trade_date": db_dates})
        if not _live_market_data_enabled():
            return pd.DataFrame({"trade_date": db_dates}) if db_dates else pd.DataFrame(columns=["trade_date"])
        try:
            df = await run_blocking(ak.tool_trade_date_hist_sina, name="akshare.tool_trade_date_hist_sina")
            if df is None or df.empty:
                return pd.DataFrame({"trade_date": db_dates}) if db_dates else pd.DataFrame(columns=["trade_date"])
            return df.copy()
        except Exception as exc:
            print(f"[data_provider] get_trade_days failed: {exc}")
            if db_dates:
                return pd.DataFrame({"trade_date": db_dates})
            return pd.DataFrame(columns=["trade_date"])

    async def get_hist(self, symbol: str, start_date: str, end_date: str, adjust: str = "qfq", force_remote: bool = False) -> pd.DataFrame:
        if self.kline_store is not None and not force_remote:
            try:
                s_fmt = start_date.replace("-", "")
                e_fmt = end_date.replace("-", "")
                s_iso = f"{s_fmt[:4]}-{s_fmt[4:6]}-{s_fmt[6:8]}" if len(s_fmt) == 8 else start_date
                e_iso = f"{e_fmt[:4]}-{e_fmt[4:6]}-{e_fmt[6:8]}" if len(e_fmt) == 8 else end_date
                rows: list[dict[str, Any]] = []
                if hasattr(self.kline_store, "get_kline_range"):
                    rows = await asyncio.to_thread(
                        self.kline_store.get_kline_range, symbol, s_iso, e_iso
                    )
                else:
                    target = getattr(self.kline_store, "dsn", None) or getattr(
                        self.kline_store, "db_path", None
                    )
                    if target is not None:
                        from app.services.pg_reader import open_readonly

                        def _read_pg() -> list[dict[str, Any]]:
                            with open_readonly(target) as conn:
                                return list(
                                    conn.execute(
                                        """
                                        SELECT trade_date, open, high, low, close, volume, amount
                                        FROM kline_daily
                                        WHERE symbol = %s AND trade_date >= %s AND trade_date <= %s
                                        ORDER BY trade_date ASC
                                        """,
                                        (symbol, s_iso, e_iso),
                                    ).fetchall()
                                )

                        rows = await asyncio.to_thread(_read_pg)
                if rows:
                    items = [
                        {
                            "日期": r["trade_date"],
                            "开盘": float(r["open"]),
                            "最高": float(r["high"]),
                            "最低": float(r["low"]),
                            "收盘": float(r["close"]),
                            "成交量": float(r["volume"]),
                            "成交额": float(r["amount"]),
                        }
                        for r in rows
                    ]
                    return pd.DataFrame(items)
            except Exception as exc:
                print(f"[data_provider] get_hist DB read failed for {symbol}: {exc}")

        if not _live_market_data_enabled():
            return pd.DataFrame()

        try:
            df = await run_blocking(
                ak.stock_zh_a_hist,
                symbol=symbol,
                period="daily",
                start_date=start_date,
                end_date=end_date,
                adjust=adjust,
                name="akshare.stock_zh_a_hist",
            )
            if df is None or df.empty:
                raise ValueError("empty from stock_zh_a_hist")
            return df.copy()
        except Exception as exc:
            print(f"[data_provider] get_hist failed for {symbol}: {exc}")
        try:
            tx_symbol = _to_tx_symbol(symbol)
            tx_df = await run_blocking(
                ak.stock_zh_a_hist_tx,
                symbol=tx_symbol,
                start_date=start_date,
                end_date=end_date,
                adjust=adjust,
                name="akshare.stock_zh_a_hist_tx",
            )
            if tx_df is None or tx_df.empty:
                return pd.DataFrame()
            payload = tx_df.copy()
            rename_map = {
                "date": "日期",
                "open": "开盘",
                "close": "收盘",
                "high": "最高",
                "low": "最低",
                "amount": "成交量",
            }
            payload = payload.rename(columns=rename_map)
            for col in ["开盘", "收盘", "最高", "最低", "成交量"]:
                if col in payload.columns:
                    payload[col] = pd.to_numeric(payload[col], errors="coerce").fillna(0.0)
            if "成交额" not in payload.columns:
                payload["成交额"] = 0.0
            return payload
        except Exception as tx_exc:
            print(f"[data_provider] get_hist tx fallback failed for {symbol}: {tx_exc}")
            return pd.DataFrame()

    async def get_all_concepts(self, cache_seconds: int = 300) -> pd.DataFrame:
        if self.concept_snapshot_cache is not None:
            ts, cached = self.concept_snapshot_cache
            age = (now_cn() - ts).total_seconds()
            if age <= cache_seconds and not cached.empty:
                return cached.copy()

        try:
            df = await run_blocking(
                ak.stock_board_industry_summary_ths,
                timeout=self._spot_timeout(),
                name="akshare.stock_board_industry_summary_ths",
            )
            if df is not None and not df.empty:
                result = _normalize_ths_industry(df)
                if not result.empty:
                    self.concept_snapshot_cache = (now_cn(), result)
                    print(f"[data_provider] concepts via stock_board_industry_summary_ths: {len(result)} rows")
                    return result
        except Exception as e:
            print(f"[data_provider] stock_board_industry_summary_ths failed: {e}")

        if self.concept_snapshot_cache is not None:
            _, cached = self.concept_snapshot_cache
            if not cached.empty:
                return cached.copy()
        return pd.DataFrame()

    async def get_all_concepts_ths(self, max_items: int = 40, cache_seconds: int = 600) -> pd.DataFrame:
        return await self.get_all_concepts(cache_seconds=cache_seconds)

    async def fetch_concept_board_names_em(
        self,
        retries: int = 5,
        base_delay_sec: float = 1.5,
    ) -> tuple[pd.DataFrame, str]:
        """东方财富概念板块一览（含涨跌幅）；连接被远端断开时重试，仍失败则回退同花顺概念名称列表。

        同花顺接口无板块涨跌幅，返回的 ``涨跌幅`` 置为 0，并按交易日种子打乱顺序，
        以便在无法访问东财时仍能覆盖不同概念（非「涨幅榜 Top K」，仅作降级）。

        Returns:
            (dataframe, source) — ``source`` 为 ``em`` 或 ``ths_names``。
        """
        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                df = await run_blocking(ak.stock_board_concept_name_em, name="akshare.stock_board_concept_name_em")
                if df is not None and not df.empty:
                    return df.copy(), "em"
            except Exception as exc:
                last_exc = exc
                if isinstance(exc, ExternalCircuitOpenError) or _is_proxy_error(exc):
                    break
                if attempt < retries - 1:
                    await asyncio.sleep(base_delay_sec * (attempt + 1))
        print(f"[data_provider] stock_board_concept_name_em failed after {retries} tries: {last_exc}")
        try:
            ths = await run_blocking(ak.stock_board_concept_name_ths, name="akshare.stock_board_concept_name_ths")
        except Exception as exc2:
            if last_exc is not None:
                raise last_exc from exc2
            raise
        if ths is None or ths.empty or "name" not in ths.columns:
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("同花顺概念名称列表为空")
        out = ths.rename(columns={"name": "板块名称"}).copy()
        if "涨跌幅" not in out.columns:
            out["涨跌幅"] = 0.0
        seed = int(now_cn().strftime("%Y%m%d"))
        out = out.sample(frac=1.0, random_state=seed).reset_index(drop=True)
        print(f"[data_provider] concept board list fallback: stock_board_concept_name_ths ({len(out)} rows)")
        return out, "ths_names"

    async def get_concept_constituents(self, concept_name: str, fetch_if_missing: bool = False) -> pd.DataFrame:
        if concept_name in self.concept_constituents_cache:
            return self.concept_constituents_cache[concept_name].copy()
        if not fetch_if_missing:
            return pd.DataFrame()
        df = pd.DataFrame()
        em_attempts = 5
        for attempt in range(em_attempts):
            try:
                df = await run_blocking(
                    ak.stock_board_concept_cons_em, symbol=concept_name, name="akshare.stock_board_concept_cons_em"
                )
                if df is not None and not df.empty:
                    break
            except Exception as exc:
                if attempt == em_attempts - 1:
                    print(f"[data_provider] concept cons em failed ({concept_name}): {exc}")
                if isinstance(exc, ExternalCircuitOpenError) or _is_proxy_error(exc):
                    break
                await asyncio.sleep(min(8.0, 1.0 * (2**attempt)))
        if df is None or df.empty:
            ind_attempts = 3
            for attempt in range(ind_attempts):
                try:
                    df = await run_blocking(
                        ak.stock_board_industry_cons_em,
                        symbol=concept_name,
                        name="akshare.stock_board_industry_cons_em",
                    )
                    if df is not None and not df.empty:
                        break
                except Exception as exc:
                    if attempt == ind_attempts - 1:
                        print(f"[data_provider] industry cons em failed ({concept_name}): {exc}")
                    if isinstance(exc, ExternalCircuitOpenError) or _is_proxy_error(exc):
                        break
                    await asyncio.sleep(min(6.0, 1.0 * (2**attempt)))
        if df is not None and not df.empty:
            self.concept_constituents_cache[concept_name] = df.copy()
            return df.copy()
        return pd.DataFrame()

    def _calc_change_10d_pct(self, symbol: str, latest_price: float) -> float:
        """计算近 10 根 K 线区间涨幅（与单日涨跌幅严格区分）。"""
        store = self.kline_store
        if store is None or not hasattr(store, "get_kline"):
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

    async def _hot_stocks_from_db(self, top_n: int = 30) -> pd.DataFrame:
        """基于本地 PG 最近交易日快照（涨幅 + 成交额）构建 Top N 热门股降级榜单。"""
        snapshot = await asyncio.to_thread(self._snapshot_from_db)
        if snapshot is None or snapshot.empty:
            return pd.DataFrame(columns=["rank", "symbol", "name", "latest_price", "change_amount", "change_pct"])
        ranked = self._hot_stocks_from_snapshot(snapshot)
        if ranked.empty:
            return ranked
        top_df = ranked.head(max(1, top_n)).copy()
        top_df["change_10d_pct"] = await asyncio.to_thread(
            lambda df: [
                self._calc_change_10d_pct(str(r["symbol"]), float(r["latest_price"]))
                for _, r in df.iterrows()
            ],
            top_df,
        )
        top_df["source"] = "db_fallback"
        return top_df.reset_index(drop=True)

    async def get_hot_stocks(
        self,
        top_n: int = 30,
        retries: int = 2,
        retry_wait_seconds: float = 1.0,
        cache_ttl_seconds: int = 300,
    ) -> pd.DataFrame:
        if self.hot_stocks_cache is not None:
            ts, cached = self.hot_stocks_cache
            age = (now_cn() - ts).total_seconds()
            if age <= cache_ttl_seconds and not cached.empty:
                return cached.head(top_n).copy()

        if not _live_market_data_enabled():
            df = await self._hot_stocks_from_db(top_n=max(top_n, 30))
            if not df.empty:
                self.hot_stocks_cache = (now_cn(), df)
                self.hot_stocks_source = "db_fallback"
            else:
                self.hot_stocks_source = "none"
            return df.head(top_n).copy()

        last_exc: Exception | None = None
        for idx in range(retries + 1):
            try:
                df = await self._fetch_hot_stocks_from_spot()
                if not df.empty:
                    self.hot_stocks_cache = (now_cn(), df)
                    return df.head(top_n).copy()
            except Exception as exc:
                last_exc = exc
                if isinstance(exc, ExternalTimeoutError) or is_network_error(exc):
                    break
            if (
                self.hot_stocks_fast_failed
                or self.realtime_snapshot_timed_out
                or self.realtime_snapshot_fast_failed
            ):
                break
            if idx < retries:
                await asyncio.sleep(retry_wait_seconds * (idx + 1))

        # 外部实时源均失败/超时/熔断时，快速降级到本地 PG（最近交易日涨幅 + 成交额）
        db_df = await self._hot_stocks_from_db(top_n=max(top_n, 30))
        if not db_df.empty:
            self.hot_stocks_cache = (now_cn(), db_df)
            self.hot_stocks_source = "db_fallback"
            print(f"[data_provider] hot stocks degraded to local PG db_fallback: {len(db_df)} rows")
            return db_df.head(top_n).copy()

        if self.hot_stocks_cache is not None:
            _, cached = self.hot_stocks_cache
            if not cached.empty:
                self.hot_stocks_source = "stale_cache"
                return cached.head(top_n).copy()

        if last_exc is not None:
            print(f"[data_provider] get_hot_stocks failed: {last_exc}")
        self.hot_stocks_source = "none"
        return pd.DataFrame(columns=["rank", "symbol", "name", "latest_price", "change_amount", "change_pct"])

    async def _fetch_hot_stocks_from_spot(self) -> pd.DataFrame:
        """按"当日真实涨跌幅"排行 Top N。
        优先走实时行情接口（东财 em → 新浪），不使用本地 DB 快照。
        只在实时接口完全拿不到时才回退到同花顺的 rank 榜单（但同花顺 lxsz 是连涨累计涨幅，
        字段语义与"当日涨跌幅"不同，仅作最后兜底）。
        """
        self.hot_stocks_fast_failed = False

        # 1) 主路径：全市场实时 snapshot（保证 "涨跌幅" 就是当日真实涨幅）
        if is_circuit_open("akshare.stock_zh_a_spot_em"):
            self.hot_stocks_fast_failed = True
        else:
            try:
                payload = await self._fetch_spot_em()
                if payload is not None and not payload.empty:
                    df = payload.copy()
                    # 只保留沪深主板/创业板/科创板主 A 股；过滤 ST / 未上市
                    df = df[df["最新价"].astype(float) > 0]
                    if "名称" in df.columns:
                        df = df[~df["名称"].astype(str).str.upper().str.contains("ST", na=False)]
                    df = df[df["代码"].astype(str).str[:2].isin(["00", "30", "60", "68"])]
                    df = df.sort_values("涨跌幅", ascending=False).reset_index(drop=True)

                    result = pd.DataFrame()
                    result["rank"] = range(1, len(df) + 1)
                    result["symbol"] = df["代码"].values
                    result["name"] = df["名称"].values
                    result["latest_price"] = pd.to_numeric(df["最新价"], errors="coerce").fillna(0.0).values
                    result["change_amount"] = pd.to_numeric(df.get("涨跌额", 0), errors="coerce").fillna(0.0).values
                    result["change_pct"] = pd.to_numeric(df["涨跌幅"], errors="coerce").fillna(0.0).values
                    self.hot_stocks_source = "em_live"
                    print("[data_provider] hot stocks via live spot interface: "
                          f"{len(result)} rows")
                    return result
                if self.realtime_snapshot_timed_out or self.realtime_snapshot_fast_failed:
                    self.hot_stocks_fast_failed = True
            except Exception as exc:
                if isinstance(exc, ExternalTimeoutError) or is_network_error(exc):
                    self.hot_stocks_fast_failed = True
                print(f"[data_provider] live spot path failed: {exc}")

        # 2) 兜底：同花顺创新高榜（"涨跌幅"是当日）
        ths_failed_fast = False
        if is_circuit_open("akshare.stock_rank_cxg_ths"):
            self.hot_stocks_fast_failed = True
            ths_failed_fast = True
        else:
            try:
                df = await run_blocking(
                    ak.stock_rank_cxg_ths,
                    timeout=self._spot_timeout(),
                    name="akshare.stock_rank_cxg_ths",
                )
                if df is not None and not df.empty:
                    result = _normalize_ths_cxg(df)
                    if not result.empty:
                        self.hot_stocks_source = "ths_cxg"
                        print(f"[data_provider] hot stocks via stock_rank_cxg_ths: {len(result)} rows")
                        return result
            except Exception as exc:
                if isinstance(exc, ExternalTimeoutError) or is_network_error(exc):
                    self.hot_stocks_fast_failed = True
                    ths_failed_fast = True
                print(f"[data_provider] stock_rank_cxg_ths failed: {exc}")

        # 3) 最终兜底：lxsz 连涨榜（若同花顺已超时/代理报错/熔断则跳过，避免重复撞同域名）
        if not ths_failed_fast and not is_circuit_open("akshare.stock_rank_lxsz_ths"):
            try:
                df = await run_blocking(
                    ak.stock_rank_lxsz_ths,
                    timeout=self._spot_timeout(),
                    name="akshare.stock_rank_lxsz_ths",
                )
                if df is not None and not df.empty:
                    result = _normalize_ths_lxsz(df)
                    if not result.empty:
                        self.hot_stocks_source = "ths_lxsz"
                        print(f"[data_provider] hot stocks via stock_rank_lxsz_ths (fallback, 累计连涨幅): {len(result)} rows")
                        return result
            except Exception as exc:
                if isinstance(exc, ExternalTimeoutError) or is_network_error(exc):
                    self.hot_stocks_fast_failed = True
                print(f"[data_provider] stock_rank_lxsz_ths failed: {exc}")

        print("[data_provider] _fetch_hot_stocks_from_spot: no data")
        return pd.DataFrame()

    @staticmethod
    def _hot_stocks_from_snapshot(snapshot: pd.DataFrame) -> pd.DataFrame:
        columns = ["rank", "symbol", "name", "latest_price", "change_amount", "change_pct"]
        if snapshot is None or snapshot.empty:
            return pd.DataFrame(columns=columns)
        frame = snapshot.copy()
        frame = frame[pd.to_numeric(frame.get("最新价"), errors="coerce").fillna(0.0) > 0]
        if "名称" in frame.columns:
            frame = frame[~frame["名称"].astype(str).str.upper().str.contains("ST", na=False)]
        frame = frame[frame["代码"].astype(str).str[:2].isin(["00", "30", "60", "68"])]
        if frame.empty:
            return pd.DataFrame(columns=columns)
        frame["涨跌幅"] = pd.to_numeric(frame.get("涨跌幅", 0.0), errors="coerce").fillna(0.0)
        if "成交额" in frame.columns:
            frame["_amount"] = pd.to_numeric(frame["成交额"], errors="coerce").fillna(0.0)
        else:
            frame["_amount"] = 0.0
        if (frame["_amount"] > 0).any():
            pct_rank = frame["涨跌幅"].rank(pct=True, method="max")
            amt_rank = frame["_amount"].rank(pct=True, method="max")
            frame["_hot_score"] = 0.7 * pct_rank + 0.3 * amt_rank
            frame = frame.sort_values(
                ["_hot_score", "涨跌幅", "_amount"], ascending=False
            ).reset_index(drop=True)
        else:
            frame = frame.sort_values("涨跌幅", ascending=False).reset_index(drop=True)
        result = pd.DataFrame()
        result["rank"] = range(1, len(frame) + 1)
        result["symbol"] = frame["代码"].astype(str).values
        result["name"] = frame["名称"].astype(str).values
        result["latest_price"] = pd.to_numeric(frame["最新价"], errors="coerce").fillna(0.0).values
        result["change_amount"] = pd.to_numeric(frame.get("涨跌额", 0), errors="coerce").fillna(0.0).values
        result["change_pct"] = pd.to_numeric(frame["涨跌幅"], errors="coerce").fillna(0.0).values
        return result[columns]

    async def get_symbol_name_map(self, cache_ttl_seconds: int = 3600) -> dict[str, str]:
        """获取全市场 symbol -> name 映射（冷启动自动拉取）。

        顺序：内存缓存 → DB 持久化表 → AkShare 实时 spot → 兜底空 dict
        """
        now = now_cn()
        if self.symbol_name_cache is not None:
            ts, payload = self.symbol_name_cache
            if (now - ts).total_seconds() <= cache_ttl_seconds:
                return dict(payload)

        # 从 DB 持久化表加载
        if self.kline_store is not None:
            try:
                persisted = await asyncio.to_thread(self.kline_store.load_symbol_names)
                if persisted:
                    self.symbol_name_cache = (now, persisted)
                    # DB 命中后仅在实盘模式且未熔断时尝试后台刷新，避免无谓撞熔断器
                    if _live_market_data_enabled() and not is_circuit_open("akshare.stock_zh_a_spot_em"):
                        asyncio.create_task(self._refresh_names_from_live())
                    return dict(persisted)
            except Exception as exc:
                print(f"[data_provider] load_symbol_names from DB failed: {exc}")

        if not _live_market_data_enabled():
            if self.symbol_name_cache is not None:
                _, payload = self.symbol_name_cache
                return dict(payload)
            return {}

        # 冷启动：统一走 _fetch_spot_em（含 sina 兜底），熔断/超时/ProxyError 立即停止重试
        if not is_circuit_open("akshare.stock_zh_a_spot_em"):
            for attempt in range(3):
                payload = await self._fetch_spot_em()
                if not payload.empty:
                    name_map = {
                        str(r["代码"]): str(r["名称"])
                        for _, r in payload.iterrows()
                        if r.get("代码") and r.get("名称")
                    }
                    if name_map:
                        # _ensure_names_from_snapshot 已经在 _fetch_spot_em 里落盘
                        self.realtime_snapshot_cache = (now, payload)
                        self.realtime_snapshot_source = "em_live"
                        return name_map
                if self.realtime_snapshot_timed_out or self.realtime_snapshot_fast_failed:
                    break
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
            print("[data_provider] get_symbol_name_map cold-start failed, will retry later")
            if not is_circuit_open("akshare.stock_zh_a_spot_em"):
                asyncio.create_task(self._refresh_names_from_live())

        if self.symbol_name_cache is not None:
            _, payload = self.symbol_name_cache
            return dict(payload)
        return {}

    async def _refresh_names_from_live(self) -> None:
        """后台刷新 symbol 名称映射（DB 命中后异步兜底更新）。"""
        try:
            df = await run_blocking(ak.stock_zh_a_spot_em, name="akshare.stock_zh_a_spot_em")
            payload = self._normalize_snapshot(df)
            if payload.empty:
                return
            await self._ensure_names_from_snapshot(payload)
        except Exception:
            pass



def to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        if isinstance(value, str):
            v = value.replace(",", "").strip()
            if v in {"", "-", "--", "None", "nan", "NaN"}:
                return default
            return float(v)
        return float(value)
    except Exception:
        return default



def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except Exception:
        return default


def _parse_percent(value: Any) -> float:
    raw = str(value or "").strip().replace("%", "")
    return to_float(raw, default=0.0)


def _parse_up_down(value: Any) -> tuple[int, int]:
    raw = str(value or "").strip()
    parts = re.split(r"[\\/]", raw)
    if len(parts) >= 2:
        return to_int(parts[0], 0), to_int(parts[1], 0)
    return 0, 0


def normalize_symbol(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if raw.startswith(("SZ", "SH", "BJ")) and len(raw) > 2:
        raw = raw[2:]
    return raw


def _to_tx_symbol(value: Any) -> str:
    raw = normalize_symbol(value)
    if raw.startswith(("60", "68")):
        return f"sh{raw}"
    if raw.startswith(("00", "30")):
        return f"sz{raw}"
    if raw.startswith(("43", "83", "87", "92")):
        return f"bj{raw}"
    return raw.lower()


def _normalize_ths_industry(df: pd.DataFrame) -> pd.DataFrame:
    """stock_board_industry_summary_ths 返回: 序号, 板块, 涨跌幅, 总成交量, 总成交额, 净流入, 上涨家数, 下跌家数, 均价, 领涨股, 领涨股-涨跌幅。
    映射为 build_concept_heat 需要的字段: 板块名称, 涨跌幅, 上涨家数, 下跌家数, 领涨股票。"""
    if df is None or df.empty:
        return pd.DataFrame()
    name_col = "板块" if "板块" in df.columns else ("板块名称" if "板块名称" in df.columns else None)
    if not name_col:
        return pd.DataFrame()

    out = pd.DataFrame()
    out["板块名称"] = df[name_col].astype(str)
    out["涨跌幅"] = pd.to_numeric(df.get("涨跌幅", pd.Series(dtype=float)), errors="coerce").fillna(0.0)
    out["上涨家数"] = pd.to_numeric(df.get("上涨家数", pd.Series(dtype=float)), errors="coerce").fillna(0).astype(int)
    out["下跌家数"] = pd.to_numeric(df.get("下跌家数", pd.Series(dtype=float)), errors="coerce").fillna(0).astype(int)

    leader_col = "领涨股" if "领涨股" in df.columns else None
    leader_pct_col = "领涨股-涨跌幅" if "领涨股-涨跌幅" in df.columns else None
    if leader_col:
        if leader_pct_col:
            out["领涨股票"] = df[leader_col].astype(str) + "(" + df[leader_pct_col].astype(str) + "%)"
        else:
            out["领涨股票"] = df[leader_col].astype(str)
    else:
        out["领涨股票"] = ""

    return out.reset_index(drop=True)


def _normalize_ths_lxsz(df: pd.DataFrame) -> pd.DataFrame:
    """stock_rank_lxsz_ths 返回: 股票代码, 股票简称, 收盘价, 最高价, 最低价, 连涨天数, 连续涨跌幅, 累计换手率, 所属行业。"""
    if df is None or df.empty:
        return pd.DataFrame()
    code_col = "股票代码" if "股票代码" in df.columns else None
    name_col = "股票简称" if "股票简称" in df.columns else None
    if not code_col or not name_col:
        return pd.DataFrame()

    out = pd.DataFrame()
    out["symbol"] = df[code_col].apply(normalize_symbol)
    out["name"] = df[name_col].astype(str)
    price_col = "收盘价" if "收盘价" in df.columns else ("最新价" if "最新价" in df.columns else None)
    out["latest_price"] = pd.to_numeric(df[price_col], errors="coerce").fillna(0.0) if price_col else 0.0
    pct_col = "连续涨跌幅" if "连续涨跌幅" in df.columns else ("涨跌幅" if "涨跌幅" in df.columns else None)
    out["change_pct"] = pd.to_numeric(df[pct_col], errors="coerce").fillna(0.0) if pct_col else 0.0
    out["change_amount"] = 0.0

    out = out[out["symbol"].str.startswith(("00", "60"))]
    out = out[~out["name"].str.upper().str.contains("ST", na=False)]
    out = out.sort_values("change_pct", ascending=False).reset_index(drop=True)
    out["rank"] = range(1, len(out) + 1)
    return out


def _normalize_ths_cxg(df: pd.DataFrame) -> pd.DataFrame:
    """stock_rank_cxg_ths 返回: 序号, 股票代码, 股票简称, 涨跌幅, 最新价, 成交量, 成交额, 创新高类型。"""
    if df is None or df.empty:
        return pd.DataFrame()
    code_col = "股票代码" if "股票代码" in df.columns else None
    name_col = "股票简称" if "股票简称" in df.columns else None
    if not code_col or not name_col:
        return pd.DataFrame()

    out = pd.DataFrame()
    out["symbol"] = df[code_col].apply(normalize_symbol)
    out["name"] = df[name_col].astype(str)
    out["latest_price"] = pd.to_numeric(df.get("最新价", pd.Series(dtype=float)), errors="coerce").fillna(0.0)
    out["change_pct"] = pd.to_numeric(df.get("涨跌幅", pd.Series(dtype=float)), errors="coerce").fillna(0.0)
    out["change_amount"] = 0.0

    out = out[out["symbol"].str.startswith(("00", "60"))]
    out = out[~out["name"].str.upper().str.contains("ST", na=False)]
    out = out.sort_values("change_pct", ascending=False).reset_index(drop=True)
    out["rank"] = range(1, len(out) + 1)
    return out


def normalize_hot_stocks_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["rank", "symbol", "name", "latest_price", "change_amount", "change_pct"])

    rank_col = "当前排名" if "当前排名" in df.columns else ("排名" if "排名" in df.columns else None)
    code_col = "代码" if "代码" in df.columns else ("股票代码" if "股票代码" in df.columns else None)
    name_col = "股票名称" if "股票名称" in df.columns else ("名称" if "名称" in df.columns else None)
    price_col = "最新价" if "最新价" in df.columns else ("现价" if "现价" in df.columns else None)
    change_amount_col = "涨跌额" if "涨跌额" in df.columns else None
    change_pct_col = "涨跌幅" if "涨跌幅" in df.columns else None

    if code_col is None or name_col is None:
        return pd.DataFrame(columns=["rank", "symbol", "name", "latest_price", "change_amount", "change_pct"])

    payload = pd.DataFrame()
    payload["rank"] = (
        pd.to_numeric(df[rank_col], errors="coerce").fillna(9999).astype(int)
        if rank_col is not None
        else range(1, len(df) + 1)
    )
    payload["symbol"] = df[code_col].apply(normalize_symbol)
    payload["name"] = df[name_col].astype(str)
    payload["latest_price"] = pd.to_numeric(df[price_col], errors="coerce").fillna(0.0) if price_col else 0.0
    payload["change_amount"] = (
        pd.to_numeric(df[change_amount_col], errors="coerce").fillna(0.0) if change_amount_col else 0.0
    )
    payload["change_pct"] = pd.to_numeric(df[change_pct_col], errors="coerce").fillna(0.0) if change_pct_col else 0.0

    payload = payload[payload["symbol"].str.startswith(("00", "60"))]
    payload = payload[~payload["name"].str.upper().str.contains("ST", na=False)]
    payload = payload.sort_values("rank", ascending=True)
    payload = payload.drop_duplicates(subset=["symbol"], keep="first")
    return payload.reset_index(drop=True)
