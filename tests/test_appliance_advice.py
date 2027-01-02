"""Start an appliance now or wait (engine/appliance_advice.py): what a run really costs the house under the plan, and when there is no advice."""
from __future__ import annotations

import datetime
import os
import random
import statistics
import time
from dataclasses import replace
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.battmind import llm_tools
from custom_components.battmind.const import DOMAIN, LIVE_SETTINGS, NUMBER_SETTINGS
from custom_components.battmind.coordinator import problems
from custom_components.battmind.engine import appliance_advice
from custom_components.battmind.engine.appliance_advice import (
    ADVICE_ATTRIBUTES, HOUR, MAX_STARTS, MIN_SAVING, AppliancePlan, PriceSlot, _Calculator, advice_figures, advise, real_cost, source_code,
    start_times,
)
from custom_components.battmind.engine.level_target import _exists
from custom_components.battmind.engine.optimizer import (
    GRID_CHARGE_SWITCHES, RULE_SWITCHES, OptimizerConfig, OptimizerHour, Rerun, optimize_per_day, optimize_with_rules,
)
from custom_components.battmind.sensor import BattMindLiveSensor
from custom_components.battmind.services import CHEAPEST_START_ERRORS

from .conftest import PREFIX
from .engine_helpers import DAY, TEXTS
from .planner_helpers import _plan_figures, planned, realistic_snapshot

TZ = ZoneInfo("Europe/Copenhagen")
UTC = datetime.timezone.utc
START = datetime.datetime(2027, 1, 12)
CFG = OptimizerConfig(battery_size=10.0, level_min=5.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.95, wear=0.1)
NO_BATTERY = replace(CFG, battery_size=0.0)
SWITCHES = frozenset(switch for switches in RULE_SWITCHES.values() for switch in switches)


def hour(index: int, buy: float, use: float = 0.0, solar: float = 0.0, sell: float = 0.0, start: datetime.datetime = START, **fields) -> OptimizerHour:
    return OptimizerHour(start + index * HOUR, buy, sell, use, solar, **fields)


def made(hours, level=5.0, cfg=CFG, end_value=0.0, enabled=SWITCHES, solve=optimize_with_rules, rules=None, slots=None, sells=None, **fields) -> AppliancePlan:
    """The plan of these hours as the engine keeps it. rules: (actions, limits) of the rules, which are then in control.
    slots: {naive local: buy price} of shorter price periods (else the hour's)."""
    optimal, _ = solve(hours, level, cfg, end_value, enabled.__contains__)
    actions, limits = rules or (optimal.actions, optimal.limits)

    def periods(prices) -> list[PriceSlot]:
        starts = sorted(prices)
        ends = [*starts[1:], starts[-1] + HOUR]
        return [
            PriceSlot(begin, begin + min(end - start, HOUR), prices[start])
            for start, end in zip(starts, ends) if _exists(start, TZ) for begin in (start.replace(tzinfo=TZ).astimezone(UTC),)
        ]

    return AppliancePlan(
        hours=hours, start_level=level, reruns=[Rerun(hours, cfg, end_value, None)] if rules else optimal.reruns, actions=list(actions), limits=list(limits),
        controls=rules is None, tz=TZ, buy=periods(slots or {item.timestamp: item.buy for item in hours if item.priced}),
        sell=periods(sells or {item.timestamp: item.sell for item in hours}), enabled=enabled, charged=list(optimal.charged),
        full_reached=optimal.full_reached, full_dropped=optimal.full_dropped, **fields,
    )


def at(hours: float, start: datetime.datetime = START) -> datetime.datetime:
    """A moment of real time after the start of the plan."""
    return start.replace(tzinfo=TZ).astimezone(UTC) + datetime.timedelta(hours=hours)


def asked(plan: AppliancePlan, energy: float = 1.0, run: float = 1.0, within: float | None = None, now: float = 0.0) -> dict:
    return advise(plan, at(now), run, energy, at(now + (len(plan.hours) - now if within is None else within)))


# --------------------------------------------------------------------------- #
# What a run costs


def test_without_a_battery_and_sun_it_is_the_buy_price() -> None:
    told = asked(made([hour(0, 2.0), hour(1, 1.0), hour(2, 3.0)], cfg=NO_BATTERY), energy=2.0)
    assert told["state"] == "wait" and told["best"].start == at(1) and told["complete"]
    assert (told["now"].cost, told["best"].cost, told["saving"]) == pytest.approx((4.0, 2.0, 2.0))
    assert told["best"].grid == pytest.approx(2.0) and source_code(told["best"]) == "grid"


def test_sun_that_would_have_been_sold_costs_its_sell_value() -> None:
    told = asked(made([hour(0, 2.0, 0.5), hour(1, 2.0, solar=1.5, sell=0.4)], cfg=NO_BATTERY))
    assert told["state"] == "wait" and told["best"].cost == pytest.approx(0.4) and told["best"].solar == pytest.approx(1.0)
    assert source_code(told["best"]) == "solar"


def test_sun_costs_something_only_for_what_it_covers() -> None:
    told = asked(made([hour(0, 2.0, solar=0.4, sell=0.5)], cfg=NO_BATTERY))
    assert told["now"].cost == pytest.approx(0.4 * 0.5 + 0.6 * 2.0)
    assert (told["now"].solar, told["now"].grid) == pytest.approx((0.4, 0.6)) and source_code(told["now"]) == "mixed"


def test_the_battery_is_never_free() -> None:
    """4.75 kWh in the battery and 4 kWh to cover at 3.00 later: what the run takes of it is bought then, and nothing is saved."""
    hours = [hour(0, 1.0), *[hour(index, 3.0, 1.0) for index in (1, 2, 3, 4)]]
    plan = made(hours, 5.0 + 4.0 / 0.95 * 10.0)
    assert plan.actions[0] == "discharge_allowed"  # the plan knows of no use in the hour, so it does not hold the battery
    now = asked(plan, within=1.0)["now"]
    assert now.battery == pytest.approx(1.0) and now.cost == pytest.approx(3.0, abs=0.001)  # not the 1.00 of the grid, and never nothing
    full = [replace(item, buy=3.0) for item in hours]
    spot = asked(made(full, 5.0 + 4.0 / 0.95 * 10.0), within=1.0)["now"]
    assert spot.battery == pytest.approx(1.0) and source_code(spot) == "battery"
    assert spot.cost == pytest.approx(3.0, abs=0.01)  # a kWh is bought at 3.00 in the last hour instead


def test_a_kwh_nobody_needs_later_costs_its_wear_and_what_it_is_valued_at_when_the_plan_ends() -> None:
    spot = asked(made([hour(0, 2.0), hour(1, 2.0)], 80.0, end_value=0.6), within=1.0)["now"]
    assert spot.battery == pytest.approx(1.0) and spot.cost == pytest.approx(0.1 + 0.6 / 0.95)


def test_sun_that_would_have_charged_the_battery_costs_what_it_was_for() -> None:
    """The surplus of the first hour is used at 3.00 in the last one: with the loss of both ways and the wear that is what it is worth."""
    hours = [hour(0, 2.9, solar=2.0, sell=0.1), hour(1, 3.0, 2.0 * 0.95**2)]
    plan = made(hours, 5.0, replace(CFG, unsupported=frozenset({"grid_charging"})))
    assert plan.actions[0] in ("discharge_allowed", "force_solar_only_charging")
    spot = asked(plan, within=1.0)["now"]
    assert spot.solar == pytest.approx(1.0) and spot.cost == pytest.approx(0.95**2 * (3.0 - 0.1), abs=0.01)


