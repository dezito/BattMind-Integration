"""Sell prices from the price providers."""
from __future__ import annotations

import datetime
import math
import zoneinfo
from types import SimpleNamespace

import pytest

from custom_components.battmind.const import build_config, default_options
from custom_components.battmind.coordinator.events import CoordinatorEvents
from custom_components.battmind.prices import CombinedPriceProvider, create_price_provider
from custom_components.battmind.prices.base import calculate_sell_price, is_number, price_timestamp
from custom_components.battmind.prices.energidataservice import EnergiDataServicePriceProvider
from custom_components.battmind.prices.stromligning import StromligningPriceProvider

TODAY = datetime.date(2026, 10, 30)
TOMORROW = TODAY + datetime.timedelta(days=1)
# Strømligning tariffs ex VAT (a real export): distribution per period, the rest flat
DISTRIBUTION = {hour: 0.9358 if 17 <= hour <= 20 else 0.3119 for hour in range(24)}
FLAT_TARIFFS = {
    "sensor.sell_tax": 0.008,
    "sensor.sell_nettariff": 0.043,
    "sensor.sell_systemtariff": 0.072,
    "sensor.sell_surcharge": 0.04,
}
SPOT = {TODAY: 2.611, TOMORROW: 2.21}


def _rows(day: datetime.date, price) -> list[dict]:
    return [
        {"start": datetime.datetime.combine(day, datetime.time(hour)).isoformat() + "+01:00", "price": price(hour)}
        for hour in range(24)
    ]


def _sell_with_tariffs(day: datetime.date):
    """Strømligning's sell sensor is the consumer price: spot plus every tariff."""
    return lambda hour: SPOT[day] + DISTRIBUTION[hour] + sum(FLAT_TARIFFS.values())


def _stromligning(tariff_overrides: dict | None = None) -> tuple[dict, dict]:
    """(config, price data) of Strømligning with every tariff sensor; tariff_overrides replaces tariff states."""
    config = build_config({
        **default_options(),
        "stromligning_buy_current_price": "sensor.buy",
        "stromligning_sell_current_price": "sensor.sell",
        "stromligning_sell_tomorrow_available": "binary_sensor.sell_tomorrow",
        "stromligning_sell_distribution": "sensor.sell_distribution",
        "stromligning_sell_electricity_tax": "sensor.sell_tax",
        "stromligning_sell_nettariff": "sensor.sell_nettariff",
        "stromligning_sell_systemtariff": "sensor.sell_systemtariff",
        "stromligning_sell_surcharge": "sensor.sell_surcharge",
        "sell_fee": 0.03,
    })
    data = {
        "attributes": {
            "sensor.buy": {"prices": _rows(TODAY, lambda hour: 4.0)},
            "sensor.sell": {"prices": _rows(TODAY, _sell_with_tariffs(TODAY))},
            "binary_sensor.sell_tomorrow": {"forecast_data": False, "prices": _rows(TOMORROW, _sell_with_tariffs(TOMORROW))},
            # like the real sensor: only today's distribution tariffs
            "sensor.sell_distribution": {"prices": _rows(TODAY, DISTRIBUTION.get)},
            **{entity_id: {} for entity_id in FLAT_TARIFFS},
        },
        "values": {**FLAT_TARIFFS, **(tariff_overrides or {})},
    }
    return config, data


def _provider() -> StromligningPriceProvider:
    config, data = _stromligning()
    provider = StromligningPriceProvider(config)
    provider.update(data, datetime.datetime.combine(TODAY, datetime.time(16, 40)))
    return provider


@pytest.mark.parametrize("day", [TODAY, TOMORROW])
@pytest.mark.parametrize("hour", [3, 17, 20, 21])
def test_stromligning_sell_price_is_spot_minus_the_selling_costs(day: datetime.date, hour: int) -> None:
    """Every tariff in the sell sensor is subtracted, also the distribution tariff of tomorrow,
    and selling costs the sell fee plus Energinet's net and system tariff."""
    provider = _provider()
    timestamp = datetime.datetime.combine(day, datetime.time(hour))
    assert provider.sell_real_prices[timestamp] == pytest.approx(round(SPOT[day] - 0.03 - 0.043 - 0.072, 2))


