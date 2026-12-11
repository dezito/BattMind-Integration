"""Extra consumption for a period: the user knows the house will use more than its forecast (a sauna, guests, a heat pump on
high), like a trip in Cable Juice Planner.

The settings (const/settings.py EXTRA_CONSUMPTION_*) are a constant extra power (kW) or a share of the forecast (%), a start
and an end. The plan adds the extra to the forecast of every hour the period covers, in proportion to the part of the hour
it covers (planner.py: hour_cost_prediction, which the rules, the optimiser, the reserve and the storm warning read), and the
extra is taken from the solar surplus of the hour first (the prediction is the surplus after the normal consumption): an hour
whose surplus the extra uses up is planned with only the part of the extra the sun leaves. With the optimiser in control the
plan is compared with the optimiser's plan for the normal use (extra_consumption_compare(): the price difference).

The measured consumption of such an hour holds the extra: the hour is kept out of the consumption history (also out of the
backfill from the statistics), out of the solar surplus history and out of the 48 hour correction of the forecast. The hours
are remembered in analysis_db["extra_consumption"] (hour starts, local and naive like the plan), also after the period is
cleared, for as long as the consumption history keeps a day. The what-if and its replay never have a period.
"""
from __future__ import annotations

import datetime
import logging
import math
from dataclasses import dataclass, replace

from ..const import scaled
from ..utils.helpers import float_or_none, reset_time_to_hour, start_of_day
from .optimizer import simulate

_LOGGER = logging.getLogger(__name__)

HOUR = datetime.timedelta(hours=1)
DB_KEY = "extra_consumption"


@dataclass(frozen=True)
class ExtraPeriod:
    """A period of extra consumption: naive local times, start < end."""

    start: datetime.datetime
    end: datetime.datetime
    kw: float
    percent: float


def _amount(value) -> float:
    """A kW or % setting: a finite number above 0, else 0 (unknown is no extra)."""
    number = float_or_none(value)
    return number if number is not None and math.isfinite(number) and number > 0.0 else 0.0


def next_midnight(moment: datetime.datetime) -> datetime.datetime:
    """The start of the day after moment."""
    return start_of_day(moment) + datetime.timedelta(days=1)


def extra_period(kw, percent, start, end, now: datetime.datetime) -> ExtraPeriod | None:
    """The period of the settings, None without an amount or with an end that is not after the start.

    The coordinator fills in a missing start (now) and end (the next midnight) when a value is set; here only as a fallback for
    settings that were restored without them.
    """
    kw, percent = _amount(kw), _amount(percent)
    if kw <= 0.0 and percent <= 0.0:
        return None
    if not isinstance(start, datetime.datetime):
        start = now
    if not isinstance(end, datetime.datetime):
        end = next_midnight(start)
    start, end = start.replace(tzinfo=None), end.replace(tzinfo=None)
    if end <= start:
        return None
    return ExtraPeriod(start, end, kw, percent)


def overlap_hours(start: datetime.datetime, end: datetime.datetime, period_start: datetime.datetime, period_end: datetime.datetime) -> float:
    """Hours of [start, end) inside [period_start, period_end)."""
    seconds = (min(end, period_end) - max(start, period_start)).total_seconds()
    return max(seconds, 0.0) / 3600.0


def extra_kwh(period: ExtraPeriod | None, hour_start: datetime.datetime, base_kwh: float, now: datetime.datetime | None = None) -> float:
    """The extra kWh of the hour from hour_start: the kW and the share of the hour's forecast base_kwh (a whole hour), both
    for the part of the hour inside the period.

    Like the forecast, the figure is for a whole hour: the plan scales the hour going on (now) by the part of it that is left
    (1 - minute/60). For that hour the part is the period's part of what is left, over what is left, so the plan's scaling
    gives the extra of the minutes left (not the part of the whole hour scaled a second time)."""
    if period is None:
        return 0.0
    if now is not None and reset_time_to_hour(now) == hour_start:
        left = 1.0 - now.minute / 60.0
        part = overlap_hours(now.replace(second=0, microsecond=0), hour_start + HOUR, period.start, period.end) / left if left > 0.0 else 0.0
    else:
        part = overlap_hours(hour_start, hour_start + HOUR, period.start, period.end)
    if part <= 0.0:
        return 0.0
    base = base_kwh if isinstance(base_kwh, (int, float)) and math.isfinite(base_kwh) and base_kwh > 0.0 else 0.0
    return part * (period.kw + period.percent / 100.0 * base)


