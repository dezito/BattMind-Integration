"""Buy and sell prices and the price of the energy in the battery."""
from __future__ import annotations

import datetime
import logging
import math

from ..const import PRICE_ADDER_DAY_BETWEEN_DIVIDER, price_decimals, price_scale
from ..utils.helpers import day_of_week, days_between, minutes_between, reset_time_to_hour, start_of_day
from ..prices import price_at
from ..prices.base import sell_adder_sign
from ..prices.chart_rows import price_chart_rows
from ..prices.intervals import interval_slots, price_grid_minutes

_LOGGER = logging.getLogger(__name__)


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

        Online prices are refreshed with update_prices=True (startup + minute 2). When the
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

    def get_powerwall_kwh_price(self) -> float:
        """Price per kWh out of the battery incl. loss and wear, estimated from what was charged the last 24 hours.

        Used when the charging history has no price yet (the booking). The rules and the optimiser add loss and wear
        themselves: they start from battery_unit_price().
        """
        unit = self.battery_unit_price()
        return unit + self.calc_battery_loss_cost(unit) + abs(self.config["solar"]["powerwall_wear_cost_per_kwh"])

    def battery_unit_price(self) -> float:
        """What a kWh charged into the battery the last 24 hours cost, without loss and wear: grid at the buy price,
        solar at what it could have been sold for. An hour with a price missing is not part of the average (never as 0).
        Without a priced charge it is _cheapest_hours_price().
        Cached for the job, as the planner asks for it for every hour it evaluates.
        """
        if "battery_unit_price" in self._job_cache:
            return self._job_cache["battery_unit_price"]
        solar = self.config["solar"]
        min_battery_kwh = self.percentage_to_kwh(solar["powerwall_battery_level_min"])
        kwh = max(self.percentage_to_kwh(self.get_battery_level()) - min_battery_kwh, min_battery_kwh)
        timestamp = reset_time_to_hour(self.now())
        prices = self.get_grid_prices()
        sell_prices = self.get_sell_prices()

        content_kwh = 0.0  # all that was charged, priced or not: how far back the energy in the battery goes
        charged_kwh: list[float] = []
        total_cost: list[float] = []
        kwh_prices: list[float] = []
        try:
            for hour in range(24):
                if content_kwh > kwh:
                    break
                loop_timestamp = timestamp - datetime.timedelta(hours=hour)
                loop_end = loop_timestamp.replace(minute=59, second=59)
                data = self.power_values(loop_end - datetime.timedelta(hours=1), loop_end)

                charged = data["powerwall_charging_consumption"] / 1000.0
                if charged <= 0.0:
                    continue
                content_kwh += round(charged, 3)
                consumption = data["power_consumption_without_all_exclusion"] / 1000.0
                solar_available = max(data["solar_production"] / 1000.0 - consumption, 0.0)
                solar_share = min(solar_available, charged) / charged
                grid_share = 1.0 - solar_share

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
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error getting the battery kWh price: %s", err)
            price = self._current_sell_price()
            self._job_cache["battery_unit_price"] = price
            return price

        if charged_kwh:
            self.powerwall_price_details = {
                "powerwall_kwh": charged_kwh,
                "powerwall_total_cost": total_cost,
                "kwh_price_list": kwh_prices,
                "kr_per_kwh": round(sum(total_cost) / sum(charged_kwh), 3) if sum(charged_kwh) > 0.0 else 0.0,
            }
        unit = sum(total_cost) / sum(charged_kwh) if sum(charged_kwh) > 0.0 else self._cheapest_hours_price(prices, timestamp)
        self._job_cache["battery_unit_price"] = unit
        return unit

    def _cheapest_hours_price(self, prices: dict, current_hour: datetime.datetime) -> float:
        """A rough price of the energy in the battery when no charge of the last 24 hours has one (a new installation): the
        average buy price of the cheapest of those hours, as many as a full charge takes (not what the battery holds now:
        the price would sink while it empties). 0.0 when none of the hours has a price.
        """
        solar = self.config["solar"]
        usable_kwh = self.percentage_to_kwh(solar["powerwall_battery_level_max"] - solar["powerwall_battery_level_min"])
        hours_to_charge = max(1, math.ceil(usable_kwh / self.charging_efficiency() / max(self.max_kwh_charging, 0.1) - 1e-9))
        known = [self._buy_price_of_hour(prices, current_hour - datetime.timedelta(hours=hour)) for hour in range(24)]
        cheapest = sorted(price for price in known if price is not None)[:hours_to_charge]
        return sum(cheapest) / len(cheapest) if cheapest else 0.0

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
