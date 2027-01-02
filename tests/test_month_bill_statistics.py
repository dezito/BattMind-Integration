"""The grid bills made from the hourly statistics of Home Assistant (month_bill_backfill()), so the expected bill does not wait a week:
the hours that count, the sell prices of the past, and when the statistics are read."""
from __future__ import annotations

import copy
import datetime
import math
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.battmind.const import MONTH_BILL_SENSOR_KEY, build_config, default_options
from custom_components.battmind.coordinator.constants import BACKFILL_TRIES
from custom_components.battmind.coordinator.data import CoordinatorData
from custom_components.battmind.engine.analysis.helpers import ANALYSIS_BACKFILL_VERSION, BILL_BACKFILL_KEY, FLOWS_VERSION
from custom_components.battmind.prices import create_price_provider
from custom_components.battmind.utils.month_bill import NO_SELL_PRICE, OTHER_BATTERIES, clean_bill

from .conftest import BATTERY_FLOW, CONSUMPTION, PRICE, PRODUCTION
from .test_analysis import _buffers, _run_day
from .engine_helpers import DAY, TZ, plan, snapshot, started_engine
from .test_prices import DISTRIBUTION, FLAT_TARIFFS, SPOT, TODAY, _stromligning

KEY = MONTH_BILL_SENSOR_KEY
HOUR = 3600
BUY, FLOW, HOME, SOLAR = "sensor.price", "sensor.battery_power", "sensor.consumption", "sensor.solar"
NEXT = DAY + datetime.timedelta(days=1)


def _noon(date: datetime.date) -> datetime.datetime:
    return datetime.datetime.combine(date, datetime.time(12, 5))


def _hours(first: datetime.date, last: datetime.date) -> list[float]:
    """The starts of the hours of the local days first .. last (23, 24 or 25 a day)."""
    start = datetime.datetime.combine(first, datetime.time(0), tzinfo=TZ).timestamp()
    end = datetime.datetime.combine(last + datetime.timedelta(days=1), datetime.time(0), tzinfo=TZ).timestamp()
    return [start + HOUR * index for index in range(round((end - start) / HOUR))]


def _stats(first: datetime.date, last: datetime.date, **series) -> dict:
    """1 kW in the house, nothing in the battery, 2.0 a kWh: 48 a day."""
    values = {HOME: 1000.0, FLOW: 0.0, BUY: 2.0, **{key: value for key, value in series.items()}}
    return {entity_id: [(ts, value) for ts in _hours(first, last)] for entity_id, value in values.items() if value is not None}


def _engine(today: datetime.date = NEXT, options: dict | None = None, days: int = 31):
    engine = started_engine(_noon(today), 50, options=options)
    for offset in range(1, days + 1):
        engine.analysis_db["days"].setdefault((today - datetime.timedelta(days=offset)).isoformat(), {"final": True, "statistics": True})
    return engine


def _backfill(engine, stats: dict, today: datetime.date = NEXT, batteries: int = 0, **data):
    snap = snapshot(_noon(today), 50)
    snap.other_batteries = batteries
    snap.entity_states.update(dict.fromkeys((SOLAR, "sensor.pump", "sensor.charger"), "0"))
    return engine.run_job(snap, engine.month_bill_backfill, {"stats": stats, **data})


def _bill(engine, date: datetime.date = DAY) -> dict | None:
    return engine.analysis_db["days"].get(date.isoformat(), {}).get("bill")


# --- the hours ----------------------------------------------------------------------------------------------------------


def test_the_same_day_gives_the_same_bill_recorded_and_from_the_statistics() -> None:
    engine = started_engine(
        datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0, options={"power_consumption_entity_id_include_powerwall_discharging": True},
    )
    _run_day(engine)
    recorded = copy.deepcopy(_bill(engine))
    assert recorded["n"] == 24 and recorded["sold"] > 0.0 and recorded["bought"] > 0.0
    prices = {ts.replace(tzinfo=TZ).timestamp(): price for ts, price in engine.price_provider.get_buy_real_prices().items() if ts.date() == DAY}
    stats = {entity_id: rows[1:] for entity_id, rows in _buffers().items() if entity_id != "sensor.battery_level"}
    assert all(len(rows) == 24 for rows in stats.values())
    # recorded: never made again
    assert _backfill(engine, {**stats, BUY: [(ts, 99.0) for ts in prices]}).value == 0 and _bill(engine) == recorded
    del engine.analysis_db["days"][DAY.isoformat()]["bill"]
    assert _backfill(engine, {**stats, BUY: list(prices.items())}).value == 1
    assert _bill(engine) == {**recorded, "statistics": True}


@pytest.mark.parametrize(("gone", "options"), [
    (HOME, {}), (FLOW, {}), (BUY, {}), (SOLAR, {"production_entity_id": SOLAR}),
    ("sensor.pump", {"ignore_consumption_from_entity_ids": ["sensor.pump"]}),
])
def test_an_hour_without_a_figure_from_every_sensor_is_not_known(gone: str, options: dict) -> None:
    engine = _engine(options=options)
    engine.config["home"]["own_meter_charger_entity_ids"] = ["sensor.charger"]
    extra = {"sensor.charger": 0.0, **({gone: 100.0} if gone not in (HOME, FLOW, BUY) else {})}
    stats = _stats(DAY, DAY, **extra)
    sun = {DAY: {"sunrise": datetime.datetime.combine(DAY, datetime.time(7, 30)), "sunset": datetime.datetime.combine(DAY, datetime.time(18))}}
    noon = _hours(DAY, DAY)[12]
    for missing in (gone, "sensor.charger"):
        given = {**stats, missing: [row for row in stats[missing] if row[0] != noon]}
        engine.analysis_db["days"][DAY.isoformat()].pop("bill", None)
        assert _backfill(engine, given, sun=sun).error is None
        assert _bill(engine)["n"] == 23, missing
    # a value that is no number is no figure either, and a sensor with no statistics at all gives no bill
    engine.analysis_db["days"][DAY.isoformat()].pop("bill", None)
    _backfill(engine, {**stats, gone: [(ts, math.nan if ts == noon else value) for ts, value in stats[gone]]}, sun=sun)
    assert _bill(engine)["n"] == 23
    engine.analysis_db["days"][DAY.isoformat()].pop("bill", None)
    _backfill(engine, {key: rows for key, rows in stats.items() if key != gone}, sun=sun)
    assert (_bill(engine) or {"n": 0})["n"] <= (0 if gone != SOLAR else 18)


