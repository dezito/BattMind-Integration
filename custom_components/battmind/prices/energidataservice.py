"""Energi Data Service price provider."""
from __future__ import annotations

import datetime
import logging
import math

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN

from ..utils.helpers import days_between
from .base import BasePriceProvider, GetState, _ZERO_TARIFFS, is_number, price_timestamp

_LOGGER = logging.getLogger(__name__)


def tariffs_attribute_ok(tariffs) -> bool:
    """True when the tariffs attribute has the three additional tariffs and the grid tariff of all 24 hours, as numbers."""
    try:
        additional = tariffs["additional_tariffs"]
        return (
            all(is_number(additional[key]) for key in ("transmissions_nettarif", "systemtarif", "elafgift"))
            and all(is_number(tariffs["tariffs"][str(hour)]) for hour in range(24))
        )
    except (KeyError, TypeError, ValueError):
        return False


def _lost_now(get_state, entity_id: str, still_ok) -> bool:
    """True when the entity has a state that is not unavailable or unknown, and its attributes are no longer still_ok."""
    state = get_state(entity_id)
    if state is None or getattr(state, "state", None) in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return False
    return not still_ok(getattr(state, "attributes", None) or {})


class EnergiDataServicePriceProvider(BasePriceProvider):
    """https://github.com/MTrab/energidataservice (raw_today / raw_tomorrow / forecast attributes)."""

    source_name = "energidataservice"
    display_name = "Energi Data Service"
    buy_key = "energidataservice_buy_entity_id"
    # the regions of the Energi Data Service integration (its REGIONS): DK1/DK2, FI, EE, LT, LV, NO1-5, SE1-4, FR, NL, BE, AT, DE, LU
    countries = frozenset({"DK", "FI", "EE", "LT", "LV", "NO", "SE", "FR", "NL", "BE", "AT", "DE", "LU"})
    confirmed_countries = frozenset({"DK"})
    sell_key = "energidataservice_sell_entity_id"

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.buy_entity_id = self.entity_ids.get(self.buy_key, "")
        self.sell_entity_id = self.entity_ids.get(self.sell_key, "") or self.buy_entity_id

    def history_source(self, get_state: GetState) -> dict | None:
        source = super().history_source(get_state)
        sell_id = source and source["sell_entity_id"]
        if not sell_id:
            return source
        # Energi Data Service never records its tariffs attribute; a sensor without it is a raw
        # price (tariffs disabled), which the live planner uses as is. An unknown state keeps the
        # conservative assumption that tariffs are included.
        sell_state = get_state(sell_id)
        source["sell_includes_tariffs"] = (
            sell_state is None
            or sell_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            or bool(sell_state.attributes.get("tariffs"))
        )
        if not source["sell_includes_tariffs"]:
            # selling still costs Energinet's net and system tariff: from the buy sensor
            buy_state = get_state(source["buy_entity_id"])
            sell_costs = eds_sell_costs(buy_state.attributes if buy_state else None)
            if sell_costs and all(is_number(value) for value in sell_costs.values()):
                source["sell_costs"] = sell_costs
        return source

    def _rows(self, rows):
        for raw in rows or []:
            timestamp = price_timestamp(raw["hour"] if "hour" in raw else raw["time"], self.tz)
            price = raw["price"]
            if isinstance(timestamp, datetime.datetime) and is_number(price):
                yield timestamp, price

    def _real(self, entity_id: str) -> dict:
        if self._wrong_unit(entity_id):
            return {}
        attr = self._attr(entity_id)
        prices = {ts: p for ts, p in self._rows(attr.get("raw_today")) if days_between(self.current_hour, ts) == 0}
        if attr.get("tomorrow_valid"):
            prices.update(self._rows(attr.get("raw_tomorrow")))
        return dict(sorted(prices.items()))

    def _forecast(self, entity_id: str, sell: bool = False) -> dict:
        if self._wrong_unit(entity_id):
            return {}
        attr = self._attr(entity_id)
        return {
            ts: p + self._forecast_adder(ts, sell)
            for ts, p in self._rows(attr.get("forecast"))
            if days_between(self.current_hour, ts) > 0
        }

    @classmethod
    def dashboard_entities(cls, prices: dict[str, str]) -> dict[str, str]:
        return {"sensor.energi_data_service": prices["energidataservice_buy_entity_id"]}

    def _load_buy_real_prices(self):
        return self._real(self.buy_entity_id)

    def _load_buy_forecast_prices(self):
        return self._forecast(self.buy_entity_id)

    def _load_sell_real_prices(self):
        return self._real(self.sell_entity_id)

    def _load_sell_forecast_prices(self):
        return self._forecast(self.sell_entity_id, sell=True)

    def tariffs_lost(self, get_state) -> bool:
        """True when the tariffs the sell prices were made from at the last stored read are missing or broken now, so the sell prices
        would be made from zero tariffs. The tariffs are the sell sensor's (all 24 hours and the three additional tariffs), or,
        for a raw sell sensor, the net and system tariff of the buy sensor (get_sell_costs). Compared with the attributes of the
        last stored read, not with an event. An unavailable sensor is judged by usable() (its restored attributes do not count)."""
        if not self.sell_entity_id:
            return False
        if (self.attributes.get(self.sell_entity_id) or {}).get("tariffs"):
            if not tariffs_attribute_ok(self.attributes[self.sell_entity_id]["tariffs"]):
                return False  # they were not all there at the last read: nothing was lost
            return _lost_now(get_state, self.sell_entity_id, lambda attributes: tariffs_attribute_ok(attributes.get("tariffs")))
        # a raw sell sensor: selling costs the net and system tariff of the buy sensor, if that gave them at the last read
        if eds_sell_costs(self.attributes.get(self.buy_entity_id)) is None:
            return False
        return _lost_now(get_state, self.buy_entity_id, lambda attributes: eds_sell_costs(attributes) is not None)

    def get_tariffs(self, timestamp):
        try:
            tariffs = self._attr(self.sell_entity_id).get("tariffs")
            if not tariffs:
                return dict(_ZERO_TARIFFS)
            additional = tariffs["additional_tariffs"]
            result = {
                "transmissions_nettarif": additional["transmissions_nettarif"],
                "systemtarif": additional["systemtarif"],
                "elafgift": additional["elafgift"],
                "tariffs": tariffs["tariffs"][str(timestamp.hour)],
                "surcharge": 0.0,
            }
            if not all(is_number(value) for value in result.values()):
                # broken tariffs are not "no tariffs": NaN gives a sell price that is dropped (the hour gets the
                # price from the history or none), never a sell price that is too high
                _LOGGER.warning("Energi Data Service tariffs for %s are not finite numbers", timestamp)
                return dict.fromkeys(_ZERO_TARIFFS, math.nan)
            return result
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.debug("No Energi Data Service tariffs for %s: %s", timestamp, err)
            return dict(_ZERO_TARIFFS)

    def get_sell_costs(self, timestamp):
        """A raw sell sensor (no tariffs attribute) includes no tariffs, but selling still costs
        Energinet's net and system tariff: those of the buy sensor."""
        if self._attr(self.sell_entity_id).get("tariffs"):
            return None
        return eds_sell_costs(self.attributes.get(self.buy_entity_id))


def eds_sell_costs(attributes: dict | None) -> dict[str, float] | None:
    """Energinet's net and system tariff from an Energi Data Service tariffs attribute, else None."""
    try:
        additional = (attributes or {})["tariffs"]["additional_tariffs"]
        costs = {
            "transmissions_nettarif": float(additional["transmissions_nettarif"]),
            "systemtarif": float(additional["systemtarif"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
    # NaN or infinity: the selling costs are broken, not missing - the sell price is dropped (see get_tariffs)
    return costs if all(is_number(value) for value in costs.values()) else dict.fromkeys(costs, math.nan)
