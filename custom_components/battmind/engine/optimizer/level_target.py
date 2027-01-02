"""The battery level target: what a plan needs to have the level in time."""
from __future__ import annotations

import math
from dataclasses import replace

from ...utils.efficiency import efficiency_at_power
from ...utils.grid_hours import FOR_TARGET
from ...utils.taper import level_before_charge
from .models import GRID_FORCED, HOLD, MIN_GRID_CHARGE_KWH, OptimizerConfig, OptimizerHour
from .step import _grid_open, step_hour

# Battery level target: the rule a charge or a hold belongs to that the plan needs to have the level in time. No switch of a rule
# forbids it (the switch level_target turns the target itself on and off)
LEVEL_TARGET_RULE = "level_target"
# % a plan may be under the target and still count as having it (rounding of the kWh, not of the plan: the DP aims at the level itself)
LEVEL_TARGET_MARGIN = 0.05


def has_level_target(hours: list[OptimizerHour]) -> bool:
    return any(hour.target is not None or hour.target_end is not None for hour in hours)


def _before_target(hour: OptimizerHour) -> OptimizerHour:
    """The part of the hour before the time of its target. A planned charge or sale of the hour runs in this part first."""
    share = hour.target_share
    if share >= 1.0 - 1e-9:
        return hour
    return replace(hour, fraction=hour.fraction * share, consumption=hour.consumption * share, solar=hour.solar * share)


def _sun_replaced(hour: OptimizerHour, level: float, cfg: OptimizerConfig, limit: float | None, grid_kwh: float) -> tuple[float, float]:
    """(kWh from the grid, cost) that a charge before the time of a target inside the hour has on top of what step_hour() counts.

    step_hour() gives the sun of the whole hour the battery first, so a battery the sun fills by the end of the hour buys nothing.
    The target needs the charge before the sun has come: it is bought, and the sun it takes the place of is sold."""
    if hour.target is None or hour.target_share >= 1.0 - 1e-9 or hour.solar <= 0.0:
        return 0.0, 0.0
    more = max(step_hour(_before_target(hour), level, "grid_charging", cfg, limit)[3] - grid_kwh, 0.0)
    return more, more * (hour.buy - hour.sell)


def _step_in_plan(
    hour: OptimizerHour, level: float, action: str, cfg: OptimizerConfig, limit: float | None = None, details: dict | None = None
) -> tuple[float, float, float, float]:
    """step_hour() of an hour of a given plan, with _sun_replaced() counted: what every total of a plan is made from."""
    new_level, cost, delivered, grid_kwh = step_hour(hour, level, action, cfg, limit, details)
    if action == "grid_charging" and hour.target is not None:
        more, more_cost = _sun_replaced(hour, level, cfg, limit, grid_kwh)
        if details is not None:
            details["grid"] += more
            details["solar_in"] -= more
        return new_level, cost + more_cost, delivered, grid_kwh + more
    return new_level, cost, delivered, grid_kwh


def level_at_target(
    hour: OptimizerHour, level: float, action: str, cfg: OptimizerConfig, limit: float | None, end_level: float,
    part: OptimizerHour | None = None,
) -> float:
    """The battery level at the time of the hour's target. end_level: at the end of the hour (the same when the target is there)."""
    if hour.target_share >= 1.0 - 1e-9:
        return end_level
    return step_hour(part or _before_target(hour), level, action, cfg, limit)[0]


def target_shortfall(
    hour: OptimizerHour, level: float, action: str, cfg: OptimizerConfig, limit: float | None, end_level: float,
    part: OptimizerHour | None = None,
) -> float:
    """% the hour is under its battery level target (0: it has the level, or there is no target)."""
    short = 0.0
    if hour.target is not None:
        short = max(hour.target - level_at_target(hour, level, action, cfg, limit, end_level, part), 0.0)
    if hour.target_end is not None:
        short += max(hour.target_end - end_level, 0.0)
    return short


