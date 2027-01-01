"""Quiet hours (switch quiet_hours) and the hours the user chooses one by one (the action choose_hours): the engine's part.

The decision for an hour is utils/grid_hours.py hour_decision(), and everything here asks it:

 * the rules: kwh_available_in_hour() has no room for grid charging in a closed hour, so no rule can plan one, and an hour the user
   has chosen is booked before the rules run, so what it gives is not bought again in another hour (chosen_hours_planner());
 * the optimiser: OptimizerHour.grid (grid_hours_mark());
 * the live control: current_hour_in_charge_hours() gives no charge session in a closed hour, also when the plan is an old one.

A closed hour is released when storm preparation needs it (any closed hour), or when a battery level target does (only quiet hours, with
the switch quiet_hours_charge_when_needed): as few as possible, the cheapest first (release_hours()). Such an hour charges only what
it was released for. Nothing here is above the main fuse, the charge limit, the battery's own limits or the temperature stop: those
are held where they always were.

With the switch off and no hour chosen grid_hours_status() is None, nothing here runs, and the plan is exactly the one without it. The
what-if replay has neither (planner/replay.py).
"""
from __future__ import annotations

import datetime
import logging
from dataclasses import replace

from ..utils.grid_hours import (
    CHARGE,
    CLOSED,
    FOR_STORM,
    FOR_TARGET,
    FORCED,
    FREE,
    QUIET,
    SKIPPED,
    clock_text,
    current_choices,
    hour_decision,
    local_hour,
    may_charge,
    plan_choices,
    quiet_clock_hours,
)
from ..utils.helpers import average, days_between, reset_time_to_hour
from .optimizer import (
    CHOSEN_HOUR_RULE,
    GRID_CLOSED,
    GRID_FORCED,
    GRID_RELEASED,
    HOLD,
    LEVEL_TARGET_MARGIN,
    MIN_GRID_CHARGE_KWH,
    OptimizerConfig,
    OptimizerHour,
    level_at_target,
    set_target_needs,
    simulate,
    step_hour,
)

_LOGGER = logging.getLogger(__name__)

# % a target has to be missed by, and the closed hours have to cost it, before the user is told that they are the reason
MISSED_MARGIN = 0.5

# the part of the plan's charge rate the closed hours are released by: a battery that charges a little slower than planned (the main fuse,
# a cold or a nearly full battery) still reaches the level. The hours only become possible: what is charged in them is the plan's choice
RELEASE_RATE = 0.9

# what became of a chosen hour (attribute grid_hours of the action sensor, texts ui.grid_hours.result_<code>)
RESULT_CHARGES = "charges"
RESULT_FULL = "battery_full"
RESULT_SUN = "sun"
RESULT_NOT_SUPPORTED = "not_supported"
RESULT_CLOSED = "no_charge"
RESULT_STORM = "storm"
RESULT_WAITING = "waiting"
# the chosen hour going on, while something above the user's choice holds the charge
RESULT_FUSE = "main_fuse"
RESULT_TEMPERATURE = "temperature"


def highest_level(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, closed: set[int], index: int, target: bool
) -> float:
    """The highest level (%) the battery can have in hours[index] (at the time of its target, or at its end): every hour charges all it
    can, a closed one only from the sun, and nothing is used on the way."""
    hold = "discharge_allowed" if HOLD in cfg.unsupported else HOLD
    level = start_level
    for position in range(index + 1):
        action = hold if position in closed or "grid_charging" in cfg.unsupported else "grid_charging"
        end = step_hour(hours[position], level, action, cfg)[0]
        if position == index and target:
            return level_at_target(hours[position], level, action, cfg, None, end)
        level = end
    return level


