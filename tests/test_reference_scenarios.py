"""Reference scenarios: the whole plan of a few realistic days, locked to the result it gives today.

These tests do not say the plan is right. They make every change of the plan visible: a change to the planner that moves a
charge, a sale or a total fails here, and the new values are taken over on purpose, with the reason in the change. Only
structured results are locked (actions, kWh, timestamps, totals), never texts, so a translation never breaks them.

Every scenario is one planner run from the engine job, as the worker runs it. Besides the totals of the plan (which the
optimiser calculates on the average price of each hour) a scenario locks what the plan does when it is executed: from now
to the end of today, quarter by quarter, the action the production matchers (current_hour_in_charge_hours,
current_period_in_force_discharge) give for that quarter, priced at the price of that quarter. A charge hour charges at the
charge rate from the first quarter it matches until the kWh planned for the hour are in (charge_if_needed replans every
interval from the new level, so a planned charge stops when its kWh are in); a sale period sells its planned kWh at its own
sell price. It is an approximation of the runtime (no replanning, no solar, no house use), kept the same for every
scenario, so it shows where a plan buys and sells, not the bill.
"""
from __future__ import annotations

import datetime
from collections import defaultdict

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine, Snapshot
from custom_components.battmind.utils.helpers import reset_time_to_hour

from .test_engine import DAY, OPTIONS, SOLAR_SURPLUS, TEXTS, _power_values_db
from .test_planner_rules import OFF, realistic_snapshot, sales

QUARTER = datetime.timedelta(minutes=15)
# 15 minute prices that differ inside the hour: the average of every hour is the price of the hourly scenarios, so the
# optimiser (which plans on the average of an hour) sees the same hours, and only where in the hour it acts can differ
QUARTER_SHAPE = {0: 0.15, 15: -0.05, 30: -0.15, 45: 0.05}


def _shaped(snap: Snapshot) -> Snapshot:
    """Every 15 minute buy and sell price moved by QUARTER_SHAPE of its minute (realistic_snapshot(quarters=True) first)."""
    for entity in ("sensor.price", "sensor.sell"):
        for rows in snap.price_data["attributes"][entity].values():
            if isinstance(rows, list):
                for row in rows:
                    row["price"] = round(row["price"] + QUARTER_SHAPE[datetime.datetime.fromisoformat(row["hour"]).minute], 3)
    return snap


def _with_hourly_provider(snap: Snapshot) -> Snapshot:
    """Strømligning with hourly buy prices for 02-05 next to the 15 minute prices of Energi Data Service (cheap hours)."""
    snap.price_data["attributes"]["sensor.sl"] = {
        "prices": [{"start": datetime.datetime.combine(DAY, datetime.time(hour)).isoformat(), "price": 0.1} for hour in range(2, 6)]
    }
    return snap


def _run(hour: int, level: float, settings: dict, *, quarters: bool = False, shaped: bool = False, solar: bool = False,
         negative: bool = False, options: dict | None = None, modify=None):
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 2, **(options or {})}

    def snap(with_settings: dict | None) -> Snapshot:
        result = realistic_snapshot(now, level, with_settings, negative=negative, quarters=quarters, features_off=False)
        if shaped:
            result = _shaped(result)
        return modify(result) if modify else result

    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(snap(None), engine.startup, {"power_values": _power_values_db()}).error is None
    if solar:
        engine.solar_prediction_db = {day: {"total": SOLAR_SURPLUS, "total_sell": [0.5] * 24} for day in range(9)}
    result = engine.run_job(snap(settings), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()]
    return engine, result, now


def _price_at(prices: dict, moment: datetime.datetime) -> float:
    return prices[max(timestamp for timestamp in prices if timestamp <= moment)]


