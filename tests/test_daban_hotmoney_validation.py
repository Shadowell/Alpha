"""#34 游资增量验证入口与分层模型 PIT 导出单测。

覆盖：
* ``collect_follow_signals`` 对合法 / 非法 ``entry_scene`` 的 PIT 校验与跨日收集；
* ``evaluate_hot_money_release`` 在空库返回 ``insufficient_data`` 且不抛 ``NameError``，
  以及在合成数据上可执行完整验证路径；
* ``strategy.first_limit_alpha.tiered_model.pit.__all__`` 所有导出符号均真实存在。

全部使用 ``tmp_path`` 合成库，不触碰仓库 ``data/*.db``、不访问网络。
"""

from __future__ import annotations

import contextlib
import json

import pytest

from app.services.pg_migrations import MARKET_PG_MIGRATIONS, migrate_namespace
from strategy.daban_hotmoney.follow import (
    ALLOWED_ENTRY_SCENES,
    REJECTED_ENTRY_SCENES,
    FollowConfig,
)
from strategy.daban_hotmoney.profile import SeatProfileConfig
from strategy.daban_hotmoney.sample_data import make_hotmoney_fixture, write_fixture_db
from strategy.daban_hotmoney.source import open_readonly
from strategy.daban_hotmoney.validation import (
    collect_follow_signals,
    evaluate_hot_money_release,
    main as validation_main,
)
from strategy.first_limit_alpha.tiered_model import pit


def _make_empty_db(pg_dsn: str) -> str:
    migrate_namespace(pg_dsn, "market", MARKET_PG_MIGRATIONS)
    return pg_dsn


@pytest.mark.parametrize("scene", [*REJECTED_ENTRY_SCENES, "unknown_scene", ""])
def test_collect_follow_signals_rejects_invalid_entry_scene(
    pg_dsn: str, scene: str
) -> None:
    db_path = _make_empty_db(pg_dsn)
    with contextlib.closing(open_readonly(db_path)) as conn:
        with pytest.raises(ValueError):
            collect_follow_signals(
                conn,
                dates=["2026-01-12"],
                config=FollowConfig(entry_scene=scene),
            )


@pytest.mark.parametrize("scene", ALLOWED_ENTRY_SCENES)
def test_collect_follow_signals_accepts_valid_entry_scenes_on_empty_db(
    pg_dsn: str, scene: str
) -> None:
    db_path = _make_empty_db(pg_dsn)
    dates = ["2026-01-09", "2026-01-12"]
    with contextlib.closing(open_readonly(db_path)) as conn:
        signals, stats = collect_follow_signals(
            conn,
            dates=dates,
            config=FollowConfig(entry_scene=scene),
        )
    assert signals == []
    assert stats["dates"] == len(dates)
    assert stats["signals_total"] == 0
    assert stats["dates_with_signals"] == 0
    assert stats["entry_scene"] == scene
    assert stats["per_date"] == {"2026-01-09": 0, "2026-01-12": 0}


def test_collect_follow_signals_on_synthetic_fixture(pg_dsn: str) -> None:
    rows = make_hotmoney_fixture(days=30, symbols=6, seed=7)
    db_path = write_fixture_db(pg_dsn, rows)
    target_dates = rows.dates[-3:-1]
    with contextlib.closing(open_readonly(db_path)) as conn:
        signals, stats = collect_follow_signals(
            conn,
            dates=target_dates,
            config=FollowConfig(entry_scene="next_open", min_alpha_score=0.5),
            profile_config=SeatProfileConfig(min_events=3, window_days=30),
        )
    assert stats["dates"] == len(target_dates)
    assert stats["signals_total"] == len(signals)
    assert stats["entry_scene"] == "next_open"
    assert sum(stats["per_date"].values()) == len(signals)


def test_evaluate_hot_money_release_empty_db_returns_insufficient_data(
    pg_dsn: str,
) -> None:
    db_path = _make_empty_db(pg_dsn)
    decision = evaluate_hot_money_release(
        db_path,
        as_of_date="2026-01-12",
        panel_dates=["2026-01-09", "2026-01-12"],
    )
    assert decision.verdict == "insufficient_data"
    assert decision.release_allowed is False
    assert decision.data_availability["usable_for_profiling"] is False
    assert decision.acceptance["seat_name_coverage_95"]["status"] == "partial_no_data"
    assert (
        decision.acceptance["oos_increment_and_fillable_backtest"]["status"]
        == "partial_no_data"
    )
    assert any("insufficient_data" in reason for reason in decision.blocked_by)
    serialized = json.loads(decision.to_json())
    assert serialized["verdict"] == "insufficient_data"


def test_evaluate_hot_money_release_with_fixture_and_scene_guard(
    pg_dsn: str,
) -> None:
    rows = make_hotmoney_fixture(days=20, symbols=6, seed=7)
    db_path = write_fixture_db(pg_dsn, rows)

    decision = evaluate_hot_money_release(
        db_path,
        as_of_date=rows.as_of(),
        panel_dates=rows.dates[-5:],
        profile_config=SeatProfileConfig(min_events=3, window_days=20),
        follow_config=FollowConfig(entry_scene="next_open"),
        run_backtest=False,
    )
    assert decision.verdict in {"reject", "keep"}
    assert decision.data_availability["usable_for_profiling"] is True
    assert decision.metrics["window_signals"]["entry_scene"] == "next_open"

    with pytest.raises(ValueError):
        evaluate_hot_money_release(
            db_path,
            as_of_date=rows.as_of(),
            panel_dates=rows.dates[-5:],
            profile_config=SeatProfileConfig(min_events=3, window_days=20),
            follow_config=FollowConfig(entry_scene="queue_t"),
            run_backtest=False,
        )


def test_pit_all_exports_exist() -> None:
    assert pit.__all__
    missing = [name for name in pit.__all__ if not hasattr(pit, name)]
    assert missing == []
    assert "left_date_max" not in pit.__all__


def test_validation_cli_runs_against_pg_dsn(pg_dsn: str, capsys) -> None:
    rows = make_hotmoney_fixture(days=15, symbols=5, seed=7)
    dsn = write_fixture_db(pg_dsn, rows)
    rc = validation_main(
        ["--db", dsn, "--as-of", rows.as_of(), "validate", "--dates-from", "5", "--skip-backtest"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] in {"reject", "keep"}
