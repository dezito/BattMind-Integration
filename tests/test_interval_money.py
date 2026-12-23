"""Money for energy over time is computed with the price of every interval; where only an hourly figure exists (the use of the
house in an hour, the solar forecast of an hour) it is the average of the hour's intervals, never the price of its first one."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine

from .test_engine import DAY, OPTIONS, TEXTS, TZ, _power_values_db, snapshot
from .test_planner_rules import OFF, realistic_snapshot

NIGHT = datetime.datetime.combine(DAY, datetime.time(0, 30))
# an hour from 06:00: its first quarter is almost free, the hour costs 2.275 on average
MISLEADING = {0: 0.1, 15: 3.0, 30: 3.0, 45: 3.0}
NL = chr(10)  # (a line break of the history table)

HOUR_AVERAGE = 2.275


def _misleading_snapshot(settings: dict | None, battery_level: float):
    """15 minute prices: 0.2 all night, from 06:00 every hour is MISLEADING."""
    snap = realistic_snapshot(NIGHT, battery_level, settings, price_fn=lambda _hour: 0.2, quarters=True)
    for entity in ("sensor.price", "sensor.sell"):
        for rows in snap.price_data["attributes"][entity].values():
            if not isinstance(rows, list):
                continue
            for row in rows:
                start = datetime.datetime.fromisoformat(row["hour"])
                if start.hour >= 6:
                    row["price"] = MISLEADING[start.minute] - (0.0 if entity == "sensor.price" else 0.05)
                elif entity == "sensor.sell":
                    row["price"] = 0.15
    return snap


def _plan(settings: dict, battery_level: float, charges: dict | None = None) -> BattMindEngine:
    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 2}
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(_misleading_snapshot(None, battery_level), engine.startup, {"power_values": _power_values_db()}).error is None
    if charges:
        engine.charging_history_db = charges
    result = engine.run_job(_misleading_snapshot(settings, battery_level), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()]
    return engine


def _charged_by(engine: BattMindEngine, rule: str) -> list[datetime.datetime]:
    return sorted(ts for ts, session in engine.charge_hours.items() if isinstance(ts, datetime.datetime) and session.get(rule))


def test_the_use_of_an_hour_is_priced_at_the_average_of_its_intervals() -> None:
    engine = _plan(OFF, 20.0)
    rows = engine.plan[0]["hour_cost_prediction"][engine.forecast_type]
    assert [rows[hour]["price"] for hour in (3, 6, 18)] == pytest.approx([0.2, HOUR_AVERAGE, HOUR_AVERAGE])
    assert rows[18]["cost"] == pytest.approx(HOUR_AVERAGE * rows[18]["kwh"])


@pytest.mark.parametrize("rule", ["cheapest_hour_fill_planner", "most_expensive_planner"])
def test_a_charge_rule_sees_what_the_use_of_an_hour_costs_not_its_first_interval(rule: str) -> None:
    """A kWh charged at 0.2 costs 0.32 out of the battery: using it pays in hours of 2.275, not in a price of 0.1. What is
    charged is charged in cheap intervals (0.2 at night, or a first quarter at 0.1), never in one at 3.0."""
    engine = _plan({**OFF, "most_expensive_planner": False, "negative_price_planner": False, rule: True}, 10.0)
    charged = _charged_by(engine, rule)
    prices = {ts: session["Price"] for ts, session in engine.charge_hours.items() if ts in charged}
    assert charged and max(prices.values()) <= 0.2


def test_only_discharge_on_profit_compares_the_battery_with_the_price_of_the_whole_hour() -> None:
    """The energy in the battery was bought at 1.0 (1.21 out of it): an hour of 2.275 is not held back for its first quarter."""
    charges = {NIGHT.replace(minute=0) - datetime.timedelta(hours=1): {"charged": {"kWh": 8.0, "price": 1.0, "cost": 8.0, "kWh_from_local_energy": 0.0}}}
    settings = {**OFF, "only_discharge_on_profit": True, "most_expensive_planner": False,
                "prioritize_discharge_hours_by_energy_cost": False, "negative_price_planner": False}
    engine = _plan(settings, 80.0, charges=charges)
    no_profit = TEXTS["ui.reason.title.no_profit"]  # (a sale rule may still hold an hour to sell in a dear interval)
    assert not [timestamp for timestamp, reason in engine.plan[0]["blocked_discharge_timestamps"].items()
                if timestamp.hour >= 6 and no_profit in str(reason)]


HOUR = datetime.datetime.combine(DAY, datetime.time(12))
BUY = {0: 1.0, 15: 4.0, 30: 2.0, 45: 3.0}  # 2.5 on average
SELL = {0: 0.5, 15: 3.5, 30: 1.5, 45: 2.5}  # 2.0 on average


def _slots(prices: dict[int, float]) -> dict:
    return {HOUR + datetime.timedelta(minutes=minute): price for minute, price in prices.items()}


def _measured(monkeypatch, *, charge: dict | None = None, discharge: dict | None = None, solar: dict | None = None, house: float = 500.0,
              buy: dict | None = None, sell: dict | None = None, refund: float = 0.0, now: datetime.datetime | None = None,
              house_lost: tuple[int, ...] = (), car: float | None = None, options: dict | None = None):
    """The raw readings of the hour from 12:00: {first minute of a quarter: W} for what the battery and the sun did in it."""
    options = {**OPTIONS, "refund": refund, "production_entity_id": "sensor.solar",
               "power_consumption_entity_id_include_powerwall_charging": False,
               "power_consumption_entity_id_include_powerwall_discharging": True, **(options or {})}
    now = now or HOUR.replace(minute=59)
    if car is not None:  # a consumer the consumption forecast ignores, behind the house meter (house is the meter with it)
        options["ignore_consumption_from_entity_ids"] = ["sensor.car"]
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    snap = snapshot(now, 50.0)
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None

    def rows(values: dict) -> list:
        starts = [HOUR + datetime.timedelta(minutes=minute) for minute in (0, 15, 30, 45)]
        found = [((HOUR - datetime.timedelta(hours=2)).replace(tzinfo=TZ).timestamp(), 0.0)]
        return found + [(start.replace(tzinfo=TZ).timestamp(), float(values.get(start.minute, 0.0))) for start in starts if start <= now]

    battery = {minute: -watt for minute, watt in (charge or {}).items()}  # (charging reads below 0)
    battery.update(discharge or {})
    snap.buffers = {"sensor.battery_power": rows(battery), "sensor.solar": rows(solar or {}),
                    "sensor.consumption": rows({minute: house for minute in (0, 15, 30, 45)})}
    snap.buffers["sensor.consumption"] = [
        (ts, None if datetime.datetime.fromtimestamp(ts, TZ).minute in house_lost and ts >= HOUR.replace(tzinfo=TZ).timestamp() else value)
        for ts, value in snap.buffers["sensor.consumption"]
    ]
    if car is not None:
        snap.buffers["sensor.car"] = rows({minute: car for minute in (0, 15, 30, 45)})
        snap.units["sensor.car"] = "W"
    monkeypatch.setattr(engine, "get_grid_prices", lambda update_prices=False: _slots(buy or BUY))
    monkeypatch.setattr(engine, "get_sell_prices", lambda update_prices=False: _slots(sell or SELL))
    return engine, snap


def _book(engine, snap, battery_price: float = 1.0, recorded: dict | None = None) -> dict:
    result = engine.run_job(snap, engine.charging_history, HOUR, False, None, battery_price, recorded)
    assert result.error is None, result.error
    return result.value


def test_a_charge_is_booked_at_the_price_of_the_interval_it_was_charged_in(monkeypatch) -> None:
    """1 kWh from the grid in the last quarter, at 3.0: that is what it cost, not the 1.0 of the first one."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}))
    assert session["charged"]["kWh"] == pytest.approx(1.0, abs=0.03)
    assert session["charged"]["price"] == pytest.approx(3.0, abs=0.001)
    assert session["charged"]["cost"] == pytest.approx(3.0 * session["charged"]["kWh"], abs=0.01)
    assert session["prices"]["buy_price"] == pytest.approx(2.5)  # the figure of the hour: the average of its intervals


