"""BattMind's algorithm without Home Assistant: the worker jobs on a hand made Snapshot.

These tests run the same code as the worker thread, so a scenario can be set up at any
time of day and battery level without waiting for the clock.
"""
from __future__ import annotations

import datetime
import json
import math
import zoneinfo
from copy import deepcopy
from pathlib import Path

import pytest

from custom_components.battmind.utils.codec import decode, encode
from custom_components.battmind.const import (
    ACTION_SWITCHES,
    CONTROLLABLE_ACTIONS,
    POWERWALL_ACTION_STATES,
    SWITCH_SETTINGS,
    build_config,
    default_options,
    supported_action,
    unsupported_actions,
)
from custom_components.battmind.engine import BattMindEngine, Snapshot
from custom_components.battmind.engine.energy.energy import POWER_VALUE_KEYS, derive_power_values

TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")
DAY = datetime.date(2026, 10, 22)
CHEAP_HOURS = set(range(7)) | {21, 22, 23}
EXPENSIVE_HOURS = set(range(17, 21))

OPTIONS = {
    **default_options(),
    "powerwall_battery_level_entity_id": "sensor.battery_level",
    "powerwall_watt_flow_entity_id": "sensor.battery_power",
    "power_consumption_entity_id": "sensor.consumption",
    "energidataservice_buy_entity_id": "sensor.price",
}


def _texts() -> dict[str, str]:
    """The Danish runtime texts, flattened like the coordinator does."""
    path = Path(__file__).parents[1] / "custom_components" / "battmind" / "texts" / "da.json"
    texts: dict[str, str] = {}

    def flatten(data: dict, prefix: str = "") -> None:
        for key, value in data.items():
            if isinstance(value, dict):
                flatten(value, f"{prefix}{key}.")
            else:
                texts[f"{prefix}{key}"] = value

    flatten(json.loads(path.read_text(encoding="utf-8")))
    return texts


TEXTS = _texts()


def _price_rows(day: datetime.date, base: float) -> list[dict]:
    rows = []
    for hour in range(24):
        price = base + (1.5 if hour in EXPENSIVE_HOURS else 0.6 if 7 <= hour <= 16 else 0.0) + hour / 100
        rows.append({"hour": datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ).isoformat(), "price": round(price, 3)})
    return rows


def _power_values_db() -> dict:
    """10 days of history: 600 W, 1500 W in the evening."""
    database = {}
    for hour in range(24):
        watt = 1500.0 if 17 <= hour <= 21 else 600.0
        stamps = [datetime.datetime.combine(DAY - datetime.timedelta(days=day + 1), datetime.time(hour, 59)) for day in range(10)]
        values = {
            "power_consumption": watt,
            "ignored_consumption": 0.0,
            "powerwall_charging_consumption": 0.0,
            "powerwall_discharging_consumption": 0.0,
            "solar_production": 0.0,
            "power_consumption_without_ignored": watt,
            "power_consumption_without_all_exclusion": watt,
        }
        database[hour] = {key: [[stamp, value] for stamp in stamps] for key, value in values.items()}
    return database


# The switches whose default was changed to on (other switches that were always on are not pinned). The helper pins them off under the settings of a test, so a test that does not
# set them still plans and measures as the plan did before they were on by default; a test of one of them sets it, and
# the tests of the defaults ask for features_off=False.
DEFAULT_ON_SWITCHES = (
    "solar_forecast_correction", "learn_battery_capacity", "auto_forecast_type", "export_stop_enabled",
)


def test_the_switches_whose_default_was_changed_are_on_by_default() -> None:
    assert all(SWITCH_SETTINGS[key]["default"] is True for key in DEFAULT_ON_SWITCHES), DEFAULT_ON_SWITCHES


def snapshot(now: datetime.datetime, battery_level: float, settings: dict | None = None, *, features_off: bool = True) -> Snapshot:
    tomorrow = now.date() + datetime.timedelta(days=1)
    price_attributes = {
        "raw_today": _price_rows(now.date(), 1.0),
        "raw_tomorrow": _price_rows(tomorrow, 0.8),
        "tomorrow_valid": True,
        "forecast": _price_rows(tomorrow + datetime.timedelta(days=1), 0.9) + _price_rows(tomorrow + datetime.timedelta(days=2), 1.1),
    }
    return Snapshot(
        now=now,
        tz=TZ,
        settings={**dict.fromkeys(DEFAULT_ON_SWITCHES, False), **(settings or {})} if features_off else dict(settings or {}),
        entity_states={"sensor.battery_level": str(battery_level), "sensor.battery_power": "0", "sensor.consumption": "650", "sensor.price": "1.2"},
        units={"sensor.battery_power": "W", "sensor.consumption": "W"},
        price_data={"attributes": {"sensor.price": price_attributes}, "values": {}},
    )


def started_engine(now: datetime.datetime, battery_level: float, with_history: bool = True, options: dict | None = None) -> BattMindEngine:
    engine = BattMindEngine(build_config({**OPTIONS, **(options or {})}), "test", TEXTS)
    databases = {"power_values": _power_values_db()} if with_history else {}
    result = engine.run_job(snapshot(now, battery_level), engine.startup, databases)
    assert result.error is None, result.error
    return engine


def plan(engine: BattMindEngine, now: datetime.datetime, battery_level: float, settings: dict | None = None):
    result = engine.run_job(snapshot(now, battery_level, settings), engine.charge_if_needed, True)
    assert result.error is None, result.error
    return result


def charge_hours(engine: BattMindEngine) -> list[datetime.datetime]:
    return sorted(ts for ts in engine.charge_hours if isinstance(ts, datetime.datetime))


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


# only the rules that charge for the own consumption from the cheap hours
CHEAPEST_ONLY = {"optimizer_control": False, "most_expensive_planner": False, "grid_charge_to_sell": False, "most_profit": False}


@pytest.mark.parametrize("battery_level", [5, 50])
def test_grid_charging_only_in_cheap_hours(battery_level: float) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, battery_level)
    plan(engine, now, battery_level, CHEAPEST_ONLY)
    hours = charge_hours(engine)
    assert hours, "an empty battery and 1.5/kWh price spread should give grid charging"
    assert not [ts for ts in hours if ts.hour not in CHEAP_HOURS]
    assert not [ts for ts in hours if ts.hour in EXPENSIVE_HOURS]


def test_default_rules_never_charge_in_the_expensive_hours() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 5)
    plan(engine, now, 5)
    assert charge_hours(engine)
    assert not [ts for ts in charge_hours(engine) if ts.hour in EXPENSIVE_HOURS]


def test_low_battery_charges_before_the_morning_price_rise() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(5, 30))
    engine = started_engine(now, 5)
    result = plan(engine, now, 5)
    assert result.states["powerwall_action"] == "grid_charging"
    assert datetime.datetime.combine(DAY, datetime.time(5)) in charge_hours(engine)


def test_full_battery_does_not_charge_today() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(5, 30))
    engine = started_engine(now, 100)
    result = plan(engine, now, 100, CHEAPEST_ONLY)
    assert result.states["powerwall_action"] != "grid_charging"
    assert not [ts for ts in charge_hours(engine) if ts.date() == DAY]


def test_new_sell_prices_alone_trigger_a_new_plan() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(5, 30))
    engine = started_engine(now, 50)
    snap = snapshot(now, 50)
    before = engine.run_job(snap, engine.plan_inputs_hash).value
    engine.sell_price_cache = {**engine.sell_price_cache, "prices": {datetime.datetime.combine(DAY, datetime.time(18)): 9.99}}
    assert engine.run_job(snap, engine.plan_inputs_hash).value != before


