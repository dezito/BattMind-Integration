"""Battery level target in the optimiser (OptimizerHour.target): the level is there in time, the cheapest way, and nothing changes
without a target."""
from __future__ import annotations

import datetime
import random
from dataclasses import replace
from importlib import import_module

import pytest

from custom_components.battmind.engine import optimizer as optimizer_module
from custom_components.battmind.engine.optimizer import level_target as optimizer_level_target, solver as optimizer_solver
from custom_components.battmind.engine.optimizer import (
    LEVEL_TARGET_RULE,
    OptimizerConfig,
    OptimizerHour,
    breakdown,
    charge_before_target,
    enforce_level_target,
    enforce_storm_floor,
    optimize,
    optimize_per_day,
    optimize_with_rules,
    set_target_needs,
    simulate,
    step_hour,
    target_levels,
    target_needs,
    target_shortfall,
)
from custom_components.battmind.engine.storm import STORM_RULE

DAY = datetime.date(2026, 10, 22)
CFG = OptimizerConfig(
    battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.95, wear=0.1, step=0.5
)
ALL_CHARGE_RULES = {"cheapest_hour_fill_planner", "most_expensive_planner", "needed_before_max_level_planner", "negative_price_planner"}


def _hours(prices, consumption=0.5, solar=None, start: int = 0, sell=None) -> list[OptimizerHour]:
    first = datetime.datetime.combine(DAY, datetime.time(start))
    hours = []
    for index, price in enumerate(prices):
        sun = (solar or {}).get(index, 0.0)
        hours.append(OptimizerHour(
            first + datetime.timedelta(hours=index), price, (sell or {}).get(index, 0.1), 0.0 if sun > 0.0 else consumption, sun,
        ))
    return hours


def _target(hours, index: int, level: float, share: float = 1.0, cfg: OptimizerConfig = CFG):
    hours[index].target, hours[index].target_share = level, share
    set_target_needs(hours, cfg)
    return hours


def _limits(result):
    return [
        grid if action == "grid_charging" else sold if action == "force_discharge" else None
        for action, grid, sold in zip(result.actions, result.grid_kwh, result.sold_kwh)
    ]


def _at(hours, start, result, cfg=CFG) -> dict[int, float]:
    return target_levels(hours, start, cfg, result.actions, _limits(result))


def _charged(result) -> set[int]:
    return {index for index, kwh in enumerate(result.grid_kwh) if kwh > 0.01}


def _on(_switch) -> bool:
    return True


def test_the_level_is_there_in_time_and_bought_in_the_cheapest_hour() -> None:
    prices = [1.0, 0.9, 0.5, 0.9, 1.0, 1.1, 1.2, 1.3]
    hours = _target(_hours(prices), 6, 60.0)
    plain = optimize(_hours(prices), 20.0, CFG, 0.0)
    assert plain.levels[6] < 50.0  # without the target the battery is not that high
    result = optimize(hours, 20.0, CFG, 0.0)
    assert _at(hours, 20.0, result)[6] == pytest.approx(60.0, abs=0.3)
    assert _at(hours, 20.0, result)[6] >= 60.0 - 0.05
    # 40 % and the loss is 4.21 kWh: one hour of 5 kW holds it, and the hour of 0.5 is the cheapest
    assert _charged(result) == {2}


def test_the_plan_buys_what_the_target_needs_and_no_more() -> None:
    """The rate is planned in quarters of an hour (1.25 kWh = 12 %): without the exact charge the target would buy up to that too much."""
    hours = _target(_hours([1.0, 0.5, 1.0, 1.0], consumption=0.0), 3, 33.3)
    result = optimize(hours, 20.0, CFG, 0.0)
    assert sum(result.grid_kwh) == pytest.approx(13.3 / 9.5, abs=0.011)
    assert _at(hours, 20.0, result)[3] == pytest.approx(33.3, abs=0.1)


@pytest.mark.parametrize("minute", [5, 15, 40, 50, 55])
def test_a_time_inside_an_hour_counts_only_the_minutes_before_it(minute: int) -> None:
    """The hour of the time is the cheapest one, but the battery can only charge in the minutes before the time."""
    hours = _target(_hours([1.0, 0.9, 0.9, 0.2], consumption=0.0), 3, 90.0, share=minute / 60.0)
    result = optimize(hours, 20.0, CFG, 0.0)
    assert _at(hours, 20.0, result)[3] >= 90.0 - 0.05
    before = result.levels[2]
    # what the minutes before the time can give, no more
    assert 90.0 - before <= 5.0 * minute / 60.0 * 9.5 + 0.1
    # a target read as the end of the hour would leave the level to the rest of the hour
    assert before >= 90.0 - 47.5 * minute / 60.0 - 0.1