def _executed(engine: BattMindEngine, now: datetime.datetime) -> dict:
    """What the plan does from now to the end of today, quarter by quarter (see the module docstring)."""
    buy, sell = engine.price_provider.get_buy_prices(), engine.price_provider.get_sell_prices()
    left: dict = defaultdict(float)  # kWh still to charge per clock hour
    for timestamp, session in engine.charge_hours.items():
        if isinstance(timestamp, datetime.datetime):
            left[reset_time_to_hour(timestamp)] += float(session["kWh"])
    rate = engine.max_kwh_charging * QUARTER.total_seconds() / 3600
    sold_periods = engine.plan[0]["force_discharge_timestamps"]
    seen: set = set()
    totals = {"bought_kwh": 0.0, "bought_cost": 0.0, "sold_kwh": 0.0, "sold_income": 0.0, "charge_quarters": []}
    moment = now.replace(minute=now.minute - now.minute % 15)
    end = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time())
    try:
        while moment < end:
            engine.now = lambda moment=moment: moment  # the matchers read the time of the quarter
            key = engine.current_hour_in_charge_hours()
            hour = reset_time_to_hour(moment)
            if key is not None and left[hour] > 1e-9:
                kwh = min(left[hour], rate)
                left[hour] -= kwh
                totals["bought_kwh"] += kwh
                totals["bought_cost"] += kwh * _price_at(buy, moment)
                totals["charge_quarters"].append(f"{moment:%H:%M}")
            elif (period := engine.current_period_in_force_discharge()) is not None and period not in seen:
                seen.add(period)
                kwh = float(sold_periods[period]["kwh"])
                totals["sold_kwh"] += kwh
                totals["sold_income"] += kwh * _price_at(sell, moment)
            moment += QUARTER
    finally:
        del engine.now
    return {key: round(value, 2) if isinstance(value, float) else value for key, value in totals.items()}


def _summary(engine: BattMindEngine, result, now: datetime.datetime) -> dict:
    shadow = engine.optimizer_shadow or {}
    charges = {timestamp: session for timestamp, session in engine.charge_hours.items() if isinstance(timestamp, datetime.datetime)}
    return {
        "action": result.states["powerwall_action"],
        "charge": {f"{timestamp:%d %H:%M}": round(float(charges[timestamp]["kWh"]), 2) for timestamp in sorted(charges)},
        "sell": {f"{timestamp:%d %H:%M}": round(float(sale["kwh"]), 2) for timestamp, sale in sorted(sales(engine).items())},
        "totals": {key: shadow.get(key) for key in ("optimal", "rules", "self_consumption", "converged", "controls")},
        "executed": _executed(engine, now),
    }


SCENARIOS = {
    # the whole period optimisation on hourly prices: night cheap, evening dear (realistic_snapshot)
    "hourly_optimizer": lambda: _run(0, 20, {}),
    # the same hours with 15 minute prices that differ inside the hour; the battery needs only part of an hour's charge
    "quarters_optimizer_partial_charge": lambda: _run(0, 60, {}, quarters=True, shaped=True),
    # the rules (optimisation off), cheapest periods on 15 minute prices, a slow charger so the window is several hours
    "quarters_rules_cheapest_periods": lambda: _run(
        0, 20, {**OFF, "cheapest_hour_fill_planner": True}, quarters=True, shaped=True,
        options={"powerwall_charging_power_limit": 1000.0},
    ),
    # an hourly provider (Strømligning, cheap 02-05) before a 15 minute provider (Energi Data Service)
    "hourly_and_quarter_providers": lambda: _run(
        0, 20, {}, quarters=True, modify=_with_hourly_provider, options={"stromligning_buy_current_price": "sensor.sl"},
    ),
    # an evening with a nearly empty battery (the discharge power of a low level, item D, must keep this plan)
    "evening_low_level": lambda: _run(18, 12, {}),
    # solar surplus and negative prices at night and midday
    "solar_and_negative_prices": lambda: _run(0, 30, {}, solar=True, negative=True),
}

