"""Values for the user's other consumers (a heat pump, a water heater, a pool pump): the cheapest and the dearest hours of the
day, what the power the house uses now costs, and the solar surplus a flexible consumer can take.

Published by charge_if_needed after the plan, each in its own try, and never part of the plan (their settings are left out of
plan_inputs_hash). Missing data never gives a favorable value: an hour is cheap or dear only on real prices of the whole day,
and a price or a surplus without its readings is None (unknown, with a reason). How long a value counts is published with it
(hours / known_until, valid_until), and the entities enforce it themselves: a job that fails or comes late never leaves an old
value standing (binary_sensor.py, sensor.py).
"""
from __future__ import annotations

import datetime
import logging
import math

from ..const import (
    ACTION_VALID_INTERVALS,
    ACTION_VALID_MIN_MINUTES,
    EXPORT_STOP_KEY,
    PRICE_HOURS_KEYS,
    PRICE_HOURS_MAX,
    price_decimals,
)
from ..prices import price_at
from ..prices.verification import MARKET_DAY_EDGE
from ..utils.helpers import day_of_week, float_or_none, reset_time_to_hour
from ..utils.power import unique_entity_ids, unit_factor_to_w

_LOGGER = logging.getLogger(__name__)

# the battery actions in which the battery does not take the solar surplus (no reserve for it in flexible_surplus)
NO_SOLAR_CHARGE_ACTIONS = ("battery_stopped", "blocked_solar_charge", "force_discharge")
# every attribute of each value (the coordinator merges attributes, so a value without them sets them to None)
LIVE_ATTRIBUTES = {
    "cheap_now": ("hours_per_day", "hours", "known_until", "price", "threshold", "rank", "periods_today", "source", "reason"),
    "price_now": ("buy_price", "sell_price", "battery_price", "grid_share", "solar_share", "battery_share", "house_kw", "solar_kw",
                  "source", "reason", "valid_until"),
    "flexible_surplus": ("solar_kw", "house_kw", "own_meter_chargers_kw", "battery_reserved_kw", "battery_first", "reason", "valid_until"),
    # engine/export_stop.py
    EXPORT_STOP_KEY: ("reason", "sell_price", "threshold", "stops_today", "max_stops", "period_end", "valid_until"),
}
LIVE_ATTRIBUTES["expensive_now"] = LIVE_ATTRIBUTES["cheap_now"]


def day_hours(day: datetime.date, tz: datetime.tzinfo | None) -> list[datetime.datetime]:
    """The clock hours of a local day as naive local times, each once: 23 on the day the clocks go forward, 24 on the day they go
    back (the repeated hour is one price key, like in the price lists)."""
    if tz is None:
        start = datetime.datetime.combine(day, datetime.time())
        return [start + datetime.timedelta(hours=hour) for hour in range(24)]
    moment = datetime.datetime.combine(day, datetime.time(), tzinfo=tz).astimezone(datetime.timezone.utc)
    end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(), tzinfo=tz).astimezone(datetime.timezone.utc)
    hours: list[datetime.datetime] = []
    while moment < end:
        local = moment.astimezone(tz).replace(tzinfo=None, minute=0, second=0, microsecond=0)
        if local not in hours:
            hours.append(local)
        moment += datetime.timedelta(hours=1)
    return hours


def _finite(value) -> float | None:
    number = float_or_none(value)
    return number if number is not None and math.isfinite(number) else None


