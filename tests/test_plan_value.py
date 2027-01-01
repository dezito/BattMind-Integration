"""Why the plan charges nothing from the grid on a day, and what a kWh in the battery is worth to it (engine/plan_value.py): both are
read off the optimiser's own tables and never change the plan."""
from __future__ import annotations

import datetime
import json
import random
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.battmind.engine import BattMindEngine, plan_value
from custom_components.battmind.engine.optimizer import (
    GRID_CHARGE_SWITCHES, GRID_CLOSED, RULE_SWITCHES, OptimizerConfig, OptimizerHour, optimize, optimize_per_day, optimize_with_rules,
)
from custom_components.battmind.engine.plan_value import (
    PlanRun, PlanValue, optimal_no_charge_reason, path_from, plan_path, rules_no_charge_reason, stored_kwh_value,
)
from custom_components.battmind.engine.planner.replay import ReplayInputs

from .test_engine import DAY, TEXTS, TZ
from .test_grid_hours import QUIET_ON, SPRING
from .test_planner_rules import _plan_figures, planned, realistic_snapshot

START = datetime.datetime(2027, 1, 10)
CFG = OptimizerConfig(battery_size=10.0, level_min=5.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.95, wear=0.1)
LANGUAGES = ("da", "de", "en", "es", "fi", "fr", "it", "nb", "nl", "pl", "sv", "uk")


def every_rule(_switch: str) -> bool:
    return True


def without(*switches: str):
    return lambda switch: switch not in switches


def hour(index: int, buy: float, use: float = 1.0, solar: float = 0.0, sell: float = 0.0, **fields) -> OptimizerHour:
    return OptimizerHour(START + datetime.timedelta(hours=index), buy, sell, use, solar, **fields)


def made(hours: list[OptimizerHour], level: float, cfg: OptimizerConfig = CFG, end_value: float = 0.0, enabled=every_rule, solve=optimize_with_rules) -> PlanRun:
    optimal, _ = solve(hours, level, cfg, end_value, enabled)
    return PlanRun(hours, level, cfg, optimal, ["discharge_allowed"] * len(hours), [None] * len(hours))


def reason(hours: list[OptimizerHour], level: float, cfg: OptimizerConfig = CFG, end_value: float = 0.0, enabled=every_rule, first: int = 0) -> dict:
    run = made(hours, level, cfg, end_value, enabled)
    assert "grid_charging" not in run.optimal.actions, "the scenario charges nothing"
    return optimal_no_charge_reason(run, list(range(first, len(hours))), enabled)


# --------------------------------------------------------------------------- #
# The tables of the plan followed again


def _random_hours(seed: int, count: int = 30) -> list[OptimizerHour]:
    rng = random.Random(seed)
    hours = []
    for index in range(count):
        buy = round(rng.uniform(0.2, 3.0), 2)
        solar = round(rng.uniform(0.5, 3.0), 2) if 10 <= index % 24 <= 14 and seed % 2 else 0.0
        hours.append(hour(index, buy, 0.0 if solar else round(rng.uniform(0.2, 2.0), 2), solar, round(buy - rng.uniform(0.1, 1.0), 2)))
    return hours


def _with_target(hours: list[OptimizerHour]) -> list[OptimizerHour]:
    return [replace(item, target=70.0) if index == 20 else item for index, item in enumerate(hours)]


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("mode", ["plain", "full charge", "target"])
def test_the_plan_followed_from_another_level_is_the_plan_the_optimiser_makes_there(mode: str, seed: int) -> None:
    hours, cfg = _random_hours(seed), replace(CFG, min_profit_per_kwh=0.1)
    if mode == "target":
        hours = _with_target(hours)
    if mode == "full charge":
        cfg = replace(cfg, full_deadline=START + datetime.timedelta(hours=25), full_level=100.0)
    first = optimize(hours, 50.0, cfg, 0.5)
    for level in (50.0, 40.0, 23.7, 90.0):
        fresh, again = optimize(hours, level, cfg, 0.5), optimize(hours, level, cfg, 0.5, first.reruns[0])
        assert (again.actions, again.limits, again.levels, again.total) == (fresh.actions, fresh.limits, fresh.levels, fresh.total)


@pytest.mark.parametrize("solve", [optimize_with_rules, optimize_per_day])
def test_the_path_of_the_plan_has_the_plans_own_cost_and_levels(solve) -> None:
    hours = _random_hours(3, 60)
    run = made(hours, 62.0, end_value=0.5, solve=solve)
    assert len(run.optimal.reruns) == (3 if solve is optimize_per_day else 1)
    for path in (plan_path(run.optimal, 62.0), path_from(run.optimal, 62.0, every_rule)):
        assert path.actions == run.optimal.actions
        assert path.levels == pytest.approx(run.optimal.levels, abs=0.06)  # the plan's are rounded
        assert path.money == pytest.approx(run.optimal.total, abs=0.02)
    fresh, _ = solve(hours, 52.0, CFG, 0.5, every_rule)
    assert path_from(run.optimal, 52.0, every_rule).actions == fresh.actions


def test_a_rule_that_is_off_is_never_used_from_another_level_either() -> None:
    def enabled(switch: str) -> bool:
        return switch not in GRID_CHARGE_SWITCHES

    hours = [hour(0, 0.2), hour(1, 3.0, 4.0), hour(2, 3.0, 4.0)]
    run = made(hours, 95.0, enabled=enabled)
    path = path_from(run.optimal, 20.0, enabled)
    assert path is not None and "grid_charging" not in path.actions
    assert path.money == pytest.approx(optimize_with_rules(hours, 20.0, CFG, 0.0, enabled)[0].total, abs=0.02)


