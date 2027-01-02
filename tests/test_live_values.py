"""The values for the user's other consumers (engine/live_values.py): the x cheapest and dearest hours of the day from real prices
only, the price of the power the house uses now and the solar surplus a flexible consumer can take. Missing data is never a
favorable value."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.engine.live_values import day_hours
from custom_components.battmind.utils.power import WindowCalculator

from .engine_helpers import DAY, TZ, snapshot, started_engine

NOW = datetime.datetime.combine(DAY, datetime.time(12, 0))
SOLAR = {"production_entity_id": "sensor.solar"}


def at(hour: int, minute: int = 0, day: datetime.date = DAY) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def iso(moment: datetime.datetime) -> str:
    return moment.replace(tzinfo=TZ).isoformat(timespec="minutes")


def _snap(now: datetime.datetime, level: float = 50.0, settings: dict | None = None, states: dict | None = None, rows: dict | None = None):
    snap = snapshot(now, level, settings)
    snap.entity_states.update({"sensor.solar": "0", **(states or {})})
    if rows is not None:
        snap.price_data["attributes"]["sensor.price"] = rows
    return snap


def _publish(engine, snap, power: dict | None = None, monkeypatch=None):
    """publish_live_values() on the snapshot's prices (power: the averages interval_power_values() gives, in W)."""
    if power is not None:
        values = {"power_consumption": 0.0, "ignored_consumption": 0.0, "powerwall_charging_consumption": 0.0,
                  "powerwall_discharging_consumption": 0.0, "solar_production": 0.0, "power_consumption_without_ignored": 0.0,
                  "power_consumption_without_all_exclusion": 0.0, **power}
        monkeypatch.setattr(engine, "interval_power_values", lambda *_args, **_kwargs: values)

    def job():
        engine.update_grid_prices(initial_run=True)
        engine.publish_live_values()

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    return result


# ---------------------------------------------------------------------- #
# The x cheapest and dearest hours
# ---------------------------------------------------------------------- #


def test_the_cheapest_and_dearest_hours_of_today_and_tomorrow_with_the_refund() -> None:
    """Today 1.00 + hour/100 at night, 1.60 + in the day, 2.50 + from 17 to 20; tomorrow the same 0.20 lower."""
    engine = started_engine(NOW, 50.0, options={"refund": 0.2})
    result = _publish(engine, _snap(NOW, settings={"price_hours_per_day": 3}))
    cheap, dear = result.attributes["cheap_now"], result.attributes["expensive_now"]
    tomorrow = DAY + datetime.timedelta(days=1)
    assert cheap["hours"] == [iso(at(hour)) for hour in (0, 1, 2)] + [iso(at(hour, day=tomorrow)) for hour in (0, 1, 2)]
    assert dear["hours"] == [iso(at(hour)) for hour in (18, 19, 20)] + [iso(at(hour, day=tomorrow)) for hour in (18, 19, 20)]
    assert cheap["known_until"] == dear["known_until"] == iso(at(0, day=DAY + datetime.timedelta(days=2)))
    assert result.states["cheap_now"] is False and result.states["expensive_now"] is False
    assert cheap["price"] == pytest.approx(1.72 - 0.2)  # the buy price as it is paid: less the refund
    assert cheap["threshold"] == pytest.approx(1.02 - 0.2) and dear["threshold"] == pytest.approx(2.68 - 0.2)
    assert cheap["rank"] == 16 and dear["rank"] == 9  # 7 night hours and 3 late hours are cheaper; 4 evening and 4 day hours dearer
    assert cheap["periods_today"] == 24 and cheap["hours_per_day"] == 3
    assert cheap["reason"] is None and str(cheap["source"]).endswith(":real")


def test_an_hour_of_the_chosen_ones_is_on() -> None:
    engine = started_engine(NOW, 50.0)
    result = _publish(engine, _snap(at(1, 30), settings={"price_hours_per_day": 3}))
    assert result.states["cheap_now"] is True and result.attributes["cheap_now"]["rank"] == 2


