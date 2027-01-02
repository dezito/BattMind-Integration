"""The battery in the engine without Home Assistant: its level and temperature when a sensor is lost, and its loss."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.const import POWERWALL_ACTION_STATES, build_config
from custom_components.battmind.engine import BattMindEngine

from .engine_helpers import DAY, OPTIONS, TEXTS, _power_values_db, charge_hours, plan, snapshot, started_engine


@pytest.mark.parametrize(
    ("temperature", "unit", "expected_action"),
    [(20, "°C", None), (-1, "°C", "battery_stopped"), (51, "°C", "battery_stopped"),
     (104, "°F", None), (122, "°F", None), (123, "°F", "battery_stopped"), (273.15, "K", None)],
)
def test_battery_temperature_safety(temperature: float, unit: str, expected_action: str | None) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    options = {**OPTIONS, "battery_temperature_entity_id": "sensor.battery_temperature",
               "battery_temperature_min": 0, "battery_temperature_max": 50}
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    snap = snapshot(now, 50)
    snap.entity_states["sensor.battery_temperature"] = str(temperature)
    snap.units["sensor.battery_temperature"] = unit
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    if expected_action is None:
        assert result.states["powerwall_action"] != "battery_stopped"
    else:
        assert result.states["powerwall_action"] == expected_action


@pytest.mark.parametrize("state", ["nan", "inf", "-inf"])
def test_battery_level_that_is_not_a_number_is_handled_like_an_unavailable_sensor(state: str) -> None:
    """A level of "nan" or "inf" used to stop the whole job (OverflowError rounding it): it is no battery level."""
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    results = {}
    for level in (state, "unavailable"):
        engine = started_engine(now, 50)
        result = engine.run_job(snapshot(now, level), engine.charge_if_needed, True)
        assert result.error is None, result.error
        assert result.states["powerwall_action"] in POWERWALL_ACTION_STATES
        results[level] = result.states["powerwall_action"]
    assert results[state] == results["unavailable"]


def test_last_numeric_skips_values_that_are_not_finite() -> None:
    from custom_components.battmind.utils.power import WindowCalculator

    cache = WindowCalculator.__new__(WindowCalculator)
    cache.buffers = {"sensor.level": [(1, 40.0), (2, float("nan")), (3, float("inf")), (4, None)]}
    assert cache.last_numeric("sensor.level") == 40.0
    cache.buffers = {"sensor.level": [(1, float("nan"))]}
    assert cache.last_numeric("sensor.level") is None


def test_last_numeric_is_only_used_while_the_sensor_was_lost_recently() -> None:
    import zoneinfo

    from custom_components.battmind.utils.power import WindowCalculator

    tz = zoneinfo.ZoneInfo("Europe/Copenhagen")
    at = lambda hour, minute=0: datetime.datetime(2026, 1, 5, hour, minute, tzinfo=tz).timestamp()  # noqa: E731
    cache = WindowCalculator({"sensor.level": [(at(8), 60.0), (at(9, 30), None)]}, {}, {}, tz)
    naive = lambda hour, minute=0: datetime.datetime(2026, 1, 5, hour, minute)  # noqa: E731
    assert cache.last_numeric("sensor.level", naive(9, 0)) == 60.0  # lost at 09:30: after the limit
    assert cache.last_numeric("sensor.level", naive(10, 0)) is None  # lost before the limit
    assert cache.last_numeric("sensor.level") == 60.0  # no limit
    # a level that never changed has an old row and nothing after it: the row is all there is
    cache.buffers = {"sensor.level": [(at(1), 100.0)]}
    assert cache.last_numeric("sensor.level", naive(0, 30)) == 100.0
    assert cache.last_numeric("sensor.level", naive(2, 0)) is None


def test_battery_level_falls_back_to_the_last_number_only_when_it_is_recent() -> None:
    """Level sensor unavailable: the last recorded number if the sensor was lost within the last 2 hours, else 100."""
    import zoneinfo

    from custom_components.battmind.engine.battery import Battery
    from custom_components.battmind.utils.power import WindowCalculator

    tz = zoneinfo.ZoneInfo("Europe/Copenhagen")
    now = datetime.datetime(2026, 1, 5, 12, 0)
    at = lambda hour, minute=0: datetime.datetime(2026, 1, 5, hour, minute, tzinfo=tz).timestamp()  # noqa: E731

    class Stub(Battery):
        def __init__(self, rows) -> None:
            self.config = {"home": {"entity_ids": {"powerwall_battery_level_entity_id": "sensor.level"}}}
            self._wc = WindowCalculator({"sensor.level": rows}, {}, {}, tz)

        def entity_state(self, entity_id):
            return "unavailable"

        def now(self):
            return now

    assert Stub([(at(10, 30), 42.0), (at(10, 45), None)]).get_battery_level() == 42.0  # lost 1 h 15 min ago
    assert Stub([(at(8, 0), 42.0), (at(9, 30), None)]).get_battery_level() == 100.0  # lost 2.5 hours ago
    assert Stub([]).get_battery_level() == 100.0


@pytest.mark.parametrize("state", [None, "unknown", "unavailable", "not-a-number", "nan", "inf"])
def test_unavailable_battery_temperature_stops_battery(state: str | None) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    options = {**OPTIONS, "battery_temperature_entity_id": "sensor.battery_temperature",
               "battery_temperature_min": 0, "battery_temperature_max": 50}
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    snap = snapshot(now, 50)
    if state is not None:
        snap.entity_states["sensor.battery_temperature"] = state
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert result.states["powerwall_action"] == "battery_stopped"


def test_round_trip_loss_in_price_and_battery_level() -> None:
    """1 kWh out of the battery costs price / (1 - loss); a grid kWh adds only sqrt(1 - loss) kWh."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = BattMindEngine(
        build_config({**OPTIONS, "powerwall_charge_discharge_loss": 0.2, "use_charge_discharge_loss_from_history": False}), "test", TEXTS
    )
    assert engine.run_job(snapshot(now, 5), engine.startup, {"power_values": _power_values_db()}).error is None
    plan(engine, now, 5)
    assert engine.calc_battery_loss_cost(1.0) == pytest.approx(0.25)
    assert engine.battery_efficiency() == pytest.approx(0.8**0.5)
    hours = charge_hours(engine)
    assert hours
    for ts in hours:
        session = engine.charge_hours[ts]
        assert session["battery_level"] == pytest.approx(engine.kwh_to_percentage(session["kWh"]) * 0.8**0.5, abs=0.05)