def test_the_discharge_power_and_the_lowest_level_are_kept() -> None:
    weak = asked(made([hour(0, 2.0, 0.5), hour(1, 2.0)], 90.0, replace(CFG, max_discharge=1.0)), energy=3.0, within=1.0)["now"]
    assert weak.battery == pytest.approx(0.5) and weak.grid == pytest.approx(2.5)  # the house has the other half
    empty = asked(made([hour(0, 2.0)], 10.0), energy=3.0, within=1.0)["now"]
    assert empty.battery == pytest.approx(0.5 * 0.95)  # 5 % of 10 kWh over the minimum
    assert asked(made([hour(0, 2.0)], 5.0), within=1.0)["now"].battery == 0.0


def test_an_hour_that_holds_the_battery_buys() -> None:
    hours = [hour(0, 1.0), hour(1, 3.0, 3.0)]
    held = made(hours, 40.0, rules=(["force_solar_only_charging", "discharge_allowed"], [None, None]))
    spot = asked(held, within=1.0)["now"]
    assert spot.battery == 0.0 and spot.cost == pytest.approx(1.0)


def test_with_the_rules_in_control_their_actions_stay() -> None:
    hours = [hour(0, 3.0), hour(1, 3.0, 3.0), hour(2, 0.2), hour(3, 3.0, 2.0)]
    rules = (["discharge_allowed", "discharge_allowed", "force_solar_only_charging", "discharge_allowed"], [None] * 4)
    spot = asked(made(hours, 60.0, rules=rules), energy=2.0, within=1.0)["now"]
    # 5.5 kWh of which 3 + 2 are used later: nothing charges again, so what is missing is bought at 3.00
    assert spot.battery == pytest.approx(2.0)
    assert spot.cost == pytest.approx(3.0 * (2.0 - (55.0 / 10 * 0.95 - 5.0)) + 0.1 * (55.0 / 10 * 0.95 - 5.0), abs=0.01)
    optimal = asked(made(hours, 60.0), energy=2.0, within=1.0)["now"]
    assert optimal.cost < spot.cost - 1.0  # the optimal plan charges it again at 0.20


# --------------------------------------------------------------------------- #
# When to start


def test_a_small_saving_is_not_worth_waiting_for() -> None:
    for difference, state in ((MIN_SAVING - 0.01, "start_now"), (MIN_SAVING + 0.01, "wait")):
        told = asked(made([hour(0, 2.0), hour(1, 2.0 - difference)], cfg=NO_BATTERY))
        assert told["state"] == state
    told = asked(made([hour(0, 2.0), hour(1, 1.9)], cfg=NO_BATTERY))
    assert told["best"].start == at(0) and told["saving"] == 0.0
    # in a currency worth 7.5 kroner the bound is as much smaller
    assert asked(made([hour(0, 0.30), hour(1, 0.25)], cfg=NO_BATTERY, min_saving=MIN_SAVING / 7.5, same_cost=0.0))["state"] == "wait"


def test_the_first_of_equally_cheap_starts_is_advised() -> None:
    assert asked(made([hour(0, 3.0), hour(1, 1.02), hour(2, 1.0), hour(3, 1.0)], cfg=NO_BATTERY))["best"].start == at(1)


def test_it_is_finished_in_time() -> None:
    plan = made([hour(0, 3.0), hour(1, 2.0), hour(2, 1.0), hour(3, 1.0)], cfg=NO_BATTERY)
    told = asked(plan, run=2.0)
    assert told["best"].start == at(2) and told["best"].end == at(4)
    assert asked(plan, run=2.0, within=3.0)["best"].end == at(3)
    assert asked(plan, run=2.0, within=1.5) == {"state": "no_advice", "reason": "window_too_short"}


def test_quarters_of_an_hour_are_priced_on_their_own() -> None:
    prices = [1.0, 3.0, 3.0, 3.0, 3.0, 1.0, 1.0, 3.0]
    slots = {START + index * HOUR / 4: price for index, price in enumerate(prices)}
    plan = made([hour(0, 2.5), hour(1, 2.0)], cfg=NO_BATTERY, slots=slots)
    told = asked(plan, run=0.5)
    assert told["now"].cost == pytest.approx(0.5 * 1.0 + 0.5 * 3.0)
    assert told["best"].start == at(1.25) and told["best"].cost == pytest.approx(1.0)
    # a run from the middle of a quarter: 7.5 minutes at 1.00 and the rest at 3.00
    assert asked(plan, run=0.25, now=0.125)["now"].cost == pytest.approx(0.5 * 1.0 + 0.5 * 3.0)


def test_only_the_part_of_the_hour_that_is_left_counts() -> None:
    """The plan was made at 00:00 with 2 kWh of sun in the hour. At 00:30 there is 1 kWh of it left, for the half hour of the run."""
    plan = made([hour(0, 2.0, solar=2.0, sell=0.5), hour(1, 2.0)], cfg=NO_BATTERY)
    now = asked(plan, energy=3.0, run=0.5, now=0.5)["now"]
    assert now.solar == pytest.approx(1.0) and now.grid == pytest.approx(2.0)
    # made at 00:30 the plan itself has half the hour
    half = made([hour(0, 2.0, solar=1.0, sell=0.5, fraction=0.5), hour(1, 2.0)], cfg=NO_BATTERY)
    assert asked(half, energy=3.0, run=0.5, now=0.5)["now"].solar == pytest.approx(1.0)


# --------------------------------------------------------------------------- #
# Missing data, and the clock


@pytest.mark.parametrize(("change", "reason"), [
    ({"unknown_sun": {START}}, "no_solar_forecast"),
    ({"unknown_sun": {START}, "sun_reason": "solar_not_planned"}, "solar_not_planned"),
    ({"no_sell_price": {START}}, "no_sell_price"),
])
def test_what_is_missing_for_a_start_now_gives_no_advice(change: dict, reason: str) -> None:
    plan = made([hour(0, 2.0, solar=2.0, sell=0.5), hour(1, 1.0), hour(2, 1.0)], cfg=NO_BATTERY, **change)
    assert asked(plan) == {"state": "no_advice", "reason": reason}


def test_a_start_that_cannot_be_priced_is_left_out_and_said() -> None:
    hours = [hour(0, 3.0), hour(1, 2.0), hour(2, 0.1), hour(3, 1.0)]
    assert asked(made(hours, cfg=NO_BATTERY))["best"].start == at(2)
    told = asked(made(hours, cfg=NO_BATTERY, unknown_sun={START + 2 * HOUR}))
    assert told["best"].start == at(3) and not told["complete"]
    gap = asked(made([hours[0], hours[1], hours[3]], cfg=NO_BATTERY), within=4.0)  # the hour has no price and is not in the plan
    assert gap["best"].start == at(3) and not gap["complete"]
    short = asked(made(hours[:2], cfg=NO_BATTERY), within=24.0)  # prices for two hours of the day
    assert short["state"] == "wait" and not short["complete"] and short["until"] == at(2)


def test_nothing_to_compare_with_is_no_advice_to_start_now() -> None:
    assert asked(made([hour(0, 2.0)], cfg=NO_BATTERY), within=24.0) == {"state": "no_advice", "reason": "no_prices"}
    plan = made([hour(0, 2.0), hour(1, 2.0)], cfg=NO_BATTERY, unknown_sun={START + HOUR})
    assert asked(plan) == {"state": "no_advice", "reason": "no_solar_forecast"}
    assert asked(made([hour(0, 2.0)], cfg=NO_BATTERY), within=1.0)["state"] == "start_now"  # it has to start now


