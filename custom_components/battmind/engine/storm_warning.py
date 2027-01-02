"""Storm warning in the engine: reads the warning entity, gives the plan hours the level to keep and publishes the status.

The pure rules are in storm.py and utils/storm_gusts.py. This part holds the engine state (the snapshot's alert and gust forecast, the
analysis days for the buffer, the storm of the gusts in analysis_db["storm_gusts"], the published sensor) and the rules plan's fix (apply_storm_to_rules): the optimiser plan keeps the level with OptimizerHour.floor
(planner/future/optimizer.py), a rule plan gets it by enforce_storm_floor() and this fix.

Without the options storm_warning_entity_id and storm_gust_entity_id the snapshot has no alert and no gusts and nothing here does
anything: no floor, no sensor.
"""
from __future__ import annotations

import datetime
import logging
import math

from ..const import price_decimals
from ..utils.formatting import emoji_parse
from ..utils.helpers import days_between, float_or_none, reset_time_to_hour
from ..utils.storm_gusts import (
    GUST_DEFAULT_LIMIT, GUST_LIMITS, GustForecast, clean_state, evaluate, shown_speed, shown_unit, store_state, worth_saving,
)
from .analysis.forecast_errors import FORECAST_AUTO_DAYS, FORECAST_AUTO_MIN_DAYS, forecast_errors
from .storm import (
    NO_STORM,
    SOURCE_GUSTS,
    SOURCE_WARNING,
    STORM_DEFAULT_HOURS,
    STORM_DEFAULT_LEVEL,
    STORM_RULE,
    STATUS_ACTIVE,
    STATUS_COMING,
    STATUS_LATER,
    STATUS_NO_FORECAST,
    STATUS_NO_GUSTS,
    STATUS_NONE,
    StormPlan,
    StormWindow,
    forecast_buffer,
    join_plans,
    join_windows,
    parse_alert,
    storm_plan,
)

_LOGGER = logging.getLogger(__name__)

GUSTS_DB_KEY = "storm_gusts"


