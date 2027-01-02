"""Shared price helpers and the base provider."""
from __future__ import annotations

import datetime
import logging
import math
from collections.abc import Callable
from typing import Any

from ..const import CURRENCY_PRICE_SCALE, PRICE_ADDER_DAY_BETWEEN_DIVIDER, price_decimals, price_scale
from ..management.value_checks import is_price_per_mwh, is_price_per_wh, is_price_subunit
from ..utils.helpers import days_between, reset_time_to_hour, to_local_datetime

_LOGGER = logging.getLogger(__name__)


TARIFF_STATE_KEYS = (
    "stromligning_sell_electricity_tax",
    "stromligning_sell_nettariff",
    "stromligning_sell_systemtariff",
    "stromligning_sell_surcharge",
)

_ZERO_TARIFFS = {
    "transmissions_nettarif": 0.0,
    "systemtarif": 0.0,
    "elafgift": 0.0,
    "tariffs": 0.0,
    "surcharge": 0.0,
}

# hass.states.get (or anything returning an object with .state and .attributes, or None)
GetState = Callable[[str], Any]


def calculate_sell_price(
    price: float, tariffs: dict[str, float], sell_fee: float, sell_costs: dict[str, float] | None = None, decimals: int = 2
) -> float:
    """Sell price: the tariffs, taxes and surcharge in the price are subtracted (spot price), and
    then what selling a kWh costs: the sell fee plus Energinet's net and system tariff.

    tariffs: the tariffs included in price. sell_costs: the net and system tariff paid when
    selling (default: those in tariffs), for a raw sell price that includes no tariffs.
    decimals: what the sell price is rounded to (price_decimals of the config).
    """
    costs = tariffs if sell_costs is None else sell_costs
    return round(
        price
        - sum(tariffs.values())
        - abs(sell_fee)
        - costs.get("transmissions_nettarif", 0.0)
        - costs.get("systemtarif", 0.0),
        decimals,
    )