def test_an_hour_later_that_depends_on_a_missing_price_is_no_cost() -> None:
    """What the run takes from the battery is bought in the last hour, and nobody knows what it costs there."""
    hours = [hour(0, 2.0), hour(1, 2.1, 3.0, priced=False)]
    assert asked(made(hours, 5.0 + 3.0 / 0.95 * 10.0), within=1.0) == {"state": "no_advice", "reason": "no_prices"}


def test_an_old_plan_or_a_forecast_price_now_is_no_advice() -> None:
    plan = made([hour(0, 2.0), hour(1, 1.0), hour(2, 1.0)], cfg=NO_BATTERY)
    assert asked(plan, now=1.0) == {"state": "no_advice", "reason": "plan_old"}
    assert asked(plan, now=-0.5, within=2.0) == {"state": "no_advice", "reason": "plan_old"}
    plan.buy[0] = replace(plan.buy[0], forecast=True)
    assert asked(plan) == {"state": "no_advice", "reason": "no_real_prices"}
    assert asked(replace(plan, hours=[], actions=[], limits=[]), within=3.0) == {"state": "no_advice", "reason": "no_prices"}


@pytest.mark.parametrize(("run", "energy"), [(0.0, 1.0), (1.0, 0.0), (float("nan"), 1.0), (1.0, float("inf"))])
def test_a_run_without_a_length_or_an_energy_is_refused(run: float, energy: float) -> None:
    assert advise(made([hour(0, 2.0)]), at(0), run, energy, at(1)) == {"state": "no_advice", "reason": "invalid_run"}


def test_a_forecast_price_is_marked() -> None:
    plan = made([hour(0, 2.0), hour(1, 1.0), hour(2, 1.5)], cfg=NO_BATTERY)
    assert not advice_figures(plan, asked(plan))["uses_forecast_prices"]
    plan.buy[1] = replace(plan.buy[1], forecast=True)
    assert advice_figures(plan, asked(plan))["uses_forecast_prices"]
    # also the price of the hour where the energy is bought again
    later = made([hour(0, 3.0), hour(1, 3.0, 4.0)], 5.0 + 4.0 / 0.95 * 10.0)
    later.buy[1] = replace(later.buy[1], forecast=True)
    assert asked(later, within=1.0)["now"].forecast


def test_the_hour_the_clock_skips_makes_a_run_no_shorter() -> None:
    """28 March 2027: 02:00 does not exist, so a run of 2 hours from 01:00 is over at 04:00."""
    start = datetime.datetime(2027, 3, 28)
    hours = [hour(index, buy, start=start) for index, buy in ((0, 3.0), (1, 1.0), (3, 1.0), (4, 3.0))]
    plan = made(hours, cfg=NO_BATTERY)
    told = advise(plan, at(0, start), 2.0, 2.0, at(4, start))
    assert told["best"].start == at(1, start) and told["best"].cost == pytest.approx(2.0) and told["complete"]
    figures = advice_figures(plan, told)
    assert (figures["best_start"], figures["best_finish"]) == ("2027-03-28T01:00+01:00", "2027-03-28T04:00+02:00")


def test_the_hour_the_clock_skips_can_be_in_the_plan_and_takes_no_time() -> None:
    """28 March 2027 with 02:00 in the plan (a price from the history has one): it starts when 03:00 does. A run over it uses its energy once,
    at the prices of the hours it is really in, and the actions and the tables of the later hours are still theirs."""
    start = datetime.datetime(2027, 3, 28)
    hours = [hour(index, buy, start=start) for index, buy in enumerate((5.0, 2.0, 0.1, 2.0, 2.0, 5.0))]
    plan = made(hours, cfg=NO_BATTERY)
    assert plan.starts[2] == plan.starts[3] == at(2, start) and plan.skipped == [False, False, True, False, False, False]
    for first, length, cost in ((1.0, 2.0, 4.0), (1.0, 3.0, 6.0), (2.0, 2.0, 4.0), (0.0, 1.0, 5.0)):
        spot = _Calculator(plan, length, length * HOUR, at(0, start)).spot(at(first, start))
        assert spot.reason is None and (spot.grid, spot.cost) == pytest.approx((length, cost)), (first, length)
    assert plan.index_at(at(2, start)) == 3
    told = advise(plan, at(0, start), 3.0, 3.0, at(5, start))
    assert advice_figures(plan, told)["best_start"] == "2027-03-28T01:00+01:00" and told["complete"]
    # with a battery: what the run takes at 01:00 is bought at 05:00, hour 5 of the plan, as it is without 02:00 in it
    with_hour = [replace(item, consumption=3.0 if item.timestamp.hour == 5 else 0.0) for item in hours]
    without = [item for item in with_hour if item.timestamp.hour != 2]
    level, cfg = 5.0 + 3.0 / 0.95 * 10.0, replace(CFG, unsupported=frozenset({"grid_charging", "force_solar_only_charging"}))
    costs = [
        _Calculator(made(list(each), level, cfg), 1.0, HOUR, at(0, start)).spot(at(1, start)).cost for each in (with_hour, without)
    ]
    assert costs[0] == pytest.approx(costs[1]) == pytest.approx(5.0)


def test_sun_nobody_knows_after_the_run_leaves_the_start_out() -> None:
    """What a start now takes from the battery may be given back by the sun of an hour without a forecast: the plan counts it as no sun, and
    the battery would look too dear now. A start that leaves the battery as it is has a cost all the same."""
    hours = [hour(0, 3.0), hour(1, 3.0), hour(2, 3.0, 4.0), hour(3, 1.0)]
    level, dark = 5.0 + 4.0 / 0.95 * 10.0, {START + HOUR}
    assert asked(made(hours, level), run=1.0)["state"] != "no_advice"
    assert asked(made(hours, level, unknown_sun=dark)) == {"state": "no_advice", "reason": "no_solar_forecast"}
    spot = _Calculator(made(hours, level, unknown_sun=dark), 1.0, HOUR, at(0)).spot(at(3))
    assert spot.reason is None  # the run is after it
    assert asked(made(hours, cfg=NO_BATTERY, unknown_sun=dark))["now"].reason is None  # nothing is taken from a battery
    # only a later start is left out: the advice says that not all are compared
    held = (["force_solar_only_charging", *["discharge_allowed"] * 3], [None] * 4)
    told = asked(made([hour(0, 0.5), hour(1, 3.0), hour(2, 3.0), hour(3, 3.0, 4.0)], level, rules=held, unknown_sun={START + 2 * HOUR}))
    assert told["state"] == "start_now" and told["missing"] and not told["complete"]


@pytest.mark.parametrize("change", [{"floor": 60.0}, {"target": 60.0}, {"target": 60.0, "target_share": 0.5}, {"target_end": 60.0}])
def test_what_the_battery_is_kept_for_is_not_used_by_a_run(change: dict) -> None:
    """A storm warning or a battery level target needs the 60 % and nothing charges again: the plan would hold or miss it, so the energy is not
    there for the run. The cost of it is in no total (it only steers the plan)."""
    cfg = replace(CFG, unsupported=frozenset({"grid_charging", "force_solar_only_charging"}))
    hours = [hour(0, 3.0), replace(hour(1, 3.0), **change), hour(2, 3.0, 4.0)]
    assert asked(made(hours, 60.0, cfg), within=1.0) == {"state": "no_advice", "reason": "battery_reserved"}
    inside = made([replace(hours[0], **change), *hours[1:]], 60.0, cfg)
    assert asked(inside, within=1.0) == {"state": "no_advice", "reason": "battery_reserved"}
    assert asked(made(hours, 80.0, cfg), within=1.0)["state"] == "start_now"  # there is enough for both
    # the level is missed without the run too, and the run does not touch the battery
    held = made(hours, 40.0, replace(CFG, unsupported=frozenset({"grid_charging"})), rules=(["force_solar_only_charging"] * 3, [None] * 3))
    assert asked(held, within=1.0)["now"].battery == 0.0