def test_a_solar_sensor_that_is_away_in_the_dark_is_no_missing_figure() -> None:
    engine = _engine(options={"production_entity_id": SOLAR})
    stats = _stats(DAY, DAY, **{SOLAR: 100.0})
    stats[SOLAR] = [row for index, row in enumerate(stats[SOLAR]) if 9 <= index < 16]
    events = {"sunrise": datetime.datetime.combine(DAY, datetime.time(7)), "sunset": datetime.datetime.combine(DAY, datetime.time(18))}
    _backfill(engine, stats, sun={DAY: events})
    assert _bill(engine)["n"] == 24 and _bill(engine)["bought"] == pytest.approx(24.0 - 0.7)
    # the same hours in a longer day are hours with sun
    del engine.analysis_db["days"][DAY.isoformat()]["bill"]
    _backfill(engine, stats, sun={DAY: {"sunrise": events["sunrise"].replace(hour=4), "sunset": events["sunset"].replace(hour=21)}})
    assert _bill(engine)["n"] == 24 - 6
    # the polar night has none, and without a known sunrise the usual hours count
    for night, hours in ((frozenset({DAY}), 24), (frozenset(), 24 - 1)):
        del engine.analysis_db["days"][DAY.isoformat()]["bill"]
        _backfill(engine, stats, sun={DAY: {"sunrise": None, "sunset": None}}, polar_night=night)
        assert _bill(engine)["n"] == hours


def test_the_sign_of_the_battery_the_units_and_the_charger_are_read_as_in_the_recording() -> None:
    """The battery gives 3 kW and the house uses 1: with a house sensor that has the battery's share in it the house sells 2."""
    def day(own_meter: list[str], **home) -> dict:
        engine = _engine()
        engine.config["home"].update({"own_meter_charger_entity_ids": own_meter, **home})
        flow = -3000.0 if engine.config["home"]["invert_powerwall_watt_flow_entity_id"] else 3000.0
        stats = _stats(DAY, DAY, **{HOME: 1.0, FLOW: flow, "sensor.charger": 500.0})
        snap = snapshot(_noon(NEXT), 50)
        snap.units[HOME] = "kW"
        snap.entity_states["sensor.charger"] = "0"
        assert engine.run_job(snap, engine.month_bill_backfill, {"stats": stats}).error is None
        assert _bill(engine)["n"] == 24
        return _bill(engine)

    whole = {"power_consumption_entity_id_include_powerwall_discharging": True}
    for inverted in ({}, {"invert_powerwall_watt_flow_entity_id": True}):
        assert (day([], **whole, **inverted)["sold"], day([], **whole, **inverted)["bought"]) == (48.0, 0.0)
        assert day(["sensor.charger"], **whole, **inverted)["sold"] == 36.0  # the car took half a kW of it
        # the sensor has what came from the grid only
        assert (day([], **inverted)["sold"], day([], **inverted)["bought"]) == (0.0, 24.0)
    # what charges the battery is bought too
    assert day([], **whole, invert_powerwall_watt_flow_entity_id=False)["sold"] == 48.0
    engine = _engine()
    assert _backfill(engine, _stats(DAY, DAY, **{FLOW: -3000.0})).error is None and _bill(engine)["bought"] == 96.0


@pytest.mark.parametrize(("date", "hours"), [(datetime.date(2026, 10, 25), 25), (datetime.date(2026, 3, 29), 23)])
def test_a_day_the_clocks_change_has_all_its_hours(date: datetime.date, hours: int) -> None:
    today = date + datetime.timedelta(days=2)
    engine = _engine(today)
    _backfill(engine, _stats(date, date + datetime.timedelta(days=1)), today)
    assert _bill(engine, date)["n"] == hours and _bill(engine, date)["paid"] == pytest.approx(2.0 * hours)
    assert _bill(engine, date + datetime.timedelta(days=1))["n"] == 24


def test_a_past_day_with_holiday_or_extra_consumption_is_no_usual_day() -> None:
    for reader in ("holiday_hour", "extra_consumption_hour"):
        engine = _engine()
        with patch.object(engine, reader, lambda moment: moment == datetime.datetime.combine(DAY, datetime.time(9))):
            _backfill(engine, _stats(DAY - datetime.timedelta(days=1), DAY))
            assert _bill(engine)["odd"] is True and "odd" not in _bill(engine, DAY - datetime.timedelta(days=1))
            # the figure of the money of a day (from before the bill) too
            engine.analysis_db["days"][DAY.isoformat()] = {"money": {"n": 24, "of": 24, "actual": 24.0}, "self_use": {}, "ignored": 0.0}
            assert engine._month_bills()[DAY]["odd"] is True


# --- which days ---------------------------------------------------------------------------------------------------------


def test_an_installation_with_a_month_of_statistics_has_a_figure_at_once() -> None:
    first = NEXT - datetime.timedelta(days=60)
    stats = {**_stats(first, DAY), "sensor.battery_level": [(ts, 50.0) for ts in _hours(first, DAY)]}
    engine = started_engine(_noon(NEXT), 50)
    plan(engine, _noon(NEXT), 50)
    assert engine.run_job(snapshot(_noon(NEXT), 50), engine.analysis_update, {"stats": stats}).error is None  # a new installation
    assert not engine.month_bill_backfilled()
    result = _backfill(engine, stats)
    assert result.error is None and engine.month_bill_backfilled()
    shown = result.attributes[KEY]
    assert result.states[KEY] == pytest.approx(shown["so_far"] + shown["planned"] + shown["estimated"], abs=0.05)
    assert shown["so_far"] == pytest.approx(48.0 * (NEXT.day - 1)) and shown["days_known"] == NEXT.day - 1 and shown["usual_days"] == 28
    # only the days the figure reads
    assert _bill(engine, NEXT - datetime.timedelta(days=28)) and _bill(engine, NEXT - datetime.timedelta(days=29)) is None
    assert engine.month_bill_first_day(datetime.date(2026, 10, 31)) == datetime.date(2026, 10, 1)
    # the days of the year read again (a later version) keep the bill
    engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION - 1
    before = _bill(engine)
    engine.run_job(snapshot(_noon(NEXT), 50), engine.analysis_update, {"stats": stats})
    assert before is not None and _bill(engine, DAY - datetime.timedelta(days=5)) and engine.month_bill_backfilled()


def test_an_installation_from_before_gets_the_days_it_lacks_and_keeps_what_it_measured() -> None:
    engine = _engine()
    days = engine.analysis_db["days"]
    recorded, money = DAY - datetime.timedelta(days=1), DAY - datetime.timedelta(days=2)
    days[NEXT.isoformat()] = {"home": 5.0}  # today, no hour of it has a bill yet
    days[recorded.isoformat()] = {"final": True, "bill": {"n": 5, "paid": 1.0, "earned": 0.0, "bought": 1.0}}
    days[money.isoformat()] = {"final": True, "money": {"n": 24, "of": 24, "actual": 33.0}, "self_use": {"saved": 1.0}, "ignored": 0.0}
    unknown = DAY - datetime.timedelta(days=3)
    del days[unknown.isoformat()]
    hopeless = DAY - datetime.timedelta(days=4)
    days[hopeless.isoformat()] = {"final": True, "bill": {"n": 0, "paid": 0.0, "earned": 0.0, "unsold": 24}}  # no hour had a price
    first = NEXT - datetime.timedelta(days=28)
    _backfill(engine, _stats(first, NEXT))
    bills = engine._month_bills()
    assert bills[recorded]["n"] == 5 and bills[money]["cost"] == 33.0 and bills[hopeless]["cost"] == 48.0 and bills[DAY]["cost"] == 48.0
    assert len(bills) == 28 and NEXT not in bills  # (today is recorded)
    # a day the analysis does not know gets its bill, but no day there (its energy would be 0)
    assert bills[unknown]["cost"] == 48.0 and unknown.isoformat() not in days
    # an hour end on a day that was made keeps it: its hours are not kept
    engine.run_job(snapshot(_noon(NEXT), 50), engine._analysis_day, DAY, True)
    assert _bill(engine)["statistics"] is True