# --------------------------------------------------------------------------- #
# What a kWh is worth


def test_a_kwh_is_worth_what_it_saves_after_loss_and_wear() -> None:
    # 3 kWh to use, all for the dear hours: the last kWh gives 0.95 kWh at 2.00, and 0.95 kWh of wear
    value, why = stored_kwh_value(made([hour(0, 2.0, 2.0), hour(1, 2.0, 2.0)], 35.0), every_rule)
    assert why is None and value == pytest.approx(0.95 * (2.0 - 0.1))


def test_a_kwh_is_worth_the_sale_it_makes() -> None:
    # nothing to cover in the house: what is sold counts at the sell value of the hour (negative prices and a fixed price are in it)
    value, _ = stored_kwh_value(made([hour(0, 2.0, 0.0, sell=1.2), hour(1, 2.0, 0.0, sell=0.3)], 35.0), every_rule)
    assert value == pytest.approx(0.95 * (1.2 - 0.1))


def test_a_kwh_is_worth_the_cheap_charge_it_spares() -> None:
    # one kWh less is charged again in the cheap hour before the dear ones, so it is not worth the dear price
    # (the charge has quarters of the power to choose between: 1 kWh in the battery each here. Uneven ones are in the test below)
    cfg = replace(CFG, max_charge=4.0 / 0.95)
    value, _ = stored_kwh_value(made([hour(0, 0.5, 0.0), hour(1, 3.0, 7.5 * 0.95 / 2), hour(2, 3.0, 7.5 * 0.95 / 2)], 50.0, cfg), every_rule)
    assert value == pytest.approx(0.5 / 0.95, abs=0.01)


def test_a_kwh_that_is_only_charged_in_other_quarters_is_not_called_unused() -> None:
    run = made([hour(0, 0.5, 0.0), hour(1, 3.0, 3.0), hour(2, 3.0, 3.0)], 50.0)  # quarters of 1.25 kWh: the plans end 0.19 kWh apart
    assert run.cfg.max_charge == 5.0
    plan, other = plan_path(run.optimal, 50.0), path_from(run.optimal, 40.0, every_rule)
    assert sum(flow["grid"] for flow in other.flows) > sum(flow["grid"] for flow in plan.flows) + 1.0
    assert stored_kwh_value(run, every_rule) == (None, "unknown")


def test_a_full_battery_has_a_value_and_it_may_be_negative() -> None:
    # the battery takes the room of sun that is sold at -1.00 instead
    value, why = stored_kwh_value(made([hour(0, 0.1, 0.0, 5.0, sell=-1.0), hour(1, 1.0, 20.0)], 100.0, replace(CFG, unsupported=frozenset({"force_discharge"}))), every_rule)
    assert why is None and value == pytest.approx(-1.0 / 0.95, abs=0.01)


def test_the_min_profit_is_no_money_in_the_value() -> None:
    hours = [hour(0, 2.0, 2.0), hour(1, 2.0, 2.0)]
    assert stored_kwh_value(made(hours, 35.0, replace(CFG, min_profit_per_kwh=0.5)), every_rule)[0] == pytest.approx(0.95 * 1.9)


def test_the_value_is_per_kwh_in_a_big_battery_too() -> None:
    big = replace(CFG, battery_size=100.0, max_charge=50.0, max_discharge=50.0)
    assert stored_kwh_value(made([hour(0, 2.0, 20.0), hour(1, 2.0, 20.0)], 35.0, big), every_rule)[0] == pytest.approx(0.95 * 1.9)


@pytest.mark.parametrize(("hours", "level", "why"), [
    ([hour(0, 2.0, 2.0)], 14.0, "empty"),  # 0.9 kWh over the minimum
    ([hour(0, 2.0, 2.0)], 5.0, "empty"),
    ([hour(0, 2.0, 1.0), hour(1, 2.0, 1.0)], 90.0, "end"),  # the house uses 2 kWh: the last one is still there at the end
])
def test_an_empty_battery_and_a_kwh_the_plan_never_uses_have_no_value(hours, level, why) -> None:
    assert stored_kwh_value(made(hours, level, end_value=0.5), every_rule) == (None, why)


def test_a_price_that_is_missing_gives_no_value_only_where_the_kwh_depends_on_it() -> None:
    hours = [hour(0, 2.0, 2.0, priced=False), hour(1, 2.1, 2.0)]
    assert stored_kwh_value(made(hours, 35.0), every_rule) == (None, "no_prices")
    hours = [hour(0, 2.0, 2.0), hour(1, 0.1, 1.0, priced=False)]
    assert stored_kwh_value(made(hours, 25.0), every_rule)[1] is None
    sold = [hour(0, 2.0, 0.0, sell=1.2)]
    assert stored_kwh_value(made(sold, 35.0), every_rule, {START}) == (None, "no_prices")  # no sell price of its own
    assert stored_kwh_value(made(sold, 35.0), every_rule, {START + datetime.timedelta(hours=1)})[1] is None


def test_without_tables_a_battery_size_or_a_plan_that_keeps_to_the_rules_the_value_is_unknown(monkeypatch) -> None:
    run = made([hour(0, 2.0, 2.0)], 35.0)
    assert stored_kwh_value(replace(run, cfg=replace(CFG, battery_size=0.0)), every_rule) == (None, "unknown")
    assert stored_kwh_value(replace(run, optimal=replace(run.optimal, solved=None)), every_rule) == (None, "unknown")
    monkeypatch.setattr(plan_value, "path_from", lambda *args: None)
    assert stored_kwh_value(run, every_rule) == (None, "unknown")