def _loss_days(count: int, soc_end: float = 50.0) -> dict:
    """Closed analysis days before DAY: each charged 10 kWh and gave back 6."""
    return {(DAY - datetime.timedelta(days=number)).isoformat():
            {"charged": 10.0, "discharged": 6.0, "soc_start": 50.0, "soc_end": soc_end} for number in range(1, count + 1)}


@pytest.mark.parametrize(
    ("days", "expected_loss"),
    [(_loss_days(1), 0.1), (_loss_days(5), 0.1), (_loss_days(6), 0.4),
     (_loss_days(5) | {DAY.isoformat(): {"charged": 10.0, "discharged": 6.0, "soc_start": 50.0, "soc_end": 50.0}}, 0.1)],
    ids=["one day", "just under", "six cycles", "today is not closed"],
)
def test_the_loss_of_the_analysis_days_is_used_after_six_full_cycles(days: dict, expected_loss: float) -> None:
    """The battery holds 10 kWh: six full cycles are 60 kWh charged on the days the measurement counts."""
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    engine.analysis_db["days"] = days
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))

    loss = engine.run_job(snapshot(now, 5), engine.get_charging_loss)
    efficiency = engine.run_job(snapshot(now, 5), engine.charging_efficiency)

    assert loss.value == pytest.approx(expected_loss)
    assert efficiency.value == pytest.approx((1 - expected_loss) ** 0.5)


def test_the_measured_loss_counts_a_change_of_the_battery_level_with_the_configured_efficiency() -> None:
    """Each day ends 10 % fuller: that kWh took 1 / sqrt(0.9) to charge. The efficiency of the loss in use can't be asked
    for it, as it comes from this loss. Energy that was in the battery before the days is no part of them."""
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    engine.analysis_db["days"] = _loss_days(7, soc_end=60.0)
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    loss = engine.run_job(snapshot(now, 5), engine.get_charging_loss)
    assert loss.error is None, loss.error
    assert loss.value == pytest.approx(1 - 6.0 / (10.0 - 1.0 / 0.9**0.5), abs=0.001)


def test_configured_efficiency_curves_override_the_round_trip_loss() -> None:
    options = {
        **OPTIONS,
        "battery_charging_efficiency_curve": {"1000": 80, "5000": 96},
        "battery_discharging_efficiency_curve": {"1000": 75, "5000": 95},
    }
    engine = BattMindEngine(build_config(options), "test", TEXTS)

    assert engine.charging_efficiency(1.0) == pytest.approx(0.8)
    assert engine.charging_efficiency(3.0) == pytest.approx(0.88)
    assert engine.discharging_efficiency(1.0) == pytest.approx(0.75)
    assert engine.battery_efficiency() == pytest.approx((0.96 * 0.95) ** 0.5)
    assert engine.calc_battery_loss_cost(1.0) == pytest.approx((1.0 - 0.96 * 0.95) / (0.96 * 0.95))
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50)
    snap.settings["enhance_battery_efficiency"] = False
    assert engine.run_job(snap, engine.charging_efficiency, 1.0).value == pytest.approx(0.9**0.5)
    assert engine.run_job(snap, engine.discharging_efficiency, 1.0).value == pytest.approx(0.9**0.5)
    assert engine.run_job(snap, engine.effective_round_trip_loss).value == pytest.approx(0.1)
