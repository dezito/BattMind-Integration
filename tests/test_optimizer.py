"""The whole horizon optimiser (engine/optimizer/): what it chooses, its limits, its explanations and the bill of the period."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.engine.optimizer import (
    RULE_SWITCHES,
    OptimizerConfig,
    OptimizerHour,
    OptimizerResult,
    explain,
    optimize,
    sale_use_prices,
    simulate,
    step_hour,
)

from .engine_helpers import DAY, TEXTS, charge_hours
from .planner_helpers import CFG, NEGATIVE_HOURS, OFF, _plan_figures, planned, sales


def test_solar_charging_off_stops_the_solar_charging_of_the_executed_hours() -> None:
    hour = OptimizerHour(0, 1.0, 0.2, 0.0, 3.0)
    on_level, on_cost, _, _ = step_hour(hour, 50.0, "discharge_allowed", CFG)
    off_cfg = OptimizerConfig(**{**CFG.__dict__, "solar_charging": False})
    off_level, off_cost, _, _ = step_hour(hour, 50.0, "discharge_allowed", off_cfg)
    assert on_level > 50.0
    assert off_level == 50.0
    assert off_cost == pytest.approx(-3.0 * 0.2)  # all of the surplus is sold
    assert on_cost > off_cost


def test_optimizer_charges_cheap_for_the_expensive_hour() -> None:
    hours = [OptimizerHour(0, 0.5, 0.0, 1.0, 0.0), OptimizerHour(1, 3.0, 0.0, 3.0, 0.0)]
    result = optimize(hours, 5.0, CFG, end_value_per_kwh=0.0)
    assert result.actions == ["grid_charging", "discharge_allowed"]
    assert result.total < simulate(hours, 5.0, CFG, ["discharge_allowed"] * 2, 0.0).total


def test_optimizer_keeps_energy_worth_more_than_selling_it() -> None:
    hours = [OptimizerHour(0, 1.0, 0.2, 0.0, 0.0)]
    assert optimize(hours, 80.0, CFG, end_value_per_kwh=1.0).actions == ["discharge_allowed"]
    assert optimize(hours, 80.0, CFG, end_value_per_kwh=0.0).actions == ["force_discharge"]


def test_optimizer_respects_min_profit_per_kwh() -> None:
    """A grid charging hour charges at full rate (like charge_if_needed), ~0.13/kWh profit here."""
    hours = [OptimizerHour(0, 1.0, 0.0, 0.0, 0.0), OptimizerHour(1, 1.4, 0.0, 5.0, 0.0)]
    assert optimize(hours, 5.0, CFG, 0.0).actions[0] == "grid_charging"
    strict = OptimizerConfig(**{**CFG.__dict__, "min_profit_per_kwh": 0.5})
    assert optimize(hours, 5.0, strict, 0.0).actions[0] != "grid_charging"


@pytest.mark.parametrize(("later_solar", "blocked"), [(5.5, False), (7.0, True)])
def test_optimizer_blocks_solar_charging_only_with_a_margin(later_solar: float, blocked: bool) -> None:
    """Room 5 kWh: 5.5 kWh later sun fills it only if all of it comes, 7 kWh also with 80 % of it."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "max_charge": 10.0})
    hours = [
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(10)), 2.0, 1.0, 0.0, 5.0),
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(11)), 2.0, 0.1, 0.0, later_solar),
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(18)), 3.0, 0.5, 4.0, 0.0),
    ]
    for hour in hours:
        hour.forbidden = {"force_discharge"}  # selling the battery too would beat both
    assert (optimize(hours, 50.0, cfg, 0.0).actions[0] == "blocked_solar_charge") is blocked


def test_optimizer_blocks_without_margin_when_selling_beats_storing() -> None:
    """Selling at 3.0 beats any later use (buy 2.0): no bet on the later sun, so no margin is needed."""
    hours = [
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(10)), 3.5, 3.0, 0.0, 5.0),
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(18)), 2.0, 0.5, 4.0, 0.0),
    ]
    for hour in hours:
        hour.forbidden = {"force_discharge"}  # selling the battery too would beat both
    assert optimize(hours, 50.0, CFG, 0.0).actions[0] == "blocked_solar_charge"
    hours[0].block_allowed = False
    assert optimize(hours, 50.0, CFG, 0.0).actions[0] != "blocked_solar_charge"