def test_a_day_whose_energy_was_corrected_is_made_again() -> None:
    engine = _engine()
    stats = _stats(DAY, DAY)
    _backfill(engine, stats)
    day = engine.analysis_db["days"][DAY.isoformat()]
    day.update(final=True, charged=9.0, discharged=0.0)
    rows = {f"{DAY.isoformat()}T{hour:02d}": {"home": 1.0, "charge": 0.0, "discharge": 0.0, "solar": 0.0} for hour in range(24)}
    assert day.get("flows") != FLOWS_VERSION
    assert engine._analysis_correct_flows(DAY.isoformat(), day, rows, set(rows), None, 10.0, TZ)
    assert "bill" not in day and not engine.month_bill_backfilled()
    _backfill(engine, stats)
    assert _bill(engine)["n"] == 24 and engine.month_bill_backfilled()


def test_the_days_since_a_restored_backup_get_their_bill_and_the_days_in_it_keep_their_energy() -> None:
    """The backup has days read from the statistics of an inverter that is gone: its solar and battery sensors have no statistics."""
    engine = _engine(options={"production_entity_id": SOLAR}, days=0)
    old = [NEXT - datetime.timedelta(days=offset) for offset in range(6, 40)]
    for date in old:
        engine.analysis_db["days"][date.isoformat()] = {"final": True, "statistics": True, "home": 30.0, "solar": 12.0, "charged": 5.0, "discharged": 4.0, "bill": {"n": 24, "paid": 40.0, "earned": 0.0, "statistics": True}}
    engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION
    plan(engine, _noon(NEXT), 50)
    before = copy.deepcopy(engine.analysis_db["days"])
    since = [NEXT - datetime.timedelta(days=offset) for offset in range(1, 6)]
    # (the new sensors have statistics from the day of the backup)
    stats = {**_stats(old[-1], DAY), FLOW: [(ts, 0.0) for ts in _hours(since[-1], DAY)], SOLAR: [(ts, 0.0) for ts in _hours(since[-1], DAY)]}
    result = _backfill(engine, stats)
    assert result.error is None and result.value == 5 and engine.month_bill_backfilled()
    assert engine.analysis_db["days"] == before  # no day of the analysis is made or changed
    bills = engine._month_bills()
    assert all(bills[date]["cost"] == 48.0 for date in since) and bills[old[0]]["cost"] == 40.0
    assert result.attributes[KEY]["usual_days"] == 28 and result.attributes[KEY]["days_missing"] == 0.5  # (today, until noon)
    # made again only with more hours, kept over a restart, and gone when the figure does not read them any more
    engine.analysis_db.pop(BILL_BACKFILL_KEY)
    assert _backfill(engine, stats).value == 0
    engine.load_analysis_db(copy.deepcopy(engine.analysis_db))
    assert engine._month_bills()[DAY]["cost"] == 48.0
    # a day recorded or read since goes first
    engine.analysis_db["days"][DAY.isoformat()] = {"final": True, "bill": {"n": 24, "paid": 7.0, "earned": 0.0}}
    assert engine._month_bills()[DAY]["cost"] == 7.0
    later = NEXT + datetime.timedelta(days=60)
    engine.analysis_db.pop(BILL_BACKFILL_KEY)
    assert _backfill(engine, _stats(later - datetime.timedelta(days=1), later - datetime.timedelta(days=1)), later).value == 1
    assert list(engine.analysis_db["bill_days"]) == [(later - datetime.timedelta(days=1)).isoformat()]


def test_a_bill_of_a_missing_day_is_made_again_with_more_hours_and_a_damaged_one_is_dropped() -> None:
    engine = _engine(days=0)
    assert _backfill(engine, _stats(DAY, DAY, **{BUY: None}) | {BUY: [(ts, 2.0) for ts in _hours(DAY, DAY)[:20]]}).value == 1
    assert engine._month_bills()[DAY]["n"] == 20 and DAY.isoformat() not in engine.analysis_db["days"]
    engine.analysis_db.pop(BILL_BACKFILL_KEY)
    assert _backfill(engine, _stats(DAY, DAY)).value == 1 and engine._month_bills()[DAY]["n"] == 24
    for damaged in (5, None, {"no date": {"n": 24, "paid": 1.0, "earned": 0.0}, DAY.isoformat(): "x"}):
        engine.load_analysis_db({**engine.analysis_db, "bill_days": damaged})
        assert DAY not in engine._month_bills()
        assert _backfill(engine, _stats(DAY, DAY)).value == 1 and engine._month_bills()[DAY]["n"] == 24


def test_a_failure_is_tried_again() -> None:
    engine = _engine()
    with patch("custom_components.battmind.engine.analysis.month_bill.day_bill", side_effect=RuntimeError("boom")):
        assert _backfill(engine, _stats(DAY, DAY)).error is not None
    assert not engine.month_bill_backfilled()
    assert _backfill(engine, _stats(DAY, DAY)).error is None and engine.month_bill_backfilled() and _bill(engine)["n"] == 24


def test_with_another_battery_on_the_house_sensor_there_is_no_bill() -> None:
    engine = _engine()
    plan(engine, _noon(NEXT), 50)
    result = _backfill(engine, _stats(NEXT - datetime.timedelta(days=28), DAY), batteries=1)
    assert engine.month_bill_backfilled() and _bill(engine) is None
    assert result.states[KEY] is None and result.attributes[KEY]["reason"] == OTHER_BATTERIES
    assert result.attributes[KEY]["low"] is result.attributes[KEY]["estimated"] is result.attributes[KEY]["average_price"] is None
    # and none is recorded
    snap = snapshot(_noon(DAY), 50)
    snap.other_batteries = 1
    rows = [{"home": 1.0}]
    engine.analysis_db["days"][DAY.isoformat()]["bill"] = {"n": 5, "paid": 1.0, "earned": 0.0}
    assert engine.run_job(snap, engine._analysis_day_bill, DAY.isoformat(), [f"{DAY.isoformat()}T05"], rows).value is None


# --- the sell prices of the past ----------------------------------------------------------------------------------------