def test_the_house_uses_only_its_part_before_the_time() -> None:
    """The hour uses the battery: at 06:15 a quarter of its use is gone, not all of it."""
    hours = _target(_hours([1.0, 2.0], consumption=2.0), 1, 30.0, share=0.25)
    result = simulate(hours, 40.0, CFG, ["force_solar_only_charging", "discharge_allowed"], 0.0)
    at = target_levels(hours, 40.0, CFG, result.actions, [None, None])[1]
    assert at == pytest.approx(40.0 - 0.5 / 0.95 * 10.0)
    assert result.levels[1] == pytest.approx(40.0 - 2.0 / 0.95 * 10.0, abs=0.1)


def test_enough_sun_buys_nothing() -> None:
    prices = [1.0, 0.5, 1.0, 1.0, 1.0, 1.0]
    solar = {2: 3.0, 3: 3.0, 4: 3.0}
    hours = _target(_hours(prices, solar=solar), 5, 80.0)
    result = optimize(hours, 20.0, CFG, 0.0)
    assert _at(hours, 20.0, result)[5] >= 80.0 - 0.05
    assert not _charged(result)


def test_the_sun_is_not_sold_when_the_target_needs_it() -> None:
    """The sun sells well and the energy left at the end is worth nothing: without the target it is sold, with it it is stored."""
    solar = {1: 3.0, 2: 3.0}
    sell = dict.fromkeys(range(4), 0.8)
    plain = optimize(_hours([1.0] * 4, consumption=0.0, solar=solar, sell=sell), 20.0, CFG, 0.0)
    assert plain.levels[3] < 40.0
    hours = _target(_hours([1.0] * 4, consumption=0.0, solar=solar, sell=sell), 3, 70.0)
    result = optimize(hours, 14.0, CFG, 0.0)
    assert _at(hours, 14.0, result)[3] >= 70.0 - 0.05
    assert not _charged(result)  # selling the sun for 0.8 and buying for 1.0 would cost more


def test_the_battery_is_used_and_sold_before_the_target_when_that_pays() -> None:
    """A dear hour before a cheap one before the time: sold at 5, bought back at 0.2."""
    hours = _target(_hours([1.0, 5.0, 0.2, 0.2, 1.0], sell={1: 4.5}), 4, 70.0)
    result = optimize(hours, 90.0, CFG, 0.0)
    assert result.actions[1] == "force_discharge" and result.sold_kwh[1] > 1.0
    assert _at(hours, 90.0, result)[4] >= 70.0 - 0.05
    assert _charged(result) <= {2, 3} and _charged(result)


def test_nothing_is_sold_that_cannot_be_charged_again_in_time() -> None:
    hours = _target(_hours([1.0, 5.0, 0.2], sell={1: 4.5}, consumption=0.0), 2, 95.0)
    result = optimize(hours, 95.0, CFG, 0.0)
    assert _at(hours, 95.0, result)[2] >= 95.0 - 0.05
    assert result.levels[1] >= 95.0 - 47.5 - 0.1


def test_after_the_time_the_battery_is_used_freely() -> None:
    hours = _target(_hours([0.5, 0.5, 1.0, 3.0, 3.0, 3.0], consumption=2.0), 2, 80.0)
    result = optimize(hours, 30.0, CFG, 0.0)
    assert _at(hours, 30.0, result)[2] >= 80.0 - 0.05
    assert result.actions[3:] == ["discharge_allowed"] * 3 and result.levels[-1] < 30.0


def test_a_target_every_day_of_the_plan() -> None:
    prices = [0.8 if hour % 24 in (2, 3) else 1.0 if hour % 24 < 17 else 2.5 for hour in range(72)]
    hours = _hours(prices)
    for day in range(3):
        hours[day * 24 + 6].target, hours[day * 24 + 6].target_share = 75.0, 5 / 6
    set_target_needs(hours, CFG)
    result = optimize(hours, 20.0, CFG, 0.0)
    levels = _at(hours, 20.0, result)
    assert sorted(levels) == [6, 30, 54]
    assert all(level >= 75.0 - 0.05 for level in levels.values())
    assert _charged(result) <= {hour for hour in range(72) if hour % 24 in (2, 3)}
    assert min(result.levels[7:24]) < 60.0  # used in between