def release_hours(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, goals: list[tuple[int, float, bool]], closed: set[int],
    groups: list[set[int]], keep: bool = False,
) -> set[int]:
    """The closed hours that have to be released for the goals [(index, level %, whether it is the level at the time of a target)].

    A goal the open hours can reach releases nothing. Else the cheapest hours up to it are released one by one until it is reached, the
    first group before the next. A cheap hour is never closed again because a dearer one alone would do: the hour going on has less and
    less left to give, and a later, dearer hour could always take its place. An hour that doesn't raise the level is never released,
    also when the goal can't be reached at all. keep: the hour going on (index 0) was released already, and stays so as long as a goal
    is above the battery level and the hour helps it (not one the user has closed since, when no group has it)."""
    released: set[int] = set()
    if keep and hours and any(0 in group for group in groups) and any(
        start_level < aim and highest_level(hours, start_level, cfg, closed - {0}, index, target)
        > highest_level(hours, start_level, cfg, closed, index, target) + 1e-6
        for index, aim, target in goals
    ):
        released.add(0)
    for index, aim, target in goals:
        margin = LEVEL_TARGET_MARGIN if target else 1e-6

        def reach(free: set[int], index: int = index, target: bool = target) -> float:
            return highest_level(hours, start_level, cfg, closed - free, index, target)

        level = reach(released)
        for group in groups:
            for candidate in sorted((item for item in group if item <= index), key=lambda item: (hours[item].buy, item)):
                if level >= aim - margin:
                    break
                if candidate in released:
                    continue
                raised = reach(released | {candidate})
                if raised > level + 1e-6:
                    released.add(candidate)
                    level = raised
    return released