def target_levels(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None],
    before: dict[int, float] | None = None,
) -> dict[int, float]:
    """{index: the battery level (%) a given plan has at the time of the hour's target} of every hour with a target.

    before: {index: kWh} of the hours where it is known how much of their charge comes before the time (else it runs first)."""
    level, levels = start_level, {}
    for index, hour in enumerate(hours):
        end_level = step_hour(hour, level, actions[index], cfg, limits[index])[0]
        if hour.target is not None:
            levels[index] = level_at_target(hour, level, actions[index], cfg, (before or {}).get(index, limits[index]), end_level)
        level = end_level
    return levels


def charge_before_target(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> dict[int, float]:
    """{index: kWh} of the grid charge hours of a given plan with a target inside the hour that the battery would not have in time
    without the charge (the level at the start of the hour and the sun until then are not enough): how much of the hour's charge
    has to be in the battery at the time (at most what the time before it gives)."""
    level, needed = start_level, {}
    for index, hour in enumerate(hours):
        limit = limits[index]
        if hour.target is not None and hour.target_share < 1.0 - 1e-9 and actions[index] == "grid_charging":
            part = _before_target(hour)
            idle = step_hour(part, level, HOLD, cfg)[0]
            if idle < hour.target - LEVEL_TARGET_MARGIN:
                exact = _charge_to(part, level, hour.target, cfg, float("inf"))
                if exact is None:
                    # a charge hour buys the standby use too: without that the smallest charge covers it. Else nothing more fits
                    # before the time (the sun takes all the battery can)
                    covered = step_hour(part, level, "grid_charging", cfg, 0.0)[0] >= hour.target - LEVEL_TARGET_MARGIN
                    exact = MIN_GRID_CHARGE_KWH if covered else 0.0
                room = cfg.max_charge * part.fraction
                kwh = min(exact, room, room if limit is None else limit)
                if kwh > 0.01:
                    needed[index] = kwh
        level = step_hour(hour, level, actions[index], cfg, limit)[0]
    return needed


def _lowest_start(hour: OptimizerHour, required: float, cfg: OptimizerConfig) -> float:
    """The lowest level (%) the hour can start at and still end at `required` with all the charge the battery can get in it."""
    to_percent = 100.0 / cfg.battery_size
    efficiency = efficiency_at_power(cfg.charge_efficiency_curve, cfg.max_charge * 1000.0, cfg.curve_fallback_efficiency or cfg.efficiency)
    if "grid_charging" in cfg.unsupported or not _grid_open(hour, FOR_TARGET):
        # only the sun the plan expects
        solar = min(hour.solar, cfg.max_charge * hour.fraction) if cfg.solar_charging else 0.0
        return max(cfg.level_min, required - solar * efficiency * to_percent)
    if cfg.charge_taper:
        return max(cfg.level_min, level_before_charge(
            cfg.charge_taper, required, hour.fraction, cfg.max_charge, cfg.battery_size / 100.0, min(efficiency, cfg.efficiency),
        ))
    return max(cfg.level_min, required - cfg.max_charge * hour.fraction * efficiency * to_percent)


def target_needs(hours: list[OptimizerHour], cfg: OptimizerConfig) -> list[float | None]:
    """The lowest level (%) at the end of every hour the targets of the later hours can still be reached from (None: any)."""
    needs: list[float | None] = [None] * len(hours)
    if cfg.battery_size <= 0.0:
        return needs
    need = None
    for index in reversed(range(len(hours))):
        hour = hours[index]
        needs[index] = need
        starts = [] if need is None else [_lowest_start(hour, need, cfg)]
        if hour.target is not None:
            starts.append(_lowest_start(_before_target(hour), hour.target, cfg))
        need = max(starts, default=None)
        if need is not None and need <= cfg.level_min + 1e-6:
            need = None
    return needs


def set_target_needs(hours: list[OptimizerHour], cfg: OptimizerConfig) -> None:
    """Give the hours target_need: what the targets still ahead need at the end of the hour, and the hour's own target."""
    for hour, need in zip(hours, target_needs(hours, cfg)):
        hour.target_need = need if hour.target is None else max(need or 0.0, hour.target)


def _charge_to(hour: OptimizerHour, level: float, aim: float, cfg: OptimizerConfig, whole: float | None = None) -> float | None:
    """The kWh from the grid that make the hour end at `aim` % and no higher (rounded up to 0.01, at least a charge the plan runs).
    None when the hour gets there without, or needs the full rate (which the optimiser has among its actions already).
    whole: what the whole hour takes, when `hour` is only the part of it before the time of a target. A target that needs all of
    that part gets it, and no charge after the time."""
    top = cfg.max_charge * hour.fraction
    whole = top if whole is None else whole
    low = step_hour(hour, level, "grid_charging", cfg, 0.0)[0]
    if aim - low <= 1e-6 or cfg.battery_size <= 0.0:
        return None
    kwh = min((aim - low) * cfg.battery_size / 100.0 / max(cfg.efficiency, 1e-6), top)
    for _ in range(4):  # the efficiency can follow the power
        gained = step_hour(hour, level, "grid_charging", cfg, kwh)[0] - low
        if gained <= 1e-9:
            return None
        if abs(gained - (aim - low)) < 1e-4:
            break
        kwh = min(kwh * (aim - low) / gained, top)
    kwh = max(math.ceil(kwh * 100.0 - 1e-3) / 100.0, MIN_GRID_CHARGE_KWH)
    return kwh if kwh < whole - 1e-6 else None


def _target_aims(hours: list[OptimizerHour], cfg: OptimizerConfig) -> list[tuple[OptimizerHour, float] | None]:
    """What a grid charge of each hour can aim at: (the part of the hour before the time, %) of the next target, with the standby
    use until then. None after the last target."""
    to_kwh = cfg.battery_size / 100.0
    aims: list[tuple[OptimizerHour, float] | None] = [None] * len(hours)
    ahead = None
    for position in reversed(range(len(hours))):
        hour = hours[position]
        if hour.target is not None:
            aims[position], ahead = (_before_target(hour), hour.target), hour.target
        elif hour.target_end is not None:
            aims[position], ahead = (hour, hour.target_end), hour.target_end
        elif ahead is not None:
            aims[position] = (hour, min(ahead, cfg.level_max))
        if ahead is not None and to_kwh > 0.0:
            ahead += cfg.standby_drain * hour.fraction / to_kwh
    return aims


def _beyond_target(aim: tuple[OptimizerHour, float], hour: OptimizerHour, level: float, kwh: float | None, cfg: OptimizerConfig) -> bool:
    """True when a grid charge from `level` gives more than the target it aims at needs: it ends over it, or goes on after its time."""
    part, percent = aim
    whole = cfg.max_charge * hour.fraction
    kwh = whole if kwh is None else kwh
    exact = _charge_to(part, level, percent, cfg, whole)
    if exact is not None and kwh <= exact + 1e-6:
        return False
    if part is not hour and kwh > cfg.max_charge * part.fraction + 0.01:
        return True
    return step_hour(part, level, "grid_charging", cfg, kwh)[0] > max(percent, level) + 1e-6


def enforce_level_target(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> tuple[list[str], list[float | None], dict[int, tuple[str, str]]]:
    """A given plan (the rules') that has the level of every battery level target (OptimizerHour.target) in time.

    The targets are taken in the order of time. For each, the hour up to it that gives a kWh in the battery cheapest is changed, one
    at a time, until the level is there: a sale is dropped (the battery still supplies the house in the hour), the sun is stored
    instead of sold, the hour is held (no sale, and the house buys from the grid), or the grid charges what is missing. The price of
    a change is all that the plan costs more with it until the target (the lost sale, the house's own purchase, the charge, less the
    wear and what the energy is used for on the way) per kWh the target gets of it, so the losses count too. An hour can be
    changed again. Stops when no change raises the level (it can't be reached).
    Returns the actions, the limits and {index: (what it was, what it is now)} of the hours that were changed.
    """
    actions, limits = list(actions), list(limits)
    changed: dict[int, tuple[str, str]] = {}
    hold = "discharge_allowed" if HOLD in cfg.unsupported else HOLD

    def at_target(first: int, level: float, plan_actions: list[str], plan_limits: list, index_target: int) -> tuple[float, float]:
        """(the level at the time of the target, what the hours from `first` to it cost)."""
        total = 0.0
        for index in range(first, index_target):
            level, cost = _step_in_plan(hours[index], level, plan_actions[index], cfg, plan_limits[index])[:2]
            total += cost
        end_level, cost = _step_in_plan(hours[index_target], level, plan_actions[index_target], cfg, plan_limits[index_target])[:2]
        return level_at_target(hours[index_target], level, plan_actions[index_target], cfg, plan_limits[index_target], end_level), total + cost

    for target_index in [index for index, hour in enumerate(hours) if hour.target is not None]:
        aim = hours[target_index].target
        for _ in range(6 * (target_index + 1) + 1):
            before, level = [], start_level
            for index in range(target_index + 1):
                before.append(level)
                level = step_hour(hours[index], level, actions[index], cfg, limits[index])[0]
            current = at_target(target_index, before[target_index], actions, limits, target_index)[0]
            if current >= aim - LEVEL_TARGET_MARGIN / 2:
                break
            best = None  # (price per kWh in the battery, index, action, limit)
            for index in range(target_index + 1):
                hour = hours[index]
                if hour.grid == GRID_FORCED:
                    continue  # it charges all it can already

                def reached(action: str, limit: float | None, index: int = index) -> tuple[float, float]:
                    trial_actions, trial_limits = list(actions), list(limits)
                    trial_actions[index], trial_limits[index] = action, limit
                    return at_target(index, before[index], trial_actions, trial_limits, target_index)

                now = at_target(index, before[index], actions, limits, target_index)[1]

                def price_of(level: float, cost: float, now: float = now) -> float:
                    """What the plan costs more up to the target, per kWh in the battery the target gets of it (no more than it lacks)."""
                    return (cost - now) / ((min(level, aim) - current) * cfg.battery_size / 100.0)

                candidates = []
                if actions[index] == "force_discharge":
                    candidates.append("discharge_allowed")
                if hold not in hour.forbidden and (
                    (actions[index] == "blocked_solar_charge" and hour.solar > 0.0 and cfg.solar_charging)
                    or (actions[index] in ("force_discharge", "discharge_allowed") and hold != actions[index] and hour.consumption > 0.0)
                ):
                    candidates.append(hold)
                enough = False
                for action in candidates:
                    level, cost = reached(action, None)
                    if level <= current + 1e-6:
                        continue
                    enough = enough or level >= aim
                    price = price_of(level, cost)
                    if best is None or price < best[0] - 1e-9:
                        best = (price, index, action, None)
                full = cfg.max_charge * hour.fraction
                planned = actions[index] == "grid_charging"
                if enough or "grid_charging" in cfg.unsupported or not _grid_open(hour, FOR_TARGET) or (planned and (limits[index] is None or limits[index] >= full - 1e-6)):
                    continue
                highest = reached("grid_charging", full)[0]
                if highest <= current + 1e-6:
                    continue
                limit = full
                if highest > aim:
                    # as little as reaches the level (rounded up, at least a charge that is run)
                    low, high = (limits[index] or 0.0) if planned else 0.0, full
                    for _step in range(20):
                        middle = (low + high) / 2.0
                        if reached("grid_charging", middle)[0] >= aim:
                            high = middle
                        else:
                            low = middle
                    limit = min(max(math.ceil(high * 100.0 - 1e-3) / 100.0, MIN_GRID_CHARGE_KWH), full)
                level, cost = reached("grid_charging", limit)
                if level <= current + 1e-6:
                    continue
                price = price_of(level, cost)
                if best is None or price < best[0] - 1e-9:
                    best = (price, index, "grid_charging", limit)
            if best is None:
                break
            _, index, action, limit = best
            changed[index] = (changed.get(index, (actions[index],))[0], action)
            actions[index], limits[index] = action, limit
    return actions, limits, changed