def elapsed_hours(period: ExtraPeriod | None, now: datetime.datetime, first: datetime.datetime) -> list[datetime.datetime]:
    """The hour starts from first on that the period has covered up to now (the hours whose measurement holds the extra)."""
    if period is None:
        return []
    until = min(period.end, now)
    hour = max(reset_time_to_hour(period.start), reset_time_to_hour(first))
    hours = []
    while hour < until:
        if overlap_hours(hour, hour + HOUR, period.start, until) > 0.0:
            hours.append(hour)
        hour += HOUR
    return hours


def clean_hours(value) -> list[datetime.datetime]:
    """The stored hours of analysis_db["extra_consumption"]: naive hour starts, sorted, anything else dropped."""
    if not isinstance(value, list):
        return []
    hours = {item for item in value if isinstance(item, datetime.datetime) and item.tzinfo is None and item == reset_time_to_hour(item)}
    return sorted(hours)


class ExtraConsumption:
    """The extra consumption of the plan and the hours kept out of the history."""

    def extra_consumption_period(self) -> ExtraPeriod | None:
        """The period of the settings, None without one."""
        setting = self.setting
        return extra_period(
            setting("extra_consumption_kw"), setting("extra_consumption_percent"),
            setting("extra_consumption_start"), setting("extra_consumption_end"), self.now(),
        )

    def extra_consumption_kwh(self, hour_start: datetime.datetime, base_kwh: float) -> float:
        """The extra kWh the period adds to the hour from hour_start (0.0 without a period)."""
        return extra_kwh(self.extra_consumption_period(), hour_start, base_kwh, self.now())

    def solar_after_extra_consumption(self, solar: list, extra_by_hour: dict[int, float], today: bool) -> list:
        """The solar surplus per hour of a day (index = hour) after the extra consumption.

        The prediction is the surplus after the normal consumption, and the plan counts the house use of an hour with a surplus
        as covered by the sun: the extra takes the surplus first. A surplus the extra uses up is 0, and the plan then counts the
        whole use of the hour (the normal one too) from the battery or the grid, as it does for any hour without a surplus. The
        surplus of the hour going on is only the part of the hour that is left, so is its extra."""
        now = self.now()
        result = list(solar)
        for hour, extra in extra_by_hour.items():
            if hour >= len(result) or extra <= 0.0 or result[hour] <= 0.0:
                continue
            if today and hour == now.hour:
                extra *= 1.0 - now.minute / 60.0
            result[hour] = max(result[hour] - extra, 0.0)
        return result

    def extra_consumption_compare(self, hours: list, start_level: float, cfg, end_value: float, optimal, limits: list) -> dict | None:
        """What the extra consumption costs with the plan that knows it, and with the plan made for the normal use while the
        extra is used all the same (the price difference of the function). None without a period in the hours, or when the
        optimiser does not control the battery (the rules' plan for the normal use is not made).

        hours, optimal and limits are the optimiser's (engine/planner/future/optimizer.py shadow_plan). The plan for the normal use
        is the optimiser's plan of the same hours without the extra (planner.py extra_consumption_plan: the extra kWh and the
        solar surplus before the extra took it); both plans are then run on the hours with the extra, with the losses, the wear,
        the sale prices and the value of what is left in the battery at the end like any total of the optimiser.
        """
        plan = getattr(self, "extra_consumption_plan", None) or {}
        if not plan or not (self.enabled("optimizer_control") and optimal.converged):
            return None
        normal_hours, changed = [], False
        for hour in hours:
            extra, surplus = plan.get(hour.timestamp, (0.0, 0.0))
            if extra <= 0.0:
                consumption, solar = hour.consumption, hour.solar
            elif surplus > 0.0:
                consumption, solar = 0.0, surplus  # the sun covers the normal use, as before the extra took the surplus
            else:
                consumption, solar = max(hour.consumption - extra * hour.fraction, 0.0), hour.solar
            changed = changed or consumption != hour.consumption or solar != hour.solar
            # a fresh hour: the optimiser sets forbidden actions and the age of the energy on its hours between its rounds
            normal_hours.append(replace(hour, consumption=consumption, solar=solar, forbidden=set(), old_above=None))
        if not changed:
            return None
        normal, _ = self.shadow_optimize(normal_hours, start_level, cfg, end_value)
        if not normal.converged:
            return None
        normal_limits = [
            grid if action == "grid_charging" else sold if action == "force_discharge" else None
            for action, grid, sold in zip(normal.actions, normal.grid_kwh, normal.sold_kwh)
        ]
        with_extra = simulate(hours, start_level, cfg, optimal.actions, end_value, limits).total
        without = simulate(hours, start_level, cfg, normal.actions, end_value, normal_limits).total
        return {"with": round(with_extra, 2), "without": round(without, 2), "difference": round(without - with_extra, 2)}

    def _extra_consumption_rows(self, period: ExtraPeriod) -> list[dict]:
        """The hours of the period that are not over, with the forecast without and with the extra and what the plan does."""
        now = self.now()
        forecast_type = self.forecast_type
        shadow = getattr(self, "optimizer_shadow", None) or {}
        optimal = bool(shadow.get("controls"))  # the plan that controls the battery
        plan_hours = {row["hour"]: row for row in shadow.get("hours") or () if isinstance(row, dict) and isinstance(row.get("hour"), datetime.datetime)}
        size = self.battery_size_used()[0]
        efficiency = self.battery_efficiency()
        rows = []
        hour = max(reset_time_to_hour(period.start), reset_time_to_hour(now))
        while hour < period.end:
            data = next((day for day in (self.plan or {}).values() if isinstance(day, dict) and day.get("start_of_day") == start_of_day(hour)), None)
            prediction = data["hour_cost_prediction"].get(forecast_type, {}).get(hour.hour) if data else None
            if prediction is None:
                hour += HOUR
                continue
            correction = data["hour_cost_prediction"].get("correction_factor", 1.0)
            normal = self.consumption_forecast_kwh(hour, forecast_type, correction, with_extra=False)
            # the house's use with the extra; the plan's figure (prediction) is less where the sun covers the normal use. The
            # forecast is for a whole hour: the hour going on shows the kWh of the minutes left
            total = normal + self.extra_consumption_kwh(hour, normal)
            left = 1.0 - now.minute / 60.0 if hour == reset_time_to_hour(now) else 1.0
            normal, total = normal * left, total * left
            solar = data.get("solar_kwh_prediction") or []
            row = {"hour": hour, "normal_kwh": round(normal, 2), "kwh": round(total, 2), "plan": "unknown", "battery_kwh": None}
            planned = plan_hours.get(hour)
            if self.enabled("solar_charging") and hour.hour < len(solar) and solar[hour.hour] > 0.0:
                row["plan"] = "sun"  # the solar surplus is left after the extra too: the sun covers the house
                row["battery_kwh"] = 0.0
            elif planned is not None:
                row["battery_kwh"] = 0.0  # known: only a hour that may discharge gives the house anything
                action = planned["action"] if optimal else planned["rules_action"]
                level = planned["battery_level"] if optimal else planned["rules_battery_level"]
                previous = plan_hours.get(hour - HOUR)
                if previous is not None:
                    before = previous["battery_level"] if optimal else previous["rules_battery_level"]
                else:
                    # the first hour of the plan starts at the level now; after a gap in the plan the level is not known
                    before = self.get_battery_level_or_none() if hour == reset_time_to_hour(now) else None
                if action == "grid_charging":
                    row["plan"] = "charge"
                elif action in ("discharge_allowed", "force_discharge") and size > 0.0 and before is None:
                    row["battery_kwh"] = None  # what the battery gives is unknown
                elif action in ("discharge_allowed", "force_discharge") and size > 0.0:
                    # what the battery gives the house: the level it loses, at most the planned use of the hour (the part that is
                    # left now); a sale covers the house first and exports the rest
                    battery = min(max(before - level, 0.0) / 100.0 * size * efficiency, prediction["kwh"] * left)
                    row["battery_kwh"] = round(battery, 2) if battery >= 0.05 else 0.0
                    row["plan"] = "sell" if action == "force_discharge" else "battery" if battery >= 0.05 else "grid"
                else:
                    row["plan"] = "grid"  # held or blocked: the house buys from the grid
            rows.append(row)
            hour += HOUR
        return rows

    def extra_consumption_publish(self) -> None:
        """sensor.<prefix>_extra_consumption: none, planned or active, and a table of the hours of the period that are not over.

        BattMind plans the extra like any consumption: it charges for it only where that pays (the rules and the optimiser with
        the losses, the wear and the min. profit), else the house buys it from the grid in the period. The table says which."""
        key = "extra_consumption"
        t = self.t
        period = self.extra_consumption_period()
        now = self.now()
        status = "none" if period is None else ("active" if period.start <= now < period.end else ("planned" if now < period.start else "none"))
        self.set_state(key, status)
        attributes = {"start": None, "end": None, "kw": None, "percent": None, "hours": [], "normal_kwh": None, "kwh": None,
                      "battery_kwh": None, "ready_level": None, "ready_kwh": None, "grid_charge_kwh": None,
                      "grid_charge_during_kwh": None, "cost": None, "table": t("ui.extra_consumption.none")}
        if status == "none":
            for name, value in attributes.items():
                self.set_attr(key, name, value)
            return
        rows = self._extra_consumption_rows(period)
        normal = sum(row["normal_kwh"] for row in rows)
        total = sum(row["kwh"] for row in rows)
        known = [row["battery_kwh"] for row in rows if row["battery_kwh"] is not None]
        battery = sum(known) if known else None
        shadow = getattr(self, "optimizer_shadow", None) or {}
        optimal = bool(shadow.get("controls"))
        cost = getattr(self, "extra_consumption_cost", None) if optimal else None
        plan_hours = [row for row in shadow.get("hours") or () if isinstance(row, dict) and isinstance(row.get("hour"), datetime.datetime)]
        first = reset_time_to_hour(period.start)

        def grid_kwh(row: dict) -> float:
            return (row.get("grid_kwh") if optimal else row.get("rules_grid_kwh")) or 0.0

        # what the plan charges from the grid to have the battery ready when the period starts, and what it charges in it
        grid_charge = sum(grid_kwh(row) for row in plan_hours if row["hour"] < first) if plan_hours else None
        grid_during = sum(grid_kwh(row) for row in plan_hours if first <= row["hour"] < period.end) if plan_hours else None
        ready = self._extra_consumption_ready(period, plan_hours, optimal) if status == "planned" else None
        attributes.update({
            "start": period.start.isoformat(), "end": period.end.isoformat(), "kw": period.kw or None, "percent": period.percent or None,
            "hours": [{**row, "hour": row["hour"].isoformat()} for row in rows],
            "normal_kwh": round(normal, 2), "kwh": round(total, 2),
            "battery_kwh": None if battery is None else round(battery, 2),
            "ready_level": None if ready is None else ready[0],
            "ready_kwh": None if ready is None else ready[1],
            "grid_charge_kwh": None if grid_charge is None else round(grid_charge, 2),
            "grid_charge_during_kwh": None if grid_during is None else round(grid_during, 2),
            "cost": cost,
        })
        lines = [t(
            "ui.extra_consumption.summary_period",
            start=period.start.strftime("%d/%m %H:%M"), end=period.end.strftime("%d/%m %H:%M"),
            extra=f"{max(total - normal, 0.0):.1f}", normal=f"{normal:.1f}", total=f"{total:.1f}",
        )]
        if ready is not None and ready[1] >= 0.05:  # an empty battery is not "ready": the battery line says it is not used
            time =period.start.strftime("%H:%M" if period.start.date() == now.date() else "%d/%m %H:%M")
            lines.append(t("ui.extra_consumption.summary_ready", level=f"{ready[0]:.0f}", time=time, kwh=f"{ready[1]:.1f}"))
        if not rows or battery is None:
            lines.append(t("ui.extra_consumption.summary_no_plan"))
        elif battery < 0.05:
            lines.append(t("ui.extra_consumption.summary_no_battery"))
        else:
            lines.append(t("ui.extra_consumption.summary_battery", kwh=f"{battery:.1f}"))
            # a full battery holds less than the period uses: hours from the grid are the cheapest of it (not a battery held
            # back for a sale or a later hour, which the other lines tell)
            full = self.config["solar"]["powerwall_battery_level_max"] - 1.0
            need = sum(row["kwh"] for row in rows if row["plan"] != "sun")  # what the sun covers needs no battery
            if ready is not None and ready[0] >= full and ready[1] < need and any(row["plan"] == "grid" for row in rows):
                lines.append(t("ui.extra_consumption.summary_too_small"))
        if grid_charge:
            lines.append(t("ui.extra_consumption.summary_grid_charge", kwh=f"{grid_charge:.1f}"))
        if grid_during:
            lines.append(t("ui.extra_consumption.summary_grid_charge_during", kwh=f"{grid_during:.1f}"))
        lines.append(self._extra_consumption_cost_line(cost, optimal))
        if rows:
            lines.extend(("", "| " + " | ".join(t(f"ui.extra_consumption.header_{name}") for name in ("time", "normal", "with_extra", "plan")) + " |",
                          "|:--|--:|--:|:--|"))
            for row in rows:
                plan = t(f"ui.extra_consumption.plan_{row['plan']}")
                if row["battery_kwh"] and row["plan"] == "sell":
                    plan = t("ui.extra_consumption.plan_sell_kwh", kwh=f"{row['battery_kwh']:.1f}")  # not the kWh sold
                elif row["battery_kwh"]:
                    plan = t("ui.extra_consumption.plan_kwh", plan=plan, kwh=f"{row['battery_kwh']:.1f}")
                lines.append(f"| {row['hour'].strftime('%d/%m %H:%M')} | {row['normal_kwh']:.2f} | {row['kwh']:.2f} | {plan} |")
        attributes["table"] = "\n".join(lines)
        for name, value in attributes.items():
            self.set_attr(key, name, value)

    def _extra_consumption_ready(self, period: ExtraPeriod, plan_hours: list[dict], optimal: bool) -> tuple[float, float] | None:
        """(battery level %, kWh it gives the house) the plan has when the period starts: the level at the end of the hour before
        it (the level now when the period starts in the hour going on). None without a plan of that hour or a battery."""
        size = self.battery_size_used()[0]
        if size <= 0.0:
            return None
        first = reset_time_to_hour(period.start)
        if first <= reset_time_to_hour(self.now()):
            level = self.get_battery_level_or_none()
        else:
            before = next((row for row in plan_hours if row["hour"] == first - HOUR), None)
            level = None if before is None else before["battery_level" if optimal else "rules_battery_level"]
        if not isinstance(level, (int, float)) or not math.isfinite(level):
            return None  # unknown: never shown as a ready battery
        usable = max(level - self.config["solar"]["powerwall_battery_level_min"], 0.0) / 100.0 * size * self.battery_efficiency()
        return round(level, 1), round(usable, 2)

    def _extra_consumption_cost_line(self, cost: dict | None, optimal: bool) -> str:
        """The line of the table with the price difference of the function (extra_consumption_compare())."""
        t = self.t
        if not optimal:
            return t("ui.extra_consumption.summary_cost_rules")
        if not isinstance(cost, dict):
            return t("ui.extra_consumption.summary_cost_unknown")
        valuta = t("ui.common.valuta")
        if abs(cost["difference"]) < scaled(self.config, 0.05):
            return t("ui.extra_consumption.summary_cost_none")
        if cost["difference"] < 0.0:
            # the optimiser weighs the min. profit and the min. total profit too: in money alone its plan can cost more
            return t(
                "ui.extra_consumption.summary_cost_negative",
                difference=f"{-cost['difference']:.2f}", without=f"{cost['without']:.2f}", amount=f"{cost['with']:.2f}", valuta=valuta,
            )
        return t(
            "ui.extra_consumption.summary_cost",
            difference=f"{cost['difference']:.2f}", without=f"{cost['without']:.2f}", amount=f"{cost['with']:.2f}", valuta=valuta,
        )

    def _extra_consumption_first_hour(self) -> datetime.datetime:
        """The oldest hour worth remembering: the consumption history keeps power_values_db_data_to_save days (one more for the
        day going on)."""
        days = int(self.config["database"]["power_values_db_data_to_save"]) + 1
        return start_of_day(self.now()) - datetime.timedelta(days=days)

    def record_extra_consumption_hours(self, period: ExtraPeriod | None = None) -> None:
        """Remember the hours the period has covered up to now (analysis_db["extra_consumption"]) and forget the ones older than
        the consumption history. Runs with every plan and hour end, and when the period is cleared (period: the one cleared)."""
        if period is None:
            period = self.extra_consumption_period()
        first = self._extra_consumption_first_hour()
        stored = clean_hours(self.analysis_db.get(DB_KEY))
        hours = sorted({hour for hour in (*stored, *elapsed_hours(period, self.now(), first)) if hour >= first})
        if hours != self.analysis_db.get(DB_KEY):
            self.analysis_db[DB_KEY] = hours
            self.mark_dirty("analysis")
        self._job_cache.pop("extra_consumption_hours", None)

    def remember_extra_consumption_hours(self) -> None:
        """record_extra_consumption_hours() for the plan and the hour end: a failure is logged and must stop neither. The hours
        of the period going on are still kept out (extra_consumption_hour() also counts them from the settings)."""
        try:
            self.record_extra_consumption_hours()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The hours of the extra consumption could not be remembered")
            self._job_cache.pop("extra_consumption_hours", None)

    def extra_consumption_hour(self, hour_start: datetime.datetime) -> bool:
        """The measurement of the hour from hour_start holds extra consumption: a remembered hour, or one the period going on has
        covered up to now."""
        if "extra_consumption_hours" not in self._job_cache:
            hours = set(clean_hours(self.analysis_db.get(DB_KEY)))
            hours.update(elapsed_hours(self.extra_consumption_period(), self.now(), self._extra_consumption_first_hour()))
            self._job_cache["extra_consumption_hours"] = frozenset(hours)
        return reset_time_to_hour(hour_start.replace(tzinfo=None)) in self._job_cache["extra_consumption_hours"]