def test_an_hour_that_sold_without_a_sell_price_stays_unknown_and_says_why() -> None:
    engine = _engine(options={"power_consumption_entity_id_include_powerwall_discharging": True})
    first = NEXT - datetime.timedelta(days=28)
    stats = _stats(first, DAY)
    stats[FLOW] = [(ts, 3000.0 if index % 24 == 18 else -0.0) for index, (ts, _) in enumerate(stats[FLOW])]  # + is discharging: a sale
    plan(engine, _noon(NEXT), 50)
    with patch.object(engine.price_provider, "combine_sell_history", return_value={}):
        result = _backfill(engine, stats)
    bill = clean_bill(_bill(engine))
    assert bill["n"] == 23 and bill["unsold"] == 1.0
    assert result.states[KEY] is None and result.attributes[KEY]["reason"] == NO_SELL_PRICE
    assert result.attributes[KEY]["usual_days"] == 0 and result.attributes[KEY]["days_without_sell_price"] == 28
    # with the prices the days have all their hours, and the bills made without them are made again
    engine.analysis_db.pop(BILL_BACKFILL_KEY)
    result = _backfill(engine, stats)
    assert _bill(engine)["n"] == 24 and "unsold" not in _bill(engine) and result.states[KEY] is not None
    # never the other way round
    engine.analysis_db.pop(BILL_BACKFILL_KEY)
    with patch.object(engine.price_provider, "combine_sell_history", return_value={}):
        assert _backfill(engine, stats).value == 0 and _bill(engine)["n"] == 24


def test_a_sell_price_read_without_its_tariffs_sets_no_marker_and_the_days_are_made_again() -> None:
    """Right after a restart: Energi Data Service gives prices without tariffs, and the kept prices of today look like a complete read."""
    engine = _engine(options={"power_consumption_entity_id_include_powerwall_discharging": True})
    noon = _noon(NEXT)
    snap = snapshot(noon, 50)
    rows = [{"hour": datetime.datetime.combine(NEXT, datetime.time(hour), tzinfo=TZ).isoformat(), "price": 3.0} for hour in range(24)]
    read = {"raw_today": rows, "raw_tomorrow": [], "tomorrow_valid": False, "tariffs": EDS_TARIFFS}
    bare = {**read, "raw_today": [{**row, "price": 1.0} for row in rows], "tariffs": {"additional_tariffs": {}, "tariffs": {}}}
    stats = _stats(DAY, DAY, **{BUY: 3.0})
    stats[FLOW] = [(ts, 3000.0 if index in (18, 19) else 0.0) for index, (ts, _) in enumerate(stats[FLOW])]

    def made(attributes: dict):
        engine.price_provider.update_prices({"attributes": {BUY: attributes}, "values": {}}, noon, TZ)
        assert engine.price_provider.sell_real_prices  # (the kept ones, when the read lacks its tariffs)
        return engine.run_job(snap, engine.month_bill_backfill, {"stats": stats})

    engine.price_provider.update_prices({"attributes": {BUY: read}, "values": {}}, noon, TZ)
    assert made(bare).error is None and not engine.month_bill_backfilled()
    assert (_bill(engine)["n"], _bill(engine)["unsold"], _bill(engine)["earned"]) == (22, 2, 0.0)
    assert made(read).value == 1 and engine.month_bill_backfilled()
    assert _bill(engine)["n"] == 24 and _bill(engine)["earned"] == pytest.approx(4 * 1.27)  # 3.00 less 1.55 of tariffs, 0.15 of costs and the fee of 0.03


def test_what_the_consumers_outside_the_plan_cost_waits_for_the_sell_price_too() -> None:
    """An hour that bought, and would have sold without the pump: the bill of the hour is known, the pump's part of it is not."""
    engine = _engine(options={"production_entity_id": SOLAR, "ignore_consumption_from_entity_ids": ["sensor.pump"]})
    stats = _stats(DAY, DAY, **{HOME: 4000.0, SOLAR: 0.0, "sensor.pump": 3000.0})
    stats[SOLAR] = [(ts, 2000.0 if index == 12 else 0.0) for index, (ts, _) in enumerate(stats[SOLAR])]
    provider = engine.price_provider
    with patch.object(provider, "sell_history_ready", return_value=False), patch.object(provider, "combine_sell_history", return_value={}):
        assert _backfill(engine, stats).value == 1
    assert (_bill(engine)["n"], _bill(engine)["other_n"]) == (24, 23) and not engine.month_bill_backfilled()
    assert _backfill(engine, stats).value == 1 and engine.month_bill_backfilled()
    assert _bill(engine)["n"] == 24 and "other_n" not in _bill(engine)


def test_the_end_of_the_tries_is_published_after_the_next_plan() -> None:
    engine = _engine()
    plan(engine, _noon(NEXT), 50)
    engine._month_bill_shown = None

    def published() -> dict:
        return engine.run_job(snapshot(_noon(NEXT), 50), engine.month_bill_publish).attributes.get(KEY, {})

    assert published()["reading_history"] is True
    assert published() == {}  # no news
    engine.month_bill_retry = False
    assert published()["reading_history"] is False


def test_the_unit_of_every_sensor_is_known_before_the_statistics_are_read_with_it() -> None:
    """A kW sensor without a state would be read as W: a thousandth of the use, for good."""
    engine = _engine(options={"production_entity_id": SOLAR, "ignore_consumption_from_entity_ids": ["sensor.pump"]})
    stats = _stats(DAY, DAY, **{SOLAR: 0.0, "sensor.pump": 0.0, HOME: 1.0})

    def made(**states):
        snap = snapshot(_noon(NEXT), 50)
        snap.entity_states.update({SOLAR: "0", "sensor.pump": "0"})
        snap.units.update({HOME: "kW", SOLAR: "W", "sensor.pump": "W"})
        for entity_id, state in states.items():
            snap.entity_states[entity_id] = state
            snap.units.pop(entity_id, None)
        return engine.run_job(snap, engine.month_bill_backfill, {"stats": stats})

    for entity_id in (HOME, FLOW, SOLAR, "sensor.pump"):
        for state in (None, "unavailable", "unknown"):
            assert made(**{entity_id: state}).value == 0
            assert not engine.month_bill_backfilled() and _bill(engine) is None, (entity_id, state)
    # a sensor that gives a number and has no unit is in W, as everywhere
    assert made(**{"sensor.pump": "0"}).value == 1 and engine.month_bill_backfilled() and _bill(engine)["bought"] == 24.0