def test_optimizer_never_sells_in_excluded_hours() -> None:
    hours = [OptimizerHour(0, 1.0, 5.0, 0.0, 0.0, can_sell=False)]
    assert optimize(hours, 80.0, CFG, end_value_per_kwh=0.0).actions != ["force_discharge"]


def test_usage_reserve_is_kept_for_house_consumption() -> None:
    """Forced export keeps the reserve, while normal self-consumption may use it."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "usage_reserve": 40.0})
    sale = step_hour(OptimizerHour(0, 1.0, 5.0, 0.0, 0.0), 50.0, "force_discharge", cfg)
    house = step_hour(OptimizerHour(0, 5.0, 0.0, 3.0, 0.0), 50.0, "discharge_allowed", cfg)

    assert sale[0] == pytest.approx(40.0, abs=0.1)
    assert house[0] < 40.0


def test_house_use_has_priority_over_export_reserve() -> None:
    """House use may cross the reserve in a sale hour, but no energy is exported below it."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "usage_reserve": 40.0})
    details = {}
    level, _, _, _ = step_hour(
        OptimizerHour(0, 5.0, 5.0, 2.0, 0.0), 50.0, "force_discharge", cfg, details=details
    )

    assert level < 40.0
    assert details["house"] == pytest.approx(2.0)
    assert details["sold"] == pytest.approx(0.0)


def test_simulated_sale_is_limited_to_the_planned_kwh() -> None:
    """A rule sale of 0.5 kWh in a 15 min period must not be simulated as a full hour of discharging."""
    hours = [OptimizerHour(0, 1.0, 0.5, 0.0, 0.0)]
    full = simulate(hours, 80.0, CFG, ["force_discharge"], 0.0)
    planned = simulate(hours, 80.0, CFG, ["force_discharge"], 0.0, [0.5])
    assert planned.levels[0] == pytest.approx(80.0 - 0.5 / 0.95 / 10.0 * 100.0, abs=0.1)
    assert full.levels[0] < planned.levels[0]


# the level that sells exactly 2 kWh (AC) down to the minimum of CFG
SELLS_2_KWH = CFG.level_min + 2.0 / CFG.efficiency / CFG.battery_size * 100.0


def test_a_sale_is_compared_with_the_most_expensive_later_use_not_the_next_hours() -> None:
    """2 kWh sold, then the house buys 1 kWh at 1.0, at 4.0 and at 3.0: kept, they would have covered 4.0 and 3.0.

    The plan simulated again without the sale would spend them in time order (1.0 and 4.0 = 2.5 per kWh) and make the
    sale look better than it is."""
    hours = [
        OptimizerHour(0, 6.0, 5.0, 0.0, 0.0),
        OptimizerHour(1, 1.0, 0.5, 1.0, 0.0),
        OptimizerHour(2, 4.0, 0.5, 1.0, 0.0),
        OptimizerHour(3, 3.0, 0.5, 1.0, 0.0),
    ]
    actions = ["force_discharge", "discharge_allowed", "discharge_allowed", "discharge_allowed"]
    prices = sale_use_prices(hours, SELLS_2_KWH, CFG, actions, [2.0, None, None, None])
    assert prices == {0: pytest.approx(3.5)}


def test_two_sales_never_count_the_same_later_use() -> None:
    """The cheapest sale (4.0) meets the best use (4.5), the other one the next (2.0): each kWh of use counts once."""
    hours = [
        OptimizerHour(0, 6.0, 5.0, 0.0, 0.0),
        OptimizerHour(1, 6.0, 4.0, 0.0, 0.0),
        OptimizerHour(2, 4.5, 0.5, 1.0, 0.0),
        OptimizerHour(3, 2.0, 0.5, 1.0, 0.0),
    ]
    actions = ["force_discharge", "force_discharge", "discharge_allowed", "discharge_allowed"]
    prices = sale_use_prices(hours, SELLS_2_KWH, CFG, actions, [1.0, 1.0, None, None])
    assert prices == {0: pytest.approx(2.0), 1: pytest.approx(4.5)}