# --------------------------------------------------------------------------- #
# Why nothing is charged


def test_the_price_reason_has_the_numbers_of_the_plan() -> None:
    """1.00 in the best hour: 1.00 / 0.95² + 0.10 wear + 0.20 min. profit = 1.408 is needed, and the dear hour pays 1.30."""
    told = reason([hour(0, 1.1), hour(1, 1.0), hour(2, 1.3, 2.0)], 5.0, replace(CFG, min_profit_per_kwh=0.2))
    need = 1.0 / 0.95**2 + 0.1 + 0.2
    assert told["code"] == "price" and told["time"] == START + datetime.timedelta(hours=1) and told["buy"] == 1.0
    assert (told["need"], told["worth"], told["missing"]) == pytest.approx((need, 1.3, need - 1.3), abs=0.002)


def test_the_plan_charges_as_soon_as_the_price_pays_what_the_reason_says_it_needs() -> None:
    def dear(price: float) -> list[OptimizerHour]:
        return [hour(0, 1.0, 0.0), hour(1, price, 2.0)]

    need = reason(dear(1.1), 5.0)["need"]
    assert "grid_charging" not in made(dear(need - 0.02), 5.0).optimal.actions
    assert "grid_charging" in made(dear(need + 0.02), 5.0).optimal.actions


def test_a_sale_counts_as_what_the_kwh_is_worth() -> None:
    told = reason([hour(0, 1.0, 0.0), hour(1, 1.0, 0.0, sell=1.1)], 5.0)
    assert told["code"] == "price" and told["worth"] == pytest.approx(1.1, abs=0.002)


def test_a_full_battery_has_no_room() -> None:
    assert reason([hour(0, 0.5, 0.0), hour(1, 0.6, 0.0)], 100.0, end_value=0.4) == {"code": "full"}


def test_the_sun_that_fills_the_battery_is_the_reason() -> None:
    assert reason([hour(0, 0.5, 0.0), *[hour(index, 2.0, 0.0, 6.0) for index in (1, 2, 3)], hour(4, 3.0, 5.0), hour(5, 3.0, 5.0)], 5.0)["code"] == "sun"


@pytest.mark.parametrize(("solar", "code"), [(0.0, "covered"), (1.0, "covered_solar")])
def test_a_need_that_is_covered_until_the_plan_ends(solar: float, code: str) -> None:
    hours = [hour(0, 1.0), hour(1, 1.0, 0.0 if solar else 1.0, solar), hour(2, 3.0)]
    assert reason(hours, 80.0, end_value=0.3) == {"code": code, "until": START + datetime.timedelta(hours=3)}


def test_a_cheaper_charge_on_another_day_names_both_hours_and_prices() -> None:
    hours = [hour(0, 1.0, 0.0), hour(1, 0.4, 0.0), hour(2, 3.0, 4.0)]
    run = made(hours, 5.0)
    assert run.optimal.actions == ["discharge_allowed", "grid_charging", "discharge_allowed"]
    told = optimal_no_charge_reason(run, [0], every_rule)  # the day is the first hour only
    assert told == {"code": "later", "time": START, "buy": 1.0, "when": START + datetime.timedelta(hours=1), "later": 0.4}


def test_closed_hours_are_the_reason_when_a_charge_in_them_had_paid() -> None:
    assert reason([hour(0, 0.2, 0.0, grid=GRID_CLOSED), hour(1, 3.0, 4.0)], 5.0) == {"code": "closed"}
    # an open hour that lacks the price does not hide it
    assert reason([hour(0, 0.2, 0.0, grid=GRID_CLOSED), hour(1, 2.9, 0.0), hour(2, 3.0, 4.0)], 5.0) == {"code": "closed"}
    # and a closed hour that would not have paid is no reason
    assert reason([hour(0, 1.2, 0.0, grid=GRID_CLOSED), hour(1, 1.2, 0.0), hour(2, 1.3, 4.0)], 5.0)["code"] == "price"


def test_closed_hours_that_would_not_have_paid_either_leave_the_price_as_the_reason() -> None:
    # more closed hours than are tried, all cheaper than the open one
    shut = [hour(index, 1.2, 0.0, grid=GRID_CLOSED) for index in range(10)]
    told = reason([*shut, hour(10, 1.25, 0.0), hour(11, 1.3, 4.0)], 5.0)
    assert told["code"] == "price" and told["buy"] == 1.25  # the best hour it may use
    told = reason([*shut, hour(10, 1.3, 4.0, grid=GRID_CLOSED)], 5.0)  # none is open: opening them would not help
    assert told["code"] == "price" and told["buy"] == 1.2
    told = rules_no_charge_reason(made([*shut, hour(10, 1.3, 4.0, grid=GRID_CLOSED)], 5.0), list(range(11)), {}, {})
    assert told["code"] == "price" and told["buy"] == 1.2


def test_a_switched_off_rule_is_the_reason_when_a_charge_had_paid() -> None:
    # only buying to sell is on: the rules that charge for the house are off
    assert reason([hour(0, 0.2, 0.0), hour(1, 3.0, 4.0)], 5.0, enabled=without(*RULE_SWITCHES["cheapest_hour_fill_planner"])) == {"code": "rule_off"}


def _to_sell(sell: float = 1.5) -> list[OptimizerHour]:
    """Nothing is used in the house: a charge at 1.00 has to be worth 1.21, and the last hour sells."""
    return [*[hour(index, 1.0, 0.0, sell=0.1) for index in range(5)], hour(5, 1.5, 0.0, sell=sell)]


