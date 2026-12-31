"""Quiet hours (switch quiet_hours) and the hours the user chooses (action choose_hours): the plan, and the live control that asks the
same decision. The action, the entities and what is kept over a restart: test_grid_hours_ha.py."""
from __future__ import annotations

import datetime
import random
from dataclasses import replace

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.grid_hours import highest_level, release_hours
from custom_components.battmind.engine.optimizer import (
    CHOSEN_HOUR_RULE, FOR_STORM, FOR_TARGET, GRID_CLOSED, GRID_FORCED, GRID_RELEASED, HOLD, OptimizerConfig, OptimizerHour, carry_floor,
    enforce_level_target, enforce_storm_floor, FRACTIONS, OptimizerResult, optimize_chosen, optimize_per_day, optimize_with_rules,
    set_target_needs, step_hour,
)
from custom_components.battmind.engine.planner._helpers import _running_battery_price
from custom_components.battmind.engine.planner.replay import ReplayInputs
from custom_components.battmind.utils.grid_hours import (
    CHARGE, FORCED, FREE, NO_CHARGE, QUIET, SKIPPED, clock_text, current_choices, following_hours, hour_decision, hour_start, may_charge,
    plan_choices, quiet_clock_hours, read_choices, write_choices,
)

from .test_engine import DAY, OPTIONS, TEXTS, TZ, _power_values_db
from .test_planner_rules import realistic_snapshot
from .test_storm_plan import ENTITY, meteoalarm

UTC = datetime.timezone.utc
NOW = datetime.datetime.combine(DAY, datetime.time(18, 30))
TOMORROW = DAY + datetime.timedelta(days=1)
SELL_OPTIONS = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell"}
OPTIONS_WITHOUT_SALE = {"energidataservice_sell_entity_id": None}
QUIET_ON = {"quiet_hours": True, "quiet_hours_start": "22:00", "quiet_hours_end": "06:00"}
RULES = {
    "cheapest_hour_fill_planner": True, "cheapest_hour_fill_up": True, "most_expensive_planner": True, "needed_before_max_level_planner": True,
    "negative_price_planner": True, "grid_charge_to_sell": True,
}
SPRING = datetime.date(2027, 3, 28)  # 02:00-03:00 does not exist
AUTUMN = datetime.date(2026, 10, 25)  # 02:00-03:00 happens twice


def at(clock: str, day: datetime.date = TOMORROW) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time.fromisoformat(clock))


def utc(hour: datetime.datetime, fold: int = 0) -> datetime.datetime:
    return hour.replace(tzinfo=TZ, fold=fold).astimezone(UTC)


def night(ts: datetime.datetime) -> float:
    """Cheap at night, dear in the evening."""
    return 0.2 + ts.hour / 1000 if ts.hour < 6 else 3.0 if 17 <= ts.hour <= 20 else 1.5 + ts.hour / 1000


def run(settings: dict | None = None, choices: dict | None = None, now=NOW, level: float = 30.0, options: dict | None = None, price_fn=night,
        engine: BattMindEngine | None = None, solar: list | None = None, prepare=None, **kwargs):
    """A plan of the engine with every charge rule on: (engine, result). choices: {plan hour (naive local): choice}."""
    engine_ = engine
    if engine_ is None:
        engine_ = BattMindEngine(build_config({**SELL_OPTIONS, **(options or {})}), "test", TEXTS)
        started = realistic_snapshot(now, level, price_fn=price_fn, **kwargs)
        if prepare:
            prepare(started)
        assert engine_.run_job(started, engine_.startup, {"power_values": _power_values_db()}).error is None
        if solar:
            engine_.solar_prediction_db = {day: {"total": solar, "total_sell": [0.5] * 24} for day in range(9)}
    snap = realistic_snapshot(now, level, {**RULES, **(settings or {})}, price_fn=price_fn, **kwargs)
    snap.grid_choices = {key if key.tzinfo else utc(key): choice for key, choice in (choices or {}).items()}
    if prepare:
        prepare(snap)
    result = engine_.run_job(snap, engine_.charge_if_needed, engine is None)
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()], result.notifications
    return engine_, result


def sessions(engine: BattMindEngine) -> dict:
    return {ts: session for ts, session in engine.charge_hours.items() if isinstance(ts, datetime.datetime)}


def hour_kwh(engine: BattMindEngine) -> dict:
    total: dict = {}
    for ts, session in sessions(engine).items():
        hour = ts.replace(minute=0)
        total[hour] = total.get(hour, 0.0) + session["kWh"]
    return total


def action(result) -> str:
    return result.states["powerwall_action"]


def told(result) -> dict:
    return result.attributes["powerwall_action"]["grid_hours"]


# --------------------------------------------------------------------------- #
# The decision
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("start", "end", "hours"), [
    ("22:00", "06:00", {22, 23, 0, 1, 2, 3, 4, 5}),
    ("22:30", "06:15", {22, 23, 0, 1, 2, 3, 4, 5, 6}),  # an hour the times touch is quiet in full
    ("17:00", "21:00", {17, 18, 19, 20}),
    ("17:10", "17:20", {17}),
    ("00:00", "00:00", set()),
    ("07:00", "07:00", set()),  # the same time is no quiet hours, never the whole day
    ("22:40", "22:10", set(range(24)) - {22}),  # never every hour of the day
    ("22:00", "21:59", set(range(24)) - {21}),
    ("", "06:00", set()),
    ("22:00", "unknown", set()),
])
def test_the_quiet_hours_are_whole_clock_hours(start: str, end: str, hours: set) -> None:
    assert quiet_clock_hours(start, end) == hours


def test_the_users_choice_goes_before_the_quiet_hours() -> None:
    quiet = quiet_clock_hours("22:00", "06:00")
    choices = {at("23:00"): CHARGE, at("12:00"): NO_CHARGE, at("02:00"): NO_CHARGE}
    assert hour_decision(at("23:00"), quiet, choices) == FORCED
    assert hour_decision(at("12:00"), quiet, choices) == SKIPPED
    assert hour_decision(at("02:00"), quiet, choices) == SKIPPED
    assert hour_decision(at("03:00"), quiet, choices) == QUIET
    assert hour_decision(at("13:00"), quiet, choices) == FREE


def test_what_a_closed_hour_can_be_released_for() -> None:
    assert may_charge(FREE) and may_charge(FORCED)
    assert not may_charge(QUIET) and not may_charge(SKIPPED)
    assert may_charge(QUIET, (FOR_TARGET,)) and may_charge(QUIET, (FOR_STORM,))
    assert may_charge(SKIPPED, (FOR_STORM,)) and not may_charge(SKIPPED, (FOR_TARGET,))  # the target never goes before the user's choice


def test_the_repeated_hour_is_two_hours_and_the_plan_has_the_one_that_comes_first() -> None:
    first, second = utc(at("02:00", AUTUMN)), utc(at("02:00", AUTUMN), 1)
    assert second - first == datetime.timedelta(hours=1) and following_hours(first, 2) == [first, second]
    before, between = first - datetime.timedelta(hours=5), second + datetime.timedelta(minutes=10)
    both = {first: CHARGE, second: NO_CHARGE}
    assert plan_choices(both, before, TZ) == {at("02:00", AUTUMN): CHARGE}
    assert plan_choices(both, between, TZ) == {at("02:00", AUTUMN): NO_CHARGE}
    assert plan_choices({second: CHARGE}, before, TZ) == {}  # the plan's hour is the first one, and that has no choice
    assert plan_choices({second: CHARGE}, between, TZ) == {at("02:00", AUTUMN): CHARGE}
    assert clock_text(first, TZ) == "25/10 02:00 (+02:00)" and clock_text(second, TZ) == "25/10 02:00 (+01:00)"
    assert clock_text(utc(at("03:00", AUTUMN)), TZ) == "25/10 03:00"
    assert hour_start(second + datetime.timedelta(minutes=40), TZ) == second