def test_charging_in_two_intervals_adds_up_what_each_cost_and_the_refund_is_taken_off(monkeypatch) -> None:
    """0.75 kWh at 1.0 and 0.25 kWh at 4.0, both less the refund of 0.5: 0.75 x 0.5 + 0.25 x 3.5 = 1.25."""
    session = _book(*_measured(monkeypatch, charge={0: 3000, 15: 1000}, refund=0.5))
    assert session["charged"]["cost"] == pytest.approx(1.25, abs=0.05)
    assert session["charged"]["price"] == pytest.approx(1.25, abs=0.05)


def test_the_house_use_from_the_battery_saves_the_price_of_the_interval_it_was_used_in(monkeypatch) -> None:
    """0.25 kWh used in the quarter at 4.0, out of energy that cost 1.0: 1.0 - 0.25 = 0.75 saved (at 1.0 nothing)."""
    session = _book(*_measured(monkeypatch, discharge={15: 1000}, house=1000.0))
    assert session["discharged"]["savings"] == pytest.approx(0.75, abs=0.03)


def test_charging_from_the_sun_costs_what_the_interval_would_have_sold_it_for(monkeypatch) -> None:
    session = _book(*_measured(monkeypatch, charge={30: 4000}, solar={30: 4500}))
    assert session["charged"]["price"] == pytest.approx(1.5, abs=0.001)


def test_a_sale_out_of_the_battery_earns_the_sell_price_of_its_interval(monkeypatch) -> None:
    """1 kWh out in the quarter at 3.5 sell: 0.025 kWh used in the house (4.0), 0.975 sold (3.5), out of energy that cost 1.0."""
    session = _book(*_measured(monkeypatch, discharge={15: 4000}, house=100.0))
    assert session["discharged"]["savings"] == pytest.approx(0.025 * 4.0 + 0.975 * 3.5 - 1.0, abs=0.08)


@pytest.mark.parametrize("quarter", [0, 45])
def test_an_hourly_price_on_four_quarters_books_the_same_whenever_the_hour_charged(monkeypatch, quarter: int) -> None:
    hourly = {minute: 2.0 for minute in (0, 15, 30, 45)}
    session = _book(*_measured(monkeypatch, charge={quarter: 4000}, buy=hourly, sell=hourly))
    assert session["charged"]["price"] == pytest.approx(2.0)
    assert session["charged"]["cost"] == pytest.approx(2.0 * session["charged"]["kWh"], abs=0.002)


