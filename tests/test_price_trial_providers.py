"""The price change check with the real providers: the trial works on a copy of every provider type (their sample data is taken from
their own test files), a 25-hour day, two sensors of one provider updated at different times, a forecast hour that becomes published
(and back), and the log filter of a trial. The judgement is the trigger's judge() (coordinator/price_trigger.py)."""
from __future__ import annotations

import copy
import datetime
import logging
import threading
import zoneinfo

import pytest

from custom_components.battmind.const import build_config, default_options
from custom_components.battmind.coordinator.events import _NOT_IN_TRIAL, _TRIAL, _trial_maps
from custom_components.battmind.coordinator.price_trigger import PriceChangeTrigger
from custom_components.battmind.prices import create_price_provider
from tests.conftest import price_rows
from tests.test_energypriceforecast import BUY as EPF_BUY
from tests.test_energypriceforecast import _rows as epf_rows
from tests.test_prices import NOW as PRICES_NOW
from tests.test_prices import _stromligning
from tests.test_published_providers import (
    GESPOT,
    MARKET,
    NORD,
    NORD_SELL,
    OCT_TODAY,
    OCT_TOMORROW,
    TOTAL,
    _epex,
    _gespot,
    _nord,
    _octopus,
)
from tests.test_spot_providers import (
    BERLIN,
    CYGNUSB,
    ELPROGNOS,
    WATTCAST,
    WATTCAST_FORECAST,
    _at,
    _cygnusb_rows,
    _iso,
    _utc,
    _wattcast_attributes,
)

COPENHAGEN = zoneinfo.ZoneInfo("Europe/Copenhagen")
LONDON = zoneinfo.ZoneInfo("Europe/London")
UTC = datetime.timezone.utc
TODAY = datetime.date(2026, 10, 30)
TOMORROW = TODAY + datetime.timedelta(days=1)
YESTERDAY = TODAY - datetime.timedelta(days=1)
DAY_3 = TODAY + datetime.timedelta(days=2)
NOW = datetime.datetime.combine(TODAY, datetime.time(10, 30))
EDS = "sensor.eds"


def _judge(stored: tuple, trial: tuple, hour: datetime.datetime) -> str:
    trigger = PriceChangeTrigger(
        schedule_later=lambda _d, _a: (lambda: None), start_task=lambda _c: None, clock=lambda: 0.0,
        usable=lambda: True, check=None, plan=lambda: None, current_hour=lambda: hour,
    )
    return trigger.judge(trial, stored)


def _maps(provider) -> tuple:
    return provider.get_buy_prices(), provider.get_buy_real_prices(), provider.get_sell_prices(), provider.get_sell_real_prices()