def test_a_level_that_cannot_be_reached_gives_the_highest_level_there_can_be() -> None:
    """An hour and a half at 5 kW with a loss of 5 % is 71 %: every minute before the time charges, also at a price of 9."""
    hours = _target(_hours([1.0, 9.0], consumption=0.0), 1, 100.0, share=0.5)
    result = optimize(hours, 10.0, CFG, 0.0)
    assert _at(hours, 10.0, result)[1] == pytest.approx(10.0 + 1.5 * 47.5, abs=0.1) and _at(hours, 10.0, result)[1] < 82.0
    assert result.grid_kwh[0] == 5.0
    # nothing after the time: the energy is worth nothing at the end, so the second half of the hour at 9 is not charged
    assert result.grid_kwh[1] == pytest.approx(2.5, abs=0.01)


def test_a_charge_the_sun_would_make_needless_after_the_time_is_still_planned() -> None:
    """The sun of the hour fills the battery by its end, but at the time of the target only a third of it has come: the charge the
    target needs before it must be in the plan (counted over the whole hour it was 0 kWh)."""
    hours = _target(_hours([1.0], solar={0: 3.2}), 0, 83.0, share=1 / 3)
    result = optimize(hours, 70.0, CFG, 0.0)
    assert result.grid_kwh[0] == pytest.approx((13.0 - 3.2 / 3 * 9.5) / 9.5, abs=0.02)
    assert _at(hours, 70.0, result)[0] >= 83.0 - 0.05


def test_the_hours_after_the_last_target_are_planned_as_without_one() -> None:
    """From the level the target leaves, the rest of the plan is exactly the one optimize() makes: a target changes nothing else."""
    for seed in range(6):
        rng = random.Random(500 + seed)
        hours = _random_hours(rng, 24)
        _target(hours, 5, 70.0, share=rng.choice([1.0, 1 / 3]))
        hours[5].solar = 0.0  # (the exact level at the end of the hour is needed below)
        result = optimize(hours, 30.0, CFG, 0.4)
        level = 30.0
        for hour, action, limit in zip(hours[:6], result.actions, _limits(result)):
            level = step_hour(hour, level, action, CFG, limit)[0]
        alone = optimize([replace(hour) for hour in hours[6:]], level, CFG, 0.4)
        assert result.actions[6:] == alone.actions and result.grid_kwh[6:] == alone.grid_kwh and result.sold_kwh[6:] == alone.sold_kwh


def test_a_sale_is_dropped_before_the_house_use_of_the_hour_is_held() -> None:
    """The rules sell 1 kWh for 1.1 in an hour the house uses 2 kWh in, when the house's own kWh cost 3.0 there and 1.2 in the hour
    after it. The target needs the kWh of the sale and no more: the sale goes, the battery still supplies the house. Held, the house
    would buy its 2 kWh for 3.0 each."""
    hours = _target(_hours([3.0, 1.2], consumption=2.0, sell={0: 1.1}), 1, 45.0)
    hours[1].consumption = 0.0
    start = 45.0 + 2.0 / 0.95 * 10.0 + 0.5
    actions, limits, changed = enforce_level_target(hours, start, CFG, ["force_discharge", "force_solar_only_charging"], [1.0, None])
    assert actions == ["discharge_allowed", "force_solar_only_charging"] and changed == {0: ("force_discharge", "discharge_allowed")}
    assert target_levels(hours, start, CFG, actions, limits)[1] >= 45.0
    # 10 % more: the kWh that is missing then is bought for 1.2, not held back for 3.0
    hours[1].target = 55.0
    actions, limits, _ = enforce_level_target(hours, start, CFG, ["force_discharge", "force_solar_only_charging"], [1.0, None])
    assert actions == ["discharge_allowed", "grid_charging"] and target_levels(hours, start, CFG, actions, limits)[1] >= 54.95
    # and when the house's kWh are the cheap ones, the hour is held in a later round
    hours[0].buy = 0.5
    actions, limits, changed = enforce_level_target(hours, start, CFG, ["force_discharge", "force_solar_only_charging"], [1.0, None])
    assert actions[0] == "force_solar_only_charging" and changed[0] == ("force_discharge", "force_solar_only_charging")


def test_only_the_charge_the_target_needs_before_the_time_is_put_before_it() -> None:
    hours = _target(_hours([1.0, 1.0], consumption=0.0), 1, 80.0, share=1 / 3)
    actions, limits = ["force_solar_only_charging", "grid_charging"], [None, 5.0]
    assert charge_before_target(hours, 75.0, CFG, actions, limits) == {1: pytest.approx(5.0 / 9.5, abs=0.011)}
    assert charge_before_target(hours, 40.0, CFG, actions, limits) == {1: pytest.approx(5.0 / 3)}  # all of the time there is
    assert charge_before_target(hours, 80.0, CFG, actions, limits) == {}  # it is there already
    hours[1].target_share = 1.0
    assert charge_before_target(hours, 40.0, CFG, actions, limits) == {}  # the time is the end of the hour: every period is before it