def test_selling_costs_lower_the_sell_price() -> None:
    tariffs = {"transmissions_nettarif": 0.1, "systemtarif": 0.1, "elafgift": 0.5, "tariffs": 0.2, "surcharge": 0.0}
    # 2.0 - 0.9 tariffs in the price - (0.03 fee + 0.1 net + 0.1 system tariff)
    assert calculate_sell_price(2.0, tariffs, 0.03) == pytest.approx(0.87)
    assert calculate_sell_price(2.0, tariffs, -0.03) == pytest.approx(0.87)
    # a raw price without tariffs: only the selling costs
    raw = {key: 0.0 for key in tariffs}
    assert calculate_sell_price(2.0, raw, 0.03, {"transmissions_nettarif": 0.05, "systemtarif": 0.09}) == pytest.approx(1.83)


def _eds_provider(sell_tariffs: bool) -> EnergiDataServicePriceProvider:
    config = build_config({
        **default_options(),
        "energidataservice_buy_entity_id": "sensor.eds_buy",
        "energidataservice_sell_entity_id": "sensor.eds_sell",
        "sell_fee": 0.03,
    })
    tariffs = {
        "additional_tariffs": {"transmissions_nettarif": 0.054, "systemtarif": 0.09, "elafgift": 0.01},
        "tariffs": {str(hour): 1.17 if 17 <= hour <= 20 else 0.39 for hour in range(24)},
    }
    rows = [{"hour": datetime.datetime.combine(TODAY, datetime.time(hour)).isoformat() + "+01:00", "price": 2.5} for hour in range(24)]
    sell = {"raw_today": rows, "tomorrow_valid": False}
    if sell_tariffs:
        sell["tariffs"] = tariffs
    provider = EnergiDataServicePriceProvider(config)
    provider.update(
        {"attributes": {"sensor.eds_buy": {"raw_today": rows, "tomorrow_valid": False, "tariffs": tariffs}, "sensor.eds_sell": sell}, "values": {}},
        datetime.datetime.combine(TODAY, datetime.time(16, 40)),
    )
    return provider


def test_raw_energi_data_service_sell_price_gets_the_selling_costs_from_the_buy_sensor() -> None:
    """The sell sensor without tariffs is the spot price: only fee, net and system tariff are subtracted."""
    timestamp = datetime.datetime.combine(TODAY, datetime.time(17))
    assert _eds_provider(False).sell_real_prices[timestamp] == pytest.approx(round(2.5 - 0.03 - 0.054 - 0.09, 2))
    # with tariffs in the sell sensor they are subtracted, plus the selling costs
    assert _eds_provider(True).sell_real_prices[timestamp] == pytest.approx(round(2.5 - 1.324 - 0.03 - 0.054 - 0.09, 2))


@pytest.mark.parametrize(("production_price", "sign"), [(-1.0, -1.0), (1.0, 1.0)], ids=["hourly sell price", "fixed solar sell price"])
def test_forecast_adder_makes_a_forecast_buy_dearer_and_a_forecast_sale_worth_less(production_price: float, sign: float) -> None:
    """A forecast price gets 1/30 per day ahead to prefer known prices: buying costs more, selling earns less.

    A sold kWh is worth the sell price, or with a fixed solar sell price fixed - the sell price, so there the
    sell price has to go up."""
    provider = create_price_provider(build_config({
        **default_options(),
        "energidataservice_buy_entity_id": "sensor.eds_buy",
        "energidataservice_sell_entity_id": "sensor.eds_sell",
        "sell_fee": 0.0,
        "production_price": production_price,
    }))
    forecast = [{"hour": datetime.datetime.combine(TOMORROW, datetime.time(hour)).isoformat() + "+01:00", "price": 2.0} for hour in range(24)]
    entity = {"raw_today": [], "tomorrow_valid": False, "forecast": forecast}
    provider.update_prices(
        {"attributes": {"sensor.eds_buy": entity, "sensor.eds_sell": entity}, "values": {}},
        datetime.datetime.combine(TODAY, datetime.time(16, 40)),
    )
    tomorrow = datetime.datetime.combine(TOMORROW, datetime.time(8))
    adder = 1 / 30
    assert provider.get_buy_forecast_prices()[tomorrow] == pytest.approx(2.0 + adder, abs=0.006)
    assert provider.get_sell_forecast_prices()[tomorrow] == pytest.approx(2.0 + sign * adder, abs=0.006)
    sale_value = (lambda price: price) if production_price == -1.0 else (lambda price: production_price - price)
    assert sale_value(provider.get_sell_forecast_prices()[tomorrow]) < sale_value(2.0)
    # without the adder (the recorded forecast) both are the plain forecast
    assert provider.get_buy_forecast_prices(adder=False)[tomorrow] == pytest.approx(2.0, abs=0.006)
    assert provider.get_sell_forecast_prices(adder=False)[tomorrow] == pytest.approx(2.0, abs=0.006)


