"""Prices in another currency: the money limits of the planner follow prices.price_scale (kroner = 1.0)."""
from __future__ import annotations

import datetime
import math

import pytest

from custom_components.battmind.const import (
    MAX_MONEY_AMOUNT, MAX_PRICE_PER_KWH, NUMBER_SETTINGS, build_config, default_options, price_decimals, price_scale, scaled,
)
from custom_components.battmind.flow.schema import SELECTORS
from custom_components.battmind.prices import create_price_provider, detect_price_scale
from custom_components.battmind.prices.base import calculate_sell_price
from custom_components.battmind.prices.currency import price_scale_of_unit

TODAY = datetime.date(2026, 10, 30)
TOMORROW = TODAY + datetime.timedelta(days=1)
NOW = datetime.datetime.combine(TODAY, datetime.time(10, 30))


class _State:
    def __init__(self, state: str, attributes: dict | None = None) -> None:
        self.state = state
        self.attributes = attributes or {}


def _starts(day: datetime.date) -> list[str]:
    return [datetime.datetime.combine(day, datetime.time(hour)).isoformat() + "+01:00" for hour in range(24)]


def _provider(scale: float | None = None):
    options = {**default_options(), "energidataservice_buy_entity_id": "sensor.eds", "sell_fee": 0.0}
    if scale is not None:
        options["price_scale"] = scale
    return create_price_provider(build_config(options))


def _loaded(provider, today_price: float, forecast_price: float = 0.1):
    eds = {
        "raw_today": [{"hour": start, "price": today_price} for start in _starts(TODAY)],
        "forecast": [{"hour": start, "price": forecast_price} for start in _starts(TOMORROW)],
        "tomorrow_valid": False,
    }
    provider.update_prices({"attributes": {"sensor.eds": eds}, "values": {}}, NOW)
    return provider


def test_a_missing_or_invalid_scale_is_kroner() -> None:
    assert price_scale(build_config(default_options())) == 1.0
    assert price_scale({}) == 1.0 and price_scale({"prices": {}}) == 1.0  # an entry made before the option existed
    for invalid in (0, -1.0, math.nan, math.inf, "0.134", None, True):
        assert price_scale({"prices": {"price_scale": invalid}}) == 1.0, invalid
    assert price_scale({"prices": {"price_scale": 0.134}}) == 0.134
    assert price_decimals({}) == 2 and price_decimals({"prices": {"price_scale": 1.4}}) == 2
    assert price_decimals({"prices": {"price_scale": 0.134}}) == 3  # EUR
    assert scaled({}, 0.01) == 0.01 and scaled({"prices": {"price_scale": 0.1}}, 0.01) == pytest.approx(0.001)


@pytest.mark.parametrize(
    ("unit", "scale"),
    [
        ("DKK/kWh", 1.0), ("kr/kWh", 1.0), ("kr./kWh", 1.0), (" dkk / kWh ", 1.0), ("SEK/kWh", 1.4), ("NOK/kWh", 1.5),
        ("EUR/kWh", 0.134), ("€/kWh", 0.134), ("GBP/kWh", 0.115), ("£/kWh", 0.115), ("PLN/kWh", 0.57), ("zł/kWh", 0.57),
        # currencies worth much less than a krone, by their code or their symbol
        ("CZK/kWh", 3.3), ("HUF/kWh", 52.0), ("ISK/kWh", 19.0), ("UAH/MWh", 6.3), ("huf/kWh", 52.0), ("Kč/kWh", 3.3), ("Ft/kWh", 52.0), ("₴/kWh", 6.3), ("JPY/kWh", 22.0), ("KRW/kWh", 200.0), ("₩/kWh", 200.0), ("IDR/kWh", 2300.0), ("Rp/kWh", None), ("VND/MWh", 3600.0), ("₫/kWh", 3600.0), ("TRY/kWh", 6.5), ("₺/kWh", 6.5), ("RSD/kWh", 15.5), ("MKD/kWh", 8.5), ("ALL/kWh", 13.0), ("MDL/kWh", 2.6),
        # not a known currency per kWh: not guessed
        ("EUR/MWh", 0.134), ("ct/kWh", None), ("GBp/kWh", None), ("Gbp/kWh", 0.115), ("p/kWh", None), ("c/kWh", None), ("EURct/kWh", None), ("EUR", None), ("XYZ/kWh", None), ("", None), (None, None), (5, None),
    ],
)
def test_the_scale_of_a_price_unit(unit, scale) -> None:
    assert price_scale_of_unit(unit) == scale