@pytest.mark.parametrize("own_meter", [False, True])
def test_a_charger_battmind_found_itself_without_statistics_does_not_stop_every_hour(own_meter: bool) -> None:
    engine = _engine(options={"power_consumption_entity_id_include_powerwall_discharging": True})
    home = engine.config["home"]
    home["own_meter_charger_entity_ids"] = ["sensor.charger"] if own_meter else []
    home["auto_ignored_entity_ids"] = [] if own_meter else ["sensor.charger"]
    home["entity_ids"]["ignore_consumption_from_entity_ids"] = [] if own_meter else ["sensor.charger"]
    stats = _stats(DAY, DAY)
    assert _backfill(engine, stats).value == 1
    assert _bill(engine)["n"] == 24 and _bill(engine)["bought"] == 24.0 and _bill(engine).get("other_n", 24) == (24 if own_meter else 0)
    # an hour that sold depends on what a charger on its own meter took of it
    engine.analysis_db["days"][DAY.isoformat()].pop("bill")
    _backfill(engine, {**stats, FLOW: [(ts, 3000.0 if index == 18 else 0.0) for index, (ts, _) in enumerate(stats[FLOW])]})
    assert (_bill(engine)["n"], _bill(engine)["sold"], _bill(engine).get("unsold", 0)) == ((23, 0.0, 1) if own_meter else (24, 2.0, 0))
    # nor does one that has no state yet: its unit is not known, so its statistics are not read
    engine.analysis_db["days"][DAY.isoformat()].pop("bill")
    snap = snapshot(_noon(NEXT), 50)
    assert "sensor.charger" not in snap.entity_states
    assert engine.run_job(snap, engine.month_bill_backfill, {"stats": {**stats, "sensor.charger": [(ts, 0.001) for ts in _hours(DAY, DAY)]}}).value == 1
    assert _bill(engine)["n"] == 24 and _bill(engine).get("other_n", 24) == (24 if own_meter else 0) and engine.month_bill_backfilled()
    # with some statistics an hour without them is a gap, as for the others
    engine.analysis_db["days"][DAY.isoformat()].pop("bill")
    _backfill(engine, {**stats, "sensor.charger": [(ts, 0.0) for ts in _hours(DAY, DAY)[:20]]})
    assert _bill(engine)["n"] == 20
    # one the user listed is still required
    if not own_meter:
        home["auto_ignored_entity_ids"] = []
        engine.analysis_db["days"][DAY.isoformat()].pop("bill")
        _backfill(engine, stats)
        assert _bill(engine) is None


def _combined(options: dict, attributes: dict, now: datetime.datetime, values: dict | None = None):
    provider = create_price_provider(build_config({**default_options(), **options}))
    provider.update_prices({"attributes": attributes, "values": values or {}}, now, TZ)
    return provider


def _eds_rows(date: datetime.date) -> dict:
    rows = [{"hour": datetime.datetime.combine(date, datetime.time(hour), tzinfo=TZ).isoformat(), "price": 3.0} for hour in range(24)]
    return {"raw_today": rows, "raw_tomorrow": [], "tomorrow_valid": False}


EDS = {"energidataservice_buy_entity_id": "sensor.buy", "energidataservice_sell_entity_id": "sensor.sell", "sell_fee": 0.05}
EDS_TARIFFS = {
    "additional_tariffs": {"transmissions_nettarif": 0.1, "systemtarif": 0.05, "elafgift": 0.9},
    "tariffs": {str(hour): 0.5 if 17 <= hour <= 20 else 0.2 for hour in range(24)},
}


def test_the_sell_price_of_the_past_is_made_as_the_live_one() -> None:
    now = datetime.datetime(2026, 10, 22, 12)
    with_tariffs = {**_eds_rows(now.date()), "tariffs": EDS_TARIFFS}
    provider = _combined(EDS, {"sensor.buy": with_tariffs, "sensor.sell": with_tariffs}, now)
    evening = datetime.datetime(2026, 10, 20, 18, tzinfo=TZ).timestamp()
    night = datetime.datetime(2026, 10, 20, 3, tzinfo=TZ).timestamp()
    made = provider.combine_sell_history({"sensor.sell": {evening: 3.0, night: 3.0}}, (), now, TZ)
    live = provider.get_sell_real_prices()
    assert made == {evening: live[datetime.datetime(2026, 10, 22, 18)], night: live[datetime.datetime(2026, 10, 22, 3)]}
    assert made[evening] == pytest.approx(round(3.0 - 1.55 - 0.05 - 0.15, 2)) and made[night] > made[evening]
    # the tariffs of now are not the ones of another month: what the price held then is not known
    september = datetime.datetime(2026, 9, 30, 18, tzinfo=TZ).timestamp()
    assert provider.combine_sell_history({"sensor.sell": {september: 3.0}}, (), now, TZ) == {}
    # a sensor that is not read now would look like one without tariffs
    for gone in ({"sensor.buy": with_tariffs}, {"sensor.buy": with_tariffs, "sensor.sell": {}}):
        lost = _combined(EDS, gone, now)
        assert lost.combine_sell_history({"sensor.sell": {evening: 3.0}}, (), now, TZ) == {} and not lost.sell_history_ready()
    assert provider.sell_history_ready() and provider.sell_history_entity_ids() == ["sensor.sell"]


def test_the_past_is_made_only_with_a_read_that_has_its_tariffs() -> None:
    """3.00 with tariffs of 1.55, a fee of 0.05 and 0.15 of costs is 1.25. Read without the tariffs it would be 2.80 for good."""
    now = datetime.datetime(2026, 10, 22, 12)
    evening = datetime.datetime(2026, 10, 20, 18, tzinfo=TZ).timestamp()
    full = {**_eds_rows(now.date()), "tariffs": EDS_TARIFFS}
    without = [{**row, "price": 1.0} for row in full["raw_today"]]
    partly = {"additional_tariffs": EDS_TARIFFS["additional_tariffs"], "tariffs": {"1": 0.2}}
    reads = {
        "empty": {**full, "raw_today": without, "tariffs": {"additional_tariffs": {}, "tariffs": {}}},
        "complete attribute, bare prices": {**full, "raw_today": [{**row, "price": 1.95 - (0.5 if 17 <= hour <= 20 else 0.2)} for hour, row in enumerate(full["raw_today"])]},
        "unknown": {**full, "raw_today": [{**row, "price": 1.7} for row in full["raw_today"]], "tariffs": partly},
        "no attribute": {**full, "raw_today": without, "tariffs": None},
        "no attribute, nothing kept": {**full, "raw_today": [{**row, "hour": row["hour"].replace("-22T", "-23T")} for row in without], "tariffs": None},
    }
    for name, read in reads.items():
        provider = _combined(EDS, {"sensor.buy": full, "sensor.sell": full}, now)
        assert provider.sell_history_ready() and provider.combine_sell_history({"sensor.sell": {evening: 3.0}}, (), now, TZ) == {evening: 1.25}
        later = now + datetime.timedelta(days=1) if "nothing kept" in name else now
        provider.update_prices({"attributes": {"sensor.buy": read, "sensor.sell": read}, "values": {}}, later, TZ)
        assert not provider.sell_history_ready(), name
        assert provider.combine_sell_history({"sensor.sell": {evening: 3.0}}, (), later, TZ) == {}, name
        provider.update_prices({"attributes": {"sensor.buy": full, "sensor.sell": full}, "values": {}}, now, TZ)
        assert provider.sell_history_ready(), name
    # tariffs that were never in use are none that are missing
    assert _combined(EDS, {"sensor.buy": _eds_rows(now.date()), "sensor.sell": _eds_rows(now.date())}, now).sell_history_ready()


