"""Shared price helpers, the base provider and the combined provider."""
from __future__ import annotations

import datetime
import logging
import math
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from ..const import CURRENCY_PRICE_SCALE, PRICE_ADDER_DAY_BETWEEN_DIVIDER, price_decimals, price_scale
from ..management.value_checks import is_price_per_mwh, is_price_per_wh, is_price_subunit, price_unit_wrong
from ..utils.helpers import days_between, float_or_none, reset_time_to_hour, to_local_datetime
from .verification import check_provider
from .intervals import common_interval_minutes, interval_slots, provider_intervals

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


class CombinedPriceProvider:
    """Every price of the integration, from the configured providers in PRICE_PROVIDER_PRIORITY
    order (Strømligning, then Energi Data Service, then Energy Price Forecast).

    For each timestamp the first provider with a price wins, and real prices always win over
    forecasts. The rest of the integration only asks this class: the coordinator which
    entities to read (snapshot, recorded history, what-if sources), the engine the prices.

    The Home Assistant side methods only read the configuration, so the coordinator can call
    them on the event loop while the worker updates the prices.
    """

    def __init__(self, config: dict, providers: list[BasePriceProvider]) -> None:
        self.providers = providers
        prices_config = config["prices"]
        self.entity_ids: dict[str, str] = dict(prices_config["entity_ids"])
        self.refund = abs(prices_config.get("refund", 0.0))
        self.sell_adder_sign = sell_adder_sign(config)
        self.price_scale = price_scale(config)
        # the self test of the providers (check_providers): the country, the price entities without a usable state, the providers whose last update failed
        self.country = prices_config.get("country") or "DK"
        self.unavailable: set[str] = set()
        self.failed_providers: set[str] = set()
        self.snapshot_attributes: dict[str, dict] = {}
        self.decimals = price_decimals(config)
        self.current_hour = reset_time_to_hour(datetime.datetime.now())
        self.buy_prices: dict = {}
        self.sell_prices: dict = {}
        self.buy_real_prices: dict = {}
        self.sell_real_prices: dict = {}
        self.buy_price_sources: dict = {}
        self.sell_price_sources: dict = {}

    # Home Assistant side ------------------------------------------------- #

    def price_entity_ids(self) -> list[str]:
        """Every configured price entity (each once)."""
        return list(dict.fromkeys(entity_id for entity_id in self.entity_ids.values() if entity_id))

    def price_unit_problems(self, get_state: GetState) -> tuple[list[tuple[str, str]], bool]:
        """The configured price entities in a unit the prices are not read in: (entity id, unit) of each, and whether every entity
        was judged. An entity with no state, or unavailable/unknown without a unit, is not judged.

        A price sensor is judged by the rules of the key it is configured under (price_unit_error: Energy Price Forecast converts its
        own price per MWh, Wattcast gives ct/kWh); any other entity of a price integration (Strømligning's and Octopus Energy's sensors,
        the tariffs) by its unit alone (price_unit_wrong). Wattcast's forecast sensor has a unit of its own that its provider checks."""
        from .currency import PRICE_SENSOR_KEYS  # noqa: PLC0415 (currency.py imports this module)

        def wrong(key: str, unit: Any) -> bool:
            if key in PRICE_SENSOR_KEYS:
                return price_unit_error(key, unit)
            return price_unit_wrong(unit)

        keys_of: dict[str, list[str]] = {}
        for key, entity_id in self.entity_ids.items():
            if entity_id:
                keys_of.setdefault(entity_id, []).append(key)
        problems: list[tuple[str, str]] = []
        judged = True
        for entity_id, keys in keys_of.items():
            if keys == [WATTCAST_FORECAST_KEY]:
                continue  # its provider checks its unit: it neither names a repair nor keeps one open
            state = get_state(entity_id)
            if state is None:
                judged = False
                continue
            unit = state.attributes.get("unit_of_measurement") or None
            if unit is None and state.state in ("unavailable", "unknown"):
                judged = False
                continue
            if any(wrong(key, unit) for key in keys):
                problems.append((entity_id, unit))
        return problems, judged

    def sell_price_judged(self, now: datetime.datetime, floor: float) -> tuple[int, int] | None:
        """(judged hours, near hours) of today's real sell prices against the buy prices (prices/spread.py), for the repair
        sell_price_near_buy. (0, 0) when nothing is judged: a provider that sells nothing, or no sell sensor chosen (the sell
        price is then derived by BattMind). None while the real hours of today are too few: no verdict then."""
        from .spread import near_buy_hours  # noqa: PLC0415 (spread.py has no import of this module)

        if not self.sell_sensor_chosen():
            return 0, 0
        return near_buy_hours(self.buy_real_prices, self.sell_real_prices, self.buy_price_sources, self.sell_price_sources, now, floor)

    def sell_sensor_chosen(self) -> bool:
        """A sell price sensor is chosen, and no provider says that a sale is worth nothing."""
        from .verification import sensor_keys  # noqa: PLC0415 (verification.py imports this module's helpers)

        return not any(getattr(p, "sells_nothing", False) for p in self.providers) and any(
            self.entity_ids.get(sensor_keys(p.source_name, p.buy_key)[1]) for p in self.providers
        )

    def buy_price_entity_ids(self) -> list[str]:
        """The buy price entities of the providers, in priority order."""
        return [entity_id for entity_id in (p.buy_price_entity_id() for p in self.providers if p.records_history) if entity_id]

    def snapshot(self, get_state: GetState) -> dict:
        """The price entities for update_prices(): {"attributes": {...}, "values": {...}, "unavailable": [the entities without a usable state]}."""
        attributes: dict[str, dict] = {}
        values: dict[str, float] = {}
        unavailable: list[str] = []
        tariff_entities = {self.entity_ids.get(key) for key in TARIFF_STATE_KEYS} - {None, ""}
        for entity_id in self.price_entity_ids():
            state = get_state(entity_id)
            if state is None or getattr(state, "state", None) in ("unavailable", "unknown"):
                unavailable.append(entity_id)  # the self test of the providers can't judge it
            if state is None:
                if entity_id in tariff_entities:
                    values[entity_id] = math.nan  # a selected tariff sensor that is gone: the tariff is unknown, not 0
                continue
            attributes[entity_id] = dict(state.attributes)
            if entity_id in tariff_entities:
                value = float_or_none(state.state)
                # unavailable, unknown or text: the tariff is unknown, not 0. NaN (like NaN or infinity from the sensor itself)
                # gives a sell price that is dropped, not a too high one
                values[entity_id] = value if value is not None else math.nan
        return {"attributes": attributes, "values": values, "unavailable": unavailable}

    def has_unknown_tariff(self, get_state: GetState) -> bool:
        """True while a tariff sensor you selected gives no number (snapshot() has NaN for it): the sell prices that need it are dropped."""
        return any(math.isnan(value) for value in self.snapshot(get_state)["values"].values())

    def is_tariff_entity(self, entity_id: str) -> bool:
        """Whether a configured entity is a selected tariff sensor (read from its state, not its attributes)."""
        return bool(entity_id) and entity_id in {self.entity_ids.get(key) for key in TARIFF_STATE_KEYS}

    def usable(self, get_state: GetState) -> bool:
        """Every price entity that gave prices at the last stored read has a state, and no selected tariff is unknown: the prices can
        be read without partial data (the price change trigger checks only then). An entity that gave no prices at the last read
        does not count. A tariff that went missing from Energi Data Service does not block: its prices are then completed or left
        out in the read itself (prices/energidataservice.py), and the check judges the result (a lost hour is not stored)."""
        for entity_id in self.price_entity_ids():
            if entity_id in self.unavailable:
                continue  # it gave no price at the last stored read (a dead backup sensor): it does not block the others
            state = get_state(entity_id)
            if state is None or getattr(state, "state", None) in ("unavailable", "unknown"):
                return False  # a sensor that gave prices at the last read has become worse
        return not self.has_unknown_tariff(get_state)

    def tariff_memory_for_store(self) -> dict | None:
        """The tariffs Energi Data Service last read completely, for the price database (None when there are none)."""
        for provider in self.providers:
            if hasattr(provider, "tariff_memory_for_store"):
                memory = provider.tariff_memory_for_store()
                if memory is not None:
                    return memory
        return None

    def load_tariff_memory(self, data) -> None:
        """Give the providers the tariffs stored in the price database (see tariff_memory_for_store)."""
        for provider in self.providers:
            if hasattr(provider, "load_tariff_memory"):
                provider.load_tariff_memory(data)

    def kept_prices_for_store(self) -> dict:
        """The kept prices of Energi Data Service (today and tomorrow) for the price database."""
        for provider in self.providers:
            if hasattr(provider, "kept_prices_for_store"):
                return provider.kept_prices_for_store()
        return {}

    def load_kept_prices(self, data) -> None:
        for provider in self.providers:
            if hasattr(provider, "load_kept_prices"):
                provider.load_kept_prices(data)

    def price_unit_divisors(self, get_state: GetState) -> dict[str, float | None]:
        """{entity_id: divisor} of the Energy Price Forecast, Energi Data Service, EPEX Spot, GE-Spot and Nord Pool sensors whose recorded history (the statistics
        and states of the sensor itself) is not a price per kWh as it is: 1000.0 for a price per MWh of Energy Price Forecast, and
        None where the history is left out, never read as kWh: an Energy Price Forecast sensor that is not in Home Assistant (its
        unit is not known) and a sensor whose unit makes its prices 100 or 1000 times too large (price_unit_error: ct/kWh, or per
        MWh for Energi Data Service). The unit is the sensor's unit now; the recorder keeps no unit for the states, so a sensor
        that changed its unit has its old history read in the new one."""
        divisors: dict[str, float | None] = {}
        for provider in self.providers:
            source = getattr(provider, "source_name", "")
            if source not in ("energypriceforecast", "energidataservice", "epexspot", "gespot", "nordpool"):
                continue
            for entity_id in (provider.buy_entity_id, provider.sell_entity_id):
                if not entity_id:
                    continue
                state = get_state(entity_id)
                if state is None:
                    if source == "energypriceforecast":
                        divisors[entity_id] = None
                    continue
                unit = getattr(state, "attributes", {}).get("unit_of_measurement")
                if price_unit_error(provider.buy_key, unit):
                    divisors[entity_id] = None
                elif source == "energypriceforecast" and (divisor := price_unit_divisor(unit)) != 1.0:
                    divisors[entity_id] = divisor
        return divisors

    def history_sources(self, get_state: GetState) -> list[dict]:
        """The recorded price history per provider, in priority order (the what-if)."""
        return [source for source in (p.history_source(get_state) for p in self.providers) if source]

    def combine_history(self, history: Mapping[str, Mapping]) -> dict:
        """Recorded buy prices {entity_id: {timestamp: price}} -> {timestamp: price}: per
        timestamp the price of the first provider that has one."""
        combined: dict = {}
        for entity_id in self.buy_price_entity_ids():
            for timestamp, price in (history.get(entity_id) or {}).items():
                combined.setdefault(timestamp, price)
        return combined

    def first_buy_prices_read(self) -> bool:
        """The first provider with recorded buy prices has given its real prices: their interval says how its history is read."""
        first = next((p for p in self.providers if p.records_history and p.buy_price_entity_id()), None)
        return first is not None and bool(first.buy_real_prices) and first.source_name not in self.failed_providers

    def sell_history_ready(self) -> bool:
        """Every provider with recorded sell prices is read now, with its tariffs: they are those of an hour without recorded ones."""
        return not self.sell_history_waits_for()

    def sell_history_waits_for(self) -> list[str]:
        """The names of the providers with recorded sell prices that are not read now, or read without their tariffs."""
        return [p.display_name for p in self.providers if p.sell_history_entity_ids() and not self._past_sell_ready(p)]

    def _past_sell_ready(self, provider: BasePriceProvider) -> bool:
        return provider.past_sell_ready() and provider.source_name not in self.failed_providers

    def sell_history_entity_ids(self) -> list[str]:
        """The sensors combine_sell_history() reads (each once)."""
        return list(dict.fromkeys(entity_id for provider in self.providers for entity_id in provider.sell_history_entity_ids().values()))

    def combine_sell_history(
        self, history: Mapping[str, Mapping[float, float]], bought: Iterable[float], now: datetime.datetime, tz: datetime.tzinfo | None,
    ) -> dict[float, float]:
        """Recorded raw sell prices {entity_id: {hour start: price}} -> {hour start: sell price}, made and put together as the live ones:
        per hour the first provider that has one, and a provider that sells nothing decides for all. bought: the hours with a buy price.

        An hour whose provider is not ready has no price yet: the price of the next provider would be kept for good."""
        combined: dict[float, float] = {}
        held: set[float] = set()
        nothing = next((p for p in self.providers if getattr(p, "sells_nothing", False)), None)

        def local(timestamp: float) -> datetime.datetime:
            return datetime.datetime.fromtimestamp(timestamp, tz).replace(tzinfo=None)

        for provider in self.providers if nothing is None else ():
            entity_ids = provider.sell_history_entity_ids()
            tariffs = {name: history.get(entity_id) or {} for name, entity_id in entity_ids.items() if name != "price"}
            # a sensor that is not read now, or read without its tariffs, looks like one without them: its sell price would be far too high
            read = self._past_sell_ready(provider)
            for timestamp, price in (history.get(entity_ids.get("price", "")) or {}).items():
                if timestamp in combined or timestamp in held:
                    continue
                recorded = {name: values[timestamp] for name, values in tariffs.items() if timestamp in values}
                exact = bool(tariffs) and len(recorded) == len(tariffs)
                made = provider.past_sell_price(local(timestamp), price, now, recorded if exact else None) if exact or read else None
                if made is not None:
                    combined[timestamp] = made
                elif not exact and not read:
                    held.add(timestamp)
        if nothing is not None:
            for timestamp in bought:
                made = nothing.past_sell_price(local(timestamp), 0.0, now)
                if made is not None:
                    combined[timestamp] = made
        return combined

    # prices (worker) ----------------------------------------------------- #

    def check_providers(self, now: datetime.datetime, tz: datetime.tzinfo | None = None) -> dict[str, dict]:
        """The self test of every configured provider on its own prices (prices/verification.py), by provider name. It only reads."""
        from .currency import PRICE_SENSOR_KEYS  # noqa: PLC0415 (currency.py imports this module)

        def unit_error(key: str, unit: Any) -> bool:
            if key == WATTCAST_BUY_KEY and not unit:
                return True  # Wattcast's provider takes ct/kWh and nothing else
            # as price_unit_problems judges it: a price sensor by the rules of its key, any other (Strømligning's) by its unit
            return price_unit_error(key, unit) if key in PRICE_SENSOR_KEYS else price_unit_wrong(unit)

        return {
            provider.source_name: check_provider(
                provider, self.country, now, tz, self.entity_ids, self.snapshot_attributes, self.unavailable,
                provider.source_name in self.failed_providers, unit_error,
            )
            for provider in self.providers
        }

    def update_prices(self, price_data: dict | None, now: datetime.datetime, tz: datetime.tzinfo | None = None) -> None:
        self.current_hour = reset_time_to_hour(now)
        self.snapshot_attributes = (price_data or {}).get("attributes", {})
        self.unavailable = set((price_data or {}).get("unavailable", ()))
        failed: set[str] = set()
        for provider in self.providers:
            try:
                provider.update(price_data or {}, now, tz)
            except Exception as err:  # noqa: BLE001
                failed.add(provider.source_name)
                _LOGGER.warning("Can't update prices from %s: %s", provider.source_name, err)
        self.failed_providers = failed
        self.buy_prices, self.buy_real_prices, self.buy_price_sources = self._combine("buy")
        self.sell_prices, self.sell_real_prices, self.sell_price_sources = self._combine("sell")
        self._apply_sells_nothing()

    def _apply_sells_nothing(self) -> None:
        """A provider that says a sale is worth nothing (Octopus without an export tariff) makes it so in every hour of the buy prices: the sell
        prices of a provider with a forecast, for the days after tomorrow, are not a price this user can get."""
        provider = next((p for p in self.providers if getattr(p, "sells_nothing", False)), None)
        if provider is None or not self.buy_prices:
            return
        self.sell_prices = {timestamp: round(provider.calculate_sell_price(timestamp, 0.0), self.decimals) for timestamp in self.buy_prices}
        self.sell_real_prices = {timestamp: self.sell_prices[timestamp] for timestamp in self.buy_real_prices}
        self.sell_price_sources = {timestamp: f"{provider.source_name}:{'real' if timestamp in self.buy_real_prices else 'forecast'}" for timestamp in self.buy_prices}

    def _combine(self, kind: str) -> tuple[dict, dict, dict]:
        """The prices of every provider on one common interval (the finest all of them fit on).

        A provider's price covers the interval to its next timestamp (an hourly price the whole hour) and is
        repeated over every slot of it. Per slot the first provider with a real price wins, then the first with a
        forecast, so one hour never gets a falsely cheap quarter from an hourly price next to another provider's
        quarters. A price that is no finite number covers its slots without a price, so another provider fills them."""
        prices: dict = {}
        real: dict = {}
        sources: dict = {}
        unusable = 0
        layers = []
        for provider in self.providers:
            entries: dict = {}
            real_starts: set = set()
            corrected_starts: set = set()
            for label in ("forecast", "real", "corrected"):
                for timestamp, price in getattr(provider, f"{kind}_{label}_prices", {}).items():
                    if label == "real" and not is_number(price) and is_number(entries.get(timestamp)):
                        continue  # a real price that is no number leaves the provider's forecast for it, as before
                    entries[timestamp] = price
                    if label == "real":
                        real_starts.add(timestamp)
                    if label == "corrected":
                        corrected_starts.add(timestamp)
            try:
                layers.append((provider, provider_intervals(entries), real_starts, corrected_starts))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Can't read the %s prices of %s: %s %s", kind, provider.source_name, err, type(err))
        grid = common_interval_minutes(end - start for _provider, intervals, _real, _corrected in layers for start, end, _price in intervals)
        for want_real in (True, False):
            for provider, intervals, real_starts, corrected_starts in layers:
                for start, end, price in intervals:
                    if (start in real_starts) != want_real:
                        continue
                    label = "real" if want_real else ("corrected" if start in corrected_starts else "forecast")
                    if not is_number(price):
                        # e.g. NaN from a broken tariff: no price is better than one that makes the plan NaN. The slots are
                        # filled from the price history (or the next provider), never invented
                        unusable += 1
                        continue
                    price = round(price, self.decimals)
                    for slot in interval_slots(start, end, grid):
                        if slot not in prices:
                            prices[slot] = price
                            if want_real:
                                real[slot] = price
                            sources[slot] = f"{provider.source_name}:{label}"
        if unusable:
            _LOGGER.warning("Ignoring %s %s prices that are not a finite number", unusable, kind)
        return dict(sorted(prices.items())), dict(sorted(real.items())), dict(sorted(sources.items()))

    def get_buy_prices(self) -> dict:
        """Real and forecast buy prices {timestamp: price}. Shared - do not modify."""
        return self.buy_prices

    def get_sell_prices(self) -> dict:
        """Real and forecast sell prices {timestamp: price}. Shared - do not modify."""
        return self.sell_prices

    def get_buy_real_prices(self) -> dict:
        return self.buy_real_prices

    def get_sell_real_prices(self) -> dict:
        return self.sell_real_prices

    def get_buy_forecast_prices(self, adder: bool = True) -> dict:
        """The forecast buy prices; adder=False without the penalty per day ahead the providers
        add to prefer known prices."""
        return self._forecast(self.buy_prices, self.buy_price_sources, adder, 1.0)

    def get_sell_forecast_prices(self, adder: bool = True) -> dict:
        """The forecast sell prices; adder=False without the penalty (which makes a sale worth less)."""
        return self._forecast(self.sell_prices, self.sell_price_sources, adder, self.sell_adder_sign)

    def _forecast(self, prices: dict, sources: dict, adder: bool, sign: float) -> dict:
        return {
            timestamp: price if adder else price - sign * days_between(self.current_hour, timestamp) / PRICE_ADDER_DAY_BETWEEN_DIVIDER * self.price_scale
            for timestamp, price in prices.items()
            if str(sources.get(timestamp, "")).endswith(":forecast")
        }

    def get_price_sources(self, sell_prices: bool = False) -> dict:
        """{timestamp: "<provider>:real" or "<provider>:forecast"}. Shared - do not modify."""
        return self.sell_price_sources if sell_prices else self.buy_price_sources

    def price_source(self, timestamp: datetime.datetime, sell_prices: bool = False) -> str:
        """"<provider>:real", "<provider>:forecast" or "" for the price at exactly timestamp."""
        return (self.sell_price_sources if sell_prices else self.buy_price_sources).get(timestamp, "")

    def is_forecast(self, timestamp: datetime.datetime, sell_prices: bool = False) -> bool:
        return self.price_source(timestamp, sell_prices).endswith(":forecast")

    def get_buy_price(self, timestamp: datetime.datetime) -> float | None:
        """The real buy price of the period containing timestamp, None if unknown."""
        result = price_at(self.buy_real_prices, timestamp)
        return None if result is None else result[1]

    def get_sell_price(self, timestamp: datetime.datetime) -> float | None:
        """The (real or forecast) sell price of the period containing timestamp, None if unknown."""
        result = price_at(self.sell_prices, timestamp)
        return None if result is None else result[1]

    def buy_prices_available(self) -> bool:
        return bool(self.buy_prices)

    def buy_price_entity_id(self) -> str:
        # every provider's sensor, also one whose recorded history is not used (records_history): this names the sensors in a message
        return ", ".join(entity_id for entity_id in (p.buy_price_entity_id() for p in self.providers) if entity_id)

    def buy_periods_in_hour(self, timestamp: datetime.datetime) -> int:
        """Number of buy price periods in the hour (4 with 15 min prices), also for forecast days."""
        return periods_in_hour(self.buy_prices, timestamp)

    def buy_period_end(self, timestamp: datetime.datetime) -> datetime.datetime:
        """Where the buy price period at timestamp ends: at the next buy price of its hour, else at the end of the hour.

        A price period the provider left out (a gap) is covered by the one before it here, so the periods of an hour
        never overlap; an hour without prices of its own (filled from the price history) is one period."""
        hour_end = reset_time_to_hour(timestamp) + datetime.timedelta(hours=1)
        later = [price_timestamp for price_timestamp in self.buy_prices if timestamp < price_timestamp < hour_end]
        return min(later) if later else hour_end

    def sell_periods_in_hour(self, timestamp: datetime.datetime) -> int:
        """Number of sell price periods in the hour, also for a forecast day (like buy_periods_in_hour): a forecast day with
        15-minute sell prices sells a quarter of the hour's energy per quarter, not a whole hour's."""
        return periods_in_hour(self.sell_prices, timestamp)

    def current_price_timestamp(self, timestamp: datetime.datetime, sell_prices: bool = False):
        result = price_at(self.sell_real_prices if sell_prices else self.buy_real_prices, timestamp)
        return None if result is None else result[0]