def test_on_a_day_of_equal_prices_an_hour_is_never_both_cheap_and_dear() -> None:
    """One order for both: the earlier hour counts as the cheaper, so the cheap hours are the first and the dear the last."""
    rows = _rows_for(DAY, lambda local: 1.0)
    engine = started_engine(NOW, 50.0)
    result = _publish(engine, _snap(NOW, settings={"price_hours_per_day": 11}, rows=rows))
    cheap, dear = result.attributes["cheap_now"]["hours"], result.attributes["expensive_now"]["hours"]
    assert cheap[:2] == [iso(at(0)), iso(at(1))] and dear[-2:] == [iso(at(22)), iso(at(23))]
    assert len(cheap) == len(dear) == 11 and not set(cheap) & set(dear)


def test_a_complete_day_is_remembered_when_the_provider_drops_its_first_hour() -> None:
    """A provider whose market day starts after local midnight may drop today's first hour once it is over."""
    rows = _rows_for(DAY, lambda local: 1.0 + local.hour / 100)
    engine = started_engine(NOW, 50.0)
    first = _publish(engine, _snap(at(1, 30), settings={"price_hours_per_day": 2}, rows=rows))
    assert first.attributes["cheap_now"]["hours"] == [iso(at(0)), iso(at(1))]
    rows["raw_today"] = rows["raw_today"][1:]
    later = _publish(engine, _snap(at(1, 45), settings={"price_hours_per_day": 2}, rows=rows))
    assert later.states["cheap_now"] is True and later.attributes["cheap_now"]["hours"] == [iso(at(0)), iso(at(1))]
    # a new engine (a restart) has not seen the day complete: nothing is chosen on the incomplete one
    fresh = started_engine(NOW, 50.0)
    assert _publish(fresh, _snap(at(1, 45), settings={"price_hours_per_day": 2}, rows=rows)).attributes["cheap_now"]["reason"] == "no_real_prices"


def test_zero_hours_is_off() -> None:
    engine = started_engine(NOW, 50.0)
    result = _publish(engine, _snap(at(1, 30), settings={"price_hours_per_day": 0}))
    for key in ("cheap_now", "expensive_now"):
        assert result.states[key] is False
        assert result.attributes[key]["hours"] == [] and result.attributes[key]["reason"] == "off"


def _rows_for(day: datetime.date, price, tomorrow: bool = False) -> dict:
    """Energi Data Service rows of every hour of the local day, in UTC like the integration gives them: price(local hour)."""
    rows = []
    moment = datetime.datetime.combine(day, datetime.time(), tzinfo=TZ).astimezone(datetime.UTC)
    end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(), tzinfo=TZ).astimezone(datetime.UTC)
    while moment < end:
        rows.append({"hour": moment.isoformat(), "price": price(moment.astimezone(TZ))})
        moment += datetime.timedelta(hours=1)
    return {"raw_today": rows, "raw_tomorrow": [], "tomorrow_valid": False, "forecast": []}


def test_a_day_whose_last_hour_comes_with_the_next_days_prices_counts() -> None:
    """A market day that ends at 23:00 local time (Octopus Energy): today's last hour comes in the afternoon with
    tomorrow's prices. Until then the hours are chosen among the 23 known ones, also on a fresh start."""
    rows = _rows_for(DAY, lambda local: 1.0 + local.hour / 100)
    rows["raw_today"] = rows["raw_today"][:-1]
    engine = started_engine(NOW, 50.0)
    result = _publish(engine, _snap(at(1, 30), settings={"price_hours_per_day": 2}, rows=rows))
    cheap, dear = result.attributes["cheap_now"], result.attributes["expensive_now"]
    assert cheap["reason"] is None and cheap["hours"] == [iso(at(0)), iso(at(1))]
    assert dear["hours"] == [iso(at(21)), iso(at(22))] and cheap["periods_today"] == 23
    # an hour missing before the last one is no market day edge: nothing is chosen
    rows = _rows_for(DAY, lambda local: 1.0)
    del rows["raw_today"][22]
    fresh = started_engine(NOW, 50.0)
    assert _publish(fresh, _snap(at(1, 30), settings={"price_hours_per_day": 2}, rows=rows)).attributes["cheap_now"]["reason"] == "no_real_prices"


