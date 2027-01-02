from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.hermes_memory import HermesMemory
from app.services.predict_funnel_service import PredictFunnelService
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


def test_hermes_memory_roundtrip_and_returning_ids(pg_dsn: str) -> None:
    memory = HermesMemory(dsn=pg_dsn)

    tid1 = memory.create_task("daily_review", "manual", {"symbols": ["600000"]})
    tid2 = memory.create_task("notice_review", "scheduled", {"count": 3})
    assert isinstance(tid1, int) and tid1 > 0
    assert isinstance(tid2, int) and tid2 > tid1

    memory.finish_task(
        tid1,
        status="succeeded",
        output_summary={"ok": True},
        observations={"note": "done"},
        tool_calls=[{"name": "get_funnel"}],
        elapsed_ms=123,
    )
    recent = memory.get_recent_tasks(limit=5)
    assert [t["id"] for t in recent] == [tid2, tid1]
    last_daily = memory.get_last_task("daily_review")
    assert last_daily is not None
    assert last_daily["id"] == tid1
    assert last_daily["output_summary"] == {"ok": True}
    assert last_daily["elapsed_ms"] == 123

    default_cfg = memory.get_monitor_config()
    assert default_cfg["enabled"] == 0
    saved_cfg = memory.save_monitor_config(
        system_prompt="custom prompt", interval_minutes=15, enabled=True
    )
    assert saved_cfg["system_prompt"] == "custom prompt"
    assert saved_cfg["interval_minutes"] == 15
    assert saved_cfg["enabled"] == 1

    mid1 = memory.create_monitor_message("消息1", trigger="scheduled")
    mid2 = memory.create_monitor_message("消息2", trigger="manual")
    assert isinstance(mid1, int) and mid1 > 0
    assert isinstance(mid2, int) and mid2 > mid1

    items, total = memory.list_monitor_messages(limit=1, offset=0, today_only=True)
    assert total == 2
    assert len(items) == 1
    assert items[0]["id"] == mid2
    assert items[0]["content"] == "消息2"

    all_items, all_total = memory.list_monitor_messages(
        limit=1, offset=1, today_only=False
    )
    assert all_total == 2
    assert len(all_items) == 1
    assert all_items[0]["id"] == mid1

    latest = memory.get_latest_monitor_message()
    assert latest is not None
    assert latest["id"] == mid2


def test_predict_funnel_service_persists_config_via_pg_dsn(pg_dsn: str) -> None:
    svc1 = PredictFunnelService(
        provider=SimpleNamespace(),  # type: ignore[arg-type]
        kronos_service=SimpleNamespace(),  # type: ignore[arg-type]
        dsn=pg_dsn,
    )
    updated = svc1.update_config({"top_k_boards": 6, "threshold_buy": 9.5})
    assert updated["top_k_boards"] == 6
    assert updated["threshold_buy"] == 9.5

    svc2 = PredictFunnelService(
        provider=SimpleNamespace(),  # type: ignore[arg-type]
        kronos_service=SimpleNamespace(),  # type: ignore[arg-type]
        persist_db_path=pg_dsn,
    )
    reloaded = svc2.get_config()
    assert reloaded["top_k_boards"] == 6
    assert reloaded["threshold_buy"] == 9.5