def test_a_limit_on_the_sale_is_named_and_not_the_price() -> None:
    sale = {"when": START + datetime.timedelta(hours=5), "sell": 1.5}
    low = replace(CFG, min_total_profit=2.0)  # 5 kWh earn 1.46
    assert "grid_charging" in made(_to_sell(), 5.0, end_value=0.93).optimal.actions
    assert reason(_to_sell(), 5.0, low, 0.93) == {"code": "sale_profit", **sale}
    assert reason(_to_sell(), 5.0, CFG, 0.93, without("grid_charge_to_sell")) == {"code": "sale_off", **sale}
    # a sale that would not have paid leaves the price
    assert reason(_to_sell(1.15), 5.0, low, 0.93)["code"] == "price"


def test_a_sale_that_something_else_keeps_out_is_unknown() -> None:
    excluded = [*_to_sell()[:-1], replace(_to_sell()[-1], can_sell=False)]
    assert reason(excluded, 5.0, CFG, 0.93) == {"code": "unknown"}
    assert reason(excluded, 5.0, replace(CFG, min_total_profit=2.0), 0.93) == {"code": "unknown"}
    assert reason(_to_sell(), 5.0, replace(CFG, min_sell_kwh=50.0), 0.93) == {"code": "unknown"}
    # two limits: taking one of them away does not help
    assert reason(_to_sell(), 5.0, replace(CFG, min_total_profit=2.0), 0.93, without("grid_charge_to_sell")) == {"code": "unknown"}


def test_covered_is_not_said_when_the_plan_still_charges_later() -> None:
    day = datetime.timedelta(days=1)
    hours = [hour(0, 1.0), hour(1, 1.0), replace(hour(2, -0.5, 0.0), timestamp=START + day), replace(hour(3, 1.0), timestamp=START + day)]
    run = made(hours, 80.0, end_value=0.3)
    assert run.optimal.actions[2] == "grid_charging"  # paid to charge, with nothing used in the house in that hour
    assert optimal_no_charge_reason(run, [0, 1], every_rule)["code"] not in ("covered", "covered_solar")


def test_the_price_needed_is_that_of_the_best_charge_rate() -> None:
    """A measured curve: 80 % at a quarter of the power, 95 % at full power."""
    cfg = replace(CFG, charge_efficiency_curve=((1250.0, 0.80), (5000.0, 0.95)))

    def dear(price: float) -> list[OptimizerHour]:
        return [hour(0, 1.0, 0.0), hour(1, price, 4.9)]

    told = reason(dear(1.15), 5.0, cfg)
    assert told["code"] == "price" and told["need"] == pytest.approx(1.0 / 0.95**2 + 0.1)
    assert "grid_charging" not in made(dear(told["need"] - 0.02), 5.0, cfg).optimal.actions
    assert "grid_charging" in made(dear(told["need"] + 0.02), 5.0, cfg).optimal.actions


def test_a_discharging_curve_counts_what_really_comes_out() -> None:
    cfg = replace(CFG, discharge_efficiency_curve=((1000.0, 0.80), (5000.0, 0.95)))
    told = reason([hour(0, 1.0, 0.0), hour(1, 1.2, 0.9), hour(2, 1.2, 0.9)], 5.0, cfg)
    assert told["code"] == "price" and told["need"] == pytest.approx(1.0 / (0.95 * 0.80) + 0.1, abs=0.01)


def test_what_can_not_be_told_is_unknown(monkeypatch) -> None:
    hours = [hour(0, 1.0, 0.0), hour(1, 1.1, 4.0)]
    run = made(hours, 5.0)
    with monkeypatch.context() as patch:
        patch.setattr(plan_value, "_tries", lambda *args: [])  # no charge can be tried
        assert optimal_no_charge_reason(run, [0, 1], every_rule) == {"code": "unknown"}
    tries = plan_value._tries
    with monkeypatch.context() as patch:  # a charge as good as none: then the price does not keep it out
        patch.setattr(plan_value, "_tries", lambda *args: [replace(item, missing=0.0) for item in tries(*args)])
        assert optimal_no_charge_reason(run, [0, 1], every_rule) == {"code": "unknown"}


def test_the_rules_give_only_reasons_that_are_sure() -> None:
    run = made([hour(0, 1.0, 0.0), hour(1, 1.1, 4.0)], 5.0)
    told = rules_no_charge_reason(run, [0, 1], {}, {})
    need = 1.0 / 0.95**2 + 0.1
    assert told["code"] == "price" and (told["need"], told["worth"]) == pytest.approx((need, 1.1))
    # the cheapest quarter of the hour and the dearest sale count: with them it could pay, so the price is not the reason
    assert rules_no_charge_reason(run, [0, 1], {START: 0.5}, {}) == {"code": "unknown"}
    assert rules_no_charge_reason(run, [0, 1], {}, {START + datetime.timedelta(hours=1): 2.0}) == {"code": "unknown"}
    assert rules_no_charge_reason(made([hour(0, 1.0), hour(1, 3.0)], 80.0), [0, 1], {}, {})["code"] == "covered"
    assert rules_no_charge_reason(made([hour(0, 1.0, 0.0)], 100.0), [0], {}, {}) == {"code": "full"}