def test_full_battery_is_not_charged_now_with_the_default_rules() -> None:
    """Later top ups for the expensive evening are fine, but there is no room right now."""
    now = datetime.datetime.combine(DAY, datetime.time(5, 30))
    engine = started_engine(now, 100)
    result = plan(engine, now, 100)
    assert result.states["powerwall_action"] != "grid_charging"


def test_no_history_means_no_grid_charging_for_the_own_consumption() -> None:
    """Without consumption history there is nothing to cover - only buy-to-sell charges, each for a sale."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 5, with_history=False)
    plan(engine, now, 5, {"optimizer_control": False})
    assert all(engine.charge_hours[ts].get("grid_charge_to_sell") for ts in charge_hours(engine))
    sales = [sale for day in engine.plan if isinstance(day, int) for sale in engine.plan[day]["force_discharge_timestamps"].values()]
    assert bool(charge_hours(engine)) == any(sale["title"] == "Sælger strøm købt billigt" for sale in sales)
    plan(engine, now, 5, CHEAPEST_ONLY)
    assert charge_hours(engine) == []


def test_min_profit_applies_to_grid_charging_without_the_profit_switch() -> None:
    """min_profit_per_kwh (on the later discharge) applies to every rule, not only to only_discharge_on_profit."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 5)
    plan(engine, now, 5, {"only_discharge_on_profit": False, "min_profit_per_kwh": 5.0})
    assert charge_hours(engine) == []


def test_min_total_profit_does_not_block_grid_charging_for_the_house() -> None:
    """min_total_profit is only for sales to the grid."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 5)
    plan(engine, now, 5, {"only_discharge_on_profit": False, "min_total_profit": 100.0})
    assert charge_hours(engine)
    assert not [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("grid_charge_to_sell")]
    assert not [sale for day in engine.plan if isinstance(day, int) for sale in engine.plan[day]["force_discharge_timestamps"].values()]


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


ALL_RULES = {
    key: True
    for key in (
        "cheapest_hour_fill_planner", "most_expensive_planner", "needed_before_max_level_planner", "only_discharge_on_profit",
        "prioritize_discharge_hours_by_energy_cost", "sell_excess_kwh_available", "most_profit",
        "force_powerwall_max_hours_old_discharge", "optimize_solar_charging",
    )
}
SOLAR_SURPLUS = [0.0] * 9 + [3.0] * 7 + [0.0] * 8  # 3 kWh/h 09-15 fills the battery on its own


def solar_engine(
    now: datetime.datetime, battery_level: float, solar: bool, extra_options: dict | None = None
) -> tuple[BattMindEngine, Snapshot]:
    """Engine with a sell price entity (buy - 0.9) and optionally a solar surplus prediction."""
    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", **(extra_options or {})}
    engine = BattMindEngine(build_config(options), "test", TEXTS)

    def with_sell_prices(snap: Snapshot) -> Snapshot:
        buy = snap.price_data["attributes"]["sensor.price"]
        snap.price_data["attributes"]["sensor.sell"] = {
            key: [{**row, "price": round(max(row["price"] - 0.9, 0.1), 3)} for row in rows] if isinstance(rows, list) else rows
            for key, rows in buy.items()
        }
        snap.entity_states["sensor.sell"] = "0.3"
        return snap

    assert engine.run_job(with_sell_prices(snapshot(now, battery_level)), engine.startup, {"power_values": _power_values_db()}).error is None
    if solar:
        engine.solar_prediction_db = {day: {"total": SOLAR_SURPLUS, "total_sell": [0.5] * 24} for day in range(8)}
    return engine, with_sell_prices(snapshot(now, battery_level, ALL_RULES))


@pytest.mark.parametrize("solar", [False, True])
@pytest.mark.parametrize("hour", [0, 7, 15, 19])
@pytest.mark.parametrize("battery_level", [5, 95])
def test_all_rules_plan_without_errors(solar: bool, hour: int, battery_level: float) -> None:
    """The rules catch their exceptions and notify, so check the notifications."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    engine, snap = solar_engine(now, battery_level, solar)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()]


def test_solar_surplus_has_priority_over_grid_charging() -> None:
    """Only the morning shortfall is bought before the sun fills the battery."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    morning_kwh = {}
    for solar in (False, True):
        engine, snap = solar_engine(now, 30, solar)
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        morning_kwh[solar] = sum(engine.charge_hours[ts]["kWh"] for ts in charge_hours(engine) if ts.date() == DAY and ts.hour < 9)
        if solar:
            # the sun still fills the battery completely
            assert max(sum(engine.plan[0]["battery_level_flow"][hour]) for hour in range(9, 16)) == pytest.approx(100.0)
    assert morning_kwh[True] < 2.0
    assert morning_kwh[False] > 5.0


def test_sell_value_with_fixed_solar_sell_price() -> None:
    """A fixed price settles the difference to the hourly price: fixed - hourly, also negative."""
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.sell_value(5.0) == pytest.approx(5.0)
    engine = BattMindEngine(build_config({**OPTIONS, "production_price": 1.0}), "test", TEXTS)
    assert engine.sell_value(5.0) == pytest.approx(-4.0)
    assert engine.sell_value(0.5) == pytest.approx(0.5)


def test_fixed_solar_sell_price_values_every_sale_in_the_plan() -> None:
    """The optimiser sees fixed - hourly sell price per hour, not clamped at 0."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    hourly, hourly_snap = solar_engine(now, 50, True)
    fixed, fixed_snap = solar_engine(now, 50, True, {"production_price": 1.0})
    assert hourly.run_job(hourly_snap, hourly.charge_if_needed, True).error is None
    assert fixed.run_job(fixed_snap, fixed.charge_if_needed, True).error is None
    raw = {row["hour"]: row["sell"] for row in hourly.optimizer_shadow["hours"]}
    values = {row["hour"]: row["sell"] for row in fixed.optimizer_shadow["hours"]}
    assert values.keys() == raw.keys()
    for hour, price in raw.items():
        # forecast days (from day 2 in this snapshot) get 1/30 per day ahead that makes a sale worth less: it is
        # subtracted from the hourly sell price, but added with a fixed price (a sale is worth fixed - hourly price)
        days = (hour.date() - DAY).days
        adder = days / 30 if days >= 2 else 0.0
        assert values[hour] == pytest.approx(1.0 - price - 2 * adder, abs=0.016)
    assert min(values.values()) < 0.0  # the evening sell price is above the fixed price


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


def test_missing_prices_fall_back_to_offline_prices() -> None:
    """Price integration not loaded: plan with prices estimated from the price history."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    empty = snapshot(now, 50)
    empty.price_data = {"attributes": {}, "values": {}}
    assert engine.run_job(empty, engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(empty, engine.charge_if_needed, True)
    assert result.error is None
    assert engine.grid_price_cache["using_offline_prices"] is True
    assert result.states["powerwall_action"] in POWERWALL_ACTION_STATES


def _price_history() -> dict:
    """Price history where the price tells the weekday: 2.<weekday> in every hour."""
    history = {hour: {dow: [2.0 + dow / 10] * 3 for dow in range(7)} for hour in range(24)}
    return {"history": history, "history_sell": deepcopy(history)}


def test_missing_hours_are_filled_from_the_price_history() -> None:
    """Only today's prices are published: the rest of the plan uses the price history of that weekday."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now, 50)
    attributes = snap.price_data["attributes"]["sensor.price"]
    attributes.update(raw_tomorrow=[], tomorrow_valid=False, forecast=[])
    engine = BattMindEngine(build_config({**OPTIONS, "days_to_predict": 3}), "test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db(), "kwh_avg_prices": _price_history()}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error

    prices = engine.grid_price_cache["prices"]
    sources = engine.grid_price_cache["sources"]
    today_17 = now.replace(hour=17)
    assert prices[today_17] == pytest.approx(1.0 + 1.5 + 0.17)  # published price kept
    assert sources[today_17] == "energidataservice:real"
    for days in (1, 2):
        timestamp = now.replace(hour=17) + datetime.timedelta(days=days)
        assert sources[timestamp] == "database"
        assert prices[timestamp] == pytest.approx(round(2.0 + timestamp.weekday() / 10 + days / 30, 2))
    assert max(prices) == datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(23))
    assert engine.grid_price_cache["using_offline_prices"] is False
    # the filled hours are planned with, so every hour of the plan has a price
    assert len(engine.optimizer_shadow["hours"]) == 12 + 24 + 24