def test_the_missing_hour_of_the_spring_is_no_hour() -> None:
    start = utc(at("01:00", SPRING))
    assert [hour.astimezone(TZ).hour for hour in following_hours(start, 3)] == [1, 3, 4]


def test_the_stored_choices_are_read_back_and_the_old_ones_go() -> None:
    now = utc(at("12:30"))
    choices = {utc(at("11:00")): CHARGE, utc(at("12:00")): NO_CHARGE, utc(at("15:00")): CHARGE}
    assert read_choices(write_choices(choices)) == choices
    assert set(current_choices(choices, now)) == {utc(at("12:00")), utc(at("15:00"))}  # the hour going on still counts
    assert set(current_choices(choices, utc(at("13:00")))) == {utc(at("15:00"))}
    # what is no choice is left out, never guessed
    assert read_choices({"x": CHARGE, "2026-09-03T10:00:00": CHARGE, "2026-09-03T10:00:00+00:00": "maybe", 3: CHARGE}) == {}
    assert read_choices(None) == read_choices([1]) == {}


# --------------------------------------------------------------------------- #
# Nothing decided: nothing changes
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("control", [True, False])
@pytest.mark.parametrize("quarters", [True, False])
def test_without_quiet_hours_and_choices_the_plan_is_the_same(control: bool, quarters: bool) -> None:
    base, before = run({"optimizer_control": control}, quarters=quarters)
    # the times of the quiet hours and the second switch change nothing while the first is off; from = to is no quiet hours
    off, after = run({"optimizer_control": control, "quiet_hours": False, "quiet_hours_start": "00:00", "quiet_hours_end": "23:00"}, quarters=quarters)
    same, _ = run({"optimizer_control": control, "quiet_hours": True, "quiet_hours_start": "03:00", "quiet_hours_end": "03:00"}, quarters=quarters)
    for engine in (off, same):
        assert engine.charge_hours == base.charge_hours
        assert engine.optimizer_shadow == base.optimizer_shadow
        assert {day: base.plan[day]["battery_level_flow"] for day in base.plan} == {day: engine.plan[day]["battery_level_flow"] for day in engine.plan}
    assert before.attributes["powerwall_action"].keys() == after.attributes["powerwall_action"].keys()
    assert "grid_hours" not in after.attributes["powerwall_action"] and off.last_overview == base.last_overview


def test_a_what_if_has_no_quiet_hours() -> None:
    assert ReplayInputs.grid_hours_status(object()) is None


# --------------------------------------------------------------------------- #
# Quiet hours
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("control", [True, False])
@pytest.mark.parametrize("quarters", [True, False])
def test_nothing_is_charged_in_the_quiet_hours(control: bool, quarters: bool) -> None:
    """The cheapest hours of every night are quiet, over midnight: the rules and the optimiser find other hours."""
    without, _ = run({"optimizer_control": control}, quarters=quarters)
    assert {ts.hour for ts in sessions(without)} & {0, 1, 2, 3, 4, 5}
    engine, result = run({**QUIET_ON, "optimizer_control": control}, quarters=quarters)
    assert sessions(engine) and not {ts.hour for ts in sessions(engine)} & {22, 23, 0, 1, 2, 3, 4, 5}
    for plan in engine.shadow_plan_actions.values():  # neither of the two plans, whichever controls the battery
        assert not [ts for ts, (name, limit) in plan.items() if name == "grid_charging" and (ts.hour >= 22 or ts.hour < 6)]
    assert told(result)["quiet_hours"] == "22:00-06:00" and "22:00-06:00" in engine.last_overview


@pytest.mark.parametrize("control", [True, False])
def test_a_negative_price_is_not_charged_in_a_quiet_hour(control: bool) -> None:
    def price(ts):
        return -1.0 if ts.hour in (2, 3, 12) else 1.5

    engine, _ = run({**QUIET_ON, "optimizer_control": control}, price_fn=price)
    assert 12 in {ts.hour for ts in sessions(engine)} and not {ts.hour for ts in sessions(engine)} & {2, 3}


@pytest.mark.parametrize("control", [True, False])
def test_the_own_sun_still_charges_and_the_grid_never_tops_it_up(control: bool) -> None:
    sun = [0.0] * 10 + [1.5] * 4 + [0.0] * 10
    engine, _ = run(
        {"quiet_hours": True, "quiet_hours_start": "10:00", "quiet_hours_end": "14:00", "optimizer_control": control, "solar_charging": True},
        level=10.0, now=at("08:30", DAY), solar=sun, price_fn=lambda ts: 0.1 if 10 <= ts.hour < 14 else 1.5 if ts.hour < 17 else 3.0,
    )
    flow = engine.plan[0]["battery_level_flow"]
    assert sum(flow[13]) > sum(flow[9]) + 5.0  # the sun
    assert not [ts for ts in sessions(engine) if 10 <= ts.hour < 14]


@pytest.mark.parametrize("control", [True, False])
def test_a_charge_that_is_running_stops_when_the_quiet_hours_begin(control: bool) -> None:
    def price(ts):
        return 0.1 if ts.hour in (21, 22, 23) else 3.0

    settings = {**QUIET_ON, "optimizer_control": control}
    engine, result = run(settings, now=at("21:30", DAY), level=10.0, price_fn=price)
    assert action(result) == "grid_charging"
    actions = []
    for clock in ("21:55", "22:00", "22:05", "22:59", "23:30"):
        _, result = run(settings, now=at(clock, DAY), level=30.0, price_fn=price, engine=engine)
        actions.append(action(result) == "grid_charging")
    assert actions == [True, False, False, False, False]


def test_the_live_control_asks_the_same_decision_when_the_plan_is_an_old_one() -> None:
    """The hour was closed after the plan was made and no new plan could be made: the charge session of the old plan does not run."""
    engine, result = run(now=at("02:10"), level=10.0)
    assert action(result) == "grid_charging"
    assert engine.current_hour_in_charge_hours() is not None or sessions(engine)
    snap = realistic_snapshot(at("02:20"), 20.0, {**RULES, **QUIET_ON}, price_fn=night)
    assert engine.run_job(snap, engine.current_hour_in_charge_hours).value is None
    snap = realistic_snapshot(at("02:20"), 20.0, RULES, price_fn=night)
    assert engine.run_job(snap, engine.current_hour_in_charge_hours).value is not None
    snap.grid_choices = {utc(at("02:00")): NO_CHARGE}
    assert engine.run_job(snap, engine.current_hour_in_charge_hours).value is None