def test_without_real_prices_for_the_whole_day_it_is_never_on() -> None:
    """Today's prices only up to 11:00: the rest would come from the price history or a forecast, so nothing is chosen."""
    rows = _rows_for(DAY, lambda local: 1.0 + local.hour / 100)
    rows["raw_today"] = rows["raw_today"][:12]
    engine = started_engine(NOW, 50.0)
    result = _publish(engine, _snap(at(1, 30), settings={"price_hours_per_day": 3}, rows=rows))
    for key in ("cheap_now", "expensive_now"):
        assert result.states[key] is False
        assert result.attributes[key]["hours"] == [] and result.attributes[key]["reason"] == "no_real_prices"
        assert result.attributes[key]["threshold"] is None


def test_without_tomorrows_real_prices_only_today_is_known() -> None:
    rows = _rows_for(DAY, lambda local: 1.0 + local.hour / 100)
    engine = started_engine(NOW, 50.0)
    result = _publish(engine, _snap(NOW, settings={"price_hours_per_day": 2}, rows=rows))
    assert result.attributes["cheap_now"]["hours"] == [iso(at(0)), iso(at(1))]
    assert result.attributes["cheap_now"]["known_until"] == iso(at(0, day=DAY + datetime.timedelta(days=1)))


@pytest.mark.parametrize(("day", "hours"), [(datetime.date(2026, 3, 29), 23), (datetime.date(2026, 10, 25), 24)], ids=["spring", "autumn"])
def test_a_day_of_the_summer_time_change(day: datetime.date, hours: int) -> None:
    """23 clock hours in the spring; in the autumn the repeated hour is one price key, so 24."""
    assert len(day_hours(day, TZ)) == hours
    assert len(set(day_hours(day, TZ))) == hours
    # the dearest hour is 03:00 (the first after the spring gap, the first after the repeated hour in the autumn)
    rows = _rows_for(day, lambda local: 5.0 if local.hour == 3 else 1.0 + local.hour / 100)
    now = datetime.datetime.combine(day, datetime.time(12))
    engine = started_engine(now, 50.0)
    result = _publish(engine, _snap(now, settings={"price_hours_per_day": 1}, rows=rows))
    assert result.attributes["expensive_now"]["periods_today"] == hours
    assert result.attributes["expensive_now"]["hours"] == [iso(datetime.datetime.combine(day, datetime.time(3)))]


# ---------------------------------------------------------------------- #
# The price of the power the house uses now
# ---------------------------------------------------------------------- #


def _sell_prices(engine, monkeypatch, price: float | None) -> None:
    prices = {} if price is None else {at(hour): price for hour in range(24)}
    monkeypatch.setattr(engine, "get_sell_prices", lambda update_prices=False: prices)


def test_without_solar_the_price_now_is_the_buy_price_with_the_refund(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0, options={"refund": 0.2})
    result = _publish(engine, _snap(NOW), {"power_consumption": 1000.0}, monkeypatch)
    assert result.states["price_now"] == pytest.approx(1.52)
    attributes = result.attributes["price_now"]
    assert attributes["grid_share"] == 100.0 and attributes["solar_share"] == 0.0 and attributes["sell_price"] is None
    assert attributes["reason"] is None and attributes["valid_until"]


@pytest.mark.parametrize(("solar", "expected", "share"), [(0.0, 1.72, 0.0), (500.0, (1.72 + 0.4) / 2, 50.0), (3000.0, 0.4, 100.0)],
                         ids=["no sun", "half", "all sun"])