@pytest.mark.parametrize("refill", ["grid", "sun"])
@pytest.mark.parametrize(("used_before", "expected"), [(1.0, None), (2.0, 4.0)])
def test_a_sale_is_compared_only_with_use_before_the_battery_is_refilled(refill: str, used_before: float, expected: float | None) -> None:
    """A grid charge or the sun filling the battery ends the window: a kWh kept until then only makes the charge smaller or
    pushes the sun out, so the expensive hour after it doesn't count. A sale whose kWh don't all find a use gets no price
    (not 0, not the end value)."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "max_charge": 10.0})
    refill_hour = OptimizerHour(2, 1.0, 0.5, 0.0, 10.0 if refill == "sun" else 0.0)
    hours = [OptimizerHour(0, 6.0, 5.0, 0.0, 0.0), OptimizerHour(1, 4.0, 0.5, used_before, 0.0), refill_hour, OptimizerHour(3, 6.0, 0.5, 2.0, 0.0)]
    actions = ["force_discharge", "discharge_allowed", "grid_charging" if refill == "grid" else "discharge_allowed", "discharge_allowed"]
    prices = sale_use_prices(hours, SELLS_2_KWH, cfg, actions, [2.0, None, 3.0 if refill == "grid" else None, None])
    assert prices.get(0) == (None if expected is None else pytest.approx(expected))


@pytest.mark.parametrize(
    ("solar", "used_before", "expected"),
    [
        (8.5, 0.0, None),  # 86 % from the sun + the 21 % kept: full, the hour at 6.0 after it doesn't count
        (8.5, 2.0, 6.0),  # the house could use all of it before the sun: nothing kept to fill it, the window goes on
        (5.0, 0.0, 6.0),  # 53 % + 21 %: not full, the window goes on
    ],
)
def test_the_sun_ends_the_window_only_when_the_kept_energy_fills_the_battery(solar: float, used_before: float, expected: float | None) -> None:
    """The energy still kept at a sun hour is what the house could not use before it, not the whole sale."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "max_charge": 10.0})
    hours = [
        OptimizerHour(0, 6.0, 5.0, 0.0, 0.0),
        OptimizerHour(1, 3.0, 0.5, used_before, 0.0),
        OptimizerHour(2, 1.0, 0.5, 0.0, solar),
        OptimizerHour(3, 6.0, 0.5, 2.0, 0.0),
    ]
    actions = ["force_discharge", "discharge_allowed", "discharge_allowed", "force_solar_only_charging"]
    prices = sale_use_prices(hours, SELLS_2_KWH, cfg, actions, [2.0, None, None, None])
    assert prices.get(0) == (None if expected is None else pytest.approx(expected))


def test_optimizer_interpolates_efficiency_at_the_actual_power() -> None:
    cfg = OptimizerConfig(
        **{
            **CFG.__dict__,
            "charge_efficiency_curve": ((1000.0, 0.8), (5000.0, 0.96)),
            "discharge_efficiency_curve": ((1000.0, 0.75), (5000.0, 0.95)),
        }
    )
    hour = OptimizerHour(0, 1.0, 0.0, 1.0, 0.0)
    charged = step_hour(hour, 5.0, "grid_charging", cfg, limit=1.0)
    discharged = step_hour(hour, 50.0, "discharge_allowed", cfg)

    assert charged[0] == pytest.approx(13.0)
    assert discharged[0] == pytest.approx(50.0 - 1.0 / 0.75 / 10.0 * 100.0)