NOT_FINITE = [float("nan"), float("inf"), float("-inf")]
NOT_FINITE_IDS = ["nan", "inf", "-inf"]
NOW = datetime.datetime.combine(TODAY, datetime.time(16, 40))


def _eds_combined(buy: dict, sell: dict):
    provider = create_price_provider(build_config({
        **default_options(),
        "energidataservice_buy_entity_id": "sensor.eds_buy",
        "energidataservice_sell_entity_id": "sensor.eds_sell",
        "sell_fee": 0.03,
    }))
    provider.update_prices({"attributes": {"sensor.eds_buy": buy, "sensor.eds_sell": sell}, "values": {}}, NOW)
    return provider


def _eds_today(bad_hour: int | None = None, bad=None) -> list[dict]:
    rows = [{"hour": datetime.datetime.combine(TODAY, datetime.time(hour)).isoformat() + "+01:00", "price": 2.5} for hour in range(24)]
    if bad_hour is not None:
        rows[bad_hour]["price"] = bad
    return rows


@pytest.mark.parametrize("bad", NOT_FINITE, ids=NOT_FINITE_IDS)
@pytest.mark.parametrize("broken", ["buy", "sell"])
def test_a_price_that_is_not_a_finite_number_is_dropped(broken: str, bad: float) -> None:
    """NaN or infinity as a price would make every total of the plan NaN: the hour has no price instead."""
    good, wrong = {"raw_today": _eds_today(), "tomorrow_valid": False}, {"raw_today": _eds_today(14, bad), "tomorrow_valid": False}
    provider = _eds_combined(wrong if broken == "buy" else good, wrong if broken == "sell" else good)
    prices = provider.get_buy_prices() if broken == "buy" else provider.get_sell_prices()
    assert datetime.datetime.combine(TODAY, datetime.time(14)) not in prices
    assert len(prices) == 23 and all(math.isfinite(price) for price in prices.values())


@pytest.mark.parametrize("bad", NOT_FINITE, ids=NOT_FINITE_IDS)
def test_tariffs_that_are_not_finite_numbers_drop_the_sell_prices_instead_of_zero_tariffs(bad: float) -> None:
    """Broken tariffs are not "no tariffs": a sell price without them would be too high, so it is dropped."""
    broken = {"additional_tariffs": {"transmissions_nettarif": bad, "systemtarif": 0.09, "elafgift": 0.01}, "tariffs": {str(h): 0.39 for h in range(24)}}
    plain = {"raw_today": _eds_today(), "tomorrow_valid": False}
    # tariffs in the sell sensor
    provider = _eds_combined(plain, {**plain, "tariffs": broken})
    assert provider.get_sell_prices() == {} and len(provider.get_buy_prices()) == 24
    # a raw sell sensor takes the selling costs from the buy sensor's tariffs; the buy sensor's own broken tariffs are not completed
    # (the additional tariffs are not all there), so its prices are left out too
    provider = _eds_combined({**plain, "tariffs": broken}, plain)
    assert provider.get_sell_prices() == {} and provider.get_buy_prices() == {}


@pytest.mark.parametrize("bad", NOT_FINITE, ids=NOT_FINITE_IDS)
def test_stromligning_tariff_that_is_not_a_finite_number_drops_the_sell_prices(bad: float) -> None:
    config, data = _stromligning({"sensor.sell_nettariff": bad})
    provider = CombinedPriceProvider(config, [StromligningPriceProvider(config)])
    provider.update_prices(data, NOW)
    assert provider.get_sell_prices() == {} and provider.get_buy_prices()


def test_a_forecast_day_with_quarter_sell_prices_has_four_sell_periods_per_hour() -> None:
    """Strømligning's sell forecast in 15-minute rows: every quarter sells a quarter of the hour, not a whole hour's energy.
    Today's real hourly sell prices are repeated over the four quarters of the hour (one common interval for the whole plan)."""
    _config, data = _stromligning()
    config = build_config({
        **default_options(),
        "stromligning_buy_current_price": "sensor.buy",
        "stromligning_sell_current_price": "sensor.sell",
        "stromligning_sell_tomorrow_available": "binary_sensor.sell_tomorrow",
        "stromligning_sell_forecasts": "sensor.sell_forecasts",
        "stromligning_sell_distribution": "sensor.sell_distribution",
        "stromligning_sell_electricity_tax": "sensor.sell_tax",
        "stromligning_sell_nettariff": "sensor.sell_nettariff",
        "stromligning_sell_systemtariff": "sensor.sell_systemtariff",
        "stromligning_sell_surcharge": "sensor.sell_surcharge",
    })
    day_3 = TODAY + datetime.timedelta(days=2)
    rows = [
        {"start": (datetime.datetime.combine(day_3, datetime.time(0)) + datetime.timedelta(minutes=15 * i)).isoformat() + "+01:00", "price": 3.0}
        for i in range(96)
    ]
    data["attributes"]["sensor.sell_forecasts"] = {"prices": rows}
    provider = CombinedPriceProvider(config, [StromligningPriceProvider(config)])
    provider.update_prices(data, NOW)
    noon = datetime.datetime.combine(day_3, datetime.time(12))
    assert provider.is_forecast(noon, sell_prices=True)
    assert provider.sell_periods_in_hour(noon) == 4
    # one common interval: today's hourly sell price is repeated over the four quarters, each selling a quarter of the hour's energy
    assert provider.sell_periods_in_hour(datetime.datetime.combine(TODAY, datetime.time(12))) == 4


