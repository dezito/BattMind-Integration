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

_LOGGER = logging.getLogger(__name__)
_ONE_HOUR = datetime.timedelta(hours=1)


class SolarCorrection:
    """The engine part of the solar forecast correction."""

    def solar_correction_db(self) -> dict:
        """analysis_db["solar_correction"]: {"source", "pairs": {hour: {"raw", "meas", "skip"?}}, "pending": {hour: raw kWh}}."""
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

    def solar_correction_record(self, timestamp: datetime.datetime) -> None:
        """At the end of an hour (after the analysis has stored it): pair the forecast taken before the hour with what was measured,
        and take the forecast of the next hour. It only measures: the switch decides if the plan counts on it."""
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
            hours = self.analysis_db["hours"]
            level_start = (hours.get((start - _ONE_HOUR).strftime(KEY_FORMAT)) or {}).get("soc")
            level_end = (hours.get(this) or {}).get("soc")
            reason = skip_reason(
                not self._solar_gap(start, end),
                self.real_hour_price(start, sell_prices=True),
                level_start,
                level_end,
                self.config["solar"]["powerwall_battery_level_max"],
            )
            entry = {"raw": raw, "meas": round(self.power_values(start, end)["solar_production"] / 1000.0, 3)}
            if reason:
                entry["skip"] = reason
            data["pairs"][this] = entry
        upcoming = self.solar_forecast_raw_hours().get(start + _ONE_HOUR)
        if upcoming is not None and upcoming >= SOLAR_CORRECTION_MIN_HOUR_KWH:
            data["pending"][(start + _ONE_HOUR).strftime(KEY_FORMAT)] = round(upcoming, 3)
        oldest = (start.date() - datetime.timedelta(days=SOLAR_CORRECTION_DAYS + 1)).isoformat()
        for key in [key for key in data["pairs"] if key[:10] < oldest]:
            del data["pairs"][key]
        self.mark_dirty("analysis")

    def solar_correction_status(self) -> dict | None:
        """The factor and what it is made from, None with the switch off. Once per job."""
        if not self.enabled("solar_forecast_correction"):
            return None
        if "solar_correction" not in self._job_cache:
            data = self.solar_correction_db()
            same_source = self._snap is not None and data["source"] == self._snap.solar_source
            self._job_cache["solar_correction"] = {**solar_factor(data["pairs"] if same_source else {}, self.now().date()), "source": data["source"]}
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
