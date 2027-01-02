"""Price providers (Energi Data Service, Strømligning and Energy Price Forecast).

Everything about prices goes through ``CombinedPriceProvider`` (see ``create_price_provider``):
the coordinator asks it which entities to read and gives it a plain snapshot of them on the
event loop::

    {"attributes": {entity_id: {...}}, "values": {entity_id: float}}

and the engine asks it for the ``{naive local datetime: price}`` dicts it calculates from that
in the worker. With several providers the first one (``PRICE_PROVIDER_PRIORITY``: Strømligning,
then Energi Data Service, then Energy Price Forecast) with a price for a timestamp wins; real prices always win over
forecasts.
"""
from .base import BasePriceProvider, periods_in_hour, price_at
from .combined import CombinedPriceProvider
from .currency import detect_price_scale, price_currency_errors, price_sensor_errors
from .energidataservice import EnergiDataServicePriceProvider
from .energypriceforecast import EnergyPriceForecastPriceProvider
from .publishedprices import EpexSpotPriceProvider, GeSpotPriceProvider, NordpoolPriceProvider, OctopusPriceProvider
from .spotprices import ElprognosPriceProvider, SpotForecastPriceProvider, WattcastPriceProvider
from .dashboard import price_chart_provider_name, price_dashboard_entities
from .availability import DEFAULT_COUNTRY, default_providers, provider_errors, provider_sections, providers_for_country, unconfirmed_providers
from .factory import create_price_provider, providers_from_options
from .stromligning import (
    STROMLIGNING_PAGE_PREFIXES,
    STROMLIGNING_UNUSED_PREFIXES,
    STROMLIGNING_PLATFORM,
    STROMLIGNING_UNIQUE_ID_PREFIXES,
    StromligningPriceProvider,
    has_stromligning_sell_prices,
    stromligning_entities_to_watch,
    stromligning_problems,
)

__all__ = [
    "STROMLIGNING_PAGE_PREFIXES",
    "STROMLIGNING_UNUSED_PREFIXES",
    "STROMLIGNING_PLATFORM",
    "STROMLIGNING_UNIQUE_ID_PREFIXES",
    "DEFAULT_COUNTRY",
    "BasePriceProvider",
    "CombinedPriceProvider",
    "EnergiDataServicePriceProvider",
    "ElprognosPriceProvider",
    "EpexSpotPriceProvider",
    "GeSpotPriceProvider",
    "NordpoolPriceProvider",
    "OctopusPriceProvider",
    "EnergyPriceForecastPriceProvider",
    "SpotForecastPriceProvider",
    "WattcastPriceProvider",
    "StromligningPriceProvider",
    "create_price_provider",
    "default_providers",
    "detect_price_scale",
    "has_stromligning_sell_prices",
    "price_currency_errors",
    "price_chart_provider_name",
    "price_dashboard_entities",
    "price_sensor_errors",
    "provider_errors",
    "providers_for_country", "unconfirmed_providers", "provider_sections",
    "providers_from_options",
    "stromligning_entities_to_watch",
    "stromligning_problems",
    "periods_in_hour",
    "price_at",
]