def test_an_interval_with_energy_and_no_price_books_the_hour_at_its_average(monkeypatch) -> None:
    """The quarter from 12:45 has no price: the hour is booked as a whole at its hour average (hourly_price_averages(): here
    the mean of the three known quarters), never at one interval's price alone, and the hour is not lost (user decision)."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}, buy={0: 1.0, 15: 4.0, 30: 2.0}))
    assert session["prices"]["buy_price"] == pytest.approx(7.0 / 3, abs=0.001)
    assert session["charged"]["kWh"] == pytest.approx(1.0, abs=0.001)
    assert session["charged"]["price"] == pytest.approx(7.0 / 3, abs=0.001)


def test_an_hour_without_any_price_is_still_not_booked(monkeypatch) -> None:
    engine, snap = _measured(monkeypatch, charge={45: 4000}, buy={120: 1.0})
    result = engine.run_job(snap, engine.charging_history, HOUR, False, None, 1.0)
    assert "price not found" in str(result.error)


def test_an_interval_without_energy_needs_no_price(monkeypatch) -> None:
    session = _book(*_measured(monkeypatch, charge={0: 4000}, buy={0: 1.0, 15: 4.0, 30: 2.0}))
    assert session["charged"]["price"] == pytest.approx(1.0)


def test_intervals_that_have_not_started_count_no_energy(monkeypatch) -> None:
    """At 12:20 the battery has charged since 12:15: only that quarter, never the two to come."""
    session = _book(*_measured(monkeypatch, charge={15: 4000}, now=HOUR.replace(minute=20)))
    assert session["charged"]["kWh"] == pytest.approx(1.0, abs=0.05)
    assert session["charged"]["price"] == pytest.approx(4.0)


def test_an_hour_measured_again_keeps_the_interval_prices_while_they_are_known(monkeypatch) -> None:
    """The recorded hour has one buy and sell price (the figures of the hour); today's lists still have every interval."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}), recorded={"buy_price": 2.5, "sell_price": 2.0})
    assert session["charged"]["price"] == pytest.approx(3.0, abs=0.001)


def test_an_hour_whose_interval_prices_are_gone_is_measured_again_at_the_recorded_ones(monkeypatch) -> None:
    engine, snap = _measured(monkeypatch, charge={45: 4000})
    monkeypatch.setattr(engine, "get_grid_prices", lambda update_prices=False: {})
    monkeypatch.setattr(engine, "get_sell_prices", lambda update_prices=False: {})
    session = _book(engine, snap, recorded={"buy_price": 2.5, "sell_price": 2.0})
    assert session["charged"]["price"] == pytest.approx(2.5)


def test_an_interval_without_a_house_reading_is_never_a_free_charge(monkeypatch) -> None:
    """The house sensor is lost in the quarter that charges: the hour is booked as a whole, at its figures, never at 0."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}, house_lost=(45,)))
    assert session["charged"]["price"] == pytest.approx(2.5, abs=0.001)


def test_a_solar_sensor_that_is_unavailable_at_night_does_not_stop_the_interval_prices(monkeypatch) -> None:
    """Some inverters give no number without sun: that is 0 W of sun, and the charge keeps the price of its interval."""
    engine, snap = _measured(monkeypatch, charge={45: 4000})
    snap.buffers["sensor.solar"] = [(snap.buffers["sensor.solar"][0][0], None)]
    assert _book(engine, snap)["charged"]["price"] == pytest.approx(3.0, abs=0.001)


def test_a_sun_charge_reads_the_sell_price_that_covers_its_interval(monkeypatch) -> None:
    """30 minute sell prices next to 15 minute buy prices: the quarter from 12:45 sells at the price from 12:30."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}, solar={45: 4500}, sell={0: 0.5, 30: 1.5}))
    assert session["charged"]["price"] == pytest.approx(1.5, abs=0.001)