def test_offline_prices_use_the_same_weekday() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    empty = snapshot(now, 50)
    empty.price_data = {"attributes": {}, "values": {}}
    assert engine.run_job(empty, engine.startup, {"power_values": _power_values_db(), "kwh_avg_prices": _price_history()}).error is None
    assert engine.run_job(empty, engine.charge_if_needed, True).error is None
    prices = engine.grid_price_cache["prices"]
    for days in range(7):
        timestamp = now + datetime.timedelta(days=days)
        assert prices[timestamp] == pytest.approx(round(2.0 + timestamp.weekday() / 10 + days / 30, 2))


# --- the refund: every bought kWh gets it (tests/test_refund.py); the price history is stored without it -------------------


def _price_history_net_of(refund: float) -> dict:
    """_price_history() as BattMind stores it with a refund: the buy prices less the refund, the sell prices as they are."""
    database = _price_history()
    database["history"] = {
        hour: {dow: [price - refund for price in prices] for dow, prices in days.items()} for hour, days in database["history"].items()
    }
    return database


def _planned_with_history(refund: float, published_today: bool) -> tuple[BattMindEngine, object]:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now, 50)
    if published_today:
        snap.price_data["attributes"]["sensor.price"].update(raw_tomorrow=[], tomorrow_valid=False, forecast=[])
    else:
        snap.price_data = {"attributes": {}, "values": {}}
    engine = BattMindEngine(build_config({**OPTIONS, "days_to_predict": 3, "refund": refund}), "test", TEXTS)
    databases = {"power_values": _power_values_db(), "kwh_avg_prices": _price_history_net_of(refund)}
    assert engine.run_job(snap, engine.startup, databases).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


@pytest.mark.parametrize("published_today", [True, False], ids=["later days from the history", "offline"])
def test_the_plan_takes_the_refund_off_every_hour_once_also_the_hours_from_the_price_history(published_today: bool) -> None:
    """The same real prices give the same price lists, also the hours the history fills, and the plan buys every hour at that
    price less the refund: never twice for a history hour, which is stored without it."""
    without, _result = _planned_with_history(0.0, published_today)
    with_refund, _result = _planned_with_history(1.5, published_today)
    assert without.grid_price_cache["sources"].keys() == with_refund.grid_price_cache["sources"].keys()
    assert set(without.grid_price_cache["sources"].values()) & {"database", "offline"}
    assert with_refund.grid_price_cache["prices"] == pytest.approx(without.grid_price_cache["prices"], abs=0.011)
    assert with_refund.sell_price_cache["prices"] == pytest.approx(without.sell_price_cache["prices"], abs=0.011)
    published = with_refund.grid_price_cache["prices"]
    rows = with_refund.optimizer_shadow["hours"]
    assert rows and [row["buy"] for row in rows] == pytest.approx([published[row["hour"]] - 1.5 for row in rows], abs=0.011)
    assert [row["sell"] for row in rows] == pytest.approx([row["sell"] for row in without.optimizer_shadow["hours"]], abs=0.011)


def test_the_battery_price_takes_the_refund_off_every_hour_once_also_the_hours_from_the_price_history(monkeypatch) -> None:
    """The battery price mixes the provider's prices of today with the history of the days before: both lose the refund once."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    charging = {"powerwall_charging_consumption": 200.0, "power_consumption": 500.0, "power_consumption_without_all_exclusion": 500.0,
                "solar_production": 0.0}
    found = {}
    for refund in (0.0, 1.5):
        engine = BattMindEngine(build_config({**OPTIONS, "refund": refund}), "test", TEXTS)
        databases = {"power_values": _power_values_db(), "kwh_avg_prices": _price_history_net_of(refund)}
        assert engine.run_job(snapshot(now, 100), engine.startup, databases).error is None
        monkeypatch.setattr(engine, "power_values", lambda start, end: charging)
        result = engine.run_job(snapshot(now, 100), engine.get_powerwall_kwh_price)
        assert result.error is None, result.error
        hours = engine.powerwall_price_details["kwh_price_list"]
        # today's published hours and, as far as the buffers measure, the days before from the history: not the hour that
        # starts now, which has charged nothing yet
        assert len(hours) == 47
        found[refund] = hours
    assert found[1.5] == pytest.approx([price - 1.5 for price in found[0.0]], abs=0.002)
    oldest = DAY - datetime.timedelta(days=2)
    assert found[1.5][-1] == pytest.approx(2.0 + oldest.weekday() / 10 - 1.5, abs=0.002)  # the real price less the refund


def test_price_history_stores_only_the_providers_prices() -> None:
    """Estimated hours are never stored as history, and sell prices are stored without solar panels too."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, snap = solar_engine(now, 50, False)
    engine.kwh_avg_prices_db = {}
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    dow = DAY.weekday()
    history = engine.kwh_avg_prices_db
    assert history["history"][17][dow][0] == pytest.approx(1.0 + 1.5 + 0.17)
    assert history["history_sell"][17][dow][0] == pytest.approx(engine.price_provider.sell_prices[now.replace(hour=17)])

    # 3 hours of today missing: they are filled from the history, but the day isn't stored
    engine, snap = solar_engine(now, 50, False)
    engine.kwh_avg_prices_db = deepcopy(_price_history())
    rows = snap.price_data["attributes"]["sensor.price"]["raw_today"]
    snap.price_data["attributes"]["sensor.price"]["raw_today"] = [row for row in rows if row["hour"][11:13] not in ("14", "15", "16")]
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    assert engine.grid_price_cache["sources"][now.replace(hour=15)] == "database"
    assert engine.kwh_avg_prices_db["history"][15][dow] == _price_history()["history"][15][dow]


