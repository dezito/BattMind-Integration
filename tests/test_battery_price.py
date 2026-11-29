"""The price of the energy in the battery before the charging history has one, and hours without any price in the plan.
A price that is not there is never taken as 0."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.utils.helpers import day_of_week

from .test_engine import DAY, OPTIONS, TEXTS, _power_values_db, snapshot, started_engine
from .test_planner_rules import OFF, realistic_snapshot

NOW = datetime.datetime.combine(DAY, datetime.time(12, 0))
YESTERDAY_23 = datetime.datetime.combine(DAY - datetime.timedelta(days=1), datetime.time(23))
WEAR = 0.10


def _charging(hours: list[datetime.datetime], solar: bool = False):
    """power_values() with 1 kWh charged in each of these hours, from the grid or from the sun."""
    ends = {hour.replace(minute=59, second=59) for hour in hours}

    def power_values(_start, end) -> dict:
        charged = 1000.0 if end in ends else 0.0
        return {"powerwall_charging_consumption": charged, "power_consumption_without_all_exclusion": 0.0, "solar_production": 5000.0 if solar else 0.0}

    return power_values


def _history_by_clock_hour(base: float) -> dict:
    """A price that tells the clock hour and the weekday: base + hour / 10 + weekday / 100 (an older, other price behind it)."""
    return {hour: {weekday: [base + hour / 10 + weekday / 100, 99.0] for weekday in range(7)} for hour in range(24)}


def _empty_history() -> dict:
    """The shape of a new installation's price history: every hour and weekday, without prices."""
    return {name: {hour: {weekday: [] for weekday in range(7)} for hour in range(24)} for name in ("history", "history_sell")}


def _engine(monkeypatch, charged: list[datetime.datetime], solar: bool = False, prices: dict | None = None, history: dict | None = None,
            options: dict | None = None):
    engine = started_engine(NOW, 100.0, options={"powerwall_wear_cost_per_kwh": WEAR, **(options or {})})
    engine.kwh_avg_prices_db = history or _empty_history()
    monkeypatch.setattr(engine, "power_values", _charging(charged, solar))
    monkeypatch.setattr(engine, "get_grid_prices", lambda update_prices=False: prices or {})
    monkeypatch.setattr(engine, "get_sell_prices", lambda update_prices=False: {})
    return engine


def _run(engine, func, *args):
    result = engine.run_job(snapshot(NOW, 100.0), func, *args)
    assert result.error is None, result.error
    return result.value


@pytest.mark.parametrize(("solar", "key"), [(False, "history"), (True, "history_sell")], ids=["bought", "from the sun"])
def test_the_price_history_is_read_at_the_clock_hour_not_at_the_hours_gone_back(monkeypatch, solar: bool, key: str) -> None:
    """23:00 yesterday is 13 hours back at 12:00: its price is the one of 23:00, the newest of that weekday."""
    history = {"history": _history_by_clock_hour(1.0), "history_sell": _history_by_clock_hour(1.0)}
    engine = _engine(monkeypatch, [YESTERDAY_23], solar=solar, history=history)
    _run(engine, engine.get_powerwall_kwh_price)
    expected = 1.0 + 2.3 + day_of_week(YESTERDAY_23) / 100
    assert history[key][23][day_of_week(YESTERDAY_23)][0] == pytest.approx(expected)
    assert engine.powerwall_price_details["kwh_price_list"] == [pytest.approx(expected, abs=0.001)]


def test_an_hour_without_a_price_is_left_out_of_the_battery_price_never_counted_as_free(monkeypatch) -> None:
    engine = _engine(monkeypatch, [NOW, YESTERDAY_23], prices={NOW: 2.0})
    price = _run(engine, engine.get_powerwall_kwh_price)
    assert engine.powerwall_price_details["kwh_price_list"] == [2.0]
    assert price == pytest.approx(2.3222, abs=0.0001)  # 2.0 + the loss of 10 % (0.2222) + the wear 0.10


def test_an_hour_without_a_price_still_counts_as_energy_in_the_battery(monkeypatch) -> None:
    """1.5 kWh in the battery: the newest 1 kWh has no price, the one before 2.0. The older one at 9.0 is long used."""
    hours = [NOW, NOW - datetime.timedelta(hours=1), NOW - datetime.timedelta(hours=2)]
    engine = _engine(monkeypatch, hours, prices={hours[1]: 2.0, hours[2]: 9.0})
    minimum = engine.config["solar"]["powerwall_battery_level_min"]
    monkeypatch.setattr(engine, "get_battery_level", lambda *args, **kwargs: minimum + engine.kwh_to_percentage(1.5))
    _run(engine, engine.battery_unit_price)
    assert engine.powerwall_price_details["kwh_price_list"] == [2.0]


