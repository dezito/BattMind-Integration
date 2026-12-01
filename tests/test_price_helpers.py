"""The price helpers that live in prices/ because they read the price options and the Strømligning platform: flow time, repairs, dashboard."""
from __future__ import annotations

import pytest

from custom_components.battmind.management.dashboard_build import template_text
from custom_components.battmind.prices import (
    has_stromligning_sell_prices,
    price_chart_provider_name,
    price_dashboard_entities,
    providers_from_options,
)
from custom_components.battmind.prices.factory import PROVIDER_CLASSES

BUY = "stromligning_buy_current_price"
PRICE_KEYS = [
    "energidataservice_buy_entity_id",
    "energidataservice_sell_entity_id",
    "energypriceforecast_buy_entity_id",
    "energypriceforecast_sell_entity_id",
    "spotforecast_buy_entity_id",
    "elprognos_buy_entity_id",
    "wattcast_buy_entity_id",
    "wattcast_forecast_entity_id",
    "epexspot_buy_entity_id",
    "epexspot_sell_entity_id",
    "gespot_buy_entity_id",
    "octopus_buy_entity_id",
    "octopus_buy_next_day_entity_id",
    "octopus_sell_entity_id",
    "octopus_sell_next_day_entity_id",
    "nordpool_buy_entity_id",
    "nordpool_sell_entity_id",
    BUY,
    "stromligning_buy_tomorrow_available",
    "stromligning_buy_forecasts",
    "stromligning_sell_current_price", "stromligning_sell_tomorrow_available", "stromligning_sell_forecasts", "stromligning_sell_distribution", "stromligning_sell_electricity_tax", "stromligning_sell_nettariff", "stromligning_sell_systemtariff", "stromligning_sell_surcharge",
]


def test_the_providers_of_the_options_follow_their_buy_sensors() -> None:
    assert providers_from_options({}) == ["energidataservice"]  # nothing chosen yet: the flow starts with Energi Data Service
    assert providers_from_options({BUY: "sensor.sl_current_price_vat"}) == ["stromligning"]
    both = {BUY: "sensor.sl", "energidataservice_buy_entity_id": "sensor.eds"}
    assert providers_from_options(both) == ["energidataservice", "stromligning"]
    assert providers_from_options({"stromligning_sell_current_price": "sensor.sl_sell"}) == ["energidataservice"]  # a sell sensor alone is no provider


def test_the_tariff_page_is_for_a_stromligning_sell_sensor() -> None:
    assert has_stromligning_sell_prices({"stromligning_sell_current_price": "sensor.sl_sell"}) is True
    assert has_stromligning_sell_prices({"stromligning_sell_current_price": ""}) is False
    assert has_stromligning_sell_prices({}) is False


def test_the_dashboard_has_one_price_chart_and_stromligning_is_preferred() -> None:
    prices = dict.fromkeys(PRICE_KEYS, "")
    prices.update({"energidataservice_buy_entity_id": "sensor.eds", "energidataservice_sell_entity_id": "sensor.eds_sell"})
    mapping = price_dashboard_entities(prices)
    assert mapping["sensor.energi_data_service"] == "sensor.eds" and "sensor.energi_data_service_salg" not in mapping
    assert mapping["sensor.stromligning_current_price_vat"] == ""
    assert mapping["sensor.price_chart_provider"] == "sensor.eds" and price_chart_provider_name(prices) == "Energi Data Service"

    prices.update({BUY: "sensor.sl_current_price_vat", **{"stromligning_sell_current_price": "sensor.sl_15min_current_price_ex_vat", "stromligning_sell_nettariff": "sensor.sl_15min_nettariff_ex_vat"}})
    mapping = price_dashboard_entities(prices)
    assert mapping["sensor.stromligning_current_price_vat"] == "sensor.sl_current_price_vat"
    assert not any("nettariff" in entity or "15min" in entity for entity in mapping)  # the chart draws the plan's prices: nothing of the tariffs
    assert mapping["sensor.energi_data_service"] == ""  # its row of the status card is removed
    assert mapping["sensor.price_chart_provider"] == "sensor.sl_current_price_vat" and price_chart_provider_name(prices) == "Strømligning"


def test_the_dashboard_price_chart_with_only_stromligning_or_none() -> None:
    prices = dict.fromkeys(PRICE_KEYS, "")
    assert set(price_dashboard_entities(prices).values()) == {""} and price_chart_provider_name(prices) == ""
    prices[BUY] = "sensor.sl_current_price_vat"
    mapping = price_dashboard_entities(prices)
    assert mapping["sensor.stromligning_current_price_vat"] == "sensor.sl_current_price_vat"
    assert mapping["sensor.energi_data_service"] == ""


@pytest.mark.parametrize(("provider", "row"), [("energidataservice", "sensor.energi_data_service"), ("stromligning", "sensor.stromligning_current_price_vat"), ("energypriceforecast", "sensor.energy_price_forecast"), ("spotforecast", "sensor.spot_forecast"), ("elprognos", "sensor.elpris_prognos"), ("wattcast", "sensor.wattcast"), ("epexspot", "sensor.epex_spot_total_price"), ("gespot", "sensor.gespot_current_price"), ("octopus", None), ("nordpool", "sensor.nordpool")])
def test_a_provider_maps_exactly_its_row_of_the_status_card(provider: str, row: str | None) -> None:
    """The status card of the overview and the provider's dashboard_entities() stay together (Octopus Energy has no row)."""
    mapped = set(PROVIDER_CLASSES[provider].dashboard_entities(dict.fromkeys(PRICE_KEYS, "")))
    assert mapped == ({row} if row else set())
    if row:
        assert f"- entity: {row}\n" in template_text()