def test_the_rules_name_closed_hours_only_when_the_charge_would_have_spared_a_purchase() -> None:
    shut = [hour(0, 0.2, 0.0, grid=GRID_CLOSED), hour(1, 2.9, 0.0), hour(2, 3.0, 4.0)]
    assert rules_no_charge_reason(made(shut, 5.0), [0, 1, 2], {}, {}) == {"code": "closed"}
    assert rules_no_charge_reason(made(shut, 5.0), [0, 1, 2], {}, {}, for_house=False) == {"code": "unknown"}
    # the battery has the energy for the dear hour already: what is bought is the cheap hour it is held in
    covered = [hour(0, 0.2, 0.0, grid=GRID_CLOSED), hour(1, 0.3), hour(2, 3.0)]
    run = replace(made(covered, 80.0), rule_actions=["discharge_allowed", "force_solar_only_charging", "discharge_allowed"])
    assert rules_no_charge_reason(run, [0, 1, 2], {}, {}) == {"code": "unknown"}
    # the energy would be used in a cheap hour first
    between = [hour(0, 0.5, 0.0, grid=GRID_CLOSED), hour(1, 0.55, 3.0), hour(2, 3.0, 4.0)]
    assert rules_no_charge_reason(made(between, 5.0), [0, 1, 2], {}, {}) == {"code": "unknown"}


@pytest.mark.parametrize(("closed", "code"), [(14, "unknown"), (17, "unknown"), (18, "closed"), (23, "closed")])
def test_a_closed_hour_before_the_rules_charge_for_the_day_is_not_the_reason(closed: int, code: str) -> None:
    """The only purchase is at 19 tomorrow: the rules charge for that day from 18 the evening before (charging_window)."""
    hours = [
        hour(index, 0.2 if index == closed else 2.9, 3.0 if index == 43 else 0.0, **({"grid": GRID_CLOSED} if index == closed else {}))
        for index in range(closed, 44)
    ]
    assert rules_no_charge_reason(made(hours, 5.0), list(range(24 - closed)), {}, {}) == {"code": code}


def test_the_kept_tables_share_their_actions() -> None:
    """The tables of every round are kept until the plan is explained: an action of its own per level and hour would take many MB."""
    run = made(_random_hours(1), 50.0)
    choice = run.optimal.reruns[0].tables.choice
    assert len({id(option) for layer in choice for option in layer}) <= 20


# --------------------------------------------------------------------------- #
# Many plans


def _scenario(seed: int) -> tuple[list[OptimizerHour], float, OptimizerConfig, float, tuple[str, ...], bool]:
    """(hours, level, config, end value, rules that are off, a plan per day): with the limits and measurements a plan can have."""
    rng = random.Random(seed)
    count = rng.choice((16, 22, 30))
    base, spread, tariff = rng.uniform(0.3, 1.5), rng.choice((0.1, 0.5, 1.5, 2.5)), rng.choice((0.1, 0.5, 0.9))
    cheaper = rng.choice((0.0, 0.0, 0.5, 0.9)) * base  # after midnight: a charge that waits for it
    sunny, closed, excluded = rng.random() < 0.5, rng.random() < 0.2, rng.random() < 0.2
    storm = rng.randrange(5, count) if rng.random() < 0.3 else None
    hours = []
    for index in range(count):
        clock = (index + 6) % 24
        buy = round(base + spread * (1.0 if 17 <= clock <= 20 else 0.5 if 7 <= clock <= 9 else 0.0) + rng.uniform(-0.1, 0.1) - (1.2 if rng.random() < 0.04 else 0.0)
                    - (cheaper if index >= 18 else 0.0), 3)
        solar = round(rng.uniform(0.5, 5.0), 2) if sunny and 9 <= clock <= 14 else 0.0
        hours.append(replace(
            hour(index + 6, buy, 0.0 if solar else round(rng.uniform(0.0, 1.8), 2), solar, round(buy - tariff, 3)),
            grid=GRID_CLOSED if closed and clock < 6 else "", can_sell=not (excluded and clock in (18, 19)),
            floor=60.0 if storm is not None and storm <= index < storm + 4 else None,
            floor_ahead=60.0 if storm is not None and index < storm + 4 else None,
        ))
    extra: dict = {}
    if rng.random() < 0.35:
        before = ((START, 15.0), (START - datetime.timedelta(hours=12), 20.0))
        extra.update(max_age_hours=float(rng.choice((6, 12, 24))), charged_before=before, unaged=10.0)
    if rng.random() < 0.3:
        extra.update(standby_drain=0.05)
    if rng.random() < 0.3:
        extra.update(charge_taper=((0.0, 5.0), (80.0, 2.5), (95.0, 1.0)))
    if rng.random() < 0.3:
        extra.update(discharge_taper=((5.0, 1.5), (15.0, 5.0)))
    if rng.random() < 0.3:
        extra.update(charge_efficiency_curve=((500.0, 0.8), (2500.0, 0.93), (5000.0, 0.96)))
    if rng.random() < 0.3:
        extra.update(discharge_efficiency_curve=((300.0, 0.82), (2500.0, 0.95), (5000.0, 0.96)))
    if rng.random() < 0.15:
        extra.update(full_deadline=hours[-4].timestamp, full_level=99.0)
    cfg = replace(
        CFG, wear=rng.choice((0.0, 0.1, 0.4)), min_profit_per_kwh=rng.choice((0.0, 0.0, 0.2)), min_total_profit=rng.choice((0.0, 0.0, 1.0)),
        min_sell_kwh=rng.choice((0.0, 0.5)), usage_reserve=rng.choice((0.0, 20.0)), step=2.5, **extra,
    )
    off = rng.choice(((), (), ("grid_charge_to_sell",), RULE_SWITCHES["cheapest_hour_fill_planner"], RULE_SWITCHES["most_profit"], ("only_discharge_on_profit",)))
    return hours, rng.choice((5.0, 17.3, 40.0, 62.5, 90.0, 100.0)), cfg, 0.9 * base, off, rng.random() < 0.2


