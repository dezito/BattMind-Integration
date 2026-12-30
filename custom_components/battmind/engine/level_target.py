"""Battery level target: the battery has at least X % at a time of day, every day (switch level_target, number
level_target_percent, time level_target_time).

Decided with the user:
 * Off by default. With the switch off nothing here runs and every plan is exactly the one without it.
 * BattMind finds the cheapest plan by itself; a level at a time forces it, so it normally costs more. That is said by the setting,
   in the documentation and, with the figure, in the plan overview.
 * It has the mechanism of the full charge (engine/full_charge.py) but is a condition of its own, for each day of the plan: the
   full charge keeps its own deadline and its own drop rule, and both can be active on the same day.
 * The level is there before the time, not after it. After the time the battery is used freely again.
 * One over the highest level is the highest level.
 * A day counts only once the hour of the time has a real price (never a forecast, the price history or offline prices): the same
   rule as the full charge.
 * A level that can't be reached is never dropped: the plan comes as near as it can, and the overview says what to expect.

How: OptimizerHour.target is the level at a time inside (or at the end of) the hour, target_share the part of the hour before the
time. The optimiser pays a steering penalty per kWh under it (optimizer.py _optimize_targets), the rules' plan is corrected by
enforce_level_target(). The optimiser first makes the plan without the target: if that has the level in time anyway it is used as it
is, else it is what the extra cost is measured against. The what-if replay has no target (planner/replay.py).

A level that is not over the lowest level changes nothing: the battery always has it. One under the reserve for the house does: the
reserve only holds sales back, the house can still use the battery down to the lowest level.

With 15 minute prices the charge of the hour of the time is put before it (level_target_split()), but only as much as the level needs
and only when it isn't there already. What those quarters cost is part of the extra cost (_level_target_note()).

The time is the clock's: on the day of the change to summer time a time inside the missing hour is due when that hour would begin; in
the repeated hour of the change to winter time the first one counts.
"""
from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass, replace

from ..const import scaled
from ..utils.helpers import days_between, reset_time_to_hour, start_of_day
from .optimizer import (
    LEVEL_TARGET_MARGIN,
    LEVEL_TARGET_RULE,
    OptimizerConfig,
    OptimizerHour,
    charge_before_target,
    enforce_level_target,
    set_target_needs,
    simulate,
    target_levels,
)

_LOGGER = logging.getLogger(__name__)

HOUR = datetime.timedelta(hours=1)
# % the plan can be under the level before the overview says it isn't reached (the step of the optimiser)
SHOWN_MARGIN = 0.5
# why the setting changes nothing now
EFFECT_NO_TIME = "no_time"
EFFECT_MINIMUM = "minimum"


def parse_clock(value) -> datetime.time | None:
    """The time of the setting ("HH:MM", also with seconds), None when it is no time."""
    if isinstance(value, datetime.time):
        return value.replace(second=0, microsecond=0, tzinfo=None)
    try:
        return datetime.time.fromisoformat(str(value).strip()).replace(second=0, microsecond=0, tzinfo=None)
    except ValueError:
        return None


@dataclass(frozen=True)
class TargetTime:
    """The time of the target on one day."""

    at: datetime.datetime  # naive local, what the user set
    hour: datetime.datetime  # naive local start of the plan hour it belongs to
    share: float  # the part of that (whole) hour before it
    moment: float  # the real moment (epoch seconds)


def _timestamp(naive: datetime.datetime, tz) -> float:
    return naive.replace(tzinfo=tz, fold=0).timestamp()


def _exists(naive: datetime.datetime, tz) -> bool:
    """False in the hour that is missing on the day of the change to summer time."""
    return tz is None or datetime.datetime.fromtimestamp(_timestamp(naive, tz), tz).replace(tzinfo=None, fold=0) == naive


