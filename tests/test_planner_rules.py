"""The newer planner rules: selling, holding back, negative prices, the charge periods of an hour and prices that change."""
from __future__ import annotations

import datetime
import math
import re
import sys
from copy import deepcopy

import pytest

from custom_components.battmind.const import CHARGING_TYPES, build_config
from custom_components.battmind.engine import BattMindEngine, Snapshot

from .engine_helpers import DAY, OPTIONS, TEXTS, _power_values_db, charge_hours
from .planner_helpers import NEGATIVE_HOURS, OFF, RULES_BESIDES_MOST_PROFIT, _only, planned, realistic_snapshot, sales


def test_negative_prices_fill_the_battery() -> None:
    engine, _ = planned(0, 30, {**OFF, "negative_price_planner": True}, negative=True)
    hours = [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("negative_price_planner")]
    assert hours and {ts.hour for ts in hours} <= set(NEGATIVE_HOURS)
    assert max(sum(engine.plan[0]["battery_level_flow"][hour]) for hour in (1, 2, 3)) == pytest.approx(100.0, abs=1.0)


def _charge_tags_at_3(
    price_at_3: float, wear: float, rules_on: list[str], price_scale: float | None = None, base: float = 1.0, optimizer: bool = True
) -> list[list[str]]:
    """Rules that tag the charge hours of the optimiser's plan (optimiser on, prices `base` except `price_at_3` at 03:00)."""
    settings = {key: False for key in RULES_BESIDES_MOST_PROFIT} | {"optimizer_control": optimizer, "most_profit": False} | {rule: True for rule in rules_on}
    engine, _ = planned(
        0, 20, settings, days=1, price_fn=lambda ts: price_at_3 if ts.hour == 3 and ts.date() == DAY else base,
        options={"powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": wear, **({"price_scale": price_scale} if price_scale else {})},
    )
    return [[key for key in engine.charge_hours[ts] if key in RULES_BESIDES_MOST_PROFIT] for ts in charge_hours(engine)]


def test_a_sale_hour_is_not_also_held_back() -> None:
    """A sale hour is a discharge hour: when a selling rule sells in an hour that Profit only / Prioritise / Maximise
    profit held back, the hold is dropped (rule plan; duck prices, 0.50 wear, 30 % loss, 5 kWh)."""
    def duck(ts: datetime.datetime) -> float:
        return 0.2 if 10 <= ts.hour <= 15 else (2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9)

    engine, _ = planned(
        12, 30, {"optimizer_control": False}, solar=True, price_fn=duck,
        options={"powerwall_wear_cost_per_kwh": 0.5, "powerwall_charge_discharge_loss": 0.3, "powerwall_battery_size": 5.0},
    )
    sale_hours = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        plan = engine.plan[day]
        sold = {timestamp.hour for timestamp in plan["force_discharge_timestamps"]}
        sale_hours += len(sold)
        assert not sold & {timestamp.hour for timestamp in plan["blocked_discharge_timestamps"]}
        assert {timestamp.hour for timestamp in plan["discharge_timestamps"]} >= sold  # the battery covers the house in it
    assert sale_hours, "the scenario sells"


def test_with_a_reserve_no_selling_rule_sells_in_a_held_hour() -> None:
    """With a reserve for the house the selling rules leave the hours alone that Profit only / Prioritise hold back:
    the sale would make them discharge hours afterwards and the battery would end under the reserve (rule plan; duck
    prices, 5 kWh, 90 % start level, 50 % reserve)."""
    def duck(ts: datetime.datetime) -> float:
        return 0.2 if 10 <= ts.hour <= 15 else (2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9)

    engine, _ = planned(
        7, 90, {"optimizer_control": False, "usage_reserve": 50, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": True,
                "grid_charge_to_sell": True, "most_profit": True, "sell_excess_kwh_available": True},
        price_fn=duck, days=3, options={"powerwall_battery_size": 5.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.0},
    )
    sold = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        for timestamp in engine.plan[day]["force_discharge_timestamps"]:
            sold += 1
            assert sum(engine.plan[day]["battery_level_flow"][timestamp.hour]) >= 50 - 0.5, (day, timestamp.hour)
    assert sold, "the scenario sells"


@pytest.mark.parametrize("quarters", [False, True], ids=["hourly", "quarters"])
def test_selling_the_excess_keeps_the_reserve_at_every_sale_it_already_planned(quarters: bool) -> None:
    """Sell excess places the dearest periods first, so a sale it adds afterwards can lie before one it already placed:
    the earlier sale lowers the battery in the later hour too, and that hour must still end above the reserve (only Sell
    excess sells; duck prices, 5 kWh, 90 % start level, 50 % reserve)."""
    def duck(ts: datetime.datetime) -> float:
        return 0.2 if 10 <= ts.hour <= 15 else (2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9)

    engine, _ = planned(
        7, 90, {"optimizer_control": False, "usage_reserve": 50, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": True,
                "grid_charge_to_sell": False, "most_profit": False, "sell_excess_kwh_available": True},
        price_fn=duck, days=3, quarters=quarters,
        options={"powerwall_battery_size": 5.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.0},
    )
    sold = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        for timestamp in engine.plan[day]["force_discharge_timestamps"]:
            sold += 1
            assert sum(engine.plan[day]["battery_level_flow"][timestamp.hour]) >= 50 - 0.5, (day, timestamp)
    assert sold, "the scenario sells"


