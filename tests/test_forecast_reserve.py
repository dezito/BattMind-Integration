"""A reserve for the house that follows how far the consumption forecast is off (switch forecast_error_reserve).

Decided with the user: off by default; it only holds back sales (like usage_reserve, it never makes the plan buy power to fill it);
it covers the next 12 hours of house use; the score keeps the user's own reserve number.
"""
from __future__ import annotations

import datetime
import math
import pathlib

import pytest

import custom_components.battmind as battmind_package

from custom_components.battmind.const import build_config
from custom_components.battmind.const.settings import SWITCH_SETTINGS
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.planner.replay import ReplayInputs
from custom_components.battmind.engine.reserve import RESERVE_HOURS, extra_reserve_percent, reserve_floor
from custom_components.battmind.engine.storm import STORM_MAX_BUFFER, STORM_MIN_BUFFER

from .test_engine import DAY, OPTIONS, TEXTS, _power_values_db
from .test_planner_rules import realistic_snapshot

SWITCH = "forecast_error_reserve"
# only Maximise profit sells, so the sale hours are the ones the reserve limits; Most expensive periods is off because its daytime
# top-ups end the discharge period that Maximise profit buys the sold kWh back in
SELL_ONLY = {
    "optimizer_control": False, "most_profit": True, "usage_reserve": 20, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": False,
    "discharge_before_solar": False, "sell_excess_kwh_available": False, "grid_charge_to_sell": False, "force_powerwall_max_hours_old_discharge": False,
    "most_expensive_planner": False,
}


def peaks(timestamp: datetime.datetime) -> float:
    return 1.0 + (0.8 if timestamp.hour in (8, 12, 18) else 0.0) + 0.05 * timestamp.hour


def measured_days(relative: float, count: int = 8, kinds: tuple = ("ema", "trend", "average"), other: float | None = None) -> dict:
    """Closed analysis days whose consumption forecast was off by `relative` of the use (24 h, 10 kWh of use per hour)."""
    use = 240.0
    forecast = {"hours": 24, "use": use}
    for kind in ("ema", "trend", "average"):
        share = relative if kind in kinds or other is None else other
        forecast[kind] = [round(use * share, 3), 0.0]
    return {(DAY - datetime.timedelta(days=days)).isoformat(): {"forecast": dict(forecast)} for days in range(1, count + 1)}


def run(
    settings: dict, days: dict | None = None, hour: int = 12, level: float = 80, solar: bool = False, history: bool = True, options: dict | None = None,
    prices=peaks,
):
    """(engine, result): the plan of a 10 kWh battery over 3 days with these prices (no loss, 0.20 wear)."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    options = {
        **OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 3, "powerwall_battery_size": 10.0,
        "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.2, **(options or {}),
    }
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    startup = engine.run_job(realistic_snapshot(now, level, price_fn=prices), engine.startup, {"power_values": _power_values_db() if history else {}})
    assert startup.error is None
    if days is not None:
        engine.analysis_db["days"] = days
    if solar:
        engine.solar_prediction_db = {day: {"total": [0.0] * 6 + [2.0] * 12 + [0.0] * 6, "total_sell": [0.5] * 24} for day in range(9)}
    result = engine.run_job(realistic_snapshot(now, level, settings, price_fn=prices), engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def sold(engine: BattMindEngine) -> float:
    return sum(sale["kwh"] for day in engine.plan if isinstance(day, int) for sale in engine.plan[day]["force_discharge_timestamps"].values())


def sale_levels(engine: BattMindEngine) -> list[float]:
    """The battery level the rules' plan ends each sale hour with."""
    return [
        sum(engine.plan[day]["battery_level_flow"][timestamp.hour])
        for day in engine.plan if isinstance(day, int) for timestamp in engine.plan[day]["force_discharge_timestamps"]
    ]


# --- the figures --------------------------------------------------------------------------------------------------------------


def test_the_extra_reserve_is_the_buffers_part_of_the_need_as_a_battery_level() -> None:
    # 4.8 kWh of house use, 25 % off: 1.2 kWh, which is 8.9 % of a 13.5 kWh battery
    assert extra_reserve_percent(4.8, 0.25, 1.0, 13.5) == pytest.approx(8.889, abs=0.001)
    # the battery gives 1/efficiency kWh for every kWh it delivers
    assert extra_reserve_percent(4.8, 0.25, 0.9, 13.5) == pytest.approx(8.889 / 0.9, abs=0.001)