def target_time(day: datetime.date, clock: datetime.time, tz) -> TargetTime:
    """The time on a day and the plan hour it ends or falls in. On the hour it is the end of the hour before."""
    at = datetime.datetime.combine(day, clock)
    hour, share = (at - HOUR, 1.0) if clock.minute == 0 else (at.replace(minute=0), clock.minute / 60.0)
    if _exists(at, tz) and _exists(hour, tz):
        return TargetTime(at, hour, share, _timestamp(at, tz))
    while not _exists(hour, tz):
        hour, share = hour - HOUR, 1.0
    # the missing hour takes no time: it is due when the hour before it ends
    return TargetTime(at, hour, share, _timestamp(hour, tz) + 3600.0 * share)


class LevelTarget:
    """The engine part: the target of the plan, the rules' plan, the extra cost and what the overview says."""

    def level_target_status(self) -> dict | None:
        """The setting of this job and its times in the plan: None with the switch off."""
        if not self.enabled("level_target"):
            return None
        if "level_target" in self._job_cache:
            return self._job_cache["level_target"]
        clock = parse_clock(self.setting("level_target_time"))
        targets, waiting = [], []
        if clock is not None:
            tz = self._full_charge_tz()
            now = self._full_charge_now().timestamp()
            current_hour = reset_time_to_hour(self.now().replace(tzinfo=None, fold=0))
            days = int(self.config["days_to_predict"])
            priced = self._real_price_hours()
            for offset in range(days + 1):
                target = target_time(start_of_day(self.now()).date() + datetime.timedelta(days=offset), clock, tz)
                if target.moment <= now or target.hour < current_hour or days_between(current_hour, target.hour) >= days:
                    continue  # over (also in the second of the two hours of the change to winter time), or after the plan
                (targets if target.hour in priced else waiting).append(target)
        status = {"percent": self.number("level_target_percent"), "clock": clock, "targets": targets, "waiting": waiting}
        self._job_cache["level_target"] = status
        return status

    def _real_price_hours(self) -> set:
        """The hours with a real price of the price integration (as _full_charge_priced())."""
        provider = self.price_provider
        if provider is None or self.grid_price_cache.get("using_offline_prices"):
            return set()
        real = getattr(provider, "get_buy_real_prices", None)
        return {reset_time_to_hour(timestamp) for timestamp in real()} if callable(real) else set()

    def level_target_hash(self) -> tuple | None:
        """What the plan depends on: it is made again when the time has passed and when a day gets its prices."""
        status = self.level_target_status()
        if status is None:
            return None
        return (status["percent"], status["clock"], tuple(target.at for target in status["targets"]), tuple(target.at for target in status["waiting"]))

    def level_target_setup(self) -> None:
        """What the target is for this plan. None with the switch off."""
        self.level_target_plan = None
        status = self.level_target_status()
        if status is None:
            return
        solar = self.config["solar"]
        minimum, maximum = float(solar["powerwall_battery_level_min"]), float(solar["powerwall_battery_level_max"])
        percent = status["percent"]
        effect = None
        if status["clock"] is None:
            effect = EFFECT_NO_TIME
        elif percent <= minimum:
            effect = EFFECT_MINIMUM
        self.level_target_plan = {
            "percent": percent,
            "level": min(percent, maximum),
            "clock": status["clock"],
            "effect": effect,
            "targets": [] if effect else list(status["targets"]),
            "waiting": [] if effect else list(status["waiting"]),
            "needs": {},
            # without a battery level the plan starts from the fail-safe 100 %: nothing it expects is known then
            "level_known": self.get_battery_level_or_none() is not None,
            # of the rules' plan and of the optimiser's: what to expect and the charge to put before the time (level_target_controls())
            "outcomes": {},
            "splits": {},
            "outcome": None,
            "split": {},
        }

    def level_target_hours(self, hours: list[OptimizerHour], cfg: OptimizerConfig) -> bool:
        """Give the plan hours their target. False when none of them has one."""
        plan = getattr(self, "level_target_plan", None)
        if not plan or cfg.battery_size <= 0.0:
            return False
        by_time = {hour.timestamp: hour for hour in hours}
        now = self.now().replace(tzinfo=None, fold=0)
        active = []
        for target in plan["targets"]:
            hour = by_time.get(target.hour)
            if hour is None:
                plan["waiting"] = sorted((*plan["waiting"], target), key=lambda item: item.at)  # the plan has no price for the hour
                continue
            share = target.share
            if share < 1.0 and target.hour == reset_time_to_hour(now):
                # the hour going on: the part of what is left of it
                share = max(share * 60.0 - now.minute, 1.0) / max(60.0 - now.minute, 1.0)
            hour.target, hour.target_share = plan["level"], min(share, 1.0)
            active.append(target)
        plan["targets"] = active
        if active:
            set_target_needs(hours, cfg)
            plan["needs"] = {hour.timestamp: hour.target_need for hour in hours if hour.target_need is not None}
        return bool(active)

    def level_target_rules(self, ctx, hours: list, start_level: float, cfg: OptimizerConfig, end_value: float, actions: list, limits: list):
        """The rules' plan with the target: (actions, limits, the changed hours). Its outcome is noted for when the rules control."""
        fixed, fixed_limits, changed = enforce_level_target(hours, start_level, cfg, actions, limits)
        without = simulate(_without_target(hours), start_level, cfg, actions, end_value, limits)
        planned = simulate(hours, start_level, cfg, fixed, end_value, fixed_limits)
        extra = planned.total - without.total if changed else 0.0
        needed = charge_before_target(hours, start_level, cfg, fixed, fixed_limits)
        # the rules put the charge in the cheapest quarters of the hour, which can be after the time: such an hour is planned again
        # (split_hour_charge()), also when its kWh are enough on paper
        for index, kwh in list(needed.items()):
            if index in changed:
                continue
            if self.charge_periods_in_hour(hours[index].timestamp) == 1 or self._rules_charge_before(ctx, hours[index].timestamp) >= kwh - 0.01:
                del needed[index]
            else:
                changed[index] = (fixed[index], fixed[index])
        more, before = self._level_target_note("rules", ctx, hours, planned.grid_kwh, needed, without.grid_kwh)
        before = {index: kwh if index in changed else self._rules_charge_before(ctx, hours[index].timestamp) for index, kwh in before.items()}
        self._level_target_outcome("rules", hours, start_level, cfg, fixed, fixed_limits, None if changed else True, extra + more, before)
        self.level_target_controls(False)
        return fixed, fixed_limits, changed

    def _rules_charge_before(self, ctx, hour: datetime.datetime) -> float:
        """kWh the rules' charge sessions of the hour give before the time of the target in it."""
        until = next(target.at for target in self.level_target_plan["targets"] if target.hour == hour)
        return self._kwh_before(ctx, hour, until, [
            (period, session["kWh"]) for period, session in ctx.charge_hours.items()
            if isinstance(period, datetime.datetime) and reset_time_to_hour(period) == hour and isinstance(session, dict)
        ])

    def _kwh_before(self, ctx, hour: datetime.datetime, until: datetime.datetime, parts: list) -> float:
        """kWh the charges of the periods of an hour [(period, kWh)] give before a time: each runs from the start of its period."""
        capacity = ctx.max_kwh_charging / self.charge_periods_in_hour(hour)
        return sum(min(kwh, capacity * self.period_share_left(period) * self._share_before(period, until)) for period, kwh in parts)

    def _level_target_note(
        self, name: str, ctx, hours: list, charged: list, needed: dict[int, float], without: list
    ) -> tuple[float, dict[int, float]]:
        """Note the hours of a plan whose charge goes before the time first. charged, without: the kWh bought for the battery per hour
        with the target and without it.

        Returns what the quarters add to the extra cost. The totals of the two plans count the kWh of an hour at its average price:
        those of the plan with the target cost what the quarters before the time cost, those of the plan without it what the cheapest
        quarters of the hour cost. So kWh only the target buys are never compared with quarters that nobody would have used.
        Also returns {index: kWh} of the charge that comes before a time inside its hour, for the level to expect then."""
        plan = self.level_target_plan
        split, before = {}, {}
        more = 0.0
        inside = {target.hour: target for target in plan["targets"] if target.share < 1.0}
        for index, hour in enumerate(hours):
            timestamp, target = hour.timestamp, inside.get(hour.timestamp)
            if target is None or charged[index] <= 0.0:
                continue
            if index in needed:
                split[timestamp] = (target.at, needed[index])
            if ctx is not None and self.charge_periods_in_hour(timestamp) > 1:
                plan["split"] = split
                parts = self.split_hour_charge(ctx, timestamp, charged[index], hour.buy)
                before[index] = self._kwh_before(ctx, timestamp, target.at, [part[:2] for part in parts])
            if ctx is not None and index in needed:
                buy = hours[index].buy

                def over_average(kwh: float, noted: dict, timestamp=timestamp, buy: float = buy) -> float:
                    """What the quarters a charge of the hour is put in cost more than the average price of the hour."""
                    plan["split"] = noted
                    return sum(part * (price - buy) for _, part, price in self.split_hour_charge(ctx, timestamp, kwh, buy)) if kwh > 0.0 else 0.0

                more += over_average(charged[index], split) - over_average(without[index], {})
        plan.setdefault("splits", {})[name] = split
        return more, before

    def level_target_optimize(self, hours: list, start_level: float, cfg: OptimizerConfig, end_value: float, ctx=None):
        """shadow_optimize() for hours with a target: (result, explanations).

        The plan without the target is made first. When it has the level in time by itself it is the plan, so a target that is met
        anyway changes nothing; else the plan is made with the target and the difference of the two is the extra cost: money for
        the same hours, with the losses, the wear, the sales and the value of what is left in the battery at the end."""
        plain = plain_total = None
        try:
            plain_hours = _without_target(hours)
            plain, explanations = self.shadow_optimize(plain_hours, start_level, cfg, end_value)
            if plain.converged:
                limits = _plan_limits(plain)
                levels = target_levels(hours, start_level, cfg, plain.actions, limits)
                if all(level >= hours[index].target - LEVEL_TARGET_MARGIN for index, level in levels.items()):
                    needed = charge_before_target(hours, start_level, cfg, plain.actions, limits)
                    more, before = self._level_target_note("optimal", ctx, hours, plain.grid_kwh, needed, plain.grid_kwh)
                    self._level_target_outcome("optimal", hours, start_level, cfg, plain.actions, limits, more < 0.005, more, before)
                    return plain, explanations
                plain_total = simulate(plain_hours, start_level, cfg, plain.actions, end_value, limits).total
        except Exception:  # noqa: BLE001 - only the comparison: the plan with the target is still made
            _LOGGER.exception("The plan without the battery level target could not be made: the extra cost is not known")
        result, explanations = self.shadow_optimize(hours, start_level, cfg, end_value)
        limits = _plan_limits(result)
        extra = None
        if plain_total is not None:
            extra = simulate(hours, start_level, cfg, result.actions, end_value, limits).total - plain_total
        needed = charge_before_target(hours, start_level, cfg, result.actions, limits)
        without = plain.grid_kwh if plain_total is not None else result.grid_kwh  # (without a plain plan the extra cost is not known)
        more, before = self._level_target_note("optimal", ctx, hours, result.grid_kwh, needed, without)
        extra = None if extra is None else extra + more
        self._level_target_outcome("optimal", hours, start_level, cfg, result.actions, limits, False, extra, before)
        return result, explanations

    def level_target_controls(self, optimal: bool) -> None:
        """Which plan controls the battery: what the overview says and where the hour of the time charges are that plan's."""
        plan = getattr(self, "level_target_plan", None)
        if not plan:
            return
        name = "optimal" if optimal else "rules"
        plan["outcome"] = plan.get("outcomes", {}).get(name)
        plan["split"] = plan.get("splits", {}).get(name, {})

    def _level_target_outcome(
        self, name: str, hours, start_level, cfg, actions, limits, met: bool | None, extra: float | None, before: dict[int, float],
    ) -> None:
        plan = self.level_target_plan
        if not plan["level_known"]:
            return
        levels = target_levels(hours, start_level, cfg, actions, limits, before)
        by_hour = {hours[index].timestamp: level for index, level in levels.items()}
        reached = all(level >= hours[index].target - LEVEL_TARGET_MARGIN for index, level in levels.items())
        plan.setdefault("outcomes", {})[name] = {
            "levels": {target.at: round(by_hour[target.hour], 1) for target in plan["targets"] if target.hour in by_hour},
            "met": bool(met) and reached,
            "extra": extra,
            "until": hours[-1].timestamp + HOUR if hours else None,
        }

    def apply_level_target_to_rules(self, ctx) -> bool:
        """The rules control the battery: the hours enforce_level_target() changed are changed in the plan."""
        plan = getattr(self, "level_target_plan", None)
        changes = getattr(self, "rule_target", None) or {}
        if not plan or not changes:
            return False
        return self.apply_level_changes(
            ctx, changes, LEVEL_TARGET_RULE, "title.level_target", "title.level_target_hold", lambda at: self.level_target_reason(ctx, at)
        )

    def level_target_reason(self, ctx, timestamp: datetime.datetime) -> str:
        """The line of a plan entry that is for the target: the level and the time it is for."""
        plan = self.level_target_plan
        target = next((target for target in plan["targets"] if target.hour >= timestamp), None)
        return ctx.r("level_target_keep", level=_percent(plan["level"]), time=target.at.strftime("%d/%m %H:%M") if target else "–")

    def level_target_floor_now(self) -> float:
        """The level (%) the battery must not be sold under in the hour going on, 0 without a target ahead."""
        plan = getattr(self, "level_target_plan", None)
        if not plan or self.level_target_status() is None:
            return 0.0
        return plan["needs"].get(reset_time_to_hour(self.now().replace(tzinfo=None, fold=0)), 0.0)

    def level_target_split(self, hour: datetime.datetime) -> tuple[datetime.datetime, float] | None:
        """(the time of a target inside the hour, the kWh of the hour's charge it needs before it). None when there is no such time or
        the level is there already: the hour then charges in its cheapest periods."""
        plan = getattr(self, "level_target_plan", None)
        return plan.get("split", {}).get(hour) if plan else None

    def _level_target_after(self, buy: datetime.datetime) -> list[datetime.datetime]:
        """The times of the targets a charge in a period counts for: those after the period begins."""
        plan = getattr(self, "level_target_plan", None)
        return [target.at for target in plan["targets"] if target.at > buy] if plan else []

    def level_target_spare(self, ctx, buy: datetime.datetime) -> float:
        """The kWh a charge of the rules' plan can lose without taking a target under its level (inf: no target after it)."""
        ahead = self._level_target_after(buy)
        if not ahead:
            return float("inf")
        levels = (self.level_target_plan.get("outcome") or {}).get("levels") or {}
        percent = ctx.kwh_to_percentage(1.0) * ctx.efficiency  # % of the battery a kWh from the grid gives
        if percent <= 0.0 or any(at not in levels for at in ahead):
            return 0.0  # not known what the target needs: the charge stays
        return max(min(levels[at] for at in ahead) - self.level_target_plan["level"], 0.0) / percent

    def level_target_lost(self, ctx, buy: datetime.datetime, kwh: float) -> None:
        """A charge of the rules' plan was cut by `kwh`: the level expected at the times after it is lowered."""
        ahead = self._level_target_after(buy)
        levels = ((self.level_target_plan.get("outcome") or {}).get("levels") or {}) if ahead else {}
        for at in ahead:
            if at in levels:
                levels[at] = round(levels[at] - kwh * ctx.kwh_to_percentage(1.0) * ctx.efficiency, 1)

    # ------------------------------------------------------------------ #
    # What the user sees
    # ------------------------------------------------------------------ #

    def level_target_summary(self) -> dict | None:
        """The attribute level_target of the action sensor (also for the AI tools). None with the switch off."""
        plan = getattr(self, "level_target_plan", None)
        if not plan:
            return None
        outcome = plan["outcome"] or {}
        levels = outcome.get("levels") or {}
        extra = outcome.get("extra")
        return {
            "percent": plan["percent"],
            "level": plan["level"],
            "time": plan["clock"].strftime("%H:%M") if plan["clock"] else None,
            "no_effect": plan["effect"],
            "targets": [
                {"at": target.at, "expected_percent": levels.get(target.at), "reached": _reached(levels.get(target.at), plan["level"])}
                for target in plan["targets"]
            ],
            "waiting_for_prices": plan["waiting"][0].at if plan["waiting"] else None,
            # money over the hours of the plan; None: not known. 0 when the plan has the level by itself. Never under 0: the two plans
            # are made with a little different precision, and that is no saving
            "extra_cost": round(max(extra, 0.0), 2) if extra is not None else None,
            "met_without": outcome.get("met"),
            "until": outcome.get("until"),
        }

    def level_target_lines(self) -> list[str]:
        """The lines of the plan overview: the target is on, what to expect and what it costs extra."""
        plan = getattr(self, "level_target_plan", None)
        if not plan:
            return []

        def text(key: str, **fmt) -> str:
            return self.t(f"ui.level_target.{key}", **fmt)

        level = _percent(plan["level"])
        if plan["effect"] == EFFECT_NO_TIME:
            return [f"⏰ {text('no_time')}"]
        clock = plan["clock"].strftime("%H:%M")
        if plan["effect"]:
            return [f"⏰ {text(f'no_effect_{plan['effect']}', level=_percent(plan['percent']), time=clock)}"]
        lines = [f"⏰ **{text('active', level=level, time=clock)}**"]
        if plan["percent"] > plan["level"]:
            lines.append(text("limited", percent=_percent(plan["percent"]), level=level))
        outcome = plan["outcome"]
        if outcome:
            for at, expected in outcome["levels"].items():
                if not _reached(expected, plan["level"]):
                    lines.append(f"⚠️ {text('short', time=at.strftime('%d/%m %H:%M'), expected=_percent(expected), level=level)}")
            lines.append(self._level_target_cost_line(outcome))
        elif plan["targets"]:
            lines.append(text("cost_unknown"))
        if plan["waiting"]:
            lines.append(text("waiting", time=plan["waiting"][0].at.strftime("%d/%m %H:%M")))
        return lines

    def _level_target_cost_line(self, outcome: dict) -> str:
        extra = outcome["extra"]
        if extra is None:
            return self.t("ui.level_target.cost_unknown")
        if outcome["met"]:
            return self.t("ui.level_target.cost_met")
        if extra < scaled(self.config, 0.05):
            return self.t("ui.level_target.cost_none")
        return self.t(
            "ui.level_target.cost", cost=f"{extra:.2f}", valuta=self.t("ui.common.valuta"), until=outcome["until"].strftime("%d/%m %H:%M")
        )


def _without_target(hours: list[OptimizerHour]) -> list[OptimizerHour]:
    """The same hours for the plan without the target."""
    return [replace(hour, target=None, target_share=1.0, target_need=None, forbidden=set(), old_above=None) for hour in hours]


def _reached(expected: float | None, level: float) -> bool | None:
    return None if expected is None else expected >= level - SHOWN_MARGIN


def _percent(value: float) -> str:
    return f"{round(value, 1):g}"


def _plan_limits(result) -> list[float | None]:
    return [
        grid if action == "grid_charging" else sold if action == "force_discharge" else None
        for action, grid, sold in zip(result.actions, result.grid_kwh, result.sold_kwh)
    ]
