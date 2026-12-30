"""Energi Data Service reads whose prices or tariffs attribute lack part of the tariffs (prices/energidataservice.py).

All expected numbers are literals. The tariffs are 0.4 kr grid tariff per hour (1.2 from 17 to 20), additional tariffs 0.08 + 0.12 + 0.04,
and VAT of 25 %. So with spot 1.0 at hour 3 (grid 0.4, additional 0.24):
  a complete buy price: (1.0 + 0.4 + 0.24) * 1.25 = 2.05
  a complete sell price: 2.05 - 0.8 (grid 0.5 + additional 0.3) - 0.03 fee - 0.25 (net 0.1 + system 0.15) = 0.97
A forecast price adds 1/30 per day ahead, a published price nothing (PRICE_ADDER_DAY_BETWEEN_DIVIDER) at price scale 1.0."""
from __future__ import annotations

import datetime
import logging

import pytest

from custom_components.battmind.const import build_config, default_options
from custom_components.battmind.prices import create_price_provider
from custom_components.battmind.prices.energidataservice import TARIFF_MEMORY_MAX_DAYS, EnergiDataServicePriceProvider
from tests.test_prices import NOW, TODAY, TOMORROW

BUY = "sensor.eds_buy"
SELL = "sensor.eds_sell"
FEE = 0.03
ADDER = 1 / 30
LOG = "custom_components.battmind.prices.energidataservice"
EMPTY = {"additional_tariffs": {}, "tariffs": {}}
ADDITIONAL_RAW = {"transmissions_nettarif": 0.08, "systemtarif": 0.12, "elafgift": 0.04}
MEMORY = {"transmissions_nettarif": 0.1, "systemtarif": 0.15, "elafgift": 0.05}


def grid(hour: int) -> float:
    return 1.2 if 17 <= hour <= 20 else 0.4


def attribute(*, hourly: bool = True, additional: bool = True, decimals: int = 3) -> dict:
    """The tariffs attribute as the sensor shows it: with VAT, rounded to the decimals the user chose."""
    return {
        "additional_tariffs": {key: round(value * 1.25, decimals) for key, value in ADDITIONAL_RAW.items()} if additional else {},
        "tariffs": {str(hour): round(grid(hour) * 1.25, decimals) for hour in range(24)} if hourly else {},
    }