@pytest.mark.parametrize(
    ("action", "level", "load", "solar", "limit", "power", "expected"),
    [
        # load, solar, limit and power are those of a whole hour (kWh = kW); the part of an hour gets its share of them
        ("discharge_allowed", 30.0, 0.0, 4.0, None, 4.0, 0.80 + 2.0 / 3.0 * 0.16),  # the sun charges
        ("grid_charging", 30.0, 0.0, 0.0, 4.0, 4.0, 0.80 + 2.0 / 3.0 * 0.16),
        ("discharge_allowed", 80.0, 4.0, 0.0, None, 4.0, 0.75 + 2.0 / 3.0 * 0.20),  # the house
        ("force_discharge", 80.0, 1.0, 0.0, 3.0, 4.0, 0.75 + 2.0 / 3.0 * 0.20),
        # without a kWh limit: the full rate, the top of the curves
        ("grid_charging", 30.0, 0.0, 0.0, None, 5.0, 0.96),
        ("force_discharge", 80.0, 1.0, 0.0, None, 5.0, 0.95),
    ],
    ids=["solar_charge", "grid_charge", "house", "sale", "full_rate_charge", "full_rate_sale"],
)
def test_the_rest_of_an_hour_has_the_efficiency_of_its_power(action, level, load, solar, limit, power, expected) -> None:
    """The kWh of the current hour are those of the minutes left: read as the power of a whole hour they looked like a low
    power with a worse efficiency, and the plan held the battery in the hour it was in."""
    cfg = OptimizerConfig(
        **{
            **CFG.__dict__,
            "charge_efficiency_curve": ((2000.0, 0.80), (5000.0, 0.96)),
            "discharge_efficiency_curve": ((2000.0, 0.75), (5000.0, 0.95)),
        }
    )
    for fraction in (1.0, 0.25):
        hour = OptimizerHour(0, 1.0, 1.0, load * fraction, solar * fraction, fraction=fraction)
        new_level = step_hour(hour, level, action, cfg, None if limit is None else limit * fraction)[0]
        battery_kwh = abs(new_level - level) / 100.0 * cfg.battery_size
        ac_kwh = power * fraction
        efficiency = battery_kwh / ac_kwh if new_level > level else ac_kwh / battery_kwh
        assert efficiency == pytest.approx(expected), f"{fraction=}"


def test_the_battery_is_not_held_in_a_dear_hour_because_part_of_it_has_passed() -> None:
    """25 minutes into the dearest hour, with less in the battery than the evening takes: the rest of that hour is used. Read
    as a whole hour's power, the 0.48 kWh left looked less efficient than the next, a little cheaper hour, so it was held.

    A reproduction of that case with a small margin either way; test_the_rest_of_an_hour_has_the_efficiency_of_its_power
    is what pins the behaviour."""
    cfg = OptimizerConfig(
        battery_size=10.0, level_min=5.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.92, wear=0.1,
        discharge_efficiency_curve=((250.0, 0.73), (750.0, 0.81), (1250.0, 0.855), (1750.0, 0.874), (2250.0, 0.916)),
        min_profit_per_kwh=0.2, min_total_profit=0.2, min_sell_kwh=0.2,
    )
    left = 35 / 60
    hours = [OptimizerHour(17, 3.47, 1.54, 0.83 * left, 0.0, fraction=left)]
    for hour, buy, load in ((18, 3.36, 1.02), (19, 3.18, 0.82), (20, 3.06, 0.75), (21, 2.23, 0.89), (22, 2.16, 0.90), (23, 1.94, 0.65)):
        hours.append(OptimizerHour(hour, buy, 1.2, load, 0.0))
    end_value = cfg.efficiency * (sum(hour.buy for hour in hours) / len(hours) - cfg.wear - cfg.min_profit_per_kwh)

    assert optimize(hours, 20.0, cfg, end_value).actions[0] == "discharge_allowed"


def test_min_total_profit_does_not_block_using_the_battery() -> None:
    """min_total_profit is for trades - an hour of house consumption earns less than 1.00 but must not be blocked."""

    def no_profit_blocks(min_total_profit: float) -> set:
        # the rule (the optimiser plans other charges with another min_total_profit)
        # buy to sell off: its trades (which min_total_profit is for) take charge hours, so the house-use blocks are compared alone
        engine, _ = planned(17, 90, {"optimizer_control": False, "only_discharge_on_profit": True, "grid_charge_to_sell": False, "min_total_profit": min_total_profit})
        return {
            ts for day in engine.plan if isinstance(day, int)
            for ts, reason in engine.plan[day]["blocked_discharge_timestamps"].items() if "Ingen fortjeneste" in reason
        }

    assert no_profit_blocks(100.0) == no_profit_blocks(0.0)