@pytest.mark.parametrize(("need", "buffer", "efficiency", "size"), [(0.0, 0.25, 1.0, 13.5), (-1.0, 0.25, 1.0, 13.5), (4.8, 0.0, 1.0, 13.5), (4.8, 0.25, 0.0, 13.5), (4.8, 0.25, 1.0, 0.0)])
def test_without_a_need_a_buffer_an_efficiency_or_a_battery_there_is_no_extra_reserve(need: float, buffer: float, efficiency: float, size: float) -> None:
    assert extra_reserve_percent(need, buffer, efficiency, size) == 0.0


def test_the_reserve_floor_is_the_lowest_level_plus_the_extra_never_past_the_highest_level() -> None:
    assert reserve_floor(8.9, 10.0, 100.0) == pytest.approx(18.9)
    assert reserve_floor(0.0, 10.0, 100.0) == 10.0
    assert reserve_floor(200.0, 10.0, 90.0) == 90.0


def test_the_reserve_covers_12_hours() -> None:
    assert RESERVE_HOURS == 12


# --- off is the plan as it was ----------------------------------------------------------------------------------------------


def test_the_switch_is_off_by_default() -> None:
    assert SWITCH_SETTINGS[SWITCH]["default"] is False


def test_with_the_switch_off_the_reserve_is_the_users_own_and_nothing_is_published() -> None:
    engine, result = run({**SELL_ONLY, "usage_reserve": 35}, days=measured_days(0.5))
    assert engine.reserve_state is None
    assert engine.run_job(realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(12, 30)), 80, {"usage_reserve": 35}), engine.usage_reserve_level).value == 35
    assert "usage_reserve" not in result.attributes["powerwall_action"]


def test_with_the_switch_off_a_measured_error_changes_neither_the_plan_nor_the_hash() -> None:
    plain, _ = run(SELL_ONLY)
    measured, _ = run(SELL_ONLY, days=measured_days(0.9))
    assert sold(plain) > 0.0, "the scenario sells"
    assert sold(measured) == sold(plain) and sale_levels(measured) == sale_levels(plain)
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(12, 30)), 80, SELL_ONLY, price_fn=peaks)
    assert plain.run_job(snap, plain.plan_inputs_hash).value == measured.run_job(snap, measured.plan_inputs_hash).value


# --- on ---------------------------------------------------------------------------------------------------------------------


def test_with_no_measured_error_the_minimum_buffer_is_used_never_none() -> None:
    engine, result = run({**SELL_ONLY, SWITCH: True})
    state = engine.reserve_state
    assert state["buffer"] == STORM_MIN_BUFFER and state["buffer_from"] == "default"
    assert state["need_kwh"] > 0.0 and state["extra_percent"] > 0.0
    published = result.attributes["powerwall_action"]["usage_reserve"]
    assert published["buffer_percent"] == round(STORM_MIN_BUFFER * 100) and published["buffer_from"] == "default"


def test_the_buffer_is_the_measured_error_of_the_forecast_type_in_use() -> None:
    engine, result = run({**SELL_ONLY, SWITCH: True}, days=measured_days(0.4, kinds=("ema",), other=0.9))  # ema is the type in use
    assert engine.reserve_state["buffer"] == pytest.approx(0.4) and engine.reserve_state["buffer_from"] == "measured"
    assert result.attributes["powerwall_action"]["usage_reserve"]["buffer_from"] == "measured"


def test_fewer_than_the_minimum_days_of_measurements_count_as_unknown() -> None:
    engine, _ = run({**SELL_ONLY, SWITCH: True}, days=measured_days(0.5, count=3))
    assert engine.reserve_state["buffer"] == STORM_MIN_BUFFER and engine.reserve_state["buffer_from"] == "default"


def test_a_forecast_that_was_off_by_more_than_the_use_is_capped() -> None:
    engine, _ = run({**SELL_ONLY, SWITCH: True}, days=measured_days(3.0))
    assert engine.reserve_state["buffer"] == STORM_MAX_BUFFER