def test_selling_the_excess_keeps_the_reserve_at_a_sale_already_in_the_plan() -> None:
    """A sale of Sell excess also keeps the reserve at the end of every hour up to a sale already in the plan (an earlier
    day's pass or another rule) before the lowest point it sells down to: those hours are all above the reserve, so only
    the sale itself can take them under it. A sale after the lowest point (after the battery is charged again) does not
    hold it back."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.selling import FutureSelling

    start = datetime.datetime(2026, 10, 22)
    plan = {0: {"start_of_day": start, "battery_level_flow": {6: [80.0], 7: [60.0], 8: [70.0], 9: [52.0]},
                "force_discharge_timestamps": {start.replace(hour=7): {"kwh": 1.0}, start.replace(hour=9): {"kwh": 1.0}}}}
    ctx = SimpleNamespace(charging_plan=plan, percentage_to_kwh=lambda percent: percent / 10.0, efficiency=1.0)

    def usable(until: datetime.datetime) -> float:
        return FutureSelling.usable_until_sold(None, ctx, start.replace(hour=6), 50.0, {}, until)

    assert usable(start.replace(hour=8)) == pytest.approx(1.0)  # 60 % at 07:00, the sale already planned there
    assert usable(start.replace(hour=6)) == pytest.approx(3.0)  # the lowest point before 07:00: only its own hour


@pytest.mark.parametrize("quarters", [False, True])
def test_buy_to_sell_in_a_held_hour_shows_only_what_is_exported(quarters: bool) -> None:
    """A held hour (Prioritise) becomes a discharge hour after the rules, and the house takes its share of the discharge
    rate: the sale in the plan is what is left of the rate, not the whole rate (no reserve; prices change every hour)."""
    engine, _ = planned(
        0, 30, {"optimizer_control": False, "usage_reserve": 0, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": False,
                "grid_charge_to_sell": True, "most_profit": False, "sell_excess_kwh_available": False,
                # only buy to sell charges: the charging rules fill the battery in every cheap hour, leaving no room to buy for a sale
                "cheapest_hour_fill_planner": False, "most_expensive_planner": False, "needed_before_max_level_planner": False},
        price_fn=lambda ts: 0.3 if ts.hour % 2 == 0 else 2.2, days=2, quarters=quarters,
        options={"powerwall_battery_size": 10.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.3, "powerwall_discharging_power": 800},
    )
    rate = abs(engine.max_kwh_discharging)
    checked = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        plan = engine.plan[day]
        per_hour = {}
        for timestamp, sale in plan["force_discharge_timestamps"].items():
            per_hour[timestamp.hour] = per_hour.get(timestamp.hour, 0.0) + sale["kwh"]
        for hour, kwh in per_hour.items():
            house = plan["hour_cost_prediction"][engine.forecast_type].get(hour, {}).get("kwh", 0.0)
            assert kwh <= rate - house + 0.011, (day, hour, kwh, house)
            checked += 1
    assert checked, "the scenario sells"


MAXIMISE_PROFIT_PRICES = {
    "peaks": lambda ts: 1.0 + (0.8 if ts.hour in (8, 12, 18) else 0.0) + 0.05 * ts.hour,
    "duck": lambda ts: 0.2 if 10 <= ts.hour <= 15 else (2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9),
}


@pytest.mark.parametrize(("prices", "level", "reserve"), [("peaks", 80, 50), ("peaks", 55, 30), ("duck", 55, 50)])
def test_maximise_profit_does_not_sell_below_the_usage_reserve(prices: str, level: int, reserve: int) -> None:
    """Maximise profit counts the kWh the house has already used under the reserve: a sale hour doesn't end under it,
    and a sale that would is dropped, not made after the last attempt to shrink it (rule plan; 10 kWh, no loss, only
    Maximise profit sells)."""
    engine, _ = planned(
        7, level, {
            "optimizer_control": False, "most_profit": True, "usage_reserve": reserve, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": False,
            "discharge_before_solar": False, "sell_excess_kwh_available": False, "grid_charge_to_sell": False, "force_powerwall_max_hours_old_discharge": False,
            "most_expensive_planner": False,  # its daytime top-ups end the discharge period Maximise profit buys back in
        },
        price_fn=MAXIMISE_PROFIT_PRICES[prices], days=3,
        options={"powerwall_battery_size": 10.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.2},
    )
    sold = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        for timestamp in engine.plan[day]["force_discharge_timestamps"]:
            sold += 1
            assert sum(engine.plan[day]["battery_level_flow"][timestamp.hour]) >= reserve - 0.5, (day, timestamp.hour)
    assert sold, "Maximise profit sells in the scenario"


def test_allow_discharge_works_on_the_hour_with_15_minute_prices() -> None:
    """The timestamp of a charge or a sale can be a quarter of the hour: the hour decides (a charge in 10:30 stops the
    hour 10 from being allowed; a hold in 11:00 is dropped for a sale at 11:15, and the hour is listed once)."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.support import FutureSupport

    start = datetime.datetime.combine(DAY, datetime.time(0))
    data = {
        "charging_sessions": {start.replace(hour=10, minute=30): {}},
        "discharge_timestamps": [],
        "blocked_discharge_timestamps": {start.replace(hour=10): "hold", start.replace(hour=11): "hold"},
    }
    ctx = SimpleNamespace(charging_plan={0: data}, current_hour=start)
    support = FutureSupport()

    support.allow_discharge(ctx, start.replace(hour=10, minute=15))  # charged in this hour: nothing changes
    assert data["discharge_timestamps"] == [] and start.replace(hour=10) in data["blocked_discharge_timestamps"]

    support.allow_discharge(ctx, start.replace(hour=11, minute=15))
    support.allow_discharge(ctx, start.replace(hour=11, minute=45))
    assert data["discharge_timestamps"] == [start.replace(hour=11)]
    assert list(data["blocked_discharge_timestamps"]) == [start.replace(hour=10)]


