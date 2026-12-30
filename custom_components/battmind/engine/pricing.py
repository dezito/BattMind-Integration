"""Buy and sell prices and the price of the energy in the battery."""
from __future__ import annotations

import datetime
import logging
import math
from typing import Callable

from ..const import HISTORY_BUFFER_HOURS, PRICE_ADDER_DAY_BETWEEN_DIVIDER, price_decimals, price_scale
from ..utils.helpers import day_of_week, days_between, minutes_between, reset_time_to_hour, start_of_day
from ..utils.power import charge_shares
from ..prices import price_at
from ..prices.base import sell_adder_sign
from ..prices.chart_rows import price_chart_rows
from ..prices.intervals import hourly_price_averages, interval_slots, price_grid_minutes

_LOGGER = logging.getLogger(__name__)

# kWh in an hour under this are standby or noise of the battery power sensor: they don't price the energy in the battery that
# the charging history does not cover (a few watts in cheap hours would set the price of all of it)
UNCOVERED_MIN_CHARGE_KWH = 0.05


def buy_refund(engine) -> float:
    """The refund every bought kWh gets (a sold kWh never does). 0 without a price provider: then a bought kWh is never
    valued cheaper than its price, which is the safe side for buying to sell."""
    provider = getattr(engine, "price_provider", None)
    return 0.0 if provider is None else provider.refund


