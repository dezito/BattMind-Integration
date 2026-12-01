"""The price entities of the dashboard template: which configured price entity stands in for which template entity.

There is one price chart for every price integration (dashboard/price_chart.yaml). It draws the plan's own prices and
only watches the buy sensor of one provider: the card with the restart button when that sensor is unavailable. The
status card of the overview has a row per integration, which its provider class maps (``dashboard_entities()``).
"""
from __future__ import annotations

from ..const import PRICE_PROVIDER_PRIORITY
from .base import BasePriceProvider
from .factory import PROVIDER_CLASSES

# the template entity of the price chart (dashboard/price_chart.yaml)
CHART_ENTITY = "sensor.price_chart_provider"


def _chart_provider(prices: dict[str, str]) -> type[BasePriceProvider] | None:
    """The configured provider that comes first in priority order (None without one)."""
    return next((PROVIDER_CLASSES[name] for name in PRICE_PROVIDER_PRIORITY if prices[PROVIDER_CLASSES[name].buy_key]), None)


def price_chart_provider_name(prices: dict[str, str]) -> str:
    """The name the price chart shows next to its restart button: the provider whose buy sensor it watches ("" without one)."""
    provider = _chart_provider(prices)
    return provider.display_name if provider else ""


def price_dashboard_entities(prices: dict[str, str]) -> dict[str, str]:
    """Template entity id -> configured price entity id ("" = not configured), for the price chart and the status card."""
    chart = _chart_provider(prices)
    mapping = {CHART_ENTITY: prices[chart.buy_key] if chart else ""}  # "": without a price integration there is no chart
    for name in PRICE_PROVIDER_PRIORITY:
        provider = PROVIDER_CLASSES[name]
        entities = provider.dashboard_entities(prices)
        # the status card shows one price sensor: the row of the chart's provider, the others are removed
        mapping.update(entities if provider is chart else dict.fromkeys(entities, ""))
    return mapping