def test_price_history_never_stores_a_forecast_as_a_real_price() -> None:
    """A market without published prices (Energy Price Forecast in Finland, ...): today is only a forecast, nothing is stored."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, snap = solar_engine(now, 50, False)
    engine.kwh_avg_prices_db = deepcopy(_price_history())
    engine.price_provider.get_buy_real_prices = lambda: {}
    engine.price_provider.get_sell_real_prices = lambda: {}
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    dow = DAY.weekday()
    assert engine.kwh_avg_prices_db["history"][17][dow] == _price_history()["history"][17][dow]
    assert engine.kwh_avg_prices_db["history_sell"][17][dow] == _price_history()["history_sell"][17][dow]


def test_codec_roundtrip() -> None:
    data = {
        0: {"a": [[datetime.datetime(2026, 1, 1, 12), 1.5]]},
        (1, 2): "tuple key",
        "__dt__": "reserved key",
        "nested": {"when": datetime.datetime(2026, 5, 5)},
    }
    assert decode(json.loads(json.dumps(encode(data)))) == data


@pytest.mark.parametrize(
    ("include_charging", "include_discharging", "consumption", "charging", "discharging", "expected"),
    [
        (False, True, 1000.0, 500.0, 0.0, 800.0),
        (True, True, 1500.0, 500.0, 0.0, 800.0),
        (False, False, 600.0, 0.0, 400.0, 800.0),
        (False, True, 100.0, 500.0, 0.0, 0.0),
    ],
)
def test_house_consumption_does_not_subtract_battery_charging_twice(
    include_charging: bool, include_discharging: bool, consumption: float, charging: float, discharging: float, expected: float
) -> None:
    home = {
        "power_consumption_entity_id_include_powerwall_charging": include_charging,
        "power_consumption_entity_id_include_powerwall_discharging": include_discharging,
    }
    values = derive_power_values(home, consumption, 200.0, charging, discharging, 0.0)
    assert values["power_consumption_without_all_exclusion"] == pytest.approx(expected)


def _measured_consumption(now: datetime.datetime, watt: float) -> dict:
    """Buffers with a constant measured house consumption for the last days."""
    return {"sensor.consumption": [(now.replace(tzinfo=TZ).timestamp() - 3 * 86400, watt)]}


def test_hours_without_history_do_not_pull_the_consumption_correction_down() -> None:
    """A new installation has history for a few hours only: the other hours aren't 0 % of the forecast.

    Hour 3 has a real 0 W history: it stays a 0 kWh forecast and doesn't change the factor either.
    """
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    history = {hour: values for hour, values in _power_values_db().items() if hour in (10, 11)}
    history[3] = {key: [[stamp, 0.0] for stamp, _ in rows] for key, rows in _power_values_db()[3].items()}
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": history}).error is None
    snap = snapshot(now, 50)
    snap.buffers = _measured_consumption(now, 600.0)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert engine.plan[0]["hour_cost_prediction"]["correction_factor"] == pytest.approx(1.0)
    assert engine.plan[1]["hour_cost_prediction"]["ema"][3]["kwh"] == 0.0
    assert engine.plan[1]["hour_cost_prediction"]["ema"][10]["kwh"] == pytest.approx(0.6)


def _weekday_history(days: int) -> dict:
    """days of history of 600 W, but on Thursdays (the weekday of DAY) 3000 W at 18:00 and 2000 W at 12:00."""
    database = {}
    for hour in range(24):
        rows = []
        for day in range(days):
            date = DAY - datetime.timedelta(days=day + 1)
            watt = {18: 3000.0, 12: 2000.0}.get(hour, 600.0) if date.weekday() == DAY.weekday() else 600.0
            rows.append((datetime.datetime.combine(date, datetime.time(hour, 59)), watt))
        consumption = ("power_consumption", "power_consumption_without_ignored", "power_consumption_without_all_exclusion")
        database[hour] = {key: [[stamp, watt if key in consumption else 0.0] for stamp, watt in rows] for key in POWER_VALUE_KEYS}
    return database


def test_the_consumption_forecast_reads_the_same_weekday_once_there_are_enough() -> None:
    """8 weeks of history: a Thursday hour is forecast from the Thursdays only, a Friday hour from the Fridays, with every
    forecast type; the solar surplus takes the same consumption off the sun."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))  # a Thursday
    engine = BattMindEngine(build_config({**OPTIONS, **SOLAR_OPTIONS}), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    plan(engine, now, 50)

    thursday, friday = engine.plan[0], engine.plan[1]
    assert thursday["hour_cost_prediction"]["correction_factor"] == pytest.approx(1.0)
    for kind in ("ema", "trend", "average"):
        assert thursday["hour_cost_prediction"][kind][18]["kwh"] == pytest.approx(3.0)
        assert friday["hour_cost_prediction"][kind][18]["kwh"] == pytest.approx(0.6)
    assert engine.run_job(snapshot(now, 50), engine.consumption_forecast_kwh, now.replace(hour=12), "ema", 1.0).value == pytest.approx(2.0)
    assert engine.run_job(snapshot(now, 50), engine.consumption_days_known).value == 56  # the learning gate counts every day

    snap = snapshot(now, 50)
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    snap.solcast = {"sensor.solcast_today": [
        {"period_start": moment.replace(tzinfo=TZ), "pv_estimate": 4.0} for moment in (noon, noon + datetime.timedelta(days=1))
    ]}
    surplus = engine.run_job(snap, engine.get_solar_kwh_forecast).value
    assert surplus[noon][0] == pytest.approx(2.0)  # 4 kWh of sun - a Thursday's 2 kWh
    assert surplus[noon + datetime.timedelta(days=1)][0] == pytest.approx(3.4)  # - a Friday's 0.6 kWh


def test_a_falling_trend_over_4_weekdays_never_forecasts_a_consumption_below_0() -> None:
    """The trend of 4 Thursdays falling 2000 -> 400 W at 18:00 points to -150 W: the plan counts 0, never power given back
    (more to sell, less reserve)."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))  # a Thursday
    database = _weekday_history(28)
    from custom_components.battmind.utils.helpers import calculate_trend  # noqa: PLC0415

    falling = {7: 400.0, 14: 900.0, 21: 1500.0, 28: 2000.0}  # days back -> W
    for row in database[18]["power_consumption_without_all_exclusion"]:
        back = (DAY - row[0].date()).days
        if back in falling:
            row[1] = falling[back]
    assert calculate_trend([falling[back] for back in (28, 21, 14, 7)]) < 0
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": database}).error is None
    plan(engine, now, 50)
    assert engine.plan[0]["hour_cost_prediction"]["trend"][18]["kwh"] == 0.0
    assert engine.run_job(snapshot(now, 50), engine.consumption_forecast_kwh, now.replace(hour=18), "trend", 1.0).value == 0.0


def test_the_consumption_forecast_reads_every_day_until_a_weekday_has_4_measurements() -> None:
    """3 weeks of history: 3 Thursdays are not enough, the Thursday hour is forecast from all 21 days."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, with_history=False)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(21)}).error is None
    values = engine.run_job(snapshot(now, 50), engine.consumption_forecast_values, now.replace(hour=18)).value
    assert len(values) == 21
    assert engine.run_job(snapshot(now, 50), engine.consumption_forecast_kwh, now.replace(hour=18), "average", 1.0).value == pytest.approx(
        (3 * 3.0 + 18 * 0.6) / 21
    )
    # one more Thursday (4 weeks) and only the Thursdays count
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(28)}).error is None
    assert engine.run_job(snapshot(now, 50), engine.consumption_forecast_values, now.replace(hour=18)).value == [3000.0] * 4