class StormWarning:
    """The storm warning of the plan."""

    def storm_window(self) -> StormWindow | None:
        """What the warning entity says now, None without the option."""
        alert = self._snap.storm_alert if self._snap is not None else None
        if not alert:
            return None
        cover = float_or_none(self.setting("storm_cover_hours"))
        level = float_or_none(self.config["home"].get("storm_min_level"))
        return parse_alert(
            alert.get("state"),
            alert.get("attributes"),
            self.now(),
            self._snap.tz,
            int(level) if level is not None else STORM_DEFAULT_LEVEL,
            cover if cover is not None else STORM_DEFAULT_HOURS,
        )

    def storm_gust_limit(self) -> float:
        """The user's limit in m/s."""
        limit = float_or_none(self.config["home"].get("storm_gust_limit"))
        return min(max(limit, GUST_LIMITS[0]), GUST_LIMITS[1]) if limit is not None and math.isfinite(limit) else GUST_DEFAULT_LIMIT

    def storm_gust_forecast(self) -> GustForecast | None:
        """What the gust forecast says now, None without the option (or a snapshot without it). The storms it finds are kept in
        analysis_db, so neither a restart nor a forecast that is lost ends one."""
        forecast = self._snap.storm_gusts if self._snap is not None else None
        if not forecast:
            return None
        now = self._snap.now_utc or self.now().replace(tzinfo=self._snap.tz)
        old = clean_state(self.analysis_db.get(GUSTS_DB_KEY), str(forecast.get("entity_id") or ""))
        try:
            result, new = evaluate(forecast, now.timestamp(), self.storm_gust_limit(), old, self._snap.tz)
        except Exception:  # noqa: BLE001 - a forecast that can't be read never takes the plan with it: it is not known
            _LOGGER.exception("The wind gust forecast could not be judged")
            return GustForecast(lost=old["open"])
        if GUSTS_DB_KEY not in self.analysis_db or worth_saving(old, new):
            self.analysis_db[GUSTS_DB_KEY] = store_state(new)
            self.mark_dirty("analysis")
        return result

    def storm_windows(self) -> tuple[list[StormWindow], GustForecast | None] | None:
        """(the windows, the gust forecast): the planned windows of the warning entity and of the gusts, joined and in order. Without
        a planned one, one window with the status. None without both options."""
        alert, gusts = self.storm_window(), self.storm_gust_forecast()
        if gusts is None:
            return None if alert is None else ([alert], None)
        now, tz = self.now(), self._snap.tz

        def local(moment: int) -> datetime.datetime:
            return datetime.datetime.fromtimestamp(moment, tz).replace(tzinfo=None)

        found = [
            StormWindow(
                STATUS_ACTIVE if local(window.start) <= now else STATUS_COMING, local(window.start), local(window.end),
                end_from=SOURCE_GUSTS, sources=(SOURCE_GUSTS,), gust=window.gust,
            )
            for window in gusts.windows
        ]
        if planned := join_windows([*([alert] if alert is not None else []), *found], now):
            return planned, gusts
        status = STATUS_NO_GUSTS if gusts.no_gusts else STATUS_NONE if gusts.known else STATUS_NO_FORECAST
        if alert is not None and (alert.status not in NO_STORM or status == STATUS_NONE):
            return [alert], gusts  # what the warning entity says: it does not know, or both say that there is none
        return [StormWindow(status, sources=(SOURCE_GUSTS,))], gusts

    def storm_hash(self):
        """What the storm warning gives the plan, for plan_inputs_hash(): the warning entity's state, and with the gusts their storms
        (not the forecast itself, which changes at every read, nor how strong the gusts are: the plan only uses the hours)."""
        alert = self._snap.storm_alert if self._snap else None
        if self._snap is None or not self._snap.storm_gusts:
            return alert
        gusts = self.storm_gust_forecast()
        return alert, [(window.start, window.end) for window in gusts.windows], gusts.known, gusts.no_gusts, gusts.lost, gusts.missing

    def storm_buffer(self) -> tuple[float, str]:
        """The part added to the need for a forecast that is off: what the last days measured, at least 20 %."""
        today = self.now().date()
        first = (today - datetime.timedelta(days=FORECAST_AUTO_DAYS)).isoformat()
        days = [day for date, day in self.analysis_db["days"].items() if first <= date < today.isoformat() and isinstance(day, dict)]
        buffer, source = forecast_buffer(forecast_errors(days), self.forecast_type, FORECAST_AUTO_MIN_DAYS)
        periods = self.holiday_periods()
        if source == "default" and periods:
            # no measured days in the window because a holiday has no normal hours to score: the last measured days before the
            # latest holiday keep the buffer (a long holiday must not drop it to the minimum)
            since = max(start for start, _ in periods).date().isoformat()
            # only days with a recorded forecast: with two holidays close together the first one's days would fill the window
            before = [
                day for date, day in sorted(self.analysis_db["days"].items())
                if date < since and isinstance(day, dict) and isinstance(day.get("forecast"), dict) and day["forecast"].get("hours")
            ]
            buffer, source = forecast_buffer(forecast_errors(before[-FORECAST_AUTO_DAYS:]), self.forecast_type, FORECAST_AUTO_MIN_DAYS)
            if source == "measured":
                source = "measured_before_holiday"
        return buffer, source

    def storm_setup(self, hours: list, gross_kwh: dict, efficiency: float, step: float) -> StormPlan | None:
        """Give the plan hours the level to keep (floor, floor_ahead) and publish the status. None without the option.

        gross_kwh: hour timestamp -> forecast house kWh of the hour with no solar (the part of the hour that is left in the
        current hour), for every hour of the forecast, also one without a price. The standby use the plan counts on (switch
        standby_drain_in_plan) is taken from the battery too: it is added to every hour with a forecast (as house kWh, the
        whole hour). The levels are rounded up to the optimiser's grid, so the DP can reach exactly what is asked.
        """
        found = self.storm_windows()
        if found is None:
            return None
        windows, gusts = found
        solar = self.config["solar"]
        minimum, maximum = solar["powerwall_battery_level_min"], solar["powerwall_battery_level_max"]
        buffer, source = self.storm_buffer()
        # battery side -> what it is worth as house kWh. Kept also where a measured discharging curve may hold it: the level
        # is a safety reserve, and the house's power in the storm is not known
        drain = self.standby_drain_kwh() * efficiency
        if drain > 0.0:
            # an hour without a forecast (None or 0) stays one: a need that is not known is never taken as known
            gross_kwh = {timestamp: kwh + drain if isinstance(kwh, (int, float)) and kwh > 0.0 else kwh for timestamp, kwh in gross_kwh.items()}
        size = self.battery_size_used()[0]
        plan = join_plans([storm_plan(window, hours, gross_kwh, efficiency, size, minimum, maximum, buffer, source) for window in windows])
        for hour in hours:
            floor = plan.floors.get(hour.timestamp)
            if floor is not None:
                hour.floor = min(minimum + math.ceil((floor - minimum) / step - 1e-9) * step, maximum)
        ahead = None
        for hour in reversed(hours):
            if hour.floor is not None:
                ahead = hour.floor if ahead is None else max(ahead, hour.floor)
            hour.floor_ahead = ahead
        plan.floors = {hour.timestamp: hour.floor for hour in hours if hour.floor is not None}
        self.storm_state = {"plan": plan, "outcome": None, "gusts": gusts}
        self.storm_publish()
        return plan

    def storm_status(self, plan: StormPlan, hours: list) -> str:
        """The status of the sensor: the window's, or later when it starts after the hours the plan covers."""
        window = plan.window
        if window.planned and not plan.floors and hours and window.start is not None and window.start >= hours[-1].timestamp + datetime.timedelta(hours=1):
            return STATUS_LATER
        return window.status

    def storm_outcome(self, hours: list, levels: list[float], plan_name: str) -> None:
        """How far the plan that controls the battery is from the levels it was asked to keep (0: all of them are kept)."""
        state = getattr(self, "storm_state", None)
        if not state:
            return
        short = max((hour.floor - level for hour, level in zip(hours, levels) if hour.floor is not None), default=0.0)
        state["outcome"] = {"plan": plan_name, "short_percent": round(max(short, 0.0), 1)}
        self.storm_publish()

    def _storm_notice(self, status: str, window, floors: dict) -> None:
        """The push notification of a storm: coming and going on are one problem (pushed once), over only on an explicit answer
        (the warning ended, is gone, or is no longer one that counts). With the gust forecast it is over when the warning entity says so
        and the forecast has nothing left of a storm it found (a forecast that never found one, because it is missing, does not hold
        the message back). A warning that can't be read or an entity that is unavailable
        says nothing, and a warning far ahead (later) is not a storm yet. Only the final status of the plan counts (storm_finish):
        a plan without prices never finishes, and says nothing."""
        if status in (STATUS_ACTIVE, STATUS_COMING):
            def shown(value):
                return value.strftime("%d/%m %H:%M") if isinstance(value, datetime.datetime) else "–"

            params = {} if window.gust is None else {
                "_text": "both" if SOURCE_WARNING in window.sources else "gusts",
                "gust": self.gust_text(window.gust), "limit": self.gust_text(self.storm_gust_limit()),
            }
            self.notice(
                "storm", True, level=window.level if window.level is not None else "–", start=shown(window.start), end=shown(window.end),
                keep=f"{max(floors.values()):.0f}" if floors else "–", **params,
            )
        elif status in NO_STORM or self._gusts_are_over(status):
            self.notice("storm", False)
        else:
            self.notice("storm", None)  # later, unreadable, no start, invalid, entity unavailable: not judged (also not an earlier True)

    def _gusts_are_over(self, status: str) -> bool:
        """The status is the gust forecast's own (not known, or no gusts in it) and no hour of a storm it found is left to wait for."""
        state = getattr(self, "storm_state", None) or {}
        gusts = state.get("gusts")
        return (
            gusts is not None and not gusts.lost and status in (STATUS_NO_GUSTS, STATUS_NO_FORECAST)
            and state["plan"].window.sources == (SOURCE_GUSTS,)
        )

    def _gust_unit(self) -> str:
        return shown_unit((self._snap.storm_gusts or {}).get("unit") if self._snap is not None else None)

    def gust_text(self, speed: float) -> str:
        """A gust in the unit of the weather entity ("28 m/s", "101 km/h")."""
        unit = self._gust_unit()
        return f"{shown_speed(speed, unit):g} {unit}"

    def storm_cause(self, window: StormWindow) -> str:
        """What says that there is a storm, in words: the warning, the forecast gusts or both ("" for a window that is not planned)."""
        if not window.planned:
            return ""
        causes = []
        if SOURCE_WARNING in window.sources:
            causes.append(self.t("ui.storm.cause_warning", level=window.level if window.level is not None else "–"))
        if window.gust is not None:
            causes.append(self.t("ui.storm.cause_gusts", gust=self.gust_text(window.gust)))
        return " + ".join(causes)

    def _publish_gusts(self, plan: StormPlan, gusts: GustForecast, iso) -> None:
        """The attributes of the gust forecast (only with the option)."""
        def text(moment: int) -> str:
            return datetime.datetime.fromtimestamp(moment, self._snap.tz).strftime("%d/%m %H:%M")

        unit, limit = self._gust_unit(), self.storm_gust_limit()
        known = gusts.highest is not None
        fetched = (self._snap.storm_gusts or {}).get("fetched")
        for key, value in (
            ("sources", list(plan.window.sources) if plan.window.planned else []),
            ("cause", self.storm_cause(plan.window) or "–"),
            ("gust_unit", unit),
            ("gust_limit", shown_speed(limit, unit)),
            ("highest_gust", shown_speed(gusts.highest, unit) if known else None),
            ("highest_gust_text", f"{self.gust_text(gusts.highest)} ({text(gusts.highest_at)})" if known else "–"),
            ("forecast_read", datetime.datetime.fromtimestamp(fetched, self._snap.tz).isoformat(timespec="minutes") if fetched else None),
            # True: the forecast has had no gusts for so long that the repair says so (management/health_checks/), None: not judged
            ("gusts_missing", gusts.missing),
            ("windows", [
                {
                    "start": iso(part.window.start), "end": iso(part.window.end), "sources": list(part.window.sources),
                    "expected_use_kwh": round(part.need_kwh, 2), "keep_percent": round(max(part.floors.values()), 1) if part.floors else None,
                }
                for part in (plan.parts or [plan]) if part.window.planned
            ]),
        ):
            self.set_attr("storm_warning", key, value)

    def storm_publish(self) -> None:
        """The state and attributes of sensor.<prefix>_storm_warning."""
        state = getattr(self, "storm_state", None)
        if not state:
            return
        plan: StormPlan = state["plan"]
        window = plan.window
        floors = plan.floors
        first = min(floors) if floors else None
        status = state.get("status") or window.status
        self.set_state("storm_warning", status)
        if state.get("status"):  # (the final status of the plan: storm_setup and storm_outcome publish the window's own, not final)
            self._storm_notice(status, window, floors)
        outcome = state.get("outcome") or {}

        tz = self._snap.tz if self._snap is not None else None

        def iso(value):
            """Timezone aware, like the other sensors that publish a time (the engine's times are naive local)."""
            return value.replace(tzinfo=tz).isoformat() if isinstance(value, datetime.datetime) else None

        self.set_attr("storm_warning", "awareness_level", window.level)
        self.set_attr("storm_warning", "awareness_type", window.kind)
        self.set_attr("storm_warning", "start", iso(window.start))
        self.set_attr("storm_warning", "end", iso(window.end))
        self.set_attr("storm_warning", "end_from", window.end_from)
        self.set_attr("storm_warning", "expected_use_kwh", round(plan.need_kwh, 2))
        self.set_attr("storm_warning", "buffer_percent", round(plan.buffer * 100.0))
        self.set_attr("storm_warning", "buffer_from", plan.buffer_from)
        self.set_attr("storm_warning", "needed_percent", round(plan.need_percent, 1))
        self.set_attr("storm_warning", "needed_capped", plan.capped)
        self.set_attr("storm_warning", "need_complete", plan.complete)  # False: an hour of the warning has no forecast yet
        self.set_attr("storm_warning", "keep_from", iso(first))
        self.set_attr("storm_warning", "keep_percent", round(max(floors.values()), 1) if floors else None)
        if state.get("gusts") is not None:
            self._publish_gusts(plan, state["gusts"], iso)
        self.set_attr("storm_warning", "plan", outcome.get("plan"))
        self.set_attr("storm_warning", "short_percent", outcome.get("short_percent"))

    def storm_finish(self, plan: StormPlan | None, hours: list) -> None:
        """The status that is published when the plan is done (a window after the plan's hours is "later")."""
        state = getattr(self, "storm_state", None)
        if plan is None or not state:
            return
        state["status"] = self.storm_status(plan, hours)
        self.storm_publish()

    def storm_reason(self, ctx, plan: StormPlan, at: datetime.datetime) -> str:
        """The line of a plan entry that is for the storm: the level kept and what it is from."""
        part = plan.part_at(at)
        window = part.window
        level = plan.floors.get(at) or max(plan.floors.values(), default=0.0)
        reason = ctx.r(
            "storm_keep",
            level=f"{level:.0f}",
            time=window.start.strftime("%d/%m %H:%M") if window.start else "–",
            kwh=f"{part.need_kwh:.1f}",
            buffer=f"{plan.buffer * 100.0:.0f}",
        )
        # with the gust forecast the line says which of the two it is for
        return f"{reason} ({self.storm_cause(window)})" if (getattr(self, "storm_state", None) or {}).get("gusts") is not None else reason

    def storm_floor_now(self) -> float:
        """The level (%) the battery has to have at the end of the hour that is going on, 0 without a storm level."""
        state = getattr(self, "storm_state", None)
        if not state:
            return 0.0
        return state["plan"].floors.get(reset_time_to_hour(self.now()), 0.0)

    def apply_storm_to_rules(self, ctx) -> bool:
        """The rules control the battery: the hours enforce_storm_floor() changed in the rules' plan are changed in the plan.

        Returns True when the plan changed.
        """
        state = getattr(self, "storm_state", None)
        if not state:
            return False
        return self.apply_level_changes(
            ctx, getattr(self, "rule_storm", None) or {}, STORM_RULE, "title.storm", "title.storm_hold",
            lambda timestamp: self.storm_reason(ctx, state["plan"], timestamp), getattr(self, "rule_storm_old", None) or (),
        )

    def apply_level_changes(self, ctx, changes: dict, rule: str, title: str, hold_title: str, reason_of, use_old=()) -> bool:
        """Change the hours of the rules' plan that a level to keep needs ({hour: (before, after, kWh, price)}).

        A charge becomes a charge session (the same entry the optimiser plan makes), a cancelled sale is dropped and the
        hour holds (or runs normally). Also used by the battery level target (engine/level_target.py) and the hours the user has chosen (engine/grid_hours.py), with their own rule, titles
        and reason. use_old: the held hours that may still use energy older than the max. age. Returns True when the plan changed.
        """
        changed = False
        for timestamp, (before, after, kwh, price) in sorted(changes.items()):
            plan_day = ctx.charging_plan.get(days_between(ctx.current_hour, timestamp))
            if plan_day is None:
                continue
            reason = reason_of(timestamp)
            if after == "grid_charging" and kwh >= 0.1:  # a few Wh is not worth a charge hour
                decimals = price_decimals(self.config)
                for period in [ts for ts in plan_day["force_discharge_timestamps"] if reset_time_to_hour(ts) == timestamp]:
                    del plan_day["force_discharge_timestamps"][period]
                # the hour's kWh are the whole hour's charge: what a rule already planned in it (one session per price period with
                # 15 minute prices) is replaced, not added to, and the totals follow
                earlier = [ts for ts, item in list(ctx.charge_hours.items()) if isinstance(ts, datetime.datetime) and reset_time_to_hour(ts) == timestamp and isinstance(item, dict)]
                earlier_cost = sum(ctx.charge_hours[ts]["Cost"] or 0.0 for ts in earlier)
                earlier_kwh = sum(ctx.charge_hours[ts]["kWh"] for ts in earlier)
                for ts in earlier:
                    del ctx.charge_hours[ts]
                    plan_day["charging_sessions"].pop(ts, None)
                plan_day["force_powerwall_max_hours_old_discharge_timestamps"].pop(timestamp, None)
                for blocked in [ts for ts in plan_day["blocked_solar_charge_timestamps"] if reset_time_to_hour(ts) == timestamp]:
                    del plan_day["blocked_solar_charge_timestamps"][blocked]
                # in the cheapest price periods of the hour, like the optimiser's charge hours (split_hour_charge)
                cost = added_kwh = 0.0
                for period, period_kwh, period_price in self.split_hour_charge(ctx, timestamp, kwh, price):
                    percentage = ctx.kwh_to_percentage(period_kwh) * ctx.efficiency
                    # (an hour the user has chosen can be without a price: its cost is not known, and never 0)
                    known = period_price is not None
                    session = {
                        "Cost": round(period_kwh * period_price, decimals) if known else None, "kWh": round(period_kwh, 2),
                        "battery_level": round(percentage, 2), "Price": round(period_price, decimals) if known else None, rule: True,
                    }
                    price_text = f"{period_price:.2f}" if known else "?"
                    ctx.charge_hours[period] = session
                    cost += session["Cost"] or 0.0
                    added_kwh += session["kWh"]
                    self.add_charging_session_to_day(
                        ctx,
                        period,
                        days_between(ctx.current_hour, period),
                        reason=(
                            f"<details><summary>{emoji_parse({rule: True})}{ctx.r(title)} ({price_text}/{percentage:.0f}%)</summary>"
                            f"{ctx.r('charging_at', kwh=f'{period_kwh:.2f} kWh', price=f'{price_text} {ctx.valuta_kwh}')}<br>{reason}"
                            "</details>"
                        ),
                    )
                plan_day["total_cost"] += cost - earlier_cost
                ctx.totals[:] = round(ctx.totals[0] + cost - earlier_cost, decimals), round(ctx.totals[1] + added_kwh - earlier_kwh, 2)
                changed = True
            elif after == "force_discharge":
                # a sale that the level caps: the sale periods of the hour together sell no more than kwh
                periods = [ts for ts in plan_day["force_discharge_timestamps"] if reset_time_to_hour(ts) == timestamp]
                total = sum(plan_day["force_discharge_timestamps"][ts]["kwh"] for ts in periods)
                if total > 0.0 and kwh < total:
                    for ts in periods:
                        entry = plan_day["force_discharge_timestamps"][ts]
                        entry["profit"] *= kwh / total
                        entry["kwh"] *= kwh / total
                    changed = True
            elif before == "blocked_solar_charge":
                # the sun of the hour is stored instead of sold: the battery level target asks for it, or a charge for the storm was
                # planned in the hour and the sun gives (nearly) all of it, so there is nothing left to buy
                for period in [ts for ts in plan_day["blocked_solar_charge_timestamps"] if reset_time_to_hour(ts) == timestamp]:
                    del plan_day["blocked_solar_charge_timestamps"][period]
                changed = True
            elif before in ("force_discharge", "discharge_allowed"):
                for period in [ts for ts in plan_day["force_discharge_timestamps"] if reset_time_to_hour(ts) == timestamp]:
                    del plan_day["force_discharge_timestamps"][period]
                if after == "discharge_allowed":
                    if timestamp not in plan_day["discharge_timestamps"]:
                        plan_day["discharge_timestamps"].append(timestamp)
                else:
                    if timestamp in plan_day["discharge_timestamps"]:
                        plan_day["discharge_timestamps"].remove(timestamp)
                    if timestamp not in use_old:
                        # held although the energy is old: the max. age entry would use the battery in the hour after all
                        plan_day["force_powerwall_max_hours_old_discharge_timestamps"].pop(timestamp, None)
                    plan_day["blocked_discharge_timestamps"][timestamp] = (
                        f"<details><summary>{emoji_parse({rule: True})}{ctx.r(hold_title)}</summary>{reason}</details>"
                    )
                changed = True
        return changed
