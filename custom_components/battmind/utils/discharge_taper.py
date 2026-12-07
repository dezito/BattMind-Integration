"""Discharging power that falls at a low battery level, measured from the battery's own power and level.

The other direction of utils/taper.py. Many batteries discharge slower when they are nearly empty; the plan used to expect the
full discharge power down to the minimum level, which promises a sale or a house hour more energy than the battery gives. Every
measurement of the efficiency (utils/efficiency.py: between two changes of the battery level, with the AC energy of the battery
power sensor in that time) also tells the average AC power at a battery level. Measurements are kept per band of TAPER_BAND %
of the battery level; a band tapers when the power the battery reached in it is clearly below the best band's.

Conservative on purpose (slow learning is a user decision):
 * only measurements from hours that proved a forced discharge are kept (engine/analysis/recording.py, plan_check: the action
   held 3/4 of the hour and the battery gave more than the house used). There the battery, not the house, sets the power. In
   a normal hour it covers the house and is as slow as the house uses;
 * one value per band and day: the 90th percentile of the day's measurements, so one sale that was limited (an export limit, a
   planned part of an hour) does not count as the battery's pace;
 * the power of a band is an exponential moving average of its day values (DISCHARGE_EMA_ALPHA), so it follows a battery that
   changes over the years, and a band needs DISCHARGE_MIN_MEASUREMENTS measurements from DISCHARGE_MIN_DAYS days;
 * a cap is only learned relative to the best band that has enough: a constant limit (inverter, export, setpoint) lowers every
   band alike and is never taken for a taper, and a battery that is only ever discharged slowly keeps the configured power;
 * below the lowest band with enough measurements the trend of the bands that taper (at least DISCHARGE_TREND_MIN_BANDS, falling
   to the lower levels) gives an estimate: never faster than the band above it, never above the configured power and never
   below DISCHARGE_MIN_SHARE of it. A band's own measurements replace the estimate as soon as it has enough.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from .taper import TAPER_BAND, TAPER_KEEP, TAPER_PERCENTILE, TAPER_RATIO, _percentile, band_of

DischargeCaps = tuple[tuple[int, float], ...]  # ((band start %, cap kW), ...) of the bands that taper, sorted

DISCHARGE_MIN_MEASUREMENTS = 6  # measurements before a band is judged
DISCHARGE_MIN_DAYS = 3  # different days they come from
DISCHARGE_EMA_ALPHA = 0.3  # weight of the newest day value
DISCHARGE_DAY_FULL = 3  # measurements a day needs for its full weight (fewer weigh less)
DISCHARGE_DAY_MIN = 2  # a day with fewer measurements in a band is no day of it (one stray measurement, e.g. the end of a sale)
DISCHARGE_TREND_MIN_BANDS = 2  # bands that taper (judged) before the trend estimates the bands below them
DISCHARGE_MIN_SHARE = 0.1  # an estimate is never below this part of the configured power


def add_discharge_measurement(database: dict, start_level: float, end_level: float, ac_kwh: float, seconds: float, day: int) -> None:
    """A discharging measurement (the average AC power between two battery levels) in the band of its middle level.

    ac_kwh: the AC energy the battery gave (positive). day: any whole number that changes with the calendar day (the epoch day).
    """
    if seconds <= 0 or ac_kwh <= 0 or not all(math.isfinite(value) for value in (start_level, end_level, ac_kwh, seconds)):
        return
    power = round(ac_kwh * 3_600_000.0 / seconds / 10.0) * 10  # W, to 10 W
    rows = database.setdefault("discharging", {}).setdefault(str(band_of((start_level + end_level) / 2.0)), [])
    rows.append([power, int(day)])
    del rows[:-TAPER_KEEP]


def discharge_band_powers(database: Any) -> dict[int, dict]:
    """Every band with days of measurements: {band: {"power": W (EMA of the day values; a day with fewer than
    DISCHARGE_DAY_MIN measurements in the band does not count, one with fewer than DISCHARGE_DAY_FULL weighs less), "n":
    measurements, "days": the days that count, "judged": enough}}."""
    result: dict[int, dict] = {}
    table = (database or {}).get("discharging") if isinstance(database, Mapping) else None
    for key, rows in (table or {}).items() if isinstance(table, Mapping) else ():
        try:
            band = int(key)
            by_day: dict[int, list[float]] = {}
            for row in rows:
                power = float(row[0])
                if power > 0 and math.isfinite(power):
                    by_day.setdefault(int(row[1]), []).append(power)
        except (TypeError, ValueError, IndexError):
            continue
        count = sum(len(values) for values in by_day.values())
        by_day = {day: values for day, values in by_day.items() if len(values) >= DISCHARGE_DAY_MIN}
        if not by_day:
            continue
        ema = None
        for day in sorted(by_day):
            value = _percentile(by_day[day], TAPER_PERCENTILE)
            weight = DISCHARGE_EMA_ALPHA * min(len(by_day[day]) / DISCHARGE_DAY_FULL, 1.0)
            ema = value if ema is None else weight * value + (1.0 - weight) * ema
        result[band] = {
            "power": ema,
            "n": count,
            "days": len(by_day),
            "judged": count >= DISCHARGE_MIN_MEASUREMENTS and len(by_day) >= DISCHARGE_MIN_DAYS,
        }
    return result


def discharge_bands(database: Any, max_kw: float) -> list[dict]:
    """The bands the plan counts on, lowest first: {"band", "cap" (kW), "estimated"}. Only bands that taper (measured, or
    estimated from the trend below the lowest measured band). Empty without two judged bands, one of them clearly faster."""
    bands = {band: row for band, row in discharge_band_powers(database).items() if row["judged"]}
    if len(bands) < 2 or max_kw <= 0:
        return []
    best = max(row["power"] for row in bands.values())
    measured = {band: min(row["power"] / 1000.0, max_kw) for band, row in bands.items() if row["power"] < TAPER_RATIO * best}
    result = {band: {"band": band, "cap": cap, "estimated": False} for band, cap in measured.items() if cap > 0}

    # the trend of the bands that taper, for the bands below the lowest judged one (only when that one tapers itself: a
    # lower band measured at full power says the taper does not go on down)
    lowest = min(bands)
    points = sorted((band + TAPER_BAND / 2.0, cap) for band, cap in measured.items())
    if len(points) >= DISCHARGE_TREND_MIN_BANDS and lowest > 0 and lowest in measured:
        mean_x = sum(x for x, _ in points) / len(points)
        mean_y = sum(y for _, y in points) / len(points)
        spread = sum((x - mean_x) ** 2 for x, _ in points)
        slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / spread if spread > 0 else 0.0
        if slope > 0:  # slower towards the lower levels
            above = measured[lowest]
            floor = DISCHARGE_MIN_SHARE * max_kw
            for band in range(lowest - TAPER_BAND, -1, -TAPER_BAND):
                estimate = mean_y + slope * (band + TAPER_BAND / 2.0 - mean_x)
                cap = min(max(estimate, floor), above, max_kw)
                result[band] = {"band": band, "cap": cap, "estimated": True}
                above = cap
    return [{**row, "cap": round(row["cap"], 3)} for _, row in sorted(result.items())]


def discharge_caps(database: Any, max_kw: float) -> DischargeCaps:
    """((band start %, cap kW), ...) the plan may count on, at most max_kw (measured and estimated bands alike)."""
    return tuple((row["band"], row["cap"]) for row in discharge_bands(database, max_kw))


def discharge_energy_kwh(
    caps: Sequence[tuple[int, float]], level: float, hours: float, max_kw: float, kwh_per_percent: float, efficiency: float
) -> float:
    """AC kWh the battery can give in `hours` (an hour, or the part of it that is left) that start at `level` (%).

    The battery discharges at the cap of the band its level is in, so the hour is walked down through the bands: the full power
    (max_kw) where there is no cap, less where it tapers. Never above max_kw * hours. Without caps that is exactly
    max_kw * hours: the plan is what it was. It is the most the battery could give: how much it does give (the house, the
    planned sale, the minimum level) is the caller's.
    kwh_per_percent: battery kWh per % of level; efficiency: share of the battery's energy that comes out as AC.
    """
    if not caps or hours <= 0:
        return max_kw * max(hours, 0.0)
    by_band = dict(caps)
    energy, remaining, current = 0.0, hours, min(max(level, 0.0), 100.0)
    while remaining > 1e-9 and current > 1e-9:
        band = band_of(current - 1e-9)  # at exactly a band start the level is leaving the band below
        rate = min(max_kw, by_band.get(band, max_kw))
        if rate <= 0:
            break
        room_ac = (current - band) * kwh_per_percent * efficiency
        time_needed = room_ac / rate
        if time_needed >= remaining:
            energy += rate * remaining
            break
        energy += room_ac
        remaining -= time_needed
        current = float(band)
    return energy