def test_a_charge_is_not_put_before_the_time_when_the_sun_gives_the_level() -> None:
    """20 kWh battery, 79 % at 12:00, 80 % wanted at 12:20, 1.2 kWh of sun in the hour: 0.4 kWh by 12:20 are 80.9 %."""
    cfg = replace(CFG, battery_size=20.0)
    hours = _target(_hours([1.0], solar={0: 1.2}, start=12), 0, 80.0, share=1 / 3, cfg=cfg)
    assert charge_before_target(hours, 79.0, cfg, ["grid_charging"], [2.0]) == {}
    # 78 %: the sun gives 1.9 % of the 2 %, the grid the rest; 60 %: all of the time there is
    assert charge_before_target(hours, 78.0, cfg, ["grid_charging"], [2.0]) == {0: pytest.approx(0.1, abs=0.011)}
    assert charge_before_target(hours, 60.0, cfg, ["grid_charging"], [5.0]) == {0: pytest.approx(5.0 / 3)}
    # the sun alone takes all the battery can take, and it is not enough: a charge from the grid adds nothing before the time
    hours = _target(_hours([1.0], solar={0: 6.0}, start=12), 0, 80.0, share=1 / 3, cfg=cfg)
    assert charge_before_target(hours, 60.0, cfg, ["grid_charging"], [2.0]) == {}


def test_the_standby_use_until_the_time_is_charged_before_it() -> None:
    """The level is there at the start of the hour, but the standby use takes 1 % of it before the time."""
    cfg = replace(CFG, standby_drain=0.2)
    hours = _target(_hours([1.0], consumption=0.0), 0, 80.0, share=0.5, cfg=cfg)
    assert charge_before_target(hours, 80.0, cfg, ["grid_charging"], [2.0]) == {0: pytest.approx(0.1)}
    assert charge_before_target(hours, 82.0, cfg, ["grid_charging"], [2.0]) == {}


def test_the_rules_never_see_a_charge_the_sun_would_make_needless_as_free() -> None:
    """70 %, 83 % wanted after a third of the second hour, whose 3.2 kWh of sun fill the battery by its end. A charge in that hour
    takes the place of the sun after the time: it is bought at 3.00, not free. The hour before costs 0.50."""
    hours = _target(_hours([0.5, 3.0], consumption=0.0, solar={1: 3.2}), 1, 83.0, share=1 / 3)
    hold = "force_solar_only_charging"
    actions, limits, changed = enforce_level_target(hours, 70.0, CFG, [hold, hold], [None, None])
    assert set(changed) == {0} and actions == ["grid_charging", hold]
    assert limits[0] == pytest.approx((13.0 - 3.2 / 3 * 9.5) / 9.5, abs=0.02)
    assert target_levels(hours, 70.0, CFG, actions, limits)[1] >= 83.0 - 0.05
    # and the other way round: the hour of the target is the cheap one
    hours[0].buy, hours[1].buy = 3.0, 0.5
    assert set(enforce_level_target(hours, 70.0, CFG, [hold, hold], [None, None])[2]) == {1}


def test_the_bill_of_the_overview_counts_the_charge_the_plan_buys() -> None:
    """breakdown() (the table of the overview) and simulate() (the totals) are the same money and the same kWh."""
    hours = _target(_hours([1.0], solar={0: 3.2}), 0, 83.0, share=1 / 3)
    plans = [(hours, 70.0, optimize(hours, 70.0, CFG, 0.0), 0.0)]
    assert plans[0][2].grid_kwh[0] > 0.25
    for seed in range(12):
        rng = random.Random(700 + seed)
        hours = _random_hours(rng, 12)
        hours[7].solar, hours[7].consumption = round(rng.uniform(2.0, 6.0), 2), 0.0
        start = rng.uniform(40.0, 90.0)
        _target(hours, 7, 90.0, share=rng.choice([0.25, 1 / 3, 5 / 6]))
        plans.append((hours, start, optimize(hours, start, CFG, 0.4), 0.4))
    for hours, start, result, end_value in plans:
        simulated = simulate(hours, start, CFG, result.actions, end_value, _limits(result))
        bill = breakdown(hours, start, CFG, result.actions, end_value, _limits(result))
        assert bill["with"]["bill"] == pytest.approx(simulated.total, abs=0.02)
        assert bill["charged_grid_kwh"] == pytest.approx(sum(simulated.grid_kwh), abs=0.06)
        assert bill["with"]["solar_kwh"] + bill["charged_solar_kwh"] == pytest.approx(sum(hour.solar for hour in hours), abs=0.02)