@pytest.mark.parametrize("negative", [False, True])
def test_optimizer_controls_the_battery(negative: bool) -> None:
    """The optimiser's actions become the plan charge_if_needed() executes, and its battery levels match the plan."""
    engine, result = planned(0, 30, {}, solar=True, negative=negative)
    shadow = engine.optimizer_shadow
    assert shadow["controls"] is True
    assert shadow["optimal"] <= shadow["rules"] + 0.01
    for row in shadow["hours"]:
        day = engine.plan[(row["hour"].date() - DAY).days]
        if row["action"] == "grid_charging" and row["grid_kwh"] >= 0.1:
            assert any(engine.charge_hours[row["hour"]].get(rule) for rule in RULE_SWITCHES)
            assert engine.charge_hours[row["hour"]]["kWh"] == pytest.approx(row["grid_kwh"], abs=0.01)
        elif row["action"] == "force_discharge" and row["sold_kwh"] > 0.01:
            sold = sum(sale["kwh"] for ts, sale in day["force_discharge_timestamps"].items() if ts.replace(minute=0) == row["hour"])
            assert sold == pytest.approx(row["sold_kwh"], abs=0.01)
        elif row["action"] == "discharge_allowed":
            assert row["hour"] in day["discharge_timestamps"]
        assert sum(day["battery_level_flow"][row["hour"].hour]) == pytest.approx(row["battery_level"], abs=1.0)
    assert result.states["powerwall_action"] in ("grid_charging", "discharge_allowed", "force_solar_only_charging", "force_discharge", "blocked_solar_charge")


def test_optimizer_min_total_profit_limits_sales_only() -> None:
    """min_total_profit is a cost per sale hour: it never blocks charging for the house."""
    strict = OptimizerConfig(**{**CFG.__dict__, "min_total_profit": 5.0})
    use = [OptimizerHour(0, 1.0, 0.0, 0.0, 0.0), OptimizerHour(1, 1.4, 0.0, 5.0, 0.0)]
    assert optimize(use, 5.0, CFG, 0.0).actions[0] == "grid_charging"
    assert optimize(use, 5.0, strict, 0.0).actions[0] == "grid_charging"
    sell = [OptimizerHour(0, 1.0, 0.0, 0.0, 0.0), OptimizerHour(1, 3.0, 2.0, 0.0, 0.0)]
    assert optimize(sell, 5.0, CFG, 0.0).actions == ["grid_charging", "force_discharge"]
    assert "force_discharge" not in optimize(sell, 5.0, strict, 0.0).actions


def test_negative_prices_ignore_min_profit_per_kwh() -> None:
    """min_profit_per_kwh is for kWh out of the battery; a negative price charge pays without them."""
    engine, _ = planned(0, 30, {**OFF, "negative_price_planner": True, "min_profit_per_kwh": 5.0}, negative=True)
    assert [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("negative_price_planner")]



def test_optimizer_respects_switched_off_rules() -> None:
    """With the optimiser in control the rule switches decide which actions it may use."""
    engine, _ = planned(0, 30, {"grid_charge_to_sell": False, "optimize_solar_charging": False}, solar=True, negative=True)
    assert not [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("grid_charge_to_sell")]
    assert not [sale for sale in sales(engine).values() if sale["title"] in ("Sælger strøm købt billigt", "Sælger før billig opladning")]
    assert not any(engine.plan[day]["blocked_solar_charge_timestamps"] for day in engine.plan if isinstance(day, int))
    # the negative prices are still used for the own consumption
    assert [ts for ts in charge_hours(engine) if ts.date() == DAY and ts.hour in NEGATIVE_HOURS]


