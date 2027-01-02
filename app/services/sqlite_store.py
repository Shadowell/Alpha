from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from psycopg import sql

from app.services.pg_migrations import FUNNEL_PG_MIGRATIONS, migrate_namespace
from app.services.pg_pool import (
    pg_connection,
    resolve_database_url,
    resolve_schema,
)
from app.services.time_utils import now_cn


class SQLiteStateStore:
    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        dsn: str | None = None,
    ) -> None:
        self.dsn = resolve_database_url(dsn or db_path)
        # Schema is created/upgraded once per process start; read/write paths
        # below never execute DDL.
        migrate_namespace(self.dsn, "funnel", FUNNEL_PG_MIGRATIONS)
        self._ensure_funnel_history_table()

    def _ensure_funnel_history_table(self) -> None:
        """兼容确保 funnel Schema 下 funnel_state_history 表存在（与 pg_migrations v4 对齐）。"""
        schema = resolve_schema("funnel")
        qualified_name = f'"{schema}"."funnel_state_history"'
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                "SELECT to_regclass(%s) IS NOT NULL AS exists",
                (qualified_name,),
            ).fetchone()
            if row is not None and bool(row["exists"]):
                return
            lock_key = f"{schema}:funnel_state_history"
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))
            table_ident = sql.SQL("{}.{}").format(
                sql.Identifier(schema), sql.Identifier("funnel_state_history")
            )
            conn.execute(
                sql.SQL(
                    """
                    CREATE TABLE IF NOT EXISTS {} (
                        trade_date TEXT PRIMARY KEY,
                        entries_json TEXT NOT NULL,
                        hot_concepts_json TEXT NOT NULL,
                        hot_stocks_json TEXT NOT NULL,
                        stats_json TEXT NOT NULL DEFAULT '{{}}',
                        updated_at TEXT NOT NULL
                    )
                    """
                ).format(table_ident)
            )
            conn.execute(
                sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {}(trade_date DESC)").format(
                    sql.Identifier("idx_funnel_history_date"),
                    table_ident,
                )
            )

    def get_kv(self, key: str) -> Any | None:
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                "SELECT value_json FROM kv_store WHERE key = %s",
                (key,),
            ).fetchone()
            if row is None:
                return None
            return self._loads_json(row["value_json"], default=None)

    def set_kv(self, key: str, value: Any) -> None:
        with pg_connection(self.dsn) as conn:
            conn.execute(
                """
                INSERT INTO kv_store (key, value_json, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, self._dumps_json(value), now_cn().isoformat()),
            )

    def load_state(self) -> dict[str, Any] | None:
        with pg_connection(self.dsn) as conn:
            row = conn.execute("SELECT * FROM funnel_state WHERE id = 1").fetchone()
            if row is None:
                return None

            return {
                "trade_date": row["trade_date"],
                "entries": self._loads_json(row["entries_json"], default={}),
                "hot_concepts": self._loads_json(row["hot_concepts_json"], default=[]),
                "hot_stocks": self._loads_json(row["hot_stocks_json"], default=[]),
                "updated_at": row["updated_at"],
                "hot_stocks_updated_at": row["hot_stocks_updated_at"]
                or row["updated_at"],
                "frozen": bool(row["frozen"]),
            }

    def save_state(self, payload: dict[str, Any]) -> None:
        with pg_connection(self.dsn) as conn:
            conn.execute(
                """
                INSERT INTO funnel_state (
                    id, trade_date, entries_json, hot_concepts_json, hot_stocks_json,
                    updated_at, hot_stocks_updated_at, frozen
                ) VALUES (1, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(id) DO UPDATE SET
                    trade_date = excluded.trade_date,
                    entries_json = excluded.entries_json,
                    hot_concepts_json = excluded.hot_concepts_json,
                    hot_stocks_json = excluded.hot_stocks_json,
                    updated_at = excluded.updated_at,
                    hot_stocks_updated_at = excluded.hot_stocks_updated_at,
                    frozen = excluded.frozen
                """,
                (
                    payload.get("trade_date", ""),
                    self._dumps_json(payload.get("entries", {})),
                    self._dumps_json(payload.get("hot_concepts", [])),
                    self._dumps_json(payload.get("hot_stocks", [])),
                    payload.get("updated_at", ""),
                    payload.get("hot_stocks_updated_at")
                    or payload.get("updated_at", ""),
                    1 if payload.get("frozen", False) else 0,
                ),
            )

    def save_funnel_history(self, trade_date: str, payload: dict[str, Any]) -> None:
        """归档指定交易日的三池与热门快照至 funnel_state_history（按日幂等覆盖）。"""
        clean_date = str(trade_date or payload.get("trade_date") or "").strip()
        if not clean_date:
            return
        entries = payload.get("entries") or {}
        raw_stats = payload.get("stats")
        if isinstance(raw_stats, Mapping):
            stats: dict[str, Any] = dict(raw_stats)
        else:
            counts: dict[str, int] = {"candidate": 0, "focus": 0, "buy": 0}
            if isinstance(entries, Mapping):
                for item in entries.values():
                    if isinstance(item, Mapping):
                        pool_name = str(item.get("pool") or "")
                        if pool_name in counts:
                            counts[pool_name] += 1
            stats = counts
        updated_at = str(payload.get("updated_at") or now_cn().isoformat())
        with pg_connection(self.dsn) as conn:
            conn.execute(
                """
                INSERT INTO funnel_state_history (
                    trade_date, entries_json, hot_concepts_json, hot_stocks_json,
                    stats_json, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT(trade_date) DO UPDATE SET
                    entries_json = excluded.entries_json,
                    hot_concepts_json = excluded.hot_concepts_json,
                    hot_stocks_json = excluded.hot_stocks_json,
                    stats_json = excluded.stats_json,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_date,
                    self._dumps_json(entries),
                    self._dumps_json(payload.get("hot_concepts", [])),
                    self._dumps_json(payload.get("hot_stocks", [])),
                    self._dumps_json(stats),
                    updated_at,
                ),
            )

    def load_funnel_history(self, trade_date: str) -> dict[str, Any] | None:
        """读取指定历史交易日已归档的三池快照；未归档返回 None。"""
        clean_date = str(trade_date or "").strip()
        if not clean_date:
            return None
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                """
                SELECT trade_date, entries_json, hot_concepts_json, hot_stocks_json,
                       stats_json, updated_at
                FROM funnel_state_history
                WHERE trade_date = %s
                """,
                (clean_date,),
            ).fetchone()
            if row is None:
                return None
            return {
                "trade_date": row["trade_date"],
                "entries": self._loads_json(row["entries_json"], default={}),
                "hot_concepts": self._loads_json(row["hot_concepts_json"], default=[]),
                "hot_stocks": self._loads_json(row["hot_stocks_json"], default=[]),
                "stats": self._loads_json(row["stats_json"], default={}),
                "updated_at": row["updated_at"],
            }

    def list_funnel_history_dates(self, limit: int = 60) -> list[str]:
        """按日期倒序返回已归档的历史交易日列表。"""
        safe_limit = max(1, min(int(limit), 365))
        with pg_connection(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT trade_date
                FROM funnel_state_history
                ORDER BY trade_date DESC
                LIMIT %s
                """,
                (safe_limit,),
            ).fetchall()
            return [str(r["trade_date"]) for r in rows if r.get("trade_date")]

    def get_active_strategy_profile(self) -> dict[str, Any] | None:
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                """
                SELECT id, name, config_json, updated_at
                FROM strategy_profiles
                WHERE is_active = 1
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            return {
                "id": int(row["id"]),
                "name": row["name"],
                "config": self._loads_json(row["config_json"], default={}),
                "updated_at": row["updated_at"],
            }

    def upsert_single_active_strategy_profile(
        self, name: str, config: dict[str, Any], updated_at: str
    ) -> dict[str, Any]:
        with pg_connection(self.dsn) as conn:
            conn.execute(
                "UPDATE strategy_profiles SET is_active = 0 WHERE is_active = 1"
            )
            row = conn.execute(
                """
                INSERT INTO strategy_profiles(name, config_json, is_active, updated_at)
                VALUES (%s, %s, 1, %s)
                RETURNING id, name, config_json, updated_at
                """,
                (name, self._dumps_json(config), updated_at),
            ).fetchone()

        if row is not None:
            return {
                "id": int(row["id"]),
                "name": row["name"],
                "config": self._loads_json(row["config_json"], default={}),
                "updated_at": row["updated_at"],
            }
        return {"id": 0, "name": name, "config": config, "updated_at": updated_at}

    def load_notice_state(self) -> dict[str, Any] | None:
        with pg_connection(self.dsn) as conn:
            row = conn.execute("SELECT * FROM notice_state WHERE id = 1").fetchone()
            if row is None:
                return None
            return {
                "trade_date": row["trade_date"],
                "entries": self._loads_json(row["entries_json"], default={}),
                "updated_at": row["updated_at"],
                "llm_enabled": bool(row["llm_enabled"]),
                "source": row["source"] or "",
            }

    def save_notice_state(self, payload: dict[str, Any]) -> None:
        with pg_connection(self.dsn) as conn:
            conn.execute(
                """
                INSERT INTO notice_state(
                    id, trade_date, entries_json, updated_at, llm_enabled, source
                )
                VALUES (1, %s, %s, %s, %s, %s)
                ON CONFLICT(id) DO UPDATE SET
                    trade_date = excluded.trade_date,
                    entries_json = excluded.entries_json,
                    updated_at = excluded.updated_at,
                    llm_enabled = excluded.llm_enabled,
                    source = excluded.source
                """,
                (
                    payload.get("trade_date", ""),
                    self._dumps_json(payload.get("entries", {})),
                    payload.get("updated_at", ""),
                    1 if payload.get("llm_enabled", False) else 0,
                    payload.get("source", ""),
                ),
            )

    # ─── 自定义策略 CRUD ───

    def list_custom_strategies(self) -> list[dict[str, Any]]:
        with pg_connection(self.dsn) as conn:
            rows = conn.execute(
                """
                SELECT id, name, description, rules_json, is_builtin, is_default,
                       created_at, updated_at
                FROM custom_strategies
                ORDER BY is_builtin DESC, name ASC
                """
            ).fetchall()
            return [self._strategy_row_to_dict(r) for r in rows]

    def get_custom_strategy(self, strategy_id: str) -> dict[str, Any] | None:
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                """
                SELECT id, name, description, rules_json, is_builtin, is_default,
                       created_at, updated_at
                FROM custom_strategies
                WHERE id = %s
                """,
                (strategy_id,),
            ).fetchone()
            return self._strategy_row_to_dict(row) if row else None

    def get_default_custom_strategy(self) -> dict[str, Any] | None:
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                """
                SELECT id, name, description, rules_json, is_builtin, is_default,
                       created_at, updated_at
                FROM custom_strategies
                WHERE is_default = 1
                ORDER BY updated_at DESC
                LIMIT 1
                """
            ).fetchone()
            return self._strategy_row_to_dict(row) if row else None

    def upsert_custom_strategy(self, payload: dict[str, Any]) -> dict[str, Any]:
        sid = str(payload.get("id") or "").strip()
        if not sid:
            sid = uuid.uuid4().hex
        now = now_cn().isoformat(timespec="seconds")
        with pg_connection(self.dsn) as conn:
            existing = conn.execute(
                "SELECT id, created_at, is_builtin FROM custom_strategies WHERE id = %s",
                (sid,),
            ).fetchone()
            created_at = existing["created_at"] if existing else now
            is_builtin = bool(payload.get("is_builtin", False))
            if existing:
                is_builtin = bool(existing["is_builtin"])  # builtin 不可改成 false
            row = conn.execute(
                """
                INSERT INTO custom_strategies (
                    id, name, description, rules_json, is_builtin, is_default,
                    created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    rules_json = excluded.rules_json,
                    is_default = excluded.is_default,
                    updated_at = excluded.updated_at
                RETURNING id, name, description, rules_json, is_builtin, is_default,
                          created_at, updated_at
                """,
                (
                    sid,
                    str(payload.get("name", "未命名策略")),
                    str(payload.get("description", "")),
                    self._dumps_json(payload.get("rules", [])),
                    1 if is_builtin else 0,
                    1 if payload.get("is_default") else 0,
                    created_at,
                    now,
                ),
            ).fetchone()
        return self._strategy_row_to_dict(row)

    def delete_custom_strategy(self, strategy_id: str) -> bool:
        with pg_connection(self.dsn) as conn:
            row = conn.execute(
                "SELECT is_builtin FROM custom_strategies WHERE id = %s",
                (strategy_id,),
            ).fetchone()
            if not row:
                return False
            if int(row["is_builtin"]) == 1:
                raise ValueError("内置策略不可删除")
            conn.execute("DELETE FROM custom_strategies WHERE id = %s", (strategy_id,))
            return True

    def set_default_custom_strategy(self, strategy_id: str) -> bool:
        with pg_connection(self.dsn) as conn:
            exists = conn.execute(
                "SELECT 1 FROM custom_strategies WHERE id = %s",
                (strategy_id,),
            ).fetchone()
            if not exists:
                return False
            conn.execute(
                "UPDATE custom_strategies SET is_default = 0 WHERE is_default = 1"
            )
            conn.execute(
                "UPDATE custom_strategies SET is_default = 1 WHERE id = %s",
                (strategy_id,),
            )
            return True

    def ensure_builtin_custom_strategies(self, defaults: list[dict[str, Any]]) -> int:
        """幂等写入内置策略：仅当 id 不存在时插入（保留用户修改）。返回新插入条数。"""
        inserted = 0
        now = now_cn().isoformat(timespec="seconds")
        with pg_connection(self.dsn) as conn:
            for s in defaults:
                sid = str(s.get("id") or "").strip()
                if not sid:
                    continue
                row = conn.execute(
                    """
                    INSERT INTO custom_strategies (
                        id, name, description, rules_json, is_builtin, is_default,
                        created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, 1, %s, %s, %s)
                    ON CONFLICT(id) DO NOTHING
                    RETURNING id
                    """,
                    (
                        sid,
                        str(s.get("name", "内置策略")),
                        str(s.get("description", "")),
                        self._dumps_json(s.get("rules", [])),
                        1 if s.get("is_default") else 0,
                        str(s.get("created_at") or now),
                        str(s.get("updated_at") or now),
                    ),
                ).fetchone()
                if row is not None:
                    inserted += 1
            # 若没有任何 is_default=1 的策略，把 defaults 里第一个 is_default 的设为默认
            any_default = conn.execute(
                "SELECT 1 FROM custom_strategies WHERE is_default = 1 LIMIT 1"
            ).fetchone()
            if not any_default:
                for s in defaults:
                    if s.get("is_default"):
                        conn.execute(
                            "UPDATE custom_strategies SET is_default = 1 WHERE id = %s",
                            (str(s["id"]),),
                        )
                        break
        return inserted

    def _strategy_row_to_dict(self, row: Mapping[str, Any] | None) -> dict[str, Any]:
        if row is None:
            return {}
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "rules": self._loads_json(row["rules_json"], default=[]),
            "is_builtin": bool(row["is_builtin"]),
            "is_default": bool(row["is_default"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _dumps_json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    @staticmethod
    def _loads_json(raw: str | None, default: Any) -> Any:
        if not raw:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default


StateStore = SQLiteStateStore

__all__ = ["SQLiteStateStore", "StateStore"]