def test_the_sun_counts_at_what_it_could_have_been_sold_for(monkeypatch, solar: float, expected: float, share: float) -> None:
    engine = started_engine(NOW, 50.0, options=SOLAR)
    _sell_prices(engine, monkeypatch, 0.4)
    result = _publish(engine, _snap(NOW), {"power_consumption": 1000.0, "solar_production": solar}, monkeypatch)
    assert result.states["price_now"] == pytest.approx(expected, abs=0.001)
    assert result.attributes["price_now"]["solar_share"] == share


def test_the_home_battery_counts_at_the_price_of_its_energy(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0, options=SOLAR)
    _sell_prices(engine, monkeypatch, 0.4)
    monkeypatch.setattr(engine, "get_powerwall_kwh_price", lambda: 1.0)
    power = {"power_consumption": 1000.0, "solar_production": 200.0, "powerwall_discharging_consumption": 600.0}
    result = _publish(engine, _snap(NOW), power, monkeypatch)
    # 20 % sun at 0.40, 60 % battery at 1.00, 20 % bought at 1.72
    assert result.states["price_now"] == pytest.approx(0.2 * 0.4 + 0.6 * 1.0 + 0.2 * 1.72, abs=0.001)
    attributes = result.attributes["price_now"]
    assert (attributes["solar_share"], attributes["battery_share"], attributes["grid_share"]) == (20.0, 60.0, 20.0)
    assert attributes["battery_price"] == 1.0


def test_the_sun_is_never_free_for_lack_of_a_sell_price(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0, options=SOLAR)
    _sell_prices(engine, monkeypatch, None)
    result = _publish(engine, _snap(NOW), {"power_consumption": 1000.0, "solar_production": 500.0}, monkeypatch)
    assert result.states["price_now"] is None
    assert result.attributes["price_now"]["reason"] == "no_sell_price"


@pytest.mark.parametrize(("entity_id", "reason"), [("sensor.consumption", "house_unavailable"), ("sensor.battery_power", "battery_unavailable")])
def test_a_lost_reading_gives_no_price_and_clears_the_old_one(monkeypatch, entity_id: str, reason: str) -> None:
    """The averages take a lost sensor as 0 W: the price would be a guess. The attributes of the last price go too."""
    engine = started_engine(NOW, 50.0, options=SOLAR)
    _sell_prices(engine, monkeypatch, 0.4)
    power = {"power_consumption": 1000.0, "solar_production": 500.0}
    assert _publish(engine, _snap(NOW), power, monkeypatch).states["price_now"] is not None
    result = _publish(engine, _snap(NOW, states={entity_id: "unavailable"}), power, monkeypatch)
    assert result.states["price_now"] is None
    attributes = result.attributes["price_now"]
    assert attributes["reason"] == reason and attributes["buy_price"] is None and attributes["solar_share"] is None


def test_a_solar_sensor_without_a_number_is_no_sun(monkeypatch) -> None:
    """Many inverters are unavailable without sun: 0 W is the safe side (the buy price, no surplus), not a lost value."""
    engine = started_engine(NOW, 50.0, options=SOLAR)
    _sell_prices(engine, monkeypatch, 0.4)
    power = {"power_consumption": 1000.0, "solar_production": 3000.0}  # the window still has the last numbers before it went
    result = _publish(engine, _snap(NOW, settings={"surplus_battery_first": False}, states={"sensor.solar": "unavailable"}), power, monkeypatch)
    assert result.states["price_now"] == pytest.approx(1.72)
    assert result.attributes["price_now"]["solar_share"] == 0.0
    assert result.states["flexible_surplus"] == pytest.approx(-1.0)


