"""Lost sensors and failed jobs never act or book in the favourable direction: no sale on the 100 % fail-safe level, one
row per hour however often the hour end is tried, no negative measured loss, and no forced mode while the calculation
keeps failing."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.energy.energy import POWER_VALUE_KEYS

from .engine_helpers import DAY, OPTIONS, TEXTS, _power_values_db, plan, snapshot, started_engine

NOW = datetime.datetime.combine(DAY, datetime.time(12, 30))
HOUR_END = datetime.datetime.combine(DAY, datetime.time(12, 59))
FORCED = ("grid_charging", "force_discharge", "force_solar_only_charging", "blocked_solar_charge")


# --- a sale needs a real battery level ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("level", "action"), [("80", "force_discharge"), ("unavailable", "discharge_allowed")])
def test_a_planned_sale_runs_only_on_a_real_battery_level(monkeypatch, level: str, action: str) -> None:
    engine = started_engine(NOW, 80)
    sale = NOW.replace(minute=0)
    monkeypatch.setattr(engine, "current_hour_in_charge_hours", lambda: None)
    monkeypatch.setattr(engine, "current_period_in_force_discharge", lambda: sale)
    monkeypatch.setattr(engine, "_plan_today", lambda: {"force_discharge_timestamps": {sale: {"emoji": ""}}})
    snap = snapshot(NOW, 80)
    snap.entity_states["sensor.battery_level"] = level
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert result.states["powerwall_action"] == action


# --- the hour end ------------------------------------------------------------------------------------------------------


def _hour_end_engine(monkeypatch) -> BattMindEngine:
    engine = started_engine(HOUR_END, 50)
    values = {**dict.fromkeys(POWER_VALUE_KEYS, 0.0), "powerwall_charging_consumption": 2000.0, "solar_production": 5000.0}
    monkeypatch.setattr(engine, "power_values", lambda *args, **kwargs: dict(values))
    monkeypatch.setattr(engine, "local_energy_available", lambda *args, **kwargs: 1234.0)
    monkeypatch.setattr(engine, "is_solar_configured", lambda: True)
    return engine


def _rows(engine: BattMindEngine) -> tuple[int, int]:
    """The rows of the hour of the day 12: (consumption history, solar history over every weather score)."""
    return (
        len(engine.power_values_db[12]["power_consumption"]),
        sum(len(rows) for rows in engine.solar_available_db.get(12, {}).values()),
    )


def _run_hour_end(engine: BattMindEngine, at: datetime.datetime):
    return engine.run_job(snapshot(at, 50), engine.hour_end, at.replace(minute=0, second=0))


def test_a_retried_hour_end_stores_the_hour_once(monkeypatch) -> None:
    engine = _hour_end_engine(monkeypatch)
    consumption, solar = _rows(engine)
    working = engine.charging_history

    def no_price(*args, **kwargs):
        raise ValueError("Buy or sell price not found")

    monkeypatch.setattr(engine, "charging_history", no_price)
    counted = []
    for seconds in (0, 2, 6):
        failed = _run_hour_end(engine, HOUR_END + datetime.timedelta(seconds=seconds))
        assert failed.error is not None
        counted.append(failed.solar_kwh_increment)
    assert counted == [pytest.approx(2.0), 0.0, 0.0]  # once, also when every attempt fails
    assert _rows(engine) == (consumption + 1, solar + 1)

    monkeypatch.setattr(engine, "charging_history", working)
    done = _run_hour_end(engine, HOUR_END + datetime.timedelta(seconds=14))
    assert done.error is None, done.error
    assert done.solar_kwh_increment == 0.0
    assert _rows(engine) == (consumption + 1, solar + 1)

    # the same hour of the next day is a new row and is counted again
    next_day = _run_hour_end(engine, HOUR_END + datetime.timedelta(days=1))
    assert next_day.error is None, next_day.error
    assert next_day.solar_kwh_increment == pytest.approx(2.0)
    assert _rows(engine) == (consumption + 2, solar + 2)


def test_a_retry_with_another_forecast_leaves_one_solar_row_of_the_hour(monkeypatch) -> None:
    engine = _hour_end_engine(monkeypatch)
    scores = iter([0.0, 100.0])
    monkeypatch.setattr(engine, "get_forecast", lambda timestamp: {})
    monkeypatch.setattr(engine, "forecast_score", lambda forecast: next(scores))
    for seconds in (0, 2):
        at = HOUR_END + datetime.timedelta(seconds=seconds)
        assert engine.run_job(snapshot(at, 50), engine.solar_available_append_to_db, 500.0).error is None
    rows = [row for score in engine.solar_available_db[12].values() for row in score]
    assert [row[0] for row in rows] == [HOUR_END + datetime.timedelta(seconds=2)]


# --- the measured round trip loss --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("count", "discharged", "level"), [(6, 12.0, 50.0), (6, 6.0, None)], ids=["more came out than went in", "no level of the days"]
)
def test_a_loss_that_can_not_be_measured_is_the_configured_one(count: int, discharged: float, level: float | None) -> None:
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    engine.analysis_db["days"] = {
        (NOW.date() - datetime.timedelta(days=number)).isoformat():
        {"charged": 10.0, "discharged": discharged, "soc_start": level, "soc_end": level} for number in range(1, count + 1)}
    snap = snapshot(NOW, 5)
    assert engine.run_job(snap, engine.get_charging_loss).value == pytest.approx(0.1)
    assert engine.run_job(snap, engine.charging_efficiency).value == pytest.approx(0.9**0.5)


# --- a calculation that keeps failing ----------------------------------------------------------------------------------


def _broken(*args, **kwargs):
    raise RuntimeError("prices")


def _failing_engine(monkeypatch, action: str, options: dict | None = None) -> BattMindEngine:
    engine = BattMindEngine(build_config({**OPTIONS, **(options or {})}), "test", TEXTS)
    assert engine.run_job(snapshot(NOW, 50), engine.startup, {"power_values": _power_values_db()}).error is None
    engine.last_powerwall_action = engine._published_action = action
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _broken)
    return engine


def _calculate(engine: BattMindEngine, minutes: int, extra_states: dict | None = None):
    snap = snapshot(NOW + datetime.timedelta(minutes=minutes), 50)
    snap.entity_states.update(extra_states or {})
    result = engine.run_job(snap, engine.charge_if_needed, False)
    assert result.error is None, result.error
    return result


@pytest.mark.parametrize("forced", FORCED)
def test_the_second_failure_in_a_row_ends_a_forced_mode(monkeypatch, forced: str) -> None:
    engine = _failing_engine(monkeypatch, forced)
    assert "powerwall_action" not in _calculate(engine, 5).states  # one failure switches nothing
    result = _calculate(engine, 10)
    assert result.states["powerwall_action"] == "discharge_allowed"
    assert engine.last_powerwall_action == engine._published_action == "discharge_allowed"
    assert engine._plan_tally["action"] == "discharge_allowed"
    assert {"updated", "valid_until"}.isdisjoint(result.attributes.get("powerwall_action", {}))


def test_a_success_between_two_failures_starts_the_count_again(monkeypatch) -> None:
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(NOW, 50), engine.startup, {"power_values": _power_values_db()}).error is None
    working = engine.cheap_grid_charge_hours
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _broken)
    _calculate(engine, 5)
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", working)
    plan(engine, NOW + datetime.timedelta(minutes=10), 50)
    engine.last_powerwall_action = engine._published_action = "grid_charging"
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _broken)
    assert "powerwall_action" not in _calculate(engine, 15).states


def test_a_test_hold_that_never_reached_the_sensor_does_not_keep_a_forced_mode(monkeypatch) -> None:
    engine = _failing_engine(monkeypatch, "grid_charging")
    _calculate(engine, 5)
    result = engine.run_job(snapshot(NOW + datetime.timedelta(minutes=10), 50), engine.automation_test_hold, "force_discharge", 900)
    assert result.value == "not_published"
    assert result.states["powerwall_action"] == "discharge_allowed"
    assert engine.last_powerwall_action == engine._published_action == "discharge_allowed"


def test_a_stopped_battery_stays_stopped_when_the_calculation_fails(monkeypatch) -> None:
    engine = _failing_engine(monkeypatch, "battery_stopped")
    _calculate(engine, 5)
    assert "powerwall_action" not in _calculate(engine, 10).states
    assert engine.last_powerwall_action == "battery_stopped"


@pytest.mark.parametrize("temperature", ["60", "unavailable"])
def test_an_unsafe_temperature_stops_the_battery_also_while_the_calculation_fails(monkeypatch, temperature: str) -> None:
    options = {"battery_temperature_entity_id": "sensor.battery_temperature",
               "battery_temperature_min": 0, "battery_temperature_max": 50}
    engine = _failing_engine(monkeypatch, "grid_charging", options)
    states = {"sensor.battery_temperature": temperature}
    _calculate(engine, 5, states)
    assert _calculate(engine, 10, states).states["powerwall_action"] == "battery_stopped"


def test_a_malformed_analysis_day_is_left_out_of_the_measured_loss() -> None:
    """From a restored or imported database: it must not stop the calculations."""
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    good = {"charged": 10.0, "discharged": 6.0, "soc_start": 50.0, "soc_end": 50.0}
    engine.analysis_db["days"] = {(NOW.date() - datetime.timedelta(days=number)).isoformat(): good for number in range(1, 7)}
    engine.analysis_db["days"].update({"2026-01-01": None, "2026-01-02": "x", 5: good})
    loss = engine.run_job(snapshot(NOW, 5), engine.get_charging_loss)
    assert loss.error is None, loss.error
    assert loss.value == pytest.approx(0.4)