@pytest.mark.parametrize("seeds", [range(start, start + 8) for start in range(0, 48, 8)], ids=lambda seeds: f"{seeds[0]}-{seeds[-1]}")
def test_in_many_plans_the_reason_and_the_value_agree_with_the_plan(seeds: range) -> None:
    seen: list = []
    for seed in seeds:
        hours, level, cfg, end_value, off, per_day = _scenario(seed)
        enabled, solve = without(*off), optimize_per_day if per_day else optimize_with_rules
        run = made(hours, level, cfg, end_value, enabled, solve)
        optimal = run.optimal
        before = repr((optimal, [vars(item) for item in hours]))
        value, why = stored_kwh_value(run, enabled)
        days: dict = {}
        for index, item in enumerate(hours):
            days.setdefault(item.timestamp.date(), []).append(index)
        for indices in days.values():
            if any(optimal.grid_kwh[index] >= 0.1 for index in indices):
                continue
            told = optimal_no_charge_reason(run, indices, enabled)
            seen.append(told["code"])
            if told["code"] == "later":
                other = next(index for index, item in enumerate(hours) if item.timestamp == told["when"])
                assert optimal.actions[other] == "grid_charging" and optimal.grid_kwh[other] >= 0.1 and hours[other].buy == told["later"], seed
            if told["code"].startswith("covered"):
                assert sum(optimal.grid_kwh[indices[0]:]) < 0.1, seed
            if told["code"] == "price":
                later = [item.sell for item in hours if item.timestamp > told["time"]]
                assert told["missing"] > 0.0 and max(later, default=0.0) <= told["need"] + 1e-6, seed
        assert repr((optimal, [vars(item) for item in hours])) == before, seed  # explaining it changes nothing in the plan
        assert repr(made(_scenario(seed)[0], level, cfg, end_value, enabled, solve).optimal) == repr(optimal), seed
        seen.append(why)
        if value is not None:
            other, _ = solve(_scenario(seed)[0], level - 10.0, cfg, end_value, enabled)
            assert value == pytest.approx(other.total - optimal.total, abs=0.03), seed  # (the totals are sums of rounded costs)
    assert None in seen and {"price", "covered", "covered_solar", "later", "sun"} & set(seen)  # not only "unknown"


def test_every_later_charge_that_is_named_is_one_the_plan_makes() -> None:
    found = 0
    for seed in range(40):
        rng = random.Random(seed)
        # the evening of today, a cheaper night, and a dear morning
        today = [hour(index, round(rng.uniform(0.9, 1.3), 3), round(rng.uniform(0.0, 0.6), 2)) for index in range(18, 24)]
        night = [hour(index, round(rng.uniform(0.3, 0.9), 3), 0.3) for index in range(24, 30)]
        morning = [hour(index, round(rng.uniform(1.5, 3.0), 3), round(rng.uniform(1.0, 3.0), 2)) for index in range(30, 36)]
        hours = [*today, *night, *morning]
        run = made(hours, rng.choice((10.0, 30.0, 50.0)), replace(CFG, step=2.5, min_profit_per_kwh=rng.choice((0.0, 0.2))))
        if "grid_charging" in run.optimal.actions[:6]:
            continue
        told = optimal_no_charge_reason(run, list(range(6)), every_rule)
        if told["code"] == "later":
            found += 1
            index = next(index for index, item in enumerate(hours) if item.timestamp == told["when"])
            assert index >= 6 and run.optimal.actions[index] == "grid_charging" and run.optimal.grid_kwh[index] >= 0.1, seed
            assert told["later"] == hours[index].buy < told["buy"], seed
    assert found >= 10


# --------------------------------------------------------------------------- #
# In the engine


def flat(_ts: datetime.datetime) -> float:
    return 1.0


def texts_of(engine) -> dict[int, str]:
    return {day: engine.plan[day].get("charging_sessions_empty") for day in engine.plan if isinstance(day, int)}


def text(code: str) -> str:
    """The start of the text, up to its first figure."""
    return TEXTS[f"ui.reason.no_charge.{code}"].split("{")[0]


@pytest.mark.parametrize("optimizer", [True, False])
def test_a_day_without_a_charge_says_why_in_the_overview(optimizer: bool) -> None:
    engine, result = planned(14, 20, {"optimizer_control": optimizer}, days=2, price_fn=flat)
    today, tomorrow = texts_of(engine)[0], texts_of(engine)[1]
    assert today.startswith(text("lead_today") + text("price")) and tomorrow.startswith(text("lead_day") + text("price"))
    assert "1.00" in today and "1.21" in today  # the buy price, and 1 / 0.9 + 0.10 wear
    assert today in engine.last_overview and tomorrow in engine.last_overview
    stored = result.attributes["powerwall_action"]["stored_kwh_value"]
    assert (stored["value"] is not None) is optimizer and stored["reason"] == (None if optimizer else "rules")


def test_a_day_with_a_charge_has_no_reason() -> None:
    engine, _ = planned(0, 20, {"optimizer_control": True}, days=2)
    charged = [day for day in texts_of(engine) if engine.plan[day]["charging_sessions"]]
    assert charged and not any(texts_of(engine)[day] for day in charged)


@pytest.mark.parametrize(("settings", "options", "code"), [
    (dict.fromkeys(GRID_CHARGE_SWITCHES, False), None, "switch_off"),
    ({**QUIET_ON, "quiet_hours_start": "00:00", "quiet_hours_end": "23:59"}, None, "closed"),
])
@pytest.mark.parametrize("optimizer", [True, False])
def test_what_the_user_has_chosen_is_named(settings, options, code, optimizer) -> None:
    def night(ts: datetime.datetime) -> float:
        return 0.2 if ts.hour < 6 else 3.0

    engine, _ = planned(0, 20, {"optimizer_control": optimizer, **settings}, days=2, price_fn=night, options=options)
    if code == "closed" and not optimizer:
        code = "unknown"  # the rules hold what is in the battery all day by themselves: it is not sure that they had charged
    assert texts_of(engine)[0].startswith(text("lead_today") + text(code))