def test_the_consumption_correction_compares_each_hour_with_its_own_weekday() -> None:
    """Yesterday (a Wednesday) used what a Wednesday uses: no correction, even though Thursdays use far more at 18:00."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    snap = snapshot(now, 50)
    snap.buffers = _measured_consumption(now, 600.0)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert engine.plan[0]["hour_cost_prediction"]["correction_factor"] == pytest.approx(1.0)


def test_the_dashboard_gets_the_forecast_from_every_day_beside_the_plans_weekday_forecast() -> None:
    """hour_cost_prediction_all_days: the selected type from every day's rows with its own correction by the last 48 hours,
    for comparison on the dashboard only; the plan keeps the same weekday's forecast and its own correction."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))  # a Thursday
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    snap = snapshot(now, 50, {"forecast_type": "Average"})
    snap.buffers = _measured_consumption(now, 600.0)  # Tuesday 03:00 - Thursday 02:00 used 600 W every hour
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error

    # the plan: a Tuesday or Wednesday hour forecast from its own weekday is 600 W, so no correction
    assert engine.plan[0]["hour_cost_prediction"]["correction_factor"] == pytest.approx(1.0)
    assert engine.plan[0]["hour_cost_prediction"]["average"][18]["kwh"] == pytest.approx(3.0)
    assert engine.plan[1]["hour_cost_prediction"]["average"][18]["kwh"] == pytest.approx(0.6)
    # every day: 12:00 forecasts 800 W and 18:00 943 W (8 Thursdays among 56 days), the other 44 hours 600 W
    every_day_18 = (8 * 3000.0 + 48 * 600.0) / 56
    correction = (48 * 600.0) / (44 * 600.0 + 2 * every_day_18 + 2 * 800.0)  # the energy used over the energy forecast
    assert correction == pytest.approx(0.9637, abs=0.0001)

    published = result.attributes["powerwall_action"]["hour_cost_prediction_all_days"]
    by_hour = {(stamp.date(), stamp.hour): value for stamp, value in published.items()}
    tomorrow = DAY + datetime.timedelta(days=1)
    assert by_hour[(DAY, 3)] == round(0.6 * correction, 2) == 0.58
    assert by_hour[(DAY, 18)] == round(every_day_18 / 1000 * correction, 2) == 0.91
    assert by_hour[(tomorrow, 18)] == by_hour[(DAY, 18)]  # the same for every weekday


def _hourly_statistics(now: datetime.datetime, days: int, watt: float) -> list[tuple[float, float]]:
    """Hourly means from days before now until the hour before the current one."""
    start = datetime.datetime.combine(now.date() - datetime.timedelta(days=days), datetime.time(0))
    hours = int((now.replace(minute=0) - start).total_seconds() // 3600)
    return [((start + datetime.timedelta(hours=hour)).replace(tzinfo=TZ).timestamp(), watt) for hour in range(hours)]


def test_power_values_backfill_fills_only_the_missing_days() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50, with_history=False)
    assert engine.run_job(snapshot(now, 50), engine.is_learning).value
    # the live recording of today 09:59 is kept
    engine.power_values_db[9] = {key: [[now.replace(hour=9, minute=59), 900.0]] for key in POWER_VALUE_KEYS}
    statistics = {"sensor.consumption": _hourly_statistics(now, 5, 0.7), "sensor.battery_power": _hourly_statistics(now, 5, 0.0)}
    snap = snapshot(now, 50)
    snap.units = {**snap.units, "sensor.consumption": "kW"}

    result = engine.run_job(snap, engine.power_values_backfill, statistics)
    assert result.error is None, result.error
    assert result.value == 5 * 24 + 12 - 1  # every hour before 12:00, but not today 09:00
    assert "power_values" in result.db_saves
    consumption = engine.power_values_db[9]["power_consumption_without_all_exclusion"]
    assert consumption[0] == [now.replace(hour=9, minute=59), 900.0]
    assert [row[1] for row in consumption[1:]] == [700.0] * 5
    assert [row[0] for row in consumption] == sorted((row[0] for row in consumption), reverse=True)
    assert engine.power_values_db[13]["power_consumption_without_all_exclusion"][0][0] == datetime.datetime.combine(
        DAY - datetime.timedelta(days=1), datetime.time(13, 59)
    )
    assert engine.run_job(snap, engine.consumption_days_known).value == 5
    assert not engine.run_job(snap, engine.is_learning).value

    # every later start only fills what is still missing
    assert engine.run_job(snap, engine.power_values_backfill, statistics).value == 0


def test_power_values_backfill_skips_hours_without_the_battery_flow() -> None:
    """Without the battery flow the consumption can't be corrected for the battery: the hour is left out."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50, with_history=False)
    statistics = {"sensor.consumption": _hourly_statistics(now, 2, 700.0), "sensor.battery_power": _hourly_statistics(now, 1, 0.0)}
    result = engine.run_job(snapshot(now, 50), engine.power_values_backfill, statistics)
    assert result.value == 24 + 12
    assert engine.run_job(snapshot(now, 50), engine.consumption_days_known).value == 1


@pytest.mark.parametrize(("watt", "expected", "not_expected"), [(-50, "I ro -50W", "Lader -50W"), (40, "I ro 40W", "Aflader 40W"), (100, "Aflader 100W", "I ro"), (800, "Aflader 800W", "I ro")])
def test_the_rule_shows_the_battery_standby_use_as_idle(watt: int, expected: str, not_expected: str) -> None:
    """Under BATTERY_IDLE_W the battery only uses its own standby power: the rule says idle, not discharging or charging
    (the default sign: negative is charging)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50)
    snap = snapshot(now, 50)
    snap.entity_states["sensor.battery_power"] = str(watt)
    # the rule shows the average of the last planning interval: the battery has held the power for an hour
    snap.buffers["sensor.battery_power"] = [((now - datetime.timedelta(hours=1)).replace(tzinfo=TZ).timestamp(), float(watt))]
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    rule = result.states["current_charging_rule"]
    assert expected in rule and not_expected not in rule, rule


@pytest.mark.parametrize("with_history", [False, True])
def test_learning_turns_off_selling_and_solar_blocking(with_history: bool) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, snap = solar_engine(now, 95, True)
    if not with_history:
        engine.load_power_values_db({})
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    learning = "Lærer forbruget (0/3 dage)" in result.states["current_charging_rule"]
    assert learning is not with_history
    for key in ("most_profit", "sell_excess_kwh_available", "grid_charge_to_sell", "optimize_solar_charging", "discharge_before_solar"):
        assert engine.run_job(snap, engine.enabled, key).value is with_history
    assert engine.run_job(snap, engine.enabled, "cheapest_hour_fill_planner").value
    if not with_history:
        days = [day for day in engine.plan if isinstance(day, int)]
        assert not any(engine.plan[day]["force_discharge_timestamps"] for day in days)
        assert not any(engine.plan[day]["blocked_solar_charge_timestamps"] for day in days)
        assert not any(row["action"] in ("force_discharge", "blocked_solar_charge") for row in engine.optimizer_shadow["hours"])


NO_SELLING = {
    key: False
    for key in ("discharge_before_solar", "most_profit", "sell_excess_kwh_available", "grid_charge_to_sell", "force_powerwall_max_hours_old_discharge")
}


@pytest.mark.parametrize("optimizer_control", [True, False])
def test_solar_charging_released_in_an_hour_is_not_blocked_again_that_hour(optimizer_control: bool) -> None:
    """10:00 sells for 2.0 and the sun fills the battery later: blocked, until it was released once this hour."""
    now = datetime.datetime.combine(DAY, datetime.time(10, 10))
    engine, snap = solar_engine(now, 60, True)
    snap.settings.update({**NO_SELLING, "optimizer_control": optimizer_control})
    prices = engine.sell_price_cache["prices"]
    for ts in [ts for ts in prices if ts.date() == DAY and ts.hour == 10]:
        prices[ts] = 2.0

    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert result.states["powerwall_action"] == "blocked_solar_charge"
    assert engine.unblocked_hour is None

    # released once this hour (e.g. the forecast dropped): not blocked again before 11:00
    engine.unblocked_hour = now.replace(minute=0)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert result.states["powerwall_action"] != "blocked_solar_charge"
    assert not [ts for ts in engine.plan[0]["blocked_solar_charge_timestamps"] if ts.hour == 10]
    assert engine.unblocked_hour == now.replace(minute=0)