def test_is_number_accepts_only_finite_numbers() -> None:
    assert is_number(1) and is_number(-0.5) and is_number(0.0)
    assert not any(is_number(value) for value in (None, "1.0", True, float("nan"), float("inf"), float("-inf")))


class _State:
    def __init__(self, state: str, attributes: dict | None = None) -> None:
        self.state = state
        self.attributes = attributes or {}


def _both_providers():
    return create_price_provider(build_config({
        **default_options(),
        "energidataservice_buy_entity_id": "sensor.eds",
        "energidataservice_sell_entity_id": "sensor.eds_sell",
        "stromligning_buy_current_price": "sensor.stromligning",
        "stromligning_sell_nettariff": "sensor.sell_nettariff",
    }))


def test_stromligning_has_priority_over_energi_data_service() -> None:
    provider = _both_providers()
    assert [type(p) for p in provider.providers] == [StromligningPriceProvider, EnergiDataServicePriceProvider]
    assert provider.buy_price_entity_ids() == ["sensor.stromligning", "sensor.eds"]
    # recorded history: per hour Strømligning first, Energi Data Service fills the gaps
    assert provider.combine_history({
        "sensor.eds": {1.0: 3.0, 2.0: 3.0},
        "sensor.stromligning": {1.0: 1.0},
        "sensor.other": {3.0: 9.0},
    }) == {1.0: 1.0, 2.0: 3.0}
    # the what-if history sources in the same order
    states = {"sensor.eds_sell": _State("1.0", {"tariffs": {}})}
    sources = provider.history_sources(states.get)
    assert [source["name"] for source in sources] == ["Strømligning", "Energi Data Service"]
    assert sources[0]["sell_tariff_entity_ids"] == {"transmissions_nettarif": "sensor.sell_nettariff"}
    assert sources[1]["sell_entity_id"] == "sensor.eds_sell" and sources[1]["sell_includes_tariffs"] is False


def test_combined_provider_reads_the_price_entities_and_merges_the_prices() -> None:
    provider = _both_providers()
    eds = {
        "raw_today": [{"hour": row["start"], "price": 3.0} for row in _rows(TODAY, lambda hour: 0.0)],
        "forecast": [{"hour": row["start"], "price": 2.0} for row in _rows(TOMORROW, lambda hour: 0.0)],
    }
    states = {
        # Strømligning only has the first 12 hours
        "sensor.stromligning": _State("2.0", {"prices": _rows(TODAY, lambda hour: 1.0)[:12]}),
        "sensor.eds": _State("3.0", eds),
        "sensor.eds_sell": _State("3.0", eds),
        "sensor.sell_nettariff": _State("0.05"),
    }
    snapshot = provider.snapshot(states.get)
    assert set(snapshot["attributes"]) == {"sensor.stromligning", "sensor.eds", "sensor.eds_sell", "sensor.sell_nettariff"}
    # only the tariff sensors are read as a state
    assert snapshot["values"] == {"sensor.sell_nettariff": 0.05}

    now = datetime.datetime.combine(TODAY, datetime.time(10, 30))
    provider.update_prices(snapshot, now)
    morning, evening = (datetime.datetime.combine(TODAY, datetime.time(hour)) for hour in (8, 20))
    assert provider.get_buy_price(now) == 1.0
    assert provider.get_buy_prices()[morning] == 1.0 and provider.price_source(morning) == "stromligning:real"
    assert provider.get_buy_prices()[evening] == 3.0 and provider.price_source(evening) == "energidataservice:real"
    tomorrow = datetime.datetime.combine(TOMORROW, datetime.time(8))
    assert provider.is_forecast(tomorrow)
    assert provider.get_buy_forecast_prices()[tomorrow] > provider.get_buy_forecast_prices(adder=False)[tomorrow] == pytest.approx(2.0, abs=0.005)
    assert tomorrow not in provider.get_buy_real_prices()
    assert provider.buy_price_entity_id() == "sensor.stromligning, sensor.eds"