def test_a_battery_that_cannot_charge_from_the_grid_keeps_and_stores_what_it_can() -> None:
    cfg = replace(CFG, unsupported=frozenset({"grid_charging"}))
    solar = {2: 2.0}
    plain = optimize(_hours([1.0, 3.0, 1.0, 1.0, 5.0], solar=solar), 50.0, cfg, 0.0)
    assert plain.levels[3] < 60.0
    hours = _target(_hours([1.0, 3.0, 1.0, 1.0, 5.0], solar=solar), 3, 90.0, cfg=cfg)
    result = optimize(hours, 50.0, cfg, 0.0)
    assert not _charged(result)
    assert _at(hours, 50.0, result, cfg)[3] == pytest.approx(50.0 + 2.0 * 0.95 * 10.0, abs=0.1)  # 69 %: kept and all of the sun


def test_a_full_charge_and_a_target_on_the_same_day_keep_their_own_time() -> None:
    """The target at 07:00 is 60 %, the full charge may wait until the cheap afternoon: they are not made one earlier target."""
    prices = [1.0] * 24
    for hour in (3, 13, 14, 15):
        prices[hour] = 0.4
    cfg = replace(CFG, full_deadline=datetime.datetime.combine(DAY, datetime.time(23)), full_level=99.0)
    hours = _target(_hours(prices, consumption=0.3), 6, 60.0, cfg=cfg)
    result = optimize(hours, 20.0, cfg, 0.0)
    assert _at(hours, 20.0, result, cfg)[6] >= 60.0 - 0.05
    assert max(result.levels[:7]) < 80.0
    assert result.full_reached is not None and result.full_reached in (13, 14, 15) and result.full_dropped is None


def test_a_full_charge_that_is_dropped_leaves_the_target() -> None:
    cfg = replace(CFG, full_deadline=datetime.datetime.combine(DAY, datetime.time(0)), full_level=99.0)
    hours = _target(_hours([1.0, 0.5, 1.0, 1.0], consumption=0.0), 3, 50.0, cfg=cfg)
    result = optimize(hours, 20.0, cfg, 0.0)
    assert result.full_dropped == "unreachable"
    assert _at(hours, 20.0, result, cfg)[3] >= 50.0 - 0.05


def test_a_storm_level_and_a_target_are_both_kept() -> None:
    hours = _hours([1.0, 0.5, 0.5, 1.0, 1.0, 1.0, 1.0, 1.0], consumption=0.2)
    hours[2].floor = 90.0
    ahead = None
    for hour in reversed(hours):
        ahead = hour.floor if hour.floor is not None else ahead
        hour.floor_ahead = ahead
    _target(hours, 6, 60.0)
    result, explanations = optimize_with_rules(hours, 20.0, CFG, 0.0, _on)
    assert result.converged
    assert result.levels[2] >= 90.0 - 0.1 and _at(hours, 20.0, result)[6] >= 60.0 - 0.05
    assert {explanations[index]["rule"] for index in _charged(result)} == {STORM_RULE}


@pytest.mark.parametrize("taper", [(), ((80, 2.0), (90, 1.0))])
@pytest.mark.parametrize("curve", [(), ((500.0, 0.8), (2500.0, 0.92), (5000.0, 0.95))])
def test_a_slow_top_and_a_power_dependent_efficiency_are_counted(taper, curve) -> None:
    cfg = replace(CFG, charge_taper=taper, charge_efficiency_curve=curve)
    hours = _target(_hours([1.0, 0.5, 0.6, 0.7, 0.8, 0.9], consumption=0.2), 5, 95.0, share=0.75, cfg=cfg)
    result = optimize(hours, 20.0, cfg, 0.0)
    assert _at(hours, 20.0, result, cfg)[5] >= 95.0 - 0.1


def test_the_standby_use_until_the_time_is_bought_with_the_charge() -> None:
    cfg = replace(CFG, standby_drain=0.05)
    hours = _target(_hours([0.3] + [1.0] * 7, consumption=0.0), 7, 60.0, cfg=cfg)
    result = optimize(hours, 20.0, cfg, 0.0)
    assert _at(hours, 20.0, result, cfg)[7] >= 60.0 - 0.1
    assert _charged(result) == {0}