def test_a_full_charge_the_run_would_prevent_is_no_cheap_run() -> None:
    """The sun just fills the battery before its deadline. Without the kWh of the run it never gets full, and the plan drops the full charge:
    that is not money saved."""
    hours = [hour(index, 2.0, solar=2.0, sell=1.9) for index in range(4)] + [hour(4, 3.0, 2.0)]
    cfg = replace(CFG, unsupported=frozenset({"grid_charging"}), full_deadline=START + 3 * HOUR, full_level=100.0)
    plan = made(hours, 100.0 - 4 * 2.0 * 0.95 * 10.0 + 1.0, cfg)
    assert plan.full_reached == 3
    assert asked(plan, within=1.0) == {"state": "no_advice", "reason": "battery_reserved"}


def test_sun_that_is_not_sold_because_of_the_export_stop_earns_the_run_nothing() -> None:
    """At -0.50 the house pays to sell, so using the sun saves that. With the export stop nothing is sold: the sun is free, and no more."""
    hours = [hour(0, 1.0), hour(1, 1.0, solar=2.0, sell=-0.5)]
    assert asked(made(hours, cfg=NO_BATTERY))["best"].cost == pytest.approx(-0.5)
    assert asked(made(hours, cfg=NO_BATTERY, export_stop=0.0))["best"].cost == pytest.approx(0.0)
    assert asked(made(hours, cfg=NO_BATTERY, export_stop=-0.6))["best"].cost == pytest.approx(-0.5)  # the price is not under the limit


def test_a_run_while_the_battery_charges_from_the_grid_is_told() -> None:
    hours = [hour(0, 2.0), hour(1, 0.2), hour(2, 3.0, 4.0)]
    plan = made(hours)
    assert plan.actions[1] == "grid_charging"
    told = asked(plan)
    assert told["best"].start == at(1) and told["best"].charging and not told["now"].charging
    assert advice_figures(plan, told)["battery_charges_from_grid"] is True


def test_every_price_period_of_a_later_hour_is_looked_at_for_a_forecast() -> None:
    """The energy of the battery is bought again in hour 1, and only its last quarter has a forecast price."""
    slots = {START + index * HOUR / 4: 3.0 for index in range(8)}
    plan = made([hour(0, 3.0), hour(1, 3.0, 4.0)], 5.0 + 4.0 / 0.95 * 10.0, slots=slots)
    assert not asked(plan, within=1.0)["now"].forecast
    plan.buy[7] = replace(plan.buy[7], forecast=True)
    assert asked(plan, within=1.0)["now"].forecast


