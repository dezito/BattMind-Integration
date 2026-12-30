"""Window calculations on buffered recorder data.

The PyScript version asked the recorder for every window it needed (70+ queries per
planning run, running on the event loop). The integration keeps a rolling buffer of
states and hourly statistics per entity instead, and this module reproduces the old
``history.get_values`` / ``history.get_average_value`` interface from those buffers:

* short term: states inside the window plus the state at the window start, sampled at
  100 points with every state held until the next change (``include_start_time_state=True``).
  The PyScript version drew lines between the rows (``np.interp``), which is wrong for a
  sensor that only writes a row when it changes: a flow that jumps between 0 and 5000 W
  got ramps over the quiet minutes and its energy was several times too high.
* long term: hourly mean statistics for the window, interpolated to 100 points
* average = mean of both point sets

All functions are pure and run in the worker thread.
"""
from __future__ import annotations

import bisect
import datetime
import math
from typing import Any, Iterable

from .level_guard import scan_levels

NUM_POINTS = 100

_POWER_FACTORS_TO_W = {
    "mW": 0.001,
    "W": 1.0,
    "kW": 1000.0,
    "MW": 1000000.0,
    "GW": 1000000000.0,
}


def charge_shares(data: dict) -> tuple[float, float]:
    """(grid share, solar share) of what the battery charged, from the average power (W) of power_values(): the house
    always takes first (user decision: all of it, also a car and other consumers the forecast ignores), what is left of the
    sun goes into the battery, and the rest of the charge comes from the grid. (0, 0) without a charge. The one rule for
    the booking, the battery price and the kWh charged from the sun.
    """
    charged = data["powerwall_charging_consumption"]
    if charged <= 0.0:
        return 0.0, 0.0
    # the house never below 0: a reading that lags behind the charge must not count grid power as sun
    left_of_the_sun = max(data["solar_production"] - max(data["power_consumption"], 0.0), 0.0)
    solar_share = min(left_of_the_sun, charged) / charged
    return 1.0 - solar_share, solar_share


def unique_entity_ids(entity_ids: Iterable[str | None] | None) -> list[str]:
    """The entity ids in order, without empty values and repeats (a sensor listed twice is counted once)."""
    return list(dict.fromkeys(entity_id for entity_id in entity_ids or [] if entity_id))


def power_unit_known(unit: Any) -> bool:
    """Whether unit_factor_to_w reads the unit as the size it has: no unit (read as W) or one of the power units.

    A unit that is not text (a number, a list) is not known: it is never read as a size."""
    if not unit:
        return True
    return isinstance(unit, str) and unit.replace("h", "") in _POWER_FACTORS_TO_W


def unit_factor_to_w(unit: str | None) -> float:
    """Factor converting a power unit (kWh is treated as kW like power_convert) to W."""
    if not unit:
        return 1.0
    return _POWER_FACTORS_TO_W.get(unit.replace("h", ""), 1.0)


def _hold(points: list[tuple[float, float | None]], start_ts: float, end_ts: float, num: int = NUM_POINTS) -> list[float]:
    """The state at num evenly spaced times from start_ts to end_ts, each state held until the next one.

    A sensor writes a row only when its state changes, so a state is valid until the next row (not a
    point of a curve to draw a line through). points: sorted (ts, value|None); None is a state that
    is no number (unavailable, nan ...): it ends the hold of the value before it, and the times it
    covers give no value, so an average counts only the time that is known. Before the first row the
    first value is held back (a window that starts before the buffer).
    """
    if not points:
        return []
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    out = []
    span = end_ts - start_ts
    for i in range(num):
        x = start_ts + span * i / (num - 1) if num > 1 else start_ts
        j = max(bisect.bisect_right(xs, x) - 1, 0)
        value = ys[j]
        if value is not None:
            out.append(value)
    return out


def _interp(points: list[tuple[float, float]], start_ts: float, end_ts: float, num: int = NUM_POINTS) -> list[float]:
    """numpy.interp(linspace(start, end, num), xs, ys) without numpy."""
    if not points:
        return []
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    out = []
    span = end_ts - start_ts
    last = len(xs) - 1
    for i in range(num):
        x = start_ts + span * i / (num - 1) if num > 1 else start_ts
        if x <= xs[0]:
            out.append(ys[0])
            continue
        if x >= xs[last]:
            out.append(ys[last])
            continue
        j = bisect.bisect_right(xs, x) - 1
        x0, x1 = xs[j], xs[j + 1]
        y0, y1 = ys[j], ys[j + 1]
        out.append(y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0))
    return out