def test_energy_older_than_the_max_age_is_held_only_as_far_as_the_target_needs_it() -> None:
    cfg = replace(CFG, max_age_hours=24.0)  # nothing was charged lately: all of it is old
    hours = _target(_hours([1.0, 1.0, 1.0], consumption=1.0), 2, 95.0, cfg=cfg)
    result, _ = optimize_with_rules(hours, 95.0, cfg, 0.0, _on)
    assert result.converged and _at(hours, 95.0, result, cfg)[2] >= 95.0 - 0.1


def test_the_needs_say_what_every_hour_has_to_end_with() -> None:
    hours = _hours([1.0] * 5, consumption=0.0)
    hours[4].target, hours[4].target_share = 100.0, 0.5
    needs = target_needs(hours, CFG)
    assert needs[4] is None and needs[3] == pytest.approx(100.0 - 23.75) and needs[2] == pytest.approx(100.0 - 71.25)
    assert needs[1] is None  # from the minimum there is time enough
    set_target_needs(hours, CFG)
    assert hours[4].target_need == 100.0 and hours[1].target_need is None
    # without grid charging nothing but the sun lifts it
    assert target_needs(hours, replace(CFG, unsupported=frozenset({"grid_charging"})))[0] == 100.0


# --------------------------------------------------------------------------- #
# The rule switches
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("per_day", [False, True])
def test_the_rule_switches_never_forbid_the_charge_of_the_target(per_day: bool) -> None:
    hours = _target(_hours([1.0, 0.5, 0.6, 1.0, 1.0, 1.0, 3.0, 3.0, 3.0], consumption=0.2), 5, 80.0)
    run = optimize_per_day if per_day else optimize_with_rules
    result, explanations = run(hours, 20.0, CFG, 0.0, lambda switch: switch not in ALL_CHARGE_RULES)
    assert result.converged and _at(hours, 20.0, result)[5] >= 80.0 - 0.05
    assert _charged(result) == {1, 2}
    assert {explanations[index]["rule"] for index in _charged(result)} == {LEVEL_TARGET_RULE}
    assert explanations[1]["target"] == 5


def test_a_charge_beyond_the_target_belongs_to_its_own_rule() -> None:
    """The night is cheap and the evening dear, so the plan charges more than the target. Every charge alone could be left out:
    with the rules off they must not all be forbidden, only what goes beyond the target."""
    prices = [0.5, 0.52, 0.54, 1.0, 5.0, 5.0, 5.0, 5.0]
    hours = _target(_hours(prices, consumption=2.0), 3, 50.0)
    result, explanations = optimize_with_rules(hours, 10.0, CFG, 0.0, _on)
    rules = [explanations[index]["rule"] for index in sorted(_charged(result))]
    assert LEVEL_TARGET_RULE in rules and len(set(rules)) == 2 and result.levels[3] > 80.0
    hours = _target(_hours(prices, consumption=2.0), 3, 50.0)
    off, _ = optimize_with_rules(hours, 10.0, CFG, 0.0, lambda switch: switch not in ALL_CHARGE_RULES | {"grid_charge_to_sell"})
    assert off.converged
    assert _at(hours, 10.0, off)[3] == pytest.approx(50.0, abs=0.3)
    assert _charged(off) == {0}  # the cheapest hour


@pytest.mark.parametrize("share", [1.0, 1 / 3])
def test_only_buy_to_sell_on_never_charges_for_the_house_beyond_the_target(share: float) -> None:
    """The night is cheap and the evening dear for the house, nothing can be sold with a gain: with Buy to sell as the only grid
    charge rule on, the hour of the target charges what the target needs, not the full rate for the house."""
    prices = [2.0, 2.0, 2.0, 0.5, 5.0, 5.0, 5.0]

    def run(on: set):
        hours = _target(_hours(prices, consumption=2.0), 3, 40.0, share=share)
        hours[3].consumption = 0.0
        charging = ALL_CHARGE_RULES | {"cheapest_hour_fill_up", "grid_charge_to_sell"}
        result, explanations = optimize_with_rules(hours, 30.0, CFG, 0.0, lambda switch: switch in on or switch not in charging)
        assert result.converged
        return hours, result, explanations

    hours, result, explanations = run({"grid_charge_to_sell"})
    assert _at(hours, 30.0, result)[3] >= 40.0 - 0.05  # the target itself is kept
    assert sum(result.grid_kwh) <= (40.0 - 10.0) / 9.5 + 0.02
    assert {explanations[index]["rule"] for index in _charged(result)} == {LEVEL_TARGET_RULE}
    _, more, _ = run(ALL_CHARGE_RULES)
    assert sum(more.grid_kwh) > sum(result.grid_kwh) + 1.0  # a rule that may charge for the house does