def rows(day: datetime.date, spot: float, *, hourly: bool = True, additional: bool = True, step: int = 60, decimals: int = 3) -> list[dict]:
    """The prices as the sensor gives them: (spot + the parts it holds) * 1.25, rounded to the decimals the user chose."""
    out = []
    for minute in range(0, 24 * 60, step):
        stamp = datetime.datetime.combine(day, datetime.time(minute // 60, minute % 60))
        part = (grid(stamp.hour) if hourly else 0.0) + (sum(ADDITIONAL_RAW.values()) if additional else 0.0)
        out.append({"hour": stamp.isoformat() + "+01:00", "price": round((spot + part) * 1.25, decimals)})
    return out


def sensor(raw_today: list, tariffs: dict | None = None, *, raw_tomorrow: list | None = None, forecast: list | None = None) -> dict:
    state = {"raw_today": raw_today, "raw_tomorrow": raw_tomorrow or [], "tomorrow_valid": raw_tomorrow is not None, "unit_of_measurement": "DKK/kWh"}
    if forecast is not None:
        state["forecast"] = forecast
    if tariffs is not None:
        state["tariffs"] = tariffs
    return state


def provider(*, sell: bool = True):
    config = build_config({
        **default_options(),
        "energidataservice_buy_entity_id": BUY,
        "energidataservice_sell_entity_id": SELL if sell else "",
        "sell_fee": FEE,
    })
    return create_price_provider(config)


def update(combined, buy: dict, sell: dict | None = None, now: datetime.datetime = NOW, unavailable=()) -> None:
    """The sell sensor is the buy sensor's state unless one is given (one shared sensor)."""
    states = {BUY: buy, SELL: buy if sell is None else sell}
    combined.update_prices({"attributes": dict(states), "values": {}, "unavailable": list(unavailable)}, now)


def eds(combined) -> EnergiDataServicePriceProvider:
    return next(p for p in combined.providers if isinstance(p, EnergiDataServicePriceProvider))


def at(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def complete(combined, *, spot: float = 1.0, now: datetime.datetime = NOW, raw_tomorrow=None, forecast=None, decimals: int = 3, step: int = 60) -> None:
    update(combined, sensor(rows(TODAY, spot, decimals=decimals, step=step), attribute(decimals=decimals), raw_tomorrow=raw_tomorrow, forecast=forecast), None, now)


def lost(combined, *, spot: float = 1.0, now: datetime.datetime = NOW, raw_tomorrow=None, decimals: int = 3) -> None:
    """A read without tariffs: an empty attribute and today's prices without the tariffs (tomorrow's rows are given as they are)."""
    update(combined, sensor(rows(TODAY, spot, hourly=False, additional=False, decimals=decimals), EMPTY, raw_tomorrow=raw_tomorrow), None, now)


# the judgement of a read ------------------------------------------------------------------------------- #

def test_a_complete_read_gives_the_buy_and_the_sell_price_with_their_tariffs() -> None:
    combined = provider()
    complete(combined)
    assert combined.get_buy_real_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)
    assert combined.get_sell_real_prices()[at(TODAY, 3)] == pytest.approx(0.97, abs=0.011)


def test_a_read_without_tariffs_with_nothing_kept_or_remembered_leaves_its_hours_out() -> None:
    combined = provider()
    lost(combined)
    assert combined.get_buy_prices() == {}
    assert combined.get_sell_prices() == {}


def test_a_read_with_hourly_tariffs_and_no_additional_ones_that_cannot_be_judged_keeps_the_kept_hours() -> None:
    """The grid tariffs are there but the additional ones are missing, and a new spot price makes the gap neither the tariffs nor none:
    undecidable, so the kept hours keep their price and the hours without a kept price get none."""
    combined = provider()
    complete(combined, spot=1.0)
    update(combined, sensor(rows(TODAY, 2.0, additional=False), attribute(additional=False)))
    assert eds(combined)._statuses["buy"] == "unknown"
    prices = combined.get_buy_prices()
    assert len(prices) == 24
    assert prices[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)


def test_hourly_tariffs_empty_mean_no_tariffs_in_the_price_so_the_remembered_tariffs_complete_the_hours_not_kept() -> None:
    """The additional tariffs arrive first (a retry): with no grid tariff of any hour the sensor adds none, so tomorrow's raw price
    gets the remembered grid and additional tariffs (0.5 + 0.3); today's kept hour keeps its good price."""
    combined = provider()
    complete(combined)
    update(combined, sensor(rows(TODAY, 1.0, hourly=False, additional=False), attribute(hourly=False),
                            raw_tomorrow=rows(TOMORROW, 2.0, hourly=False, additional=False)))
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.5 + 0.8, abs=0.011)
    assert combined.price_source(at(TODAY, 3)) == "energidataservice:real"
    assert combined.price_source(at(TOMORROW, 3)) == "energidataservice:corrected"


def test_hourly_tariffs_empty_with_a_new_spot_price_still_complete_tomorrow_rather_than_judging_the_read() -> None:
    """No grid tariff: the read is not judged on the gap (it would be undecidable at a new spot price); tomorrow is completed."""
    combined = provider()
    complete(combined, spot=1.0)
    update(combined, sensor(rows(TODAY, 2.0, hourly=False, additional=False), attribute(hourly=False),
                            raw_tomorrow=rows(TOMORROW, 2.0, hourly=False, additional=False)))
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.5 + 0.8, abs=0.011)


def test_hourly_tariffs_empty_after_a_restart_use_the_stored_kept_prices_and_tariffs() -> None:
    combined = provider()
    complete(combined, raw_tomorrow=rows(TOMORROW, 1.0))
    restarted = provider()
    restarted.load_tariff_memory(combined.tariff_memory_for_store())
    restarted.load_kept_prices(combined.kept_prices_for_store())
    lost(restarted, spot=2.0)  # no tariffs in the prices: today's hour keeps its good price (2.05), not the 3.3 of the raw price
    assert restarted.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)


