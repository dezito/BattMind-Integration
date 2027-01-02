"""The plan without Home Assistant: which hours charge for the house, the limits on the profit, the solar surplus and what the rules show."""
from __future__ import annotations

import datetime

import pytest

from .engine_helpers import DAY, EXPENSIVE_HOURS, NO_SELLING, TZ, charge_hours, plan, snapshot, solar_engine, started_engine

CHEAP_HOURS = set(range(7)) | {21, 22, 23}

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
