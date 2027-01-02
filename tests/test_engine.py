"""BattMind's algorithm without Home Assistant: the worker jobs on a hand made Snapshot.

These tests run the same code as the worker thread, so a scenario can be set up at any
time of day and battery level without waiting for the clock.
"""
from __future__ import annotations

import datetime
import json

import pytest

from custom_components.battmind.utils.codec import decode, encode
from custom_components.battmind.const import POWERWALL_ACTION_STATES, SWITCH_SETTINGS, build_config
from custom_components.battmind.engine import BattMindEngine

from .engine_helpers import DAY, DEFAULT_ON_SWITCHES, OPTIONS, TEXTS, TZ, _power_values_db, plan, snapshot, started_engine


def test_the_switches_whose_default_was_changed_are_on_by_default() -> None:
    assert all(SWITCH_SETTINGS[key]["default"] is True for key in DEFAULT_ON_SWITCHES), DEFAULT_ON_SWITCHES


def test_the_engine_gives_the_price_provider_home_assistants_time_zone() -> None:
    """Price rows in UTC give the same prices as the same rows in local time: the engine passes the snapshot's time zone on."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))

    def buy_prices(utc: bool) -> dict:
        snap = snapshot(now, 50)
        if utc:
            for key in ("raw_today", "raw_tomorrow", "forecast"):
                for row in snap.price_data["attributes"]["sensor.price"][key]:
                    row["hour"] = datetime.datetime.fromisoformat(row["hour"]).astimezone(datetime.timezone.utc).isoformat()
        engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
        assert engine.run_job(snap, engine.startup, {}).error is None
        assert engine.run_job(snap, engine.update_grid_prices).error is None
        return dict(engine.price_provider.get_buy_prices())

    local = buy_prices(False)
    assert local and buy_prices(True) == local


@pytest.mark.parametrize("hour", [1, 5, 10, 18, 23])
@pytest.mark.parametrize("battery_level", [5, 50, 100])
def test_action_is_always_valid(hour: int, battery_level: float) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    engine = started_engine(now, battery_level)
    result = plan(engine, now, battery_level)
    assert result.states["powerwall_action"] in POWERWALL_ACTION_STATES
    assert result.states["current_charging_rule"]
    assert 0 <= result.states["battery_level_needed"] <= 100


def _action_times(result) -> tuple[datetime.datetime, datetime.datetime]:
    attributes = result.attributes["powerwall_action"]
    return datetime.datetime.fromisoformat(attributes["updated"]), datetime.datetime.fromisoformat(attributes["valid_until"])


@pytest.mark.parametrize(("cron_interval", "valid_minutes"), [(1, 15), (5, 15), (10, 30), (30, 90)])
def test_the_action_says_when_it_was_calculated_and_how_long_it_counts(cron_interval: int, valid_minutes: int) -> None:
    """Three planning intervals, at least 15 minutes: the blueprint's fail-safe needs no setting of its own."""
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    engine = started_engine(now, 50, options={"cron_interval": cron_interval})
    updated, valid_until = _action_times(plan(engine, now, 50))
    assert updated == now.replace(tzinfo=TZ)
    assert valid_until - updated == datetime.timedelta(minutes=valid_minutes)


@pytest.mark.parametrize("failing", ["cheap_grid_charge_hours", "plan_check_note"], ids=["before publishing", "after publishing"])
def test_a_failed_calculation_does_not_renew_the_action(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    engine = started_engine(now, 50)
    plan(engine, now, 50)

    def broken(*_, **__) -> None:
        raise RuntimeError("no plan")

    monkeypatch.setattr(engine, failing, broken)
    result = engine.run_job(snapshot(now + datetime.timedelta(minutes=5), 50), engine.charge_if_needed, False)
    assert result.error is None, result.error
    assert {"updated", "valid_until"}.isdisjoint(result.attributes.get("powerwall_action", {}))


@pytest.mark.parametrize(("fold", "offset"), [(0, 2), (1, 1)])
def test_the_action_times_are_right_in_both_hours_at_the_end_of_summer_time(fold: int, offset: int) -> None:
    """02:00-03:00 happens twice: an hour wrong here would run the fail-safe for a whole hour."""
    now = datetime.datetime(2026, 10, 25, 2, 50, fold=fold)
    engine = started_engine(now, 50)
    updated, valid_until = _action_times(plan(engine, now, 50))
    assert updated.utcoffset() == datetime.timedelta(hours=offset)
    expected = datetime.datetime(2026, 10, 25, 2, 50, tzinfo=datetime.timezone(datetime.timedelta(hours=offset)))
    assert updated == expected.astimezone(updated.tzinfo)
    # compared in real time: 15 minutes later, also when that is across the change
    assert valid_until.timestamp() - updated.timestamp() == 15 * 60


def test_hour_end_stores_power_values() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 59))
    engine = started_engine(now, 50)
    result = engine.run_job(snapshot(now, 50), engine.hour_end, now.replace(minute=0))
    assert result.error is None, result.error
    assert "power_values" in result.db_saves
    assert decode(result.db_saves["power_values"])[12]["power_consumption"][0][0] == now
    assert result.value["prices"]["buy_price"] == pytest.approx(1.0 + 0.6 + 0.12)


def test_startup_saves_every_database_losslessly() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    history = _power_values_db()
    result = engine.run_job(snapshot(now, 50), engine.startup, {"power_values": history})
    assert set(result.db_saves) == {"charging_history", "power_values", "kwh_avg_prices", "solar_available", "analysis"}
    assert decode(json.loads(json.dumps(result.db_saves["power_values"]))) == history


def test_codec_roundtrip() -> None:
    data = {
        0: {"a": [[datetime.datetime(2026, 1, 1, 12), 1.5]]},
        (1, 2): "tuple key",
        "__dt__": "reserved key",
        "nested": {"when": datetime.datetime(2026, 5, 5)},
    }
    assert decode(json.loads(json.dumps(encode(data)))) == data