SOLAR_OPTIONS = {
    "production_entity_id": "sensor.solar",
    "forecast_entity_id": "sensor.solcast_today",
    "hourly_service_entity_id": "weather.home",
}


@pytest.mark.parametrize("solar_history", [False, True])
def test_solcast_alone_when_there_is_no_solar_history(solar_history: bool) -> None:
    """No solar history for the hour and weather: Solcast alone, not averaged with an unknown 0."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    noon = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(12))
    if solar_history:
        score = engine.forecast_score({"condition": "sunny"})
        engine.solar_available_db[12][score] = [[noon - datetime.timedelta(days=day + 1), 1000.0] for day in range(10)]
    engine.get_solar_kwh_forecast = lambda: {noon: (2.0, 0.5)}
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    daily = [{"datetime": datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)]
    snap.forecast_dict = {"hourly": [{"datetime": noon.isoformat(), "condition": "sunny"}], "daily": daily}
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    prediction = engine.solar_prediction_db[1]["total"]
    # weighted 1:3 with the history, else Solcast alone (an unknown database used to make it 0.75 x Solcast)
    # (the prediction is rounded to 0.1 kWh)
    assert prediction[12] == pytest.approx((1.0 * 0.5 + 2.0 * 1.5) / 2 if solar_history else 2.0, abs=0.051)


def _as_utc(moment: datetime.datetime) -> datetime.datetime:
    return moment.replace(tzinfo=TZ).astimezone(datetime.timezone.utc)


def test_weather_forecast_times_are_read_in_the_home_assistant_time_zone() -> None:
    """Home Assistant gives forecast times in UTC: 12:00 local (CEST) is 10:00 UTC, and a day starts at 22:00 UTC the day before."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    tomorrow = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(0))
    hourly = {"datetime": _as_utc(tomorrow.replace(hour=12)).isoformat(), "condition": "sunny"}
    daily = {"datetime": _as_utc(tomorrow).isoformat(), "condition": "rainy"}
    snap = snapshot(now, 50)
    snap.forecast_dict = {"hourly": [hourly], "daily": [daily]}
    for moment, expected in (
        (tomorrow.replace(hour=12), hourly),
        (tomorrow.replace(hour=5), daily),
        (tomorrow - datetime.timedelta(hours=1), None),  # 23:00 the evening before is still the day before
    ):
        result = engine.run_job(snap, engine.get_forecast, moment)
        assert result.error is None, result.error
        assert result.value == expected


@pytest.mark.parametrize("stamp", ["2026-10-23T00:00:00+00:00", "2026-10-23T04:00:00+00:00", "2026-10-23T00:00:00-04:00"])
def test_a_daily_forecast_keeps_its_day_west_of_utc(stamp: str) -> None:
    """New York: a daily row stamped with the date at 00:00Z, the local midnight in UTC (04:00Z) and the local midnight keep the 23rd."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    daily = {"datetime": stamp, "condition": "rainy"}
    snap = snapshot(now, 50)
    snap.tz = zoneinfo.ZoneInfo("America/New_York")
    snap.forecast_dict = {"hourly": [], "daily": [daily]}
    for moment, expected in ((datetime.datetime(2026, 10, 23, 5), daily), (datetime.datetime(2026, 10, 22, 23), None)):
        result = engine.run_job(snap, engine.get_forecast, moment)
        assert result.error is None, result.error
        assert result.value == expected


@pytest.mark.parametrize("period_start", [
    lambda noon: noon.replace(tzinfo=TZ).astimezone(datetime.timezone.utc),
    lambda noon: noon.replace(tzinfo=TZ),
    lambda noon: noon.replace(tzinfo=TZ).astimezone(datetime.timezone.utc).isoformat(),
], ids=["utc", "local-offset", "text"])
def test_solcast_hours_are_read_in_the_home_assistant_time_zone(period_start) -> None:
    """Solcast's period_start has its own offset: the hour of the price is the one in Home Assistant's time zone."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    snap = snapshot(now, 50)
    snap.solcast = {"sensor.solcast_today": [{"period_start": period_start(noon), "pv_estimate": 2.0}]}
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert list(result.value) == [noon]


def test_solcast_keeps_the_first_row_of_a_repeated_hour() -> None:
    """The repeated hour of the autumn change has one key: the first row wins, like in the weather forecast."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    snap = snapshot(now, 50)
    snap.solcast = {"sensor.solcast_today": [{"period_start": noon, "pv_estimate": 1.0}, {"period_start": noon, "pv_estimate": 3.0}]}
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert 0.0 < result.value[noon][0] < 1.0  # 1 kWh from the first row less the house use; the second row (3 kWh) would be above 2
def _solar_kw(day: int, hour: int) -> float:
    """A sunny day: 0 at night, up to 4.2 kW at noon, a little less every day."""
    return round(max(0.0, 4.2 - abs(hour - 12) * 0.7) * (1 - 0.1 * day), 3) if 6 <= hour <= 18 else 0.0


def _solcast_rows() -> dict[str, list]:
    """The detailedHourly rows of Solcast's day sensors (period_start: a datetime with the local offset)."""
    rows = {}
    for day, ending in enumerate(("today", "tomorrow", "day_3")):
        date = DAY + datetime.timedelta(days=day)
        rows[f"sensor.solcast_{ending}"] = [
            {
                "period_start": datetime.datetime.combine(date, datetime.time(hour), tzinfo=TZ),
                "pv_estimate": _solar_kw(day, hour),
                "pv_estimate10": round(_solar_kw(day, hour) * 0.7, 3),
                "pv_estimate90": round(_solar_kw(day, hour) * 1.2, 3),
            }
            for hour in range(24)
        ]
    return rows


def _helios_wh_hours() -> dict[str, float]:
    """The same forecast as Helios Forecast gives the Energy dashboard: Wh per UTC hour, keyed by its start."""
    return {
        datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(hour), tzinfo=TZ).astimezone(datetime.UTC).isoformat(): _solar_kw(day, hour) * 1000
        for day in range(3)
        for hour in range(24)
    }


def _plan_with_solar_rows(rows: dict[str, list], forecast_entity: str):
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options={**SOLAR_OPTIONS, "forecast_entity_id": forecast_entity})
    snap = snapshot(now, 50, {"optimizer_control": True})
    snap.entity_states["sensor.solar"] = "0"
    snap.forecast_dict = {
        "hourly": [],
        "daily": [{"datetime": datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)],
    }
    snap.solcast = rows
    forecast = engine.run_job(snap, engine.get_solar_kwh_forecast)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert forecast.error is None and result.error is None, (forecast.error, result.error)
    return forecast.value, deepcopy(engine.solar_prediction_db), result.states, deepcopy(engine.plan)


def test_energy_platform_rows_plan_like_the_same_solcast_rows() -> None:
    """Helios Forecast's wh_hours, normalised by utils/solar_forecast.py, give exactly the plan of the same numbers from
    Solcast: the engine reads both the same way."""
    from custom_components.battmind.utils.solar_forecast import rows_from_wh_hours

    helios_rows = rows_from_wh_hours([_helios_wh_hours()], "start", TZ)
    assert len(helios_rows) == 72
    solcast = _plan_with_solar_rows(_solcast_rows(), "sensor.solcast_today")
    helios = _plan_with_solar_rows({"sensor.helios_forecast_power_now": helios_rows}, "sensor.helios_forecast_power_now")
    assert helios == solcast
    # the forecast is really used: surplus = production - the consumption history (600 W by day)
    noon = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(12))
    assert solcast[0][noon][0] == round(_solar_kw(1, 12) - 0.6, 3)