def test_a_long_question_has_starts_up_to_its_end() -> None:
    """A week of 15-minute prices has more starts than are looked at: the first ones are all there, the later ones are spread evenly."""
    days = 7
    slots = {START + index * HOUR / 4: 2.0 for index in range(days * 96)}
    plan = made([hour(index, 2.0) for index in range(days * 24)], cfg=NO_BATTERY, slots=slots)
    starts, every = start_times(plan, at(0), 2 * HOUR, at(days * 24))
    assert len(starts) == len(set(starts)) == MAX_STARTS and not every and starts == sorted(starts)
    assert starts[0] == at(0) and starts[-1] == at(days * 24 - 2)
    assert starts[:MAX_STARTS // 2] == [at(index / 4) for index in range(MAX_STARTS // 2)]
    gaps = [(later - earlier) / HOUR for earlier, later in zip(starts[MAX_STARTS // 2:], starts[MAX_STARTS // 2 + 1:])]
    assert max(gaps) <= 2 * 0.75 and max(gaps) - min(gaps) <= 0.25 + 1e-9
    # the longest time of the setting: no start is left out, also when the run is not a whole number of quarters
    assert start_times(plan, at(0.1), datetime.timedelta(hours=2.1), at(48.1))[1]
    # the cheap hours of the last day are found, and the answer says that not every start was compared, but no data was missing
    cheap = {start: 1.0 if start >= START + (days * 24 - 4) * HOUR else 2.0 for start in slots}
    told = asked(made([hour(index, 2.0) for index in range(days * 24)], cfg=NO_BATTERY, slots=cheap), run=2.0)
    assert told["state"] == "wait" and told["best"].cost == pytest.approx(1.0, abs=0.13) and not told["complete"] and not told["missing"]


def test_the_second_pass_of_the_repeated_hour_has_no_price() -> None:
    """31 October 2027: 02:00 comes twice and the plan has it once. No run is placed over the second one, and none is advised in it."""
    start = datetime.datetime(2027, 10, 31, 1)
    hours = [hour(index, buy, start=start) for index, buy in enumerate((3.0, 0.1, 2.0, 1.0))]  # 01:00, 02:00, 03:00, 04:00
    plan = made(hours, cfg=NO_BATTERY)
    told = advise(plan, at(0, start), 1.0, 1.0, at(5, start))
    assert told["best"].start == at(1, start) and not told["complete"]
    across = _Calculator(plan, 1.0, datetime.timedelta(hours=1.5), at(0, start)).spot(at(1, start))
    assert across.reason == "clock_change"
    second = made(hours[1:], cfg=NO_BATTERY)  # the plan made at 02:30 the second time
    assert advise(second, at(2.5, start), 1.0, 1.0, at(5, start)) == {"state": "no_advice", "reason": "clock_change"}


# --------------------------------------------------------------------------- #
# Against the plan made again


def _day(seed: int, count: int = 48) -> tuple[list[OptimizerHour], float, OptimizerConfig]:
    """Two days of a house: dear mornings and evenings, sun in half of the seeds, a battery of 5, 10 or 15 kWh."""
    rng = random.Random(seed)
    size, first = rng.choice((5.0, 10.0, 15.0)), rng.randrange(24)
    cfg = replace(CFG, battery_size=size, max_charge=size / 2, max_discharge=size / 2, wear=rng.choice((0.05, 0.2)), min_profit_per_kwh=0.05)
    sunny, base, hours = rng.random() < 0.5, rng.uniform(0.8, 1.6), []
    for index in range(count):
        clock = (first + index) % 24
        buy = base + (1.2 if 17 <= clock <= 20 else 0.5 if 6 <= clock <= 9 else -0.3 if 0 <= clock <= 5 or 11 <= clock <= 14 else 0.0) + rng.uniform(-0.2, 0.2)
        net = rng.uniform(0.3, 0.9) + (0.6 if 17 <= clock <= 21 else 0.0) - (rng.uniform(1.0, 4.0) if sunny and 9 <= clock <= 15 else 0.0)
        hours.append(hour(index, round(buy, 2), round(max(net, 0.0), 2), round(max(-net, 0.0), 2), round(max(buy - 0.9, 0.0), 2), start=START + first * HOUR))
    return hours, rng.uniform(10.0, 90.0), cfg


def _loaded(hours: list[OptimizerHour], first: int, length: int, energy: float) -> list[OptimizerHour]:
    changed = [replace(item, forbidden=set()) for item in hours]
    for index in range(first, first + length):
        sun = min(changed[index].solar, energy / length)
        changed[index] = replace(changed[index], solar=changed[index].solar - sun, consumption=changed[index].consumption + energy / length - sun)
    return changed


def _measure(seeds, solve=optimize_with_rules) -> dict:
    """The costs of this module against a plan made again for every start that knows the run from the first hour on."""
    errors, regrets, same, asked_seconds, full_seconds = [], [], 0, 0.0, 0.0
    for seed in seeds:
        hours, level, cfg = _day(seed)
        end_value = 0.95 * max(statistics.mean(item.buy for item in hours) - cfg.wear - cfg.min_profit_per_kwh, 0.0)
        plan = made(hours, level, cfg, end_value, solve=solve)
        own = solve([replace(item, forbidden=set()) for item in hours], level, cfg, end_value, SWITCHES.__contains__)[0].total
        begun = time.perf_counter()
        calculator = _Calculator(plan, 1.5, 2 * HOUR, at(0, hours[0].timestamp))
        spots = [calculator.spot(at(index, hours[0].timestamp)) for index in range(23)]
        asked_seconds += time.perf_counter() - begun
        assert all(spot.reason is None for spot in spots)
        begun = time.perf_counter()
        # (every third start: a plan takes most of the time of the test)
        full = {index: solve(_loaded(hours, index, 2, 1.5), level, cfg, end_value, SWITCHES.__contains__)[0].total - own for index in range(0, 23, 3)}
        full_seconds += time.perf_counter() - begun
        errors += [spots[index].cost - cost for index, cost in full.items()]
        best, chosen = min(full.values()), min(full, key=lambda index: spots[index].cost)
        regrets.append(full[chosen] - best)
        same += full[chosen] <= best + 0.05
    return {
        "starts": len(errors), "mean": statistics.mean(errors), "mean_abs": statistics.mean(map(abs, errors)), "max_abs": max(map(abs, errors)),
        "min": min(errors), "regret_mean": statistics.mean(regrets), "regret_max": max(regrets), "same": same / len(regrets),
        "ms_per_start": asked_seconds / (len(regrets) * 23) * 1000, "ms_per_full": full_seconds / len(errors) * 1000,
    }


@pytest.mark.parametrize("solve", [optimize_with_rules, optimize_per_day])
def test_the_cost_is_close_to_that_of_a_plan_made_again(solve) -> None:
    """The plan made again knows the run from the first hour on, so it is a little cheaper: it can charge for it before it starts. The
    user does not tell BattMind when the appliance starts, so the cost here is what really happens. APPLIANCE_SEEDS measures more."""
    figures = _measure(range(int(os.environ.get("APPLIANCE_SEEDS", "4"))), solve)
    print(solve.__name__, {key: round(value, 4) for key, value in figures.items()})
    assert figures["mean_abs"] < 0.25 and figures["regret_mean"] < 0.1 and figures["same"] >= 0.75
    if solve is optimize_with_rules:  # (each day on its own is not the best plan there is)
        assert figures["min"] > -0.15  # never much better than the best plan


@pytest.mark.parametrize("solve", [optimize_with_rules, optimize_per_day])
def test_flat_prices_never_say_wait(solve) -> None:
    """The lowest of many costs is low by chance too. With the same price all the time there is nothing to wait for, whatever the battery does."""
    for seed in range(8):
        hours, level, cfg = _day(seed)
        flat = [replace(item, buy=2.0, sell=1.1, solar=0.0) for item in hours]
        plan = made(flat, level, cfg, 0.95 * (2.0 - cfg.wear - cfg.min_profit_per_kwh), solve=solve)
        for energy, run in ((0.3, 0.5), (1.5, 2.0), (4.0, 3.0)):
            told = advise(plan, at(0, hours[0].timestamp), run, energy, at(24, hours[0].timestamp))
            assert told["state"] == "start_now" and max(spot.cost for spot in (told["now"], told["best"])) - told["best"].cost < 0.05


def test_what_waiting_saves_is_what_was_promised() -> None:
    """Against a plan made again for both starts that knows the run: never a wait that costs money. APPLIANCE_SEEDS measures more."""
    differences = []
    for seed in range(int(os.environ.get("APPLIANCE_SEEDS", "6"))):
        hours, level, cfg = _day(seed)
        begin, end_value = hours[0].timestamp, 0.95 * max(statistics.mean(item.buy for item in hours) - cfg.wear - cfg.min_profit_per_kwh, 0.0)
        told = advise(made(hours, level, cfg, end_value), at(0, begin), 2.0, 1.5, at(24, begin))
        if told["state"] != "wait":
            continue
        later = round((told["best"].start - at(0, begin)) / HOUR)
        now, then = (optimize_with_rules(_loaded(hours, index, 2, 1.5), level, cfg, end_value, SWITCHES.__contains__)[0].total for index in (0, later))
        assert now - then > 0.0, (seed, told["saving"], now - then)
        differences.append(told["saving"] - (now - then))
    print("promised less real saving", len(differences), round(statistics.mean(differences), 3), round(max(differences), 3), round(min(differences), 3))
    assert len(differences) >= 3 and abs(statistics.mean(differences)) < 0.15


def test_the_calculation_changes_nothing_of_the_plan() -> None:
    hours, level, cfg = _day(3)
    plan = made(hours, level, cfg, 0.5)
    before = (repr(plan.hours), repr(plan.reruns), list(plan.actions), list(plan.limits), list(plan.levels))
    advise(plan, at(0, hours[0].timestamp), 2.0, 1.5, at(24, hours[0].timestamp))
    assert (repr(plan.hours), repr(plan.reruns), list(plan.actions), list(plan.limits), list(plan.levels)) == before


def test_a_rule_that_is_off_is_not_used_to_pay_for_a_run() -> None:
    """Without grid charging the energy of the run can't be charged again at 0.10, so it is not worth 0.10."""
    hours = [hour(0, 2.5), hour(1, 0.1), hour(2, 3.0, 3.0), hour(3, 3.0, 2.0)]
    level = 5.0 + 5.0 / 0.95 * 10.0
    on = asked(made(hours, level), within=1.0)["now"]
    off = asked(made(hours, level, enabled=SWITCHES - set(GRID_CHARGE_SWITCHES)), within=1.0)["now"]
    assert on.cost < 0.5
    assert off.battery == pytest.approx(1.0) and off.cost == pytest.approx(3.0, abs=0.001)  # bought at 3.00 later, never at 0.10


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("mode", ["target", "full charge", "max age", "per day", "standby"])
def test_every_kind_of_plan_gives_finite_and_plausible_costs(mode: str, seed: int) -> None:
    hours, level, cfg = _day(seed)
    solve = optimize_with_rules
    if mode == "target":
        hours = [replace(item, target=70.0, target_share=0.5) if index == 20 else item for index, item in enumerate(hours)]
    elif mode == "full charge":
        cfg = replace(cfg, full_deadline=hours[25].timestamp, full_level=100.0)
    elif mode == "max age":
        cfg = replace(cfg, max_age_hours=12.0, charged_before=((hours[0].timestamp - 5 * HOUR, 10.0),))
    elif mode == "per day":
        solve = optimize_per_day
    else:
        cfg = replace(cfg, standby_drain=0.05)
    plan = made(hours, level, cfg, 0.5, solve=solve)
    calculator = _Calculator(plan, 1.5, 2 * HOUR, at(0, hours[0].timestamp))
    dearest = max(item.buy for item in hours)
    for index in range(0, 46, 3):
        spot = calculator.spot(at(index, hours[0].timestamp))
        if spot.reason == "battery_reserved" and mode in ("target", "full charge"):
            continue  # the run takes what the battery is kept for
        assert spot.reason is None
        assert -0.2 <= spot.cost <= 1.5 * dearest * 1.25 + 0.3, (index, spot)
        assert spot.solar + spot.battery + spot.grid == pytest.approx(1.5)


# --------------------------------------------------------------------------- #
# The engine: what it keeps of the plan, and the sensor

ADVICE = f"sensor.{PREFIX}_appliance_advice"


def _dear_now(timestamp: datetime.datetime) -> float:
    return 3.0 if 17 <= timestamp.hour <= 20 else 1.0


RUN = {"appliance_energy": 1.0}  # the energy is 0 (no advice) until the user has given it


def _again(engine, settings: dict | None = None, force: bool = False, job=None, **fields):
    """Another calculation at the same time, with other settings. fields: of the snapshot."""
    now = engine.now() if engine._snap else datetime.datetime.combine(DAY, datetime.time(18, 30))
    snap = replace(realistic_snapshot(now, 50, {**RUN, **(settings or {})}, price_fn=_dear_now), **fields)
    return engine.run_job(snap, *(job or (engine.charge_if_needed, force)))


def _reason(result) -> str | None:
    told = result.attributes["appliance_advice"]
    assert (result.states["appliance_advice"] == "no_advice") is (told["reason"] is not None)
    return told["reason"]


def test_the_engine_advises_to_wait_for_the_cheap_hours() -> None:
    """18:30 in the dear hours with an empty battery."""
    _, result = planned(18, 5, RUN, price_fn=_dear_now)
    told = result.attributes["appliance_advice"]
    assert result.states["appliance_advice"] == "wait", told
    assert set(told) == set(ADVICE_ATTRIBUTES)
    assert told["reason"] is None and told["cost_now"] > told["cost_then"]
    assert told["saving"] == pytest.approx(told["cost_now"] - told["cost_then"], abs=0.011)
    assert (told["run_hours"], told["energy_kwh"], told["within_hours"]) == (2, 1, 24)
    start = datetime.datetime.fromisoformat(told["best_start"])
    assert start.utcoffset() is not None and (start.hour >= 21 or start.hour < 17)
    assert f"{start:%H:%M}" in told["text"] and f"{told['saving']:.2f}" in told["text"]
    assert told["solar_kwh"] + told["battery_kwh"] + told["grid_kwh"] == pytest.approx(1.0, abs=0.02)


def test_the_plan_is_the_one_without_the_advice(monkeypatch) -> None:
    with_advice, result = planned(18, 50, RUN, price_fn=_dear_now)
    monkeypatch.setattr(appliance_advice.ApplianceAdvice, "appliance_plan_made", lambda *_args: None)
    monkeypatch.setattr(appliance_advice.ApplianceAdvice, "publish_appliance_advice", lambda *_args: None)
    without, other = planned(18, 50, RUN, price_fn=_dear_now)
    assert _plan_figures(with_advice) == _plan_figures(without)
    assert result.states["powerwall_action"] == other.states["powerwall_action"]
    assert result.attributes["powerwall_action"]["stored_kwh_value"] == other.attributes["powerwall_action"]["stored_kwh_value"]


def test_the_settings_change_the_advice_and_never_the_plan() -> None:
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)
    assert {"appliance_run_hours", "appliance_energy", "appliance_within_hours"} <= set(LIVE_SETTINGS)
    _again(engine)
    plan, made_of = engine.last_plan_hash, engine.appliance_plan
    told = _again(engine, {"appliance_energy": 3.0, "appliance_run_hours": 1.0, "appliance_within_hours": 2.0}).attributes["appliance_advice"]
    assert engine.last_plan_hash == plan and engine.appliance_plan is made_of
    assert (told["energy_kwh"], told["run_hours"], told["within_hours"]) == (3.0, 1.0, 2.0)
    late = _again(engine, {"appliance_run_hours": 5.0, "appliance_within_hours": 2.0})
    assert late.states["appliance_advice"] == "no_advice" and late.attributes["appliance_advice"]["reason"] == "window_too_short"
    # nothing of the last advice is left
    assert late.attributes["appliance_advice"]["cost_now"] is None and late.attributes["appliance_advice"]["best_start"] is None


def test_a_failed_calculation_is_no_advice(monkeypatch) -> None:
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)

    def broken(*_args, **_kwargs):
        raise ValueError("no plan")

    with monkeypatch.context() as patched:
        patched.setattr(engine, "cheap_grid_charge_hours", broken)
        result = _again(engine, force=True)
    assert result.states["appliance_advice"] == "no_advice" and result.attributes["appliance_advice"]["reason"] == "calculation_failed"
    assert real_cost(engine, at(0), 1.0, 1.0, None) == {"available": False, "reason": "calculation_failed"}
    assert _again(engine, force=True).states["appliance_advice"] != "no_advice"


def test_a_failure_of_the_advice_itself_takes_nothing_else_with_it(monkeypatch) -> None:
    def broken(*_args, **_kwargs):
        raise ValueError("no advice")

    monkeypatch.setattr(appliance_advice, "advise", broken)
    _, result = planned(18, 50, RUN, price_fn=_dear_now)
    assert result.states["appliance_advice"] == "no_advice" and result.attributes["appliance_advice"]["reason"] == "error"
    assert result.attributes["powerwall_action"]["calculation_ok"] is True


def test_an_unknown_battery_level_and_prices_from_the_history_are_no_advice() -> None:
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)
    engine.appliance_plan_made(None, object(), True, False)
    assert engine.appliance_plan_now() == (None, "no_level")
    engine.grid_price_cache["using_offline_prices"] = True
    engine.appliance_plan_made(None, object(), True, True)
    assert engine.appliance_plan_now() == (None, "no_real_prices")
    engine.appliance_plan_made(None, None, True, True)
    assert engine.appliance_plan_now() == (None, "no_prices")


def test_an_hour_later_without_a_new_plan_is_an_old_plan() -> None:
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(19, 30)), 50, RUN, price_fn=_dear_now)
    result = engine.run_job(snap, engine.publish_appliance_advice)
    assert result.attributes["appliance_advice"]["reason"] == "plan_old"


