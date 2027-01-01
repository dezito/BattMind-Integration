"""Hours in which the house consumption sensor stood still are not learned.

A sensor that shows exactly the same number for FROZEN_SECONDS is usually stuck (the repair consumption_frozen says so,
management/health_checks.py; the same time). Its hours say nothing about the use of the house, also the first ones, which were
written to the consumption history before it was clear. At every hour end the buffer of the sensor is looked at, and every hour
the same number covers, also in part, is kept in analysis_db["frozen_consumption"] (naive local hour starts).

The rows stay in the databases and are left out where they are read (learned_rows()), only while enough other rows are left and the
frozen ones are fewer: a stuck sensor is rare, a coarse sensor that is steady most nights is a habit. Its nights must not be
forecast from the few others, or put BattMind back to learning. A sensor at 0 while the battery discharges is no stuck one where
the discharging is added to it: the house is measured at the battery then. The 48 hour correction and the judgement of the forecast leave the hours out too. Costs, savings, the bill and the charging history
keep them as they were measured.
"""
from __future__ import annotations

import datetime
import logging
import math

from ..const import LEARNING_MIN_DAYS
from ..utils.helpers import reset_time_to_hour
from .analysis.helpers import summarize_day
from .extra_consumption import clean_hours

_LOGGER = logging.getLogger(__name__)

DB_KEY = "frozen_consumption"
FROZEN_SECONDS = 6 * 3600  # the same as FROZEN_AFTER of the repair (tests/test_frozen_consumption.py)


def frozen_runs(rows: list, now: float) -> list[tuple[float, float, float]]:
    """(start, end, number) of every stretch in which the sensor showed the same number for FROZEN_SECONDS or longer.

    rows: sorted (timestamp, number or None). A time without a number between two equal numbers does not end a stretch (a restart
    shows the stuck number again); before another number, or at the end, the stretch ends where the number was lost."""
    runs = []
    value = None
    start = lost = None
    for stamp, number in [*rows, (now, math.nan)]:  # (nan: equal to nothing, so it closes the last stretch)
        if number is None:
            lost = stamp if lost is None else lost
            continue
        if value is not None and number == value:
            lost = None
            continue
        if value is not None:
            end = stamp if lost is None else lost
            if end - start >= FROZEN_SECONDS:
                runs.append((start, end, value))
        value, start, lost = number, stamp, None
    return runs


def run_hours(runs: list[tuple[float, float, float]], tz: datetime.tzinfo | None) -> set[datetime.datetime]:
    """The hour starts (naive local) the stretches cover, a partly covered hour too."""
    hours = set()
    for start, end, _number in runs:
        stamp = start
        while stamp < end:
            hours.add(stamp)
            stamp += 3600
        hours.add(end - 1)
    return {reset_time_to_hour(datetime.datetime.fromtimestamp(stamp, tz).replace(tzinfo=None, fold=0)) for stamp in hours}


class FrozenConsumption:
    """The hours the house consumption sensor stood still, and the readers of the history that leave them out."""

    def remember_frozen_hours(self) -> None:
        """Hour end: find the hours in the sensor's buffer. A failure is logged and never stops the hour."""
        try:
            entity_id = self.config["home"]["entity_ids"]["power_consumption_entity_id"]
            rows = self._wc.buffers.get(entity_id) if entity_id else None
            runs = frozen_runs(rows, self._wc._ts(self.now())) if rows else []
            found = run_hours([run for run in runs if run[2] != 0.0], self._snap.tz)
            found.update(hour for hour in run_hours([run for run in runs if run[2] == 0.0], self._snap.tz) if not self._fed_by_battery(hour))
            stored = clean_hours(self.analysis_db.get(DB_KEY))
            first = self._holiday_first_hour()  # the oldest hour the consumption history can keep
            hours = sorted(hour for hour in {*stored, *found} if hour >= first)
            if hours == stored:
                return
            self.analysis_db[DB_KEY] = hours
            # the hours judged before it was clear: they say nothing about how well the forecast hits
            self._forget_judged_hours(found.difference(stored))
            self._job_cache.pop("frozen_hours", None)
            self._job_cache.pop("learning", None)
            self.mark_dirty("analysis")
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The hours with a house consumption that stood still could not be updated")

    def _fed_by_battery(self, hour: datetime.datetime) -> bool:
        """The battery covered the house in the hour and its discharging is added to the sensor (a sensor of the grid and the sun)."""
        if self.config["home"]["power_consumption_entity_id_include_powerwall_discharging"]:
            return False
        return self.power_values(hour, hour.replace(minute=59, second=59))["powerwall_discharging_consumption"] > 0.0

    def _forget_judged_hours(self, hours) -> None:
        """Take the hours out of the forecast's errors, also those of a day that is closed already (nothing else of it is changed)."""
        known = self.analysis_db.get("hours") or {}
        dates = set()
        for hour in hours:
            row = known.get(hour.strftime("%Y-%m-%dT%H"))
            if isinstance(row, dict) and row.get("pred"):
                row["pred"] = {}
                dates.add(hour.date().isoformat())
        for date in dates:
            day = (self.analysis_db.get("days") or {}).get(date)
            if isinstance(day, dict) and "forecast" in day:
                found = summarize_day([known[key] for key in sorted(known) if key[:10] == date], None, 0.0).get("forecast")
                if found:
                    day["forecast"] = found
                else:
                    del day["forecast"]

    def frozen_hour(self, moment: datetime.datetime) -> bool:
        """The house consumption sensor stood still in the hour of moment (naive or aware local)."""
        if "frozen_hours" not in self._job_cache:
            self._job_cache["frozen_hours"] = frozenset(clean_hours(self.analysis_db.get(DB_KEY)))
        hours = self._job_cache["frozen_hours"]
        return bool(hours) and reset_time_to_hour(moment.replace(tzinfo=None, fold=0)) in hours

    def unfrozen_rows(self, rows: list | None, keep: int) -> list | None:
        """The rows ([time, value]) without those hours, or the same list when there are none, fewer than keep would
        be left, or they are not fewer than the others (a steady sensor, not a stuck one)."""
        if not rows:
            return rows
        kept = [
            row for row in rows
            if not (isinstance(row, (list, tuple)) and row and isinstance(row[0], datetime.datetime) and self.frozen_hour(row[0]))
        ]
        return rows if len(kept) == len(rows) or len(kept) < keep or 2 * len(kept) <= len(rows) else kept

    def learned_rows(self, rows: list | None) -> list | None:
        """The consumption rows of an hour of the day the forecast is made from: without holiday and frozen hours."""
        return self.unfrozen_rows(self.holiday_rows(rows), LEARNING_MIN_DAYS)
