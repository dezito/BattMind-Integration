"""The standby use of the battery system, measured from the battery's own power and level (always measured and shown; the plan
counts on it only with the switch standby_drain_in_plan, engine/battery.py standby_in_plan()).

It is measured where little else can hide in it: the battery rests at its minimum level (the configured one), the level has
stood still for STANDBY_SETTLE_SECONDS (the edges of a rest are left out: the last of a discharge for the house, or a solar
trickle, that the level does not show yet), and the battery's power sensor still shows a steady draw (its held values differ
at most STANDBY_MAX_SPREAD_W: a house that is still supplied varies). A window is an unbroken stretch of that of at least
STANDBY_MIN_SECONDS (at most STANDBY_MAX_SECONDS: a long rest gives more windows); its power is the average of the held watts.
Under STANDBY_MIN_W there is no draw to measure; above STANDBY_MAX_W it is not standby (a mode, a charge or a discharge the
level does not show yet).

The sign is kept: positive is into the battery system (the sensor's charging direction), negative is out of it. Which one a
system shows depends on where its sensor sits, and whether the use is already in the house consumption depends on that too, so
the plan only counts on a figure into the battery system, and only when the user switches it on.

Each local day gives one value (the median of its windows) and the figure is a moving average of the days that follows the
newest ones. Timestamps are epoch seconds, so time zones and daylight saving time only matter for which day a window is on (the
caller's day_of()).
"""
from __future__ import annotations

import bisect
import math
import statistics
from collections.abc import Callable, Mapping
from typing import Any

STANDBY_MIN_SECONDS = 1800.0     # a window must last this long
STANDBY_MAX_SECONDS = 3 * 3600.0  # a longer rest is cut into windows of this length
STANDBY_LEVEL_TOLERANCE = 0.5    # % from the minimum level that still counts as at the minimum (a level in whole percent)
STANDBY_SETTLE_SECONDS = 900.0   # the level must have stood still this long before a window starts
STANDBY_MAX_SPREAD_W = 30.0      # the held watts of a window may differ at most this much
STANDBY_MIN_W = 5.0              # an average draw under this is no draw
STANDBY_MAX_W = 150.0            # an average above this is not standby
STANDBY_MIN_DAYS = 3             # days before the figure is judged
STANDBY_MIN_WINDOWS = 6          # windows before the figure is judged
STANDBY_EMA_ALPHA = 0.3          # weight of the newest day
STANDBY_KEEP_DAYS = 60           # days kept
STANDBY_KEEP_PER_DAY = 24        # windows kept per day


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _held(rows: list, keys: list[float], time: float) -> float | None:
    """The value a step-held sensor has at time (None before its first row or while it is unknown)."""
    index = bisect.bisect_right(keys, time) - 1
    return _number(rows[index][1]) if index >= 0 else None


def _level_since(levels: list, keys: list[float]) -> list[float]:
    """Per level row: when the level got the value it has there (the first row of its run of equal values). One pass: a level
    that stands still can have many rows of the same value."""
    since: list[float] = []
    for index, row in enumerate(levels):
        same = index > 0 and _number(row[1]) is not None and _number(row[1]) == _number(levels[index - 1][1])
        since.append(since[-1] if same else keys[index])
    return since


