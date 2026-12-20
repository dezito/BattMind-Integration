"""The solar forecast corrected with the production that was measured (switch solar_forecast_correction).

The rules (what is compared, which hours count, the factor and its limits) are in utils/solar_correction.py. This is the engine part:
the measuring that runs every hour whatever the switch says (as the taper and the capacity), and the factor the plan counts on only with
the switch on. With the switch off the factor is exactly 1.0, the plan hash does not hold it and nothing is published.
"""
from __future__ import annotations

import datetime
import logging
import math

from ..utils.helpers import to_local_datetime
from ..utils.solar_correction import (
    KEY_FORMAT,
    SOLAR_CORRECTION_DAYS,
    SOLAR_CORRECTION_MIN_HOUR_KWH,
    clean_solar_correction,
    skip_reason,
    solar_factor,
)
from .analysis.helpers import SCORE_GAP_MIN_POINTS
from .analysis.plan_check import PLAN_CHECK_MIN_COVERAGE, hour_key

_LOGGER = logging.getLogger(__name__)
_ONE_HOUR = datetime.timedelta(hours=1)
# published actions with which a limited export may cut the sun: the battery takes none, or a sale takes the export
_CUTTING_ACTIONS = ("blocked_solar_charge", "battery_stopped", "force_discharge")