def test_the_sell_price_falls_back_to_the_price_history(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0, options=SOLAR)
    _sell_prices(engine, monkeypatch, None)
    history = {hour: {weekday: [0.3] for weekday in range(7)} for hour in range(24)}
    engine.kwh_avg_prices_db = {"history": history, "history_sell": history}
    result = _publish(engine, _snap(NOW), {"power_consumption": 1000.0, "solar_production": 3000.0}, monkeypatch)
    assert result.states["price_now"] == pytest.approx(0.3)
    assert result.attributes["price_now"]["source"].endswith("sell database")


def test_a_fixed_solar_sell_price_counts_through_sell_value(monkeypatch) -> None:
    """A production agreement: a kWh of sun is worth the fixed price minus the hourly price, here 0.30 - 0.40 < 0."""
    engine = started_engine(NOW, 50.0, options={**SOLAR, "production_price": 0.3})
    _sell_prices(engine, monkeypatch, 0.4)
    result = _publish(engine, _snap(NOW), {"power_consumption": 1000.0, "solar_production": 3000.0}, monkeypatch)
    assert result.states["price_now"] == pytest.approx(-0.1)
    assert result.attributes["price_now"]["sell_price"] == pytest.approx(-0.1)


def test_no_buy_price_gives_no_price(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0)
    result = _publish(engine, _snap(NOW), {"power_consumption": 1000.0}, monkeypatch)
    monkeypatch.setattr(engine, "get_grid_prices", lambda update_prices=False: {})
    result = engine.run_job(_snap(NOW), engine.publish_live_values)
    assert result.states["price_now"] is None and result.attributes["price_now"]["reason"] == "no_buy_price"


def test_a_value_that_fails_is_unknown_and_the_others_are_still_published(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0)

    def broken():
        raise RuntimeError("broke")

    monkeypatch.setattr(engine, "_publish_price_now", broken)
    result = _publish(engine, _snap(at(1, 30), settings={"price_hours_per_day": 3}), {"power_consumption": 1000.0}, monkeypatch)
    assert result.states["price_now"] is None and result.attributes["price_now"]["reason"] == "error"
    assert result.states["cheap_now"] is True


# ---------------------------------------------------------------------- #
# The solar surplus for flexible consumers
# ---------------------------------------------------------------------- #


def test_the_surplus_counts_every_consumer_and_leaves_the_battery_its_charge_first(monkeypatch) -> None:
    """4 kW sun, 1 kW house (a car and the ignored consumers are in it): 3 kW, of which the battery takes its 5 kW first."""
    engine = started_engine(NOW, 50.0, options=SOLAR)
    power = {"power_consumption": 1000.0, "solar_production": 4000.0, "ignored_consumption": 800.0}
    result = _publish(engine, _snap(NOW), power, monkeypatch)
    assert result.states["flexible_surplus"] == pytest.approx(3.0 - 5.0)
    attributes = result.attributes["flexible_surplus"]
    assert attributes["battery_reserved_kw"] == 5.0 and attributes["battery_first"] is True and attributes["house_kw"] == 1.0


def test_without_battery_first_the_whole_surplus_is_there(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0, options=SOLAR)
    power = {"power_consumption": 1000.0, "solar_production": 4000.0}
    result = _publish(engine, _snap(NOW, settings={"surplus_battery_first": False}), power, monkeypatch)
    assert result.states["flexible_surplus"] == pytest.approx(3.0)
    assert result.attributes["flexible_surplus"]["battery_first"] is False


@pytest.mark.parametrize("case", ["full", "blocked_solar_charge", "force_discharge", "battery_stopped"])
def test_a_battery_that_takes_no_sun_keeps_nothing_back(monkeypatch, case: str) -> None:
    """A full battery (at its max. level), or an action in which it does not take the sun: a surplus that is exported is shown."""
    engine = started_engine(NOW, 100.0 if case == "full" else 50.0, options=SOLAR)
    if case != "full":
        engine.last_powerwall_action = engine._published_action = case
    power = {"power_consumption": 1000.0, "solar_production": 4000.0}
    result = _publish(engine, _snap(NOW, level=100.0 if case == "full" else 50.0), power, monkeypatch)
    assert result.states["flexible_surplus"] == pytest.approx(3.0)
    assert result.attributes["flexible_surplus"]["battery_reserved_kw"] == 0.0


