"""export_stop_not_working: the export stop is on, but the meter still sees the export (management/health_checks.py).

The export stop is the user's automation (blueprints/export_stop.yaml) that stops the export while the binary sensor
export_stop is on, and repeats the stop every few minutes. When the export measured by the user's own power sensor stays
above the export limit for GRACE while the sensor is on, the stop does not work and the repair is raised. Information
only: BattMind never changes the inverter.

The rules are a pure function of the states and of the time kept by ExportWatch. Nothing is saved: after a restart the
time starts again, so a stale time never raises the repair."""
from __future__ import annotations

import datetime
import math

GRACE = datetime.timedelta(minutes=15)
# a stop that is off for no longer than this keeps the timings (the price period changes switch it off for seconds)
OFF_KEEP = datetime.timedelta(minutes=3)
# the same units as the blueprint reads (blueprints/export_stop.yaml): kW and MW are scaled, anything else is W
_FACTORS = {"kW": 1000.0, "MW": 1000000.0}


def export_watts(value: str, unit: str | None, sign: str) -> float | None:
    """The export in W with "positive is export", as the blueprint reads it. None when the state is not a finite number
    (unavailable, unknown, text): then nothing is known about the export."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    watts = number * _FACTORS.get(unit or "", 1.0)
    return watts if sign == "positive" else -watts


class ExportWatch:
    """The timing of both answers: how long the export has been above the limit while the stop is on (the repair is raised
    after GRACE), and how long it has been at or below the limit while the stop is on and the sun could have exported more
    (the repair is deleted after GRACE).

    The stop is switched off for a few seconds at every change of price period (binary_sensor.py), and at hourly prices for
    longer. Every sample that is no conclusion (the stop off, unavailable or unknown, or the export unknown) is a gap. A gap
    keeps both timings, as long as it is no longer than OFF_KEEP; a longer gap starts the timings again, since the blueprint
    may have restored the export by then."""

    def __init__(self) -> None:
        self._above: datetime.datetime | None = None
        self._below: datetime.datetime | None = None
        self._gap: datetime.datetime | None = None

    @property
    def pending(self) -> bool:
        """True while a timing runs: the judgement must come again after GRACE, even when no state changes."""
        return self._above is not None or self._below is not None

    def reset(self) -> None:
        self._above = self._below = self._gap = None

    def judge(
        self, now: datetime.datetime, stop_on: bool, export_w: float | None, limit: float, solar_w: float | None = None,
    ) -> bool | None:
        """True: raise the repair. False: delete it. None: no conclusion, the repair stays as it is.

        stop_on: True only when the export stop reads "on". solar_w: the solar production in W when BattMind reads it (None
        when it does not): an export at or below the limit proves the stop only when the sun could have exported more than the
        limit, so at night or in a dull hour the repair is not deleted."""
        if not stop_on or export_w is None:
            if self._gap is None:
                self._gap = now
            return None
        if self._gap is not None:
            if now - self._gap > OFF_KEEP:
                self._above = self._below = None
            self._gap = None
        if export_w > limit:
            self._below = None
            if self._above is None:
                self._above = now
            return True if now - self._above >= GRACE else None
        self._above = None
        if solar_w is not None and solar_w <= limit:
            self._below = None  # the sun gives no more than the limit: the stop is not proven
            return None
        if self._below is None:
            self._below = now
        return False if now - self._below >= GRACE else None