def test_hourly_tariffs_empty_for_over_24_hours_keep_completing_from_the_remembered_tariffs(caplog) -> None:
    caplog.set_level(logging.INFO, logger=LOG)
    combined = provider()
    complete(combined, raw_tomorrow=rows(TOMORROW, 1.0))
    later = NOW + datetime.timedelta(hours=25)
    day_after = TOMORROW + datetime.timedelta(days=1)
    update(combined, sensor(rows(TOMORROW, 1.0, hourly=False, additional=False), EMPTY,
                            raw_tomorrow=rows(day_after, 2.0, hourly=False, additional=False)), None, later)
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.05, abs=0.011)  # kept
    assert combined.get_buy_prices()[at(day_after, 3)] == pytest.approx(2.5 + 0.8, abs=0.011)
    assert not [r for r in caplog.records if "over 24 hours" in r.getMessage()]  # the lost tariffs are not a judged drop


def test_a_forecast_of_a_good_read_is_not_kept_as_the_price_of_its_hour() -> None:
    """Tomorrow is only in the forecast of the good read; the lost read has tomorrow as real prices at another spot price."""
    combined = provider()
    complete(combined, forecast=rows(TOMORROW, 1.0))
    lost(combined, spot=1.0, raw_tomorrow=rows(TOMORROW, 2.0, hourly=False, additional=False))
    # tomorrow: 2.5 without tariffs, the grid tariff (0.5) and the additional tariffs (0.3) of the memory
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.5 + 0.8, abs=0.011)
    assert combined.price_source(at(TOMORROW, 3)) == "energidataservice:corrected"


def test_a_forecast_of_a_good_read_is_not_kept_with_a_separate_sell_sensor() -> None:
    combined = provider()
    complete(combined, forecast=rows(TOMORROW, 1.0))
    empty_tomorrow = rows(TOMORROW, 2.0, hourly=False, additional=False)
    update(combined, sensor(rows(TODAY, 1.0, hourly=False, additional=False), EMPTY, raw_tomorrow=empty_tomorrow),
           sensor(rows(TODAY, 1.0, hourly=False, additional=False), EMPTY, raw_tomorrow=empty_tomorrow))
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.5 + 0.8, abs=0.011)
    # the sell price of tomorrow: the raw price less the fee and the net and system tariff of the memory (2.5 - 0.03 - 0.25)
    assert combined.get_sell_prices()[at(TOMORROW, 3)] == pytest.approx(2.22, abs=0.011)


def test_an_attribute_with_hourly_tariffs_and_prices_without_the_additional_ones_gets_them_from_the_memory() -> None:
    """Additional tariffs lost: today's hours say so, tomorrow's raw price gets the additional tariffs (0.3)."""
    combined = provider()
    complete(combined)
    update(combined, sensor(rows(TODAY, 1.0, additional=False), attribute(additional=False),
                            raw_tomorrow=rows(TOMORROW, 2.0, additional=False)))
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(3.0 + 0.3, abs=0.011)


def test_an_attribute_with_additional_tariffs_and_no_grid_tariff_means_no_tariffs_in_the_prices() -> None:
    """No grid tariff of any hour: the sensor adds no tariffs at all, so tomorrow's raw price (2.5) gets the remembered grid and
    additional tariffs (0.8), labelled corrected."""
    combined = provider()
    complete(combined)
    update(combined, sensor(rows(TODAY, 1.0, hourly=False, additional=False), attribute(hourly=False),
                            raw_tomorrow=rows(TOMORROW, 2.0, hourly=False, additional=False)))
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.5 + 0.8, abs=0.011)
    assert combined.price_source(at(TOMORROW, 3)) == "energidataservice:corrected"
    assert at(TOMORROW, 3) not in combined.get_buy_real_prices()


def test_a_complete_attribute_with_prices_already_holding_the_tariffs_is_not_added_twice() -> None:
    """The additional tariffs have not arrived yet (the attribute has 24 grid tariffs and nothing else): the prices hold them,
    so they are not counted again; the same when the attribute is empty at the next retry."""
    combined = provider()
    complete(combined)
    update(combined, sensor(rows(TODAY, 1.0), attribute(additional=False)))
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)
    update(combined, sensor(rows(TODAY, 1.0), EMPTY))
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)


