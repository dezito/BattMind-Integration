"""The rules laid over a plan: the age of the energy, the storm level and the charge and discharge taper."""
from __future__ import annotations

import datetime
import math
from dataclasses import replace

from ...utils.discharge_taper import discharge_energy_kwh
from ...utils.grid_hours import FOR_STORM
from .models import FRACTIONS, GRID_FORCED, HOLD, OptimizerConfig, OptimizerHour, OptimizerResult
from .step import _grid_open, _level_from, step_hour, storm_holds


def _fresh(timestamp, cfg: OptimizerConfig, charges, unaged: float) -> float:
    """% level that is not older than cfg.max_age_hours at timestamp: the energy of unknown age and what was charged since.

    The history also counts a charge of the hour itself (it is just in); the plan's own charge of an hour is
    in the battery from the next hour.
    """
    since = timestamp - datetime.timedelta(hours=cfg.max_age_hours)
    return (
        unaged
        + sum(pct for charged_at, pct in cfg.charged_before if since < charged_at <= timestamp)
        + sum(pct for charged_at, pct in charges if since < charged_at < timestamp)
    )


def _unaged_left(unaged: float, level: float, cfg: OptimizerConfig) -> float:
    """The energy of unknown age is never old, so it counts as fresh and is used up last: the energy above it (the
    old kWh of the history) leaves first. It is capped by the usable energy in the battery."""
    return min(unaged, max(level - cfg.level_min, 0.0))


def old_energy(hour: OptimizerHour, level: float, cfg: OptimizerConfig, charges, unaged: float = 0.0) -> float:
    """% level older than the max age at the start of the hour (0 when there is none or at most one step).

    unaged: the % of energy of unknown age still in the battery (cfg.unaged, less what has left since).
    """
    if cfg.max_age_hours is None:
        return 0.0
    old = level - cfg.level_min - _fresh(hour.timestamp, cfg, charges, unaged)
    return old if old > cfg.step else 0.0


def old_energy_limits(hours: list[OptimizerHour], cfg: OptimizerConfig, charges, start_level: float, levels: list[float]) -> list[float | None]:
    """OptimizerHour.old_above of every hour for a plan with these charges and levels (None: the energy can't be old)."""
    limits: list[float | None] = []
    unaged = cfg.unaged
    for index, hour in enumerate(hours):
        unaged = _unaged_left(unaged, levels[index - 1] if index else start_level, cfg)
        above = cfg.level_min + _fresh(hour.timestamp, cfg, charges, unaged)
        limits.append(None if above + cfg.step >= cfg.level_max else round(above, 3))
    return limits