class LiveValues:
    """cheap_now / expensive_now, price_now and flexible_surplus (const LIVE_SENSOR_KEYS, PRICE_HOURS_KEYS)."""

    def publish_live_values(self) -> None:
        """Every value in its own try: one that fails is unknown, the others are still published."""
        for keys, publish in ((PRICE_HOURS_KEYS, self._publish_price_hours), (("price_now",), self._publish_price_now),
                              (("flexible_surplus",), self._publish_flexible_surplus), ((EXPORT_STOP_KEY,), self._publish_export_stop)):
            try:
                publish()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Can't calculate %s: %s %s", ", ".join(keys), err, type(err))
                for key in keys:
                    self._unknown(key, "error")

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _iso(self, moment: datetime.datetime) -> str:
        tz = self._snap.tz if self._snap else None
        return (moment.replace(tzinfo=tz) if tz else moment).isoformat(timespec="minutes")

    def _live_valid_until(self) -> str:
        """Until when price_now and flexible_surplus count: like the action (three planning intervals, at least 15 minutes)."""
        tz = self._snap.tz if self._snap else None
        now = self.now().replace(tzinfo=tz) if tz else self.now()
        minutes = max(ACTION_VALID_INTERVALS * int(self.config["cron_interval"]), ACTION_VALID_MIN_MINUTES)
        if tz is None:
            return (now + datetime.timedelta(minutes=minutes)).isoformat(timespec="seconds")
        # added in UTC: adding to a local time counts wall clock time across the summer time changes
        return (now.astimezone(datetime.timezone.utc) + datetime.timedelta(minutes=minutes)).astimezone(tz).isoformat(timespec="seconds")

    def _unknown(self, key: str, reason: str) -> None:
        """No value (unknown), and why. A price hour sensor is off with no hours, the export stop is off: never on by a guess."""
        for attr in LIVE_ATTRIBUTES[key]:
            if attr != "hours_per_day":
                self.set_attr(key, attr, None)
        self.set_attr(key, "reason", reason)
        if key in PRICE_HOURS_KEYS:
            self.set_state(key, False)
            self.set_attr(key, "hours", [])
            return
        self.set_state(key, False if key == EXPORT_STOP_KEY else None)
        self.set_attr(key, "valid_until", self._live_valid_until())

    def _reading_w(self, entity_id: str) -> bool:
        """The sensor shows a finite number now (the averages of interval_power_values() take a lost sensor as 0 W)."""
        return _finite(self.entity_state(entity_id)) is not None

    def _solar_w(self, solar_id: str, values: dict) -> float:
        """The solar production of the window, 0 W while the sensor shows no number: many inverters are unavailable without
        sun, and 0 is the safe side (the price goes to the buy price, the surplus gets smaller)."""
        return values["solar_production"] if solar_id and self._reading_w(solar_id) else 0.0

    def _own_meter_w(self, entity_id: str, start: datetime.datetime, end: datetime.datetime) -> float:
        """W of a charger on its own meter, as it shows: a charger that stopped reporting still counts (_ignored_watt leaves a
        stuck one out, the safe side for what is subtracted from the house; here it is added, so it must stay)."""
        average = self._wc.average(entity_id, start, end, error_state=None, short_only=True) if self._wc is not None else None
        if average is None:
            reading = _finite(self.entity_state(entity_id)) or 0.0
            units = self._snap.units if self._snap else {}
            average = reading * (unit_factor_to_w(units.get(entity_id)) or 1.0)
        return abs(float(average))

    def _live_window(self) -> tuple[datetime.datetime, datetime.datetime]:
        """The last planning interval: the readings now are its averages, from the raw states alone (interval_power_values: the
        hourly statistics of the hour before would pull a window that crosses the hour towards that hour's mean)."""
        return self._window(None, None, int(self.config["cron_interval"]))

    # ------------------------------------------------------------------ #
    # The x cheapest and dearest hours of the day
    # ------------------------------------------------------------------ #

    def _real_day_prices(self, day: datetime.date) -> dict[datetime.datetime, float] | None:
        """{hour: buy price with the refund} of every clock hour of the day, None unless every one is a real price. Only the
        last hour may be missing: a market day that ends at 23:00 local time (Octopus Energy) gives it with the next day's
        prices, the same edge as the plan's price check (prices/verification.py); the hours are then chosen among the known
        ones. A day that was complete is remembered for the rest of it: a provider whose market day starts after local
        midnight may drop today's first hour once it is over, and that must not turn the hours off. Not kept over a restart."""
        edge = datetime.datetime.combine(day, datetime.time()) + datetime.timedelta(days=1) - MARKET_DAY_EDGE
        prices = {}
        for hour in day_hours(day, self._snap.tz if self._snap else None):
            price = self.real_hour_price(hour)
            if price is None:
                if hour >= edge:
                    continue
                return self.live_day_prices.get(day)
            prices[hour] = self.buy_value(price)
        self.live_day_prices = {known: value for known, value in self.live_day_prices.items() if known >= self.now().date()}
        self.live_day_prices[day] = prices
        return prices

    def _publish_price_hours(self) -> None:
        count = int(min(max(self.number("price_hours_per_day"), 0), PRICE_HOURS_MAX))
        for key in PRICE_HOURS_KEYS:
            self.set_attr(key, "hours_per_day", count)
        if count == 0:
            for key in PRICE_HOURS_KEYS:
                self._unknown(key, "off")
            return
        if self.price_provider is None:
            for key in PRICE_HOURS_KEYS:
                self._unknown(key, "no_prices")
            return
        today = self.now().date()
        days: dict[datetime.date, dict] = {}
        for day in (today, today + datetime.timedelta(days=1)):
            prices = self._real_day_prices(day)
            if prices is None:
                break  # tomorrow only after a known today
            days[day] = prices
        if today not in days:
            for key in PRICE_HOURS_KEYS:
                self._unknown(key, "no_real_prices")
            return
        current = reset_time_to_hour(self.now())
        decimals = price_decimals(self.config) + 1
        tz = self._snap.tz if self._snap else None
        last = max(days)
        known_until = datetime.datetime.combine(last + datetime.timedelta(days=1), datetime.time())
        slot = price_at(self.get_grid_prices(), self.now())
        source = (self.grid_price_cache.get("sources") or {}).get(slot[0]) if slot else None
        for key in PRICE_HOURS_KEYS:
            dear = key == "expensive_now"
            selected: list[datetime.datetime] = []
            today_order: list[datetime.datetime] = []
            for day, prices in days.items():
                # one order for both (ties: the earlier hour is the cheaper), the cheap hours from its start and the dear ones from
                # its end: an hour is never both, also on a day of equal prices (at most 11 of each in 23 hours)
                order = sorted(prices, key=lambda hour, prices=prices: (prices[hour], hour))
                if dear:
                    order.reverse()
                selected.extend(order[:count])
                if day == today:
                    today_order = order
            today_prices = days[today]
            self.set_state(key, current in selected)
            for attr, value in (
                ("hours", [self._iso(hour) for hour in sorted(selected)]),
                # until the end of the last day with real prices: after it the entity is off until a new job knows more
                ("known_until", (known_until.replace(tzinfo=tz) if tz else known_until).isoformat(timespec="minutes")),
                ("price", round(today_prices[current], decimals) if current in today_prices else None),
                # the price an hour of today must be at or under (cheap) / at or over (dear) to be one of them
                ("threshold", round(today_prices[today_order[count - 1]], decimals)),
                ("rank", today_order.index(current) + 1 if current in today_order else None),
                ("periods_today", len(today_prices)),
                ("source", source),
                ("reason", None),
            ):
                self.set_attr(key, attr, value)

    # ------------------------------------------------------------------ #
    # The price of the power the house uses now
    # ------------------------------------------------------------------ #

    def _sell_price_now(self) -> tuple[float, str] | None:
        """(what a sold kWh is worth now, where the price came from): the provider's price, else the price history of the hour
        and weekday. None without either: the sun is never free for lack of a price."""
        try:
            result = price_at(self.get_sell_prices(), self.now())
        except Exception as err:  # noqa: BLE001 - a provider without sell prices
            _LOGGER.debug("No sell price now: %s", err)
            result = None
        if result is not None:
            source = (self.sell_price_cache.get("sources") or {}).get(result[0]) or ("offline" if self.sell_price_cache.get("using_offline_prices") else None)
            return self.sell_value(result[1]), source or "unknown"
        if not self.kwh_avg_prices_db:
            self.load_kwh_prices(None)
        values = ((self.kwh_avg_prices_db or {}).get("history_sell") or {}).get(self.now().hour, {}).get(day_of_week(self.now()), [])
        if not values:
            return None
        return self.sell_value(self.get_price_forecast_value(values)), "database"

    def _publish_price_now(self) -> None:
        """What a kWh the house uses now costs: the share the sun covers at what it could have been sold for, the share the home
        battery covers at the price of the energy in it (loss and wear included) and the rest at the buy price with the refund,
        like the kWh cost price of Cable Juice Planner. Shares of the house consumption of the last planning interval, which has
        every consumer in it (also a car and the ignored consumers): a consumer that starts moves the price towards the buy price."""
        key = "price_now"
        ids = self.config["home"]["entity_ids"]
        house_id = ids["power_consumption_entity_id"]
        if not house_id or not self._reading_w(house_id):
            self._unknown(key, "house_unavailable")
            return
        solar_id = self.config["solar"]["entity_ids"]["production_entity_id"]
        battery_id = ids["powerwall_watt_flow_entity_id"]
        if battery_id and not self._reading_w(battery_id):
            self._unknown(key, "battery_unavailable")
            return
        if self.price_provider is None:
            self._unknown(key, "no_prices")
            return
        slot = price_at(self.get_grid_prices(), self.now())
        if slot is None:
            self._unknown(key, "no_buy_price")
            return
        buy = self.buy_value(slot[1])
        cache = self.grid_price_cache
        source = (cache.get("sources") or {}).get(slot[0]) or ("offline" if cache.get("using_offline_prices") else "unknown")

        start, end = self._live_window()
        values = self.interval_power_values(start, end)
        house = max(values["power_consumption"], 0.0)
        solar = self._solar_w(solar_id, values)
        discharging = values["powerwall_discharging_consumption"] if battery_id else 0.0
        if house > 0.0:
            solar_share = min(solar, house) / house
            battery_share = min(discharging, house - min(solar, house)) / house
        else:
            # nothing used: the price of the next kWh, from the sun when there is a surplus, else bought
            solar_share, battery_share = (1.0 if solar > 0.0 else 0.0), 0.0
        grid_share = max(1.0 - solar_share - battery_share, 0.0)

        sell = battery = None
        price = grid_share * buy
        if solar_share > 1e-9:
            found = self._sell_price_now()
            if found is None:
                self._unknown(key, "no_sell_price")
                return
            sell, sell_source = found
            price += solar_share * sell
            source = f"{source}, sell {sell_source}"
        if battery_share > 1e-9:
            battery = self.get_powerwall_kwh_price()
            price += battery_share * battery
        decimals = price_decimals(self.config) + 1
        self.set_state(key, round(price, decimals))
        for attr, value in (
            ("buy_price", round(buy, decimals)),
            ("sell_price", None if sell is None else round(sell, decimals)),
            ("battery_price", None if battery is None else round(battery, decimals)),
            ("grid_share", round(grid_share * 100, 1)),
            ("solar_share", round(solar_share * 100, 1)),
            ("battery_share", round(battery_share * 100, 1)),
            ("house_kw", round(house / 1000, 2)),
            ("solar_kw", round(solar / 1000, 2)),
            ("source", source),
            ("reason", None),
            ("valid_until", self._live_valid_until()),
        ):
            self.set_attr(key, attr, value)

    # ------------------------------------------------------------------ #
    # The solar surplus for flexible consumers
    # ------------------------------------------------------------------ #

    def _battery_solar_reserve_kw(self) -> float:
        """kW of the surplus the home battery takes first (switch surplus_battery_first): what it can take now, 0 when the action
        does not let it take the sun or it is at its max. level. An unknown level keeps the reserve: a surplus is never made bigger
        for lack of a reading."""
        if not self.is_powerwall_configured() or not self.enabled("surplus_battery_first"):
            return 0.0
        # the action the inverter is sent (a test of the user's automation can hold another than the plan's)
        if (self._published_action or self.last_powerwall_action) in NO_SOLAR_CHARGE_ACTIONS:
            return 0.0
        level = self.get_battery_level_or_none()
        if level is not None and level >= self.config["solar"]["powerwall_battery_level_max"]:
            return 0.0
        return self.charge_rate_kwh(level)

    def _publish_flexible_surplus(self) -> None:
        """kW of solar a flexible consumer can take now without buying power: the solar production minus the house consumption
        (with every consumer in it: a car charging, the ignored consumers, and chargers on their own meter added), minus what the
        home battery takes first. Negative when the house, or the battery first, already takes more than the sun gives. The
        battery's discharging never counts as a surplus."""
        key = "flexible_surplus"
        ids = self.config["home"]["entity_ids"]
        solar_id = self.config["solar"]["entity_ids"]["production_entity_id"]
        if not solar_id:
            self._unknown(key, "no_solar")
            return
        house_id = ids["power_consumption_entity_id"]
        if not house_id or not self._reading_w(house_id):
            self._unknown(key, "house_unavailable")
            return
        # a lost battery reading is 0 W in the averages: with a house meter that leaves the discharging out, the house would
        # look too small and the surplus too big
        battery_id = ids["powerwall_watt_flow_entity_id"]
        if battery_id and not self._reading_w(battery_id):
            self._unknown(key, "battery_unavailable")
            return
        own_meter = unique_entity_ids(self.config["home"].get("own_meter_charger_entity_ids") or [])
        if any(not self._reading_w(entity_id) for entity_id in own_meter):
            self._unknown(key, "charger_unavailable")
            return
        start, end = self._live_window()
        values = self.interval_power_values(start, end)
        house = max(values["power_consumption"], 0.0)
        solar = self._solar_w(solar_id, values)
        own_meter_w = sum(self._own_meter_w(entity_id, start, end) for entity_id in own_meter)
        reserve = self._battery_solar_reserve_kw()
        surplus = (solar - house - own_meter_w) / 1000 - reserve
        self.set_state(key, round(surplus, 2))
        for attr, value in (
            ("solar_kw", round(solar / 1000, 2)),
            ("house_kw", round(house / 1000, 2)),
            ("own_meter_chargers_kw", round(own_meter_w / 1000, 2)),
            ("battery_reserved_kw", round(reserve, 2)),
            ("battery_first", self.is_powerwall_configured() and self.enabled("surplus_battery_first")),
            ("reason", None),
            ("valid_until", self._live_valid_until()),
        ):
            self.set_attr(key, attr, value)