def test_solcast_rows_are_read_as_before() -> None:
    """Regression: the Solcast surplus per hour from detailedHourly is the same calculation as before the other sources:
    pv_estimate (kW over the hour) minus the consumption history, never below 0, every hour of every day sensor."""
    forecast = _plan_with_solar_rows(_solcast_rows(), "sensor.solcast_today")[0]
    expected = {
        datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(hour)): round(max(_solar_kw(day, hour) * 1000 - (1500 if 17 <= hour <= 21 else 600), 0) / 1000, 3)
        for day in range(3)
        for hour in range(24)
    }
    assert {key: value[0] for key, value in forecast.items()} == expected


def _surplus(day: int, hour: int) -> float:
    """The surplus the engine predicts from _solar_kw alone (no weather): minus the consumption history, rounded."""
    return round(round(max(_solar_kw(day, hour) * 1000 - (1500 if 17 <= hour <= 21 else 600), 0) / 1000, 3), 1)


def _prediction_without_weather(wh_hours: dict[str, float]) -> dict:
    """solar_prediction_db from Forecast.Solar-shaped rows (end keys) with no weather forecast at all."""
    from custom_components.battmind.utils.solar_forecast import rows_from_wh_hours

    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options={**SOLAR_OPTIONS, "forecast_entity_id": "sensor.energy_production_today"})
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    snap.forecast_dict = {}
    snap.solcast = {"sensor.energy_production_today": rows_from_wh_hours([wh_hours], "end", TZ)}
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    return engine.solar_prediction_db


def _forecast_solar_wh_hours(days: int = 2) -> dict[str, float]:
    """Forecast.Solar's Energy dashboard forecast: the key is the end of the period, the first key (07:00) has no start."""
    return {
        datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(hour), tzinfo=TZ).isoformat(): _solar_kw(day, hour - 1) * 1000
        for day in range(days)
        for hour in range(7, 20)
    }


def test_hours_without_any_value_keep_the_later_hours_in_their_place() -> None:
    """Regression: no weather and a forecast that starts after sunrise. The list is read by hour (solar[hour]), so the
    hours before the first row are 0.0 (no known sun) instead of moving the 08:00 sun to midnight."""
    prediction = _prediction_without_weather(_forecast_solar_wh_hours())
    # today: rows from 07:00 (the key at 07:00 has no start, so 00:00-07:00 has none) and the night after the sunset
    today = prediction[0]
    assert today["known_hours"] == 17 and len(today["total"]) == len(today["total_sell"]) == 24
    assert today["total"] == [0.0] * 7 + [_surplus(0, hour) for hour in range(7, 24)]
    assert today["total"][12] == _surplus(0, 12) > 3.0
    # tomorrow: the night period covers 00:00-07:00, the forecast ends at 19:00, so the later hours stay absent
    tomorrow = prediction[1]
    assert tomorrow["known_hours"] == 19 and tomorrow["total"] == [_surplus(1, hour) for hour in range(19)]
    # the days after the forecast's horizon (2 days) have no known hour: no list, as before
    assert prediction[2]["total"] == [] and prediction[2]["known_hours"] == 0


def test_a_missing_hour_mid_day_is_no_sun_and_the_later_hours_keep_their_place() -> None:
    wh_hours = _forecast_solar_wh_hours()
    wh_hours[datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(13), tzinfo=TZ).isoformat()] = math.nan
    tomorrow = _prediction_without_weather(wh_hours)[1]
    total = tomorrow["total"]
    assert _surplus(1, 12) > 3.0 and total[12] == 0.0  # the NaN at 13:00 is the energy of 12:00-13:00
    assert total == [_surplus(1, hour) if hour != 12 else 0.0 for hour in range(19)]
    assert tomorrow["known_hours"] == 18


def test_hourly_weather_from_now_without_a_forecast_integration_keeps_the_hours_in_place() -> None:
    """Regression (also before the other forecast sources): hourly weather starts at the current hour and there is no
    daily weather or forecast integration. Today's list used to start at the current hour, so the noon sun from the
    history was read 3 hours late; now the hours before now are 0.0."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options={**SOLAR_OPTIONS, "forecast_entity_id": ""})
    score = engine.forecast_score({"condition": "sunny"})
    engine.solar_available_db[12][score] = [[datetime.datetime.combine(DAY - datetime.timedelta(days=day + 1), datetime.time(12)), 2000.0] for day in range(10)]
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    first = now.replace(minute=0)
    snap.forecast_dict = {"hourly": [{"datetime": (first + datetime.timedelta(hours=offset)).isoformat(), "condition": "sunny"} for offset in range(45)]}
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    today, tomorrow = engine.solar_prediction_db[0], engine.solar_prediction_db[1]
    assert today["known_hours"] == 21 and len(today["total"]) == 24
    assert today["total"][:3] == [0.0] * 3
    assert today["total"][12] == 2.0 and today["total"][15] == 0.0
    assert tomorrow["known_hours"] == 24 and tomorrow["total"][12] == 2.0
    assert engine.solar_prediction_db[2]["total"] == [] and engine.solar_prediction_db[2]["known_hours"] == 0


def test_complete_days_have_a_value_for_every_hour() -> None:
    """Regression: with Solcast's 24 rows a day and the daily weather every hour has a value, so nothing is padded.
    Without solar history Solcast counts alone (surplus = production - 600 W by day, 1500 W 17:00-21:00)."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    snap.forecast_dict = {
        "hourly": [],
        "daily": [{"datetime": datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)],
    }
    snap.solcast = _solcast_rows()
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    tomorrow = engine.solar_prediction_db[1]
    assert tomorrow["total"] == [0.0] * 8 + [0.7, 1.3, 1.9, 2.5, 3.2, 2.5, 1.9, 1.3, 0.7] + [0.0] * 7
    assert len(tomorrow["total_sell"]) == 24 and tomorrow["known_hours"] == 24
    # a day after Solcast's 3 days: the weather alone (no solar history: 0 kWh), still a value for every hour
    later = engine.solar_prediction_db[3]
    assert later["total"] == [0.0] * 24 and later["known_hours"] == 24


def test_a_plan_from_a_forecast_that_starts_after_sunrise_reads_each_hour_in_its_place() -> None:
    """End to end, Forecast.Solar-shaped rows and no weather: the planner reads the noon surplus at noon (it used to be
    read 7 hours early), counts only the known hours, and the overview has no sentence about the sun (incomplete day)."""
    from custom_components.battmind.utils.solar_forecast import rows_from_wh_hours

    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options={**SOLAR_OPTIONS, "forecast_entity_id": "sensor.energy_production_today"})
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    snap.forecast_dict = {}
    snap.solcast = {"sensor.energy_production_today": rows_from_wh_hours([_forecast_solar_wh_hours()], "end", TZ)}
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.plan[0]["solar_known_hours"] == 17 and engine.plan[1]["solar_known_hours"] == 19
    current_hour = now.replace(minute=0)
    for day in (0, 1):
        noon = datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(12))
        surplus = engine.run_job(snap, engine.solar_surplus_in_hour, engine.plan, current_hour, noon)
        assert surplus.error is None and surplus.value == _surplus(day, 12) > 3.0
        night = noon.replace(hour=2)
        assert engine.run_job(snap, engine.solar_surplus_in_hour, engine.plan, current_hour, night).value == 0.0
    lines = engine.run_job(snap, engine._solar_day_lines, engine.plan, [0, 1])  # noqa: SLF001
    assert lines.error is None and lines.value == []