def test_no_energy_is_no_advice_until_the_user_has_given_it(monkeypatch) -> None:
    assert NUMBER_SETTINGS["appliance_energy"]["default"] == NUMBER_SETTINGS["appliance_energy"]["min"] == 0
    engine, result = planned(18, 50, {}, price_fn=_dear_now)
    told = result.attributes["appliance_advice"]
    assert _reason(result) == "not_set" and told["text"] == TEXTS["ui.appliance_advice.no_advice_not_set"] and told["cost_now"] is None
    # the action and the AI tool give the energy with the question
    now = datetime.datetime.combine(DAY, datetime.time(18, 30), tzinfo=engine.appliance_plan.tz)
    assert real_cost(engine, now, 2.0, 1.0, None)["available"] is True
    assert _reason(_again(engine)) is None


NOW = datetime.datetime.combine(DAY, datetime.time(18, 30), tzinfo=TZ)


def _blocked(engine, result, reason: str) -> None:
    """No advice on the sensor, and none from the action and the AI tool."""
    assert _reason(result) == reason
    told = result.attributes["appliance_advice"]
    assert told["text"] == TEXTS[f"ui.appliance_advice.no_advice_{reason}"] and told["battery_kwh"] is None
    assert real_cost(engine, NOW, 2.0, 1.0, None) == {"available": False, "reason": reason}