def test_a_battery_that_can_not_be_charged_from_the_grid(monkeypatch) -> None:
    engine, _ = planned(14, 30, {"optimizer_control": True}, days=2, price_fn=flat)
    monkeypatch.setattr(engine, "supported_action", lambda action: "discharge_allowed" if action == "grid_charging" else action)
    assert engine._no_charge_reason(None, None, True, True, 0) == {"code": "unsupported"}
    monkeypatch.setattr(engine, "is_powerwall_configured", lambda: False)
    assert engine._no_charge_reason(None, None, True, True, 0) is None


class _Ctx:
    """The parts of the plan context _no_charge_reason() reads, for a day with prices in the given hours."""

    def __init__(self, day: datetime.date, priced: range) -> None:
        start = datetime.datetime.combine(day, datetime.time())
        self.charging_plan = {number: {"start_of_day": start, "battery_level_flow": dict.fromkeys(range(24), [])} for number in (0, 1, 2)}
        self.grid_prices = {start.replace(hour=clock): 1.0 for clock in priced}


def test_missing_prices_and_an_unknown_level_are_said_and_never_filled_in() -> None:
    engine, _ = planned(14, 30, {"optimizer_control": True}, days=2, price_fn=flat)
    engine._snap = SimpleNamespace(tz=TZ, settings={})
    nothing = _Ctx(DAY, range(0))
    assert engine._no_charge_reason(nothing, None, True, True, 1) == {"code": "no_prices"}
    assert engine._no_charge_reason(nothing, None, True, True, 2) is None  # a day that has no prices yet
    some = _Ctx(START.date(), range(2))
    assert engine._no_charge_reason(some, None, True, False, 0) == {"code": "no_level"}
    assert engine._no_charge_reason(some, None, True, True, 0) == {"code": "unknown"}  # no plan to ask
    run = made([hour(0, 1.0, 0.0), hour(1, 1.1, 4.0)], 5.0)
    told = engine._no_charge_reason(some, run, True, True, 0)
    assert told["code"] == "price" and told["unpriced"] == 22


def test_the_hour_missing_at_the_change_to_summer_time_is_no_missing_price() -> None:
    engine, _ = planned(14, 30, {"optimizer_control": True}, days=2, price_fn=flat)
    engine._snap = SimpleNamespace(tz=TZ, settings={})
    ctx = _Ctx(SPRING, range(24))
    missing = datetime.datetime.combine(SPRING, datetime.time(2))
    del ctx.grid_prices[missing]
    run = made([replace(hour(0, 1.0, 0.0), timestamp=missing - datetime.timedelta(hours=1)), replace(hour(0, 1.1, 4.0), timestamp=missing + datetime.timedelta(hours=1))], 5.0)
    assert engine._no_charge_reason(ctx, run, True, True, 0)["unpriced"] == 0


def test_an_unknown_level_gives_no_value(monkeypatch) -> None:
    monkeypatch.setattr(BattMindEngine, "get_battery_level_or_none", lambda self, stale_ok=True: None)
    engine, result = planned(14, 30, {"optimizer_control": True}, days=2, price_fn=flat)
    stored = result.attributes["powerwall_action"]["stored_kwh_value"]
    assert stored["value"] is None and stored["reason"] == "no_level"
    assert texts_of(engine)[0].startswith(text("lead_today") + text("no_level"))


def test_the_plan_is_the_same_without_the_reasons_and_the_value(monkeypatch) -> None:
    def plan_of(engine) -> tuple:
        return _plan_figures(engine), engine.optimizer_shadow["hours"], engine.optimizer_shadow["optimal"]

    settings = {"optimizer_control": True}
    engine, _ = planned(14, 70, settings, solar=True, days=2)
    whole = plan_of(engine)
    assert any(texts_of(engine).values()) and engine.stored_value["value"] is not None

    monkeypatch.setattr(plan_value, "stored_kwh_value", lambda *args: 1 / 0)
    monkeypatch.setattr(plan_value, "optimal_no_charge_reason", lambda *args: 1 / 0)
    failing, result = planned(14, 70, settings, solar=True, days=2)
    assert plan_of(failing) == whole  # applied in full, with no reason and an unknown value
    assert not any(texts_of(failing).values())
    assert result.attributes["powerwall_action"]["stored_kwh_value"] == {"value": None, "cost": None, "reason": "unknown", "kwh": None}

    monkeypatch.setattr(PlanValue, "explain_plan", lambda self, ctx, days: None)
    without, _ = planned(14, 70, settings, solar=True, days=2)
    assert plan_of(without) == whole


def test_the_what_if_replay_makes_no_reasons() -> None:
    replay = object.__new__(type("Replay", (ReplayInputs,), {}))
    replay.plan_run = object()
    replay.explain_plan(None, [0])
    assert replay.plan_run is None