def test_the_scale_is_found_from_the_price_sensors_not_from_home_assistants_currency() -> None:
    states = {
        "sensor.eds": _State("0.5", {"unit_of_measurement": "EUR/kWh"}),
        "sensor.sl": _State("1.0", {"unit_of_measurement": "DKK/kWh"}),
        "sensor.none": _State("1.0", {}),
    }
    assert detect_price_scale({"energidataservice_buy_entity_id": "sensor.eds"}, states.get) == 0.134
    # Strømligning comes first in the priority of the providers
    both = {"energidataservice_buy_entity_id": "sensor.eds", "stromligning_buy_current_price": "sensor.sl"}
    assert detect_price_scale(both, states.get) == 1.0
    # a sensor without a unit, missing or not loaded: the next one, else None
    assert detect_price_scale({**both, "stromligning_buy_current_price": "sensor.none"}, states.get) == 0.134
    assert detect_price_scale({"energidataservice_buy_entity_id": "sensor.none"}, states.get) is None
    assert detect_price_scale({"energidataservice_buy_entity_id": "sensor.missing"}, states.get) is None
    assert detect_price_scale({}, states.get) is None


def test_the_forecast_adder_follows_the_scale() -> None:
    tomorrow = datetime.datetime.combine(TOMORROW, datetime.time(8))
    for scale, expected in ((None, 1 / 30), (1.0, 1 / 30), (0.134, 0.134 / 30)):
        provider = _loaded(_provider(scale), 0.5)
        assert provider.providers[0]._forecast_adder(tomorrow) == expected  # exactly: kroner are unchanged
        assert provider.providers[0]._forecast_adder(tomorrow, sell=True) == -expected


def test_the_adder_taken_off_a_forecast_price_follows_the_scale_too() -> None:
    tomorrow = datetime.datetime.combine(TOMORROW, datetime.time(8))
    provider = _loaded(_provider(0.134), 0.5)
    with_adder = provider.get_buy_forecast_prices()[tomorrow]
    without = provider.get_buy_forecast_prices(adder=False)[tomorrow]
    assert with_adder - without == pytest.approx(0.134 / 30, abs=0.0006)  # (3 decimals)
    assert without == pytest.approx(0.1, abs=0.002)


def test_prices_are_rounded_to_the_decimals_of_the_currency() -> None:
    hour = datetime.datetime.combine(TODAY, datetime.time(10))
    assert _loaded(_provider(), 0.12345).get_buy_prices()[hour] == 0.12  # kroner: as before
    assert _loaded(_provider(1.0), 0.12345).get_buy_prices()[hour] == 0.12
    assert _loaded(_provider(0.134), 0.12345).get_buy_prices()[hour] == 0.123


@pytest.mark.parametrize(("scale", "expected"), [(None, 0.15), (0.134, 0.127)])
def test_prices_from_the_history_get_the_adder_and_decimals_of_the_currency(scale, expected) -> None:
    """The price history gives 0.123456 for the hour; a day ahead it gets 1/30 (kroner) or 0.134/30 (EUR) and the decimals of the currency."""
    from .engine_helpers import DAY, snapshot, started_engine

    now = datetime.datetime.combine(DAY, datetime.time(10, 5))
    engine = started_engine(now, 50.0, options={"price_scale": scale} if scale else None)
    tomorrow_noon = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(12))
    engine.kwh_avg_prices_db["history"] = {12: {tomorrow_noon.weekday(): [0.123456]}}
    result = engine.run_job(snapshot(now, 50.0), engine._database_prices, "history", {}, 3)
    assert result.error is None, result.error
    assert result.value[tomorrow_noon] == expected