def test_at_two_decimals_a_read_one_unit_of_the_last_decimal_off_is_still_judged_as_the_tariffs_missing() -> None:
    """The tolerance follows the decimals the sensor shows: with 2 decimals, a price one unit (0.01) off the kept gap still counts."""
    combined = provider()
    complete(combined, spot=1.03, decimals=2)
    read = rows(TODAY, 1.03, hourly=False, additional=False, decimals=2)
    noisy = [{**row, "price": round(row["price"] - (0.01 if index % 2 == 0 else 0.0), 2)} for index, row in enumerate(read)]
    update(combined, sensor(noisy, attribute(additional=False, decimals=2)))  # grid tariffs present: the gap is judged
    assert eds(combined)._statuses["buy"] == ("missing", "both")
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.09, abs=0.011)


def _flat_day(day: datetime.date, price: float) -> list[dict]:
    return [{"hour": at(day, hour).isoformat() + "+01:00", "price": price} for hour in range(24)]


@pytest.mark.parametrize("drop", [0.17, 0.06])
def test_at_two_decimals_a_grid_only_drop_of_this_size_is_found_every_hour_fitting(drop: float) -> None:
    """The smallest drop that counts is about 2 times the tolerance (0.05 at 2 decimals): 0.17 and 0.06 are both found."""
    combined = provider()
    grid_only = {"additional_tariffs": {"transmissions_nettarif": 0.1, "systemtarif": 0.15, "elafgift": 0.05},
                 "tariffs": {str(hour): round(drop, 2) for hour in range(24)}}
    update(combined, sensor(_flat_day(TODAY, round(1.0 + drop + 0.3, 2)), grid_only))  # complete: the price holds the grid tariff
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(1.0 + drop + 0.3, abs=0.011)
    update(combined, sensor(_flat_day(TODAY, round(1.0 + 0.3, 2)), grid_only))  # the grid tariff lacking in every hour
    assert eds(combined)._statuses["buy"] == ("missing", "hourly")
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(1.0 + drop + 0.3, abs=0.011)  # the kept hours keep their price


# With VAT the tariffs are 0.134 + 0.054 + 0.094 + 0.014 = 0.296, shown with 2 decimals as 0.13 + 0.05 + 0.09 + 0.01 = 0.28: the gap to a
# price without them is 0.29 or 0.30, so up to two whole units of the last decimal away from the tariffs shown.
ROUNDED_DOWN = {"additional_tariffs": {"transmissions_nettarif": 0.05, "systemtarif": 0.09, "elafgift": 0.01}, "tariffs": {str(hour): 0.13 for hour in range(24)}}


def _rounded_day(day: datetime.date, tariffs: float) -> list[dict]:
    return [{"hour": at(day, hour).isoformat() + "+01:00", "price": round(1.2537 + 0.0131 * hour + tariffs, 2)} for hour in range(24)]


@pytest.mark.parametrize("restart", [False, True])
def test_a_fetch_that_is_running_and_then_fails_keeps_the_good_prices_at_two_decimals(restart: bool) -> None:
    """The fetch is running: the attribute is still complete, the prices have no tariffs. Then it fails: the attribute is empty. The
    prices without tariffs must never become the good ones, also when BattMind restarts during the fetch."""
    combined = provider()
    update(combined, sensor(_rounded_day(TODAY, 0.296), ROUNDED_DOWN))
    good = combined.get_buy_prices()
    assert good[at(TODAY, 3)] == pytest.approx(1.59, abs=0.011)  # 1.2537 + 3 * 0.0131 + 0.296
    if restart:
        stored = combined.tariff_memory_for_store(), combined.kept_prices_for_store()
        combined = provider()
        combined.load_tariff_memory(stored[0])
        combined.load_kept_prices(stored[1])
    without = dict(raw_tomorrow=_rounded_day(TOMORROW, 0.0))
    update(combined, sensor(_rounded_day(TODAY, 0.0), ROUNDED_DOWN, **without))
    assert eds(combined)._statuses["buy"] == ("missing", "both")
    assert {hour: price for hour, price in combined.get_buy_prices().items() if hour.date() == TODAY} == good
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(1.57, abs=0.011)  # 1.29 + the 0.28 shown
    update(combined, sensor(_rounded_day(TODAY, 0.0), EMPTY, **without))
    assert {hour: price for hour, price in combined.get_buy_prices().items() if hour.date() == TODAY} == good
    assert combined.price_source(at(TOMORROW, 3)) == "energidataservice:corrected"


