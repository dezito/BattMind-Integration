"""Plausibility of the battery level sensor: a level the battery cannot have reached is not believed (docs/how-it-works.md).

Each reading is judged in this order:
- a number from -2 to 102 is a reading, clamped to 0-100; anything else, or no number, is a gap (no level);
- an exact 0 from a believed level above LEVEL_ZERO_FROM is held, whatever the time;
- after a believed 0 any reading is believed at once (a recovery, a false first 0, repeated 0 rows);
- otherwise a reading is believed when the power and the size allow the change since the believed level's row, or since the
  level was lost when a gap came between;
- a held reading is shown for the time it is shown: the hold is LEVEL_HOLD_SECONDS of that time. A gap pauses the count. A
  reading keeps the count going, whatever its value, except a change between exact 0 and non-zero, which starts it again. When
  the count is reached, the held reading is believed.
Times are epoch seconds, so a daylight saving change does not move them.
"""
from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass

LEVEL_HOLD_SECONDS = 600.0  # the time a held reading must have been shown before it is believed
LEVEL_RATE_MARGIN = 1.2  # the change the power allows is multiplied by this (the battery side of an AC power, efficiency)
LEVEL_RATE_SLACK = 2.0  # percentage points on top (rounding and coarse steps of the sensor)
LEVEL_LAG_SECONDS = 900.0  # time added to the elapsed time: a level sensor may show a level that is minutes old
LEVEL_CLAMP = 2.0  # readings up to this far outside 0-100 are clamped to 0 or 100; further out there is no level
LEVEL_ZERO_FROM = 5.0  # an exact 0 from a believed level above this is held


@dataclass(frozen=True)
class LevelLimits:
    """The battery size (kWh per 100 %) and the largest charge or discharge power (kW, AC) the level can change by."""

    size_kwh: float = 0.0
    power_kw: float = 0.0

    def allowed_change(self, seconds: float) -> float:
        """Percentage points the level can change in `seconds`; infinite without a usable size and power (nothing is judged)."""
        if not (math.isfinite(self.size_kwh) and self.size_kwh > 0 and math.isfinite(self.power_kw) and self.power_kw > 0):
            return math.inf
        hours = (max(seconds, 0.0) + LEVEL_LAG_SECONDS) / 3600.0
        return 100.0 * self.power_kw * hours / self.size_kwh * LEVEL_RATE_MARGIN + LEVEL_RATE_SLACK


def clamp_level(raw) -> float | None:
    """The level a sensor value stands for (0-100, small overshoots clamped), None when it is no level."""
    if not (isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw)):
        return None
    if raw < -LEVEL_CLAMP or raw > 100.0 + LEVEL_CLAMP:
        return None
    return min(max(float(raw), 0.0), 100.0)


@dataclass
class LevelState:
    value: float | None = None  # the believed level
    ts: float = 0.0  # its row (the first row of its held run when it was held)
    lost_ts: float | None = None  # the first row without a level after it (None: no gap since)
    run_value: float | None = None  # the held reading being shown
    run_start: float = 0.0
    run_shown: float = 0.0  # seconds the held reading has been shown
    run_last: float | None = None  # since when it is shown now (None: the sensor has no level now)


def _believe(state: LevelState, value: float, ts: float) -> None:
    state.value, state.ts, state.lost_ts = value, ts, None
    state.run_value, state.run_last, state.run_shown = None, None, 0.0


def _show(state: LevelState, ts: float) -> None:
    """Counts the time the held reading was shown up to ts (a gap does not count)."""
    if state.run_last is None:
        return
    state.run_shown += max(ts - state.run_last, 0.0)
    state.run_last = None
    if state.run_shown >= LEVEL_HOLD_SECONDS:
        _believe(state, state.run_value, state.run_start)


def _gap(state: LevelState, ts: float) -> None:
    _show(state, ts)
    if state.value is not None and state.lost_ts is None:
        state.lost_ts = ts


def feed(state: LevelState, raw: float, value: float, ts: float, limits: LevelLimits) -> bool:
    """Judge one reading with a level (raw as the sensor gave it, value clamped) at ts. True when it is held: the believed level
    stays state.value. The state is updated."""
    _show(state, ts)
    if state.value is None or state.value == 0.0:
        _believe(state, value, ts)
        return False
    if value == 0.0 and state.value > LEVEL_ZERO_FROM:
        held = True
    else:
        since = state.lost_ts if state.lost_ts is not None else state.ts
        held = abs(value - state.value) > limits.allowed_change(max(ts - since, 0.0))
    if not held:
        _believe(state, value, ts)
        return False
    # the count runs over all held readings, whatever their values; only a change between exact 0 and non-zero starts it again
    if state.run_value is None or (state.run_value == 0.0) != (value == 0.0):
        state.run_start, state.run_shown = ts, 0.0
    state.run_value, state.run_last = value, ts
    return True


def scan_levels(rows: list, limits: LevelLimits) -> tuple[list, LevelState]:
    """The buffer rows (epoch ts, value) judged in order: the believed level after each row (None before the first one),
    and the state at the end."""
    state = LevelState()
    levels = []
    for ts, raw in rows:
        value = clamp_level(raw)
        if value is None:
            _gap(state, float(ts))
        else:
            feed(state, float(raw), value, float(ts), limits)
        levels.append(state.value)
    return levels, state


def live_level(state: LevelState, raw, now_ts: float, limits: LevelLimits) -> tuple[float | None, bool, float | None]:
    """(the level to use, held, the time the believed level was lost) for the sensor's reading now, judged after the history in
    state (state itself is not changed). No level for a reading that is none."""
    value = clamp_level(raw)
    if value is None:
        return None, False, None
    probe = dataclasses.replace(state)
    held = feed(probe, float(raw), value, now_ts, limits)
    return probe.value, held, probe.lost_ts