def enforce_max_age(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> tuple[list[str], list[float | None], list[float]]:
    """A given plan (e.g. the rules') without holding back energy older than cfg.max_age_hours.

    Walks the plan hour by hour; an hour that holds (house consumption, the battery keeps its energy)
    while old energy is in the battery uses the battery instead. Returns the actions, the kWh limits
    and the % level that was older than the max age at the start of each hour.
    """
    actions, limits = list(actions), list(limits)
    old_levels: list[float] = []
    charges: list = []
    level, unaged = start_level, cfg.unaged
    for index, hour in enumerate(hours):
        unaged = _unaged_left(unaged, level, cfg)
        old = old_energy(hour, level, cfg, charges, unaged)
        if old > 0.0 and actions[index] == HOLD and hour.consumption > 0.0 and hour.grid != GRID_FORCED and not storm_holds(hour, level, cfg):
            actions[index], limits[index] = "discharge_allowed", None
        previous = level
        level = step_hour(hour, level, actions[index], cfg, limits[index])[0]
        unaged = _unaged_left(unaged, level, cfg)
        if level > previous + 1e-6:
            charges.append((hour.timestamp, level - previous))
        old_levels.append(round(old, 2))
    return actions, limits, old_levels


def enforce_storm_floor(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> tuple[list[str], list[float | None], dict[int, tuple[str, str]]]:
    """A given plan (the rules') that keeps the storm level of every hour (OptimizerHour.floor).

    Walks the plan. A sale that the level caps (step_hour exports only down to it) is cut to what may be sold, or dropped:
    the plan lists exactly what the battery may do. At the first hour that ends under its level, the cheapest earlier (or
    same) hour is changed: a sale is cancelled, house use becomes a hold (the house buys from the grid), or grid charging is
    planned with as small a part of the charge rate as reaches the level (the full rate when no part does, and the next
    round goes on). The price of a sale is what it earns, the price of a hold or a charge what the grid kWh cost. Stops when
    no change raises the level at that hour (the level can't be reached).
    Returns the actions, the limits and {index: (what it was, what it is now)} of the hours that were changed.
    """
    actions, limits = list(actions), list(limits)
    changed: dict[int, tuple[str, str]] = {}
    hold = "discharge_allowed" if HOLD in cfg.unsupported else HOLD

    def record(index: int, action: str) -> None:
        changed[index] = (changed.get(index, (actions[index],))[0], action)
        actions[index] = action

    for _ in range(8 * len(hours) + 1):
        level, violation, capped = start_level, None, None
        levels_before: list[float] = []
        for index, hour in enumerate(hours):
            levels_before.append(level)
            details: dict = {}
            level = step_hour(hour, level, actions[index], cfg, limits[index], details)[0]
            if hour.floor is not None and actions[index] == "force_discharge":
                free: dict = {}
                step_hour(replace(hour, floor=None), levels_before[index], actions[index], cfg, limits[index], free)
                if free["sold"] > details["sold"] + 0.01:
                    capped = (index, details["sold"])
                    break
            if hour.floor is not None and level < hour.floor - 1e-6:
                violation = index
                break
        if capped is not None:
            index, sold = capped
            if sold < max(cfg.min_sell_kwh, 0.01):
                record(index, hold)
                limits[index] = None
            else:
                record(index, "force_discharge")
                limits[index] = math.floor(sold * 100.0) / 100.0
            continue
        if violation is None:
            break
        floor = hours[violation].floor
        current = level
        best = None  # (price, index, action, limit)
        for index in range(violation + 1):
            hour = hours[index]
            if hour.grid == GRID_FORCED:
                continue  # it charges all it can already
            before = levels_before[index]
            candidates: list[tuple[float, str, float | None]] = []
            if actions[index] == "force_discharge" and hold not in hour.forbidden:
                candidates.append((hour.sell, hold, None))
            if actions[index] == "discharge_allowed" and hold != "discharge_allowed" and hour.consumption > 0.0 and hold not in hour.forbidden:
                candidates.append((hour.buy, hold, None))
            if (
                "grid_charging" not in cfg.unsupported
                and _grid_open(hour, FOR_STORM)
                and before < cfg.level_max - 0.01
                and not (actions[index] == "grid_charging" and limits[index] is None)
            ):
                for fraction in FRACTIONS:
                    candidates.append((hour.buy, "grid_charging", None if fraction == 1.0 else cfg.max_charge * hour.fraction * fraction))
            for price, action, limit in candidates:
                if action == "grid_charging" and limits[index] is not None and actions[index] == "grid_charging" and limit is not None and limit <= limits[index]:
                    continue  # not more than the plan charges already
                trial_actions, trial_limits = list(actions), list(limits)
                trial_actions[index], trial_limits[index] = action, limit
                raised = _level_from(hours, before, cfg, trial_actions, trial_limits, index, violation)
                if raised <= current + 1e-6:
                    continue
                if action == "grid_charging" and raised < floor - 1e-6 and limit is not None:
                    continue  # a smaller part that doesn't reach the level: the full rate is tried
                if best is None or price < best[0] - 1e-9:
                    best = (price, index, action, limit)
                break  # the smallest part that works (or the cancelled sale, or the hold) of this hour
        if best is None:
            break
        _, index, action, limit = best
        record(index, action)
        limits[index] = limit
    return actions, limits, changed


def storm_holds_not_needed(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None], changed
) -> set[int]:
    """The hours enforce_storm_floor() made a hold where using the battery would not take it further under a storm level (a sale so
    small that it was dropped, or a hold that the later ones made needless): energy older than the max. age may still be used there."""

    def shortfall(plan_actions: list[str], plan_limits: list) -> float:
        level, total = start_level, 0.0
        for index, hour in enumerate(hours):
            level = step_hour(hour, level, plan_actions[index], cfg, plan_limits[index])[0]
            total += max((hour.floor or 0.0) - level, 0.0)
        return total

    held = sorted(index for index in changed if actions[index] == HOLD)
    if not held:
        return set()
    free, base = set(), shortfall(actions, limits)
    actions, limits = list(actions), list(limits)
    for index in held:
        trial, trial_limits = list(actions), list(limits)
        trial[index], trial_limits[index] = "discharge_allowed", None
        if shortfall(trial, trial_limits) <= base + 1e-6:
            free.add(index)
            actions, limits = trial, trial_limits  # together they must not take it under the level either
    return free


def taper_cuts(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None], result: OptimizerResult
) -> dict[int, float]:
    """{index: kWh} of the grid charge hours of a given plan (the rules') that ask more than the battery takes.

    result is simulate() of the plan with cfg (the battery tapers there); the same hour without the taper is what the plan was
    made for. Only the taper counts: an hour that asks more than its part of an hour allows is not a taper's doing."""
    plain = replace(cfg, charge_taper=())
    cuts: dict[int, float] = {}
    for index, hour in enumerate(hours):
        if actions[index] != "grid_charging":
            continue
        before = result.levels[index - 1] if index else start_level
        full = step_hour(hour, before, "grid_charging", plain, limits[index])[3]
        if result.grid_kwh[index] < full - 0.03:
            cuts[index] = result.grid_kwh[index]
    return cuts