@pytest.mark.parametrize(
    ("off", "held"),
    [
        ((), True),
        (("only_discharge_on_profit",), True),
        (("prioritize_discharge_hours_by_energy_cost",), False),
        (("only_discharge_on_profit", "prioritize_discharge_hours_by_energy_cost"), False),
    ],
)
def test_holding_for_a_more_expensive_hour_needs_only_its_own_switch(off: tuple, held: bool) -> None:
    """The battery holds 1 kWh: the house uses it at 4.0 instead of 2.5. Switching "Prioritise by energy
    cost" off forbids holding it, also while "Profit only" is on (before, either switch allowed it)."""
    from custom_components.battmind.engine.optimizer import optimize_with_rules

    cfg = OptimizerConfig(**{**CFG.__dict__, "unsupported": frozenset({"grid_charging"})})  # only hold or use
    hours = [OptimizerHour(0, 2.5, 0.0, 1.0, 0.0), OptimizerHour(1, 4.0, 0.0, 1.0, 0.0)]
    result, explanations = optimize_with_rules(hours, 15.0, cfg, 0.0, lambda switch: switch not in off)
    if held:
        assert result.actions == ["force_solar_only_charging", "discharge_allowed"]
        assert explanations[0] == {"rule": "prioritize_discharge_hours_by_energy_cost", "target": 1}
    else:
        assert result.actions[0] == "discharge_allowed"


@pytest.mark.parametrize("profit_only", [True, False])
def test_holding_without_a_more_expensive_hour_is_profit_only(profit_only: bool) -> None:
    """Using the battery at 1.0 doesn't pay when a kept kWh is worth 3.0: "Profit only" holds it,
    switched off the battery is used (also with "Prioritise by energy cost" on)."""
    from custom_components.battmind.engine.optimizer import optimize_with_rules

    cfg = OptimizerConfig(**{**CFG.__dict__, "unsupported": frozenset({"grid_charging"})})  # only hold or use
    hours = [OptimizerHour(0, 1.0, 0.0, 1.0, 0.0)]
    off = () if profit_only else ("only_discharge_on_profit",)
    result, explanations = optimize_with_rules(hours, 50.0, cfg, 3.0, lambda switch: switch not in off)
    if profit_only:
        assert result.actions == ["force_solar_only_charging"]
        assert explanations[0] == {"rule": "only_discharge_on_profit", "target": None}
    else:
        assert result.actions == ["discharge_allowed"]


def test_optimizer_actions_are_explained_as_rules() -> None:
    engine, _ = planned(0, 30, {}, solar=True, negative=True)
    for ts in charge_hours(engine):
        reason = engine.plan[(ts.date() - DAY).days]["charging_sessions"][ts]["reason"]
        assert any(title in reason for title in ("Billigste timer", "Dyreste timer", "Brug for", "Negativ pris", "Køb for at sælge"))
    titles = {sale["title"] for sale in sales(engine).values()}
    assert titles <= {"Sælger strøm købt billigt", "Sælger før billig opladning", "Sælger før solen fylder batteriet", "Sælger i stedet for at bruge"}


@pytest.mark.parametrize("emptied", [True, False])
def test_a_charge_is_not_explained_by_a_sale_after_the_battery_was_empty(emptied: bool) -> None:
    """Charge at 2.0 used at 3.8, the battery empties, the sun fills it and that energy is sold:
    the sale is not the charge's ("Køb for at sælge" with a loss), unless the charge is still there."""
    hours = [
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(hour)), buy, sell, consumption, solar)
        for hour, buy, sell, consumption, solar in (
            (12, 2.0, 1.5, 0.5, 0.0),
            (17, 3.8, 2.4, 4.0, 0.0),
            (12, 2.1, 1.6, 0.0, 9.0),
            (18, 3.9, 2.4, 0.5, 0.0),
        )
    ]
    hours[2].timestamp += datetime.timedelta(days=1)
    hours[3].timestamp += datetime.timedelta(days=1)
    result = OptimizerResult(
        actions=["grid_charging", "discharge_allowed", "discharge_allowed", "force_discharge"],
        grid_kwh=[4.8, 0.0, 0.0, 0.0],
        sold_kwh=[0.0, 0.0, 0.0, 1.2],
        levels=[50.0, 5.0 if emptied else 30.0, 100.0 if emptied else 60.0, 80.0 if emptied else 40.0],
    )
    explanation = explain(hours, result, CFG)[0]
    if emptied:
        assert explanation["rule"] in ("cheapest_hour_fill_planner", "most_expensive_planner")
        assert explanation["target"] == 1
    else:
        assert explanation["rule"] == "grid_charge_to_sell"
        assert explanation["target"] == 3


