from __future__ import annotations

import pytest

from app.services.sqlite_store import SQLiteStateStore, StateStore


def test_sqlite_state_store_roundtrip(pg_dsn: str) -> None:
    assert StateStore is SQLiteStateStore
    store = SQLiteStateStore(dsn=pg_dsn)

    payload = {
        "trade_date": "2026-04-09",
        "entries": {"000001": {"symbol": "000001", "score": 66.5}},
        "hot_concepts": [{"name": "算力", "heat": 0.91}],
        "hot_stocks": [{"rank": 1, "symbol": "000001", "name": "平安银行"}],
        "updated_at": "2026-04-09T18:50:00+08:00",
        "frozen": True,
    }

    store.save_state(payload)
    loaded = store.load_state()

    assert loaded is not None
    assert loaded["trade_date"] == payload["trade_date"]
    assert loaded["entries"]["000001"]["score"] == 66.5
    assert loaded["hot_concepts"][0]["name"] == "算力"
    assert loaded["hot_stocks"][0]["symbol"] == "000001"
    assert loaded["frozen"] is True


def test_state_store_kv_notice_profile_and_custom_strategies(pg_dsn: str) -> None:
    store = StateStore(pg_dsn)

    assert store.get_kv("missing") is None
    store.set_kv("alpha_key", {"v": 1})
    store.set_kv("alpha_key", {"v": 2})
    assert store.get_kv("alpha_key") == {"v": 2}

    p1 = store.upsert_single_active_strategy_profile(
        name="p1", config={"a": 1}, updated_at="2026-04-09T10:00:00+08:00"
    )
    p2 = store.upsert_single_active_strategy_profile(
        name="p2", config={"a": 2}, updated_at="2026-04-09T11:00:00+08:00"
    )
    assert p2["id"] > p1["id"]
    active = store.get_active_strategy_profile()
    assert active is not None
    assert active["name"] == "p2"
    assert active["config"] == {"a": 2}

    store.save_notice_state(
        {
            "trade_date": "2026-04-09",
            "entries": {"600000": {"score": 90}},
            "updated_at": "2026-04-09T12:00:00+08:00",
            "llm_enabled": True,
            "source": "em",
        }
    )
    notice = store.load_notice_state()
    assert notice is not None
    assert notice["llm_enabled"] is True
    assert notice["source"] == "em"

    defaults = [
        {
            "id": "builtin_1",
            "name": "内置策略",
            "description": "默认内置",
            "rules": [{"rule_code": "price_range", "enabled": True, "params": {}}],
            "is_default": True,
        }
    ]
    assert store.ensure_builtin_custom_strategies(defaults) == 1
    assert store.ensure_builtin_custom_strategies(defaults) == 0

    custom = store.upsert_custom_strategy(
        {
            "id": "user_1",
            "name": "自定义策略",
            "description": "测试",
            "rules": [],
            "is_default": False,
        }
    )
    assert custom["id"] == "user_1"
    assert store.set_default_custom_strategy("user_1") is True
    default_s = store.get_default_custom_strategy()
    assert default_s is not None
    assert default_s["id"] == "user_1"
    assert len(store.list_custom_strategies()) == 2

    with pytest.raises(ValueError, match="内置策略不可删除"):
        store.delete_custom_strategy("builtin_1")
    assert store.delete_custom_strategy("user_1") is True
    assert store.get_custom_strategy("user_1") is None