def test_a_forecast_day_of_a_read_without_tariffs_gets_the_tariffs_and_the_adder_of_a_forecast() -> None:
    combined = provider()
    complete(combined)
    update(combined, sensor(rows(TODAY, 1.0, hourly=False, additional=False), EMPTY, forecast=rows(TOMORROW, 2.0, hourly=False, additional=False)))
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.5 + 0.8 + ADDER, abs=0.006)
    assert combined.price_source(at(TOMORROW, 3)) == "energidataservice:forecast"


# the memory, the kept prices and a restart ------------------------------------------------------------- #

def test_the_kept_prices_and_the_tariffs_survive_a_restart_and_are_loaded_before_the_read() -> None:
    combined = provider()
    complete(combined)
    restarted = provider()
    restarted.load_tariff_memory(combined.tariff_memory_for_store())
    restarted.load_kept_prices(combined.kept_prices_for_store())
    lost(restarted, spot=2.0)  # the kept hour keeps its good price 2.05, which the remembered tariffs (3.3) would not give
    assert restarted.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)


def test_a_damaged_or_foreign_kept_price_entry_is_ignored() -> None:
    combined = provider()
    combined.load_kept_prices({"buy": {"entity": BUY, "made": {"not a time": "x"}, "raw": {}}, "sell": {"entity": "sensor.other", "made": {}, "raw": {}}})
    lost(combined)
    assert combined.get_buy_prices() == {}
    offset = {at(TODAY, 3).isoformat() + "+01:00": 9.0}
    combined.load_kept_prices({"buy": {"entity": BUY, "made": offset, "raw": offset}})
    lost(combined)  # an hour with an offset is not one BattMind stores: ignored, and the read goes on
    assert combined.get_buy_prices() == {}


def test_a_damaged_tariffs_memory_is_ignored() -> None:
    combined = provider()
    complete(combined)
    combined.load_tariff_memory({"date": TODAY.isoformat(), "hourly": [0.5] * 23, "additional": MEMORY})
    update(combined, sensor(rows(TODAY, 1.0, hourly=False, additional=False), EMPTY, raw_tomorrow=rows(TOMORROW, 2.0, hourly=False, additional=False)))
    assert at(TOMORROW, 3) not in combined.get_buy_prices()  # no fresh memory after the damaged entry: tomorrow cannot be completed


def test_a_memory_within_31_days_completes_tomorrow_and_one_older_does_not() -> None:
    """The memory is one day: its date decides. The kept hours of today make the read decidable."""
    within = TODAY - datetime.timedelta(days=TARIFF_MEMORY_MAX_DAYS - 1)
    beyond = TODAY - datetime.timedelta(days=TARIFF_MEMORY_MAX_DAYS + 1)
    read = dict(raw_tomorrow=rows(TOMORROW, 2.0, hourly=False, additional=False))
    combined = provider()
    complete(combined)
    combined.load_tariff_memory({"date": within.isoformat(), "hourly": [0.5] * 24, "additional": MEMORY})
    lost(combined, **read)
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.5 + 0.5 + 0.3, abs=0.011)
    old = provider()
    complete(old)
    old.load_tariff_memory({"date": beyond.isoformat(), "hourly": [0.5] * 24, "additional": MEMORY})
    lost(old, **read)
    assert at(TOMORROW, 3) not in old.get_buy_prices()


def test_the_memory_is_one_day_and_follows_the_newest_complete_read() -> None:
    combined = provider()
    complete(combined)
    assert combined.tariff_memory_for_store()["date"] == TODAY.isoformat()
    complete(combined, now=NOW + datetime.timedelta(days=1))
    stored = combined.tariff_memory_for_store()
    assert stored["date"] == TOMORROW.isoformat()
    assert sorted(stored) == ["additional", "date", "hourly"]


# 15-minute prices, a day change, the limit of a drop, the logs ----------------------------------------- #