def test_an_hour_held_for_the_target_says_so() -> None:
    # nothing is cheaper later, so without the target the battery would be used
    hours = _target(_hours([1.0, 1.0, 1.0, 1.0], consumption=1.0), 2, 60.0)
    result, explanations = optimize_with_rules(hours, 60.0, CFG, 0.0, _on)
    assert result.actions[:3] == ["force_solar_only_charging"] * 3 and result.actions[3] == "discharge_allowed"
    assert [explanation["rule"] for explanation in explanations[:3]] == [LEVEL_TARGET_RULE] * 3


def test_each_day_on_its_own_still_reaches_a_target_just_after_midnight() -> None:
    """use_midnight_battery_level: 90 % at 01:00 can't be charged in the one hour of its own day."""
    prices = [1.0] * 24 + [1.0] * 24
    hours = _target(_hours(prices, consumption=0.2), 24, 90.0)
    result, _ = optimize_per_day(hours, 20.0, CFG, 0.0, _on)
    assert result.converged and _at(hours, 20.0, result)[24] >= 90.0 - 0.1
    assert all(hour.target_end is None for hour in hours)


# --------------------------------------------------------------------------- #
# Without a target, and against every possible plan
# --------------------------------------------------------------------------- #


def _random_hours(rng: random.Random, count: int) -> list[OptimizerHour]:
    solar = {index: round(rng.uniform(0.2, 4.0), 2) for index in range(count) if rng.random() < 0.25}
    prices = [round(rng.uniform(-0.2, 3.0), 2) for _ in range(count)]
    sell = {index: round(price * rng.uniform(0.3, 0.9), 2) for index, price in enumerate(prices)}
    return _hours(prices, consumption=round(rng.uniform(0.0, 1.5), 2), solar=solar, sell=sell)