# --- time zones: an offset is converted to Home Assistant's time zone, not just dropped ---

COPENHAGEN = zoneinfo.ZoneInfo("Europe/Copenhagen")


def _at(hour: int, minute: int = 0, day: datetime.date = TODAY) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


@pytest.mark.parametrize(
    ("value", "tz", "expected"),
    [
        ("2026-10-30T22:00:00+00:00", COPENHAGEN, _at(23)),  # UTC from Nord Pool / EPEX: 23:00 in CET
        ("2026-10-30T22:00:00Z", COPENHAGEN, _at(23)),
        ("2026-10-30T22:00:00+00:00", None, _at(22)),  # no tz: the offset is dropped as before
        ("2026-10-30T23:00:00+01:00", COPENHAGEN, _at(23)),  # already local: unchanged
        ("2026-10-30T23:00:00+01:00", zoneinfo.ZoneInfo("UTC"), _at(22)),  # another local time zone
        ("2026-10-30T23:00:00", COPENHAGEN, _at(23)),  # no offset: local time already
        (datetime.datetime(2026, 10, 30, 22, tzinfo=datetime.timezone.utc), COPENHAGEN, _at(23)),  # a datetime, not text
        (_at(23), COPENHAGEN, _at(23)),
        ("2026-03-29T00:30:00+00:00", COPENHAGEN, _at(1, 30, datetime.date(2026, 3, 29))),  # before the spring change
        ("2026-03-29T01:00:00+00:00", COPENHAGEN, _at(3, 0, datetime.date(2026, 3, 29))),  # 02:00-03:00 does not exist
    ],
)
def test_price_timestamp_converts_the_offset_to_local_time(value, tz, expected) -> None:
    assert price_timestamp(value, tz) == expected


@pytest.mark.parametrize("value", ["not a time", "", None, 5, [], {}])
def test_price_timestamp_leaves_what_is_no_timestamp(value) -> None:
    assert price_timestamp(value, COPENHAGEN) == value


def test_the_repeated_autumn_hour_shares_one_key() -> None:
    """02:00 CEST and 02:00 CET are the same wall-clock time: one price key (accepted twice a year)."""
    first = price_timestamp("2026-10-25T00:00:00+00:00", COPENHAGEN)
    second = price_timestamp("2026-10-25T01:00:00+00:00", COPENHAGEN)
    assert first == second == _at(2, 0, datetime.date(2026, 10, 25))


def _utc_rows(day: datetime.date, price, key: str) -> list[dict]:
    """Every local hour of the day as a UTC timestamp, like a price integration that reports UTC."""
    return [
        {key: _at(hour, day=day).replace(tzinfo=COPENHAGEN).astimezone(datetime.timezone.utc).isoformat(), "price": price(hour)}
        for hour in range(24)
    ]


def test_stromligning_rows_in_utc_land_on_the_local_hour() -> None:
    provider = StromligningPriceProvider(build_config({**default_options(), "stromligning_buy_current_price": "sensor.buy"}))
    data = {"attributes": {"sensor.buy": {"prices": _utc_rows(TODAY, lambda hour: 1.0 + hour, "start")}}, "values": {}}
    provider.update(data, NOW, COPENHAGEN)
    assert provider.buy_real_prices == {_at(hour): 1.0 + hour for hour in range(24)}
    # without the time zone the UTC hours are taken as local time: one hour early
    provider.update(data, NOW)
    assert provider.buy_real_prices[_at(22)] == 1.0 + 23