def test_the_sell_sensor_is_judged_on_its_own_tariffs() -> None:
    """The buy sensor has its tariffs, the sell sensor had them and has none now: 1.25 would be 2.80."""
    now = datetime.datetime(2026, 10, 22, 12)
    evening = datetime.datetime(2026, 10, 20, 18, tzinfo=TZ).timestamp()

    def read(provider, moment: datetime.datetime, sell: bool, buy: bool = True) -> None:
        rows = _eds_rows(moment.date())
        attributes = {"sensor.buy": {**rows, "tariffs": EDS_TARIFFS if buy else None}, "sensor.sell": {**rows, "tariffs": EDS_TARIFFS if sell else None}}
        provider.update_prices({"attributes": attributes, "values": {}}, moment, TZ)

    provider = create_price_provider(build_config({**default_options(), **EDS}))
    read(provider, now, True)
    assert provider.sell_history_ready() and provider.combine_sell_history({"sensor.sell": {evening: 3.0}}, (), now, TZ) == {evening: 1.25}
    for restart in (False, True):
        if restart:
            stored = provider.tariff_memory_for_store(), provider.kept_prices_for_store()
            provider = create_price_provider(build_config({**default_options(), **EDS}))
            provider.load_tariff_memory(stored[0])
            provider.load_kept_prices(stored[1])
        for hours in (1, 30, 31 * 24 - 13):  # (however long: the past sales are from when it had them)
            read(provider, now + datetime.timedelta(hours=hours), False)
            assert not provider.sell_history_ready(), (restart, hours)
            assert provider.combine_sell_history({"sensor.sell": {evening: 3.0}}, (), now, TZ) == {}
            live = provider.get_sell_real_prices()
            assert live and set(live.values()) == {2.8}  # the prices of now are as before
    read(provider, now + datetime.timedelta(days=32), False)
    assert provider.sell_history_ready()
    # seen while the clock was wrong: it counts from now, not from then
    stored = provider.kept_prices_for_store()
    stored["sell"]["tariffs_seen"] = (now + datetime.timedelta(days=900)).isoformat()
    provider.load_kept_prices(stored)
    read(provider, now + datetime.timedelta(days=33), False)
    assert not provider.sell_history_ready()
    read(provider, now + datetime.timedelta(days=65), False)
    assert provider.sell_history_ready()
    # it has them again
    read(provider, now + datetime.timedelta(days=66), True)
    assert provider.sell_history_ready()


def test_a_sell_sensor_that_never_had_tariffs_is_waited_for_half_a_day() -> None:
    now = datetime.datetime(2026, 10, 22, 12)
    evening = datetime.datetime(2026, 10, 20, 18, tzinfo=TZ).timestamp()

    def read(provider, moment: datetime.datetime, buy=EDS_TARIFFS, **sell) -> bool:
        rows = _eds_rows(moment.date())
        sensors = {"sensor.buy": {**rows, "tariffs": buy}, "sensor.sell": {**rows, **sell}, "sensor.other": rows}
        provider.update_prices({"attributes": sensors, "values": {}}, moment, TZ)
        return provider.sell_history_ready()

    def restarted(stored=None, **options):
        provider = create_price_provider(build_config({**default_options(), **EDS, **options}))
        provider.load_kept_prices(stored)
        return provider

    # the time counts from the first read with prices
    provider = restarted()
    assert not read(provider, now - datetime.timedelta(hours=12), raw_today=[])
    assert not read(provider, now) and not read(provider, now + datetime.timedelta(hours=11))
    provider = restarted(provider.kept_prices_for_store())  # the time counts on over a restart
    assert not read(provider, now + datetime.timedelta(hours=11, minutes=30))
    # a read without prices says nothing
    assert not read(provider, now + datetime.timedelta(hours=11, minutes=40), raw_today=[])
    assert read(provider, now + datetime.timedelta(hours=12))
    assert provider.combine_sell_history({"sensor.sell": {evening: 1.0}}, (), now, TZ) == {evening: 0.8}
    stored = provider.kept_prices_for_store()
    assert read(restarted(stored), now + datetime.timedelta(hours=13))
    # what a sale costs is not known while the buy sensor lacks its tariffs
    assert not read(provider, now + datetime.timedelta(hours=14), buy=None) and read(provider, now + datetime.timedelta(hours=15))
    # another sell sensor, a damaged entry, a time to come and the store of an older version say nothing
    assert not read(restarted(stored, energidataservice_sell_entity_id="sensor.other"), now + datetime.timedelta(hours=13))
    for since in ("x", 5, None, "2026-10-22T10:00:00+02:00", (now + datetime.timedelta(days=9)).isoformat()):
        odd = restarted({**stored, "sell": {**stored["sell"], "plain_since": since}})
        assert not read(odd, now + datetime.timedelta(hours=13)), since
        assert read(odd, now + datetime.timedelta(hours=25)), since


def test_a_tariff_that_is_not_known_now_is_waited_for() -> None:
    config, data = _stromligning()
    now = datetime.datetime.combine(TODAY, datetime.time(16, 40))
    provider = create_price_provider(config)
    provider.update_prices({**data, "values": {**data["values"], "sensor.sell_tax": math.nan}}, now, TZ)
    assert not provider.sell_history_ready()
    provider.update_prices(data, now, TZ)
    assert provider.sell_history_ready()


def test_a_backup_that_is_waited_for_does_not_take_the_prices_of_the_first_provider_away() -> None:
    """Strømligning has the prices; the sell sensor of Energi Data Service, behind it, has no tariffs and is waited for half a day."""
    config, data = _stromligning()
    config["prices"]["entity_ids"].update({"energidataservice_buy_entity_id": "sensor.eds_buy", "energidataservice_sell_entity_id": "sensor.eds_sell"})
    now = datetime.datetime.combine(TODAY, datetime.time(16, 40))
    provider = create_price_provider(config)
    rows = _eds_rows(now.date())
    sensors = {**data["attributes"], "sensor.eds_buy": {**rows, "tariffs": EDS_TARIFFS}, "sensor.eds_sell": rows}
    provider.update_prices({**data, "attributes": sensors}, now, TZ)
    assert not provider.sell_history_ready() and provider.sell_history_waits_for() == ["Energi Data Service"]
    evening = datetime.datetime.combine(TODAY, datetime.time(18))
    price = SPOT[TODAY] + DISTRIBUTION[18] + sum(FLAT_TARIFFS.values())
    past = (evening - datetime.timedelta(days=1)).replace(tzinfo=TZ).timestamp()
    history = {"sensor.sell": {past: price}, "sensor.eds_sell": {past: 9.0, past + HOUR: 9.0}}
    assert provider.combine_sell_history(history, (), now, TZ) == {past: 2.47}  # 2.611 less the fee and Energinet's 0.03 + 0.043 + 0.072