def test_a_restored_backup_or_an_import_keeps_its_sell_fee_and_only_a_new_entry_gets_the_suggestion() -> None:
    from types import SimpleNamespace

    from custom_components.battmind.flow.entry import BattMindConfigFlow

    states = {"sensor.eds": _State("0.5", {"unit_of_measurement": "EUR/kWh"})}

    def flow(**attributes) -> BattMindConfigFlow:
        new = BattMindConfigFlow()
        new.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
        new._options = {**default_options(), "energidataservice_buy_entity_id": "sensor.eds"}
        for key, value in attributes.items():
            setattr(new, key, value)
        return new

    new = flow()
    new._apply_price_scale()  # the finish of the flow: the fee has been seen on its page already
    assert new._options["price_scale"] == 0.134 and new._options["sell_fee"] == 0.03
    new = flow()
    new._apply_price_scale(suggest_fee=True)
    assert new._options["sell_fee"] == 0.004 and new._kroner_defaults_scaled is True
    assert new._options["powerwall_wear_cost_per_kwh"] == 0.013  # the wear cost on the same page: 0.1 kroner in euro
    for own in ({"_restore_backup": "backup"}, {"_legacy_prefix": "bm"}):
        kept = flow(**own)
        kept._apply_price_scale(suggest_fee=True)
        assert kept._options["price_scale"] == 0.134 and kept._options["sell_fee"] == 0.03, own  # a stored 0.03 is not the default
        assert kept._options["powerwall_wear_cost_per_kwh"] == 0.1, own  # and its wear cost stays too
        assert not kept._kroner_defaults_scaled


def test_the_sell_price_is_rounded_to_the_decimals_of_the_currency() -> None:
    assert calculate_sell_price(0.12345, {}, 0.0) == 0.12
    assert calculate_sell_price(0.12345, {}, 0.0, None, 3) == 0.123


@pytest.mark.parametrize("code", ["CZK", "HUF", "ISK", "UAH", "JPY", "KRW", "IDR", "VND", "RSD", "MKD", "ALL", "TRY", "MDL"])
def test_currencies_worth_much_less_than_a_krone_scale_the_limits_up(code: str) -> None:
    scale = detect_price_scale({"energidataservice_buy_entity_id": "sensor.eds"}, {"sensor.eds": _State("40", {"unit_of_measurement": f"{code}/kWh"})}.get)
    assert scale is not None and scale > 1.0
    config = {"prices": {"price_scale": scale}}
    assert price_scale(config) == scale  # inside PRICE_SCALE_RANGE: not taken for a damaged value
    assert price_decimals(config) == 2


@pytest.mark.parametrize("code", ["CZK", "HUF", "ISK", "UAH", "JPY", "KRW", "IDR", "VND", "RSD", "MKD", "ALL", "TRY", "MDL"])
def test_what_a_new_entry_scales_fits_the_limits_of_its_fields(code: str) -> None:
    """The suggested fee and wear cost and the two thresholds follow the scale (their kroner default times it): they must be inside the limits."""
    from custom_components.battmind.const.base import CURRENCY_PRICE_SCALE

    scale = CURRENCY_PRICE_SCALE[code]
    for key in ("sell_fee", "powerwall_wear_cost_per_kwh"):
        assert 0 < round(default_options()[key] * scale, 3) <= SELECTORS[key].config["max"], key
    for key in ("cheapest_price_rise_threshold", "cheap_price_period_rise_threshold"):
        assert 0 < round(NUMBER_SETTINGS[key]["default"] * scale, 3) <= NUMBER_SETTINGS[key]["max"], key
    # fixed values: a changed table entry must be noticed here
    assert round(0.5 * CURRENCY_PRICE_SCALE["HUF"], 3) == 26.0 and round(0.03 * CURRENCY_PRICE_SCALE["HUF"], 3) == 1.56


def test_the_amounts_a_user_enters_have_limits_that_are_not_scaled_and_fit_the_largest_currencies() -> None:
    for key in ("refund", "sell_fee", "spot_surcharge", "powerwall_wear_cost_per_kwh", "production_price"):
        assert SELECTORS[key].config["max"] == MAX_PRICE_PER_KWH >= 100_000, key  # IDR and VND: thousands per kWh
    for key in ("cheapest_price_rise_threshold", "cheap_price_period_rise_threshold", "min_profit_per_kwh"):
        assert NUMBER_SETTINGS[key]["max"] == MAX_PRICE_PER_KWH, key
    assert NUMBER_SETTINGS["export_stop_threshold"]["min"] == -MAX_PRICE_PER_KWH
    assert NUMBER_SETTINGS["export_stop_threshold"]["max"] == MAX_PRICE_PER_KWH
    assert NUMBER_SETTINGS["min_total_profit"]["max"] == MAX_MONEY_AMOUNT >= 1_000_000_000


def test_a_scale_of_thousands_is_a_currency_of_the_table_not_a_damaged_value() -> None:
    assert price_scale({"prices": {"price_scale": 3600.0}}) == 3600.0
    for invalid in (0.0, 0.001, 10001.0, 1e9):
        assert price_scale({"prices": {"price_scale": invalid}}) == 1.0, invalid
