"""Export stop at negative sell prices (binary sensor export_stop): the pure rules.

BattMind never controls the inverter: the binary sensor says "the export should be stopped now", and the user's automation
follows it. Decided with the user:
 * Off by default (switch export_stop_enabled). On only when the sell price of the price period going on is a REAL published
   price (never a forecast, never one from the price history or the offline prices), a finite number and strictly below the
   user's own threshold (number export_stop_threshold, in the price currency, never scaled). A price that is missing, dropped
   or not a number is off with a reason: never on by a guess.
 * A fixed solar sell price (option production_price, a settlement: a sold kWh is worth the fixed price minus the hourly price,
   engine/pricing.py sell_value()) is never stopped for a negative hourly price: a negative price makes the sale worth MORE.
 * The plan's sale goes first: while the battery sells on purpose (action force_discharge) it is off.
 * The decision is per price period (15 minutes or an hour, as the provider gives it); a period is the shortest stop.
 * A stop is a run of periods in a row that are on. At most export_stop_max_per_day stops start on a local day: once the day has
   that many, a new one does not start (daily_limit) for the rest of the day; the stop going on runs to its end. A run that goes
   on over midnight counts on both days: it is the first stop of the new day (never a free one).
 * Periods next to each other are judged in UTC, so the repeated hour of the autumn change is no gap.

Phase 2 (the plan counting on the stop) is not made: the planner never reads this. Keep decide() pure so it can.
"""
from __future__ import annotations

import datetime
import math
from dataclasses import dataclass

REASON_OFF = "off"  # the switch is off
REASON_FIXED_PRICE = "fixed_price"  # a fixed solar sell price: a negative hourly price makes a sale worth more
REASON_FORCE_DISCHARGE = "force_discharge"  # the battery sells on purpose now
REASON_NO_PRICES = "no_prices"  # no usable sell price for the period going on (none, dropped, not a number, no provider)
REASON_NO_REAL_PRICE = "no_real_price"  # only a forecast or an estimate from the price history
REASON_PRICE_OK = "price_ok"  # the price is not below the threshold
REASON_DAILY_LIMIT = "daily_limit"  # the most stops of the day have started
REASON_STOPPING = "stopping"  # on: stop the export
REASON_ERROR = "error"  # the value could not be calculated
REASONS = (REASON_OFF, REASON_FIXED_PRICE, REASON_FORCE_DISCHARGE, REASON_NO_PRICES, REASON_NO_REAL_PRICE, REASON_PRICE_OK,
           REASON_DAILY_LIMIT, REASON_STOPPING, REASON_ERROR)

# how long the hours with a stop are kept (the solar history and the solar correction leave them out): the 14 days of the
# correction and one more, like its own hours
EXPORT_STOP_KEEP_DAYS = 15


def decide(
    *,
    enabled: bool,
    threshold: float,
    price: float | None,
    is_real: bool,
    fixed_price: bool,
    action: str | None,
    stops_today: int,
    max_stops: int,
    running: bool,
) -> tuple[bool, str]:
    """(on, reason) for the price period going on.

    price: the sell price of the period (what a sold kWh is worth without a fixed price), None when there is none.
    is_real: the price is a real published price of a provider. running: the period before (next to it) was on, or this
    period already was. The checks go in a fixed order, so the reason is always the first that holds."""
    if not enabled:
        return False, REASON_OFF
    if fixed_price:
        return False, REASON_FIXED_PRICE
    if action == "force_discharge":
        return False, REASON_FORCE_DISCHARGE
    if price is None or isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price):
        return False, REASON_NO_PRICES
    if not is_real:
        return False, REASON_NO_REAL_PRICE
    if not price < threshold:
        return False, REASON_PRICE_OK
    if not running and stops_today >= max_stops:
        return False, REASON_DAILY_LIMIT
    return True, REASON_STOPPING


def period_bounds(now: datetime.datetime, grid_minutes: int) -> tuple[datetime.datetime, datetime.datetime]:
    """(start, end) of the price period that holds now on a grid of grid_minutes (a divisor of an hour), naive local times. The fold
    of now is kept, so the start converts to the right pass of a repeated hour."""
    minutes = grid_minutes if isinstance(grid_minutes, int) and 0 < grid_minutes <= 60 and 60 % grid_minutes == 0 else 60
    start = now.replace(minute=now.minute - now.minute % minutes, second=0, microsecond=0)
    hour_end = now.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    return start, min(start + datetime.timedelta(minutes=minutes), hour_end)


@dataclass(frozen=True)
class StopCount:
    """The stops of a local day and the last period that was on (UTC times, so the autumn's repeated hour is no gap)."""

    date: datetime.date | None = None
    stops: int = 0
    last_start: datetime.datetime | None = None
    last_end: datetime.datetime | None = None

    def stops_on(self, day: datetime.date) -> int:
        """The stops that started on day (0 on a new day)."""
        return self.stops if self.date == day else 0

    def running(self, start: datetime.datetime) -> bool:
        """The period from start (UTC) goes on from the last period that was on, or is that period."""
        return start in (self.last_start, self.last_end)

    def on(self, day: datetime.date, start: datetime.datetime, end: datetime.datetime) -> StopCount:
        """The count after the period [start, end) (UTC) of the local day was on: a new stop when it does not go on from the last one,
        and a stop that goes on over midnight is the first of the new day (it stops the export on that day too)."""
        stops = self.stops_on(day) + (0 if self.running(start) and self.date == day else 1)
        return StopCount(day, stops, start, end)

    def as_dict(self) -> dict:
        return {"date": self.date.isoformat() if self.date else None, "stops": self.stops, "last_start": self.last_start, "last_end": self.last_end}


def _utc(value) -> datetime.datetime | None:
    return value.astimezone(datetime.timezone.utc) if isinstance(value, datetime.datetime) and value.tzinfo is not None else None


def clean_count(value) -> StopCount:
    """The stored count (analysis_db["export_stop"]): an old backup has none, a malformed part is dropped (no stop known)."""
    value = value if isinstance(value, dict) else {}
    try:
        day = datetime.date.fromisoformat(value["date"]) if isinstance(value.get("date"), str) else None
    except ValueError:
        day = None
    stops = value.get("stops")
    stops = stops if isinstance(stops, int) and not isinstance(stops, bool) and stops >= 0 and day is not None else 0
    start, end = _utc(value.get("last_start")), _utc(value.get("last_end"))
    if start is None or end is None or end <= start:
        start = end = None
    return StopCount(day, stops, start, end)


def clean_hours(value) -> list[datetime.datetime]:
    """The stored hours with a stop: naive local hour starts, sorted, anything else dropped."""
    if not isinstance(value, list):
        return []
    hours = {
        item for item in value
        if isinstance(item, datetime.datetime) and item.tzinfo is None and item == item.replace(minute=0, second=0, microsecond=0)
    }
    return sorted(hours)