def test_the_price_of_a_backup_is_not_kept_while_the_first_provider_is_not_ready() -> None:
    config, data = _stromligning()
    config["prices"]["entity_ids"].update({"energidataservice_buy_entity_id": "sensor.eds_buy", "energidataservice_sell_entity_id": "sensor.eds_sell"})
    now = datetime.datetime.combine(TODAY, datetime.time(16, 40))
    provider = create_price_provider(config)
    eds = {**_eds_rows(now.date()), "tariffs": EDS_TARIFFS}
    sensors = {**data["attributes"], "sensor.eds_buy": eds, "sensor.eds_sell": eds}
    past = datetime.datetime.combine(TODAY - datetime.timedelta(days=1), datetime.time(18), tzinfo=TZ).timestamp()
    price = SPOT[TODAY] + DISTRIBUTION[18] + sum(FLAT_TARIFFS.values())
    history = {"sensor.sell": {past: price}, "sensor.eds_sell": {past: 3.0, past + HOUR: 3.0}}
    only_eds = {past + HOUR: 1.27}  # 3.00 less 1.55 of tariffs, 0.15 of costs and the fee of 0.03
    reads = {
        "a tariff is not known": {"attributes": sensors, "values": {**data["values"], "sensor.sell_tax": math.nan}},
        "the sensors are away": {"attributes": {"sensor.eds_buy": eds, "sensor.eds_sell": eds}, "values": {}},
    }
    for name, read in reads.items():
        provider.update_prices(read, now, TZ)
        assert provider.sell_history_waits_for() == ["Strømligning"], name
        assert provider.combine_sell_history(history, (), now, TZ) == only_eds, name
        assert provider.first_buy_prices_read() == (name == "a tariff is not known")
    provider.update_prices({**data, "attributes": sensors}, now, TZ)
    assert provider.sell_history_ready() and provider.first_buy_prices_read()
    assert provider.combine_sell_history(history, (), now, TZ) == {past: 2.47, **only_eds}


def test_a_price_without_tariffs_counts_in_every_month_and_the_buy_sensor_is_read_as_live() -> None:
    now = datetime.datetime(2026, 10, 2, 12)
    september = datetime.datetime(2026, 9, 30, 18, tzinfo=TZ).timestamp()
    provider = _combined({**EDS, "energidataservice_sell_entity_id": ""}, {"sensor.buy": _eds_rows(now.date())}, now)
    assert provider.sell_history_entity_ids() == ["sensor.buy"]  # live sells at the buy sensor too
    assert provider.combine_sell_history({"sensor.buy": {september: 3.0}}, (), now, TZ) == {september: 2.95}


def test_the_recorded_tariffs_of_the_hour_are_used_where_there_are_some() -> None:
    config, data = _stromligning()
    provider = create_price_provider(config)
    now = datetime.datetime.combine(TODAY, datetime.time(16, 40))
    provider.update_prices(data, now, TZ)
    october = datetime.datetime(2026, 10, 20, 18, tzinfo=TZ).timestamp()
    september = datetime.datetime(2026, 9, 20, 18, tzinfo=TZ).timestamp()
    price = SPOT[TODAY] + DISTRIBUTION[18] + sum(FLAT_TARIFFS.values())
    history = {"sensor.sell": {october: price, september: price}}
    live = provider.get_sell_real_prices()[datetime.datetime.combine(TODAY, datetime.time(18))]
    assert provider.combine_sell_history(history, (), now, TZ) == {october: live}
    recorded = {**{entity_id: {september: value * 2.0} for entity_id, value in FLAT_TARIFFS.items()}, "sensor.sell_distribution": {september: 0.1}}
    assert set(provider.sell_history_entity_ids()) == {"sensor.sell", *recorded}
    doubled = price - 2.0 * sum(FLAT_TARIFFS.values()) - 0.1 - 0.03 - 2.0 * (0.043 + 0.072)
    assert provider.combine_sell_history({**history, **recorded}, (), now, TZ)[september] == pytest.approx(doubled, abs=0.006)
    # one of the tariffs is not recorded: the hour's are not known
    del recorded["sensor.sell_tax"]
    assert september not in provider.combine_sell_history({**history, **recorded}, (), now, TZ)


def test_the_providers_are_put_together_as_live() -> None:
    now = datetime.datetime(2026, 10, 22, 12)
    first, second = 1000.0 * HOUR, 1001.0 * HOUR
    raw = [{"start": f"2026-10-22T{hour:02d}:00:00+02:00", "end": f"2026-10-22T{hour:02d}:59:59+02:00", "value": 1.0} for hour in range(24)]
    options = {**EDS, "energypriceforecast_buy_entity_id": "sensor.epf"}
    attributes = {"sensor.buy": _eds_rows(now.date()), "sensor.sell": _eds_rows(now.date()), "sensor.epf": {"raw_today": raw, "raw_tomorrow": []}}
    provider = _combined(options, attributes, now)
    made = provider.combine_sell_history({"sensor.sell": {first: 2.0}, "sensor.epf": {first: 1.0, second: 1.0}}, (), now, TZ)
    assert made == {first: 1.95, second: 0.95}
    # a provider that says that a sale is worth nothing decides for every hour
    nothing = provider.providers[0]
    with patch.object(type(nothing), "sells_nothing", True, create=True):
        made = provider.combine_sell_history({"sensor.sell": {first: 2.0}}, [second], now, TZ)
    assert made == {second: -0.05}


# --- when it is read ----------------------------------------------------------------------------------------------------


def _row(ts: float, mean=None, state=None) -> dict:
    return {"start": ts, "mean": mean, "state": state}


@pytest.fixture
def recorder(hass: HomeAssistant, loaded_entry, monkeypatch) -> SimpleNamespace:
    """The recorder of the entry's coordinator, with 40 days of statistics."""
    coordinator = loaded_entry.runtime_data
    hass.config.components.add("recorder")
    found = SimpleNamespace(coordinator=coordinator, asked=[], fail=False, rows=lambda entity_id, ts: _row(ts, 1.0 if entity_id == PRICE else 0.0 if entity_id in (BATTERY_FLOW, PRODUCTION) else 1000.0))

    async def executor(func, *args):
        return await hass.async_add_executor_job(func, *args)

    def statistics(_hass, start, end, entities, *_args):
        if end - start < datetime.timedelta(days=20):
            return {}  # (another reader: the checks of the sensors)
        found.asked.append((start, end, set(entities)))
        if found.fail:
            raise RuntimeError("not ready")
        count = min(round((end - start).total_seconds() / HOUR), 960)
        return {entity_id: [_row_ for index in range(count) if (_row_ := found.rows(entity_id, end.timestamp() - HOUR * (count - index)))] for entity_id in entities}

    monkeypatch.setattr("homeassistant.components.recorder.get_instance", lambda _hass: SimpleNamespace(async_add_executor_job=executor))
    monkeypatch.setattr("homeassistant.components.recorder.statistics.statistics_during_period", statistics)
    monkeypatch.setattr("homeassistant.components.recorder.history.get_significant_states", lambda *_args, **_kwargs: {})
    coordinator._backfill_tries = 0
    yield found
    if "recorder" in hass.config.components:
        hass.config.components.remove("recorder")