@pytest.mark.parametrize("temperature", ["60", "unavailable"])
def test_a_battery_stopped_by_its_temperature_covers_nothing(temperature: str) -> None:
    options = {"battery_temperature_entity_id": "sensor.temperature", "battery_temperature_min": 0, "battery_temperature_max": 50}
    engine, result = planned(18, 50, RUN, price_fn=_dear_now, options=options)
    _blocked(engine, result, "battery_stopped")  # (no state of the sensor)
    states = realistic_snapshot(engine.now(), 50).entity_states
    assert _reason(_again(engine, entity_states={**states, "sensor.temperature": "20"})) is None
    stopped = _again(engine, entity_states={**states, "sensor.temperature": temperature})
    assert stopped.states["powerwall_action"] == "battery_stopped"
    _blocked(engine, stopped, "battery_stopped")


def test_a_held_battery_covers_nothing_until_the_hold_is_over() -> None:
    engine, result = planned(18, 50, RUN, price_fn=_dear_now)
    assert result.states["powerwall_action"] == "discharge_allowed" and result.attributes["appliance_advice"]["battery_kwh"] is not None
    held = _again(engine, job=(engine.battery_hold_set, "degree_dealer.room", 10))  # at once, not with the next calculation
    assert held.states["powerwall_action"] == "force_solar_only_charging"
    _blocked(engine, held, "battery_held")
    _blocked(engine, _again(engine), "battery_held")
    assert _reason(_again(engine, job=(engine.battery_hold_set, "degree_dealer.room", 0))) is None
    # a hold that changes nothing now, but takes the battery from a later hour
    plan = engine.appliance_plan
    later = next(index for index, action in enumerate(plan.actions) if index and action == "discharge_allowed")
    engine.last_powerwall_action = engine._published_action = "force_solar_only_charging"
    engine._source_holds["degree_dealer.room"] = plan.starts[later]
    assert _again(engine, job=(engine._appliance_blocked,)).value is None  # over when the hour begins
    engine._source_holds["degree_dealer.room"] = plan.starts[later] + datetime.timedelta(minutes=5)
    assert _again(engine, job=(engine._appliance_blocked,)).value == "battery_held"


def test_no_advice_while_the_automation_is_tested_and_it_is_back_after_it() -> None:
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)
    _blocked(engine, _again(engine, job=(engine.automation_test_hold, "grid_charging", 120)), "automation_test")
    assert _reason(_again(engine, job=(engine.automation_test_release,))) is None


@pytest.mark.parametrize(("faults", "reason"), [
    ({"battery_not_following"}, "battery_not_following"), ({"plan_not_followed"}, "battery_not_following"),
    ({"automation_off"}, "battery_not_following"), ({"fuse_no_measurement"}, "battery_not_following"), ({"grid_off"}, "grid_off"),
])
def test_a_battery_that_does_not_do_what_the_plan_says_gives_no_advice(faults: set, reason: str) -> None:
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)
    before = _plan_figures(engine)
    _blocked(engine, _again(engine, battery_faults=frozenset(faults)), reason)
    assert _plan_figures(engine) == before  # only the advice reads it
    assert _reason(_again(engine)) is None


def test_no_advice_while_the_consumption_is_learned(monkeypatch) -> None:
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)
    monkeypatch.setattr(engine, "is_learning", lambda: True)
    _blocked(engine, _again(engine), "learning")
    # with neither sun nor battery the cost is the buy price: nothing of it is learned
    monkeypatch.setattr(engine, "is_powerwall_configured", lambda: False)
    assert engine._appliance_blocked() is None
    monkeypatch.setattr(engine, "is_solar_configured", lambda: True)
    assert engine._appliance_blocked() == "learning"


@pytest.mark.parametrize("fixed", [-1.0, 1.2])
def test_a_sell_price_is_a_forecast_when_the_market_price_is(fixed: float) -> None:
    """Also with a fixed solar sell price: sell_value() settles it against the market's price of the hour."""
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now, options={"production_price": fixed}, days=3)
    forecast = {slot.start.astimezone(TZ).date() - DAY: slot.forecast for slot in engine.appliance_plan.sell}
    assert forecast[datetime.timedelta(0)] is False and forecast[datetime.timedelta(days=1)] is False
    assert forecast[datetime.timedelta(days=2)] is True


def test_a_completed_price_of_now_is_a_known_price() -> None:
    """Energi Data Service without its tariffs: the hour has the spot price and the tariffs of the last complete read (":corrected")."""
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)
    for cache in (engine.grid_price_cache, engine.sell_price_cache):
        cache["sources"] = {start: str(source).replace(":real", ":corrected") for start, source in cache["sources"].items()}
    result = _again(engine, {"min_profit_per_kwh": 0.01}, force=True)
    assert any(str(source).endswith(":corrected") for source in engine.grid_price_cache["sources"].values())
    assert _reason(result) is None
    assert not engine.appliance_plan.buy[0].forecast and any(slot.forecast for slot in engine.appliance_plan.buy)
    # a price from the history is none
    engine.grid_price_cache["sources"] = dict.fromkeys(engine.grid_price_cache["sources"], "database")
    assert _reason(_again(engine, {"min_profit_per_kwh": 0.02}, force=True)) == "no_real_prices"


def test_the_last_plan_is_there_until_the_new_one_is_whole(monkeypatch) -> None:
    """The action and the AI tool read the snapshot from another thread: never a half made one, and never the old one after a failure."""
    engine, _ = planned(18, 50, RUN, price_fn=_dear_now)
    plan, seen, make = engine.appliance_plan, [], engine._appliance_plan

    def watched(*args):
        made_plan = make(*args)
        seen.append(engine.appliance_plan_now())
        return made_plan

    monkeypatch.setattr(engine, "_appliance_plan", watched)
    _again(engine, {"min_profit_per_kwh": 0.01}, force=True)
    assert seen == [(plan, None)] and engine.appliance_plan is not plan

    def broken(*_args):
        raise ValueError("no snapshot")

    monkeypatch.setattr(engine, "_appliance_plan", broken)
    _blocked(engine, _again(engine, {"min_profit_per_kwh": 0.02}, force=True), "error")


def test_an_advice_ends_when_the_data_for_a_calculation_is_missing() -> None:
    """Not first when it expires: the sensor says the same as the action."""
    engine, result = planned(18, 50, RUN, price_fn=_dear_now)
    assert result.states["appliance_advice"] in ("start_now", "wait")
    _blocked(engine, _again(engine, job=(engine.calculation_failed, "no data")), "calculation_failed")


def test_the_sentence_names_the_day_and_the_main_fuse() -> None:
    engine, _ = planned(18, 5, RUN, price_fn=_dear_now)
    plan, now = engine.appliance_plan, at(18.5, datetime.datetime.combine(DAY, datetime.time()))
    told = advise(plan, now, 2.0, 1.0, now + 24 * HOUR)
    figures = advice_figures(plan, told)
    for start, charging, words in ((now + 3 * HOUR, False, "Vent til 21:30 og spar"), (now + 10 * HOUR, True, "Vent til den 23/10 kl. 04:30 og spar")):
        text = engine._appliance_text(plan, {**told, "state": "wait", "best": replace(told["best"], start=start, charging=charging)}, figures)
        assert text.startswith(words) and (TEXTS["ui.appliance_advice.main_fuse"] in text) is charging


PANELS = {"production_entity_id": "sensor.solar", "hourly_service_entity_id": "weather.home"}