def test_fifteen_minute_prices_are_judged_and_completed_per_quarter() -> None:
    combined = provider()
    complete(combined, step=15)
    assert combined.get_buy_real_prices()[at(TODAY, 3, 15)] == pytest.approx(2.05, abs=0.011)
    update(combined, sensor(rows(TODAY, 1.0, hourly=False, additional=False, step=15), EMPTY,
                            raw_tomorrow=rows(TOMORROW, 2.0, hourly=False, additional=False, step=15)))
    assert combined.get_buy_prices()[at(TODAY, 3, 15)] == pytest.approx(2.05, abs=0.011)
    assert combined.get_buy_prices()[at(TOMORROW, 3, 15)] == pytest.approx(2.5 + 0.8, abs=0.011)


def test_the_next_day_keeps_the_hours_kept_the_day_before_and_judges_the_read_on_them() -> None:
    combined = provider()
    complete(combined, raw_tomorrow=rows(TOMORROW, 1.0))
    later = at(TOMORROW, 10)
    update(combined, sensor(rows(TOMORROW, 1.0, hourly=False, additional=False), EMPTY), None, later)
    assert combined.get_buy_prices()[at(TOMORROW, 3)] == pytest.approx(2.05, abs=0.011)


def test_a_judged_drop_lasting_more_than_24_hours_is_accepted_with_one_log_line(caplog) -> None:
    caplog.set_level(logging.INFO, logger=LOG)
    combined = provider()
    complete(combined, raw_tomorrow=rows(TOMORROW, 1.0))
    # the attribute is complete while the prices lack the tariffs: a judged drop, from NOW on
    update(combined, sensor(rows(TODAY, 1.0, hourly=False, additional=False), attribute(), raw_tomorrow=rows(TOMORROW, 1.0, hourly=False, additional=False)))
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)  # judged a drop: the kept hour keeps its price
    later = NOW + datetime.timedelta(hours=25)
    day = TOMORROW  # the read of the next day: its prices are judged on the kept ones of that day, with the attribute complete
    lacking = sensor(rows(day, 1.0, hourly=False, additional=False), attribute())
    update(combined, lacking, None, later)
    assert combined.get_buy_real_prices()[at(day, 3)] == pytest.approx(1.25, abs=0.011)  # accepted as the sensor gives it: 1.0 * 1.25
    update(combined, lacking, None, later + datetime.timedelta(hours=1))
    messages = [r.getMessage() for r in caplog.records if r.name == LOG and "over 24 hours" in r.getMessage()]
    assert len(messages) == 1


def test_an_unavailable_sensor_does_not_log_that_the_tariffs_are_complete_again(caplog) -> None:
    caplog.set_level(logging.INFO, logger=LOG)
    combined = provider()
    complete(combined)
    lost(combined, spot=2.0)
    update(combined, {}, {}, unavailable=[BUY, SELL])
    assert not [r for r in caplog.records if "complete tariffs again" in r.getMessage()]
    complete(combined, now=NOW + datetime.timedelta(hours=2))
    assert len([r for r in caplog.records if "complete tariffs again" in r.getMessage()]) == 1


def test_the_start_and_the_end_of_the_fallback_are_each_logged_once(caplog) -> None:
    caplog.set_level(logging.INFO, logger=LOG)
    combined = provider()
    complete(combined)
    lost(combined, spot=2.0)
    lost(combined, spot=2.0)
    complete(combined, now=NOW + datetime.timedelta(hours=1))
    messages = [r.getMessage() for r in caplog.records if r.name == LOG]
    assert len([m for m in messages if "without their complete tariffs" in m]) == 1
    assert len([m for m in messages if "complete tariffs again" in m]) == 1


def test_tariffs_not_in_use_leave_the_prices_as_they_are() -> None:
    combined = provider()
    update(combined, sensor(rows(TODAY, 1.0, hourly=False, additional=False)))
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(1.25, abs=0.011)
    assert combined.get_sell_prices()[at(TODAY, 3)] == pytest.approx(1.25 - FEE, abs=0.011)


# Not covered by these tests: a daylight saving day (23 or 25 hours; prices keep their local hour), and a change of the tariff
# rates on a date (a fetch that fails on that day compares new prices with old rates, see docs/how-it-works.md).