class SolarCorrection:
    """The engine part of the solar forecast correction."""

    def solar_correction_db(self) -> dict:
        """analysis_db["solar_correction"]: {"source", "pairs": {hour: {"raw", "meas", "skip"?, "limit"?}}, "pending": {hour: raw kWh},
        "reading"}."""
        data = self.analysis_db.get("solar_correction")
        if not isinstance(data, dict):
            data = self.analysis_db["solar_correction"] = clean_solar_correction(None)
        return data

    def solar_forecast_raw_hours(self) -> dict[datetime.datetime, float]:
        """The integration's own forecast per hour (kWh, as it gives it): the first row of an hour, rows that are no number are left out."""
        rows: dict[datetime.datetime, float] = {}
        tz = self._snap.tz if self._snap else None
        for entity_id, data_rows in (self._snap.solcast if self._snap else {}).items():
            try:
                for data in data_rows:
                    date = to_local_datetime(data["period_start"], tz)
                    value = float(data["pv_estimate"])
                    if date not in rows and math.isfinite(value) and value >= 0.0:
                        rows[date] = value
            except (KeyError, TypeError, ValueError, AttributeError) as err:
                _LOGGER.debug("The solar forecast of %s can not be measured: %s", entity_id, err)
        return rows

    def _solar_gap(self, start: datetime.datetime, end: datetime.datetime) -> bool:
        """The solar production sensor gave no number for too much of the hour: a lost sensor is not 0 W (a sensor that reads 0 is)."""
        if self._wc is None:
            return True
        entity_id = self.config["solar"]["entity_ids"]["production_entity_id"]
        rows = self._wc.buffers.get(entity_id)
        start_ts = start.replace(tzinfo=self._wc.tz).timestamp()
        # a buffer that starts inside the hour holds its first state backwards in time: the hour before it is not measured
        return not rows or rows[0][0] > start_ts or len(self._wc.short_values(entity_id, start, end)) < SCORE_GAP_MIN_POINTS

    def _solar_limit(self, start: datetime.datetime, end: datetime.datetime) -> str | None:
        """What could have cut the sun in the hour when the export is limited: "full" (the battery was full in a part of it),
        "blocked" (an action that may cut it: _CUTTING_ACTIONS), "unknown" (can't be judged), None when it could take the sun
        all hour."""
        entity_id = self.config["home"]["entity_ids"]["powerwall_battery_level_entity_id"]
        rows = self._wc.buffers.get(entity_id) if self._wc is not None else None
        if not rows or rows[0][0] > start.replace(tzinfo=self._wc.tz).timestamp():
            return "unknown"
        levels = self._wc.short_values(entity_id, start, end)  # real samples only, never the 100 % fail-safe
        if len(levels) < SCORE_GAP_MIN_POINTS:
            return "unknown"
        if max(levels) >= self.full_charge_level() - 1e-9:
            return "full"
        row = self.analysis_db.get("hours", {}).get(hour_key(start))  # analysis_hour_end() stored what was published
        actions = row.get("actions") if isinstance(row, dict) else None
        if not isinstance(actions, dict):
            return "unknown"
        if any(actions.get(action, 0) > 0 for action in _CUTTING_ACTIONS):
            return "blocked"
        # the hour must be known: not mostly a restart or a pause, and no automation test that held something else
        if actions.get("test") or sum(actions.values()) < PLAN_CHECK_MIN_COVERAGE * 3600:
            return "unknown"
        return None

    def solar_correction_record(self, timestamp: datetime.datetime) -> None:
        """At the end of an hour: pair the forecast taken before the hour with what was measured, and take the forecast of the next
        hour. It only measures: the switch decides if the plan counts on it."""
        source = self._snap.solar_source if self._snap else None
        if not source or not self.is_solar_configured():
            return
        data = self.solar_correction_db()
        if data["source"] != source:  # another integration forecasts in another way: start again
            data.update(source=source, pairs={}, pending={})
        start = timestamp.replace(minute=0, second=0, microsecond=0)
        this = start.strftime(KEY_FORMAT)
        raw = data["pending"].pop(this, None)
        for stale in [key for key in data["pending"] if key < this]:
            del data["pending"][stale]  # an hour that was missed can't be paired any more
        if raw is not None:
            end = start.replace(minute=59, second=59)
            reason = skip_reason(not self._solar_gap(start, end), self.export_stop_hour(start))
            entry = {"raw": raw, "meas": round(self.power_values(start, end)["solar_production"] / 1000.0, 3)}
            if reason:
                entry["skip"] = reason
            elif limit := self._solar_limit(start, end):  # stored whatever the switch and the option say: they only decide what counts
                entry["limit"] = limit
            data["pairs"][this] = entry
        upcoming = self.solar_forecast_raw_hours().get(start + _ONE_HOUR)
        if upcoming is not None and upcoming >= SOLAR_CORRECTION_MIN_HOUR_KWH:
            data["pending"][(start + _ONE_HOUR).strftime(KEY_FORMAT)] = round(upcoming, 3)
        oldest = (start.date() - datetime.timedelta(days=SOLAR_CORRECTION_DAYS)).isoformat()  # the 14 days of the factor and a day more
        for key in [key for key in data["pairs"] if key[:10] < oldest]:
            del data["pairs"][key]
        self.mark_dirty("analysis")

    def solar_correction_status(self) -> dict | None:
        """The factor and what it is made from, None with the switch off. Once per job."""
        if not self.enabled("solar_forecast_correction"):
            return None
        if "solar_correction" not in self._job_cache:
            data = self.solar_correction_db()
            same_source = self._snap is not None and bool(self._snap.solar_source) and data["source"] == self._snap.solar_source
            limited = self.config["solar"].get("export_limited", False)  # (a debug export from before the option has none)
            factor = solar_factor(data["pairs"] if same_source else {}, self.now().date(), limited)
            self._job_cache["solar_correction"] = {**factor, "source": data["source"]}
        return self._job_cache["solar_correction"]

    def solar_correction_factor(self) -> float:
        """What the integration's forecast is multiplied by: exactly 1.0 with the switch off or without enough measured hours."""
        status = self.solar_correction_status()
        return status["factor"] if status else 1.0

    def solar_correction_hash(self):
        """What the plan depends on that the plan inputs do not hold already: the factor (only with the switch on)."""
        status = self.solar_correction_status()
        return status["factor"] if status else None

    def solar_correction_summary(self) -> dict | None:
        """The attribute solar_correction of the action sensor (None: no correction to show)."""
        return self.solar_correction_status()