def test_an_hour_charged_from_the_sun_alone_needs_no_buy_price(monkeypatch) -> None:
    history = {**_empty_history(), "history_sell": _history_by_clock_hour(1.0)}
    engine = _engine(monkeypatch, [YESTERDAY_23], solar=True, history=history)
    _run(engine, engine.get_powerwall_kwh_price)
    assert engine.powerwall_price_details["kwh_price_list"] == [pytest.approx(3.3 + day_of_week(YESTERDAY_23) / 100, abs=0.001)]


def test_a_failed_estimate_books_the_sell_price_with_loss_and_wear_once(monkeypatch) -> None:
    engine = _engine(monkeypatch, [NOW], prices={NOW: 2.0})

    def broken(_start, _end):
        raise RuntimeError("no readings")

    monkeypatch.setattr(engine, "power_values", broken)
    monkeypatch.setattr(engine, "_current_sell_price", lambda: 1.0)
    assert _run(engine, engine.battery_unit_price) == pytest.approx(1.0)
    assert _run(engine, engine.get_powerwall_kwh_price) == pytest.approx(1.2111, abs=0.0001)  # 1.0 + 0.1111 loss + 0.10 wear


def test_loss_and_wear_are_counted_once_by_every_user_of_the_battery_price(monkeypatch) -> None:
    """Without a unit price in the charging history the rules and the optimiser start from the estimate and add loss and wear
    themselves, as the booking's price already has them."""
    engine = _engine(monkeypatch, [NOW], prices={NOW: 2.0})

    def users() -> tuple:
        ctx = SimpleNamespace(
            charging_plan={0: {"start_of_day": NOW.replace(hour=0), "battery_level_flow": {}, "charging_sessions": {}}},
            battery_expenses={"unit": None}, current_hour=NOW, efficiency=0.9, config=engine.config,
            percentage_to_kwh=engine.percentage_to_kwh, get_battery_level=engine.get_battery_level,
            calc_battery_loss_cost=engine.calc_battery_loss_cost,
        )
        return engine._get_predicted_battery_cost(ctx, 0), engine.optimal_battery_kwh_cost(ctx, [], 0), engine.get_powerwall_kwh_price()

    (raw, loss, total), optimal, booked = _run(engine, users)
    once = pytest.approx(2.3222, abs=0.0001)  # 2.0 + the loss of 10 % (0.2222) + the wear 0.10; counted twice: 2.68
    assert (raw, loss) == (pytest.approx(2.0), pytest.approx(0.2222, abs=0.0001))
    assert total == once and optimal == once and booked == once


@pytest.mark.parametrize(
    ("charged", "level"),
    [([], 5.0), ([NOW - datetime.timedelta(hours=5)], 100.0)],
    ids=["nothing charged, empty", "no charge with a price, full"],
)
@pytest.mark.parametrize(
    ("power", "expected"),
    [(3000, 1.0), (2300, 1.5), (500, 2.25)],
    ids=["2 hours", "3 hours with the charging loss", "more hours than have a price"],
)
def test_without_a_priced_charge_the_cheapest_hours_of_the_last_day_give_the_price(
        monkeypatch, charged: list, level: float, power: int, expected: float) -> None:
    """A full charge from 10 to 100 % of 5 kWh takes 4.74 kWh from the grid (10 % loss): that many of the cheapest buy prices
    of the last 24 hours, less the refund of 0.5, whatever the battery holds now. The buy prices are 0.5, 1.5 (from the price
    history, stored without the refund), 2.5 and 4.5. Later and older hours do not count."""
    from_history = NOW - datetime.timedelta(hours=3)
    history = _empty_history()
    history["history"][from_history.hour][day_of_week(from_history)] = [1.5]
    prices = {NOW: 3.0, NOW - datetime.timedelta(hours=1): 1.0, NOW - datetime.timedelta(hours=2): 5.0,
              NOW + datetime.timedelta(hours=1): -10.0, NOW - datetime.timedelta(hours=24): -10.0}
    options = {"refund": 0.5, "powerwall_battery_size": 5.0, "powerwall_battery_level_min": 10, "powerwall_battery_level_max": 100,
               "powerwall_charging_power_limit": power, "powerwall_charge_discharge_loss": 0.1}
    engine = _engine(monkeypatch, charged, prices=prices, history=history, options=options)
    monkeypatch.setattr(engine, "get_battery_level", lambda *args, **kwargs: level)
    assert _run(engine, engine.battery_unit_price) == pytest.approx(expected)