def test_buy_and_sell_prices_on_different_intervals_are_each_read_on_their_own(monkeypatch) -> None:
    """15 minute buy prices and 30 minute sell prices: each interval has both prices."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}, sell={0: 0.5, 30: 1.5}))
    assert session["charged"]["price"] == pytest.approx(3.0, abs=0.001)


def test_the_battery_price_never_prices_a_charge_without_a_price_at_the_other_intervals(monkeypatch) -> None:
    """Charged at 1.0 and in a quarter without a price: not all of it at 1.0, but the hour at the average of its known prices."""
    engine, snap = _measured(monkeypatch, charge={0: 400, 45: 4000}, buy={0: 1.0, 15: 4.0, 30: 2.0})
    result = engine.run_job(snap, engine.battery_unit_price)
    assert result.error is None, result.error
    assert result.value == pytest.approx(7.0 / 3, abs=0.001)


@pytest.mark.parametrize(
    ("solar", "expected"),
    # with 500 W in the house 4000 W of sun leaves 3500 of the 4000 W charge: 0.875 x 2.5 + 0.125 bought at 3.0
    [(None, 3.0), ({45: 4500}, 2.5), ({45: 4000}, 2.5625)],
    ids=["bought", "from the sun", "partly from the sun"],
)
def test_the_battery_price_before_the_history_has_one_follows_the_intervals_too(monkeypatch, solar, expected: float) -> None:
    engine, snap = _measured(monkeypatch, charge={45: 4000}, solar=solar)
    result = engine.run_job(snap, engine.battery_unit_price)
    assert result.error is None, result.error
    assert result.value == pytest.approx(expected, abs=0.001)


def test_the_history_table_shows_the_grid_cost_the_savings_were_booked_with(monkeypatch) -> None:
    """0.25 kWh used at 4.0: the grid would have cost 1.00 (not 0.63 at the hour's average), the energy cost 0.25."""
    engine, snap = _measured(monkeypatch, discharge={15: 1000}, house=1000.0)
    session = _book(engine, snap)
    engine.charging_history_db = {HOUR: session}
    result = engine.run_job(snap, engine.charging_history_combine_and_set)
    assert result.error is None, result.error
    table = str(result.attributes["charging_history"])
    assert "🔌1.00<br>(4.00)" in table and "🔌0.63" not in table, (session["prices"], [line for line in table.split("\\n") if "0.25" in line])
    # and the emoji explanation below the history says what it is
    explanation = engine.run_job(snap, engine.emoji_description).attributes["emoji_description"]["description"]
    assert f"* **🔌 {TEXTS['charging_type.without_battery.description']}**" in explanation.split("\n")


@pytest.mark.parametrize("minutes", [5, 30])
def test_a_charge_is_booked_at_its_interval_whatever_the_length_of_the_intervals(monkeypatch, minutes: int) -> None:
    """Every interval costs 1.0 but the last of the hour, 3.0: charged only there (from 12:45, inside it for 5 and 30)."""
    starts = range(0, 60, minutes)
    prices = {start: 3.0 if start == 60 - minutes else 1.0 for start in starts}
    quarter = 55 if minutes == 5 else 45
    engine, snap = _measured(monkeypatch, buy=prices, sell=prices)
    charging_from = HOUR + datetime.timedelta(minutes=quarter)
    snap.buffers["sensor.battery_power"] = [
        snap.buffers["sensor.battery_power"][0],
        (HOUR.replace(tzinfo=TZ).timestamp(), 0.0),
        (charging_from.replace(tzinfo=TZ).timestamp(), -4000.0),
    ]
    assert _book(engine, snap)["charged"]["price"] == pytest.approx(3.0, abs=0.001)


@pytest.mark.parametrize("differing", [False, True], ids=["one price in the hour", "prices differ"])
def test_a_battery_that_covers_only_part_of_the_house_saves_only_what_it_delivered(monkeypatch, differing: bool) -> None:
    """The house uses 1.5 kWh and the battery gives 0.3 of it at a buy price of 3.0: without the battery those 0.3 kWh cost
    0.90, never the whole house (nor a sale of the energy that was never there)."""
    buy = {0: 2.0, 15: 4.0, 30: 2.0, 45: 4.0} if differing else {minute: 3.0 for minute in (0, 15, 30, 45)}
    sell = {minute: 1.0 for minute in (0, 15, 30, 45)}
    session = _book(*_measured(monkeypatch, discharge={minute: 300 for minute in (0, 15, 30, 45)}, house=1500.0, buy=buy, sell=sell))
    delivered = session["discharged"]
    assert delivered["savings"] + delivered["cost"] == pytest.approx(0.9, abs=0.03)


EVERY_QUARTER = {minute: 2500 for minute in (0, 15, 30, 45)}  # 2.5 kWh in the hour
# the sun covers the house first, what is left of it goes to the battery, the rest of the charge comes from the grid:
# (house W, sun W, kWh of the 2.5 from the sun, cost at a buy price of 3.0 and a sell price of 1.5)
SUN_FIRST = {
    "a house that uses nothing": (0.0, None, 0.0, 7.5),
    "the sun covers just the house": (500.0, 500, 0.0, 7.5),
    "1000 W of sun left over": (500.0, 1500, 1.0, 1.5 * 3.0 + 1.0 * 1.5),
    "more sun left over than charged": (500.0, 4000, 2.5, 2.5 * 1.5),
}


def test_a_house_reading_that_lags_behind_the_charge_never_gives_more_sun_than_the_panels_made(monkeypatch) -> None:
    """A house meter that includes the charging but lags behind it: 500 W less a charge of 2500 W is below 0, and 1000 W of sun
    must still only be 1 kWh of sun."""
    flat = {minute: 3.0 for minute in (0, 15, 30, 45)}
    engine, snap = _measured(monkeypatch, charge=EVERY_QUARTER, solar={m: 1000 for m in (0, 15, 30, 45)}, house=500.0, buy=flat,
                             sell={m: 1.5 for m in (0, 15, 30, 45)}, options={"power_consumption_entity_id_include_powerwall_charging": True})
    session = _book(engine, snap)
    assert session["charged"]["kWh_from_local_energy"] == pytest.approx(1.0, abs=0.03)
    assert session["charged"]["cost"] == pytest.approx(1.5 * 3.0 + 1.0 * 1.5, abs=0.1)


@pytest.mark.parametrize("differing", [False, True], ids=["one price in the hour", "prices differ"])
@pytest.mark.parametrize(("house", "sun", "from_sun", "cost"), SUN_FIRST.values(), ids=SUN_FIRST.keys())
def test_a_charge_is_split_with_the_sun_covering_the_house_first(monkeypatch, house, sun, from_sun: float, cost: float, differing: bool) -> None:
    buy = {minute: 3.0 for minute in (0, 15, 30, 45)}
    sell = {minute: 1.5 for minute in (0, 15, 30, 45)}
    if differing:  # (the same average in every pair, so the sums are the same: only the way they are added differs)
        buy, sell = {0: 2.0, 15: 4.0, 30: 2.0, 45: 4.0}, {0: 1.0, 15: 2.0, 30: 1.0, 45: 2.0}
    solar = None if sun is None else {minute: sun for minute in (0, 15, 30, 45)}
    session = _book(*_measured(monkeypatch, charge=EVERY_QUARTER, solar=solar, house=house, buy=buy, sell=sell))
    assert session["charged"]["kWh"] == pytest.approx(2.5, abs=0.03)
    assert session["charged"]["kWh_from_local_energy"] == pytest.approx(from_sun, abs=0.03)
    assert session["charged"]["kWh_from_grid"] == pytest.approx(2.5 - from_sun, abs=0.05)
    assert session["charged"]["cost"] == pytest.approx(cost, abs=0.1)


def test_a_car_the_forecast_ignores_takes_the_sun_before_the_battery(monkeypatch) -> None:
    """The house always takes first: 500 W and a car of 7000 W behind the meter use all 4000 W of sun, so the 3 kWh into the
    battery are all bought at 2.5 (not sun worth 0.5, which the car already used)."""
    flat = {minute: 2.5 for minute in (0, 15, 30, 45)}
    session = _book(*_measured(monkeypatch, charge={m: 3000 for m in (0, 15, 30, 45)}, solar={m: 4000 for m in (0, 15, 30, 45)},
                               house=7500.0, car=7000.0, buy=flat, sell={m: 0.5 for m in (0, 15, 30, 45)}))
    assert session["charged"]["price"] == pytest.approx(2.5, abs=0.001)
    assert session["charged"]["kWh_from_local_energy"] == pytest.approx(0.0, abs=0.01)


@pytest.mark.parametrize(("house", "car", "solar_kwh"), [(7500.0, 7000.0, 0.0), (1500.0, 1000.0, 2.5)],
                         ids=["the car took all the sun", "some sun is left"])
def test_the_solar_kwh_sensor_counts_what_the_whole_house_left_of_the_sun(monkeypatch, house: float, car: float, solar_kwh: float) -> None:
    """The house, also a consumer the forecast ignores, takes the sun first: 4 kW sun and 3 kW into the battery."""
    quarters = (0, 15, 30, 45)
    engine, snap = _measured(monkeypatch, charge={m: 3000 for m in quarters}, solar={m: 4000 for m in quarters}, house=house, car=car)
    result = engine.run_job(snap, engine.kwh_charged_by_solar)
    assert result.error is None, result.error
    assert result.solar_kwh_increment == pytest.approx(solar_kwh, abs=0.06)


@pytest.mark.parametrize("differing", [False, True], ids=["one price in the hour", "prices differ"])
def test_the_battery_energy_costs_what_it_cost_and_saves_the_buy_price_of_the_house(monkeypatch, differing: bool) -> None:
    """User decision: the house saves the buy price. 1.5 kWh house, 0.3 of it from the battery (energy that cost 2.0): the
    0.3 kWh cost 0.6 and would have cost 0.9 to buy: 0.30 saved, whatever the sell price."""
    buy = {0: 2.0, 15: 4.0, 30: 2.0, 45: 4.0} if differing else {minute: 3.0 for minute in (0, 15, 30, 45)}
    engine, snap = _measured(monkeypatch, discharge={m: 300 for m in (0, 15, 30, 45)}, house=1500.0, buy=buy,
                             sell={minute: 1.0 for minute in (0, 15, 30, 45)})
    session = _book(engine, snap, battery_price=2.0)
    assert session["discharged"]["cost"] == pytest.approx(0.6, abs=0.02)
    assert session["discharged"]["price"] == pytest.approx(2.0, abs=0.001)
    assert session["discharged"]["savings"] == pytest.approx(0.3, abs=0.03)


def test_the_battery_price_walks_the_charging_history_newest_first_until_the_energy_in_the_battery(monkeypatch) -> None:
    """User decision: with a charging history it is used until it holds what the battery holds: 4 kWh of 10 kWh, so the two
    newest charges of 2 kWh at 3.0 and 1.0, never the older one at 9.0 and never the estimate from the last day."""
    engine, snap = _measured(monkeypatch)

    def charge(price: float) -> dict:
        return {"charged": {"kWh": 2.0, "kWh_from_local_energy": 0.0, "cost": 2.0 * price, "price": price}}

    engine.charging_history_db = {HOUR - datetime.timedelta(hours=30 * n): charge(price) for n, price in ((1, 3.0), (2, 1.0), (3, 9.0))}
    monkeypatch.setattr(engine, "get_battery_level", lambda *args, **kwargs: 40.0)
    result = engine.run_job(snap, engine.current_battery_level_expenses)
    assert result.error is None, result.error
    assert result.value["unit"] == pytest.approx(2.0, abs=0.001) and result.value["kwh"] == pytest.approx(4.0, abs=0.05)


def test_energy_the_battery_gives_while_it_charges_in_the_same_hour_is_no_sun(monkeypatch) -> None:
    """Discharged in one quarter, charged from the grid in another: nothing of the charge came from the battery itself."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}, discharge={15: 4000}))
    assert session["charged"]["kWh_from_local_energy"] == pytest.approx(0.0, abs=0.01)


@pytest.mark.parametrize("differing", [False, True], ids=["one price in the hour", "prices differ"])
def test_the_analysis_keeps_the_intervals_of_an_hour_with_differing_prices_for_the_score(monkeypatch, differing: bool) -> None:
    """1 kWh charged in the last quarter at 3.0: the score gets the quarters; an hour with one price stays one row."""
    hourly = {minute: 2.0 for minute in (0, 15, 30, 45)}
    engine, snap = _measured(monkeypatch, charge={45: 4000}, buy=None if differing else hourly, sell=None if differing else hourly)
    monkeypatch.setattr(engine, "real_hour_price", lambda start, sell_prices=False: 2.0 if sell_prices else 2.5)
    result = engine.run_job(snap, engine._analysis_record_hour, HOUR)
    assert result.error is None, result.error
    row = engine.analysis_db["hours"][HOUR.strftime("%Y-%m-%dT%H")]
    if not differing:
        assert "slots" not in row
        return
    assert [slot["buy"] for slot in row["slots"]] == [1.0, 4.0, 2.0, 3.0] and [slot["h"] for slot in row["slots"]] == [0.25] * 4
    assert [slot["charge"] for slot in row["slots"]] == pytest.approx([0.0, 0.0, 0.0, 1.0], abs=0.03)
    assert sum(slot["home"] for slot in row["slots"]) == pytest.approx(0.5, abs=0.01)


def test_the_solar_forecast_of_an_hour_is_worth_the_average_of_its_sell_prices(monkeypatch) -> None:
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    options = {**OPTIONS, "forecast_entity_id": "sensor.solcast"}
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    snap = snapshot(noon, 50.0)
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None
    prices = {noon + datetime.timedelta(minutes=minute): price for minute, price in MISLEADING.items()}
    monkeypatch.setattr(engine, "get_sell_prices", lambda update_prices=False: prices)
    snap.solcast = {"sensor.solcast": [{"period_start": noon.isoformat(), "pv_estimate": 5.0}]}
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert result.value[noon][1] == pytest.approx(HOUR_AVERAGE)


def test_the_running_hour_counts_in_the_battery_price_only_up_to_now(monkeypatch) -> None:
    """5 kW for 6 minutes at 3.0 is 0.5 kWh, not the 5 kWh it would be at the end of the hour: the rest of what the battery
    holds was charged the hour before, at 0.5."""
    engine, snap = _measured(monkeypatch, charge={0: 5000}, now=HOUR.replace(minute=6))
    before = HOUR - datetime.timedelta(hours=1)
    first = (HOUR - datetime.timedelta(hours=2)).replace(tzinfo=TZ).timestamp()
    snap.buffers["sensor.battery_power"] = [(first, 0.0), (before.replace(tzinfo=TZ).timestamp(), -5000.0),
                                            (HOUR.replace(tzinfo=TZ).timestamp(), -5000.0)]
    prices = {hour + datetime.timedelta(minutes=minute): price for hour, price in ((before, 0.5), (HOUR, 3.0)) for minute in (0, 15, 30, 45)}
    monkeypatch.setattr(engine, "get_grid_prices", lambda update_prices=False: prices)
    result = engine.run_job(snap, engine.battery_unit_price)
    assert result.error is None, result.error
    assert result.value == pytest.approx((0.5 * 3.0 + 5.0 * 0.5) / 5.5, abs=0.001)


def test_the_running_interval_weighs_in_the_battery_price_only_up_to_now(monkeypatch) -> None:
    """A steady 5 kW until 12:16: 15 minutes at 1.0 and one minute at 4.0, not two whole quarters."""
    engine, snap = _measured(monkeypatch, charge={0: 5000, 15: 5000}, buy={0: 1.0, 15: 4.0, 30: 4.0, 45: 4.0}, now=HOUR.replace(minute=16))
    result = engine.run_job(snap, engine.battery_unit_price)
    assert result.error is None, result.error
    assert result.value == pytest.approx((15 * 1.0 + 1 * 4.0) / 16, abs=0.005)


# the cost of the house's use with neither solar panels nor battery (the last column of the charging history) --------------------


def test_what_the_house_would_have_paid_without_solar_and_battery_is_all_of_its_use_at_the_prices_of_its_intervals(monkeypatch) -> None:
    """500 W for the hour = 0.5 kWh at the 2.5 average of its quarters, whatever the sun and the battery did in it."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}, solar={30: 4500}))
    assert session["energy_summary"]["cost_without_solar_battery"] == pytest.approx(0.5 * 2.5, abs=0.03)
    assert session["energy_summary"]["cost_without_solar_battery"] > (
        session["energy_summary"]["home_consumption_without_solar_kwh"] * 2.5
    ) - 0.001  # (the sun's surplus is not taken off: that is the line "without the battery", not this one)


def test_an_hour_booked_as_a_whole_costs_its_use_at_the_hour_average(monkeypatch) -> None:
    """The quarter from 12:45 has no price and the battery charges in it: the hour is booked at the mean of the three known quarters."""
    session = _book(*_measured(monkeypatch, charge={45: 4000}, buy={0: 1.0, 15: 4.0, 30: 2.0}))
    assert session["energy_summary"]["cost_without_solar_battery"] == pytest.approx(0.5 * 7.0 / 3, abs=0.03)


def test_an_interval_the_house_used_energy_in_without_a_price_leaves_the_cost_unknown_never_0(monkeypatch) -> None:
    """The battery only charges in a quarter that has a price; the last quarter has none: its use has no price, so the sum has none."""
    session = _book(*_measured(monkeypatch, charge={0: 4000}, buy={0: 1.0, 15: 4.0, 30: 2.0}))
    assert session["charged"]["price"] == pytest.approx(1.0)  # (the hour is still booked)
    assert session["energy_summary"]["cost_without_solar_battery"] is None


def test_a_house_that_used_nothing_in_the_interval_without_a_price_still_has_a_cost(monkeypatch) -> None:
    session = _book(*_measured(monkeypatch, charge={0: 4000}, buy={0: 1.0, 15: 4.0, 30: 2.0}, house=0.0))
    assert session["energy_summary"]["cost_without_solar_battery"] == pytest.approx(0.0, abs=0.001)


def _history_rows(engine, snap) -> list[list[str]]:
    result = engine.run_job(snap, engine.charging_history_combine_and_set)
    assert result.error is None, result.error
    lines = result.attributes["charging_history"]["history"].split("\n")
    return [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in lines if line.startswith("| **")]


def test_the_history_table_has_a_last_column_with_the_cost_without_solar_and_battery(monkeypatch) -> None:
    engine, snap = _measured(monkeypatch, discharge={15: 1000}, house=1000.0)
    session = _book(engine, snap)
    engine.charging_history_db = {HOUR: session}
    table = engine.run_job(snap, engine.charging_history_combine_and_set).attributes["charging_history"]["history"]
    header = next(line for line in table.split("\n") if TEXTS["ui.common.time"] in line)
    from custom_components.battmind.const import CHARGING_TYPES

    assert CHARGING_TYPES["without_solar_battery"]["emoji"] in header  # an emoji, not a text: the column stays narrow
    assert TEXTS["charging_type.without_solar_battery.description"]  # and the emoji explanation says what it is
    assert len(header.strip().strip("|").split("|")) == 7  # time, %, kWh, charge price, discharge price, savings, without
    row = _history_rows(engine, snap)[0]
    assert len(row) == 7
    cost = session["energy_summary"]["cost_without_solar_battery"]
    assert f"{cost:.2f}<br>({cost / session['energy_summary']['home_consumption_kwh']:.2f})" in row[-1]


def test_a_row_stored_before_the_column_existed_is_estimated_from_its_use_and_buy_price(monkeypatch) -> None:
    engine, snap = _measured(monkeypatch, discharge={15: 1000}, house=1000.0)
    session = _book(engine, snap)
    summary = session["energy_summary"]
    use, buy = summary["home_consumption_kwh"], session["prices"]["buy_price"]
    del summary["cost_without_solar_battery"]
    engine.charging_history_db = {HOUR: session}
    row = _history_rows(engine, snap)[0]
    assert f"≈{use * buy:.2f}<br>(≈{buy:.2f})" in row[-1]  # marked as an estimate


def test_a_row_without_the_data_for_an_estimate_shows_a_dash_never_0(monkeypatch) -> None:
    engine, snap = _measured(monkeypatch, discharge={15: 1000}, house=1000.0)
    for missing in (("energy_summary", "home_consumption_kwh"), ("prices", "buy_price")):
        session = _book(engine, snap)
        del session["energy_summary"]["cost_without_solar_battery"]
        del session["energy_summary"]["use_kwh"]  # (the use of the row is either of these two; the estimate needs one of them)
        del session[missing[0]][missing[1]]
        engine.charging_history_db = {HOUR: session}
        row = _history_rows(engine, snap)[0]
        assert ">–</font>" in row[-1] and "0.00" not in row[-1] and "≈" not in row[-1], missing


def test_a_day_of_combined_rows_has_no_cost_when_one_of_its_hours_has_none(monkeypatch) -> None:
    """Rows older than the day limit are joined per day: a sum of the hours that have the figure would look like the whole day."""
    from custom_components.battmind.const import CHARGING_HISTORY_COMBINE_AFTER

    engine, snap = _measured(monkeypatch, discharge={15: 1000}, house=1000.0)
    session = _book(engine, snap)
    day = HOUR - datetime.timedelta(days=5)
    entries = {}
    for index in range(CHARGING_HISTORY_COMBINE_AFTER + 3):  # newest first when read: the first rows are hourly, the rest are joined
        stamp = HOUR - datetime.timedelta(hours=index)
        entries[stamp] = {**session, "energy_summary": dict(session["energy_summary"])}
    # two hours of one old day: both with a figure (a sum), then the same day with one of them without (none)
    old_a, old_b = day.replace(hour=10), day.replace(hour=11)
    entries[old_a] = {**session, "energy_summary": dict(session["energy_summary"])}
    entries[old_b] = {**session, "energy_summary": dict(session["energy_summary"])}
    engine.charging_history_db = dict(entries)
    engine.run_job(snap, engine.charging_history_combine_and_set)
    joined = {stamp: row for stamp, row in engine.charging_history_db.items() if stamp.date() == day.date()}
    assert any(
        isinstance(row["energy_summary"].get("cost_without_solar_battery"), float)
        and row["energy_summary"]["cost_without_solar_battery"] == pytest.approx(2 * session["energy_summary"]["cost_without_solar_battery"], abs=0.01)
        for row in joined.values()
    ), joined

    del entries[old_b]["energy_summary"]["cost_without_solar_battery"]
    engine.charging_history_db = dict(entries)
    engine.run_job(snap, engine.charging_history_combine_and_set)
    joined = {stamp: row for stamp, row in engine.charging_history_db.items() if stamp.date() == day.date()}
    assert joined and all(row["energy_summary"].get("cost_without_solar_battery") is None for row in joined.values()), joined
    # (the stored figure stays honest: the estimate is only shown, never stored as if it were measured)


def test_an_ignored_consumer_is_not_part_of_what_the_house_would_have_paid(monkeypatch) -> None:
    """The meter reads 500 W with a 200 W car behind it that the user has ignored: the house itself used 300 W."""
    session = _book(*_measured(monkeypatch, discharge={15: 1000}, house=500.0, car=200.0))
    summary = session["energy_summary"]
    assert summary["use_kwh"] == pytest.approx(0.3, abs=0.01)
    assert summary["cost_without_solar_battery"] == pytest.approx(0.3 * 2.5, abs=0.03)
    assert summary["home_consumption_kwh"] == pytest.approx(0.5, abs=0.01)  # (the other figures are of the meter, as before)


def test_the_totals_and_the_months_of_the_history_have_the_cost_without_solar_and_battery(monkeypatch) -> None:
    """The "Total" line and the table of the months under it have the 🧾 too; ≈ where a row of it is estimated."""
    from custom_components.battmind.const import CHARGING_TYPES

    emoji = CHARGING_TYPES["without_solar_battery"]["emoji"]
    engine, snap = _measured(monkeypatch, discharge={15: 1000}, house=1000.0)
    session = _book(engine, snap)
    cost = session["energy_summary"]["cost_without_solar_battery"]
    engine.charging_history_db = {HOUR: session}
    table = engine.run_job(snap, engine.charging_history_combine_and_set).attributes["charging_history"]["history"]
    summary = next(line for line in table.split(NL) if line.startswith("<summary>") and TEXTS["ui.common.total"] in line)
    assert emoji in summary and f"{cost:.2f}{TEXTS['ui.common.valuta']}</span>" in summary and "≈" not in summary
    assert summary.index("💰") < summary.index(emoji)  # (a line after the savings, in the total like the others)
    months = [line for line in table.split(NL) if line.startswith("| ") and f"| {emoji} |" in line]
    assert len(months) == 1 and months[0].count("|") == 9  # the head of the months: 8 columns
    month_row = next(line for line in table.split(NL) if f"<br>{HOUR.strftime('%Y')} |" in line)
    month_name = TEXTS[f"ui.calendar.month_names.{HOUR.strftime('%B').lower()}"]
    assert month_row.startswith(f"| {month_name[:3]}<br>") and (len(month_name) == 3 or f"| {month_name}<br>" not in month_row)  # the month is shortened
    assert any(line.startswith("| **") and f"**{cost:.2f}<br>" in line for line in table.split(NL))  # the total row
    # a row without the stored figure is an estimate: ≈ in the total and in its month
    del session["energy_summary"]["cost_without_solar_battery"]
    engine.charging_history_db = {HOUR: session}
    table = engine.run_job(snap, engine.charging_history_combine_and_set).attributes["charging_history"]["history"]
    summary = next(line for line in table.split(NL) if line.startswith("<summary>") and TEXTS["ui.common.total"] in line)
    assert f"{emoji}≈" in summary


def test_the_estimate_of_a_row_with_an_ignored_consumer_is_of_the_house_use_not_of_the_meter(monkeypatch) -> None:
    """The last quarter has no price (so the figure is unknown) and a 600 W car is behind the 1000 W meter: the estimate is 0.4 kWh
    at the hour's buy price, and its price per kWh is the buy price (not a cost of the meter divided by the use)."""
    engine, snap = _measured(monkeypatch, charge={0: 4000}, buy={0: 1.0, 15: 4.0, 30: 2.0}, house=1000.0, car=600.0)
    session = _book(engine, snap)
    summary = session["energy_summary"]
    assert summary["cost_without_solar_battery"] is None and summary["use_kwh"] == pytest.approx(0.4, abs=0.01)
    engine.charging_history_db = {HOUR: session}
    cell = _history_rows(engine, snap)[0][-1]
    buy = session["prices"]["buy_price"]
    assert f"≈{summary['use_kwh'] * buy:.2f}<br>(≈{buy:.2f})" in cell