def test_bill_with_the_battery_is_the_simulated_cost() -> None:
    """breakdown()'s bill with the battery is the same as simulate() of the plan, without = no battery at all."""
    from custom_components.battmind.engine.optimizer import breakdown

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 2.0, 0.0), OptimizerHour(2, 1.0, 0.5, 0.0, 3.0)]
    actions = ["grid_charging", "force_discharge", "discharge_allowed"]
    result = breakdown(hours, 50.0, CFG, actions, 1.0)
    assert result["with"]["bill"] == pytest.approx(simulate(hours, 50.0, CFG, actions, 1.0).total, abs=0.01)
    assert result["without"]["bill"] == pytest.approx(simulate(hours, 50.0, CFG, ["blocked_solar_charge"] * 3, 1.0).total, abs=0.01)
    assert result["without"]["house_kwh"] == pytest.approx(3.0)
    assert result["without"]["solar_kwh"] == pytest.approx(3.0)


def test_midnight_battery_level_optimises_every_day_on_its_own() -> None:
    """use_midnight_battery_level: every day of days_to_predict is optimised until midnight (max 24 hours)."""
    from custom_components.battmind.engine.optimizer import optimize_per_day, optimize_with_rules

    engine, _ = planned(18, 60, {"use_midnight_battery_level": True}, solar=True, days=3)
    shadow = engine.optimizer_shadow
    assert shadow["controls"] is True
    assert len({row["hour"].date() for row in shadow["hours"]}) == 3

    # the same as each day optimised alone, starting at the level the day before ends with
    def hour(day: int, h: int, buy: float, sell: float) -> OptimizerHour:
        return OptimizerHour(datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(h)), buy, sell, 1.0, 0.0)

    hours = [hour(0, 22, 0.5, 0.2), hour(0, 23, 3.0, 2.0), hour(1, 0, 0.4, 0.1), hour(1, 1, 2.5, 1.5)]
    merged, explanations = optimize_per_day(hours, 30.0, CFG, 1.0, lambda _switch: True)
    first, _ = optimize_with_rules(hours[:2], 30.0, CFG, 1.0, lambda _switch: True)
    second, _ = optimize_with_rules(hours[2:], first.levels[-1], CFG, 1.0, lambda _switch: True)
    assert merged.actions == first.actions + second.actions
    assert merged.levels == first.levels + second.levels
    assert len(explanations) == 4


# the bill of the period with neither solar panels nor battery ---------------------------------------------------------------


def test_the_bill_without_solar_and_battery_is_all_the_use_at_the_buy_prices() -> None:
    from custom_components.battmind.engine.optimizer import without_solar_and_battery

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 0.0, 4.0), OptimizerHour(2, 1.0, 0.5, 2.0, 0.0)]
    # the use of an hour with a solar surplus is bought too: that is what the sun saved there
    result = without_solar_and_battery(hours, {0: 1.0, 1: 2.5, 2: 2.0})
    assert result == {"house_kwh": 5.5, "house_cost": 10.0, "paid": 10.0, "bill": 10.0, "estimated": 0}


@pytest.mark.parametrize("use", [None, float("nan"), float("inf"), -0.5, True, "1.0"], ids=repr)
def test_an_hour_without_a_use_is_estimated_at_the_average_of_the_others_never_free(use) -> None:
    """A missing use (or one that is no number) is not 0: the hour is the average of the hours that have one, and it is counted."""
    from custom_components.battmind.engine.optimizer import without_solar_and_battery

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 1.0, 0.0), OptimizerHour(2, 3.0, 2.0, 2.0, 0.0)]
    result = without_solar_and_battery(hours, {0: 1.0, 1: use, 2: 3.0})
    cost = 1.0 * 0.5 + 2.0 * 3.0 + 3.0 * 3.0  # (the hour without a use is the 2.0 average of 1.0 and 3.0, at its own buy price 3.0)
    assert result == {"house_kwh": 6.0, "house_cost": cost, "paid": cost, "bill": cost, "estimated": 1}
    assert without_solar_and_battery(hours, {0: 1.0}) is None  # most of the period would be a guess


