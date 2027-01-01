"""The constant use of the house (its base load), from the hourly consumption history BattMind keeps anyway.

Pure and display only: the plan never uses it. The consumption is the one the forecast is made from: without the battery's charging and
without the consumers the user has BattMind ignore (a charger, a heat pump). What is not on that list can't be told from the house.

Every night gives the mean of its LOWEST_HOURS lowest hours, and the base load is the median of the nights: a dishwasher or a guest
in some nights does not move it. Too few nights is unknown (None), never 0."""
from __future__ import annotations

import datetime
import math
from statistics import median
from typing import Any

from .helpers import reset_time_to_hour

NIGHT_HOURS = range(6)  # local clock hours 00-05 (at a clock change a night has 5, or keeps one row for the repeated hour)
NIGHTS_LOOKED = 14  # the last nights only: the base load follows what is plugged in now, and a history that has stopped is no figure
NIGHTS_NEEDED = 5
LOWEST_HOURS = 3
# the battery's charging and the ignored consumers are taken off the meter: two sensors that differ by a few percent leave an error of
# the size of the base load itself above this, so the hour is not used
TAKEN_OFF_MAX_W = 500.0
PRICE_DAYS = 30
PRICE_HOURS_NEEDED = 7 * 24  # the mean price of less says nothing about a month
DAYS_PER_YEAR = 365

USE, CHARGING, IGNORED = "power_consumption_without_all_exclusion", "powerwall_charging_consumption", "ignored_consumption"


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _rows(hour_values: Any, key: str) -> list[tuple[datetime.datetime, float]]:
    """The valid rows ([local time, W]) of an hour of the day."""
    rows = hour_values.get(key) if isinstance(hour_values, dict) else None
    found = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, (list, tuple)) and len(row) == 2 and isinstance(row[0], datetime.datetime) and (watts := _number(row[1])) is not None:
            found.append((reset_time_to_hour(row[0]), watts))
    return found


def night_figures(power_values: dict, now: datetime.datetime, charging_taken_off: bool) -> dict[datetime.date, float]:
    """{date: W} of the last nights that have enough usable hours.

    power_values: {hour of the day: {key: [[local time, W], ...]}}, the use without the hours that say nothing about a normal night
    (engine learned_rows()); charging_taken_off: the battery's charging was subtracted from the meter."""
    today = now.date()
    last = today if now.hour > NIGHT_HOURS[-1] else today - datetime.timedelta(days=1)  # the night going on is not over
    nights: dict[datetime.date, list[float]] = {}
    for hour in NIGHT_HOURS:
        values = power_values.get(hour)
        taken_off = [dict(_rows(values, key)) for key in (IGNORED, *((CHARGING,) if charging_taken_off else ()))]
        for stamp, watts in _rows(values, USE):
            if not datetime.timedelta(0) <= last - stamp.date() < datetime.timedelta(days=NIGHTS_LOOKED):
                continue
            if any(stamp not in rows for rows in taken_off):
                continue  # nobody knows what was taken off
            # 0 W is a meter that was not there, or more taken off than it showed: no house uses nothing
            if watts <= 0 or sum(abs(rows[stamp]) for rows in taken_off) > TAKEN_OFF_MAX_W:
                continue
            nights.setdefault(stamp.date(), []).append(watts)
    return {date: sum(sorted(hours)[:LOWEST_HOURS]) / LOWEST_HOURS for date, hours in sorted(nights.items()) if len(hours) >= LOWEST_HOURS}


def mean_price(days: list[dict]) -> tuple[float | None, int]:
    """(the mean buy price per kWh, the hours it is made of) of recorded days. Every hour counts the same, as the base load does."""
    total, hours = 0.0, 0
    for day in days:
        day_sum, day_hours = _number(day.get("price_sum")), _number(day.get("price_hours"))
        if day_sum is not None and day_hours is not None and day_hours > 0:
            total += day_sum
            hours += int(day_hours)
    return (total / hours if hours >= PRICE_HOURS_NEEDED else None), hours


def base_load(nights: dict[datetime.date, float], price: float | None, price_hours: int, price_decimals: int) -> dict[str, Any]:
    """The published figure. Every number is None while it is not known: the kWh with too few nights, the money also without prices."""
    watts = round(median(nights.values())) if len(nights) >= NIGHTS_NEEDED else None
    kwh_day = None if watts is None else watts * 24 / 1000
    result: dict[str, Any] = {
        "w": watts, "nights": len(nights), "nights_needed": NIGHTS_NEEDED, "nights_looked": NIGHTS_LOOKED,
        "price": None if price is None else round(price, price_decimals + 1), "price_hours": price_hours,
        "price_hours_needed": PRICE_HOURS_NEEDED,
    }
    for name, count in (("day", 1.0), ("month", DAYS_PER_YEAR / 12), ("year", float(DAYS_PER_YEAR))):
        kwh = None if kwh_day is None else kwh_day * count
        result[f"kwh_{name}"] = None if kwh is None else round(kwh, 1)
        result[f"cost_{name}"] = None if kwh is None or price is None else round(kwh * price, 2)
    return result