def test_the_reserve_follows_the_action_sent_to_the_inverter(monkeypatch) -> None:
    """A test of the user's automation holds grid_charging while the plan says blocked_solar_charge: the battery takes the sun."""
    engine = started_engine(NOW, 50.0, options=SOLAR)
    engine.last_powerwall_action, engine._published_action = "blocked_solar_charge", "grid_charging"
    result = _publish(engine, _snap(NOW), {"power_consumption": 1000.0, "solar_production": 4000.0}, monkeypatch)
    assert result.attributes["flexible_surplus"]["battery_reserved_kw"] == 5.0


def test_an_unknown_battery_level_keeps_the_reserve(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0, options=SOLAR)
    power = {"power_consumption": 1000.0, "solar_production": 4000.0}
    monkeypatch.setattr(engine, "get_battery_level_or_none", lambda stale_ok=True: None)
    result = _publish(engine, _snap(NOW), power, monkeypatch)
    assert result.attributes["flexible_surplus"]["battery_reserved_kw"] == 5.0


def test_a_charger_on_its_own_meter_takes_from_the_surplus(monkeypatch) -> None:
    """A Cable Juice Planner charger that is not in the house meter: its power is added, or the surplus would be given twice. It
    counts as it shows also when it has stopped reporting (_ignored_watt gives 0 W for a stuck charger: the safe side only for
    what is subtracted from the house)."""
    engine = started_engine(NOW, 50.0, options=SOLAR)
    engine.config["home"]["own_meter_charger_entity_ids"] = ["sensor.charger"]
    monkeypatch.setattr(engine, "_ignored_watt", lambda entity_id, start, end, short_only=False: 0.0)
    original = WindowCalculator.average

    def average(self, entity_id, start, end, error_state=0.0, short_only=False):
        return 1500.0 if entity_id == "sensor.charger" else original(self, entity_id, start, end, error_state, short_only)

    monkeypatch.setattr(WindowCalculator, "average", average)
    power = {"power_consumption": 1000.0, "solar_production": 4000.0}
    result = _publish(engine, _snap(NOW, settings={"surplus_battery_first": False}, states={"sensor.charger": "1500"}), power, monkeypatch)
    assert result.states["flexible_surplus"] == pytest.approx(1.5)
    assert result.attributes["flexible_surplus"]["own_meter_chargers_kw"] == 1.5
    lost = _publish(engine, _snap(NOW, states={"sensor.charger": "unavailable"}), power, monkeypatch)
    assert lost.states["flexible_surplus"] is None and lost.attributes["flexible_surplus"]["reason"] == "charger_unavailable"


def test_a_charger_on_its_own_meter_without_rows_counts_with_its_reading_in_its_unit(monkeypatch) -> None:
    """No rows in the window yet (just started): the number it shows now, converted to W (here kW)."""
    engine = started_engine(NOW, 50.0, options=SOLAR)
    engine.config["home"]["own_meter_charger_entity_ids"] = ["sensor.charger"]
    snap = _snap(NOW, settings={"surplus_battery_first": False}, states={"sensor.charger": "1.5"})
    snap.units["sensor.charger"] = "kW"
    snap.buffers.pop("sensor.charger", None)
    result = _publish(engine, snap, {"power_consumption": 1000.0, "solar_production": 4000.0}, monkeypatch)
    assert result.attributes["flexible_surplus"]["own_meter_chargers_kw"] == 1.5
    assert result.states["flexible_surplus"] == pytest.approx(1.5)