def test_without_any_price_the_last_day_there_is_nothing_to_estimate_from(monkeypatch) -> None:
    engine = _engine(monkeypatch, [])
    assert _run(engine, engine.battery_unit_price) == 0.0


def test_wear_in_the_charging_history_is_per_kwh_not_per_charge(monkeypatch) -> None:
    """3.25 kWh in the battery: a 3 kWh charge (0.30 wear) and half of an older 0.5 kWh one (0.025), both bought at 2.0."""
    engine = _engine(monkeypatch, [])

    def charge(kwh: float) -> dict:
        return {"charged": {"kWh": kwh, "kWh_from_local_energy": 0.0, "cost": 2.0 * kwh, "price": 2.0}}

    engine.charging_history_db = {NOW - datetime.timedelta(hours=1): charge(3.0), NOW - datetime.timedelta(hours=2): charge(0.5)}
    monkeypatch.setattr(engine, "get_battery_level", lambda *args, **kwargs: engine.kwh_to_percentage(3.25))
    expenses = _run(engine, engine.current_battery_level_expenses)
    assert expenses["kwh"] == pytest.approx(3.25)
    assert expenses["cost_wear"] == pytest.approx(0.325)
    assert expenses["cost_with_loss_and_wear"] == pytest.approx(expenses["cost"] + expenses["cost_loss"] + expenses["cost_wear"], abs=0.002)
    assert expenses["unit_with_loss_and_wear"] == pytest.approx(2.322, abs=0.001)  # 2.0 + 0.222 loss + 0.10 wear


def _plan_short_of_prices(settings: dict, refund: float, wear: float = WEAR) -> BattMindEngine:
    """Only today until 18:00 has a price (2.0), and there is no price history: the other hours have none."""
    now = datetime.datetime.combine(DAY, datetime.time(0, 30))

    def short_snapshot(plan_settings: dict | None = None):
        snap = realistic_snapshot(now, 5, plan_settings, price_fn=lambda _moment: 2.0)
        for entity in ("sensor.price", "sensor.sell"):
            attributes = snap.price_data["attributes"][entity]
            attributes.update(raw_today=[row for row in attributes["raw_today"] if int(row["hour"][11:13]) <= 18], raw_tomorrow=[],
                              tomorrow_valid=False, forecast=[])
        return snap

    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 2, "refund": refund,
               "powerwall_wear_cost_per_kwh": wear}
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(short_snapshot(), engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(short_snapshot(settings), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()]
    return engine


def test_an_hour_without_a_price_is_ranked_last_and_never_a_reason_to_charge() -> None:
    """With the refund every price here is -1.0: an unpriced hour at 0 would look the dearest of all, and the battery would
    be charged to cover it. With a wear of 1.0 no priced hour pays for a charge (0.11 for the paid loss), an hour at 0 would
    (1.11)."""
    # (negative prices off: that rule would fill the battery first and leave nothing for the most expensive hours to ask for)
    engine = _plan_short_of_prices({**OFF, "most_expensive_planner": True, "negative_price_planner": False}, refund=3.0, wear=1.0)
    kind = engine.forecast_type
    plan = engine.plan[0]
    unpriced = [hour for hour, row in plan["hour_cost_prediction"][kind].items() if row["price"] is None]
    assert unpriced == list(range(19, 24)) and all(plan["hour_cost_prediction"][kind][hour]["cost"] is None for hour in unpriced)
    assert all(plan["hour_cost_prediction"][kind][hour]["kwh"] > 0.0 for hour in unpriced)  # the house uses power all the same
    assert sorted(plan["sorted_hour_cost_prediction"][kind][-len(unpriced):]) == unpriced
    groups = plan["grouped_hour_cost_prediction"][kind]
    assert all((group["avg_price"] is None) == (group["hours"][0] in unpriced) for group in groups.values())
    assert not [hour for hour, session in engine.charge_hours.items() if isinstance(hour, datetime.datetime) and session.get("most_expensive_planner")]


@pytest.mark.parametrize("optimizer_control", [False, True])
def test_every_rule_plans_without_errors_with_hours_without_a_price(optimizer_control: bool) -> None:
    from custom_components.battmind.const import SWITCH_SETTINGS

    settings = {key: True for key in SWITCH_SETTINGS if key in OFF or key.endswith("_planner")}
    engine = _plan_short_of_prices({**settings, "optimizer_control": optimizer_control}, refund=3.0)
    assert any(row["price"] is None for row in engine.plan[1]["hour_cost_prediction"][engine.forecast_type].values())