@pytest.mark.parametrize(("stored", "parts"), [
    ({"value": 1.5, "cost": 0.8, "reason": None}, ("**1.50 kr/kWh**", "**0.80 kr/kWh**", "har kostet")),
    ({"value": 0.0, "cost": None, "reason": None}, ("**0.00 kr/kWh**",)),
    ({"value": None, "cost": 0.8, "reason": "empty", "kwh": 1.0}, ("–", "under 1 kWh")),
    ({"value": None, "cost": 0.8, "reason": "empty", "kwh": 1.6}, ("–", "under 1.6 kWh")),
    ({"value": float("nan"), "cost": None, "reason": None}, ("–", "kan ikke siges sikkert")),
])
def test_the_row_in_the_battery_level_costs(stored: dict, parts: tuple) -> None:
    engine, _ = planned(14, 30, {"optimizer_control": True}, days=2, price_fn=flat)
    engine.stored_value = stored
    row, = engine._stored_value_row()
    assert row.startswith(plan_value.STORED_VALUE_ROW) and all(part in row for part in parts)
    assert "nan" not in row and row.count("|") == 3
    engine.stored_value = None
    assert engine._stored_value_row() == []


def test_the_step_of_a_big_battery_is_what_empty_says() -> None:
    assert plan_value.value_step(CFG) == 1.0 and plan_value.value_step(replace(CFG, battery_size=80.0)) == 1.6


@pytest.fixture
def energy_with_a_cost(monkeypatch):
    """6 kWh in the battery at 1.00: the table with the value is only shown with energy in it."""
    original = BattMindEngine.current_battery_level_expenses

    def expenses(self):
        original(self)
        self.battery_expenses.update(kwh=6.0, percentage=60.0, unit=1.0, cost=6.0)
        return self.battery_expenses

    monkeypatch.setattr(BattMindEngine, "current_battery_level_expenses", expenses)


def _value_shown(engine) -> str:
    row, = [line for line in engine.last_overview.split("\n") if line.startswith(plan_value.STORED_VALUE_ROW)]
    return row


def _run_again(engine, job, prepare=None):
    now = datetime.datetime.combine(DAY, datetime.time(14, 30))
    snap = realistic_snapshot(now, 60, {"optimizer_control": True})
    if prepare:
        prepare(snap)
    return engine.run_job(snap, job)


def test_a_failed_calculation_takes_the_old_value_away_and_the_same_plan_brings_it_back(monkeypatch, energy_with_a_cost) -> None:
    engine, _ = planned(14, 60, {"optimizer_control": True}, days=2)
    known, row, history = engine.stored_value, _value_shown(engine), engine.last_overview
    assert known["value"] is not None and f"{known['value']:.2f}" in row and "1.05" in row  # 1.00 with the charging loss
    with monkeypatch.context() as patch:
        patch.setattr(engine, "cheap_grid_charge_hours", lambda **kwargs: 1 / 0)
        failed = _run_again(engine, engine.charge_if_needed)
    told = failed.attributes["powerwall_action"]["stored_kwh_value"]
    assert told["value"] is None and told["cost"] is None and told["reason"] == "unknown"
    assert "kan ikke siges sikkert" in _value_shown(engine)
    assert _value_shown(engine) in failed.attributes["overview"]["overview"]
    assert engine.last_overview.replace(_value_shown(engine), row) == history  # nothing else in the overview
    again = _run_again(engine, engine.charge_if_needed)
    assert again.error is None and engine.last_overview == history
    assert again.attributes["powerwall_action"]["stored_kwh_value"] == known


def test_without_prices_the_sensor_and_the_overview_say_the_same(monkeypatch, energy_with_a_cost) -> None:
    engine, _ = planned(14, 60, {"optimizer_control": True}, days=2)
    monkeypatch.setattr(engine.price_provider, "buy_prices_available", lambda: False)
    engine.grid_price_cache = {}
    gone = _run_again(engine, engine.cheap_grid_charge_hours)
    assert gone.attributes["powerwall_action"]["stored_kwh_value"]["reason"] == "no_prices"
    assert "der mangler priser" in _value_shown(engine) and _value_shown(engine) in gone.attributes["overview"]["overview"]


def test_a_failure_before_the_first_plan_shows_nothing(monkeypatch) -> None:
    engine, _ = planned(14, 60, {"optimizer_control": True}, days=2)
    engine.stored_value = None
    result = engine.run_job(realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(14, 30)), 60), lambda: engine.value_not_known("unknown"))
    assert result.error is None and "powerwall_action" not in result.attributes


def test_every_reason_has_a_text_in_every_language() -> None:
    folder = Path(__file__).parents[1] / "custom_components" / "battmind" / "texts"
    source = Path(plan_value.__file__).read_text(encoding="utf-8")
    codes = set(re.findall(r'"code": "(\w+)"', source)) | {"closed", "switch_off", "covered", "covered_solar", "rule_off", "sale_off", "sale_profit"}
    assert {"price", "later", "unknown"} <= codes and set(plan_value.SETTING_TEXTS) <= codes
    placeholders: dict = {}
    reasons = {"empty", "no_prices", "no_level", "rules", "end", "unknown"}
    for language in LANGUAGES:
        content = json.loads((folder / f"{language}.json").read_text(encoding="utf-8"))
        assert codes <= set(content["ui"]["reason"]["no_charge"]), language
        assert {f"stored_value_{item}" for item in reasons} <= set(content["ui"]["cheap_grid_charge_hours"]["battery_level_expenses"]), language
        flat_texts = {**content["ui"]["reason"]["no_charge"], **{
            key: value for key, value in content["ui"]["cheap_grid_charge_hours"]["battery_level_expenses"].items() if key.startswith("stored_value")
        }}
        found = {key: set(re.findall(r"{(\w+)}", value)) for key, value in flat_texts.items()}
        placeholders = placeholders or found
        assert found == placeholders and all(flat_texts.values()), language
        for key in plan_value.SETTING_TEXTS.values():
            assert content["dashboard"][key.removeprefix("dashboard.")], language