def test_the_live_values_read_the_raw_states_not_the_hourly_statistics(monkeypatch) -> None:
    """A window that crosses the hour must not be pulled towards the mean of the hour before (power_values() mixes it in)."""
    engine = started_engine(NOW, 50.0, options=SOLAR)
    calls = {"hourly": 0, "raw": 0}
    hourly, raw = engine.power_values, engine.interval_power_values

    def count(kind, function):
        def wrapper(*args, **kwargs):
            calls[kind] += 1
            return function(*args, **kwargs)
        return wrapper

    monkeypatch.setattr(engine, "power_values", count("hourly", hourly))
    monkeypatch.setattr(engine, "interval_power_values", count("raw", raw))
    result = engine.run_job(_snap(NOW), engine.publish_live_values)
    assert result.error is None and result.attributes["flexible_surplus"]["reason"] is None
    assert calls == {"hourly": 0, "raw": 2}


def test_a_sensor_that_only_reports_changes_keeps_its_value_in_the_window() -> None:
    """No rows inside the window (a steady house meter writes only changes): the last row before it holds, never 0 W."""
    engine = started_engine(NOW, 50.0, options=SOLAR)
    snap = _snap(NOW, settings={"surplus_battery_first": False}, states={"sensor.consumption": "650", "sensor.solar": "2000"})
    before = at(11, 20).replace(tzinfo=TZ).timestamp()
    snap.buffers.update({"sensor.consumption": [(before, 650.0)], "sensor.solar": [(before, 2000.0)], "sensor.battery_power": [(before, 0.0)]})
    result = engine.run_job(snap, engine.publish_live_values)
    assert result.error is None, result.error
    surplus = result.attributes["flexible_surplus"]
    assert (surplus["house_kw"], surplus["solar_kw"]) == (0.65, 2.0)
    assert result.states["flexible_surplus"] == pytest.approx(1.35)


def test_the_battery_discharging_is_never_a_surplus(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0, options=SOLAR)
    power = {"power_consumption": 1000.0, "solar_production": 0.0, "powerwall_discharging_consumption": 3000.0}
    result = _publish(engine, _snap(NOW, settings={"surplus_battery_first": False}), power, monkeypatch)
    assert result.states["flexible_surplus"] == pytest.approx(-1.0)


@pytest.mark.parametrize(("options", "states", "reason"), [({}, {}, "no_solar"), (SOLAR, {"sensor.consumption": "unavailable"}, "house_unavailable"),
                                                           (SOLAR, {"sensor.battery_power": "unavailable"}, "battery_unavailable")])
def test_no_surplus_without_its_readings(monkeypatch, options: dict, states: dict, reason: str) -> None:
    engine = started_engine(NOW, 50.0, options=options)
    result = _publish(engine, _snap(NOW, states=states), {"power_consumption": 1000.0, "solar_production": 4000.0}, monkeypatch)
    assert result.states["flexible_surplus"] is None
    assert result.attributes["flexible_surplus"]["reason"] == reason


# ---------------------------------------------------------------------- #
# Not part of the plan
# ---------------------------------------------------------------------- #


def test_the_settings_are_not_part_of_the_plan_hash() -> None:
    engine = started_engine(NOW, 50.0)
    hashes = []
    for settings in ({"price_hours_per_day": 3, "surplus_battery_first": True}, {"price_hours_per_day": 7, "surplus_battery_first": False}):
        result = engine.run_job(_snap(NOW, settings=settings), engine.plan_inputs_hash)
        assert result.error is None, result.error
        hashes.append(result.value)
    assert hashes[0] == hashes[1]
    changed = engine.run_job(_snap(NOW, settings={"cheap_price_periods": 4}), engine.plan_inputs_hash)
    assert changed.value != hashes[0]


def test_the_values_are_published_also_when_the_plan_fails(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0)

    def broken(*_args, **_kwargs):
        raise RuntimeError("planner broke")

    monkeypatch.setattr(engine, "cheap_grid_charge_hours", broken)
    result = engine.run_job(_snap(at(1, 30), settings={"price_hours_per_day": 3}), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert result.states["cheap_now"] is True
    assert isinstance(result.states["price_now"], float) and result.attributes["price_now"]["reason"] is None