def measure_standby(
    flow: list, levels: list, start: float, end: float, factor: float, positive_is_charging: bool, level_min: float
) -> tuple[list[tuple[float, float, float]], float]:
    """The standby windows (start, end, W: positive into the battery system) between start and end, and the time measured until.

    flow and levels are the sorted (epoch, value|None) rows of the battery power (factor converts it to W) and the battery level
    (%); the values are held between rows, so a level that stands still (no new rows) is no gap. A window still open at end is
    closed there when it is long enough; a shorter one is measured whole the next time (until is its start)."""
    flow_keys = [row[0] for row in flow]
    level_keys = [row[0] for row in levels]
    level_since = _level_since(levels, level_keys)
    sign = 1.0 if positive_is_charging else -1.0
    settled = (t + STANDBY_SETTLE_SECONDS for t in level_keys)
    times = sorted({
        start, end, *(t for t in flow_keys if start < t < end), *(t for t in level_keys if start < t < end),
        *(t for t in settled if start < t < end),
    })
    windows: list[tuple[float, float, float]] = []
    run_start: float | None = None
    run_level: float | None = None
    energy = 0.0  # W x s, positive into the battery system
    lowest = highest = 0.0  # the held watts of the run

    def close(at: float) -> None:
        nonlocal run_start, run_level, energy
        if run_start is not None and at - run_start >= STANDBY_MIN_SECONDS and highest - lowest <= STANDBY_MAX_SPREAD_W:
            watt = energy / (at - run_start)
            if STANDBY_MIN_W <= abs(watt) <= STANDBY_MAX_W:
                windows.append((run_start, at, watt))
        run_start, run_level, energy = None, None, 0.0

    for time, next_time in zip(times, times[1:]):
        level = _held(levels, level_keys, time)
        watt = _held(flow, flow_keys, time)
        resting = (
            level is not None and watt is not None and abs(level - level_min) <= STANDBY_LEVEL_TOLERANCE
            and time >= level_since[bisect.bisect_right(level_keys, time) - 1] + STANDBY_SETTLE_SECONDS
        )
        if run_start is not None and (not resting or level != run_level):
            close(time)
        if not resting:
            continue
        held = sign * watt * factor
        if run_start is None:
            run_start, run_level, lowest, highest = time, level, held, held
        lowest, highest = min(lowest, held), max(highest, held)
        while time < next_time:
            step_end = min(next_time, run_start + STANDBY_MAX_SECONDS)
            energy += sign * watt * factor * (step_end - time)
            time = step_end
            if time >= run_start + STANDBY_MAX_SECONDS:
                close(time)
                run_start, run_level, lowest, highest = time, level, held, held
    if run_start is not None:
        if end - run_start >= STANDBY_MIN_SECONDS:
            close(end)
            return windows, end
        return windows, run_start
    return windows, end


def clean_standby(value: Any) -> dict:
    """The stored measurements as {"sensors": list | None, "until": seconds, "days": {"<ordinal>": [W, ...]}}; whatever is
    malformed is dropped (a broken entry never stops the analysis)."""
    value = value if isinstance(value, Mapping) else {}
    stored = value.get("days") if isinstance(value.get("days"), Mapping) else {}
    days: dict[str, list[float]] = {}
    for key in sorted((key for key in stored if isinstance(key, str) and key.isdigit()), key=int)[-STANDBY_KEEP_DAYS:]:
        rows = stored[key]
        if isinstance(rows, list):
            values = [number for number in (_number(row) for row in rows) if number is not None]
            if values:
                days[key] = values[-STANDBY_KEEP_PER_DAY:]
    sensors = value.get("sensors")
    return {
        "sensors": list(sensors) if isinstance(sensors, list) else None,
        "until": _number(value.get("until")) or 0.0,
        "days": days,
    }


def add_standby_windows(database: dict, windows: list[tuple[float, float, float]], day_of: Callable[[float], int]) -> None:
    """Add windows to the day they are on (day_of(epoch) gives the local day's ordinal; the middle of the window decides)."""
    days = database.setdefault("days", {})
    for start, end, watt in windows:
        key = str(day_of((start + end) / 2.0))
        days[key] = [*days.get(key, []), round(float(watt), 1)][-STANDBY_KEEP_PER_DAY:]
    for key in sorted(days, key=int)[:-STANDBY_KEEP_DAYS]:
        del days[key]


def standby_power(database: Mapping) -> dict:
    """{"w": the moving average of the days' medians (W, positive into the battery system) | None, "direction": "in" | "out" | None,
    "days", "windows", "judged": enough days and windows to be shown as measured}."""
    days = database.get("days") or {}
    keys = sorted(days, key=int)
    count = sum(len(days[key]) for key in keys)
    if not keys:
        return {"w": None, "direction": None, "days": 0, "windows": 0, "judged": False}
    average: float | None = None
    for key in keys:
        value = statistics.median(days[key])
        average = value if average is None else STANDBY_EMA_ALPHA * value + (1.0 - STANDBY_EMA_ALPHA) * average
    return {
        "w": round(average, 1),
        "direction": "in" if average >= 0 else "out",
        "days": len(keys),
        "windows": count,
        "judged": len(keys) >= STANDBY_MIN_DAYS and count >= STANDBY_MIN_WINDOWS,
    }