@pytest.mark.parametrize(("reserve", "minimum", "held", "blocked"), [
    (50.0, 10.0, True, True),    # a reserve above the minimum level: a held hour is left alone
    (50.0, 10.0, False, False),  # not held
    (0.0, 10.0, True, False),    # no reserve: the sale wins over the hold
    (10.0, 10.0, True, False),   # a reserve at the minimum level is the same limit as none
])
def test_sale_blocked_by_hold_only_with_a_reserve_above_the_minimum_level(reserve: float, minimum: float, held: bool, blocked: bool) -> None:
    """Every selling rule asks this (Maximise profit, Sell excess, Buy to sell, Before the sun, Max. age); a price period
    of the hour (11:15) counts for the hold of the hour (11:00)."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.support import FutureSupport

    class Support(FutureSupport):
        def usage_reserve_level(self):
            return reserve

    hour = datetime.datetime.combine(DAY, datetime.time(11))
    data = {"blocked_discharge_timestamps": {hour: "hold"} if held else {}}
    ctx = SimpleNamespace(config={"solar": {"powerwall_battery_level_min": minimum}})
    assert Support().sale_blocked_by_hold(ctx, data, hour + datetime.timedelta(minutes=15)) is blocked


def test_a_charge_at_a_price_that_does_not_pay_without_use_is_not_a_negative_price_charge() -> None:
    """Negative prices only pays when price + loss + wear is below -0.01 (the rule's own limit). -0.10 with 0.50 wear
    costs +0.40 per kWh out of the battery: it is a charge for use, not a negative price."""
    # allowed by Cheapest periods: it is shown as that
    assert _charge_tags_at_3(-0.10, 0.50, ["negative_price_planner", "cheapest_hour_fill_planner"]) == [["cheapest_hour_fill_planner"]]
    # only Negative prices on: nothing is charged (it used to be charged and shown as a negative price)
    assert _charge_tags_at_3(-0.10, 0.50, ["negative_price_planner"]) == []
    # -1.0 with 0.10 wear pays on its own: still a negative price charge
    assert _charge_tags_at_3(-1.0, 0.10, ["negative_price_planner"]) == [["negative_price_planner"]]


def test_the_negative_price_limit_follows_the_currency_of_the_prices() -> None:
    """A kWh has to earn 0.01 kroner to be a negative price charge: -0.004 (rounded to 0.00 in kroner) does not, but it does
    in a currency worth a tenth (limit 0.001, prices rounded to 3 decimals)."""
    assert _charge_tags_at_3(-0.004, 0.0, ["negative_price_planner"], base=0.1) == []
    assert _charge_tags_at_3(-0.004, 0.0, ["negative_price_planner"], price_scale=0.1, base=0.1) == [["negative_price_planner"]]
    # the rules themselves (the optimiser off) have the same limit
    assert _charge_tags_at_3(-0.004, 0.0, ["negative_price_planner"], base=0.1, optimizer=False) == []
    assert _charge_tags_at_3(-0.004, 0.0, ["negative_price_planner"], price_scale=0.1, base=0.1, optimizer=False) == [["negative_price_planner"]]


def test_grid_charge_to_sell_buys_cheap_and_sells_expensive() -> None:
    engine, _ = planned(0, 5, {**OFF, "grid_charge_to_sell": True})
    bought = [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("grid_charge_to_sell")]
    sold = {ts: sale for ts, sale in sales(engine).items() if sale["title"] == "Sælger strøm købt billigt"}
    assert bought and sold
    assert all(sale["profit"] > 0.0 for sale in sold.values())
    assert min(sold) > min(bought)


def test_discharge_before_solar_when_the_solar_export_costs_money() -> None:
    """Solar surplus sold at -0.9 at noon: empty the battery in the morning so the sun has room."""
    engine, _ = planned(4, 95, {**OFF, "discharge_before_solar": True}, solar=True, negative=True)
    before_solar = [ts for ts, sale in sales(engine).items() if sale["title"] == "Sælger før solen fylder batteriet"]
    assert {ts.hour for ts in before_solar if ts.date() == DAY} == {9}


def test_discharge_before_solar_can_sell_after_sunrise_before_solar_refills_battery() -> None:
    """A 09:00 sale loses that hour's solar; later solar must refill it without crossing the 50 % reserve."""
    solar = [0.0] * 9 + [2.0, 5.0] + [0.0] * 13

    engine, _ = planned(
        9,
        60,
        {**_only("discharge_before_solar"), "usage_reserve": 50.0},
        solar=solar,
        price_fn=lambda ts: 4.0 if ts.date() == DAY and ts.hour == 9 else 1.0,
        options={
            "powerwall_battery_size": 10.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    before_solar = sales(engine)
    assert {ts.hour for ts in before_solar if ts.date() == DAY} == {9}
    assert next(iter(before_solar.values()))["kwh"] == pytest.approx(1.0)
    assert sum(engine.plan[0]["battery_level_flow"][9]) >= 50.0
    assert sum(engine.plan[0]["battery_level_flow"][10]) == pytest.approx(100.0)


def test_discharge_before_solar_keeps_reserve_until_next_day_refill() -> None:
    """A sale tonight must not spend energy needed to stay above the reserve until tomorrow's solar refill."""
    solar = [0.0] * 8 + [5.0, 5.0] + [0.0] * 14

    engine, _ = planned(
        20,
        100,
        {**_only("discharge_before_solar"), "usage_reserve": 50.0},
        solar=solar,
        days=2,
        price_fn=lambda ts: 4.0 if ts.date() == DAY and ts.hour == 21 else 1.0,
        options={
            "powerwall_battery_size": 15.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    assert not [ts for ts in sales(engine) if ts.date() == DAY]
    levels_before_refill = [sum(engine.plan[0]["battery_level_flow"][hour]) for hour in range(20, 24)]
    levels_before_refill += [sum(engine.plan[1]["battery_level_flow"][hour]) for hour in range(8)]
    assert min(levels_before_refill) == pytest.approx(45.0)
    assert max(sum(engine.plan[1]["battery_level_flow"][hour]) for hour in (8, 9)) == pytest.approx(100.0)


def test_discharge_before_solar_does_not_use_a_later_separate_solar_block() -> None:
    """Solar after a night without surplus cannot refill a sale attributed to today's full battery."""
    solar = [0.0] * 8 + [20.0, 2.0, 6.0] + [0.0] * 13

    engine, _ = planned(
        9,
        60,
        _only("discharge_before_solar"),
        solar=solar,
        days=2,
        price_fn=lambda ts: 4.0 if ts.date() == DAY and ts.hour == 9 else 1.0,
        options={
            "powerwall_battery_size": 20.0,
            "powerwall_charging_power_limit": 20000.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    assert sum(engine.plan[0]["battery_level_flow"][10]) == pytest.approx(100.0)
    assert not [ts for ts in sales(engine) if ts.date() == DAY]


def test_discharge_before_solar_stops_at_an_intermediate_grid_charge_with_quarter_prices() -> None:
    """A grid charge at 10:00 separates the valuable 09:00 sale from the 11:00 solar refill."""
    solar = [0.0] * 11 + [5.0, 5.0] + [0.0] * 11

    def price(timestamp: datetime.datetime) -> float:
        return 4.0 if timestamp.date() == DAY and timestamp.hour == 9 else -1.0 if timestamp.hour == 10 else 1.0

    engine, _ = planned(
        9,
        60,
        {**_only("discharge_before_solar"), "negative_price_planner": True},
        solar=solar,
        price_fn=price,
        quarters=True,
        options={
            "powerwall_battery_size": 10.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    assert any(timestamp.date() == DAY and timestamp.hour == 10 for timestamp in charge_hours(engine))
    assert not [timestamp for timestamp in sales(engine) if timestamp.date() == DAY and timestamp.hour == 9]


@pytest.mark.parametrize(("refill_hour", "expected_sale"), [(9, True), (10, False)])
def test_discharge_before_solar_uses_exact_24_hour_limit_with_quarter_prices(refill_hour: int, expected_sale: bool) -> None:
    """A solar refill exactly 24 hours later is allowed; 25 hours later is not."""
    zero = [0.0] * 24
    next_day = zero.copy()
    next_day[refill_hour] = 50.0
    next_day[refill_hour + 1] = 50.0
    solar_by_day = {day: next_day if day == 1 else zero.copy() for day in range(9)}

    engine, _ = planned(
        9,
        100,
        _only("discharge_before_solar"),
        solar=solar_by_day,
        days=2,
        price_fn=lambda ts: 4.0 if ts.date() == DAY and ts.hour == 9 else 1.0,
        quarters=True,
        options={
            "powerwall_battery_size": 100.0,
            "powerwall_charging_power_limit": 50000.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    sold_at_nine = any(timestamp.date() == DAY and timestamp.hour == 9 for timestamp in sales(engine))
    assert sold_at_nine is expected_sale


def _kwh_per_hour(engine: BattMindEngine) -> dict:
    """Planned grid kWh per clock hour (the periods of an hour together)."""
    per_hour: dict = {}
    for timestamp in charge_hours(engine):
        hour = timestamp.replace(minute=0)
        per_hour[hour] = per_hour.get(hour, 0.0) + engine.charge_hours[timestamp]["kWh"]
    return per_hour


@pytest.mark.parametrize("limit_watt", [2500.0, 3300.0])
def test_planned_charging_never_exceeds_the_charge_power(limit_watt: float) -> None:
    """The kWh left in an hour was rounded to 0.1 kWh, which rounds up (2.51 kWh in an hour at 2.5 kW)."""
    engine, _ = planned(0, 5, _only("most_expensive_planner"), options={"powerwall_charging_power_limit": limit_watt})
    per_hour = _kwh_per_hour(engine)
    assert per_hour
    assert max(per_hour.values()) <= limit_watt / 1000 + 1e-9


@pytest.mark.parametrize("rule", ["most_expensive_planner", "cheapest_hour_fill_planner", "grid_charge_to_sell"])
def test_planned_charging_with_15_minute_prices_stays_within_the_charge_power(rule: str) -> None:
    """Each price period takes its share of the charge power: the four periods of an hour together plan at most
    what the hour takes (a period used to be given what was left of the hour: up to 2.5 times the charge power)."""
    engine, _ = planned(3, 5, _only(rule), options={"powerwall_charging_power_limit": 1000.0}, quarters=True)
    per_hour = _kwh_per_hour(engine)
    assert per_hour and max(per_hour.values()) <= 1.0 + 1e-9
    assert all(engine.charge_hours[timestamp]["kWh"] <= 0.25 + 1e-9 for timestamp in charge_hours(engine))


def test_battery_level_forecast_counts_every_charge_period_of_the_hour() -> None:
    """With 15 minute prices the hour has up to four charge periods: the forecast level adds all of them."""
    engine, _ = planned(3, 5, _only("most_expensive_planner"), options={"powerwall_charging_power_limit": 1000.0}, quarters=True)
    day = engine.plan[0]
    hour = min(timestamp.hour for timestamp in day["charging_sessions"] if timestamp.hour > 3)
    sessions = [session["battery_level"] for timestamp, session in day["charging_sessions"].items() if timestamp.hour == hour]
    assert len(sessions) >= 2
    assert day["battery_level_flow"][hour][-1] == pytest.approx(sum(sessions), abs=0.06)


@pytest.mark.parametrize("reserve", [20.0, 50.0])
def test_buy_to_sell_does_not_export_below_the_reserve_for_the_house(reserve: float) -> None:
    """Reserve for the house: no rule plans an export below it, also not the one that buys the kWh to sell."""
    only_buy_to_sell = {key: False for key in RULES_BESIDES_MOST_PROFIT} | {"optimizer_control": False, "most_profit": False, "grid_charge_to_sell": True}
    free, _ = planned(7, 50, {**only_buy_to_sell, "usage_reserve": 0.0})
    assert [sale for sale in sales(free).values() if sale["emoji"] == BUY_TO_SELL], "without a reserve the scenario sells"
    engine, _ = planned(7, 50, {**only_buy_to_sell, "usage_reserve": reserve})
    for timestamp, sale in sales(engine).items():
        if sale["emoji"] == BUY_TO_SELL:
            level_after = sum(engine.plan[(timestamp.date() - DAY).days]["battery_level_flow"][timestamp.hour])
            assert level_after >= reserve - 1.0, f"{timestamp:%d %H}h ends at {level_after:.1f}% under the reserve {reserve}%"


@pytest.mark.parametrize("optimizer_control", [False, True])
@pytest.mark.parametrize("level", [5, 100])
def test_nothing_is_sold_with_a_reserve_of_100_percent(optimizer_control: bool, level: float) -> None:
    """With every rule on and the whole battery reserved for the house, no plan exports anything."""
    for price_fn in (None, negative_midday_price):
        engine, _ = planned(7, level, {"optimizer_control": optimizer_control, "usage_reserve": 100.0}, solar=True, price_fn=price_fn)
        assert sales(engine) == {}


def inverted_price(ts: datetime.datetime) -> float:
    """Dear at night, cheap in the day, dearest in the evening."""
    return round(2.5 - (1.5 if 17 <= ts.hour <= 20 else 0.6 if 7 <= ts.hour <= 16 else 0.0) + ts.hour / 100, 3)


def test_solar_blocking_does_not_rely_on_a_later_grid_charge_to_refill_the_battery() -> None:
    """Planned at 12:30 with 80 % in a 3 kWh battery, 0.5 kWh of sun per hour until 14:00 and a grid charge in the evening.

    Blocking 13:00 sells the sun, and the evening grid charge would fill the battery again: a bet on the grid, not on
    the later sun (docs/rules/solar.md), so the 80 % margin does not allow it."""
    sun = [0.0] * 10 + [0.5] * 4 + [0.0] * 10
    settings = {"optimizer_control": False, "discharge_before_solar": False, "optimize_solar_charging": True, "solar_charging": True}
    engine, _ = planned(
        12, 80, settings, solar=sun, price_fn=inverted_price,
        options={"powerwall_battery_size": 3.0, "powerwall_charge_discharge_loss": 0.0, "sell_fee": 0.2},
    )
    assert [ts for ts in charge_hours(engine) if ts.date() == DAY and ts.hour > 14], "the scenario charges from the grid in the evening"
    assert not [ts for day in engine.plan if isinstance(day, int) for ts in engine.plan[day]["blocked_solar_charge_timestamps"]]


DUCK_BATTERY = {
    "powerwall_battery_level_min": 20.0, "powerwall_battery_level_max": 80.0, "powerwall_charging_power_limit": 1000.0,
    "powerwall_discharging_power": 1000.0, "powerwall_wear_cost_per_kwh": 0.5, "sell_fee": 0.2,
}


def duck_price(ts: datetime.datetime) -> float:
    """Cheap in the middle of the day, dear in the morning and evening."""
    return 0.2 if 10 <= ts.hour <= 15 else 2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9


@pytest.mark.parametrize("min_total_profit", [0.5, 2.0])
def test_most_profit_sale_earns_the_min_total_profit_shown_in_the_plan(min_total_profit: float) -> None:
    """The profit of a sale is the sell price minus what the kWh cost in the battery (incl. loss and wear).

    With a high wear the battery kWh costs more than the house would pay for it, so the gain compared with using the
    energy (what was checked before) is bigger than the profit shown, and a sale of 0.04 kr passed 0.50 kr."""
    only_most_profit = {key: False for key in RULES_BESIDES_MOST_PROFIT} | {"optimizer_control": False, "most_profit": True}

    def most_profit_sales(minimum: float) -> list[dict]:
        engine, _ = planned(14, 100, {**only_most_profit, "min_total_profit": minimum}, price_fn=duck_price, options=DUCK_BATTERY)
        return [sale for sale in sales(engine).values() if sale["emoji"] == "🤑"]

    assert most_profit_sales(0.0), "without the limit the scenario sells"
    assert all(sale["profit"] >= min_total_profit - 0.011 for sale in most_profit_sales(min_total_profit))


@pytest.mark.parametrize("optimizer_control", [False, True])
@pytest.mark.parametrize("negative", [False, True])
def test_never_charge_and_sell_in_the_same_hour(negative: bool, optimizer_control: bool) -> None:
    rules = {
        key: True
        for key in (
            "most_expensive_planner", "prioritize_discharge_hours_by_energy_cost", "sell_excess_kwh_available", "most_profit",
            "negative_price_planner", "grid_charge_to_sell", "discharge_before_solar", "optimize_solar_charging",
        )
    }
    engine, _ = planned(0, 30, {**rules, "optimizer_control": optimizer_control}, solar=True, negative=negative)
    charged = {ts.replace(minute=0) for ts in charge_hours(engine)}
    sold = {ts.replace(minute=0) for ts in sales(engine)}
    assert charged and not charged & sold


@pytest.mark.parametrize("days", [2, 5])
def test_shadow_plan_covers_days_to_predict_and_beats_the_rules(days: int) -> None:
    engine, result = planned(3, 30, {"optimizer_control": False, "most_profit": True}, solar=True, days=days)
    shadow = engine.optimizer_shadow
    # prices exist for today + 3 days, the horizon is days_to_predict as far as there are prices
    assert len(shadow["hours"]) == 21 + (min(days, 4) - 1) * 24
    assert shadow["optimal"] <= shadow["rules"] + 0.01
    assert shadow["optimal"] <= shadow["self_consumption"] + 0.01
    summary = result.attributes["powerwall_action"]["optimizer_shadow_summary"]
    assert summary["optimal"] == shadow["optimal"]


def negative_midday_price(ts: datetime.datetime) -> float:
    """The default price shape with negative prices at night and at noon, every day."""
    if ts.hour in NEGATIVE_HOURS:
        return -0.4
    return 1.0 + (1.5 if 17 <= ts.hour <= 20 else 0.6 if 7 <= ts.hour <= 16 else 0.0) + ts.hour / 100


BUY_TO_SELL = CHARGING_TYPES["grid_charge_to_sell"]["emoji"]


def test_optimiser_follows_a_rule_switch_that_needs_many_rounds() -> None:
    """Forbidding a sale moves it to the next best hour, which is forbidden in the next round: with negative prices
    every day it takes more than 6 rounds before no sale is left that belongs to Buy to sell (the limit used to be 6)."""
    engine, _ = planned(18, 50, {"optimizer_control": True, "grid_charge_to_sell": False}, price_fn=negative_midday_price, days=3)
    assert engine.optimizer_shadow["controls"] and engine.optimizer_shadow["converged"]
    assert [ts for ts, sale in sales(engine).items() if sale["emoji"] == BUY_TO_SELL] == []
    # the switch on: the same plan does use Buy to sell (the check above is not trivial)
    on, _ = planned(18, 50, {"optimizer_control": True, "grid_charge_to_sell": True}, price_fn=negative_midday_price, days=3)
    assert [ts for ts, sale in sales(on).items() if sale["emoji"] == BUY_TO_SELL]


def test_rules_control_the_battery_when_the_optimiser_does_not_settle(monkeypatch) -> None:
    """A plan that still has actions of switched off rules after the last round is not used: the rules take over."""
    from custom_components.battmind.engine import optimizer as optimizer_module

    monkeypatch.setattr(optimizer_module.optimize_with_rules, "__defaults__", (1,))
    engine, result = planned(18, 50, {"optimizer_control": True, "grid_charge_to_sell": False}, price_fn=negative_midday_price, days=3)
    shadow = engine.optimizer_shadow
    assert shadow["converged"] is False and not shadow.get("controls")
    assert result.attributes["powerwall_action"]["optimizer_shadow_summary"]["converged"] is False
    assert result.states["powerwall_action"]  # a valid plan from the rules


def _not_finite(value, depth: int = 0) -> list:
    """Paths of NaN / infinity in nested dicts, lists and tuples."""
    found: list = []
    if depth > 8:
        return found
    if isinstance(value, float) and not math.isfinite(value):
        found.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            found += _not_finite(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            found += _not_finite(item, depth + 1)
    return found


@pytest.mark.parametrize("optimizer_control", [False, True])
@pytest.mark.parametrize("bad", [float("nan"), float("inf")], ids=["nan", "inf"])
def test_a_price_that_is_not_a_number_does_not_reach_the_plan(bad: float, optimizer_control: bool) -> None:
    """One broken hour price used to make the totals NaN (or a sale in an hour that earns infinity)."""

    def price(ts: datetime.datetime) -> float:
        return bad if (ts.date() - DAY).days == 1 and ts.hour == 14 else negative_midday_price(ts)

    engine, result = planned(3, 30, {"optimizer_control": optimizer_control}, solar=True, price_fn=price)
    assert _not_finite(result.attributes) == [] and _not_finite(engine.plan) == [] and _not_finite(engine.optimizer_shadow) == []
    assert all(math.isfinite(value) for value in engine.price_provider.get_buy_prices().values())
    assert datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(14)) not in engine.price_provider.get_buy_prices()


UNSUPPORTED_ATTRIBUTES = {
    "grid_charging": "charge_timestamps",
    "force_discharge": "force_discharge_timestamps",
    "force_solar_only_charging": "force_solar_only_charging_timestamps",
    "blocked_solar_charge": "blocked_solar_charge_timestamps",
}


@pytest.mark.parametrize("optimizer_control", [False, True])
@pytest.mark.parametrize("action", sorted(UNSUPPORTED_ATTRIBUTES))
def test_an_unsupported_action_is_not_announced_for_any_hour(action: str, optimizer_control: bool) -> None:
    """BattMind never plans an action the inverter can't run: the hours of the plan are listed under the actions that
    run, for dashboards and automations (the hours without another action run discharge_allowed instead of
    force_solar_only_charging)."""
    engine, result = planned(3, 30, {"optimizer_control": optimizer_control}, solar=True, options={"unsupported_actions": [action]})
    attributes = result.attributes["powerwall_action"]
    assert attributes[UNSUPPORTED_ATTRIBUTES[action]] == []
    assert result.states["powerwall_action"] != action
    # every planned hour is listed under an action that runs (the hours without one run discharge_allowed)
    running = ["discharge_timestamps", *(attribute for name, attribute in UNSUPPORTED_ATTRIBUTES.items() if name != action)]
    announced = set().union(*(set(attributes[name]) for name in running))
    assert {row["hour"] for row in attributes["battery_level_flow"]} <= announced


def spread_price(ts: datetime.datetime) -> float:
    """Cheap at night, dear in the evening, in between a middle price."""
    return 0.3 if ts.hour < 6 else (4.0 if 17 <= ts.hour <= 20 else 1.5)


def test_an_hour_that_charges_the_battery_is_not_also_held_back() -> None:
    """Profit only / Prioritise by energy cost hold discharging back before the charge hours are planned: an hour that
    gets a charge loses its hold (its reason and level would be stale)."""
    now = datetime.datetime.combine(DAY, datetime.time(2, 30))
    engine = BattMindEngine(build_config({**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 1, "powerwall_charge_discharge_loss": 0.0}), "test", TEXTS)
    assert engine.run_job(realistic_snapshot(now, 40, price_fn=spread_price), engine.startup, {"power_values": _power_values_db()}).error is None
    for ago, pct, price in ((129, 50, 0.72), (12, 5, 0.92)):
        engine.charging_history_db[now.replace(minute=0) - datetime.timedelta(hours=ago)] = {
            "charged": {"percentage": float(pct), "kWh": pct / 10, "kWh_from_grid": pct / 10, "kWh_from_local_energy": 0.0, "cost": pct / 10 * price, "price": price}
        }
    settings = {"optimizer_control": False, "only_discharge_on_profit": True, "prioritize_discharge_hours_by_energy_cost": True}
    result = engine.run_job(realistic_snapshot(now, 40, settings, price_fn=spread_price), engine.charge_if_needed, True)
    assert result.error is None, result.error
    day = engine.plan[0]
    held, charged = {ts.hour for ts in day["blocked_discharge_timestamps"]}, {ts.hour for ts in day["charging_sessions"]}
    assert charged, "the scenario charges"
    assert not held & charged


@pytest.mark.parametrize("hour", [0, 12])
def test_profit_of_an_optimised_sale_is_after_what_the_kwh_cost_in_the_battery(hour: int) -> None:
    """The plan shows what a sale earns: sell price minus the cost of the kWh in the battery (not the revenue).

    The default wear is 0.10 kr/kWh, so the profit per kWh is at least that much less than the sell price."""
    engine, _ = planned(hour, 5, {"optimizer_control": True, "grid_charge_to_sell": True, "most_profit": True}, solar=True)
    sell = {row["hour"]: row["sell"] for row in engine.optimizer_shadow["hours"]}
    sold = list(sales(engine).items())
    assert sold, "the scenario has to sell"
    for timestamp, sale in sold:
        revenue = sale["kwh"] * sell[timestamp.replace(minute=0)]
        assert sale["profit"] <= revenue - sale["kwh"] * 0.10 + 0.01


def test_an_optimised_sale_shows_what_it_is_worth_used_instead_and_the_gain() -> None:
    """A sale instead of using and a sale of energy bought cheaply show what their kWh would be worth used in the house
    instead and the gain compared with that (kWh x sell price - worth used); the profit after the battery cost stays."""
    engine, _ = planned(0, 5, {"optimizer_control": True, "grid_charge_to_sell": True, "most_profit": True}, solar=True)
    worth_label = next(value for key, value in TEXTS.items() if key.endswith(".worth_used_instead"))
    gain_label = next(value for key, value in TEXTS.items() if key.endswith(".gain_vs_use"))
    no_numbers = next(value for key, value in TEXTS.items() if key.endswith(".worth_more_sold_now"))
    compared = 0
    for timestamp, sale in sales(engine).items():
        worth = re.search(rf"{re.escape(worth_label)}: \*\*(-?[\d.]+) ", sale["reason"])
        if worth is None:
            continue
        compared += 1
        gain = re.search(rf"{re.escape(gain_label)}: \*\*(-?[\d.]+) ", sale["reason"])
        price = float(re.search(r"kWh / (-?[\d.]+) ", sale["reason"]).group(1))
        assert gain is not None, sale["reason"]
        assert no_numbers not in sale["reason"]  # the numbers replace the sentence
        assert float(gain.group(1)) == pytest.approx(sale["kwh"] * price - float(worth.group(1)), abs=0.02), timestamp
    assert compared, "the scenario has to sell instead of using"


def test_profit_requirements_are_shown_as_a_steering_figure_for_every_plan() -> None:
    """The optimisation adds the profit requirements to the cost of its actions (not money): they are reported next
    to the real totals, calculated the same way for the optimal plan, the rules and plain self consumption."""
    zero_engine, _ = planned(3, 30, {"optimizer_control": True}, solar=True)
    assert zero_engine.optimizer_shadow["requirements"] == {"optimal": 0.0, "rules": 0.0, "self_consumption": 0.0}

    engine, result = planned(3, 30, {"optimizer_control": True, "min_profit_per_kwh": 0.5, "min_total_profit": 1.0}, solar=True)
    requirements = engine.optimizer_shadow["requirements"]
    assert set(requirements) == {"optimal", "rules", "self_consumption"}
    # self consumption delivers the battery's kWh to the house: 0.50 per kWh out, no sales
    assert requirements["self_consumption"] > 0.0
    assert requirements["optimal"] > 0.0 and requirements["rules"] > 0.0
    assert result.attributes["powerwall_action"]["optimizer_shadow_summary"]["requirements"] == requirements
    overview = result.attributes["overview"]["overview"]
    assert f"{requirements['optimal']:.2f}" in overview.split("🎯", 1)[1].splitlines()[0]
    assert "🎯" not in zero_engine.last_overview


def test_a_target_on_another_day_shows_its_date_in_the_title(monkeypatch: pytest.MonkeyPatch) -> None:
    """"Dyreste timer prioriteret (17:00)" at 21:00 reads as today's (past) 17:00 when it is tomorrow's."""
    original = realistic_snapshot

    def pricier_tomorrow(*args, **kwargs) -> Snapshot:
        # no cheap night to charge in: the battery is kept from this evening for tomorrow
        snap = original(*args, **kwargs)
        for entity_id in ("sensor.price", "sensor.sell"):
            for row in snap.price_data["attributes"][entity_id]["raw_tomorrow"]:
                row["price"] = round(row["price"] + 1.0, 3)
        return snap

    monkeypatch.setattr(sys.modules[planned.__module__], "realistic_snapshot", pricier_tomorrow)
    no_grid_charging = {"cheapest_hour_fill_planner": False, "most_expensive_planner": False, "needed_before_max_level_planner": False, "grid_charge_to_sell": False}
    tomorrow = DAY + datetime.timedelta(days=1)
    for hour in (21, 22):
        engine, _ = planned(hour, 40, no_grid_charging)
        for day, kept_hours in ((DAY, range(hour, 24)), (tomorrow, range(7))):
            blocked = engine.plan[(day - DAY).days]["blocked_discharge_timestamps"]
            assert {ts.hour for ts in blocked} >= set(kept_hours), (hour, day)
            for kept_hour in kept_hours:
                reason = blocked[datetime.datetime.combine(day, datetime.time(kept_hour))]
                title = re.search(r"<summary>.*?\(([^()]*)\)</summary>", reason)
                # both days keep the battery for tomorrow's dearest hour; only the title of today's hours needs the date
                assert f"**{tomorrow:%d/%m} 18:00**" in reason, reason
                assert title and title.group(1) == ("18:00" if day == tomorrow else f"{tomorrow:%d/%m} 18:00"), reason


def test_battery_price_is_a_running_average() -> None:
    """Charged kWh come in at their price, used/sold kWh leave at the average (the price of the rest stays)."""
    from custom_components.battmind.engine.planner._helpers import _running_battery_price

    # 5 kWh at 2.00, 5 kWh charged at 1.00 -> 1.50
    assert _running_battery_price(5.0, 2.0, [(5.0, 5.0, 1.0, 0.5)]) == pytest.approx(1.5)
    # using 4 kWh doesn't change the price of the rest
    assert _running_battery_price(5.0, 2.0, [(5.0, 5.0, 1.0, 0.5), (-4.0, 0.0, 0.0, 0.0)]) == pytest.approx(1.5)
    # emptied and refilled with solar (sold for 0.50 otherwise): the old price is gone
    assert _running_battery_price(5.0, 2.0, [(-5.0, 0.0, 0.0, 0.0), (4.0, 0.0, 0.0, 0.5)]) == pytest.approx(0.5)
    # a charge hour with solar on top: the grid part at the grid price, the rest at the solar price
    assert _running_battery_price(0.0, 2.0, [(4.0, 1.0, 1.0, 0.5)]) == pytest.approx((1.0 + 3 * 0.5) / 4)
    # nothing in the battery: the start price
    assert _running_battery_price(0.0, 2.0, []) == 2.0


def test_a_forecast_day_with_quarter_prices_sells_at_most_a_quarter_of_the_rate_per_quarter() -> None:
    """A forecast day with 15-minute rows (Strømligning, Energy Price Forecast) has four sell periods per hour: a rule
    sells at most a quarter of the discharge rate in each, not the rate of a whole hour (rule plan; prices change every
    hour; 20 kWh at 90 %, 3 kW: the rate limits the sale, not the energy)."""
    engine, _ = planned(
        0, 90, {"optimizer_control": False, "usage_reserve": 0, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": False,
                "grid_charge_to_sell": True, "most_profit": False, "sell_excess_kwh_available": False},
        price_fn=lambda ts: 0.3 if ts.hour % 2 == 0 else 2.2, days=4, quarters=True,
        options={"powerwall_battery_size": 20.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.3, "powerwall_discharging_power": 3000},
    )
    quarter = abs(engine.max_kwh_discharging) / 4
    forecast_sales = [
        sale["kwh"] for day in engine.plan if isinstance(day, int) and day >= 2 for sale in engine.plan[day]["force_discharge_timestamps"].values()
    ]
    assert forecast_sales, "the forecast days sell"
    assert max(forecast_sales) <= quarter + 0.011, (max(forecast_sales), quarter)


def test_a_price_sensor_that_changes_to_a_subunit_keeps_the_plan_on_the_cached_prices() -> None:
    """Running with prices, then the sensor gives ct/kWh: it gives no prices (never 100 times too high), the plan stays on the
    prices it has, and nothing fails."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": False})
    cached = dict(engine.grid_price_cache["prices"])
    assert cached
    snap = realistic_snapshot(now, 40, {"optimizer_control": False})
    snap.price_data["attributes"]["sensor.price"]["unit_of_measurement"] = "ct/kWh"
    assert engine.run_job(snap, engine.update_grid_prices).error is None  # the hourly price update reads the sensor
    assert engine.price_provider.buy_prices_available() is False
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()]
    assert engine.grid_price_cache["prices"] == cached and engine.grid_price_cache["using_offline_prices"] is False  # the last successful prices


def test_an_hourly_provider_is_planned_for_whole_hours_next_to_a_quarter_hour_provider() -> None:
    """The reported case: Strømligning has hourly buy prices (02-05 cheap), Energi Data Service 15 minute prices that are
    dearer. The cheap hours are planned at the cheap price and for the whole hour, not as one dear quarter each."""
    now = datetime.datetime.combine(DAY, datetime.time(0, 30))
    options = {
        **OPTIONS,
        "energidataservice_sell_entity_id": "sensor.sell",
        "stromligning_buy_current_price": "sensor.sl",
        "powerwall_charging_power_limit": 1000.0,
    }

    def with_hourly_provider(settings: dict | None) -> Snapshot:
        snap = realistic_snapshot(now, 5, settings, quarters=True)
        snap.price_data["attributes"]["sensor.sl"] = {
            "prices": [{"start": datetime.datetime.combine(DAY, datetime.time(hour)).isoformat(), "price": 0.1} for hour in range(2, 6)]
        }
        return snap

    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(with_hourly_provider(None), engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(with_hourly_provider({}), engine.charge_if_needed, True)
    assert result.error is None, result.error

    provider = engine.price_provider
    assert provider.buy_periods_in_hour(datetime.datetime.combine(DAY, datetime.time(3))) == 4
    assert provider.get_buy_price(datetime.datetime.combine(DAY, datetime.time(3, 45))) == pytest.approx(0.1)
    cheap = [timestamp for timestamp in charge_hours(engine) if timestamp.date() == DAY and 2 <= timestamp.hour < 6]
    assert {timestamp.hour for timestamp in cheap} == {2, 3, 4, 5}
    assert all(engine.charge_hours[timestamp]["Price"] == pytest.approx(0.1) for timestamp in cheap)
    # every cheap hour is a full hour at the charge power (1 kWh), however many periods it is planned in
    per_hour = _kwh_per_hour(engine)
    assert all(per_hour[datetime.datetime.combine(DAY, datetime.time(hour))] == pytest.approx(1.0, abs=0.02) for hour in (2, 3, 4, 5)), per_hour


def test_cheapest_hours_rule_books_whole_hours_on_forecast_days_next_to_15_minute_prices() -> None:
    """Energi Data Service alone: 15 minute prices today and tomorrow, an hourly forecast after that. The hourly forecast
    prices are repeated over the periods of their hour, and the rule books every period of the hour it picks (it used to
    book one period of each hour on those days, a quarter of the charge power)."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 5, "powerwall_charging_power_limit": 1000.0}

    def snap(settings: dict | None) -> Snapshot:
        snapshot_ = realistic_snapshot(now, 5, settings)
        for entity in ("sensor.price", "sensor.sell"):
            attributes = snapshot_.price_data["attributes"][entity]
            for key in ("raw_today", "raw_tomorrow"):
                attributes[key] = [
                    {**row, "hour": (datetime.datetime.fromisoformat(row["hour"]) + datetime.timedelta(minutes=15 * quarter)).isoformat()}
                    for row in attributes[key]
                    for quarter in range(4)
                ]
        return snapshot_

    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(snap(None), engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(snap(_only("cheapest_hour_fill_planner")), engine.charge_if_needed, True)
    assert result.error is None, result.error

    forecast_hour = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(12))
    assert engine.price_provider.buy_periods_in_hour(forecast_hour) == 4
    booked: dict[datetime.datetime, float] = {}
    for timestamp in charge_hours(engine):
        if timestamp.date() >= DAY + datetime.timedelta(days=2):
            booked[timestamp.replace(minute=0)] = booked.get(timestamp.replace(minute=0), 0.0) + engine.charge_hours[timestamp]["kWh"]
    assert sum(booked.values()) >= 4.0, booked
    # every booked hour is a whole hour at the charge power (1 kWh), except the last one that ends the need
    assert sum(1 for kwh in booked.values() if kwh >= 0.99) >= len(booked) - 1, booked
    # and never more than the charge power in an hour
    assert all(kwh <= 1.0 + 0.01 for kwh in booked.values()), booked


def test_the_periods_of_an_hour_are_booked_cheapest_first_and_never_when_over() -> None:
    from datetime import datetime as dt, timedelta
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.charging import ChargingHours
    from custom_components.battmind.engine.planner.future.charge_rules import FutureChargeRules

    def at(hour: int, minute: int) -> dt:
        return dt.combine(DAY, datetime.time(hour, minute))

    prices = {at(3, 0): 1.0, at(3, 15): 0.5, at(3, 30): 1.0, at(3, 45): 0.8, at(4, 0): 1.2, at(4, 15): 1.0, at(4, 30): 1.0, at(4, 45): 1.0}
    provider = SimpleNamespace(buy_period_end=lambda ts: min([other for other in prices if ts < other < ts.replace(minute=0) + timedelta(hours=1)] or [ts.replace(minute=0) + timedelta(hours=1)]))
    engine = SimpleNamespace(price_provider=provider, now=lambda: at(3, 20))
    engine.period_has_ended = lambda ts: ChargingHours.period_has_ended(engine, ts)
    ctx = SimpleNamespace(grid_prices=prices, now=at(3, 20), grid_hour_prices={at(3, 0): 0.825, at(4, 0): 1.05})
    # 03:00 is over (03:15 is running): the others cheapest first, the earlier one on the same price
    assert ChargingHours.periods_of_hour_by_price(engine, ctx, at(3, 45)) == [at(3, 15), at(3, 45), at(3, 30)]
    assert ChargingHours.periods_of_hour_by_price(engine, ctx, at(4, 0)) == [at(4, 15), at(4, 30), at(4, 45), at(4, 0)]
    assert ChargingHours.periods_of_hour_by_price(engine, ctx, at(9, 0)) == []
    # the price of an hour is the average of its periods; a price repeated over the whole hour stays exactly that price
    hourly = SimpleNamespace(grid_prices={at(5, 0): 0.1, at(6, 0): 0.3, at(6, 30): 0.3}, grid_hour_prices={at(5, 0): 0.1000000001, at(6, 0): 0.3000000001})
    assert FutureChargeRules.hour_prices(engine, ctx) == {at(3, 0): 0.825, at(4, 0): 1.05}
    assert FutureChargeRules.hour_prices(engine, hourly) == {at(5, 0): 0.1, at(6, 0): 0.3}


def test_a_gap_in_an_hour_gives_periods_that_do_not_overlap() -> None:
    from custom_components.battmind.prices import CombinedPriceProvider
    from custom_components.battmind.const import default_options

    provider = CombinedPriceProvider(build_config(default_options()), [])
    hour = datetime.datetime.combine(DAY, datetime.time(2))
    provider.buy_prices = {hour: 1.0, hour + datetime.timedelta(minutes=30): 1.0, hour + datetime.timedelta(minutes=45): 1.0}
    assert provider.buy_period_end(hour) == hour + datetime.timedelta(minutes=30)
    assert provider.buy_period_end(hour + datetime.timedelta(minutes=30)) == hour + datetime.timedelta(minutes=45)
    assert provider.buy_period_end(hour + datetime.timedelta(minutes=45)) == hour + datetime.timedelta(hours=1)
    # an hour without prices of its own (from the price history) is one period
    assert provider.buy_period_end(hour + datetime.timedelta(hours=3)) == hour + datetime.timedelta(hours=4)


@pytest.mark.parametrize("quarters", [False, True], ids=["hourly", "quarters"])
def test_a_charge_added_later_in_the_day_keeps_the_levels_before_it(quarters: bool, monkeypatch) -> None:
    """add_charging_to_days recomputes the flow from the hour before the charge: that hour starts where the hour before it
    ends, not at the battery level now. From an empty battery that is charged in the first hours, a later charge (buy to
    sell) made the plan forget the earlier charges until the next recalculation, so the rules sized their sales and the
    room in the battery on levels that were wrong. After every added charge the flow is what a recalculation from now
    gives."""
    from custom_components.battmind.engine.planner.future.support import FutureSupport

    original = FutureSupport.add_charging_to_days
    checked: list = []

    def add_charging_to_days(self, ctx, timestamp):
        original(self, ctx, timestamp)
        recalculated = deepcopy(ctx.charging_plan)
        for day in range(ctx.amount_of_days):
            self.battery_level_flow_prediction(
                recalculated, ctx.config, ctx.efficiency, ctx.forecast_type, ctx.get_battery_level, ctx.kwh_to_percentage, ctx.max_kwh_charging,
                ctx.max_kwh_discharging, ctx.now, day, ctx.now.hour if day == 0 else 0, reset_hour=True,
            )
        for day in range(ctx.amount_of_days):
            for hour, flow in ctx.charging_plan[day]["battery_level_flow"].items():
                assert sum(flow) == pytest.approx(sum(recalculated[day]["battery_level_flow"][hour]), abs=1e-6), (timestamp, day, hour)
        checked.append(timestamp)

    monkeypatch.setattr(FutureSupport, "add_charging_to_days", add_charging_to_days)
    planned(0, 10.0, {**OFF, "grid_charge_to_sell": True}, options={"powerwall_battery_size": 10.0}, quarters=quarters)
    # charges after the first hours were added (the case the bug needs)
    assert any(timestamp.hour >= 2 for timestamp in checked) and any(timestamp.hour < 2 for timestamp in checked)
    # also on a later day, where the day starts at the end of the day before
    assert any(timestamp.date() > min(checked).date() and timestamp.hour >= 2 for timestamp in checked), checked
