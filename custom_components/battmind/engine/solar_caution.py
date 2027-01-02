"""Caution with the solar forecast (switch solar_forecast_caution): the plan counts on less sun than the forecast says.

The rules (how much is taken off, how far ahead, and together with the solar correction) are in utils/solar_caution.py. This is the
engine part: the cautious figures of local_energy_prediction(), and what the dashboard shows.

Off by default, and then nothing here runs. Only the plan's own figures (solar_prediction_db[day]["total"], and "house_left" for the
hours in which the caution takes the whole surplus) are cautious: the measuring of the solar
correction, the plan against actual of the analysis and the dashboard's chart keep the forecast without the caution, so the switch never
feeds back into what is measured. The weather history gets the same caution: it is a forecast too (of the weather), and without it the
days after tomorrow would not count on the cautious figure. The what-if replay knows the sun and never gets here (ReplayInputs).
"""
from __future__ import annotations

import datetime

from ..utils.helpers import day_of_week_text, to_local_datetime
from ..utils.solar_caution import CAUTION_FULL_HOURS, caution_share, caution_weight, cautious_factor, long_factor

SWITCH = "solar_forecast_caution"


class SolarCaution:
    """The engine part of the caution with the solar forecast."""

    def solar_caution_on(self) -> bool:
        """The switch is on and there is a solar forecast (without one the switch is not on the dashboard, and a value kept from
        before does nothing)."""
        return self.enabled(SWITCH) and bool(self.config["solar"]["entity_ids"]["forecast_entity_id"])

    def solar_forecast_rows(self) -> dict[datetime.datetime, dict]:
        """The rows of the integration's forecast by hour (naive local), the first row of an hour like the plan's."""
        rows: dict[datetime.datetime, dict] = {}
        tz = self._snap.tz if self._snap else None
        for data_rows in (self._snap.solcast if self._snap else {}).values():
            for data in data_rows or []:
                try:
                    rows.setdefault(to_local_datetime(data["period_start"], tz), data)
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue  # the plan leaves it out too (get_solar_kwh_forecast() logs it)
        return rows

    def solar_caution_share(self, timestamp: datetime.datetime, row: dict | None = None) -> float:
        """The part of the hour's production the plan counts on, from its forecast row; without a row (an hour that only the weather
        history knows) the deduction of a forecast without a low estimate."""
        weight = caution_weight(self.now(), timestamp, self._snap.tz if self._snap else None)
        return caution_share((row or {}).get("pv_estimate"), (row or {}).get("pv_estimate10"), weight)

    def solar_caution_forecast_share(self, timestamp: datetime.datetime, row: dict | None) -> float:
        """The part of the integration's forecast of the hour, as the solar correction leaves it, that the plan counts on."""
        factor = self.solar_correction_factor()
        share = self.solar_caution_share(timestamp, row)
        return cautious_factor(factor, long_factor(self.solar_correction_status()), share) / factor if factor > 0.0 else share

    def solar_caution_drop(self) -> None:
        """Back to the surplus without the caution, in the prediction that is kept while a new one can't be calculated."""
        for prediction in self.solar_prediction_db.values():
            prediction.pop("house_left", None)
            if (normal := prediction.pop("total_normal", None)) is not None:
                prediction["total"] = normal

    def solar_house_left(self, day: int) -> dict[int, float]:
        """{hour: the part of the house's use the cautious sun does not cover} for the hours of a day of the plan whose whole surplus the
        caution took (local_energy_prediction()). Empty without the caution."""
        if not self.solar_caution_on() or not self.enabled("solar_charging"):
            return {}
        return {hour: part for hour, part in enumerate(self.solar_prediction_db.get(day, {}).get("house_left", ())) if part is not None}

    def solar_caution_days(self) -> list[dict]:
        """[{"day", "date", "normal_kwh", "kwh"}] of the days with a surplus: without the caution, and what the plan counts on. Both after
        a period of extra consumption, which takes the sun first in the plan. Today only the hours that are left."""
        now = self.now()
        extra: dict[datetime.date, dict[int, float]] = {}
        for timestamp, (kwh, _) in (getattr(self, "extra_consumption_plan", None) or {}).items():
            extra.setdefault(timestamp.date(), {})[timestamp.hour] = kwh
        days = []
        for day, prediction in sorted(self.solar_prediction_db.items()):
            normal = prediction.get("total_normal")
            if normal is None or day >= int(self.config["days_to_predict"]):
                continue
            first = now.hour if day == 0 else 0
            date = now.date() + datetime.timedelta(days=day)
            normal, cautious = (self.solar_after_extra_consumption(kwh, extra.get(date, {}), day == 0) for kwh in (normal, prediction["total"]))
            without = round(sum(normal[first:]), 1)
            if without > 0.0:
                days.append({
                    "day": day,
                    "date": date.isoformat(),
                    "normal_kwh": without,
                    "kwh": round(sum(cautious[first:]), 1),
                })
        return days

    def solar_caution_summary(self) -> dict | None:
        """The attribute solar_caution of the action sensor, with the text of the dashboard. None: no caution to show."""
        if not self.solar_caution_on() or not self.enabled("solar_charging"):
            return None
        days = self.solar_caution_days()
        # no forecast rows, or a surplus that can't be calculated now (the consumption sensor is away): not the same as no sun
        known = bool(self.solar_forecast_rows()) and any(prediction.get("total_normal") for prediction in self.solar_prediction_db.values())
        lines = []
        for row in days:
            date = datetime.date.fromisoformat(row["date"])
            weekday = self.t(f"ui.calendar.weekday_names.{day_of_week_text(date)}")
            name = self.t("ui.cheap_grid_charge_hours.today") if row["day"] == 0 else (
                self.t("ui.cheap_grid_charge_hours.tomorrow") if row["day"] == 1 else f"{weekday} {date.strftime('%d/%m')}"
            )
            lines.append("* " + self.t("ui.solar_caution.day", day=name, normal=f"{row['normal_kwh']:.1f}", kwh=f"{row['kwh']:.1f}"))
        return {
            "days": [{key: value for key, value in row.items() if key != "day"} for row in days],
            "full_hours": CAUTION_FULL_HOURS,
            "text": "\n".join(lines) or self.t("ui.solar_caution.none" if known else "ui.solar_caution.unknown"),
        }