def test_the_reserve_is_the_users_own_or_the_extra_whichever_is_higher() -> None:
    engine, _ = run({**SELL_ONLY, SWITCH: True, "usage_reserve": 20}, days=measured_days(0.4))
    floor = engine.reserve_state["floor"]
    assert floor > 20.0
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    assert engine.run_job(realistic_snapshot(now, 80, {SWITCH: True, "usage_reserve": 20}), engine.usage_reserve_level).value == pytest.approx(floor)
    # a reserve the user sets above it is theirs
    assert engine.run_job(realistic_snapshot(now, 80, {SWITCH: True, "usage_reserve": 95}), engine.usage_reserve_level).value == 95
    # and it is theirs again the moment the switch is turned off
    assert engine.run_job(realistic_snapshot(now, 80, {SWITCH: False, "usage_reserve": 20}), engine.usage_reserve_level).value == 20


def test_hours_without_a_forecast_make_the_need_incomplete_not_zero() -> None:
    engine, result = run({**SELL_ONLY, SWITCH: True}, history=False)  # a new installation: no consumption history
    assert engine.reserve_state["complete"] is False
    assert result.attributes["powerwall_action"]["usage_reserve"]["complete"] is False
    full, _ = run({**SELL_ONLY, SWITCH: True})
    assert full.reserve_state["complete"] is True


def test_hours_the_sun_covers_are_not_counted_in_the_need() -> None:
    dark, _ = run({**SELL_ONLY, SWITCH: True})
    sunny, _ = run({**SELL_ONLY, SWITCH: True}, solar=True)
    assert 0.0 < sunny.reserve_state["need_kwh"] < dark.reserve_state["need_kwh"]


def test_the_need_and_the_level_are_the_figures_of_the_house() -> None:
    """The house of the fixtures uses 0.6 kWh an hour and 1.5 kWh from 17 to 21. At 12:30 the 12 hours from now are: what is left of
    12 (0.5 h), 13-23, and half of 00 tomorrow: 0.3 + 2.4 + 7.5 + 1.2 + 0.3 = 11.7 kWh, 20 % off, on a 10 kWh battery with no loss."""
    engine, _ = run({**SELL_ONLY, SWITCH: True})
    state = engine.reserve_state
    assert state["need_kwh"] == pytest.approx(11.7)
    assert state["extra_percent"] == pytest.approx(11.7 * 0.2 / 10.0 * 100.0)
    assert state["floor"] == pytest.approx(engine.config["solar"]["powerwall_battery_level_min"] + 23.4)


def test_the_battery_gives_one_over_the_efficiency_for_every_kwh_it_delivers() -> None:
    engine, _ = run({**SELL_ONLY, SWITCH: True}, options={"powerwall_charge_discharge_loss": 0.3})
    assert engine.reserve_state["extra_percent"] == pytest.approx(11.7 * 0.2 / math.sqrt(0.7) / 10.0 * 100.0)


@pytest.mark.parametrize("days", [3, 1])
def test_the_window_goes_past_midnight_also_when_only_today_is_planned(days: int) -> None:
    """At 20:30: 0.75 (20) + 1.5 (21) + 1.2 (22, 23) + 4.8 (00-07 tomorrow) + 0.3 (half of 08) = 8.55 kWh. With one planned day tomorrow's
    hours come from the forecast of the hour of the day, never as 0 (the reserve would fade out every evening)."""
    engine, _ = run({**SELL_ONLY, SWITCH: True}, hour=20, options={"days_to_predict": days})
    assert engine.reserve_state["need_kwh"] == pytest.approx(8.55) and engine.reserve_state["complete"] is True


def test_the_sun_of_tomorrow_morning_counts_also_when_only_today_is_planned() -> None:
    """At 22:30 the sun covers 06-17: the need is 0.3 + 0.6 (22, 23) + 3.6 (00-05) = 4.5 kWh with one planned day and with three."""
    for days in (3, 1):
        engine, _ = run({**SELL_ONLY, SWITCH: True}, hour=22, solar=True, options={"days_to_predict": days})
        assert engine.reserve_state["need_kwh"] == pytest.approx(4.5), days