# The rules' totals of the optimiser scenarios (42.44 -> 42.88, 37.86 -> 38.81, 32.28 -> 33.18) changed when the plan
# started to keep the levels of the charges before a later one (charging_flow.py: a recalculation from a later hour
# started at the level now): the rule plan books its charges and sales on those levels now, and the optimiser's measure
# of that plan came out a little higher. The optimiser controls these scenarios: what is executed did not change
# Run with the switches that are on by default in their default state (the helpers' features_off=False). Measured one at a time,
# none of solar_forecast_correction, learn_battery_capacity, auto_forecast_type and export_stop_enabled
# moves these scenarios: there are no measurements for them to act on. forecast_error_reserve does move them (its minimum buffer
# raises the level the plan sells to) and is off by default, so the values below are the plan with it off.
EXPECTED: dict[str, dict] = {
    "hourly_optimizer": {
        "action": "grid_charging",
        "charge": {"22 00:00": 1.25, "22 01:00": 5.0, "22 02:00": 1.25, "22 03:00": 0.93, "23 00:00": 5.0, "23 01:00": 5.0, "23 21:00": 5.0,
                   "23 22:00": 5.0},
        "sell": {"22 19:00": 2.5, "22 20:00": 0.51, "23 19:00": 2.5, "23 20:00": 0.5},
        "totals": {"optimal": 38.73, "rules": 42.88, "self_consumption": 62.65, "converged": True, "controls": True},
        "executed": {"bought_kwh": 8.43, "bought_cost": 8.53, "sold_kwh": 3.01, "sold_income": 5.3,
                     "charge_quarters": ["00:30", "01:00", "01:15", "01:30", "01:45", "02:00", "03:00"]},
    },
    # the optimiser's hours are the same; a partial charge hour charges in its cheapest quarter (:30 of QUARTER_SHAPE, it was
    # executed from :00, the dearest: 4.53 for the same kWh), a whole hour in all four quarters, each at its own price.
    # The rules' total (what the rule plan would cost, compared on hourly averages) follows the cheapest periods rule
    "quarters_optimizer_partial_charge": {
        "action": "grid_charging",
        "charge": {
            "22 00:30": 1.25, "22 01:30": 1.25, "22 02:30": 1.25, "22 03:30": 0.47,
            **{f"23 {hour:02d}:{minute:02d}": 1.25 for hour in (0, 1, 21, 22) for minute in (0, 15, 30, 45)},
        },
        "sell": {"22 19:00": 1.25, "22 19:45": 1.25, "22 20:00": 0.51, "23 19:00": 1.25, "23 19:45": 1.25, "23 20:00": 0.5},
        "totals": {"optimal": 34.46, "rules": 38.81, "self_consumption": 58.23, "converged": True, "controls": True},
        "executed": {"bought_kwh": 4.22, "bought_cost": 3.64, "sold_kwh": 3.01, "sold_income": 5.63,
                     "charge_quarters": ["00:30", "01:30", "02:30", "03:30"]},
    },
    # cheapest periods picks its hours on the hourly averages (the night and 21-23, as on hourly prices) and books their
    # cheapest quarters, leaving out the :00 quarters of 21-23 (more than *increase for cheapest price* above the cheapest
    # hour); 00:00 and 00:15 are over at 00:30 and are no longer booked. The single :30 quarters from 07:30 are the most
    # expensive periods rule's cheapest quarters; every session runs in its own quarter, and a charge hour holds the battery
    # in its other quarters (it no longer discharges there and is charged again). Since the plan keeps the levels of the
    # charges before a later one, the rules see the battery the night fills: the quarters the old plan booked on levels that
    # forgot those charges (07:15-10:15, 14:30-16:30, 21:15, 21:45; at 11-16 it charged a full battery) are gone, today's purchase fell from 12.09 kWh / 14.62 to
    # 10.0 kWh / 11.43 and the sales from 4.4 kWh / 8.39 to 2.84 kWh / 5.44. Sell excess sells 0.32 kWh at 18:00, not
    # 1.25: Maximise profit's 1.2 kWh at 20:00 is already planned, and the full sale at 18:00 left the battery about
    # 0.9 kWh short of it (19:00 ended at 23.7 %, 20:00 at the minimum); now 20:00 ends just at the minimum
    "quarters_rules_cheapest_periods": {
        "action": "grid_charging",
        "charge": {
            **{f"22 {hour:02d}:{minute:02d}": 0.25 for hour in range(7) for minute in (0, 15, 30, 45) if (hour, minute) not in ((0, 0), (0, 15))},
            **{f"22 {hour:02d}:30": 0.25 for hour in range(7, 14)},
            "22 21:30": 0.25, **{f"22 {hour:02d}:{minute:02d}": 0.25 for hour in (22, 23) for minute in (15, 30, 45)},
            **{f"23 {hour:02d}:{minute:02d}": 0.25 for hour in range(7) for minute in (0, 15, 30, 45)},
            "23 08:30": 0.25, "23 09:30": 0.25, "23 10:30": 0.16, "23 12:30": 0.25, "23 13:30": 0.25, "23 14:30": 0.17, "23 16:15": 0.09,
            "23 16:30": 0.25,
        },
        "sell": {"22 17:00": 0.07, "22 18:00": 0.32, "22 19:00": 1.25, "22 20:00": 1.2, "23 18:00": 0.2, "23 19:00": 1.25, "23 20:00": 1.25},
        "totals": {"optimal": 43.03, "rules": 44.72, "self_consumption": 62.65, "converged": True, "controls": None},
        "executed": {"bought_kwh": 10.0, "bought_cost": 11.43, "sold_kwh": 2.84, "sold_income": 5.44,
                     "charge_quarters": [*(f"{hour:02d}:{minute:02d}" for hour in range(7) for minute in (0, 15, 30, 45))][2:]
                     + ["07:30", "08:30", "09:30", "10:30", "11:30", "12:30", "13:30", "21:30", "22:15", "22:30", "22:45", "23:15", "23:30",
                        "23:45"]},
    },
    # the hourly price is repeated over the quarters of its hour: a charge hour is one session per quarter at the same price,
    # executed as before; the rules' total follows the cheapest periods rule
    "hourly_and_quarter_providers": {
        "action": "discharge_allowed",
        "charge": {
            "22 02:00": 1.25, "22 03:00": 1.25, **{f"22 04:{minute:02d}": 1.25 for minute in (0, 15, 30, 45)}, "22 05:00": 1.25, "22 05:15": 0.68,
            **{f"23 {hour:02d}:{minute:02d}": 1.25 for hour in (0, 1, 21, 22) for minute in (0, 15, 30, 45)},
        },
        "sell": {"22 19:30": 1.25, "22 19:45": 1.25, "22 20:45": 0.51, "23 19:30": 1.25, "23 19:45": 1.25, "23 20:45": 0.5},
        "totals": {"optimal": 28.78, "rules": 33.18, "self_consumption": 60.88, "converged": True, "controls": True},
        "executed": {"bought_kwh": 9.43, "bought_cost": 0.94, "sold_kwh": 3.01, "sold_income": 5.3,
                     "charge_quarters": ["02:00", "03:00", "04:00", "04:15", "04:30", "04:45", "05:00", "05:15"]},
    },
    "evening_low_level": {
        "action": "force_solar_only_charging",
        "charge": {"23 00:00": 5.0, "23 01:00": 5.0, "23 21:00": 5.0, "23 22:00": 5.0},
        "sell": {"23 19:00": 2.5, "23 20:00": 0.5},
        "totals": {"optimal": 28.58, "rules": 32.21, "self_consumption": 41.9, "converged": True, "controls": True},
        "executed": {"bought_kwh": 0.0, "bought_cost": 0.0, "sold_kwh": 0.0, "sold_income": 0.0, "charge_quarters": []},
    },
    "solar_and_negative_prices": {
        "action": "force_discharge",
        "charge": {"22 01:00": 2.5, "22 02:00": 3.75, "22 03:00": 3.75, "22 12:00": 2.0, "22 13:00": 2.0, "23 00:00": 1.25, "23 21:00": 5.0,
                   "23 22:00": 5.0},
        "sell": {"22 00:00": 2.07, "22 10:00": 1.25, "22 11:00": 4.75, "22 19:00": 2.5, "22 20:00": 0.51, "23 19:00": 2.5, "23 20:00": 0.51},
        "totals": {"optimal": -24.93, "rules": -15.06, "self_consumption": 4.65, "converged": True, "controls": True},
        "executed": {"bought_kwh": 14.0, "bought_cost": -5.6, "sold_kwh": 11.08, "sold_income": 10.12,
                     "charge_quarters": ["01:00", "01:15", "02:00", "02:15", "02:30", "03:00", "03:15", "03:30", "12:00", "12:15", "13:00",
                                         "13:15"]},
    },
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_reference_scenario_is_locked(name: str) -> None:
    """The scenario gives exactly the locked result. A change here is a change of the plan: take the new value over only
    with the reason for the change (the message holds the new summary)."""
    engine, result, now = SCENARIOS[name]()
    summary = _summary(engine, result, now)
    assert summary == EXPECTED.get(name), f"{name!r}: {summary!r},"