@pytest.mark.parametrize("day", [SPRING, AUTUMN])
@pytest.mark.parametrize("control", [True, False])
def test_the_quiet_hours_on_the_days_the_clock_changes(day: datetime.date, control: bool) -> None:
    now = at("18:30", day - datetime.timedelta(days=1))
    engine, _ = run({**QUIET_ON, "optimizer_control": control}, now=now)
    assert sessions(engine) and not [ts for ts in sessions(engine) if ts.hour >= 22 or ts.hour < 6]
    # both of the repeated hours are quiet
    if day == AUTUMN:
        for fold in (0, 1):
            snap = realistic_snapshot(at("02:30", day).replace(fold=fold), 20.0, {**RULES, **QUIET_ON}, price_fn=night)
            assert engine.run_job(snap, engine.grid_charge_allowed_now).value is False


# --------------------------------------------------------------------------- #
# A quiet hour that is needed
# --------------------------------------------------------------------------- #


def _target(level: float, clock: str = "07:00", **settings) -> dict:
    return {"level_target": True, "level_target_percent": level, "level_target_time": clock, **settings}


@pytest.mark.parametrize("control", [True, False])
def test_a_target_the_other_hours_can_reach_uses_no_quiet_hour(control: bool) -> None:
    engine, result = run({**QUIET_ON, **_target(80), "optimizer_control": control})
    assert told(result)["used_quiet_hours"] == [] and told(result)["missed_targets"] == []
    assert not [ts for ts in sessions(engine) if ts.hour >= 22 or ts.hour < 6]
    assert result.attributes["powerwall_action"]["level_target"]["targets"][0]["reached"] is True