async def _start(hass: HomeAssistant, coordinator) -> None:
    coordinator.start_history_backfills()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_statistics_are_read_once_for_the_days_of_the_figure(hass: HomeAssistant, recorder) -> None:
    coordinator = recorder.coordinator
    engine = coordinator.engine
    engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION  # an installation from before
    today = coordinator._local_now().date()
    first = min(today.replace(day=1), today - datetime.timedelta(days=28))
    for offset in range(1, 41):
        engine.analysis_db["days"][(today - datetime.timedelta(days=offset)).isoformat()] = {"final": True}
    assert BILL_BACKFILL_KEY not in engine.analysis_db
    await _start(hass, coordinator)
    [(start, end, entities)] = recorder.asked
    local = [dt_util.as_local(moment).replace(tzinfo=None) for moment in (start, end)]
    assert local == [datetime.datetime.combine(first, datetime.time(0)), datetime.datetime.combine(today, datetime.time(0))]
    assert entities == {CONSUMPTION, BATTERY_FLOW, PRODUCTION, PRICE}
    assert engine.month_bill_backfilled() and _bill(engine, first)["n"] >= 23 and _bill(engine, today - datetime.timedelta(days=1))["statistics"]
    assert coordinator.attributes[KEY]["usual_days"] == 28
    await _start(hass, coordinator)
    assert len(recorder.asked) == 1


async def test_a_new_installation_reads_the_year_and_then_the_bills(hass: HomeAssistant, recorder) -> None:
    engine = recorder.coordinator.engine
    engine.analysis_db.pop("backfilled", None)
    await _start(hass, recorder.coordinator)
    assert len(recorder.asked) == 2 and engine.analysis_backfilled() and engine.month_bill_backfilled()
    assert recorder.coordinator.attributes[KEY]["usual_days"] == 28


async def test_what_can_not_be_read_is_tried_again_after_the_next_hour(hass: HomeAssistant, recorder) -> None:
    coordinator = recorder.coordinator
    coordinator.engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION
    recorder.fail = True
    await _start(hass, coordinator)
    assert len(recorder.asked) == 1 and not coordinator.engine.month_bill_backfilled()
    # the prices are not there yet: the statistics are not read
    with patch.object(coordinator.price_provider, "get_buy_real_prices", return_value={}):
        await _start(hass, coordinator)
    with patch.object(coordinator.price_provider, "first_buy_prices_read", return_value=False):
        await _start(hass, coordinator)
    # the recorder is not loaded
    hass.config.components.remove("recorder")
    await _start(hass, coordinator)
    hass.config.components.add("recorder")
    assert len(recorder.asked) == 1 and not coordinator.engine.month_bill_backfilled()
    recorder.fail = False
    await coordinator._async_hour_end()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(recorder.asked) == 2 and coordinator.engine.month_bill_backfilled()


async def test_a_sell_price_that_is_not_ready_keeps_only_the_hours_that_sold_away(hass: HomeAssistant, recorder) -> None:
    coordinator = recorder.coordinator
    usual = recorder.rows
    recorder.rows = lambda entity_id, ts: _row(ts, 3000.0) if entity_id == PRODUCTION and ts % 86400 == 12 * HOUR else usual(entity_id, ts)
    coordinator.engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION
    yesterday = coordinator._local_now().date() - datetime.timedelta(days=1)
    coordinator.engine.analysis_db["days"][yesterday.isoformat()] = {"final": True}
    provider = coordinator.price_provider
    with patch.object(provider, "sell_history_ready", return_value=False), patch.object(provider, "combine_sell_history", return_value={}):
        for tries in range(1, BACKFILL_TRIES + 3):
            await _start(hass, coordinator)
            assert len(recorder.asked) == min(tries, BACKFILL_TRIES), tries
            bill = _bill(coordinator.engine, yesterday)
            assert bill["n"] >= 22 and bill["unsold"] == 1 and not coordinator.engine.month_bill_backfilled()
            assert coordinator.engine.month_bill_retry == (tries < BACKFILL_TRIES)
    coordinator._backfill_tries = 0  # (the next start, with the sell price ready)
    await _start(hass, coordinator)
    assert coordinator.engine.month_bill_backfilled() and "unsold" not in _bill(coordinator.engine, yesterday)


async def test_a_sell_price_no_hour_needs_is_not_waited_for(hass: HomeAssistant, recorder) -> None:
    coordinator = recorder.coordinator
    coordinator.engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION
    with patch.object(coordinator.price_provider, "sell_history_ready", return_value=False):
        await _start(hass, coordinator)
    assert len(recorder.asked) == 1 and coordinator.engine.month_bill_backfilled()
    assert coordinator.attributes[KEY]["usual_days"] == 28 and coordinator.attributes[KEY]["reading_history"] is False


async def test_a_first_price_sensor_that_is_gone_keeps_the_days_away_until_the_last_try(hass: HomeAssistant, recorder) -> None:
    coordinator = recorder.coordinator
    coordinator.engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION
    with patch.object(coordinator.price_provider, "first_buy_prices_read", return_value=False):
        for tries in range(1, BACKFILL_TRIES + 1):
            await _start(hass, coordinator)
            assert len(recorder.asked) == (tries == BACKFILL_TRIES), tries
    assert coordinator.engine.month_bill_backfilled() and coordinator.attributes[KEY]["usual_days"] == 28


async def test_it_gives_up_until_the_next_start(hass: HomeAssistant, recorder) -> None:
    coordinator = recorder.coordinator
    coordinator.engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION
    recorder.fail = True
    for _ in range(BACKFILL_TRIES + 3):
        await _start(hass, coordinator)
    assert len(recorder.asked) == BACKFILL_TRIES


async def test_the_states_of_the_prices_that_can_not_be_read_are_a_failure_too(hass: HomeAssistant, recorder, monkeypatch) -> None:
    def fails(*_args, **_kwargs):
        raise RuntimeError("busy")

    coordinator = recorder.coordinator
    coordinator.engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION
    monkeypatch.setattr("homeassistant.components.recorder.history.get_significant_states", fails)
    await _start(hass, coordinator)
    assert not coordinator.engine.month_bill_backfilled()


async def test_nothing_is_read_with_another_battery_on_the_house_sensor(hass: HomeAssistant, recorder) -> None:
    coordinator = recorder.coordinator
    coordinator.engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION
    with patch.object(CoordinatorData, "_other_batteries", return_value=1):
        await _start(hass, coordinator)
    assert recorder.asked == [] and coordinator.engine.month_bill_backfilled()


async def test_only_a_mean_is_a_measurement_and_only_an_hourly_price_is_the_one_at_the_end_of_the_hour(hass: HomeAssistant, recorder, monkeypatch) -> None:
    coordinator = recorder.coordinator
    end = datetime.datetime.now(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - datetime.timedelta(hours=3)

    monkeypatch.setattr("homeassistant.components.recorder.statistics.statistics_during_period", lambda _hass, _start, _end, entities, *_args: {
        entity_id: [_row(start.timestamp() + HOUR * index, state=1.0) for index in range(3)] for entity_id in entities
    })

    async def read(exact: bool) -> dict:
        return await coordinator._async_hourly_history({CONSUMPTION, PRICE}, [PRICE], start, end, exact=exact)

    assert set(await read(False)) == {CONSUMPTION, PRICE} and set(await read(True)) == {PRICE}
    quarters = {datetime.datetime(2026, 1, 1, 0, 15 * index): 1.0 for index in range(4)}
    with patch.object(coordinator.price_provider, "get_buy_real_prices", return_value=quarters):
        assert await read(True) == {}