def test_a_period_without_any_use_has_no_bill_without_solar_and_battery() -> None:
    from custom_components.battmind.engine.optimizer import without_solar_and_battery

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0)]
    assert without_solar_and_battery(hours, {}) is None and without_solar_and_battery([], {}) is None


def test_breakdown_is_unchanged_by_the_bill_without_solar_and_battery() -> None:
    """The what-if sums the keys of breakdown()'s "without" column: the new bill never goes into it."""
    from custom_components.battmind.engine.optimizer import breakdown

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 2.0, 0.0), OptimizerHour(2, 1.0, 0.5, 0.0, 3.0)]
    result = breakdown(hours, 50.0, CFG, ["grid_charging", "force_discharge", "discharge_allowed"], 1.0)
    assert set(result) == {
        "without", "with", "profit", "profit_per_kwh", "delivered_house_kwh", "charged_grid_kwh", "charged_solar_kwh", "end_level", "start", "end",
    }
    assert set(result["without"]) == {
        "house_kwh", "house_cost", "battery_kwh", "battery_cost", "solar_kwh", "solar_income", "sold_kwh", "sold_income", "wear",
        "energy_value", "paid", "earned", "bill",
    }


def _optimiser_reason_prefixes() -> tuple[str, ...]:
    return tuple(TEXTS[f"ui.reason.{key}"].split("{")[0] for key in (
        "optimizer_keeps_energy", "optimizer_no_sale", "rest_of_day_keeps_energy", "rest_of_day_no_sale"))


def test_the_optimiser_gives_the_reason_of_a_day_without_sale_and_the_plan_is_the_same_without_it(monkeypatch) -> None:
    """With the optimiser in control: the day without a sale names the optimiser's own reason (never a rule title), and the
    plan is the same as without the text."""
    from custom_components.battmind.engine.planner.future.optimizer import FutureOptimizer

    settings = {"optimizer_control": True, "sell_excess_kwh_available": True}
    options = {"powerwall_wear_cost_per_kwh": 5.0}  # no sell price covers the wear, so the optimiser sells nothing
    engine, _ = planned(0, 30, settings, solar=True, days=2, options=options)
    with_text = {day: engine.plan[day].get("force_discharge_timestamps_empty") for day in (0, 1) if not engine.plan[day]["force_discharge_timestamps"]}
    figures = _plan_figures(engine)
    assert any(with_text.values()), "the scenario has a day without a sale that gets a reason"
    for day, text in with_text.items():
        assert text is None or text.startswith(_optimiser_reason_prefixes()), text  # the optimiser's own text, or none
        assert TEXTS["ui.reason.title.no_excess"] not in str(text) and TEXTS["ui.reason.title.no_good_sell_time"] not in str(text)

    monkeypatch.setattr(FutureOptimizer, "optimal_no_sale_reason", lambda self, *args, **kwargs: "")
    engine_plain, _ = planned(0, 30, settings, solar=True, days=2, options=options)
    assert _plan_figures(engine_plain) == figures  # the text changes no plan figure

    monkeypatch.setattr(FutureOptimizer, "optimal_no_sale_reason", lambda self, *args, **kwargs: 1 / 0)  # a failing text
    engine_failing, _ = planned(0, 30, settings, solar=True, days=2, options=options)
    assert _plan_figures(engine_failing) == figures  # the plan is applied in full, without the reason
    assert not any(engine_failing.plan[day].get("force_discharge_timestamps_empty") for day in (0, 1))


def test_with_every_sale_rule_off_the_optimiser_shows_no_reason_and_no_rule_title() -> None:
    from custom_components.battmind.engine.planner.future.optimizer import SALE_RULES

    engine, _ = planned(0, 30, {"optimizer_control": True, **dict.fromkeys(SALE_RULES, False)}, solar=True, days=1)
    assert not engine.plan[0]["force_discharge_timestamps"]  # the optimiser may not sell either
    assert not engine.plan[0].get("force_discharge_timestamps_empty")
    assert TEXTS["ui.reason.title.no_excess"] not in engine.last_overview
