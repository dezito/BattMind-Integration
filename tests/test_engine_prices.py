"""The prices of the engine without Home Assistant: the sell value, missing hours, the price history, the refund and the prices of the chart."""
from __future__ import annotations

import datetime
from copy import deepcopy

import pytest

from custom_components.battmind.const import POWERWALL_ACTION_STATES, build_config
from custom_components.battmind.engine import BattMindEngine

from .engine_helpers import DAY, OPTIONS, TEXTS, _power_values_db, _price_history, snapshot, solar_engine, started_engine


def test_sell_value_with_fixed_solar_sell_price() -> None:
    """A fixed price settles the difference to the hourly price: fixed - hourly, also negative."""
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.sell_value(5.0) == pytest.approx(5.0)
    engine = BattMindEngine(build_config({**OPTIONS, "production_price": 1.0}), "test", TEXTS)
    assert engine.sell_value(5.0) == pytest.approx(-4.0)
    assert engine.sell_value(0.5) == pytest.approx(0.5)


def test_fixed_solar_sell_price_values_every_sale_in_the_plan() -> None:
    """The optimiser sees fixed - hourly sell price per hour, not clamped at 0."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    hourly, hourly_snap = solar_engine(now, 50, True)
    fixed, fixed_snap = solar_engine(now, 50, True, {"production_price": 1.0})
    assert hourly.run_job(hourly_snap, hourly.charge_if_needed, True).error is None
    assert fixed.run_job(fixed_snap, fixed.charge_if_needed, True).error is None
    raw = {row["hour"]: row["sell"] for row in hourly.optimizer_shadow["hours"]}
    values = {row["hour"]: row["sell"] for row in fixed.optimizer_shadow["hours"]}
    assert values.keys() == raw.keys()
    for hour, price in raw.items():
        # forecast days (from day 2 in this snapshot) get 1/30 per day ahead that makes a sale worth less: it is
        # subtracted from the hourly sell price, but added with a fixed price (a sale is worth fixed - hourly price)
        days = (hour.date() - DAY).days
        adder = days / 30 if days >= 2 else 0.0
        assert values[hour] == pytest.approx(1.0 - price - 2 * adder, abs=0.016)
    assert min(values.values()) < 0.0  # the evening sell price is above the fixed price


def test_missing_prices_fall_back_to_offline_prices() -> None:
    """Price integration not loaded: plan with prices estimated from the price history."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    empty = snapshot(now, 50)
    empty.price_data = {"attributes": {}, "values": {}}
    assert engine.run_job(empty, engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(empty, engine.charge_if_needed, True)
    assert result.error is None
    assert engine.grid_price_cache["using_offline_prices"] is True
    assert result.states["powerwall_action"] in POWERWALL_ACTION_STATES


def test_missing_hours_are_filled_from_the_price_history() -> None:
    """Only today's prices are published: the rest of the plan uses the price history of that weekday."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now, 50)
    attributes = snap.price_data["attributes"]["sensor.price"]
    attributes.update(raw_tomorrow=[], tomorrow_valid=False, forecast=[])
    engine = BattMindEngine(build_config({**OPTIONS, "days_to_predict": 3}), "test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db(), "kwh_avg_prices": _price_history()}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error

    prices = engine.grid_price_cache["prices"]
    sources = engine.grid_price_cache["sources"]
    today_17 = now.replace(hour=17)
    assert prices[today_17] == pytest.approx(1.0 + 1.5 + 0.17)  # published price kept
    assert sources[today_17] == "energidataservice:real"
    for days in (1, 2):
        timestamp = now.replace(hour=17) + datetime.timedelta(days=days)
        assert sources[timestamp] == "database"
        assert prices[timestamp] == pytest.approx(round(2.0 + timestamp.weekday() / 10 + days / 30, 2))
    assert max(prices) == datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(23))
    assert engine.grid_price_cache["using_offline_prices"] is False
    # the filled hours are planned with, so every hour of the plan has a price
    assert len(engine.optimizer_shadow["hours"]) == 12 + 24 + 24


def test_offline_prices_use_the_same_weekday() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    empty = snapshot(now, 50)
    empty.price_data = {"attributes": {}, "values": {}}
    assert engine.run_job(empty, engine.startup, {"power_values": _power_values_db(), "kwh_avg_prices": _price_history()}).error is None
    assert engine.run_job(empty, engine.charge_if_needed, True).error is None
    prices = engine.grid_price_cache["prices"]
    for days in range(7):
        timestamp = now + datetime.timedelta(days=days)
        assert prices[timestamp] == pytest.approx(round(2.0 + timestamp.weekday() / 10 + days / 30, 2))


# --- the refund: every bought kWh gets it (tests/test_refund.py); the price history is stored without it -------------------


def _price_history_net_of(refund: float) -> dict:
    """_price_history() as BattMind stores it with a refund: the buy prices less the refund, the sell prices as they are."""
    database = _price_history()
    database["history"] = {
        hour: {dow: [price - refund for price in prices] for dow, prices in days.items()} for hour, days in database["history"].items()
    }
    return database


def _planned_with_history(refund: float, published_today: bool) -> tuple[BattMindEngine, object]:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now, 50)
    if published_today:
        snap.price_data["attributes"]["sensor.price"].update(raw_tomorrow=[], tomorrow_valid=False, forecast=[])
    else:
        snap.price_data = {"attributes": {}, "values": {}}
    engine = BattMindEngine(build_config({**OPTIONS, "days_to_predict": 3, "refund": refund}), "test", TEXTS)
    databases = {"power_values": _power_values_db(), "kwh_avg_prices": _price_history_net_of(refund)}
    assert engine.run_job(snap, engine.startup, databases).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


@pytest.mark.parametrize("published_today", [True, False], ids=["later days from the history", "offline"])
def test_the_plan_takes_the_refund_off_every_hour_once_also_the_hours_from_the_price_history(published_today: bool) -> None:
    """The same real prices give the same price lists, also the hours the history fills, and the plan buys every hour at that
    price less the refund: never twice for a history hour, which is stored without it."""
    without, _result = _planned_with_history(0.0, published_today)
    with_refund, _result = _planned_with_history(1.5, published_today)
    assert without.grid_price_cache["sources"].keys() == with_refund.grid_price_cache["sources"].keys()
    assert set(without.grid_price_cache["sources"].values()) & {"database", "offline"}
    assert with_refund.grid_price_cache["prices"] == pytest.approx(without.grid_price_cache["prices"], abs=0.011)
    assert with_refund.sell_price_cache["prices"] == pytest.approx(without.sell_price_cache["prices"], abs=0.011)
    published = with_refund.grid_price_cache["prices"]
    rows = with_refund.optimizer_shadow["hours"]
    assert rows and [row["buy"] for row in rows] == pytest.approx([published[row["hour"]] - 1.5 for row in rows], abs=0.011)
    assert [row["sell"] for row in rows] == pytest.approx([row["sell"] for row in without.optimizer_shadow["hours"]], abs=0.011)


def test_the_battery_price_takes_the_refund_off_every_hour_once_also_the_hours_from_the_price_history(monkeypatch) -> None:
    """The battery price mixes the provider's prices of today with the history of the days before: both lose the refund once."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    charging = {"powerwall_charging_consumption": 200.0, "power_consumption": 500.0, "power_consumption_without_all_exclusion": 500.0,
                "solar_production": 0.0}
    found = {}
    for refund in (0.0, 1.5):
        engine = BattMindEngine(build_config({**OPTIONS, "refund": refund}), "test", TEXTS)
        databases = {"power_values": _power_values_db(), "kwh_avg_prices": _price_history_net_of(refund)}
        assert engine.run_job(snapshot(now, 100), engine.startup, databases).error is None
        monkeypatch.setattr(engine, "power_values", lambda start, end: charging)
        result = engine.run_job(snapshot(now, 100), engine.get_powerwall_kwh_price)
        assert result.error is None, result.error
        hours = engine.powerwall_price_details["kwh_price_list"]
        # today's published hours and, as far as the buffers measure, the days before from the history: not the hour that
        # starts now, which has charged nothing yet
        assert len(hours) == 47
        found[refund] = hours
    assert found[1.5] == pytest.approx([price - 1.5 for price in found[0.0]], abs=0.002)
    oldest = DAY - datetime.timedelta(days=2)
    assert found[1.5][-1] == pytest.approx(2.0 + oldest.weekday() / 10 - 1.5, abs=0.002)  # the real price less the refund