class WindowCalculator:
    """Calculate window values from state/statistics buffers.

    buffers:    entity_id -> sorted list of (epoch_ts, float|None)
    statistics: entity_id -> sorted list of (hour_start_epoch_ts, mean)
    units:      entity_id -> unit_of_measurement
    """

    def __init__(self, buffers, statistics, units, tz) -> None:
        self.buffers = buffers or {}
        self.statistics = statistics or {}
        self.units = units or {}
        self.tz = tz
        self._key_cache: dict[tuple[str, str], list[float]] = {}

    def _keys(self, kind: str, entity_id: str, rows: list) -> list[float]:
        cache_key = (kind, entity_id)
        keys = self._key_cache.get(cache_key)
        if keys is None:
            keys = [r[0] for r in rows]
            self._key_cache[cache_key] = keys
        return keys

    def _ts(self, naive: datetime.datetime) -> float:
        return naive.replace(tzinfo=self.tz).timestamp()

    def _short_points(self, entity_id: str, start_ts: float, end_ts: float) -> list[tuple[float, float | None]]:
        rows = self.buffers.get(entity_id)
        if not rows:
            return []
        keys = self._keys("short", entity_id, rows)
        # state at the window start (latest row at or before start) placed at start,
        # followed by every row strictly inside the window; a state that is no (finite)
        # number stays as None: it ends the hold of the value before it (see _hold)
        lo = bisect.bisect_right(keys, start_ts)
        hi = bisect.bisect_left(keys, end_ts)
        points: dict[float, float | None] = {}
        if lo > 0:
            points[start_ts] = rows[lo - 1][1]
        for ts, value in rows[lo:hi]:
            points[ts] = value
        return sorted(
            (ts, v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None)
            for ts, v in points.items()
        )

    def short_values(self, entity_id: str, start: datetime.datetime, end: datetime.datetime) -> list[float]:
        """The states of the window at up to 100 points (history.get_values(float_type=True, convert_to='W')).

        Each state is held until the next change, so the mean of the values is the time weighted mean
        of the window to within one point (a flow that is 5 kW for 30 s and 0 W for the rest of the hour
        is 42 W on average: 0 or 50 W with the points 36 s apart, never a line through the rows). Fewer
        than 100 values when the sensor was lost for part of the window; none when it never had a number.
        """
        if not entity_id:
            return []
        start, end = min(start, end), max(start, end)
        start_ts, end_ts = self._ts(start), self._ts(end)
        factor = unit_factor_to_w(self.units.get(entity_id))
        return [v * factor for v in _hold(self._short_points(entity_id, start_ts, end_ts), start_ts, end_ts)]

    def long_values(self, entity_id: str, start: datetime.datetime, end: datetime.datetime) -> list[float]:
        """Equivalent of history.get_longterm_values(state_type='mean', convert_to='W')."""
        rows = self.statistics.get(entity_id)
        if not entity_id or not rows:
            return []
        start, end = min(start, end), max(start, end)
        window_start = start.replace(minute=0, second=0, microsecond=0)
        window_end = end.replace(minute=0, second=0, microsecond=0)
        if window_start == window_end:
            window_end = window_start + datetime.timedelta(hours=1)
        start_ts, end_ts = self._ts(window_start), self._ts(window_end)
        keys = self._keys("long", entity_id, rows)
        lo = bisect.bisect_left(keys, start_ts)
        hi = bisect.bisect_left(keys, end_ts)
        points = [(ts, v) for ts, v in rows[lo:hi] if v is not None]
        factor = unit_factor_to_w(self.units.get(entity_id))
        return [v * factor for v in _interp(points, start_ts, end_ts)]

    def average(self, entity_id: str, start: datetime.datetime, end: datetime.datetime, error_state=0.0, short_only: bool = False):
        """Equivalent of history.get_average_value(convert_to='W').

        short_only: the raw states alone, for a part of an hour: the hourly statistics would pull it towards the mean of the
        whole hour.
        """
        if not entity_id:
            return error_state
        values = self.short_values(entity_id, start, end) + ([] if short_only else self.long_values(entity_id, start, end))
        if not values:
            return error_state
        return sum(values) / len(values)

    def level_scan(self, entity_id: str, limits):
        """(levels, state) of level_guard.scan_levels for the buffer of a battery level sensor: the believed level after each
        row, and the state at the end. Kept until the buffer changes (buffers are replaced by merge_rows, never edited in
        place, so the same list with the same length and last row is the same buffer)."""
        rows = self.buffers.get(entity_id) or []
        memo = self.__dict__.setdefault("_level_memo", {})
        last = rows[-1] if rows else None
        hit = memo.get((entity_id, limits))
        # the list itself is kept in the memo, so its id cannot be reused by another buffer
        if hit is None or hit[0] is not rows or hit[1] != len(rows) or hit[2] != last:
            hit = (rows, len(rows), last, *scan_levels(rows, limits))
            memo[(entity_id, limits)] = hit
        return hit[3], hit[4]

    def last_numeric(self, entity_id: str, not_lost_before: datetime.datetime | None = None, limits=None):
        """The last finite number recorded for the entity (with limits: the believed battery level, see level_guard).

        not_lost_before: the number only counts if the sensor stopped giving numbers at or after this time (the first row
        without a number after it, e.g. "unavailable"). A level that never changed has an old row but is still the level."""
        rows = self.buffers.get(entity_id) or []
        if limits is not None:
            _levels, state = self.level_scan(entity_id, limits)
            if state.value is None:
                return None
            base = state.lost_ts if state.lost_ts is not None else state.ts
            if not_lost_before is not None and base < self._ts(not_lost_before):
                return None
            return state.value
        found = None
        for index in range(len(rows) - 1, -1, -1):
            value = rows[index][1]
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                found = index
                break
        if found is None:
            return None
        if not_lost_before is not None:
            lost_ts = rows[found + 1][0] if found + 1 < len(rows) else rows[found][0]
            if lost_ts < self._ts(not_lost_before):
                return None
        return rows[found][1]


def merge_rows(existing: list, new_rows: Iterable) -> list:
    """Merge rows (ts, value) keeping sort order and dropping duplicate timestamps."""
    merged = {ts: value for ts, value in existing}
    for ts, value in new_rows:
        merged[ts] = value
    return sorted(merged.items())