class Pricing:
    """Buy and sell prices and the price of the energy in the battery."""

    def buy_value(self, price: float) -> float:
        """What a bought kWh costs at this buy price: less the refund (user decision), so negative under it.

        The prices from the providers, get_grid_prices(), the cache and the analysis hours are as published; this is
        applied once, where a buy price becomes money or is shown. The price history is stored without the refund and
        gets it added back when read (_database_prices, battery_unit_price), so it is a price like the others.
        """
        refund = buy_refund(self)
        # (rounded: the plan's reasons print the price as it is; 4 decimals keep a refund in steps of 0.001)
        return round(price - refund, 4) if refund else price

    def update_grid_prices(self, initial_run: bool = False) -> None:
        if self.price_provider is None:
            return
        try:
            self.price_provider.update_prices(self._snap.price_data if self._snap else None, self.now(), self._snap.tz if self._snap else None)
            self.keep_tariff_memory()
            self.get_grid_prices(update_prices=True)
            self.get_sell_prices(update_prices=True)
            if not initial_run:
                self.append_kwh_prices()
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error in update_grid_prices: %s", err)
            self.notify(
                f"Error in update_grid_prices: {err} {type(err)}",
                title=f"{self.title} error",
                notification_id=f"{self.name}_update_grid_prices_error",
            )
        # the prices of the plan (real and forecast) for the price chart of the dashboard, after every price update, also one that failed: the
        # chart shows what the plan has now (the cached or offline prices, or none), never the rows of an earlier update
        self.set_attr("powerwall_action", "price_chart", self.price_chart_rows())
        self.set_attr("powerwall_action", "price_check", self.price_check())

    def price_check(self) -> dict:
        """The self test of the price providers (attribute price_check, prices/verification.py). It only reports: no price and
        no plan depends on it, and a test that can't run gives no result, never a passed one."""
        try:
            now = self.now()
            tz = self._snap.tz if self._snap else None
            return {
                "country": self.price_provider.country,
                "checked": now.replace(tzinfo=tz).isoformat(timespec="minutes"),
                "providers": self.price_provider.check_providers(now, tz),
            }
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("The self test of the price providers failed: %s %s", err, type(err))
            return {}

    def get_hour_prices(self, update_prices: bool = False, sell_prices: bool = False) -> dict:
        """Prices per period. Returned dicts are shared - do not modify them.

        Online prices are refreshed with update_prices=True (startup, minute 2, and when a price sensor changes: coordinator/price_trigger.py). When the
        provider has no prices, the last successful prices are used for 2 hours and after
        that offline prices forecast from the price history database.
        """
        now = self.now()
        cache = self.sell_price_cache if sell_prices else self.grid_price_cache
        kind = "sell" if sell_prices else "grid"

        # forecasts corrected with their measured bias per day ahead (the analysis)
        corrections = self.price_forecast_corrections()
        if "prices" in cache and not cache["using_offline_prices"] and not update_prices and cache.get("corrections") == corrections:
            return cache["prices"]

        provider = self.price_provider
        prices = (provider.get_sell_prices() if sell_prices else provider.get_buy_prices()) if provider else {}
        if prices:
            sources = provider.get_price_sources(sell_prices)
            if corrections:
                current_hour = reset_time_to_hour(now)
                prices = {
                    timestamp: round(price + corrections.get(days_between(current_hour, timestamp), 0.0), price_decimals(self.config))
                    if provider.is_forecast(timestamp, sell_prices) else price
                    for timestamp, price in prices.items()
                }
            # hours of the plan the provider has no price for are filled from the price history
            missing_hours = self._database_prices(
                "history_sell" if sell_prices else "history", prices, int(self.config["days_to_predict"])
            )
            if missing_hours:
                _LOGGER.debug("No %s price for %s hours, using the price history", kind, len(missing_hours))
                prices = dict(sorted({**prices, **missing_hours}.items()))
                sources = {**sources, **{timestamp: "database" for timestamp in missing_hours}}
            cache.update(
                prices=prices,
                last_update=now,
                using_offline_prices=False,
                sources=sources,
                missing_hours=missing_hours,
                corrections=corrections,
            )
            return prices

        if cache.get("prices") and "last_update" in cache and minutes_between(cache["last_update"], now) <= 120:
            _LOGGER.warning("No online %s prices, using the last successful prices", kind)
            return cache["prices"]

        _LOGGER.warning("No online %s prices, using offline prices from the price history", kind)
        try:
            prices, missing_hours = self._offline_prices("history_sell" if sell_prices else "history")
        except KeyError as err:
            message = f"Can't get offline prices: {err}"
            _LOGGER.error(message)
            self.notify(message, f"{self.title} error", f"{self.name}_get_hour_prices_offline_prices_error")
            raise
        cache.update(
            prices=prices,
            last_update=now,
            using_offline_prices=True,
            sources={timestamp: "offline" for timestamp in missing_hours},
            missing_hours=missing_hours,
        )
        return prices

    def _offline_prices(self, history_key: str) -> tuple[dict, dict]:
        """Prices for the next 7 days forecast from the price history per hour and weekday."""
        prices = self._database_prices(history_key, {}, 7)
        return prices, prices

    def _database_prices(self, history_key: str, prices: dict, days: int) -> dict:
        """Prices from the price history for the hours from now until the end of days that have none in prices.

        The forecast of the same hour and weekday, plus the same small daily adder as the
        provider forecasts (a sale is worth less, see sell_adder_sign). Hours without any history are left out.
        A buy price has the refund in it again, like the provider's prices it stands next to.
        """
        if not self.kwh_avg_prices_db:
            self.load_kwh_prices(None)
        history = self.kwh_avg_prices_db[history_key]
        current_hour = reset_time_to_hour(self.now())
        end = start_of_day(self.now()) + datetime.timedelta(days=days)
        priced_hours = {reset_time_to_hour(timestamp) for timestamp in prices}
        refund = buy_refund(self) if history_key == "history" else 0.0
        missing = {}
        timestamp = current_hour
        while timestamp < end:
            values = history.get(timestamp.hour, {}).get(day_of_week(timestamp), [])
            if timestamp not in priced_hours and values:
                adder = days_between(current_hour, timestamp) / PRICE_ADDER_DAY_BETWEEN_DIVIDER * price_scale(self.config)
                if history_key == "history_sell":
                    adder *= sell_adder_sign(self.config)
                missing[timestamp] = round(self.get_price_forecast_value(values) + adder + refund, price_decimals(self.config))
            timestamp += datetime.timedelta(hours=1)
        return missing

    def get_grid_prices(self, update_prices: bool = False) -> dict:
        return self.get_hour_prices(update_prices=update_prices)

    def get_sell_prices(self, update_prices: bool = False) -> dict:
        return self.get_hour_prices(update_prices=update_prices, sell_prices=True)

    def price_chart_rows(self) -> list[dict]:
        """The buy and sell prices the plan is made on, per price period for the next 7 days (real and forecast in one list), for the
        price charts of the dashboard. A price that is not there is left out: the chart shows what the plan has, never a favorable default."""
        def prices(sell: bool) -> dict:
            try:
                return self.get_sell_prices() if sell else self.get_grid_prices()
            except Exception as err:  # noqa: BLE001 - a missing sell price (a provider without one) must not stop the buy prices
                _LOGGER.debug("No %s prices for the price chart: %s", "sell" if sell else "buy", err)
                return {}

        bought = {timestamp: self.buy_value(price) for timestamp, price in prices(False).items()}
        return price_chart_rows(
            bought, prices(True), self.grid_price_cache.get("sources", {}), start_of_day(self.now()), 7, price_decimals(self.config)
        )

    def get_price_forecast_value(self, data: list | None = None) -> float:
        """get_forecast_value of a list of prices: rounded to the decimals of the price currency (2 for kroner)."""
        return self.get_forecast_value(data, price_decimals(self.config))

    def real_hour_price(self, hour: datetime.datetime, sell_prices: bool = False) -> float | None:
        """The mean of the price slots of the hour (the raw price: sell_value() is applied by the caller), only when every slot has
        a real price of a provider. None for a forecast, a price filled from the price history, the offline prices or a slot
        without a price: the analysis never records an estimate as what the hour cost."""
        prices = self.get_sell_prices() if sell_prices else self.get_grid_prices()
        cache = self.sell_price_cache if sell_prices else self.grid_price_cache
        if cache.get("using_offline_prices"):
            return None
        sources = cache.get("sources") or {}
        values = []
        for slot in interval_slots(hour, hour + datetime.timedelta(hours=1), price_grid_minutes(prices)):
            price = prices.get(slot)
            if not isinstance(price, (int, float)) or isinstance(price, bool) or not math.isfinite(price) or not str(sources.get(slot, "")).endswith(":real"):
                return None
            values.append(price)
        return sum(values) / len(values)

    def sell_value(self, price: float) -> float:
        """What a sold kWh is worth at this hourly sell price.

        With a fixed solar sell price (a production agreement that settles the difference to the
        spot price) it is the fixed price minus the hourly price - negative when the hourly price
        is above the fixed price. Without one (-1) it is the hourly price itself.
        """
        fixed = self.config["solar"]["production_price"]
        return price if fixed == -1.0 else fixed - price

    def _current_sell_price(self) -> float:
        """What a sold kWh is worth now (provider price or price history, see sell_value)."""
        if not self.is_solar_configured():
            return 0.0
        result = price_at(self.get_sell_prices(), self.now())
        if result is not None:
            return round(self.sell_value(result[1]), 3)
        try:
            return self.sell_value(self.get_price_forecast_value(self.kwh_avg_prices_db["history_sell"][self.now().hour][day_of_week(self.now())]))
        except KeyError:
            return 0.0

    def price_slots(self, hour: datetime.datetime, buy: dict, sell: dict) -> list[tuple] | None:
        """The price intervals of the hour that have started: [(start, end of the readings, length in hours, buy, sell)] with
        the published prices, None where an interval has none. Buy and sell are each read on their own interval.

        None when the hour is not split: it has at most one buy price and one sell price (an hourly price on shorter
        intervals, a price from the price history) or no price, or an interval lacks a reading of the house, the battery or
        the sun (a lost reading would count as 0 W: a house that uses nothing books a grid charge as free).
        """
        hour_end = hour + datetime.timedelta(hours=1)
        of_hour = [{timestamp: price for timestamp, price in prices.items() if hour <= timestamp < hour_end} for prices in (buy, sell)]
        values = [set(prices.values()) for prices in of_hour]
        if max(len(found) for found in values) <= 1:
            return None
        grids = [price_grid_minutes(prices) if len(found) > 1 else 60 for prices, found in zip((buy, sell), values)]
        minutes = math.gcd(*grids)
        length = datetime.timedelta(minutes=minutes)
        now = self.now()
        slots = []
        for start in interval_slots(hour, hour_end, minutes):
            if start >= now:
                break  # an interval that has not started has no readings
            bought, sold = (
                prices.get(hour + datetime.timedelta(minutes=start.minute // grid * grid)) if len(found) > 1 else next(iter(found), None)
                for prices, found, grid in zip(of_hour, values, grids)
            )
            end = min(start + length - datetime.timedelta(seconds=1), now)
            if not self._measured(start, end):
                return None
            slots.append((start, end, minutes / 60.0, bought, sold))
        return slots

    def _measured(self, start: datetime.datetime, end: datetime.datetime) -> bool:
        """Whether the raw readings of the window have a number of the house consumption and the battery power, and states
        from before it of the solar sensor (when there is one). The sun needs no number, as in _buffered_since(): some
        inverters are unavailable without sun, which is 0 W.
        """
        wc = getattr(self, "_wc", None)
        if wc is None:
            return False
        solar = self.config["solar"]["entity_ids"]["production_entity_id"]
        if solar:
            rows = wc.buffers.get(solar)
            if not rows or rows[0][0] > start.replace(tzinfo=wc.tz).timestamp():
                return False
        ids = self.config["home"]["entity_ids"]
        return all(wc.short_values(ids[key], start, end) for key in ("power_consumption_entity_id", "powerwall_watt_flow_entity_id"))

    def _charged_price_by_interval(self, slots: list[tuple]) -> float | None:
        """What a kWh charged in this hour cost, from what was charged in every price interval and the price of it. None when
        an interval with a charge lacks a price it needs (the hour is then priced as a whole), or no interval charged."""
        charged_total, cost = 0.0, 0.0
        for start, end, hours, bought, sold in slots:
            data = self.interval_power_values(start, end)
            if end < start + datetime.timedelta(hours=hours, seconds=-1):  # the running interval, cut off at now
                hours = (end - start).total_seconds() / 3600.0
            charged = data["powerwall_charging_consumption"] / 1000.0 * hours
            if charged <= 0.0:
                continue
            grid_share, solar_share = charge_shares(data)
            if (grid_share > 1e-9 and bought is None) or (solar_share > 1e-9 and sold is None):
                return None
            price = self.buy_value(bought) * grid_share if grid_share > 1e-9 else 0.0
            price += self.sell_value(sold) * solar_share if solar_share > 1e-9 else 0.0
            charged_total += charged
            cost += charged * price
        return cost / charged_total if charged_total > 0.0 else None

    def get_powerwall_kwh_price(self) -> float:
        """Price per kWh out of the battery incl. loss and wear, estimated from battery_unit_price().

        Used when the charging history has no price yet (the booking). The rules and the optimiser add loss and wear
        themselves: they start from battery_unit_price().
        """
        unit = self.battery_unit_price()
        return unit + self.calc_battery_loss_cost(unit) + abs(self.config["solar"]["powerwall_wear_cost_per_kwh"])

    def battery_unit_price(self) -> float:
        """What a kWh of the charges the battery holds cost (as far back as the buffers go), without loss and wear: grid at the buy price,
        solar at what it could have been sold for. An hour with a price missing is not part of the average (never as 0).
        Without a priced charge it is _cheapest_hours_price(), and without a price in the last day _highest_known_price().
        Cached for the job, as the planner asks for it for every hour it evaluates.
        """
        if "battery_unit_price" in self._job_cache:
            return self._job_cache["battery_unit_price"]
        solar = self.config["solar"]
        min_battery_kwh = self.percentage_to_kwh(solar["powerwall_battery_level_min"])
        kwh = max(self.percentage_to_kwh(self.get_battery_level()) - min_battery_kwh, min_battery_kwh)
        timestamp = reset_time_to_hour(self.now())
        self.powerwall_price_details = {}  # the details describe the price of this calculation, never an older one
        try:
            charged_kwh, total_cost, kwh_prices, _ = self._measured_charges(timestamp, lambda content: content > kwh, until=self.now())
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error getting the battery kWh price: %s", err)
            try:
                price = self._current_sell_price()
            except Exception as sell_err:  # noqa: BLE001
                _LOGGER.warning("Could not read the sell price for the battery kWh price: %s", sell_err)
                price = 0.0
            if price <= 0.0:  # no sell price (0.0), or one that would make the energy free or better
                price = self._highest_known_price()
            self._job_cache["battery_unit_price"] = price
            return price

        if sum(charged_kwh) > 0.0:
            self.powerwall_price_details = {
                "powerwall_kwh": charged_kwh,
                "powerwall_total_cost": total_cost,
                "kwh_price_list": kwh_prices,
                "kr_per_kwh": round(sum(total_cost) / sum(charged_kwh), 3) if sum(charged_kwh) > 0.0 else 0.0,
            }
        if sum(charged_kwh) > 0.0:
            unit = sum(total_cost) / sum(charged_kwh)
        else:
            unit = self._cheapest_hours_price(hourly_price_averages(self.get_grid_prices()), timestamp)
            if unit is None:
                unit = self._highest_known_price()
        self._job_cache["battery_unit_price"] = unit
        return unit

    def _highest_known_price(self) -> float:
        """The highest buy price of the price list, also of the coming hours (user decision): used when nothing else prices
        the energy in the battery, which must never look free then. 0.0 only without any price at all, where no hour can be
        planned or sold."""
        try:
            prices = hourly_price_averages(self.get_grid_prices())
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not read the prices for the battery kWh price: %s", err)
            prices = {}
        if not prices:
            _LOGGER.warning("There is no price at all for the energy in the battery")
            return 0.0
        return max(self.buy_value(price) for price in prices.values())

    def uncovered_energy_price(self, booked: frozenset, kwh: float) -> tuple[float, float] | None:
        """(price per kWh without loss and wear, the share of it from the sun) of kwh in the battery that the charging history
        does not cover: the charges measured in the hours the history has no row of (booked: the hours it has, so no charge
        counts twice; the hour that is not booked yet is the newest), newest first, until they hold kwh; their average is the
        price of all of it. An hour under UNCOVERED_MIN_CHARGE_KWH is standby or noise, no charge. Without a priced one the
        cheapest hours of the last day (_cheapest_hours_price()). None when neither has a price: never a rest for free.
        """
        key = ("uncovered_energy_price", booked, round(kwh, 3))
        if key not in self._job_cache:
            timestamp = reset_time_to_hour(self.now())
            found = None
            try:
                charged_kwh, total_cost, _, solar_kwh = self._measured_charges(
                    timestamp, lambda content: content >= kwh - 0.001, booked, UNCOVERED_MIN_CHARGE_KWH, until=self.now()
                )
                if sum(charged_kwh) > 0.0:
                    found = (sum(total_cost) / sum(charged_kwh), solar_kwh / sum(charged_kwh))
                elif (price := self._cheapest_hours_price(hourly_price_averages(self.get_grid_prices()), timestamp)) is not None:
                    found = (price, 0.0)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Error getting the price of the energy the charging history does not cover: %s", err)
            self._job_cache[key] = found
        return self._job_cache[key]

    def _measured_charges(
        self, current_hour: datetime.datetime, enough: Callable[[float], bool], skip: frozenset = frozenset(), min_kwh: float = 0.0,
        until: datetime.datetime | None = None,
    ) -> tuple[list[float], list[float], list[float], float]:
        """The priced charges the sensors measured, per hour from current_hour back (without the hours in skip and the hours
        that charged less than min_kwh; with until the running hour counts only up to then, else its last reading holds to the
        end of the hour), until enough(kWh charged) is true: (kWh, cost, price per kWh) per hour and the kWh of them that came from the sun. A charge
        without a price counts as energy in the battery, not as a price.
        """
        slot_buy = self.get_grid_prices()
        slot_sell = self.get_sell_prices()
        # the figures of whole hours: the average over time of an hour's price intervals, never the price of one of them
        prices = hourly_price_averages(slot_buy)
        sell_prices = hourly_price_averages(slot_sell)

        content_kwh = solar_kwh = 0.0  # content: all that was charged, priced or not: how far back the energy goes
        charged_kwh: list[float] = []
        total_cost: list[float] = []
        kwh_prices: list[float] = []
        # as far as the buffers measure (a window older than them would hold their first state backwards)
        for hour in range(HISTORY_BUFFER_HOURS - 2):
            if enough(content_kwh):
                break
            loop_timestamp = current_hour - datetime.timedelta(hours=hour)
            if loop_timestamp in skip:
                continue
            end, hours = loop_timestamp.replace(minute=59, second=59), 1.0
            if until is not None and until < end:  # the running hour: 5 kW for 6 minutes is 0.5 kWh, not 5
                end, hours = until, (until - loop_timestamp).total_seconds() / 3600.0
                if hours <= 0.0:
                    continue
            data = self.power_values(loop_timestamp, end)

            charged = data["powerwall_charging_consumption"] / 1000.0 * hours
            if charged <= 0.0 or charged < min_kwh:
                continue
            content_kwh += round(charged, 3)

            # with differing prices in the hour: what was charged in each interval at the price of that interval
            slots = self.price_slots(loop_timestamp, slot_buy, slot_sell)
            kwh_price = self._charged_price_by_interval(slots) if slots else None
            grid_share, solar_share = charge_shares(data)
            if kwh_price is None:
                kwh_price = 0.0
                if grid_share > 1e-9:
                    bought_at = self._buy_price_of_hour(prices, loop_timestamp)
                    if bought_at is None:
                        continue
                    kwh_price += bought_at * grid_share
                if solar_share > 1e-9:
                    sell_price = sell_prices.get(loop_timestamp)
                    if sell_price is None:
                        sell_price = self._history_price("history_sell", loop_timestamp)
                        if sell_price is None:
                            continue
                    kwh_price += self.sell_value(sell_price) * solar_share
            kwh_prices.append(round(kwh_price, 3))
            charged_kwh.append(round(charged, 3))
            total_cost.append(round(charged * kwh_price, 3))
            solar_kwh += round(charged, 3) * solar_share
        return charged_kwh, total_cost, kwh_prices, solar_kwh

    def _cheapest_hours_price(self, prices: dict, current_hour: datetime.datetime) -> float | None:
        """A rough price of the energy in the battery when no measured charge has a price (a new installation): the average
        buy price of the cheapest of the last 24 hours, as many as a full charge takes (not what the battery holds now:
        the price would sink while it empties). None when none of the hours has a price.
        """
        solar = self.config["solar"]
        usable_kwh = self.percentage_to_kwh(solar["powerwall_battery_level_max"] - solar["powerwall_battery_level_min"])
        hours_to_charge = max(1, math.ceil(usable_kwh / self.charging_efficiency() / max(self.max_kwh_charging, 0.1) - 1e-9))
        known = [self._buy_price_of_hour(prices, current_hour - datetime.timedelta(hours=hour)) for hour in range(24)]
        cheapest = sorted(price for price in known if price is not None)[:hours_to_charge]
        return sum(cheapest) / len(cheapest) if cheapest else None

    def _buy_price_of_hour(self, prices: dict, hour: datetime.datetime) -> float | None:
        """What a kWh bought in this hour of the last day cost: from the price list, else the price history, else None."""
        price = prices.get(hour)
        if price is None:
            price = self._history_price("history", hour)
            if price is None:
                return None
            price += buy_refund(self)  # stored without it, prices has it
        return self.buy_value(price)

    def _history_price(self, history_key: str, hour: datetime.datetime) -> float | None:
        """The newest kept price of this clock hour and weekday (for an hour of the last day: normally its own price),
        None when the history has none."""
        values = self.kwh_avg_prices_db.get(history_key, {}).get(hour.hour, {}).get(day_of_week(hour))
        return values[0] if values else None

    @staticmethod
    def find_nth_local_min(price_dict: dict, n: int = 1, include_edge_last: bool = True):
        """Timestamp of the n'th local price minimum (in time order)."""
        times = sorted(price_dict)
        values = [price_dict[t] for t in times]
        # values[i - 1] wraps around for i == 0, like the PyScript version
        minima = [times[i] for i in range(len(values) - 1) if values[i - 1] >= values[i] < values[i + 1]]
        if include_edge_last and len(values) >= 2 and values[-1] < values[-2]:
            minima.append(times[-1])
        return minima[n - 1] if n - 1 < len(minima) else None
