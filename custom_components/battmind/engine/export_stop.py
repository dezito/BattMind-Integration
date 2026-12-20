"""Export stop at negative sell prices (binary sensor export_stop): the engine part. The rules are in utils/export_stop.py.

Published with the values for other consumers after every charge_if_needed (engine/live_values.py), in its own try, and never
part of the plan: the planner does not read it and its settings are left out of plan_inputs_hash (LIVE_SETTINGS). The price is
read from the price provider itself (only its prices, with their real/forecast label: never the price history or the offline
prices). How long the value counts is published with it (period_end, valid_until), and the entity enforces it: a job that fails
or comes late never leaves an old "on" standing (binary_sensor.py).

The count of the day's stops and the hours with a stop are kept in analysis_db["export_stop"], so a restart can not reset them
(they are in BattMind's own backup with the rest of the analysis database). While the export is stopped the sun is cut on
purpose: those hours are left out of the solar history (hour_end) and the solar forecast correction (engine/solar_correction.py).
"""
from __future__ import annotations

import datetime
import logging
import math

from ..const import EXPORT_STOP_KEY, price_decimals
from ..prices.intervals import price_grid_minutes
from ..utils.export_stop import EXPORT_STOP_KEEP_DAYS, StopCount, clean_count, clean_hours, decide, period_bounds
from ..utils.helpers import reset_time_to_hour, start_of_day

_LOGGER = logging.getLogger(__name__)

DB_KEY = "export_stop"
EXPORT_STOP_MAX_PER_DAY = 24  # the limits of the number export_stop_max_per_day
EXPORT_STOP_MIN_PER_DAY = 1


def clean_export_stop(value) -> dict:
    """analysis_db["export_stop"] as it is stored: the count and the hours, a malformed part dropped."""
    hours = value.get("hours") if isinstance(value, dict) else None
    return {**clean_count(value).as_dict(), "hours": clean_hours(hours)}


class ExportStop:
    """The binary sensor export_stop and the hours it kept out of the solar measuring."""

    def _export_stop_data(self) -> tuple[StopCount, list[datetime.datetime]]:
        data = self.analysis_db.get(DB_KEY)
        return clean_count(data), clean_hours(data.get("hours") if isinstance(data, dict) else None)

    def _export_stop_utc(self, moment: datetime.datetime) -> datetime.datetime:
        """A naive local time in UTC (its fold picks the pass of a repeated hour)."""
        tz = self._snap.tz if self._snap else None
        return moment.replace(tzinfo=tz).astimezone(datetime.timezone.utc) if tz else moment.replace(tzinfo=datetime.timezone.utc)

    def _export_stop_period(self) -> tuple[datetime.datetime, datetime.datetime, float | None, bool]:
        """(start, end, sell price, real) of the sell price period going on, from the provider's own prices: a slot the provider
        has no price for is no price (never the slot before it, which price_at() would give)."""
        provider = self.price_provider
        prices = provider.get_sell_prices() if provider is not None else {}
        start, end = period_bounds(self.now(), price_grid_minutes(prices) if prices else 60)
        if provider is not None and any(getattr(each, "sells_nothing", False) for each in provider.providers):
            # Octopus without an export tariff: the sell price is made up (0, less the sell fee) in every hour, it is no published price
            return start, end, None, False
        price = prices.get(start) if prices else None
        if price is None:
            return start, end, None, False
        return start, end, price, str(provider.price_source(start, sell_prices=True)).endswith(":real")

    def _publish_export_stop(self) -> None:
        key = EXPORT_STOP_KEY
        now = self.now()
        today = now.date()
        start, end, price, real = self._export_stop_period()
        start_utc = self._export_stop_utc(start)
        end_utc = start_utc + (end - start)
        count, hours = self._export_stop_data()
        max_stops = int(min(max(round(self.number("export_stop_max_per_day")), EXPORT_STOP_MIN_PER_DAY), EXPORT_STOP_MAX_PER_DAY))
        threshold = self.number("export_stop_threshold")  # the user's own amount in the price currency: never scaled
        on, reason = decide(
            enabled=self.enabled("export_stop_enabled"),
            threshold=threshold,
            price=price,
            is_real=real,
            # a fixed solar sell price (sell_value(): fixed - hourly price): a negative hourly price makes a sale worth more
            fixed_price=self.config["solar"]["production_price"] != -1.0,
            # the action the inverter is sent (a test of the user's automation can hold another than the plan's)
            action=self._published_action or self.last_powerwall_action,
            stops_today=count.stops_on(today),
            max_stops=max_stops,
            running=count.running(start_utc),
        )
        if on:
            count = count.on(today, start_utc, end_utc)
            first = start_of_day(now) - datetime.timedelta(days=EXPORT_STOP_KEEP_DAYS)
            hours = sorted({hour for hour in (*hours, reset_time_to_hour(start)) if hour >= first})
            stored = {**count.as_dict(), "hours": hours}
            if stored != self.analysis_db.get(DB_KEY):
                self.analysis_db[DB_KEY] = stored
                self.mark_dirty("analysis")
        tz = self._snap.tz if self._snap else None
        decimals = price_decimals(self.config) + 1
        finite = isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price)
        self.set_state(key, on)
        for attr, value in (
            ("reason", reason),
            ("sell_price", round(price, decimals) if finite else None),
            ("threshold", threshold),
            ("stops_today", count.stops_on(today)),
            ("max_stops", max_stops),
            # the entity is off from here on until a new job says more (the next period is judged on its own)
            ("period_end", (end_utc.astimezone(tz) if tz else end_utc).isoformat(timespec="minutes")),
            ("valid_until", self._live_valid_until()),
        ):
            self.set_attr(key, attr, value)

    def export_stop_hour(self, hour_start: datetime.datetime) -> bool:
        """The export was stopped in a part of the clock hour from hour_start: its solar production was cut on purpose."""
        _count, hours = self._export_stop_data()
        return reset_time_to_hour(hour_start.replace(tzinfo=None)) in set(hours)