def discharge_taper_cuts(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None], result: OptimizerResult
) -> dict[int, tuple[float, float, float]]:
    """{index: (kWh, share, capacity)} of the sale hours of a given plan (the rules') where the battery gives less than the
    plan was made for at its level: the kWh of the sale it gives, the share of the sale it gives (tapered / without the
    taper, from the same level in the same step, so the part of the current hour that has passed is in both and cancels),
    and the most it gives in the hour at its pace (the discharge rate walked down through the bands, for the cap of a sell
    period: a sale in some of the hour's periods can fit in the hour and still be more than its periods give).

    Like taper_cuts() for discharging: result is simulate() of the plan with cfg (the battery gives less when it is nearly
    empty there); the same hour from the same level without the discharge taper is what the plan was made for."""
    plain = replace(cfg, discharge_taper=())
    cuts: dict[int, tuple[float, float, float]] = {}
    for index, hour in enumerate(hours):
        if actions[index] != "force_discharge":
            continue
        before = result.levels[index - 1] if index else start_level
        tapered: dict = {}
        full: dict = {}
        step_hour(hour, before, "force_discharge", cfg, limits[index], tapered)
        step_hour(hour, before, "force_discharge", plain, limits[index], full)
        # the rate itself (walked down through the bands), as the rules size their sell periods: not the energy left, and
        # not the efficiency, which differs between the two powers
        capacity = discharge_energy_kwh(cfg.discharge_taper, before, hour.fraction, cfg.max_discharge, cfg.battery_size / 100.0, cfg.efficiency)
        if tapered["sold"] < full["sold"] - 0.03 or capacity < cfg.max_discharge * hour.fraction - 0.03:
            share = max(tapered["sold"], 0.0) / full["sold"] if full["sold"] > 0 else 1.0
            cuts[index] = (max(tapered["sold"], 0.0), min(share, 1.0), max(capacity, 0.0))
    return cuts