def test_energi_data_service_rows_in_utc_land_on_the_local_hour() -> None:
    provider = EnergiDataServicePriceProvider(build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds"}))
    data = {"attributes": {"sensor.eds": {"raw_today": _utc_rows(TODAY, lambda hour: 1.0 + hour, "hour"), "tomorrow_valid": False}}, "values": {}}
    provider.update(data, NOW, COPENHAGEN)
    assert provider.buy_real_prices == {_at(hour): 1.0 + hour for hour in range(24)}


def test_the_time_zone_reaches_every_provider() -> None:
    combined = _both_providers()
    seen = []
    for provider in combined.providers:
        provider.update = lambda data, now, tz=None, provider=provider: seen.append((provider.source_name, tz))
    combined.update_prices({"attributes": {}, "values": {}}, NOW, COPENHAGEN)
    assert seen == [("stromligning", COPENHAGEN), ("energidataservice", COPENHAGEN)]


def test_price_timestamp_survives_the_edge_of_the_calendar() -> None:
    """A conversion that leaves the calendar keeps the wall time of the row instead of stopping the update."""
    assert price_timestamp("9999-12-31T23:59:59+00:00", COPENHAGEN) == datetime.datetime(9999, 12, 31, 23, 59, 59)


def test_stromligning_tariff_rows_in_utc_follow_the_same_conversion() -> None:
    """The sell price takes the distribution tariff of the same hour as the price: both rows are converted."""
    config, _ = _stromligning()
    provider = StromligningPriceProvider(config)
    data = {
        "attributes": {
            "sensor.buy": {"prices": _utc_rows(TODAY, lambda hour: 4.0, "start")},
            "sensor.sell": {"prices": _utc_rows(TODAY, _sell_with_tariffs(TODAY), "start")},
            "sensor.sell_distribution": {"prices": _utc_rows(TODAY, DISTRIBUTION.get, "start")},
            **{entity_id: {} for entity_id in FLAT_TARIFFS},
        },
        "values": dict(FLAT_TARIFFS),
    }
    provider.update(data, NOW, COPENHAGEN)
    for hour in (3, 17, 20, 21):  # 17-20 have the high distribution tariff
        assert provider.sell_real_prices[_at(hour)] == pytest.approx(round(SPOT[TODAY] - 0.03 - 0.043 - 0.072, 2))


def test_the_what_if_has_no_sell_history_for_energi_data_service_without_a_sell_sensor() -> None:
    """The live prices sell at the buy sensor's price less its tariffs, but the tariffs of past hours are not recorded
    (Energi Data Service keeps its tariffs attribute out of the recorder): reading the buy history as the sell history would
    leave out every hour, so the what-if keeps reporting that the sell price history is not available."""
    provider = create_price_provider(build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds"}))
    states = {"sensor.eds": _State("1.0", {"tariffs": {"transmissions_nettarif": 0.1}})}
    (source,) = provider.history_sources(states.get)
    assert source["buy_entity_id"] == "sensor.eds" and source["sell_entity_id"] is None
    chosen = create_price_provider(build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds", "energidataservice_sell_entity_id": "sensor.eds_sell"}))
    assert chosen.history_sources(states.get)[0]["sell_entity_id"] == "sensor.eds_sell"
def _price_state(value):
    """A price entity for price_unit_problems: (state, unit or None), or None when the entity has no state."""
    if value is None:
        return None
    state, unit = value
    return SimpleNamespace(state=state, attributes={} if unit is None else {"unit_of_measurement": unit})


@pytest.mark.parametrize(
    ("buy", "sell", "problems", "judged"),
    [
        (("1.2", "øre/kWh"), ("0.5", "kr/kWh"), [("sensor.eds_buy", "øre/kWh")], True),
        (("1.2", "kr/kWh"), ("0.5", "kr/MWh"), [("sensor.eds_sell", "kr/MWh")], True),
        (("1.2", "kr/kWh"), ("0.5", "kr/kWh"), [], True),
        (("1.2", None), ("0.5", "kr/kWh"), [], True),
        (None, ("0.5", "kr/kWh"), [], False),
        (("unavailable", None), ("0.5", "kr/kWh"), [], False),
        (("unavailable", "ct/kWh"), ("0.5", "kr/kWh"), [("sensor.eds_buy", "ct/kWh")], True),
        (("1.2", "kr/kWh"), None, [], False),
    ],
    ids=[
        "subunit-buy",
        "per-mwh-sell",
        "kr-kwh",
        "no-unit",
        "no-state",
        "unavailable-without-unit",
        "unavailable-with-unit",
        "missing-sell-state",
    ],
)
def test_the_price_units_that_are_wrong_are_reported_and_missing_ones_are_not_judged(buy, sell, problems, judged) -> None:
    states = {"sensor.eds_buy": _price_state(buy), "sensor.eds_sell": _price_state(sell)}
    provider = create_price_provider(build_config({
        **default_options(),
        "energidataservice_buy_entity_id": "sensor.eds_buy",
        "energidataservice_sell_entity_id": "sensor.eds_sell",
    }))
    assert provider.price_unit_problems(states.get) == (problems, judged)


def test_energy_price_forecast_converts_a_price_per_mwh_but_a_price_per_wh_is_wrong_on_it() -> None:
    from custom_components.battmind.prices.base import price_unit_error

    key = "energypriceforecast_buy_entity_id"
    assert price_unit_error(key, "EUR/MWh") is False and price_unit_error(key, "EUR/kWh") is False
    assert price_unit_error(key, "EUR/Wh") is True and price_unit_error(key, "ct/kWh") is True


def test_the_price_unit_repair_judges_each_sensor_by_the_unit_rules_of_its_key() -> None:
    """A price per MWh is wrong on a sensor that is read per kWh, but Energy Price Forecast converts its own and Wattcast gives ct/kWh
    (euro cents): neither is named, whatever the unit rules of the others. A subunit is wrong everywhere else."""
    provider = create_price_provider(build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds_buy", "energidataservice_sell_entity_id": "sensor.eds_sell"}))
    provider.entity_ids = {
        "energypriceforecast_buy_entity_id": "sensor.epf",
        "energidataservice_buy_entity_id": "sensor.eds",
        "nordpool_buy_entity_id": "sensor.nordpool",
        "wattcast_buy_entity_id": "sensor.wattcast",
        "epexspot_buy_entity_id": "sensor.epex",
        "stromligning_buy_current_price": "sensor.sl",  # not a sensor of PRICE_SENSOR_KEYS: judged by its unit alone
        "wattcast_forecast_entity_id": "sensor.wattcast_forecast",  # its provider checks its unit
        "energidataservice_sell_entity_id": "sensor.eds",  # one sensor under two keys: named once
    }
    states = {
        "sensor.epf": _price_state(("25", "EUR/MWh")),  # converted by its provider
        "sensor.eds": _price_state(("2.0", "DKK/MWh")),
        "sensor.nordpool": _price_state(("unavailable", "EUR/MWh")),  # the unit stays while a sensor is down
        "sensor.wattcast": _price_state(("9.0", "ct/kWh")),  # its own unit
        "sensor.epex": _price_state(("9.0", "ct/kWh")),
        "sensor.sl": _price_state(("1.0", "øre/kWh")),
        "sensor.wattcast_forecast": _price_state(("9.0", "ct/kWh")),
    }
    problems, judged = provider.price_unit_problems(states.get)
    assert sorted(problems) == [("sensor.eds", "DKK/MWh"), ("sensor.epex", "ct/kWh"), ("sensor.nordpool", "EUR/MWh"), ("sensor.sl", "øre/kWh")] and judged
    states["sensor.wattcast"] = _price_state(("9.0", "EUR/kWh"))  # anything else is wrong for Wattcast
    assert ("sensor.wattcast", "EUR/kWh") in provider.price_unit_problems(states.get)[0]


# --- a selected tariff sensor that gives no number is an unknown tariff, not 0 (a sell price that is too high) ---


def _stromligning_sell_prices(config: dict, data: dict) -> dict:
    provider = CombinedPriceProvider(config, [StromligningPriceProvider(config)])
    provider.update_prices(data, NOW)
    assert provider.get_buy_prices()  # the buy prices are not tariffs: they stay
    return provider.get_sell_prices()


def test_stromligning_with_every_tariff_gives_sell_prices() -> None:
    config, data = _stromligning()
    assert _stromligning_sell_prices(config, data)


@pytest.mark.parametrize("entity_id", sorted(FLAT_TARIFFS))
def test_a_selected_tariff_sensor_that_gave_no_number_drops_the_sell_prices(entity_id: str) -> None:
    """Unavailable, unknown or text (the snapshot gives NaN) and a sensor that is gone (no value at all) are the same: an unknown
    tariff, never 0."""
    config, data = _stromligning({entity_id: math.nan})
    assert _stromligning_sell_prices(config, data) == {}
    config, data = _stromligning()
    del data["values"][entity_id]
    assert _stromligning_sell_prices(config, data) == {}


@pytest.mark.parametrize("entity_id", sorted(FLAT_TARIFFS))
def test_a_tariff_sensor_that_is_not_selected_is_0_as_the_user_set_it_up(entity_id: str) -> None:
    config, data = _stromligning()
    key = next(key for key, value in config["prices"]["entity_ids"].items() if value == entity_id)
    config["prices"]["entity_ids"][key] = ""
    del data["values"][entity_id]
    assert _stromligning_sell_prices(config, data)


def test_a_distribution_sensor_that_is_not_selected_is_0_as_the_user_set_it_up() -> None:
    config, data = _stromligning()
    config["prices"]["entity_ids"]["stromligning_sell_distribution"] = ""
    del data["attributes"]["sensor.sell_distribution"]
    assert _stromligning_sell_prices(config, data)


@pytest.mark.parametrize(
    "attributes",
    [{}, {"prices": []}, {"prices": [{"start": "not a time", "price": 0.3}, {"start": "2026-10-30T00:00:00+01:00", "price": "x"}]}],
    ids=["no prices attribute", "no rows", "no valid rows"],
)
def test_a_selected_distribution_sensor_without_valid_rows_drops_the_sell_prices(attributes: dict) -> None:
    config, data = _stromligning()
    data["attributes"]["sensor.sell_distribution"] = attributes
    assert _stromligning_sell_prices(config, data) == {}


def test_a_selected_distribution_sensor_that_is_gone_drops_the_sell_prices() -> None:
    config, data = _stromligning()
    del data["attributes"]["sensor.sell_distribution"]
    assert _stromligning_sell_prices(config, data) == {}


def test_hours_before_the_first_distribution_row_of_the_latest_day_have_no_sell_price_the_others_do() -> None:
    """The sensor's rows start at 05:00: 03:00 (today and the day after it) has no tariff, so no sell price, never 0."""
    config, data = _stromligning()
    data["attributes"]["sensor.sell_distribution"] = {"prices": [row for row in _rows(TODAY, DISTRIBUTION.get) if int(row["start"][11:13]) >= 5]}
    prices = _stromligning_sell_prices(config, data)
    assert datetime.datetime.combine(TODAY, datetime.time(3)) not in prices
    assert datetime.datetime.combine(TOMORROW, datetime.time(3)) not in prices
    assert datetime.datetime.combine(TODAY, datetime.time(17)) in prices
    assert datetime.datetime.combine(TOMORROW, datetime.time(17)) in prices


def test_the_snapshot_gives_nan_for_a_selected_tariff_sensor_without_a_number() -> None:
    provider = _both_providers()
    nettariff = "sensor.sell_nettariff"
    for state, expected in (("0.05", 0.05), ("unavailable", None), ("unknown", None), ("abc", None), (None, None)):
        states = {nettariff: _State(state)} if state is not None else {}
        value = provider.snapshot(states.get)["values"][nettariff]
        assert value == pytest.approx(expected) if expected is not None else math.isnan(value), state


def test_a_tariff_is_unknown_while_a_selected_tariff_sensor_gives_no_number() -> None:
    provider = _both_providers()
    nettariff = "sensor.sell_nettariff"
    assert not provider.has_unknown_tariff({nettariff: _State("0.05")}.get)
    for state in ("unavailable", "unknown", "abc"):
        assert provider.has_unknown_tariff({nettariff: _State(state)}.get), state
    assert provider.has_unknown_tariff({}.get)  # the sensor is gone
    assert not create_price_provider(build_config({**default_options(), "stromligning_buy_current_price": "sensor.stromligning"})).has_unknown_tariff({}.get)


def _events_double(provider, started: list, **extra):
    states = {"sensor.sell_nettariff": _State("unknown")}
    return SimpleNamespace(
        price_provider=provider, hass=SimpleNamespace(states=SimpleNamespace(get=states.get)), _price_retries=0, **extra
    )


def test_the_prices_are_read_again_at_the_next_runs_while_a_tariff_is_unknown_but_only_3_times_an_hour() -> None:
    started: list[str] = []
    double = _events_double(_both_providers(), started, _start_price_update=lambda: started.append("read"))
    for _ in range(5):
        CoordinatorEvents._read_prices_again_when_a_tariff_is_unknown(double)
    assert started == ["read"] * 3
    CoordinatorEvents._handle_price_update(double, None)  # the full read at minute 2 starts the count again
    assert double._price_retries == 0
    started.clear()
    CoordinatorEvents._read_prices_again_when_a_tariff_is_unknown(double)
    assert started == ["read"]


def test_the_prices_are_not_read_again_when_every_tariff_has_a_number_or_the_provider_fails() -> None:
    started: list[str] = []
    double = _events_double(_both_providers(), started, _start_price_update=lambda: started.append("read"))
    double.hass.states.get = {"sensor.sell_nettariff": _State("0.05")}.get
    CoordinatorEvents._read_prices_again_when_a_tariff_is_unknown(double)
    double.price_provider = None
    CoordinatorEvents._read_prices_again_when_a_tariff_is_unknown(double)
    double.price_provider = SimpleNamespace(has_unknown_tariff=lambda get_state: 1 / 0)
    CoordinatorEvents._read_prices_again_when_a_tariff_is_unknown(double)
    assert started == [] and double._price_retries == 0