def is_number(value) -> bool:
    """A usable price or tariff: a finite number (not None, text, a bool, NaN or infinity)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def price_unit_divisor(unit) -> float:
    """What the numbers of a price sensor are divided by to get the price per kWh: 1000 for a price per MWh, else 1."""
    return 1000.0 if is_price_per_mwh(unit) else 1.0


def _is_subunit_code(currency: str) -> bool:
    """GBp, EUr...: an ISO code of the table with a lower-case last letter (the currency code spelled as its subunit)."""
    return len(currency) > 1 and currency[:-1].isupper() and currency[-1].islower() and currency.upper() in CURRENCY_PRICE_SCALE


WATTCAST_BUY_KEY = "wattcast_buy_entity_id"
WATTCAST_FORECAST_KEY = "wattcast_forecast_entity_id"


def price_unit_error(key: str, unit: Any) -> bool:
    """A price sensor whose unit makes its prices 100 or 1000 times off: a price in a subunit of the currency (ct/kWh,
    p/kWh) on any price key, a price per MWh or per Wh on an Energi Data Service, Spot Forecast, Elprisprognos, EPEX Spot, GE-Spot, Octopus or Nord Pool key (Energy Price Forecast converts its own
    price per MWh, see price_unit_divisor(); a price per Wh is wrong there too)."""
    if key == WATTCAST_BUY_KEY:
        # Wattcast gives ct/kWh (euro) and nothing else: that unit is its own and known, any other is wrong
        return isinstance(unit, str) and bool(unit.strip()) and unit.strip().lower() != "ct/kwh"
    if key.startswith("energypriceforecast_"):
        return is_price_subunit(unit) or is_price_per_wh(unit)  # it converts a price per MWh itself, never one per Wh
    return is_price_subunit(unit) or (key.startswith(("energidataservice_", "spotforecast_", "elprognos_", "epexspot_", "gespot_", "octopus_", "nordpool_")) and (is_price_per_mwh(unit) or is_price_per_wh(unit)))


def sell_adder_sign(config: dict) -> float:
    """+1 or -1: how the forecast adder moves a SELL price so that a sale is worth less.

    A sold kWh is worth the hourly sell price, so a forecast sell price gets the adder subtracted (-1). With a
    fixed solar sell price (production_price != -1) it is worth fixed price minus the hourly price, so the
    hourly price has to be raised (+1) to make the sale worth less.
    """
    return 1.0 if config["solar"]["production_price"] != -1.0 else -1.0


def price_timestamp(value, tz: datetime.tzinfo | None = None):
    """The start of a price row from an entity attribute (ISO string or datetime) as naive local time.

    An aware timestamp, with any offset (UTC from Nord Pool, EPEX, ...), is converted to tz (Home Assistant's
    time zone) before the offset is dropped; a naive one is taken as local time already. Without a tz the offset
    is just dropped. Anything that is no timestamp is returned unchanged (the providers skip such rows).
    """
    return to_local_datetime(value, tz)


def price_at(prices: dict, timestamp: datetime.datetime):
    """(price timestamp, price) of the period containing timestamp (same day), else None."""
    best = None
    for start in prices:
        if start <= timestamp and start.date() == timestamp.date():
            if best is None or start > best:
                best = start
    return None if best is None else (best, prices[best])


def periods_in_hour(prices: dict, timestamp: datetime.datetime) -> int:
    """Number of price periods in the hour of timestamp (4 for 15 min prices). At least 1."""
    hour_start = timestamp.replace(minute=0, second=0, microsecond=0)
    hour_end = hour_start + datetime.timedelta(hours=1)
    return sum(1 for ts in prices if hour_start <= ts < hour_end) or 1


class BasePriceProvider:
    """Prices from one integration."""

    source_name = "base"
    # shown in the what-if result
    display_name = ""
    # config keys of the buy and sell price entities
    buy_key = ""
    sell_key = ""
    # the countries (ISO 3166-1 alpha-2) the provider gives prices in (None: any, it has its own list), and whether it gives a forecast
    countries: frozenset[str] | None = None
    has_forecast = True
    # the countries where the provider has been seen to work with real data: the price page names the others as not confirmed yet.
    # A country is added only by hand, when someone has seen it work; a passed self test alone does not do it
    confirmed_countries: frozenset[str] = frozenset()
    # whether the recorded state of its sensor is a buy price (the analysis and the what-if read it); the wholesale sensors are not
    records_history = True

    def __init__(self, config: dict) -> None:
        prices_config = config["prices"]
        self.entity_ids: dict[str, str] = dict(prices_config["entity_ids"])
        self.sell_fee = abs(prices_config.get("sell_fee", 0.0))
        self.sell_adder_sign = sell_adder_sign(config)
        # the money limits are for kroner: prices in another currency scale them (const/base.py price_scale)
        self.price_scale = price_scale(config)
        self.decimals = price_decimals(config)
        self.attributes: dict[str, dict] = {}
        self.values: dict[str, float] = {}
        self.current_hour = reset_time_to_hour(datetime.datetime.now())
        # Home Assistant's time zone (update): the offset of a price row is converted to it, see price_timestamp()
        self.tz: datetime.tzinfo | None = None
        self._wrong_unit_logged: set[str] = set()
        self.buy_real_prices: dict = {}
        self.buy_forecast_prices: dict = {}
        self.sell_real_prices: dict = {}
        self.sell_forecast_prices: dict = {}
        # real-day hours whose price a read completed with the tariffs it lacked ("<provider>:corrected", not a real price)
        self.buy_corrected_prices: dict = {}
        self.sell_corrected_prices: dict = {}

    def update(self, price_data: dict, now: datetime.datetime, tz: datetime.tzinfo | None = None) -> None:
        """Recalculate all prices. On error the previous prices are kept.

        now: local time without tzinfo; tz: Home Assistant's time zone (None = drop the offset of a price row as it is)."""
        self.tz = tz
        self.attributes = price_data.get("attributes", {})
        self.values = price_data.get("values", {})
        self.current_hour = reset_time_to_hour(now)
        buy_real = self._load_buy_real_prices()
        buy_forecast = self._load_buy_forecast_prices()
        sell_real = {ts: self.calculate_sell_price(ts, p) for ts, p in self._load_sell_real_prices().items()}
        sell_forecast = {ts: self.calculate_sell_price(ts, p) for ts, p in self._load_sell_forecast_prices().items()}
        buy_corrected = self._load_buy_corrected_prices()
        sell_corrected = {ts: self.calculate_sell_price(ts, p) for ts, p in self._load_sell_corrected_prices().items()}
        self.buy_real_prices, self.buy_forecast_prices, self.buy_corrected_prices = buy_real, buy_forecast, buy_corrected
        self.sell_real_prices, self.sell_forecast_prices, self.sell_corrected_prices = sell_real, sell_forecast, sell_corrected

    def _attr(self, entity_id: str) -> dict:
        if not entity_id or entity_id not in self.attributes:
            raise ValueError(f"{entity_id} not loaded")
        return self.attributes[entity_id] or {}

    def _wrong_unit(self, entity_id: str) -> bool:
        """A price sensor whose unit makes its prices 100 or 1000 times too large (price_unit_error) gives no prices at all, so
        the next provider or the stored prices fill in, never a price that is too high. The price page refuses such a sensor;
        this is for one whose unit changed later."""
        unit = self._attr(entity_id).get("unit_of_measurement")
        if not price_unit_error(self.buy_key, unit):
            self._wrong_unit_logged.discard(entity_id)
            return False
        if entity_id not in self._wrong_unit_logged:
            self._wrong_unit_logged.add(entity_id)
            _LOGGER.warning("%s gives its price in %s, not per kWh in the currency: its prices are not used", entity_id, unit)
        return True

    def _has(self, entity_id: str) -> bool:
        return bool(entity_id) and entity_id in self.attributes

    @classmethod
    def dashboard_entities(cls, prices: dict[str, str]) -> dict[str, str]:
        """Template entity id -> configured entity id ("" = not configured) of this provider's row in the status card of the
        dashboard ({} = it has no row). The price chart needs nothing here: it is the same for every provider."""
        return {}

    def _forecast_adder(self, timestamp: datetime.datetime, sell: bool = False) -> float:
        """Forecast prices get a small penalty per day ahead to prefer known prices.

        A forecast buy price is dearer, and a sale at a forecast sell price is worth less (sell_adder_sign)."""
        adder = days_between(self.current_hour, timestamp) / PRICE_ADDER_DAY_BETWEEN_DIVIDER * self.price_scale
        return adder * self.sell_adder_sign if sell else adder

    def calculate_sell_price(self, timestamp: datetime.datetime, price: float) -> float:
        tariff = self.get_tariffs(timestamp)
        return calculate_sell_price(price, tariff, self.sell_fee, self.get_sell_costs(timestamp), self.decimals)

    def buy_price_entity_id(self) -> str:
        return self.entity_ids.get(self.buy_key, "")

    def history_source(self, get_state: GetState) -> dict | None:
        """The recorded price history of this provider (the what-if), None without a buy entity."""
        buy_id = self.buy_price_entity_id()
        if not buy_id:
            return None
        return {
            "name": self.display_name,
            "buy_entity_id": buy_id,
            "sell_entity_id": self.entity_ids.get(self.sell_key) or None,
            "sell_fee": self.sell_fee,
        }

    def sell_history_entity_ids(self) -> dict[str, str]:
        """{"price": the sensor whose recorded state is the raw sell price, tariff: the sensor of a tariff it holds}. {}: no history."""
        entity_id = self.entity_ids.get(self.sell_key) if self.records_history else None
        return {"price": entity_id} if entity_id else {}

    def past_sell_ready(self) -> bool:
        """Whether the last read says what a sell price holds of tariffs: past_sell_price() makes the hours that are over with them. False
        without a sell price, and with one that is no number (a tariff that is not known now)."""
        return bool(self.sell_real_prices) and all(is_number(price) for price in self.sell_real_prices.values())

    def past_sell_price(self, timestamp: datetime.datetime, price: float, now: datetime.datetime, recorded: dict[str, float] | None = None) -> float | None:
        """The sell price of an hour that is over from the recorded raw price, made as the live one. None when it can't be told.

        recorded: the tariffs of the hour itself. Without them the tariffs of now are used, by the time of day as live, but only in
        the month they are from: tariffs and electricity taxes change at the turn of a month, and with the wrong ones the sell price
        can be far too high."""
        plain = calculate_sell_price(price, _ZERO_TARIFFS, self.sell_fee, None, self.decimals)
        if recorded is not None:
            made = calculate_sell_price(price, {**_ZERO_TARIFFS, **recorded}, self.sell_fee, None, self.decimals)
        else:
            try:
                made = self.calculate_sell_price(timestamp, price)
            except Exception:  # noqa: BLE001 - the sensor is not loaded: its tariffs are not known
                return None
            if made != plain and (timestamp.year, timestamp.month) != (now.year, now.month):
                return None
        return made if is_number(made) else None

    def get_tariffs(self, timestamp: datetime.datetime) -> dict:
        """The tariffs included in the sell price."""
        return dict(_ZERO_TARIFFS)

    def get_sell_costs(self, timestamp: datetime.datetime) -> dict | None:
        """Net and system tariff paid when selling, None = those of get_tariffs()."""
        return None

    def _load_buy_real_prices(self) -> dict:
        raise NotImplementedError

    def _load_buy_forecast_prices(self) -> dict:
        return {}

    def _load_sell_real_prices(self) -> dict:
        raise NotImplementedError

    def _load_sell_forecast_prices(self) -> dict:
        return {}

    def _load_buy_corrected_prices(self) -> dict:
        return {}

    def _load_sell_corrected_prices(self) -> dict:
        return {}