def test_price_history_stores_only_the_providers_prices() -> None:
    """Estimated hours are never stored as history, and sell prices are stored without solar panels too."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, snap = solar_engine(now, 50, False)
    engine.kwh_avg_prices_db = {}
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    dow = DAY.weekday()
    history = engine.kwh_avg_prices_db
    assert history["history"][17][dow][0] == pytest.approx(1.0 + 1.5 + 0.17)
    assert history["history_sell"][17][dow][0] == pytest.approx(engine.price_provider.sell_prices[now.replace(hour=17)])

    # 3 hours of today missing: they are filled from the history, but the day isn't stored
    engine, snap = solar_engine(now, 50, False)
    engine.kwh_avg_prices_db = deepcopy(_price_history())
    rows = snap.price_data["attributes"]["sensor.price"]["raw_today"]
    snap.price_data["attributes"]["sensor.price"]["raw_today"] = [row for row in rows if row["hour"][11:13] not in ("14", "15", "16")]
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    assert engine.grid_price_cache["sources"][now.replace(hour=15)] == "database"
    assert engine.kwh_avg_prices_db["history"][15][dow] == _price_history()["history"][15][dow]


def test_price_history_never_stores_a_forecast_as_a_real_price() -> None:
    """A market without published prices (Energy Price Forecast in Finland, ...): today is only a forecast, nothing is stored."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, snap = solar_engine(now, 50, False)
    engine.kwh_avg_prices_db = deepcopy(_price_history())
    engine.price_provider.get_buy_real_prices = lambda: {}
    engine.price_provider.get_sell_real_prices = lambda: {}
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    dow = DAY.weekday()
    assert engine.kwh_avg_prices_db["history"][17][dow] == _price_history()["history"][17][dow]
    assert engine.kwh_avg_prices_db["history_sell"][17][dow] == _price_history()["history_sell"][17][dow]