# (time, battery level, solar blocking scenario: no selling and a high sell price at 10:00)
UNSUPPORTED_SCENARIOS = [
    *((datetime.time(hour, 30), level, False) for hour in (0, 4, 10, 19) for level in (5, 60, 95)),
    (datetime.time(10, 10), 60, True),
]


def _planned_actions(extra_options: dict | None, optimizer_control: bool) -> tuple[set[str], set[str], list]:
    """(actions in both plans, actions run now, engines) over UNSUPPORTED_SCENARIOS with every rule on."""
    planned, current, engines = set(), set(), []
    for time, level, block_solar in UNSUPPORTED_SCENARIOS:
        now = datetime.datetime.combine(DAY, time)
        engine, snap = solar_engine(now, level, True, extra_options)
        snap.settings.update({key: True for key in SWITCH_SETTINGS if key != "use_midnight_battery_level"})
        snap.settings["optimizer_control"] = optimizer_control
        if block_solar:
            snap.settings.update(NO_SELLING)
            prices = engine.sell_price_cache["prices"]
            for ts in [ts for ts in prices if ts.date() == DAY and ts.hour == 10]:
                prices[ts] = 2.0
        result = engine.run_job(snap, engine.charge_if_needed, True)
        assert result.error is None, result.error
        assert not [message for message, title, _ in result.notifications if "error" in title.lower()]
        planned.update(action for plan in engine.shadow_plan_actions.values() for action, _ in plan.values())
        current.add(result.states["powerwall_action"])
        engines.append((engine, snap))
    return planned, current, engines


_SUPPORTED_PLANS: dict[bool, set[str]] = {}  # the planned actions with every action supported


@pytest.mark.parametrize("optimizer_control", [True, False])
@pytest.mark.parametrize("action", CONTROLLABLE_ACTIONS)
def test_unsupported_action_is_never_planned(action: str, optimizer_control: bool) -> None:
    """An action the inverter can't run is never planned or run, and the rules that need it are off."""
    if optimizer_control not in _SUPPORTED_PLANS:
        _SUPPORTED_PLANS[optimizer_control] = _planned_actions(None, optimizer_control)[0]
    assert action in _SUPPORTED_PLANS[optimizer_control]  # the scenarios use every action when it is supported

    planned, current, engines = _planned_actions({"unsupported_actions": [action]}, optimizer_control)
    assert action not in planned
    assert action not in current
    for engine, snap in engines:
        for key in ACTION_SWITCHES[action]:
            assert engine.run_job(snap, engine.enabled, key).value is False, key
        assert engine.run_job(snap, engine.enabled, "solar_charging").value is True
        assert action not in {row["action"] for row in engine.optimizer_shadow["hours"]}
        days = [day for day in engine.plan if isinstance(day, int)]
        if action == "grid_charging":
            assert not charge_hours(engine)
        if action == "force_discharge":
            assert not any(engine.plan[day]["force_discharge_timestamps"] for day in days)
        if action == "blocked_solar_charge":
            assert not any(engine.plan[day]["blocked_solar_charge_timestamps"] for day in days)


@pytest.mark.parametrize(
    ("unsupported", "action", "expected"),
    [
        ([], "force_discharge", "force_discharge"),
        (["force_discharge"], "force_discharge", "discharge_allowed"),
        (["grid_charging"], "grid_charging", "force_solar_only_charging"),
        (["blocked_solar_charge"], "blocked_solar_charge", "force_solar_only_charging"),
        (["blocked_solar_charge", "force_solar_only_charging"], "blocked_solar_charge", "discharge_allowed"),
        (["force_solar_only_charging"], "force_solar_only_charging", "discharge_allowed"),
        (list(CONTROLLABLE_ACTIONS), "battery_stopped", "battery_stopped"),
    ],
)
def test_unsupported_action_falls_back_to_what_the_battery_can_run(unsupported: list, action: str, expected: str) -> None:
    assert supported_action(action, frozenset(unsupported)) == expected
    assert supported_action(action, unsupported_actions(build_config({**OPTIONS, "unsupported_actions": unsupported}))) == expected


def test_unsupported_actions_ignore_unknown_values() -> None:
    config = build_config({**OPTIONS, "unsupported_actions": ["force_discharge", "discharge_allowed", "battery_stopped", "x"]})
    assert unsupported_actions(config) == {"force_discharge"}
    assert unsupported_actions(build_config(OPTIONS)) == frozenset()


def test_every_price_update_publishes_the_prices_the_plan_is_made_on_for_the_price_chart() -> None:
    """Attribute price_chart of sensor.battmind_powerwall_action, set with every price update (not by the plan, which may not run): one
    row per price period for 7 days, real and forecast in one list. The dashboard's price chart of every provider is drawn from it."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50)
    result = engine.run_job(snapshot(now, 50), engine.update_grid_prices)
    assert result.error is None, result.error
    rows = result.attributes["powerwall_action"]["price_chart"]
    times = [datetime.datetime.fromisoformat(row["time"]) for row in rows]
    midnight = datetime.datetime.combine(DAY, datetime.time())
    assert times == sorted(set(times)) and times[0] == midnight and times[-1] < midnight + datetime.timedelta(days=7)
    buy, sell = engine.get_grid_prices(), engine.get_sell_prices()
    for row, time in zip(rows, times):
        assert row["buy"] == pytest.approx(buy[time], abs=0.006)
        assert row["sell"] == (pytest.approx(sell[time], abs=0.006) if time in sell else None)
    # and the prices of the test itself (_price_rows): 1.0 + 0.6 (7-16) or 1.5 (17-20) + hour/100 today, 0.8 tomorrow
    by_time = dict(zip(times, rows))
    assert by_time[midnight + datetime.timedelta(hours=8)]["buy"] == 1.68 and by_time[midnight + datetime.timedelta(hours=18)]["buy"] == 2.68
    assert by_time[midnight + datetime.timedelta(days=1, hours=3)]["buy"] == 0.83
    # today and tomorrow are published prices, the days after a forecast
    forecast_from = midnight + datetime.timedelta(days=2)
    assert not any(row["forecast"] for row, time in zip(rows, times) if time < forecast_from)
    assert all(row["forecast"] for row, time in zip(rows, times) if time >= forecast_from) and times[-1] >= forecast_from
    # the sell price is the wholesale (here: the buy) price less the sell fee, once
    fee = abs(float(engine.config["prices"]["sell_fee"]))
    real = next(row for row in rows if not row["forecast"] and row["sell"] is not None)
    assert real["sell"] == pytest.approx(real["buy"] - fee, abs=0.011)


def test_a_failed_price_update_publishes_what_the_plan_has_never_the_rows_of_an_earlier_update(monkeypatch) -> None:
    """A sell price that cannot be had is no sell price (never the buy price); without buy prices there is nothing to draw: the chart
    must not keep the rows of an update that worked."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50)

    def published() -> list:
        result = engine.run_job(snapshot(now, 50), engine.update_grid_prices)
        return result.attributes["powerwall_action"]["price_chart"]

    rows = published()
    assert rows and any(row["sell"] is not None for row in rows)

    def fail(*args, **kwargs):
        raise ValueError("no prices")

    monkeypatch.setattr(engine, "get_sell_prices", fail)
    without_sell = published()
    assert [row["buy"] for row in without_sell] == [row["buy"] for row in rows] and all(row["sell"] is None for row in without_sell)
    monkeypatch.setattr(engine, "get_grid_prices", fail)
    assert published() == []