def test_the_forecast_of_an_hour_past_the_planned_days_is_the_figure_the_plan_makes() -> None:
    """Ema, trend and average differ on a history that changes; the correction factor multiplies; no history is 0 (never a guess)."""
    engine, _ = run({**SELL_ONLY, SWITCH: True})
    series = engine.power_values_db[15]["power_consumption_without_all_exclusion"]
    engine.power_values_db[15]["power_consumption_without_all_exclusion"] = [[stamp, value] for (stamp, _), value in zip(series, (900.0, 500.0, 300.0, 200.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0))]
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = realistic_snapshot(now, 80, {**SELL_ONLY, SWITCH: True}, price_fn=peaks)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    prediction = engine.plan[0]["hour_cost_prediction"]
    factor, when = prediction["correction_factor"], datetime.datetime.combine(DAY, datetime.time(15))
    figures = {kind: prediction[kind][15]["kwh"] for kind in ("ema", "trend", "average")}
    assert len({round(kwh, 6) for kwh in figures.values()}) == 3, "the three types give three figures"
    for kind, kwh in figures.items():
        assert engine.run_job(snap, engine.consumption_forecast_kwh, when, kind, factor).value == pytest.approx(kwh), kind
        assert engine.run_job(snap, engine.consumption_forecast_kwh, when, kind, 1.7).value == pytest.approx(kwh / factor * 1.7), kind
    engine.power_values_db[15]["power_consumption_without_all_exclusion"] = []
    assert engine.run_job(snap, engine.consumption_forecast_kwh, when, "ema", factor).value == 0.0


def test_the_reserve_is_never_above_the_highest_level() -> None:
    engine, _ = run({**SELL_ONLY, SWITCH: True}, days=measured_days(3.0))
    assert engine.reserve_state["extra_percent"] > 100.0
    assert engine.reserve_state["floor"] == engine.config["solar"]["powerwall_battery_level_max"]


def test_a_new_installation_without_history_keeps_the_users_reserve() -> None:
    engine, _ = run({**SELL_ONLY, SWITCH: True, "usage_reserve": 20}, history=False)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    assert engine.reserve_state["need_kwh"] == 0.0 and engine.reserve_state["complete"] is False
    assert engine.run_job(realistic_snapshot(now, 80, {SWITCH: True, "usage_reserve": 20}), engine.usage_reserve_level).value == 20


def test_the_published_reserve_is_taken_away_when_the_switch_is_turned_off() -> None:
    engine, first = run({**SELL_ONLY, SWITCH: True}, days=measured_days(0.4))
    assert first.attributes["powerwall_action"]["usage_reserve"]["level"] > 20.0
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    off = engine.run_job(realistic_snapshot(now, 80, SELL_ONLY, price_fn=peaks), engine.charge_if_needed, True)
    assert off.error is None and off.attributes["powerwall_action"]["usage_reserve"] is None  # the sensor does not keep the old one
    later = engine.run_job(realistic_snapshot(now, 80, SELL_ONLY, price_fn=peaks), engine.charge_if_needed, True)
    assert "usage_reserve" not in later.attributes["powerwall_action"]


def test_only_the_reserve_the_replay_and_the_score_read_the_users_number_directly() -> None:
    """Every other reader of the reserve asks usage_reserve_level(): the plan sells to the level the battery stops at."""
    package = pathlib.Path(battmind_package.__file__).parent
    found = {path.relative_to(package).as_posix() for path in package.rglob("*.py") if 'number("usage_reserve")' in path.read_text(encoding="utf-8")}
    assert found == {"engine/reserve.py", "engine/planner/replay.py", "engine/analysis/recording.py", "engine/analysis/reasons.py"}


def test_the_rules_plan_holds_back_sales_to_keep_the_reserve() -> None:
    """From 60 % at 08:30 the plan sells three times (one sale ends at 25 %); a reserve of 36 % keeps the other two and drops it."""
    off, _ = run(SELL_ONLY, hour=8, level=60)
    on, _ = run({**SELL_ONLY, SWITCH: True}, days=measured_days(0.3), hour=8, level=60)
    floor = on.reserve_state["floor"]
    assert floor > 30.0, "the scenario has a reserve that matters"
    assert len(sale_levels(off)) == 3 and min(sale_levels(off)) < floor - 0.5, "without the extra reserve a sale ends under it"
    assert sale_levels(on), "the scenario still sells"
    assert min(sale_levels(on)) >= floor - 0.5
    assert sold(on) < sold(off)