def test_every_price_update_publishes_the_prices_the_plan_is_made_on_for_the_price_chart() -> None:
    """Attribute price_chart of sensor.battmind_powerwall_action, set with every price update (not by the plan, which may not run): one
    row per price period for 7 days, real and forecast in one list. The dashboard's price chart of every provider is drawn from it."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50)
    result = engine.run_job(snapshot(now, 50), engine.update_grid_prices)
    assert result.error is None, result.error
    rows = result.attributes["powerwall_action"]["price_chart"]
    times = [datetime.datetime.fromisoformat(row["time"]) for row in rows]
    midnight = datetime.datetime.combine(DAY, datetime.time())
    assert times == sorted(set(times)) and times[0] == midnight and times[-1] < midnight + datetime.timedelta(days=7)
    buy, sell = engine.get_grid_prices(), engine.get_sell_prices()
    for row, time in zip(rows, times):
        assert row["buy"] == pytest.approx(buy[time], abs=0.006)
        assert row["sell"] == (pytest.approx(sell[time], abs=0.006) if time in sell else None)
    # and the prices of the test itself (_price_rows): 1.0 + 0.6 (7-16) or 1.5 (17-20) + hour/100 today, 0.8 tomorrow
    by_time = dict(zip(times, rows))
    assert by_time[midnight + datetime.timedelta(hours=8)]["buy"] == 1.68 and by_time[midnight + datetime.timedelta(hours=18)]["buy"] == 2.68
    assert by_time[midnight + datetime.timedelta(days=1, hours=3)]["buy"] == 0.83
    # today and tomorrow are published prices, the days after a forecast
    forecast_from = midnight + datetime.timedelta(days=2)
    assert not any(row["forecast"] for row, time in zip(rows, times) if time < forecast_from)
    assert all(row["forecast"] for row, time in zip(rows, times) if time >= forecast_from) and times[-1] >= forecast_from
    # the sell price is the wholesale (here: the buy) price less the sell fee, once
    fee = abs(float(engine.config["prices"]["sell_fee"]))
    real = next(row for row in rows if not row["forecast"] and row["sell"] is not None)
    assert real["sell"] == pytest.approx(real["buy"] - fee, abs=0.011)


def test_a_failed_price_update_publishes_what_the_plan_has_never_the_rows_of_an_earlier_update(monkeypatch) -> None:
    """A sell price that cannot be had is no sell price (never the buy price); without buy prices there is nothing to draw: the chart
    must not keep the rows of an update that worked."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50)

    def published() -> list:
        result = engine.run_job(snapshot(now, 50), engine.update_grid_prices)
        return result.attributes["powerwall_action"]["price_chart"]

    rows = published()
    assert rows and any(row["sell"] is not None for row in rows)

    def fail(*args, **kwargs):
        raise ValueError("no prices")

    monkeypatch.setattr(engine, "get_sell_prices", fail)
    without_sell = published()
    assert [row["buy"] for row in without_sell] == [row["buy"] for row in rows] and all(row["sell"] is None for row in without_sell)
    monkeypatch.setattr(engine, "get_grid_prices", fail)
    assert published() == []