@pytest.mark.parametrize("control", [True, False])
def test_a_target_gets_the_quiet_hours_it_needs_as_few_and_as_cheap_as_possible(control: bool) -> None:
    """From 21:30 the open hours before 07:00 are the rest of 21 and 06: what they can't give is charged in the cheapest quiet hours."""
    settings = {**QUIET_ON, **_target(95), "optimizer_control": control}
    engine, result = run(settings, now=at("21:30", DAY), level=10.0)
    used = [item["hour"] for item in told(result)["used_quiet_hours"]]
    assert result.attributes["powerwall_action"]["level_target"]["targets"][0]["reached"] is True
    cheapest = sorted([at("22:00", DAY), at("23:00", DAY), *(at(f"{hour:02d}:00") for hour in range(6))], key=lambda ts: (night(ts), ts))
    assert used and sorted(used) == sorted(cheapest[: len(used)])
    size, per_hour = engine.battery_size_used()[0], engine.max_kwh_charging * engine.battery_efficiency()
    missing = 0.85 * size - 1.5 * per_hour
    assert len(used) == -(-missing // per_hour)  # no more than it takes
    assert all(ts in used for ts in hour_kwh(engine) if ts.hour >= 22 or ts.hour < 6)
    assert "missed_targets" in told(result) and told(result)["missed_targets"] == []
    assert result.conditions["level_target_closed"][0] is False


@pytest.mark.parametrize("control", [True, False])
def test_with_the_second_switch_off_the_quiet_hours_are_kept_and_the_user_is_told(control: bool) -> None:
    settings = {**QUIET_ON, **_target(95), "optimizer_control": control, "quiet_hours_charge_when_needed": False}
    engine, result = run(settings, now=at("21:30", DAY), level=10.0)
    assert not [ts for ts in sessions(engine) if ts.hour >= 22 or ts.hour < 6]
    missed = told(result)["missed_targets"]
    assert missed[0]["at"] == at("07:00") and missed[0]["percent"] == 95 and missed[0]["expected_percent"] < 90
    active, params = result.conditions["level_target_closed"]
    assert active is True and params["time"] == at("07:00").strftime("%d/%m %H:%M")
    assert result.attributes["powerwall_action"]["level_target"]["targets"][0]["reached"] is False


def test_no_target_with_a_price_says_nothing_about_a_missed_target() -> None:
    """Between two targets, while the next has no price yet: neither missed nor reached, else every day would send a new notification."""
    engine, _ = run({**QUIET_ON, **_target(95), "quiet_hours_charge_when_needed": False}, now=at("21:30", DAY), level=10.0)
    engine.grid_hours_plan["missed"], engine.level_target_plan["targets"] = [], []

    def notice():
        engine._grid_hours_notice(engine.grid_hours_plan)

    assert engine.run_job(realistic_snapshot(NOW, 10.0), notice).conditions == {}


def hours_of(prices: list[float], **fields) -> list[OptimizerHour]:
    start = at("00:00")
    return [OptimizerHour(start + datetime.timedelta(hours=index), price, 0.1, 0.5, 0.0, **fields) for index, price in enumerate(prices)]


CFG = OptimizerConfig(battery_size=10.0, level_min=0.0, level_max=100.0, max_charge=2.0, max_discharge=2.0, efficiency=1.0, wear=0.0)


def test_release_hours_takes_few_and_cheap_ones_and_closes_what_is_not_needed() -> None:
    hours = hours_of([1.0, 0.5, 0.3, 0.4, 0.9, 2.0])
    closed = {0, 1, 2, 3, 4}
    assert release_hours(hours, 0.0, CFG, [(5, 20.0, False)], closed, [closed]) == set()  # hour 5 gives it
    assert release_hours(hours, 0.0, CFG, [(5, 60.0, False)], closed, [closed]) == {2, 3}
    assert release_hours(hours, 0.0, CFG, [(5, 200.0, False)], closed, [closed]) == {1, 2, 3, 4}  # full after five hours: no more
    assert release_hours(hours, 0.0, CFG, [(1, 40.0, False), (5, 60.0, False)], closed, [closed]) == {0, 1}
    # the first group before the next, also when the next is cheaper
    assert release_hours(hours, 0.0, CFG, [(5, 60.0, False)], closed, [{0, 4}, {1, 2, 3}]) == {0, 4}
    # the hour going on has little left, but it is the cheapest: it is never closed because a dearer one alone would do
    small = [replace(hours[0], buy=0.1, fraction=0.1), *hours[1:]]
    assert release_hours(small, 0.0, CFG, [(5, 40.0, False)], closed, [closed]) == {0, 2}
    # released already, it stays so while the goal is above the level and it helps
    assert release_hours(hours, 0.0, CFG, [(5, 60.0, False)], closed, [closed], keep=True) == {0, 2}
    assert release_hours(hours, 60.0, CFG, [(5, 60.0, False)], closed, [closed], keep=True) == set()
    assert release_hours(hours, 0.0, CFG, [(5, 60.0, False)], closed - {0}, [closed - {0}], keep=True) == {2}
    assert highest_level(hours, 0.0, CFG, closed, 5, False) == pytest.approx(20.0)


def test_a_slower_battery_than_planned_gets_its_quiet_hours_in_time() -> None:
    """80 % at 07:00 with only 06:00 open: at the full rate that hour is just enough, so without a margin the quiet hours would first be
    opened when they are over."""
    settings = {"quiet_hours": True, "quiet_hours_start": "22:00", "quiet_hours_end": "06:00", **_target(80)}
    engine, _ = run(settings, now=at("04:00"), level=52.0, price_fn=lambda ts: 1.0 if ts.hour < 6 else 0.9, options=THREE_KW)
    assert len(engine.grid_hours_plan["released"]) == 1
    _, _, level = lived(settings, None, 49.0, lambda ts: 1.0 if ts.hour < 6 else 0.9, at("04:00"), at("07:00"), 0.92, options=THREE_KW)
    assert level >= 79.0


def test_a_released_hour_charges_only_what_the_target_needs() -> None:
    """A cheap quiet hour that is released for a target of 30 % is not used to fill the battery."""
    for optimise in (optimize_with_rules, optimize_per_day):
        hours = hours_of([5.0, 0.1, 5.0, 5.0, 5.0])
        hours[2].target, hours[1].grid, hours[1].grid_for = 30.0, GRID_RELEASED, (FOR_TARGET,)
        for index in (0, 2):
            hours[index].grid = GRID_CLOSED
        set_target_needs(hours, CFG)
        result, _ = optimise(hours, 25.0, CFG, 1.0, lambda switch: True)
        assert result.grid_kwh[0] == result.grid_kwh[2] == 0.0 and result.grid_kwh[1] == pytest.approx(1.0, abs=0.1)
        assert result.levels[1] <= 30.5 and result.levels[2] >= 29.9


def test_a_full_charge_that_is_due_does_not_use_a_quiet_hour() -> None:
    hours = hours_of([0.1, 0.1, 1.0, 1.0])
    cfg = replace(CFG, full_deadline=hours[3].timestamp, full_level=100.0)
    for index in (0, 1):
        hours[index].grid = GRID_CLOSED
    result, _ = optimize_with_rules(hours, 70.0, cfg, 0.0, lambda switch: True)
    assert result.grid_kwh[:2] == [0.0, 0.0] and result.full_reached == 3


# --------------------------------------------------------------------------- #
# Storm preparation goes before both
# --------------------------------------------------------------------------- #


def test_the_storm_level_uses_the_quiet_hours_first_and_a_hour_the_user_has_closed_last() -> None:
    hours = hours_of([1.0, 0.2, 0.3, 1.0])
    hours[3].floor = 80.0
    for hour in hours:
        hour.floor_ahead = 80.0
    hours[0].grid = hours[1].grid = GRID_CLOSED
    hours[2].grid, hours[2].grid_for = GRID_RELEASED, (FOR_STORM,)
    result, _ = optimize_with_rules(hours, 45.0, CFG, 0.0, lambda switch: True)
    assert result.grid_kwh[0] == result.grid_kwh[1] == 0.0 and result.grid_kwh[2] == 2.0 and result.levels[3] >= 79.9
    actions, limits, _ = enforce_storm_floor(hours, 45.0, CFG, ["discharge_allowed"] * 4, [None] * 4)
    assert [name == "grid_charging" for name in actions] == [False, False, True, True]
    # released for the storm: at most a quarter of an hour's charge over its level, and nothing above it for another reason
    hours[2].buy = -5.0
    result, _ = optimize_with_rules(hours, 78.0, CFG, 0.0, lambda switch: True)
    assert result.levels[2] <= 85.1


def test_a_day_that_ends_before_a_storm_does_not_count_on_the_closed_hours_of_the_next() -> None:
    hours = hours_of([1.0, 1.0, 1.0])
    hours[2].floor = 60.0
    assert carry_floor(hours, CFG) is None
    hours[0].grid = hours[1].grid = GRID_CLOSED
    assert carry_floor(hours, CFG) == pytest.approx(40.0)


@pytest.mark.parametrize("control", [True, False])
@pytest.mark.parametrize("choice", [False, True])
def test_storm_preparation_charges_in_a_closed_hour(control: bool, choice: bool) -> None:
    now = at("21:30", DAY)
    storm = {"entity_id": ENTITY, "state": "on", "attributes": meteoalarm(at("06:00"), at("16:00"), tz=TZ)}

    def prepare(snap):
        snap.storm_alert = storm

    options = {"storm_warning_entity_id": ENTITY}
    settings = {**QUIET_ON, "quiet_hours_charge_when_needed": False, "optimizer_control": control}
    choices = {at("22:00", DAY) + datetime.timedelta(hours=index): NO_CHARGE for index in range(8)} if choice else None
    if choice:
        settings["quiet_hours"] = False
    engine, result = run(settings, choices, now=now, level=10.0, options=options, prepare=prepare)
    night_kwh = {ts: kwh for ts, kwh in hour_kwh(engine).items() if ts.hour >= 22 or ts.hour < 6}
    if choice:
        night_kwh = {ts: kwh for ts, kwh in night_kwh.items() if ts in choices}  # (the nights after it are open)
    assert night_kwh and {item["hour"] for item in told(result)["used_quiet_hours"]} == set(night_kwh)
    assert all(item["for"] == ["storm"] for item in told(result)["used_quiet_hours"])


# --------------------------------------------------------------------------- #
# One hour the user has chosen
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("control", [True, False])
@pytest.mark.parametrize("quarters", [True, False])
def test_a_chosen_hour_charges_at_the_full_rate_whatever_it_costs(control: bool, quarters: bool) -> None:
    hour = at("19:00", DAY)  # the dearest hours of the day
    without, _ = run({"optimizer_control": control, "min_profit_per_kwh": 1.0}, quarters=quarters)
    assert hour not in hour_kwh(without)
    engine, result = run({"optimizer_control": control, "min_profit_per_kwh": 1.0}, {hour: CHARGE}, quarters=quarters)
    assert hour_kwh(engine)[hour] == pytest.approx(engine.max_kwh_charging, abs=0.05)
    assert all(session.get(CHOSEN_HOUR_RULE) for ts, session in sessions(engine).items() if ts.replace(minute=0) == hour)
    chosen = told(result)["chosen"]
    assert chosen == [{
        "start": hour.replace(tzinfo=TZ).isoformat(), "choice": CHARGE, "result": "charges",
        "kwh": pytest.approx(engine.max_kwh_charging, abs=0.05), "price_known": True,
        "text": f"**{hour:%d/%m %H:%M}: Lad** · lader {chosen[0]['kwh']:.1f} kWh fra nettet",
    }]
    assert f"👆 {chosen[0]['text']}" in engine.last_overview
    # and it is real money in the plan's bill
    summary = engine.optimizer_shadow["summary_optimal" if control else "summary_rules"]
    assert summary["with"]["battery_cost"] > 3.0 * engine.max_kwh_charging * 0.95


@pytest.mark.parametrize("control", [True, False])
@pytest.mark.parametrize("quarters", [True, False])
def test_what_a_chosen_hour_charges_is_not_bought_in_another_hour(control: bool, quarters: bool) -> None:
    """08:00 is dearer than the night, which fills the battery without the choice. The night leaves room for it, instead of filling the
    battery first so there is nothing left for the chosen hour to charge."""
    hour = at("08:00")
    settings = {"optimizer_control": control}
    # nothing is sold: else the night is still filled and sold before the chosen hour, which pays
    settings["grid_charge_to_sell"] = False
    without, _ = run(settings, level=10.0, options=OPTIONS_WITHOUT_SALE, quarters=quarters)
    engine, _ = run(settings, {hour: CHARGE}, level=10.0, options=OPTIONS_WITHOUT_SALE, quarters=quarters)

    def before(engine_) -> float:
        return sum(kwh for ts, kwh in hour_kwh(engine_).items() if ts < hour)

    assert before(without) > 5.0
    assert hour_kwh(engine)[hour] > 3.5  # of 5.0: the battery is full with it
    assert before(engine) < before(without) - 2.0
    assert sum(engine.plan[1]["battery_level_flow"][8]) == pytest.approx(100.0, abs=1.5)  # (the night charges quarters of an hour)


@pytest.mark.parametrize("control", [True, False])
def test_the_live_control_charges_in_the_chosen_hour_also_in_a_quiet_one(control: bool) -> None:
    hour = at("23:00", DAY)
    settings = {**QUIET_ON, "optimizer_control": control}
    engine, result = run(settings, {hour: CHARGE}, now=at("22:50", DAY), price_fn=lambda ts: 3.0)
    assert action(result) != "grid_charging"
    actions = []
    for clock, day in (("23:00", DAY), ("23:55", DAY), ("00:00", TOMORROW), ("00:10", TOMORROW)):
        _, result = run(settings, {hour: CHARGE}, now=at(clock, day), price_fn=lambda ts: 3.0, engine=engine)
        actions.append(action(result) == "grid_charging")
        if clock == "00:00":
            assert told(result)["chosen"] == []
    assert actions == [True, True, False, False]  # the choice ends with its hour


@pytest.mark.parametrize("control", [True, False])
def test_a_chosen_hour_with_a_full_battery_does_nothing_and_the_plan_says_why(control: bool) -> None:
    hour = at("19:00", DAY)
    engine, result = run({"optimizer_control": control}, {hour: CHARGE}, now=at("19:05", DAY), level=100.0)
    assert hour not in hour_kwh(engine) and action(result) != "grid_charging"
    assert told(result)["chosen"][0]["result"] == "battery_full"
    # it holds: used in the same hour, it would charge and discharge in turns until the hour is over
    assert action(result) == HOLD and sum(engine.plan[0]["battery_level_flow"][19]) == pytest.approx(100.0, abs=0.1)


@pytest.mark.parametrize("control", [True, False])
def test_the_temperature_stop_goes_before_a_chosen_hour(control: bool) -> None:
    hour = at("19:00", DAY)

    def prepare(snap):
        snap.entity_states["sensor.temperature"] = "60"
        snap.units["sensor.temperature"] = "°C"

    engine, result = run(
        {"optimizer_control": control}, {hour: CHARGE}, now=at("19:05", DAY), options={"battery_temperature_entity_id": "sensor.temperature"}, prepare=prepare,
    )
    assert action(result) == "battery_stopped"


def test_an_inverter_that_can_not_charge_from_the_grid_says_so() -> None:
    engine, result = run({}, {at("19:00", DAY): CHARGE}, options={"unsupported_actions": ["grid_charging"]})
    assert not sessions(engine) and told(result)["chosen"][0]["result"] == "not_supported"


@pytest.mark.parametrize("control", [True, False])
@pytest.mark.parametrize("quarters", [True, False])
def test_a_chosen_hour_without_a_price_charges_and_its_cost_is_not_known(control: bool, quarters: bool) -> None:
    hour = at("19:00", DAY)

    def prepare(snap):
        for entity in ("sensor.price", "sensor.sell"):
            rows = snap.price_data["attributes"][entity]
            rows["raw_today"] = [row for row in rows["raw_today"] if datetime.datetime.fromisoformat(row["hour"]).hour != 19]

    without, _ = run({"optimizer_control": control}, quarters=quarters, prepare=prepare)
    if any(ts.replace(minute=0) == hour for ts in without.get_grid_prices()):
        for engine_ in (without,):
            engine_.grid_price_cache.setdefault("missing_hours", {})

    def run_unpriced(choices):
        engine = BattMindEngine(build_config(SELL_OPTIONS), "test", TEXTS)
        start = realistic_snapshot(NOW, 30.0, price_fn=night, quarters=quarters)
        prepare(start)
        assert engine.run_job(start, engine.startup, {"power_values": _power_values_db()}).error is None
        real = engine.get_grid_prices
        engine.get_grid_prices = lambda *args, **kwargs: {ts: price for ts, price in real(*args, **kwargs).items() if ts.replace(minute=0) != hour}
        return run({"optimizer_control": control}, choices, quarters=quarters, prepare=prepare, engine=engine)

    engine, result = run_unpriced({hour: CHARGE})
    assert hour_kwh(engine)[hour] == pytest.approx(engine.max_kwh_charging, abs=0.05)
    session = sessions(engine)[hour]
    assert session["Cost"] is None and session["Price"] is None  # unknown, never 0
    chosen = told(result)["chosen"][0]
    assert chosen | {"kwh": 0} == {
        "start": hour.replace(tzinfo=TZ).isoformat(), "choice": CHARGE, "result": "charges", "kwh": 0, "price_known": False,
        "text": f"**{hour:%d/%m %H:%M}: Lad** · lader {chosen['kwh']:.1f} kWh fra nettet (prisen er ikke kendt)",
    }
    row = next(row for row in engine.optimizer_shadow["hours"] if row["hour"] == hour)
    assert row["buy"] is None
    # the plan's bill counts the kWh at the average price of the plan, never as free, and says so
    summary = engine.optimizer_shadow["summary_optimal" if control else "summary_rules"]
    assert summary["with"]["battery_cost"] > 1.0
    kwh = chosen["kwh"]
    assert summary["kwh_without_price"] == pytest.approx(kwh + 1.5, abs=0.05)  # and what the house buys in the hour
    assert engine.optimizer_shadow["kwh_without_price"]["optimal" if control else "rules"] == summary["kwh_without_price"]
    assert f"≈{summary['with']['battery_cost']:.2f}" in engine.last_overview and f": ≈{summary['profit']:.2f}" in engine.last_overview
    assert f"≈ foran et tal: {summary['kwh_without_price']:.1f} kWh er købt i timer uden en kendt pris" in engine.last_overview
    # the total of the charges is that of the kWh with a price, and the others are named
    known = [item for item in sessions(engine).values() if item["Cost"] is not None]
    assert known and engine.charge_hours["total_cost"] == pytest.approx(sum(item["Cost"] for item in known), abs=0.15)
    assert engine.charge_hours["kwh_without_price"] == pytest.approx(kwh, abs=0.05)
    without, _ = run_unpriced({})
    assert hour not in hour_kwh(without)
    assert "kwh_without_price" not in without.charge_hours and "≈" not in without.last_overview


@pytest.mark.parametrize("control", [True, False])
def test_a_plan_whose_only_charge_has_no_price_has_no_total(control: bool, caplog) -> None:
    hour = at("19:00", DAY)
    engine = BattMindEngine(build_config(SELL_OPTIONS), "test", TEXTS)
    assert engine.run_job(realistic_snapshot(NOW, 30.0, price_fn=lambda ts: 2.0), engine.startup, {"power_values": _power_values_db()}).error is None
    real = engine.get_grid_prices
    engine.get_grid_prices = lambda *args, **kwargs: {ts: price for ts, price in real(*args, **kwargs).items() if ts != hour}
    with caplog.at_level("INFO"):
        run({"optimizer_control": control}, {hour: CHARGE}, price_fn=lambda ts: 2.0, engine=engine)
    assert list(hour_kwh(engine)) == [hour]
    assert engine.charge_hours["total_cost"] is None and engine.charge_hours["kwh_without_price"] == engine.charge_hours["total_kwh"]
    assert f"kWh, – + {engine.charge_hours['kwh_without_price']:.2f} kWh without a price)" in caplog.text


def test_energy_without_a_price_is_left_out_of_the_price_of_the_battery() -> None:
    assert _running_battery_price(4.0, 1.0, [(4.0, 4.0, None, 0.5)]) == pytest.approx(1.0)  # neither free nor at a guess
    assert _running_battery_price(4.0, 1.0, [(4.0, 4.0, None, 0.5), (4.0, 4.0, 4.0, 0.5)]) == pytest.approx(2.0)
    assert _running_battery_price(2.0, 1.0, [(4.0, 2.0, None, 2.0)]) == pytest.approx(1.5)  # the sun of the same hour has its price
    assert _running_battery_price(0.0, 1.5, [(4.0, 4.0, None, 0.5)]) == pytest.approx(1.5)


@pytest.mark.parametrize("control", [True, False])
def test_an_hour_the_user_has_closed_is_not_charged_in_and_its_energy_is_moved(control: bool) -> None:
    without, _ = run({"optimizer_control": control})
    cheapest = min((ts for ts in hour_kwh(without) if ts.date() == TOMORROW), key=lambda ts: (night(ts), ts))
    engine, result = run({"optimizer_control": control}, {cheapest: NO_CHARGE})
    assert cheapest not in hour_kwh(engine)
    before, after = sum(hour_kwh(without).values()), sum(hour_kwh(engine).values())
    assert after > before * 0.9  # it is bought in other hours
    assert told(result)["chosen"][0]["result"] == "no_charge"


@pytest.mark.parametrize("control", [True, False])
def test_a_closed_hour_goes_before_a_target_and_the_user_is_told_once(control: bool) -> None:
    closed = {at("22:00", DAY) + datetime.timedelta(hours=index): NO_CHARGE for index in range(9)}
    settings = {**_target(95), "optimizer_control": control}  # (the switch "charge when needed" is on: it is only for quiet hours)
    engine, result = run(settings, closed, now=at("21:30", DAY), level=10.0)
    assert not [ts for ts in sessions(engine) if ts in closed]
    assert told(result)["missed_targets"] and result.conditions["level_target_closed"][0] is True


def test_enforce_level_target_leaves_the_closed_and_the_chosen_hours_alone() -> None:
    hours = hours_of([0.1, 0.2, 1.0, 1.0])
    hours[3].target = 40.0
    hours[0].grid, hours[1].grid = GRID_CLOSED, GRID_FORCED
    actions, limits, changed = enforce_level_target(hours, 0.0, CFG, ["discharge_allowed", "grid_charging", HOLD, HOLD], [None] * 4)
    assert actions[0] != "grid_charging" and actions[1] == "grid_charging" and limits[1] is None and 1 not in changed
    assert actions.count("grid_charging") >= 2


@pytest.mark.parametrize("control", [True, False])
def test_the_choice_in_the_repeated_hour_is_for_one_of_the_two(control: bool) -> None:
    first, second = utc(at("02:00", AUTUMN)), utc(at("02:00", AUTUMN), 1)
    settings = {"optimizer_control": control}

    def dear(ts):
        return 3.0

    engine, result = run(settings, {second: CHARGE}, now=at("01:50", AUTUMN), price_fn=dear)
    assert told(result)["chosen"][0]["result"] == "waiting" and at("02:00", AUTUMN) not in hour_kwh(engine)
    _, result = run(settings, {second: CHARGE}, now=at("02:10", AUTUMN), price_fn=dear, engine=engine)
    assert action(result) != "grid_charging"
    _, result = run(settings, {second: CHARGE}, now=at("02:10", AUTUMN).replace(fold=1), price_fn=dear, engine=engine)
    assert action(result) == "grid_charging"
    _, result = run(settings, {second: CHARGE}, now=at("03:00", AUTUMN), price_fn=dear, engine=engine)
    assert action(result) != "grid_charging"
    assert first != second


@pytest.mark.parametrize("control", [True, False])
def test_the_live_control_does_what_the_plan_says_in_every_hour(control: bool) -> None:
    """Every hour of a day with quiet hours, chosen hours and closed hours: the plan made in that hour charges exactly when the live
    action does, never in a closed hour, always in a chosen one with room."""
    settings = {**QUIET_ON, "optimizer_control": control}
    choices = {at("23:00", DAY): CHARGE, at("12:00"): NO_CHARGE, at("13:00"): CHARGE}
    engine, level = None, 20.0
    for index in range(20):
        now = at("20:05", DAY) + datetime.timedelta(hours=index)
        engine, result = run(settings, choices, now=now, level=level, engine=engine)
        hour = now.replace(minute=0)
        charges = action(result) == "grid_charging"
        assert charges == (hour in hour_kwh(engine)), hour
        if hour in choices and level < 95:
            assert charges == (choices[hour] == CHARGE)
        elif hour.hour >= 22 or hour.hour < 6:
            assert not charges
        level = max(sum(engine.plan[0]["battery_level_flow"][hour.hour]), 5.0)


# --------------------------------------------------------------------------- #
# Interval by interval: a battery that does what the action says
# --------------------------------------------------------------------------- #

STEP = 10  # minutes


def lived(settings: dict, choices: dict | None, level: float, price_fn, start: datetime.datetime, end: datetime.datetime, speed: float = 1.0,
          jitter: tuple = (0.0,), fresh: bool = False, options: dict | None = None, prepare=None) -> tuple[list, float, float]:
    """The battery from start to end: ([(time, action)], what the charging cost, the level at the end).

    speed: the part of the charge power the battery really takes. jitter: added to the level the plan reads, in turns.
    fresh: every plan is made by an engine that has just started (a restart before each)."""
    engine, actions, cost, now, count = None, [], 0.0, start, 0
    while now < end:
        shown = min(max(level + jitter[count % len(jitter)], 5.0), 100.0)
        engine, result = run(settings, choices, now=now, level=shown, price_fn=price_fn, engine=None if fresh else engine, options=options, prepare=prepare)
        actions.append((now, action(result)))
        size = engine.battery_size_used()[0]
        if action(result) == "grid_charging":
            kwh = engine.max_kwh_charging * speed * STEP / 60.0
            kwh = min(kwh, (100.0 - level) / 100.0 * size / engine.battery_efficiency())
            level += kwh * engine.battery_efficiency() / size * 100.0
            cost += kwh * price_fn(now.replace(minute=0))
        elif action(result) in ("discharge_allowed", "force_discharge"):
            level = max(level - 0.6 * STEP / 60.0 / size * 100.0, 5.0)
        now, count = now + datetime.timedelta(minutes=STEP), count + 1
    return actions, cost, level


THREE_KW = {"powerwall_charging_power_limit": 3000.0, "powerwall_battery_size": 10.0}


def cheap_at_three(ts: datetime.datetime) -> float:
    return {3: 0.5, 4: 2.0}.get(ts.hour, 5.0)


@pytest.mark.parametrize("control", [True, False])
@pytest.mark.parametrize(("speed", "jitter"), [(1.0, (0.0,)), (0.85, (0.0,)), (1.0, (0.0, 1.0)), (0.85, (0.0, 1.0, -1.0))])
def test_a_released_hour_is_not_given_up_for_a_dearer_one_while_it_runs(control: bool, speed: float, jitter: tuple) -> None:
    """80 % at 07:00 from 41 % takes more than the hour at 0.50. When a part of it is over, the hour at 2.00 alone could give the rest."""
    settings = {
        "quiet_hours": True, "quiet_hours_start": "22:00", "quiet_hours_end": "07:00", **_target(80), "optimizer_control": control,
        "price_hours_per_day": 1,
    }
    actions, cost, level = lived(settings, None, 41.0, cheap_at_three, at("03:00"), at("05:00"), speed, jitter, options=THREE_KW)
    in_three = [name for now, name in actions if now.hour == 3]
    assert in_three == ["grid_charging"] * 6
    assert level >= 80.0 - 1.5
    kwh = 3.9 / 0.95
    assert cost < 3.0 * speed * 0.5 + (kwh + 0.5 - 3.0 * speed) * 2.0


def test_a_restart_in_a_released_hour_goes_on_with_it() -> None:
    settings = {"quiet_hours": True, "quiet_hours_start": "22:00", "quiet_hours_end": "07:00", **_target(80)}
    actions, _, _ = lived(settings, None, 41.0, cheap_at_three, at("03:00"), at("04:00"), fresh=True, options=THREE_KW)
    assert [name for _, name in actions] == ["grid_charging"] * 6


def test_an_hour_that_was_released_stays_so_while_it_helps() -> None:
    """The dearer hour that runs is not needed any more after a level that jumps up: it is not closed (and opened again) for that."""
    settings = {"quiet_hours": True, "quiet_hours_start": "22:00", "quiet_hours_end": "07:00", **_target(80)}

    def dear_first(ts: datetime.datetime) -> float:
        return {3: 2.0, 4: 0.5}.get(ts.hour, 5.0)

    engine, _ = run(settings, now=at("03:00"), level=45.0, price_fn=dear_first, options=THREE_KW)
    assert set(engine.grid_hours_plan["released"]) == {at("03:00"), at("04:00")}
    run(settings, now=at("03:20"), level=56.0, price_fn=dear_first, engine=engine)
    assert set(engine.grid_hours_plan["released"]) == {at("03:00"), at("04:00")}
    run(settings, now=at("03:30"), level=80.5, price_fn=dear_first, engine=engine)
    assert engine.grid_hours_plan["released"] == {}
    engine, _ = run(settings, now=at("03:20"), level=56.0, price_fn=dear_first, options=THREE_KW)
    assert set(engine.grid_hours_plan["released"]) == {at("04:00")}  # after a restart the hours are found anew


@pytest.mark.parametrize("control", [True, False])
def test_a_released_hour_the_user_closes_is_closed_in_the_plan_too(control: bool) -> None:
    """The target may only have quiet hours: what it needs goes to the next one, and nothing is planned in the hour that runs."""
    settings = {"quiet_hours": True, "quiet_hours_start": "22:00", "quiet_hours_end": "07:00", **_target(80), "optimizer_control": control}
    engine, result = run(settings, now=at("03:00"), level=41.0, price_fn=cheap_at_three, options=THREE_KW)
    assert at("03:00") in engine.grid_hours_plan["released"] and action(result) == "grid_charging"
    engine, result = run(settings, {at("03:00"): NO_CHARGE}, now=at("03:20"), level=51.0, price_fn=cheap_at_three, engine=engine)
    assert action(result) != "grid_charging"
    assert at("03:00") not in engine.grid_hours_plan["released"] and at("03:00") not in hour_kwh(engine)
    assert hour_kwh(engine)[at("04:00")] > 2.5
    assert told(result)["chosen"][0]["result"] == "no_charge"


def test_a_storm_keeps_the_released_hour_that_runs() -> None:
    storm = {"entity_id": ENTITY, "state": "on", "attributes": meteoalarm(at("07:00"), at("16:00"), tz=TZ)}

    def prepare(snap):
        snap.storm_alert = storm

    settings = {"quiet_hours": True, "quiet_hours_start": "22:00", "quiet_hours_end": "07:00", "quiet_hours_charge_when_needed": False}
    actions, _, _ = lived(
        settings, None, 45.0, cheap_at_three, at("03:00"), at("04:00"), options={**THREE_KW, "storm_warning_entity_id": ENTITY}, prepare=prepare,
    )
    assert [name for _, name in actions] == ["grid_charging"] * 6


# --------------------------------------------------------------------------- #
# An expensive chosen hour is real money
# --------------------------------------------------------------------------- #


def dear_chosen(ts: datetime.datetime) -> float:
    """17:00 sells at 0.90, the chosen hour 18:00 costs 3.00, the house uses energy at 2.00 after it, and the hours before are cheap."""
    return {17: 1.8, 18: 3.0}.get(ts.hour, 2.0 if ts.hour >= 19 else 0.3)


@pytest.mark.parametrize("control", [True, False])
@pytest.mark.parametrize("level", [60.0, 85.0, 100.0])
def test_nothing_is_sold_at_a_loss_to_make_room_for_a_dear_chosen_hour(control: bool, level: float) -> None:
    settings = {"optimizer_control": control, "most_profit": True, "sell_excess_kwh_available": True, "discharge_before_solar": True}
    now = at("16:30", DAY)
    engine, result = run(settings, {at("18:00", DAY): CHARGE}, now=now, level=level, price_fn=dear_chosen)
    sold = sum(sale["kwh"] for ts, sale in engine.plan[0]["force_discharge_timestamps"].items() if ts.hour in (16, 17))
    # what is bought at 0.30 in the half hour before may be sold at 0.90, which pays; what is in the battery may not: the chosen hour
    # would buy it back at 3.00
    assert sold <= hour_kwh(engine).get(at("16:00", DAY), 0.0) * 0.95
    if level < 90:
        assert hour_kwh(engine)[at("18:00", DAY)] > 0.5


def cheapest(hours: list[OptimizerHour], start: float, cfg: OptimizerConfig, end_value: float, room: dict[int, float]) -> float:
    """The lowest total of every plan there is (all actions, quarter steps), with the highest level at the end of the hours in room."""
    states = {start: 0.0}
    for index, hour in enumerate(hours):
        after: dict[float, float] = {}
        for level, spent in states.items():
            options = [("discharge_allowed", None), (HOLD, None)]
            options += [(name, rate * part) for name, rate in (("grid_charging", cfg.max_charge), ("force_discharge", cfg.max_discharge)) for part in FRACTIONS]
            if hour.grid == GRID_FORCED:
                options = [("grid_charging", cfg.max_charge)] if level < cfg.level_max - 0.01 else [(HOLD, None)]
            for name, limit in options:
                end, cost, _, _ = step_hour(hour, level, name, cfg, limit)
                if end <= room.get(index, 100.0) + 1e-6 and spent + cost < after.get(round(end, 4), 1e9):
                    after[round(end, 4)] = spent + cost
        states = after
    return min(spent - level * cfg.battery_size / 100.0 * end_value for level, spent in states.items())


@pytest.mark.parametrize("seed", range(12))
def test_the_plan_around_a_chosen_hour_is_the_cheapest_there_is(seed: int) -> None:
    """Against every plan there is: real money, the chosen hour at its real price, and only the room it needs is kept free."""
    draw = random.Random(seed)
    cfg = OptimizerConfig(battery_size=10.0, level_min=0.0, level_max=100.0, max_charge=4.0, max_discharge=4.0, efficiency=0.95, wear=0.05)
    prices = [round(draw.uniform(0.2, 4.0), 2) for _ in range(6)]
    hours = [replace(hour, sell=round(price * draw.uniform(0.3, 1.0), 2)) for hour, price in zip(hours_of(prices), prices)]
    hours[3].grid = GRID_FORCED
    start = draw.choice([10.0, 50.0, 90.0])
    result, _ = optimize_chosen(optimize_with_rules, hours, start, cfg, 1.0, lambda switch: True)
    assert result.converged and hours[2].ceiling is not None
    assert result.levels[2] <= hours[2].ceiling + 0.5
    best = cheapest(hours, start, cfg, 1.0, {2: hours[2].ceiling + 0.5})  # (the plan's levels are read in steps of 0.5 %)
    assert result.total == pytest.approx(best, abs=0.12), (prices, result.actions)
    assert result.grid_kwh[3] > 1.5 or start == 90.0


def test_the_room_for_a_chosen_hour_goes_after_a_storm_and_a_target() -> None:
    def levels(**fields) -> OptimizerResult:
        hours = hours_of([0.2, 0.2, 0.2, 0.2, 3.0, 2.0])
        hours[4].grid = GRID_FORCED
        for name, value in fields.items():
            setattr(hours[3], name, value)
        carried = fields.get("floor")
        for hour in hours[:4]:
            hour.floor_ahead = carried
        set_target_needs(hours, CFG)
        return optimize_chosen(optimize_with_rules, hours, 10.0, CFG, 1.0, lambda switch: True)[0]

    assert levels().levels[3] <= 81.0 and levels().grid_kwh[4] == pytest.approx(2.0, abs=0.15)  # 20 % is what the hour can charge
    assert levels(floor=90.0).levels[3] == pytest.approx(90.0, abs=1.1)
    assert levels(target=90.0).levels[3] == pytest.approx(90.0, abs=1.1)


def test_a_sale_before_the_chosen_hour_that_pays_is_still_made() -> None:
    """17:00 sells at 4.10 and the chosen hour costs 1.00."""
    engine, _ = run({"most_profit": True}, {at("18:00", DAY): CHARGE}, now=at("16:30", DAY), level=90.0,
                    price_fn=lambda ts: 5.0 if ts.hour == 17 else 1.0)
    assert [ts for ts in engine.plan[0]["force_discharge_timestamps"] if ts.hour == 17]
    assert hour_kwh(engine)[at("18:00", DAY)] > 3.0


@pytest.mark.parametrize("sale", [True, False])
@pytest.mark.parametrize("hour", ["08:00", "18:00"])
def test_a_dear_chosen_hour_is_not_filled_before_it(sale: bool, hour: str) -> None:
    """The night at 0.20 may not take the room the chosen hour needs, also when its own price is the highest of the day."""
    engine, _ = run({}, {at(hour): CHARGE}, level=10.0, options=None if sale else OPTIONS_WITHOUT_SALE,
                    price_fn=lambda ts: 3.0 if ts.hour == int(hour[:2]) else night(ts) if ts.hour < 6 else 1.5)
    assert hour_kwh(engine)[at(hour)] > 4.0
    assert sum(kwh for ts, kwh in hour_kwh(engine).items() if ts < at("06:00")) > 1.0  # and the cheap night is still used


# --------------------------------------------------------------------------- #
# A calculation that fails, and what stops the chosen hour
# --------------------------------------------------------------------------- #


def failed(engine: BattMindEngine, now: datetime.datetime, settings: dict, choices: dict | None = None):
    snap = realistic_snapshot(now, 30.0, {**RULES, **settings})
    snap.grid_choices = {utc(hour): choice for hour, choice in (choices or {}).items()}
    return engine.run_job(snap, engine.calculation_failed, "no data")


def test_a_failed_calculation_stops_a_charge_that_runs_into_the_quiet_hours() -> None:
    settings = {**QUIET_ON, "optimizer_control": True}

    def cheap(ts):
        return 0.1 if ts.hour == 21 else 3.0

    engine, result = run(settings, now=at("21:50", DAY), level=10.0, price_fn=cheap)
    assert action(result) == "grid_charging"
    assert failed(engine, at("21:55", DAY), settings).states.get("powerwall_action") in (None, "grid_charging")  # an open hour: as before
    engine.error_count = 0
    assert failed(engine, at("22:00", DAY), settings).states["powerwall_action"] == "discharge_allowed"  # at the first failure
    # an hour the user has closed since, too
    engine, result = run({}, now=at("21:50", DAY), level=10.0, price_fn=cheap)
    assert failed(engine, at("21:55", DAY), {}, {at("21:00", DAY): NO_CHARGE}).states["powerwall_action"] == "discharge_allowed"


def test_a_failure_before_the_first_plan_leaves_the_storm_charge_to_the_ordinary_fail_safe() -> None:
    """After a restart no plan says what the charge that runs is for. With a storm warning set up it can be for that."""
    for options, ended in (({}, True), ({"storm_warning_entity_id": ENTITY}, False)):
        engine = BattMindEngine(build_config({**OPTIONS, **options}), "test", TEXTS)
        engine.restored_action = "grid_charging"
        assert (failed(engine, at("22:10", DAY), QUIET_ON).states.get("powerwall_action") == "discharge_allowed") is ended
        assert ended or failed(engine, at("22:15", DAY), QUIET_ON).states["powerwall_action"] == "discharge_allowed"  # the second, as always


def test_a_failed_calculation_lets_the_storm_charge_go_on() -> None:
    storm = {"entity_id": ENTITY, "state": "on", "attributes": meteoalarm(at("02:00"), at("16:00"), tz=TZ)}

    def prepare(snap):
        snap.storm_alert = storm

    settings = {**QUIET_ON, "quiet_hours_charge_when_needed": False}
    engine, result = run(settings, now=at("22:10", DAY), level=10.0, options={"storm_warning_entity_id": ENTITY}, prepare=prepare,
                         price_fn=lambda ts: 1.0 + ts.hour / 100 if ts.hour < 22 else 0.5)
    assert action(result) == "grid_charging"
    for _ in range(2):  # a calculation that fails after the plan was begun loses nothing of what the last plan released
        engine.grid_hours_setup()
        assert "powerwall_action" not in failed(engine, at("22:20", DAY), settings).states
        engine.error_count = 0


@pytest.mark.parametrize("control", [True, False])
def test_the_result_says_what_stops_the_chosen_hour(control: bool) -> None:
    hour, settings = at("19:00", DAY), {"optimizer_control": control}

    def hot(snap):
        snap.entity_states["sensor.temperature"], snap.units["sensor.temperature"] = "60", "°C"

    def cool(snap):
        snap.entity_states["sensor.temperature"], snap.units["sensor.temperature"] = "20", "°C"

    def no_room(snap):
        cool(snap)
        snap.fuse_stops = True

    options = {"battery_temperature_entity_id": "sensor.temperature"}
    engine, result = run(settings, {hour: CHARGE}, now=at("19:05", DAY), options=options, prepare=cool)
    assert told(result)["chosen"][0]["result"] == "charges"
    for prepare, code in ((no_room, "main_fuse"), (hot, "temperature"), (cool, "charges")):  # the same level: only this has changed
        _, result = run(settings, {hour: CHARGE}, now=at("19:06", DAY), prepare=prepare, engine=engine)
        assert told(result)["chosen"][0]["result"] == code
        assert f"👆 {told(result)['chosen'][0]['text']}" in engine.last_overview
    # an hour that is not going on is not judged
    _, result = run(settings, {hour + datetime.timedelta(hours=1): CHARGE}, now=at("19:06", DAY), prepare=hot, engine=engine)
    assert told(result)["chosen"][0]["result"] == "charges"