def _raised(value):
    """The same data with every number one higher (a changed price in every shape the providers read)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value + 1.0
    if isinstance(value, dict):
        return {key: _raised(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_raised(item) for item in value]
    return value


def _epex_case():
    config = build_config({**default_options(), "sell_fee": 0.03, "epexspot_buy_entity_id": TOTAL, "epexspot_sell_entity_id": MARKET})
    days = (YESTERDAY, TODAY, TOMORROW)
    attributes = {TOTAL: {"unit_of_measurement": "€/kWh", "data": _epex(days, False)}, MARKET: {"unit_of_measurement": "€/kWh", "data": _epex(days, True)}}
    return config, attributes, {}, NOW, COPENHAGEN


def _gespot_case():
    config = build_config({**default_options(), "sell_fee": 0.03, "gespot_buy_entity_id": GESPOT})
    attributes = {GESPOT: {"unit_of_measurement": "SEK/kWh", "today_interval_prices": _gespot((TODAY,)), "tomorrow_interval_prices": _gespot((TOMORROW,)), "tomorrow_valid": True, "data_source": "nordpool"}}
    return config, attributes, {}, NOW, COPENHAGEN


def _octopus_case():
    config = build_config({**default_options(), "octopus_buy_entity_id": OCT_TODAY, "octopus_buy_next_day_entity_id": OCT_TOMORROW})
    attributes = {OCT_TODAY: {"rates": _octopus((TODAY,))}, OCT_TOMORROW: {"rates": _octopus((TOMORROW,))}}
    return config, attributes, {}, datetime.datetime.combine(TODAY, datetime.time(10, 30)), LONDON


def _nordpool_case():
    config = build_config({**default_options(), "sell_fee": 0.03, "nordpool_buy_entity_id": NORD, "nordpool_sell_entity_id": NORD_SELL})
    attributes = {
        NORD: {"unit_of_measurement": "DKK/kWh", "raw_today": _nord((TODAY,), False), "raw_tomorrow": _nord((TOMORROW,), False), "raw_forecast": _nord((DAY_3,), False)},
        NORD_SELL: {"unit_of_measurement": "DKK/kWh", "raw_today": _nord((TODAY,), True), "raw_tomorrow": _nord((TOMORROW,), True)},
    }
    return config, attributes, {}, NOW, COPENHAGEN


def _spotforecast_case():
    config = build_config({**default_options(), "spot_vat": 19.0, "spot_surcharge": 0.2, "spotforecast_buy_entity_id": CYGNUSB})
    return config, {CYGNUSB: {"unit_of_measurement": "EUR/kWh", "prices": _cygnusb_rows()}}, {}, NOW, BERLIN


def _elprognos_case():
    config = build_config({**default_options(), "spot_vat": 25.0, "spot_surcharge": 0.9, "elprognos_buy_entity_id": ELPROGNOS})
    rows = [{"start": _iso(_at(TODAY, hour)), "value": 9.99, "spot": 0.5, "forecast": False} for hour in range(24)]
    rows += [{"start": _iso(_at(TOMORROW, hour)), "value": 9.99, "spot": 0.6, "forecast": True} for hour in range(24)]
    return config, {ELPROGNOS: {"unit_of_measurement": "SEK/kWh", "forecast": rows}}, {}, NOW, BERLIN


def _wattcast_case():
    config = build_config({**default_options(), "spot_vat": 19.0, "spot_surcharge": 0.2, "wattcast_buy_entity_id": WATTCAST, "wattcast_forecast_entity_id": WATTCAST_FORECAST})
    price, forecast = _wattcast_attributes(_utc(_at(DAY_3, 0)))
    return config, {WATTCAST: price, WATTCAST_FORECAST: forecast}, {}, NOW, BERLIN


def _energypriceforecast_case():
    config = build_config({**default_options(), "energypriceforecast_buy_entity_id": EPF_BUY})
    attributes = {EPF_BUY: {"raw_today": epf_rows(TODAY, lambda m: 1.0 + m.hour), "raw_tomorrow": epf_rows(TOMORROW, lambda m: 10.0)}}
    return config, attributes, {}, NOW, COPENHAGEN


def _energidataservice_case():
    config = build_config({**default_options(), "energidataservice_buy_entity_id": EDS})
    day = PRICES_NOW.date()
    attributes = {EDS: {"raw_today": price_rows(day, 1.0), "raw_tomorrow": price_rows(day + datetime.timedelta(days=1), 0.8), "tomorrow_valid": True}}
    return config, attributes, {}, PRICES_NOW, None


def _stromligning_case():
    config, data = _stromligning()
    return config, data["attributes"], data.get("values", {}), PRICES_NOW, None


CASES = {
    "energidataservice": _energidataservice_case,
    "stromligning": _stromligning_case,
    "energypriceforecast": _energypriceforecast_case,
    "spotforecast": _spotforecast_case,
    "elprognos": _elprognos_case,
    "wattcast": _wattcast_case,
    "epexspot": _epex_case,
    "gespot": _gespot_case,
    "octopus": _octopus_case,
    "nordpool": _nordpool_case,
}


@pytest.mark.parametrize("name", list(CASES))
async def test_a_trial_on_changed_prices_leaves_the_live_provider_unchanged_for_every_provider(name: str) -> None:
    config, attributes, values, now, tz = CASES[name]()
    live = create_price_provider(config)
    live.update_prices({"attributes": attributes, "values": values, "unavailable": []}, now, tz)
    before = copy.deepcopy(_maps(live))
    before_attributes = copy.deepcopy(live.snapshot_attributes)
    assert before[1], "the provider gives real prices from its own sample data"

    trial = _trial_maps(live, {"attributes": _raised(attributes), "values": values, "unavailable": []}, now, tz)

    assert trial[1] != before[1]  # the trial changed its own copy
    assert live.snapshot_attributes == before_attributes
    assert _maps(live) == before


def test_a_25_hour_day_is_judged_and_copied_like_any_other_day() -> None:
    config = build_config({**default_options(), "energidataservice_buy_entity_id": EDS})
    day = datetime.date(2026, 10, 25)  # Copenhagen: the clocks go back, so 02:00 comes twice
    now = datetime.datetime.combine(day, datetime.time(12, 0))
    start = datetime.datetime(2026, 10, 24, 22, 0, tzinfo=UTC)
    rows = [{"hour": (start + datetime.timedelta(hours=i)).astimezone(COPENHAGEN).isoformat(), "price": 1.0 + i / 100} for i in range(25)]
    assert len({row["hour"][11:16] for row in rows}) == 24 and len(rows) == 25  # 25 rows, one local hour twice
    attributes = {EDS: {"raw_today": rows, "raw_tomorrow": [], "tomorrow_valid": False}}
    live = create_price_provider(config)
    live.update_prices({"attributes": attributes, "values": {}, "unavailable": []}, now, COPENHAGEN)
    stored = _maps(live)
    assert len(stored[1]) >= 23

    raised = {EDS: {**attributes[EDS], "raw_today": [{**row, "price": row["price"] + 0.5} for row in rows]}}
    trial = _trial_maps(live, {"attributes": raised, "values": {}, "unavailable": []}, now, COPENHAGEN)
    hour = datetime.datetime.combine(day, datetime.time(12, 0))
    assert _judge(stored, trial, hour) == "store"  # the changed hours of the day are stored
    partial = {EDS: {**attributes[EDS], "raw_today": rows[:20]}}  # the last hours of the day are gone
    assert _judge(stored, _trial_maps(live, {"attributes": partial, "values": {}, "unavailable": []}, now, COPENHAGEN), hour) == "worse"


async def test_two_sensors_of_one_provider_updated_at_different_times_are_judged_at_every_step() -> None:
    config, attributes, _values, now, tz = _nordpool_case()
    tomorrow_buy = {NORD: {**attributes[NORD], "raw_tomorrow": attributes[NORD]["raw_tomorrow"]}}
    no_tomorrow_sell = {NORD_SELL: {**attributes[NORD_SELL], "raw_tomorrow": []}}
    first = {**tomorrow_buy, **no_tomorrow_sell}  # the buy sensor has tomorrow, the sell sensor not yet
    live = create_price_provider(config)
    live.update_prices({"attributes": {NORD: {**attributes[NORD], "raw_tomorrow": []}, **no_tomorrow_sell}, "values": {}, "unavailable": [NORD_SELL]}, now, tz)
    outcomes = []
    stored = _maps(live)
    trial = _trial_maps(live, {"attributes": first, "values": {}, "unavailable": [NORD_SELL]}, now, tz)
    outcomes.append(_judge(stored, trial, NOW))
    live.update_prices({"attributes": first, "values": {}, "unavailable": [NORD_SELL]}, now, tz)
    stored = _maps(live)
    trial = _trial_maps(live, {"attributes": attributes, "values": {}, "unavailable": []}, now, tz)  # the sell sensor follows
    outcomes.append(_judge(stored, trial, NOW))
    assert outcomes == ["store", "store"]  # never worse: the sell sensor adds hours
    live.update_prices({"attributes": attributes, "values": {}, "unavailable": []}, now, tz)
    everything = create_price_provider(config)
    everything.update_prices({"attributes": attributes, "values": {}, "unavailable": []}, now, tz)
    assert _maps(live) == _maps(everything)


@pytest.mark.parametrize("kind", ["energidataservice", "stromligning", "spotforecast"])
def test_a_forecast_hour_that_becomes_published_is_a_change_and_back_is_a_loss(kind: str) -> None:
    """Forecast to real: the hour counts as changed and is not lost (the forecast had it in the buy and sell maps, the real maps
    get it). Real to forecast: the real maps lose the hour, which is worse."""
    if kind == "energidataservice":
        config = build_config({**default_options(), "energidataservice_buy_entity_id": EDS})
        day = PRICES_NOW.date()
        tomorrow = day + datetime.timedelta(days=1)
        forecast = {EDS: {"raw_today": price_rows(day, 1.0), "raw_tomorrow": [], "tomorrow_valid": False, "forecast": price_rows(tomorrow, 0.9)}}
        real = {EDS: {"raw_today": price_rows(day, 1.0), "raw_tomorrow": price_rows(tomorrow, 0.8), "tomorrow_valid": True, "forecast": []}}
        now, tz, hour = PRICES_NOW, None, PRICES_NOW.replace(hour=0)
    elif kind == "stromligning":
        config, data = _stromligning()
        attributes = data["attributes"]
        forecast_attributes = copy.deepcopy(attributes)
        forecast_attributes["binary_sensor.sell_tomorrow"]["forecast_data"] = True
        forecast = {"attributes": forecast_attributes, "values": data["values"]}
        real = {"attributes": attributes, "values": data["values"]}
        now, tz, hour = PRICES_NOW, None, PRICES_NOW.replace(hour=0)
    else:
        config, attributes, _values, now, tz = _spotforecast_case()
        rows = _cygnusb_rows()
        as_forecast = [dict(row, source="forecast") if str(row["time"]).startswith(str(TOMORROW)) else row for row in rows]
        forecast = {CYGNUSB: {"unit_of_measurement": "EUR/kWh", "prices": as_forecast}}
        real = attributes
        hour = now.replace(hour=0)

    def provider_maps(data_attributes):
        if kind == "stromligning":
            live = create_price_provider(config)
            live.update_prices({"attributes": data_attributes["attributes"], "values": data_attributes["values"], "unavailable": []}, now, tz)
        else:
            live = create_price_provider(config)
            live.update_prices({"attributes": data_attributes, "values": {}, "unavailable": []}, now, tz)
        return live

    if kind == "spotforecast":
        forecast_state, real_state = forecast, real
        live_forecast = provider_maps(forecast_state)
        live_real = provider_maps(real_state)
    else:
        live_forecast = provider_maps(forecast)
        live_real = provider_maps(real)
    forecast_maps, real_maps = _maps(live_forecast), _maps(live_real)
    tomorrow_forecast = {ts for prices in (forecast_maps[0], forecast_maps[2]) for ts in prices if ts.date() == TOMORROW}
    assert tomorrow_forecast, "the forecast gives tomorrow's hours (buy or sell)"
    assert not {ts for prices in (forecast_maps[1], forecast_maps[3]) for ts in prices if ts.date() == TOMORROW}, "and none is real yet"
    assert {ts for prices in (real_maps[1], real_maps[3]) for ts in prices if ts.date() == TOMORROW}, "the published prices are real"

    # forecast to real: the hours count as a change, and none is lost
    assert _judge(_maps(live_forecast), _maps(live_real), hour) == "store"
    # real to forecast: the real prices lose the hours
    assert _judge(_maps(live_real), _maps(live_forecast), hour) == "worse"


def test_the_trial_drops_its_own_thread_warnings_only_and_the_filter_is_added_once() -> None:
    config = build_config({**default_options(), "energidataservice_buy_entity_id": EDS})
    day = PRICES_NOW.date()
    live = create_price_provider(config)
    snapshot = {"attributes": {EDS: {"raw_today": price_rows(day, 1.0), "raw_tomorrow": []}}, "values": {}, "unavailable": []}
    live.update_prices(snapshot, PRICES_NOW, None)
    logger = logging.getLogger("custom_components.battmind.prices.energidataservice")

    _trial_maps(live, snapshot, PRICES_NOW, None)
    _trial_maps(live, snapshot, PRICES_NOW, None)
    assert logger.filters.count(_NOT_IN_TRIAL) == 1  # added once, however many trials run

    record = logging.LogRecord(logger.name, logging.WARNING, __file__, 1, "a price is not usable", None, None)
    results: dict = {}

    def in_a_trial_on_another_thread() -> None:
        _TRIAL.active = True
        try:
            results["trial thread"] = _NOT_IN_TRIAL.filter(record)
        finally:
            _TRIAL.active = False
        results["other thread, not in a trial"] = _NOT_IN_TRIAL.filter(record)

    worker = threading.Thread(target=in_a_trial_on_another_thread)
    worker.start()
    worker.join()
    assert results == {"trial thread": False, "other thread, not in a trial": True}
    assert _NOT_IN_TRIAL.filter(record) is True  # this thread is not in a trial: its warnings go through