class GridHours:
    """The engine part: what the user has decided for the hours of the plan, and what became of it."""

    def grid_hours_status(self) -> dict | None:
        """{"quiet": clock hours, "choices": {plan hour: choice}} of this job, None without the switch and without a chosen hour."""
        if "grid_hours" in self._job_cache:
            return self._job_cache["grid_hours"]
        on = self.enabled("quiet_hours")
        quiet = quiet_clock_hours(self.setting("quiet_hours_start"), self.setting("quiet_hours_end")) if on else frozenset()
        stored = (self._snap.grid_choices if self._snap is not None else None) or {}
        tz = self._full_charge_tz()
        now = self._full_charge_now()
        chosen = current_choices(stored, now) if stored and tz is not None else {}
        status = {
            "on": on, "quiet": quiet, "chosen": chosen, "choices": plan_choices(chosen, now, tz) if chosen else {},
        } if on or chosen else None
        self._job_cache["grid_hours"] = status
        return status

    def grid_hours_hash(self) -> tuple | None:
        """What the plan depends on: it is made again when a choice is made or removed, or its hour is over."""
        status = self.grid_hours_status()
        if status is None:
            return None
        return (
            tuple(sorted(status["quiet"])), self.enabled("quiet_hours_charge_when_needed"),
            tuple(status["choices"].items()), tuple(status["chosen"].items()),
            self._chosen_hour_stopped(status),  # what the user is told about the hour going on
        )

    def _chosen_hour_stopped(self, status: dict) -> str | None:
        """What holds the charge of the chosen hour going on right now: RESULT_TEMPERATURE (the temperature is not known counts too),
        RESULT_FUSE (the main fuse has no room for the least charge), None when nothing does or the hour is not chosen for charging."""
        if status["choices"].get(reset_time_to_hour(self.now())) != CHARGE:
            return None
        if self.battery_temperature_state()[2]:
            return RESULT_TEMPERATURE
        return RESULT_FUSE if self._snap is not None and self._snap.fuse_stops else None

    def grid_hour_decision(self, timestamp: datetime.datetime) -> str:
        """The decision for the hour of a time of the plan (naive local)."""
        status = self.grid_hours_status()
        return FREE if status is None else hour_decision(reset_time_to_hour(timestamp), status["quiet"], status["choices"])

    def grid_charge_allowed_now(self) -> bool:
        """The live control: whether the plan's charge session of the hour going on may run. The same decision as the plan's, asked
        again now, so a plan that could not be made again never charges in an hour that has been closed since."""
        now = self.now()
        return may_charge(self.grid_hour_decision(now), self._released_for(reset_time_to_hour(now)))

    def _released_for(self, hour: datetime.datetime) -> tuple:
        """What the last plan that was finished released the hour for (a plan that is being made, or failed, says nothing)."""
        return ((getattr(self, "grid_hours_done", None) or {}).get("released") or {}).get(hour, ())

    def closed_hour_now(self) -> bool:
        """A calculation has failed: whether the hour going on is one the grid may not charge in, so a charge that runs is stopped at
        once. Storm preparation goes first: when no plan has been made since the start, a storm warning that is read may be the reason."""
        if self.grid_charge_allowed_now():
            return False
        if getattr(self, "grid_hours_done", None) is None:
            entities = self.config["home"]["entity_ids"]
            return not (entities.get("storm_warning_entity_id") or entities.get("storm_gust_entity_id"))
        return True

    # ------------------------------------------------------------------ #
    # The plan
    # ------------------------------------------------------------------ #

    def grid_hours_setup(self) -> None:
        """What is decided for this plan. None when nothing is."""
        status = self.grid_hours_status()
        self.grid_hours_plan = None if status is None else {
            "released": {},  # plan hour -> what it was released for
            "missed": [],  # (the time of a battery level target, the highest level it can have, its level)
            "changes": {},  # the hours the rules' plan is changed in (apply_level_changes())
            "unpriced": [],  # the chosen hours without a price (a list: the debug export writes this as it is)
            "sales": [],  # the index of the sales of the rules' plan that a chosen hour would buy back for more
        }

    def chosen_hours_planner(self, ctx) -> None:
        """The hours the user has chosen to charge in, booked before any rule: what they give is then not bought in another hour."""
        status = self.grid_hours_status()
        if status is None or not self._can_charge_from_grid():
            return
        for hour in sorted(status["choices"]):
            data = ctx.charging_plan.get(days_between(ctx.current_hour, hour))
            if hour < ctx.current_hour or status["choices"][hour] != CHARGE or data is None:
                continue
            flow = data["battery_level_flow"].get(hour.hour)
            level = flow[0] if flow else ctx.get_battery_level()
            room = ctx.percentage_to_kwh(max(ctx.config["solar"]["powerwall_battery_level_max"] - level, 0.0)) / ctx.efficiency
            solar = self.solar_kwh_in_hour(ctx.charging_plan, ctx.current_hour, ctx.max_kwh_charging, hour)
            free = sum(
                self.kwh_available_in_hour(ctx.charge_hours, ctx.charging_plan, ctx.current_hour, ctx.max_kwh_charging, period)[1]
                for period in self.periods_of_hour_by_price(ctx, hour) or [hour]
            )
            kwh = min(free, max(room - solar, 0.0))
            price = ctx.grid_hour_prices.get(hour)
            if self._change_chosen(ctx, {hour: ("discharge_allowed", "grid_charging", kwh, price)}):
                self.add_charging_to_days(ctx, hour)

    def _can_charge_from_grid(self) -> bool:
        return self.supported_action("grid_charging") == "grid_charging"

    def _change_chosen(self, ctx, changes: dict) -> bool:
        return self.apply_level_changes(
            ctx, changes, CHOSEN_HOUR_RULE, "title.chosen_hour", "title.chosen_hour_hold", lambda timestamp: ctx.r("chosen_hour")
        )

    def grid_hours_unpriced(self, timestamp: datetime.datetime) -> bool:
        """An hour of the plan without a price that is planned all the same: the user has chosen to charge in it."""
        plan = getattr(self, "grid_hours_plan", None)
        if not plan or self.grid_hour_decision(timestamp) != FORCED or not self._can_charge_from_grid():
            return False
        plan["unpriced"].append(timestamp)
        return True

    def grid_hours_mark(self, hours: list[OptimizerHour], actions: list, limits: list) -> None:
        """Give the plan hours what the user has decided (OptimizerHour.grid), and the rules' plan its chosen hours at the full rate."""
        plan = getattr(self, "grid_hours_plan", None)
        if not plan:
            return
        known = average([hour.buy for hour in hours if hour.priced])
        for index, hour in enumerate(hours):
            if not hour.priced:
                hour.buy = known  # only what the plan compares with: the cost itself is not known
            decision = self.grid_hour_decision(hour.timestamp)
            if decision in CLOSED:
                hour.grid = GRID_CLOSED
            elif decision == FORCED and self._can_charge_from_grid():
                hour.grid = GRID_FORCED
                actions[index], limits[index] = "grid_charging", None

    def grid_hours_sales(
        self, hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value: float, actions: list, limits: list
    ) -> None:
        """The rules' plan: a sale before a chosen hour whose energy the chosen hour buys back for more is not made (the rules decided it
        without knowing that). actions and limits are changed; the plan itself follows with grid_hours_changes()."""
        plan = getattr(self, "grid_hours_plan", None)
        chosen = [index for index, hour in enumerate(hours) if hour.grid == GRID_FORCED]
        if not plan or not chosen or cfg.battery_size <= 0.0:
            return
        sales = [index for index in range(chosen[-1]) if actions[index] == "force_discharge"]
        if not sales:
            return
        now = simulate(hours, start_level, cfg, actions, end_value, limits)
        for index in sorted(sales, key=lambda item: hours[item].sell):
            kept, kept_limits = list(actions), list(limits)
            kept[index], kept_limits[index] = "discharge_allowed", None
            without = simulate(hours, start_level, cfg, kept, end_value, kept_limits)
            if without.total < now.total - 0.005 * cfg.price_scale and sum(without.grid_kwh[i] for i in chosen) < sum(now.grid_kwh[i] for i in chosen):
                actions[index], limits[index], now = "discharge_allowed", None, without
                plan["sales"].append(index)

    def grid_hours_changes(self, hours: list, booked: dict, before: list, actions: list, planned) -> None:
        """What the chosen hours of the rules' plan really are: the kWh the battery takes in them (planned: simulate() of the rules'
        plan), or a hold when it is full. booked: the kWh the plan has, before: its actions before the hours were chosen."""
        plan = getattr(self, "grid_hours_plan", None)
        if not plan:
            return
        for index in plan["sales"]:
            if actions[index] == "discharge_allowed":  # (else a storm level or a target has decided the hour)
                plan["changes"][hours[index].timestamp] = ("force_discharge", "discharge_allowed", 0.0, hours[index].buy)
        for index, hour in enumerate(hours):
            if hour.grid != GRID_FORCED:
                continue
            kwh, price = planned.grid_kwh[index], hour.buy if hour.priced else None
            if kwh >= MIN_GRID_CHARGE_KWH:
                if abs(booked.get(hour.timestamp, 0.0) - kwh) > 0.05:
                    plan["changes"][hour.timestamp] = (before[index], "grid_charging", kwh, price)
            elif before[index] in ("force_discharge", "discharge_allowed") and self.supported_action(HOLD) == HOLD:
                plan["changes"][hour.timestamp] = (before[index], HOLD, 0.0, price)

    def apply_chosen_hours_to_rules(self, ctx) -> bool:
        """The rules control the battery: grid_hours_changes() in their plan. Returns True when the plan changed."""
        plan = getattr(self, "grid_hours_plan", None)
        return bool(plan and plan["changes"]) and self._change_chosen(ctx, plan["changes"])

    def grid_hours_for_storm(self, hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig) -> None:
        """Release the closed hours the level of a storm warning needs: quiet hours first, then the hours the user has closed."""
        goals = [(index, hour.floor, False) for index, hour in enumerate(hours) if hour.floor is not None]
        self._grid_hours_release(hours, start_level, cfg, goals, FOR_STORM, (QUIET, SKIPPED))

    def grid_hours_for_target(self, hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig) -> None:
        """Release the quiet hours the battery level target needs (switch quiet_hours_charge_when_needed), and find the targets that
        are missed because of the hours that stay closed."""
        plan = getattr(self, "grid_hours_plan", None)
        if not plan or not any(hour.grid in (GRID_CLOSED, GRID_RELEASED) for hour in hours):
            return
        goals = [(index, hour.target, True) for index, hour in enumerate(hours) if hour.target is not None]
        if self.enabled("quiet_hours_charge_when_needed"):
            self._grid_hours_release(hours, start_level, cfg, goals, FOR_TARGET, (QUIET,))
        # what the targets ahead need of every hour depends on the hours that can charge
        set_target_needs(hours, cfg)
        self.level_target_plan["needs"] = {hour.timestamp: hour.target_need for hour in hours if hour.target_need is not None}
        closed = {
            index for index, hour in enumerate(hours)
            if hour.grid == GRID_CLOSED or (hour.grid == GRID_RELEASED and FOR_TARGET not in hour.grid_for)
        }
        for index, aim, _ in goals:
            level = highest_level(hours, start_level, cfg, closed, index, True)
            if level < aim - MISSED_MARGIN and highest_level(hours, start_level, cfg, set(), index, True) > level + MISSED_MARGIN:
                at = next((target.at for target in self.level_target_plan["targets"] if target.hour == hours[index].timestamp), None)
                plan["missed"].append((at, round(level, 1), aim))

    def _grid_hours_release(self, hours, start_level, cfg, goals, need: str, decisions: tuple[str, ...]) -> None:
        plan = getattr(self, "grid_hours_plan", None)
        if not plan or not goals or cfg.battery_size <= 0.0 or "grid_charging" in cfg.unsupported:
            return
        closed = {index for index, hour in enumerate(hours) if hour.grid in (GRID_CLOSED, GRID_RELEASED)}
        groups = [{index for index in closed if self.grid_hour_decision(hours[index].timestamp) == decision} for decision in decisions]
        keep = bool(hours) and need in self._released_for(hours[0].timestamp)
        for index in release_hours(hours, start_level, replace(cfg, max_charge=cfg.max_charge * RELEASE_RATE), goals, closed, groups, keep):
            hour = hours[index]
            hour.grid, hour.grid_for = GRID_RELEASED, (*hour.grid_for, need)
            plan["released"][hour.timestamp] = hour.grid_for

    # ------------------------------------------------------------------ #
    # What the user sees
    # ------------------------------------------------------------------ #

    def grid_hours_finish(self, charge_hours: dict, charging_plan: dict) -> None:
        """What became of the chosen hours in the plan that controls the battery, and the notification of a target that is missed."""
        status, plan = self.grid_hours_status(), getattr(self, "grid_hours_plan", None)
        self._grid_hours_notice(plan)
        if status is None or not plan:
            return
        kwh: dict = {}
        for period, session in charge_hours.items():
            if isinstance(period, datetime.datetime) and isinstance(session, dict):
                hour = reset_time_to_hour(period)
                kwh[hour] = kwh.get(hour, 0.0) + session["kWh"]
        plan["used"] = {hour: needs for hour, needs in sorted(plan["released"].items()) if kwh.get(hour, 0.0) > 0.0}
        tz, plan["results"] = self._full_charge_tz(), []
        current, stopped = reset_time_to_hour(self.now()), self._chosen_hour_stopped(status)
        for start, choice in status["chosen"].items():
            hour = local_hour(start, tz)
            data = charging_plan.get(days_between(current, hour)) or {}
            flow = (data.get("battery_level_flow") or {}).get(hour.hour)
            planned = kwh.get(hour, 0.0)
            if hour not in status["choices"] or flow is None or self._second_repeated(start, hour, tz, status):
                result, planned = RESULT_WAITING, 0.0
            elif choice != CHARGE:
                result = RESULT_STORM if planned > 0.0 else RESULT_CLOSED
            elif planned > 0.0:
                result = stopped if stopped and hour == current else RESULT_CHARGES
            elif not self._can_charge_from_grid():
                result = RESULT_NOT_SUPPORTED
            else:
                solar = data.get("solar_kwh_prediction") or []
                sun = hour.hour < len(solar) and (solar[hour.hour] or 0.0) > 0.0
                full = bool(flow) and flow[0] >= self.config["solar"]["powerwall_battery_level_max"] - MISSED_MARGIN
                result = RESULT_SUN if sun and not full else RESULT_FULL
            plan["results"].append({
                "start": start.astimezone(tz), "choice": choice, "result": result, "kwh": round(planned, 2),
                "price_known": hour not in plan["unpriced"],
            })

    def _second_repeated(self, start: datetime.datetime, hour: datetime.datetime, tz, status: dict) -> bool:
        """The second of the repeated hours of the autumn while the plan's hour is still the first one (that has a choice too)."""
        return any(other != start and other < start and local_hour(other, tz) == hour for other in status["chosen"])

    def _grid_hours_notice(self, plan: dict | None) -> None:
        """Push notification, once: the battery level target can't be reached because of the closed hours. Not judged while no target
        has its prices (every night's new target would be a new problem), nor without a battery level."""
        target = getattr(self, "level_target_plan", None)
        if plan and plan["missed"] and target and target["level_known"]:
            at, expected, level = plan["missed"][0]
            self.notice(
                "level_target_closed", True, time=at.strftime("%d/%m %H:%M") if at else "–", expected=f"{expected:.0f}", level=f"{level:.0f}"
            )
        elif not plan or not target or (target["targets"] and target["level_known"]):
            self.notice("level_target_closed", False)

    def grid_hours_summary(self) -> dict | None:
        """The attribute grid_hours of the action sensor. None without the switch and without a chosen hour."""
        status, plan = self.grid_hours_status(), getattr(self, "grid_hours_plan", None)
        if status is None or not plan:
            return None
        return {
            "quiet_hours": self._quiet_hours_text() if status["on"] else None,
            "used_quiet_hours": [{"hour": hour, "for": list(needs)} for hour, needs in (plan.get("used") or {}).items()],
            "missed_targets": [{"at": at, "expected_percent": expected, "percent": level} for at, expected, level in plan["missed"]],
            "chosen": [
                {**item, "start": item["start"].isoformat(), "text": self._chosen_hour_text(item)} for item in plan.get("results") or []
            ],
        }

    def _quiet_hours_text(self) -> str | None:
        """The quiet hours as they count ("22:00-07:00": whole hours), None when there are none."""
        quiet = self.grid_hours_status()["quiet"]
        if not quiet:
            return None
        first = next(hour for hour in sorted(quiet) if (hour - 1) % 24 not in quiet)
        end = next((first + count) % 24 for count in range(1, 25) if (first + count) % 24 not in quiet)
        return f"{first:02d}:00-{end:02d}:00"

    def grid_hours_lines(self) -> list[str]:
        """The lines of the plan overview."""
        summary = self.grid_hours_summary()
        if summary is None:
            return []

        def text(key: str, **fmt) -> str:
            return self.t(f"ui.grid_hours.{key}", **fmt)

        lines = []
        if self.grid_hours_status()["on"]:
            shown = summary["quiet_hours"]
            lines.append(f"🤫 **{text('quiet', hours=shown)}**" if shown else f"🤫 {text('quiet_none')}")
        for need in (FOR_STORM, FOR_TARGET):
            used = [item["hour"].strftime("%d/%m %H:%M") for item in summary["used_quiet_hours"] if item["for"][0] == need]
            if used:
                lines.append(text(f"used_{need}", hours=", ".join(used)))
        for item in summary["missed_targets"]:
            lines.append(f"⚠️ {text('missed', time=item['at'].strftime('%d/%m %H:%M') if item['at'] else '–')}")
        lines += [f"👆 {item['text']}" for item in summary["chosen"]]
        return lines

    def _chosen_hour_text(self, item: dict) -> str:
        """A chosen hour as the overview, the dashboard and the answer of the action show it."""
        detail = self.t(f"ui.grid_hours.result_{item['result']}", kwh=f"{item['kwh']:.1f}")
        if not item["price_known"]:
            detail += f" {self.t('ui.grid_hours.price_unknown')}"
        hour = clock_text(item["start"], self._full_charge_tz())
        return f"**{hour}: {self.t('ui.grid_hours.choice_' + item['choice'])}** · {detail}"