def test_daylight_without_a_forecast_of_the_sun_is_no_advice() -> None:
    """Noon, solar panels and neither a solar history nor a forecast: the plan counts no sun, and that is not known to be true."""
    engine, result = planned(12, 50, {**RUN, "solar_charging": True}, price_fn=_dear_now, options=PANELS)
    assert engine.is_solar_configured()
    told = result.attributes["appliance_advice"]
    assert result.states["appliance_advice"] == "no_advice" and told["reason"] == "no_solar_forecast", told
    _, off = planned(12, 50, {**RUN, "solar_charging": False}, price_fn=_dear_now, options=PANELS)
    assert off.attributes["appliance_advice"]["reason"] == "solar_not_planned"
    # after sunset the sun of now is known. An empty battery gives the run nothing tomorrow's sun could give back: only the starts in the
    # daylight of tomorrow are left out, and that is said
    _, night = planned(20, 5, {**RUN, "solar_charging": True}, price_fn=_dear_now, options=PANELS)
    told = night.attributes["appliance_advice"]
    assert night.states["appliance_advice"] != "no_advice" and told["all_starts_compared"] is False, told
    assert TEXTS["ui.appliance_advice.not_all_compared"] in told["text"]


def test_only_daylight_with_a_forecast_or_a_history_is_known(monkeypatch, caplog) -> None:
    engine, _ = planned(12, 50, {**RUN, "solar_charging": True}, price_fn=_dear_now, options=PANELS)
    hours = [hour(index, 1.0, start=datetime.datetime.combine(DAY, datetime.time())) for index in range(24)]
    sun = {"sunrise": datetime.datetime.combine(DAY, datetime.time(7, 30)), "sunset": datetime.datetime.combine(DAY, datetime.time(17, 30))}
    monkeypatch.setattr(engine, "get_sun_events", lambda _date=None: sun)
    monkeypatch.setattr(engine, "enabled", lambda _switch: True)
    monkeypatch.setattr(engine, "get_solar_kwh_forecast", lambda: {hours[10].timestamp: (1.0, 0.5)})
    monkeypatch.setattr(engine, "get_forecast", lambda date: {"condition": "sunny"} if date.hour in (11, 12) else None)
    monkeypatch.setattr(engine, "_database_solar", lambda _score, date: (0.0, 0.0, date.hour == 11))
    unknown, why = _again(engine, job=(engine._unknown_sun, hours)).value
    assert why == "no_solar_forecast"
    assert {timestamp.hour for timestamp in unknown} == {8, 9, 12, 13, 14, 15, 16}  # 10 has a row, 11 a history; 7 and 17 are not all daylight
    # without the house consumption the forecast is not made again. The plan has asked for it and warned already: no second warning
    states = {**realistic_snapshot(engine.now(), 50).entity_states, "sensor.consumption": "unavailable"}
    caplog.clear()
    unknown, _ = _again(engine, job=(engine._unknown_sun, hours), entity_states=states).value
    assert {timestamp.hour for timestamp in unknown} == set(range(8, 17))
    assert not caplog.records


@pytest.mark.parametrize("optimizer", [True, False])
def test_both_kinds_of_plan_can_be_asked(optimizer: bool) -> None:
    engine, result = planned(18, 60, {**RUN, "optimizer_control": optimizer}, price_fn=_dear_now, quarters=True)
    assert engine.appliance_plan.controls is optimizer
    assert result.states["appliance_advice"] in ("start_now", "wait"), result.attributes["appliance_advice"]
    assert len(engine.appliance_plan.buy) >= 4 * 24
    now = datetime.datetime.combine(DAY, datetime.time(18, 30), tzinfo=engine.appliance_plan.tz)
    answer = real_cost(engine, now, 2.0, 1.0, None)
    assert answer["available"] and answer["cost"] <= answer["cost_started_now"]


# --------------------------------------------------------------------------- #
# The entity, the action and the AI tool


async def test_the_sensor_expires_by_itself(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    monkeypatch.setattr(coordinator, "async_request_charge", lambda *_args, **_kwargs: None)
    assert hass.states.get(ADVICE) is not None
    for key, value in (("appliance_run_hours", 2), ("appliance_energy", 0), ("appliance_within_hours", 24)):
        assert float(hass.states.get(f"number.{PREFIX}_{key}").state) == value
    until = dt_util.utcnow() + datetime.timedelta(days=3)
    clock = [until - datetime.timedelta(minutes=10)]
    monkeypatch.setattr(BattMindLiveSensor, "_utcnow", staticmethod(lambda: clock[0]))
    coordinator.data["appliance_advice"] = "wait"
    coordinator.attributes["appliance_advice"] = {"valid_until": until.isoformat(), "text": "Wait"}
    async_dispatcher_send(hass, coordinator.signal, "appliance_advice")
    await hass.async_block_till_done()
    state = hass.states.get(ADVICE)
    assert state.state == "wait" and state.attributes["options"] == ["start_now", "wait", "no_advice"]
    assert "unit_of_measurement" not in state.attributes and "state_class" not in state.attributes
    clock[0] = until + datetime.timedelta(seconds=1)
    async_fire_time_changed(hass, until)
    await hass.async_block_till_done()
    assert hass.states.get(ADVICE).state == "unavailable"


async def test_the_snapshot_says_when_the_battery_does_not_follow(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """From the problem list (only what it shows, so not a repair the user ignores), and the grid-available sensor of the site."""
    coordinator = loaded_entry.runtime_data
    assert coordinator.battery_faults() == frozenset() and (await coordinator._async_snapshot()).battery_faults == frozenset()
    coordinator.problems.report("battery_not_following", True, 0.0)
    coordinator.problems.report("price_sensors", True, 0.0)
    assert coordinator.battery_faults() == frozenset()  # it waits for its delay
    coordinator.problems.evaluate(1000.0, True)
    assert (await coordinator._async_snapshot()).battery_faults == {"battery_not_following"}
    site = SimpleNamespace(runtime_data=SimpleNamespace(grid_off=True))
    monkeypatch.setattr(problems, "site_entry", lambda _hass: site)
    assert coordinator.battery_faults() == {"battery_not_following", "grid_off"}
    site.runtime_data.grid_off = False
    assert coordinator.battery_faults() == {"battery_not_following"}

    def broken(_hass):
        raise ValueError("no site")

    monkeypatch.setattr(problems, "site_entry", broken)
    assert coordinator.battery_faults() == {"unknown"}  # not known is not fine


async def test_the_action_gives_the_real_cost_only_with_an_energy(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    async def ask(**data):
        answer = await hass.services.async_call(
            DOMAIN, "cheapest_start", {"run_hours": 1.0, "within_hours": 6, **data}, blocking=True, return_response=True)
        return answer["batteries"][0]

    plain = await ask()
    assert "real_cost" not in plain
    told = await ask(energy_kwh=1.5)
    cost = told.pop("real_cost")
    assert told.keys() == plain.keys() and told["run_hours"] == plain["run_hours"]
    assert cost["energy_kwh"] == 1.5 and (cost["available"] or cost["reason"])

    def broken(*_args):
        raise ValueError("no cost")

    monkeypatch.setattr(llm_tools.tools, "real_cost", broken)
    failed = await ask(energy_kwh=1.5)
    assert failed["real_cost"] == {"energy_kwh": 1.5, "available": False, "reason": "error"} and failed["available"] == plain["available"]
    loaded_entry.runtime_data.attributes["powerwall_action"]["calculation_ok"] = False
    assert (await ask(energy_kwh=1.5))["real_cost"]["reason"] == "calculation_failed"


def test_the_question_refuses_an_impossible_energy() -> None:
    now = dt_util.utcnow()
    for energy in (0, -1, 51, "much", float("nan")):
        assert llm_tools.cheapest_start_request({"run_hours": 1.0, "energy_kwh": energy}, now, TZ) == (None, "invalid_energy_kwh")
    assert CHEAPEST_START_ERRORS["invalid_energy_kwh"] == "cheapest_start_energy"
    assert llm_tools.cheapest_start_request({"run_hours": 1.0}, now, TZ) == ({"run_hours": 1.0, "limit": None}, None)