def test_the_optimiser_is_given_the_reserve_the_rules_keep() -> None:
    engine, _ = run({**SELL_ONLY, SWITCH: True}, days=measured_days(0.3), hour=8, level=60)
    now = datetime.datetime.combine(DAY, datetime.time(8, 30))
    snap = realistic_snapshot(now, 60, {**SELL_ONLY, SWITCH: True}, price_fn=peaks)
    config = engine.run_job(snap, engine.optimizer_config, 3.0, 3.0, 0.95).value
    assert config.usage_reserve == pytest.approx(engine.reserve_state["floor"]) and config.usage_reserve > 20.0
    plain = engine.run_job(realistic_snapshot(now, 60, SELL_ONLY, price_fn=peaks), engine.optimizer_config, 3.0, 3.0, 0.95).value
    assert plain.usage_reserve == 20


def test_the_reserve_never_makes_the_plan_buy_power_to_fill_it() -> None:
    """Only sales are held back: the grid charges of the plan are the ones that pay without the reserve (here: none are made)."""
    for optimizer in (False, True):
        settings = {**SELL_ONLY, "optimizer_control": optimizer, "cheapest_hour_fill_planner": False, "needed_before_max_level_planner": False, "only_discharge_on_profit": False}
        on, _ = run({**settings, SWITCH: True}, days=measured_days(1.0), level=40)
        off, _ = run(settings, level=40)
        assert set(on.charge_hours) <= set(off.charge_hours), optimizer


def test_the_published_reserve_says_where_it_comes_from() -> None:
    _, result = run({**SELL_ONLY, SWITCH: True}, days=measured_days(0.4))
    published = result.attributes["powerwall_action"]["usage_reserve"]
    assert set(published) == {"level", "extra_percent", "buffer_percent", "buffer_from", "need_kwh", "hours", "complete"}
    assert published["hours"] == RESERVE_HOURS and published["buffer_percent"] == 40 and published["level"] > 20.0


# --- the plan and the battery agree ---------------------------------------------------------------------------------------------


def test_the_battery_stops_exporting_at_the_reserve_the_plan_used() -> None:
    """charge_if_needed() reads the same reserve as the plan: a sale that is planned for this hour is not run under it."""
    settings = {**SELL_ONLY, SWITCH: True, "usage_reserve": 5}
    engine, _ = run(settings, days=measured_days(0.2), hour=12, level=90)
    # a sale in the hour that is going on, as the rules make them
    engine.plan[0]["force_discharge_timestamps"][datetime.datetime.combine(DAY, datetime.time(12))] = {"kwh": 1.0, "profit": 1.0, "emoji": ""}
    now = datetime.datetime.combine(DAY, datetime.time(12, 40))
    snap = realistic_snapshot(now, 90, settings, price_fn=peaks)
    first = engine.run_job(snap, engine.charge_if_needed, False)
    assert first.error is None and first.states["powerwall_action"] == "force_discharge", "above the reserve the sale runs"
    engine.reserve_state["floor"] = 95.0  # the plan is unchanged, but the battery is under the reserve it was made with
    again = engine.run_job(snap, engine.charge_if_needed, False)
    assert again.error is None and again.states["powerwall_action"] == "discharge_allowed"


# --- the plan is made again when the measurements change -------------------------------------------------------------------------


def test_the_plan_inputs_follow_the_measured_error_only_with_the_switch_on() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    for switch, differs in ((True, True), (False, False)):
        settings = {**SELL_ONLY, SWITCH: switch}
        engine, _ = run(settings, days=measured_days(0.2))
        snap = realistic_snapshot(now, 80, settings, price_fn=peaks)
        before = engine.run_job(snap, engine.plan_inputs_hash).value
        engine.analysis_db["days"] = measured_days(0.6)
        assert (engine.run_job(snap, engine.plan_inputs_hash).value != before) is differs, switch


# --- the what-if keeps the user's reserve -----------------------------------------------------------------------------------------


def test_the_what_if_replay_keeps_the_users_reserve() -> None:
    """The replay has empty databases: a buffer from them would be the minimum, and the what-if would change with the switch."""
    replay = type("ReplayEngine", (ReplayInputs, BattMindEngine), {})(build_config(OPTIONS), "test", TEXTS)
    replay.reserve_state = {"floor": 90.0}
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(12, 30)), 80, {SWITCH: True, "usage_reserve": 25})
    assert replay.run_job(snap, replay.usage_reserve_level).value == 25