@pytest.mark.parametrize("seed", range(6))
def test_without_a_target_the_target_code_is_never_used(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(seed)
    hours = _random_hours(rng, 30)
    expected = optimize_with_rules([replace(hour) for hour in hours], 40.0, CFG, 0.5, _on)

    def never(*_args, **_kwargs):
        raise AssertionError("only with a target")

    optimizer_explain = import_module(f"{optimizer_module.__name__}.explain")  # the package's own explain is the function
    for module, name in (
        (optimizer_solver, "_optimize_targets"),
        (optimizer_level_target, "target_shortfall"), (optimizer_solver, "target_shortfall"), (optimizer_explain, "target_shortfall"),
        (optimizer_level_target, "level_at_target"),
        (optimizer_level_target, "_charge_to"), (optimizer_solver, "_charge_to"),
    ):
        monkeypatch.setattr(module, name, never)
    assert optimize_with_rules([replace(hour) for hour in hours], 40.0, CFG, 0.5, _on) == expected


ACTION_LETTERS = {
    "grid_charging": "G", "force_discharge": "S", "discharge_allowed": "D", "force_solar_only_charging": "H", "blocked_solar_charge": "B",
}


def _locked_hours(storm: bool = False) -> list[OptimizerHour]:
    prices = [1.2, 0.9, 0.4, 0.3, 0.5, 1.0, 2.4, 2.9, 2.1, 1.4, 1.1, 0.8, 0.7, 0.7, 0.9, 1.3, 1.9, 3.1, 3.4, 2.8, 2.0, 1.6, 1.3, 1.1]
    sell = {index: round(price * 0.8 - 0.1, 2) for index, price in enumerate(prices)}
    hours = _hours(prices, consumption=0.8, solar={10: 1.0, 11: 2.5, 12: 3.0, 13: 1.5}, sell=sell)
    for index in range(17 if storm else 0):
        hours[index].floor, hours[index].floor_ahead = 80.0 if index >= 14 else None, 80.0
    return hours


# (actions, kWh bought, kWh sold, level after hour 6, 16 and 23, total, the hour the full charge is reached)
@pytest.mark.parametrize(("storm", "changes", "plan", "expected"), [
    (False, {}, optimize_with_rules, ("SDGGHHSSDDDDGGHHHSSDDDDD", 10.94, 14.2, 65.3, 100.0, 10.0, -11.96, None)),
    (False, {"full_deadline": datetime.datetime.combine(DAY, datetime.time(16)), "full_level": 99.0}, optimize_with_rules,
     ("SDGGHHSSDDDDGGHHHSSDDDDD", 10.94, 14.2, 65.3, 100.0, 10.0, -11.96, 3)),
    (True, {"standby_drain": 0.05}, optimize_with_rules, ("SDGGGHSSSDDDGGHHHSSSDDDD", 11.05, 13.07, 77.4, 98.5, 10.0, -10.39, None)),
    (False, {"max_age_hours": 6.0, "charge_taper": ((80, 2.0), (90, 1.0))}, optimize_per_day,
     ("SDGGGGSSDDDDGDGHDSSDDDDD", 11.11, 13.4, 65.3, 91.6, 10.0, -11.33, None)),
])
def test_a_plan_without_a_target_is_the_one_from_before_there_were_targets(storm, changes, plan, expected) -> None:
    """The numbers are those of the optimiser before the battery level target was made, not of the code that is tested. A change of the
    planner that means to change them takes the new ones over; the target may not. (Whole plans: test_reference_scenarios.py.)"""
    result, _ = plan(_locked_hours(storm), 40.0, replace(CFG, **changes), 0.6, _on)
    assert (
        "".join(ACTION_LETTERS[action] for action in result.actions), round(sum(result.grid_kwh), 2), round(sum(result.sold_kwh), 2),
        result.levels[6], result.levels[16], result.levels[-1], round(result.total, 2), result.full_reached,
    ) == expected


def test_the_storm_rule_without_a_target_is_the_one_from_before_there_were_targets() -> None:
    actions = ["discharge_allowed"] * 17 + ["force_discharge"] * 3 + ["discharge_allowed"] * 4
    fixed, limits, changed = enforce_storm_floor(_locked_hours(True), 40.0, CFG, actions, [None] * 24)
    assert "".join(ACTION_LETTERS[action] for action in fixed) == "DDGGDDDDDDDDDDHDDSSSDDDD"
    assert {index: limit for index, limit in enumerate(limits) if limit is not None} == {2: 1.25} and sorted(changed) == [2, 3, 14]


def _cheapest_of_all(hours, start: float, cfg: OptimizerConfig, end_value: float) -> tuple[float, float]:
    """(% under the target, cost) of the best plan of every combination of actions (the same action rules as the optimiser)."""
    options = [(action, None) for action in ("discharge_allowed", "force_solar_only_charging", "blocked_solar_charge")]
    options += [("grid_charging", cfg.max_charge * part) for part in (0.25, 0.5, 0.75, 1.0)]
    options += [("force_discharge", cfg.max_discharge * part) for part in (0.25, 0.5, 0.75, 1.0)]
    later = optimizer_module._later(hours, cfg)
    target = next(index for index, hour in enumerate(hours) if hour.target is not None)
    part = optimizer_module._before_target(hours[target])

    def walk(index: int, level: float) -> tuple[float, float]:
        if index == len(hours):
            return 0.0, -(level - cfg.level_min) * cfg.battery_size / 100.0 * end_value
        hour = hours[index]
        choices = list(options)
        if index <= target:
            exact = optimizer_level_target._charge_to(part if index == target else hour, level, hours[target].target, cfg, cfg.max_charge)
            if exact is not None:
                choices.append(("grid_charging", exact))
        best = None
        for action, limit in choices:
            new_level, cost, delivered, _ = step_hour(hour, level, action, cfg, limit)
            if not optimizer_module._allowed(hour, level, action, cfg, delivered, later[index]):
                continue
            short, rest = walk(index + 1, new_level)
            short += target_shortfall(hour, level, action, cfg, limit, new_level)
            candidate = (round(short, 3), cost + rest)
            if best is None or candidate < best:
                best = candidate
        return best

    return walk(0, start)


@pytest.mark.parametrize("seed", range(14))
def test_the_plan_is_as_cheap_as_the_best_of_all_plans(seed: int) -> None:
    rng = random.Random(1000 + seed)
    hours = _random_hours(rng, 4)
    start = round(rng.uniform(10.0, 90.0), 1)
    _target(hours, rng.choice([1, 2, 3]), round(rng.uniform(20.0, 100.0), 1), share=rng.choice([1.0, 0.25, 5 / 6]))
    result = optimize(hours, start, CFG, 0.6)
    short, cost = _cheapest_of_all(hours, start, CFG, 0.6)
    index = next(index for index, hour in enumerate(hours) if hour.target is not None)
    missed = max(hours[index].target - _at(hours, start, result)[index], 0.0)
    assert missed <= short + LEVEL_ROUNDING
    assert result.total <= cost + 0.1  # the tables have a step of 0.5 %


LEVEL_ROUNDING = 0.06  # % (the kWh of a plan are rounded to 0.01)
