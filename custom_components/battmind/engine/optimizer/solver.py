"""The dynamic programming, and the plans made with it (the rules, the chosen hours, per day)."""
from __future__ import annotations

from dataclasses import replace

from ...utils.grid_hours import FOR_STORM, FOR_TARGET
from ...utils.taper import level_before_charge
from ..storm import STORM_RULE, STORM_SHORTFALL_PENALTY
from .models import (
    ACTIONS, FRACTIONS, GRID_CLOSED, GRID_FORCED, GRID_RELEASED, HOLD, MAX_ROUNDS, OptimizerConfig, OptimizerHour,
    OptimizerResult, Rerun, Solved, _Tables, _TargetTables,
)
from .step import _Later, _allowed, _grid_open, _later, step_hour, storm_holds
from .level_target import (
    LEVEL_TARGET_RULE, _before_target, _beyond_target, _charge_to, _lowest_start, _step_in_plan, _sun_replaced, _target_aims,
    has_level_target, target_needs, target_shortfall,
)
from .rules import _unaged_left, old_energy, old_energy_limits
from .explain import CHOSEN_HOUR_RULE, FULL_CHARGE_RULE, GRID_CHARGE_SWITCHES, RULE_SWITCHES, explain


def _left_out(
    hour: OptimizerHour, level: float, action: str, limit: float | None, cfg: OptimizerConfig, aim: tuple[OptimizerHour, float] | None = None,
    exact: float | None = None, top_up: bool = False,
) -> bool:
    """True when what the user has decided for the hour (OptimizerHour.grid) leaves this option out. At least one is always left.

    aim, exact: the battery level target ahead and the charge that ends exactly at it (_optimize_targets()), None without one."""
    if hour.grid == GRID_FORCED:
        if _allowed(hour, level, "grid_charging", cfg, 0.0, top_up=top_up):
            return action != "grid_charging" or limit != cfg.max_charge
        # full: it holds. Used in the same hour, the battery would charge and discharge in turns until the hour is over
        return action != HOLD and HOLD not in cfg.unsupported
    if action != "grid_charging":
        return False
    if hour.grid == GRID_CLOSED:
        return True
    if FOR_STORM in hour.grid_for and hour.floor_ahead is not None:
        # up to the storm level: the smallest part of the charge rate that reaches it
        less = max((cfg.max_charge if limit is None else limit) - cfg.max_charge * FRACTIONS[0], 0.0)
        if step_hour(hour, level, action, cfg, less)[0] < hour.floor_ahead - 1e-6:
            return False
    if FOR_TARGET in hour.grid_for and aim is not None:
        return limit != exact and _beyond_target(aim, hour, level, limit, cfg)
    return True


# Full charge: what a plan that is not full by the deadline pays in the DP (steering only, never in a cost). Large and finite,
# so the DP can't become infeasible: when no plan reaches full, every plan of the layer pays it, which is how it is detected.
FULL_CHARGE_PENALTY = 1e9


def _penalty_scale(cfg: OptimizerConfig) -> float:
    """The steering penalties (storm shortfall, full charge) are per kWh in a currency worth about a krone: in a currency
    worth much less (VND, IDR: prices in the thousands) a price difference could be larger than the penalty, so they follow
    the scale up. Never down: kroner and euro plans are unchanged."""
    return max(cfg.price_scale, 1.0)


def _full_charge_deadline(hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig) -> int | None:
    """Index of the last hour of the full charge requirement (cfg.full_deadline), None without one.

    None too when the battery is full already at the start, or when no hour of these hours is before the deadline."""
    if cfg.full_deadline is None or cfg.full_level is None or start_level >= cfg.full_level - 1e-6:
        return None
    return next((i for i in range(len(hours) - 1, -1, -1) if hours[i].timestamp <= cfg.full_deadline), None)


def _full_charge_layer(
    hour: OptimizerHour, levels: list[float], index, options, full: list[float], not_full: list[float] | None,
    cfg: OptimizerConfig, later: _Later, to_kwh: float,
) -> tuple[list[float], list[tuple[str, float | None]]]:
    """One hour of the DP for the plans that have not been full yet (full charge requirement).

    full: the value of the next hour for plans that have been full (the plain DP), not_full: of those that have not
    (None in the deadline hour: not full at its end pays FULL_CHARGE_PENALTY). Solar charging can't be blocked before
    the battery has been full. The steering terms are those of optimize().

    The table works on the 0.5 % grid, the plan follows the exact level (up to step / 2 lower): full in the table is
    step / 2 above full_level, so a plan that is full here is full at its exact level too (at most level_max, which a
    charge reaches exactly)."""
    reached = min(cfg.full_level + cfg.step / 2, cfg.level_max) - 1e-6
    new_value, new_choice = [], []
    for level in levels:
        best_cost, best_option = None, options[0]
        for option in options:
            action, limit = option
            if action == "blocked_solar_charge" or (hour.grid and _left_out(hour, level, action, limit, cfg, top_up=True)):
                continue
            new_level, cost, delivered, _ = step_hour(hour, level, action, cfg, limit)
            if not _allowed(hour, level, action, cfg, delivered, later, top_up=True):
                continue
            if new_level >= reached:
                after = full[index(new_level)]
            elif not_full is None:
                after = full[index(new_level)] + FULL_CHARGE_PENALTY * _penalty_scale(cfg)
            else:
                after = not_full[index(new_level)]
            total = cost + delivered * cfg.min_profit_per_kwh + after
            if hour.ceiling is not None:
                total += max(new_level - hour.ceiling, 0.0) * to_kwh * hour.ceiling_cost
            if hour.floor is not None:  # the storm warning's level, as in optimize()
                total += max(hour.floor - new_level, 0.0) * to_kwh * STORM_SHORTFALL_PENALTY * _penalty_scale(cfg)
            if action == "force_discharge":
                total += cfg.min_total_profit
            if best_cost is None or total < best_cost - 1e-9:
                best_cost, best_option = total, option  # the same object: the tables of every round are kept (Solved)
        new_value.append(FULL_CHARGE_PENALTY * _penalty_scale(cfg) * 2 if best_cost is None else best_cost)
        new_choice.append(best_option)
    return new_value, new_choice


def _grid_index(cfg: OptimizerConfig):
    """level (%) -> the index of the nearest grid level of the tables."""
    steps = int(round((cfg.level_max - cfg.level_min) / cfg.step))

    def index(level: float) -> int:
        return min(max(int(round((level - cfg.level_min) / cfg.step)), 0), steps)

    return index


def _tables(
    hours: list[OptimizerHour], cfg: OptimizerConfig, end_value_per_kwh: float, later: list[_Later], deadline: int | None, first: int = 0
) -> _Tables:
    """The dynamic programming of optimize(), backward from the end to hour `first`."""
    steps = int(round((cfg.level_max - cfg.level_min) / cfg.step))
    levels = [cfg.level_min + i * cfg.step for i in range(steps + 1)]
    to_kwh = cfg.battery_size / 100.0
    index = _grid_index(cfg)

    def worth(table: list[float], level: float) -> float:
        """The table's cost from a level. A standby drain moves a level less than the grid's step in an hour, so with one the
        table is read between its two grid levels; without one it is the nearest grid level, as always."""
        if cfg.standby_drain <= 0.0:
            return table[index(level)]
        position = min(max((level - cfg.level_min) / cfg.step, 0.0), float(steps))
        low = min(int(position), steps)
        high = min(low + 1, steps)
        return table[low] + (table[high] - table[low]) * (position - low)

    # value[i] = lowest cost from this hour to the end starting at levels[i]
    value = [-(level - cfg.level_min) * to_kwh * end_value_per_kwh for level in levels]
    options = [(action, None) for action in ACTIONS if action not in ("grid_charging", "force_discharge")]
    options += [("grid_charging", cfg.max_charge * fraction) for fraction in FRACTIONS]
    options += [("force_discharge", cfg.max_discharge * fraction) for fraction in FRACTIONS]  # capped per hour by its rate
    choice: list[list[tuple[str, float | None]]] = []
    # full charge: a second layer for the plans that have not been full yet, only up to the deadline and only with a requirement
    full_value: list[float] | None = None
    full_choice: list[list[tuple[str, float | None]]] = []
    for position in reversed(range(first, len(hours))):
        hour = hours[position]
        new_value, new_choice = [], []
        for level in levels:
            best_cost, best_option = None, options[0]
            for option in options:
                action, limit = option
                if hour.grid and _left_out(hour, level, action, limit, cfg):
                    continue
                new_level, cost, delivered, _ = step_hour(hour, level, action, cfg, limit)
                if not _allowed(hour, level, action, cfg, delivered, later[position]):
                    continue
                # min_profit_per_kwh / min_total_profit only steer the choice, the reported costs are real money
                total = cost + delivered * cfg.min_profit_per_kwh + worth(value, new_level)
                if hour.ceiling is not None:
                    total += max(new_level - hour.ceiling, 0.0) * to_kwh * hour.ceiling_cost
                if hour.floor is not None:
                    total += max(hour.floor - new_level, 0.0) * to_kwh * STORM_SHORTFALL_PENALTY * _penalty_scale(cfg)
                if action == "force_discharge":
                    total += cfg.min_total_profit
                if best_cost is None or total < best_cost - 1e-9:
                    best_cost, best_option = total, option  # the same object: the tables of every round are kept (Solved)
            new_value.append(best_cost)
            new_choice.append(best_option)
        if deadline is not None and position <= deadline:
            full_value, layer = _full_charge_layer(
                hour, levels, index, options, value, full_value if position < deadline else None, cfg, later[position], to_kwh
            )
            full_choice = [layer, *full_choice]
        value, choice = new_value, [new_choice, *choice]
    return _Tables(value, choice, full_value, full_choice)


def optimize(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value_per_kwh: float, rerun: Rerun | None = None,
    forced: list[tuple[str, float | None]] | None = None, solved: Solved | None = None,
) -> OptimizerResult:
    """Cheapest action per hour for the whole horizon (backward dynamic programming).

    end_value_per_kwh values the energy left in the battery (battery side) at the end of the
    horizon, else the cheapest plan would always empty the battery in the last hours.
    rerun: the tables of a plan of the same hours (Rerun). forced: what the first hours do instead of what the tables choose
    ((action, limit) of each), to see what it would cost. Neither is used for the plan itself. solved: where the tables are kept.
    """
    if has_level_target(hours):
        return _optimize_targets(hours, start_level, cfg, end_value_per_kwh, rerun, forced, solved)
    to_kwh = cfg.battery_size / 100.0
    index = _grid_index(cfg)
    deadline = _full_charge_deadline(hours, start_level, cfg)
    if rerun is None:
        def make() -> _Tables:
            return _tables(hours, cfg, end_value_per_kwh, _later(hours, cfg), deadline)

        tables = make() if solved is None else solved.get(hours, cfg, end_value_per_kwh, deadline, make)
    else:
        tables = rerun.tables
        if tables.full_value is None:
            deadline = None  # the plan had no full charge to reach: nor does the same plan from another level
    choice, full_value, full_choice = tables.choice, tables.full_value, tables.full_choice

    result = OptimizerResult(reruns=[Rerun(hours, cfg, end_value_per_kwh, tables)])
    # the deadline hour for the "reached full" check, also when the table can't promise full (the plan may still reach it
    # between the table's grid and full_level: then it is reached, not dropped)
    last = deadline
    # no plan reaches full by the deadline: the requirement is dropped and the plan is the one without it
    if deadline is not None and full_value[index(start_level)] >= FULL_CHARGE_PENALTY * _penalty_scale(cfg) / 2:
        result.full_dropped, deadline = "unreachable", None
    level, unaged = start_level, cfg.unaged
    for position, (hour, hour_choice) in enumerate(zip(hours, choice)):
        action, limit = hour_choice[index(level)]
        if deadline is not None and position <= deadline and result.full_reached is None:
            action, limit = full_choice[position][index(level)]
        if forced is not None and position < len(forced):
            action, limit = forced[position]
        # the age of the energy follows from this plan's own charges, so it is checked on the way: old
        # energy is never held back (the table above only knows the limits of the previous round)
        unaged = _unaged_left(unaged, level, cfg)
        old = old_energy(hour, level, cfg, result.charged, unaged)
        if old > 0.0 and action == HOLD and hour.consumption > 0.0 and hour.grid != GRID_FORCED and not storm_holds(hour, level, cfg):
            action, limit = "discharge_allowed", None
            result.held_old += 1
        previous = level
        level, cost, delivered, grid_kwh = step_hour(hour, level, action, cfg, limit)
        unaged = _unaged_left(unaged, level, cfg)
        result.unaged_end = unaged
        if level > previous + 1e-6:
            result.charged.append((hour.timestamp, level - previous))
        result.old.append(round(old, 2))
        result.actions.append(action)
        result.limits.append(limit)
        result.grid_kwh.append(round(grid_kwh, 2))
        result.sold_kwh.append(round(delivered - min(delivered, hour.consumption), 2) if action == "force_discharge" else 0.0)
        result.levels.append(round(level, 1))
        result.costs.append(round(cost, 3))
        if last is not None and position <= last and result.full_reached is None and level >= cfg.full_level - 1e-6:
            result.full_reached = position  # the exact level, not the 0.5 % grid of the DP
    if result.full_reached is not None:
        result.full_dropped = None
    elif deadline is not None and rerun is None:
        # the forward pass left the table's plan (old energy is used instead of held) and doesn't reach full: the holds and
        # charges made for the full charge are not kept, the plan is the one without the requirement. It is dropped unless
        # that plan reaches full by itself (its levels are rounded to 0.1 %). The failed plan is kept for its max. age limits.
        plain = optimize(hours, start_level, replace(cfg, full_deadline=None, full_level=None), end_value_per_kwh, solved=solved)
        plain.full_reached = next((j for j, value in enumerate(plain.levels[: last + 1]) if value >= cfg.full_level - 1e-6), None)
        plain.full_dropped = None if plain.full_reached is not None else "unreachable"
        plain.full_missed = result
        return plain
    result.end_value = (level - cfg.level_min) * to_kwh * end_value_per_kwh
    result.total = sum(result.costs) - result.end_value
    return result


def _optimize_targets(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value_per_kwh: float, rerun: Rerun | None = None,
    forced: list[tuple[str, float | None]] | None = None, solved: Solved | None = None,
) -> OptimizerResult:
    """optimize() for hours with a battery level target (OptimizerHour.target). Without a target optimize() never comes here.

    The same dynamic programming, the same steering terms and the same second layer for a full charge that is due: the target and
    the full charge are two conditions of their own. What is different:
    - a plan pays STORM_SHORTFALL_PENALTY per kWh it is under the target at the time of the target, which can be inside an hour
      (level_at_target());
    - an hour before a target can also charge exactly up to it, so the target never buys a quarter of an hour's charge too much;
    - the tables are read between the grid levels, and the way forward chooses each action from the exact level instead of the
      nearest grid level: half a step under the target is a missed target.

    Only up to the last target. The hours after it have the tables and the choices of optimize() itself (_tables()), so the
    target changes them only through the level it leaves in the battery. Before it the plan can still be a few hundredths cheaper
    than optimize() would make it (it reads its tables finer), so the difference of the two can be a little under 0.
    """
    steps = int(round((cfg.level_max - cfg.level_min) / cfg.step))
    levels = [cfg.level_min + i * cfg.step for i in range(steps + 1)]
    to_kwh = cfg.battery_size / 100.0
    short_cost = to_kwh * STORM_SHORTFALL_PENALTY * _penalty_scale(cfg)
    full_penalty = FULL_CHARGE_PENALTY * _penalty_scale(cfg)

    def worth(table: list[float], level: float) -> float:
        position = min(max((level - cfg.level_min) / cfg.step, 0.0), float(steps))
        low = min(int(position + 1e-9), steps)
        high = min(low + 1, steps)
        if position - low <= 1e-9:
            return table[low]
        if max(table[low], table[high]) >= full_penalty / 2:
            return max(table[low], table[high])  # full can't be reached from one of the two: never counted on in between
        return table[low] + (table[high] - table[low]) * (position - low)

    options = [(action, None) for action in ACTIONS if action not in ("grid_charging", "force_discharge")]
    options += [("grid_charging", cfg.max_charge * fraction) for fraction in FRACTIONS]
    options += [("force_discharge", cfg.max_discharge * fraction) for fraction in FRACTIONS]
    later = _later(hours, cfg)
    deadline = _full_charge_deadline(hours, start_level, cfg)
    if rerun is not None and rerun.tables.full_value is None:
        deadline = None  # as in optimize()
    parts = [_before_target(hour) if hour.target is not None else None for hour in hours]
    aims = _target_aims(hours, cfg)
    # the first hour after the last target: from there on it is optimize()
    tail = 1 + max(position for position, hour in enumerate(hours) if hour.target is not None or hour.target_end is not None)
    made = rerun.tables if rerun is not None else None
    if solved is not None and made is None:
        # (filled in below, when it is new)
        made = solved.get(hours, cfg, end_value_per_kwh, deadline, lambda: _TargetTables([], {}, None))
    fresh = made is None or not made.value
    after = _tables(hours, cfg, end_value_per_kwh, later, deadline, tail) if fresh else made.after
    index = _grid_index(cfg)

    # the cost from the start of each hour: of the plans that have been full (or need not be), and of those that have not
    tables: list[list[float]] = [[]] * tail + [after.value]
    missing_tables: dict[int, list[float]] = {} if after.full_value is None else {tail: after.full_value}
    if not fresh:
        tables, missing_tables = made.value, made.missing

    def best(position: int, level: float, missing: bool, full_from: float) -> tuple[float, tuple[str, float | None]]:
        """The cheapest action of the hour from a level. missing: the battery has not been full yet and has to be."""
        hour, part, aim = hours[position], parts[position], aims[position]
        after_full = tables[position + 1]
        after_missing = missing_tables.get(position + 1) if missing and position < deadline else None
        exact = (
            _charge_to(aim[0], level, aim[1], cfg, cfg.max_charge * hour.fraction)
            if aim is not None and level < aim[1] and "grid_charging" not in cfg.unsupported else None
        )
        best_cost, best_option = None, options[0]
        for option in options if exact is None else (*options, ("grid_charging", exact)):
            action, limit = option
            if missing and action == "blocked_solar_charge":
                continue
            if hour.grid and _left_out(hour, level, action, limit, cfg, aim, exact, missing):
                continue
            new_level, cost, delivered, bought = step_hour(hour, level, action, cfg, limit)
            if not _allowed(hour, level, action, cfg, delivered, later[position], top_up=missing):
                continue
            if part is not None and action == "grid_charging":
                cost += _sun_replaced(hour, level, cfg, limit, bought)[1]
            if (
                hour.target_only and action == "grid_charging" and limit != exact and not missing and hour.floor_ahead is None
                and hour.grid != GRID_FORCED
            ):
                # a charge that gives more than the target needs would be the charge of a rule that is switched off
                if aim is None or _beyond_target(aim, hour, level, limit, cfg):
                    continue
            if not missing or new_level >= full_from:
                rest = worth(after_full, new_level)
            elif after_missing is None:
                rest = worth(after_full, new_level) + full_penalty
            else:
                rest = worth(after_missing, new_level)
            # min_profit_per_kwh / min_total_profit only steer the choice, as in optimize()
            total = cost + delivered * cfg.min_profit_per_kwh + rest
            if hour.ceiling is not None:
                total += max(new_level - hour.ceiling, 0.0) * to_kwh * hour.ceiling_cost
            if hour.floor is not None:
                total += max(hour.floor - new_level, 0.0) * short_cost
            if part is not None or hour.target_end is not None:
                total += target_shortfall(hour, level, action, cfg, limit, new_level, part) * short_cost
            if action == "force_discharge":
                total += cfg.min_total_profit
            if best_cost is None or total < best_cost - 1e-9:
                best_cost, best_option = total, option  # the same object: the tables of every round are kept (Solved)
        return full_penalty * 2 if best_cost is None else best_cost, best_option

    reached = min(cfg.full_level + cfg.step / 2, cfg.level_max) - 1e-6 if deadline is not None else 0.0
    for position in reversed(range(tail)) if fresh else ():
        tables[position] = [best(position, level, False, 0.0)[0] for level in levels]
        if deadline is not None and position <= deadline:
            missing_tables[position] = [best(position, level, True, reached)[0] for level in levels]

    if made is None:
        made = _TargetTables(tables, missing_tables, after)
    made.value, made.missing, made.after = tables, missing_tables, after
    result = OptimizerResult(reruns=[Rerun(hours, cfg, end_value_per_kwh, made)])
    last = deadline
    if deadline is not None and best(0, start_level, True, cfg.full_level - 1e-6)[0] >= full_penalty / 2:
        result.full_dropped, deadline = "unreachable", None
    level, unaged = start_level, cfg.unaged
    for position, hour in enumerate(hours):
        missing = deadline is not None and position <= deadline and result.full_reached is None
        if forced is not None and position < len(forced):
            action, limit = forced[position]
        elif position < tail:
            action, limit = best(position, level, missing, cfg.full_level - 1e-6 if missing else 0.0)[1]
        else:
            action, limit = (after.full_choice if missing else after.choice)[position - tail][index(level)]
        unaged = _unaged_left(unaged, level, cfg)
        old = old_energy(hour, level, cfg, result.charged, unaged)
        if old > 0.0 and action == HOLD and hour.consumption > 0.0 and hour.grid != GRID_FORCED and not storm_holds(hour, level, cfg):
            action, limit = "discharge_allowed", None
            result.held_old += 1
        previous = level
        level, cost, delivered, grid_kwh = _step_in_plan(hour, level, action, cfg, limit)
        unaged = _unaged_left(unaged, level, cfg)
        result.unaged_end = unaged
        if level > previous + 1e-6:
            result.charged.append((hour.timestamp, level - previous))
        result.old.append(round(old, 2))
        result.actions.append(action)
        result.limits.append(limit)
        result.grid_kwh.append(round(grid_kwh, 2))
        result.sold_kwh.append(round(delivered - min(delivered, hour.consumption), 2) if action == "force_discharge" else 0.0)
        result.levels.append(round(level, 1))
        result.costs.append(round(cost, 3))
        if last is not None and position <= last and result.full_reached is None and level >= cfg.full_level - 1e-6:
            result.full_reached = position
    if result.full_reached is not None:
        result.full_dropped = None
    elif deadline is not None and rerun is None:
        # as in optimize(): the full charge is dropped, never the target
        plain = _optimize_targets(hours, start_level, replace(cfg, full_deadline=None, full_level=None), end_value_per_kwh, solved=solved)
        plain.full_reached = next((j for j, value in enumerate(plain.levels[: last + 1]) if value >= cfg.full_level - 1e-6), None)
        plain.full_dropped = None if plain.full_reached is not None else "unreachable"
        plain.full_missed = result
        return plain
    result.end_value = (level - cfg.level_min) * to_kwh * end_value_per_kwh
    result.total = sum(result.costs) - result.end_value
    return result


def optimize_with_rules(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value_per_kwh: float, enabled, rounds: int = MAX_ROUNDS,
    *, solved: Solved | None = None,
) -> tuple[OptimizerResult, list[dict | None]]:
    """optimize(), but actions whose rule is switched off (enabled(switch) is False) are forbidden in that hour.

    With cfg.max_age_hours energy older than that is not held back. optimize() already makes sure of it
    for the plan it returns; when it had to change the plan, the plan is made again with the age limits
    of the charges in this plan, so the table knows where the old energy is.

    Forbidding an hour usually moves the action to the next best hour, which is forbidden in the next round,
    so a long stretch of similar hours needs many rounds (up to 25 were seen). The result is only a plan that
    follows the switches when a round found nothing more to forbid: result.converged says so. Without it
    (rounds used up) the caller must not use the plan to control the battery. solved: the tables of an earlier plan of the same hours.
    """
    solved = solved or Solved(hours, cfg, end_value_per_kwh)
    for hour in hours:
        hour.forbidden = set()
        hour.old_above = None
    if has_level_target(hours):
        only = not any(enabled(switch) for switch in GRID_CHARGE_SWITCHES)
        last = max(index for index, hour in enumerate(hours) if hour.target is not None or hour.target_end is not None)
        for index, hour in enumerate(hours):
            hour.target_only = only
            if only and index > last and hour.grid != GRID_FORCED and hour.floor is None and hour.floor_ahead is None and cfg.full_deadline is None:
                # nothing may charge after the last target: said at once instead of one hour per round
                hour.forbidden.add("grid_charging")
    result, explanations = None, []
    converged = False
    seen_limits = {tuple(hour.old_above for hour in hours)}
    for _ in range(rounds):
        result = optimize(hours, start_level, cfg, end_value_per_kwh, solved=solved)
        explanations = explain(hours, result, cfg, start_level)
        changed = False
        for index, (action, explanation) in enumerate(zip(result.actions, explanations)):
            # a charge for a storm warning belongs to no rule switch: it is never forbidden
            if explanation and explanation["rule"] in (FULL_CHARGE_RULE, LEVEL_TARGET_RULE, CHOSEN_HOUR_RULE):
                # the full charge has no switch (only its number), the battery level target only its own: never forbidden. A charge
                # that gives more than the target needs for a rule that is off is cut to what the target needs
                rule = explanation.get("beyond")
                if rule is not None and not hours[index].target_only and not any(enabled(switch) for switch in RULE_SWITCHES[rule]):
                    hours[index].target_only = changed = True
                continue
            if explanation and explanation["rule"] != STORM_RULE and not any(enabled(switch) for switch in RULE_SWITCHES[explanation["rule"]]):
                forbid_index, forbid_action = explanation.get("forbid", (index, action))
                if forbid_action not in hours[forbid_index].forbidden:
                    hours[forbid_index].forbidden.add(forbid_action)
                    changed = True
        # the limits follow the charges of the latest plan: also drop limits this plan has no old energy for
        # (a full charge that missed full because of held old energy: the limits of that plan, so the next round reaches it)
        aged = result.full_missed if result.full_missed is not None and result.full_missed.held_old else result
        if cfg.max_age_hours is not None and (aged.held_old or any(hour.old_above is not None for hour in hours)):
            limits = old_energy_limits(hours, cfg, aged.charged, start_level, aged.levels)
            if limits != [hour.old_above for hour in hours]:
                # The limits can flip between two plans for ever (the charges of one plan give the limits of the other).
                # A limit set seen before is a cycle: stop there. Every plan keeps the max. age exactly (optimize()
                # enforces it in its forward pass), the limits only tell the table where the old energy is.
                if tuple(limits) not in seen_limits:
                    seen_limits.add(tuple(limits))
                    for hour, limit in zip(hours, limits):
                        hour.old_above = limit
                    changed = True
        if not changed:
            converged = True
            break
    result.converged, result.solved = converged, solved
    return result, explanations


# % the level before chosen hours may be above what it would be without the grid: rounding (the tables' steps), never a reason to sell
CEILING_SLACK = 1.0


def chosen_runs(hours: list[OptimizerHour]) -> list[tuple[int, int]]:
    """[(first, last index)] of the consecutive hours the user has chosen to charge in that an hour before may take the room of."""
    runs: list[tuple[int, int]] = []
    for index, hour in enumerate(hours):
        if hour.grid != GRID_FORCED:
            continue
        if runs and runs[-1][1] == index - 1:
            runs[-1] = (runs[-1][0], index)
        else:
            runs.append((index, index))
    return [(first, last) for first, last in runs if any(hour.grid == "" for hour in hours[:first])]


def optimize_chosen(solve, hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, *args):
    """solve(hours, start_level, cfg, *args) -> (result, explanations), with room left for the hours the user has chosen to charge in.

    Everything is bought and sold at its real price, also in a chosen hour, so emptying the battery before a dear one is planned only
    when it really pays. What the user has decided is that the energy is bought in that hour, so grid charging before it may not fill
    the room it needs: the hour before ends no higher than the level the chosen hours can fill the battery from at the full charge
    rate, or than the level it has when the grid only charges what a storm level, a battery level target or a full charge that is due
    needs before them (the sun and what is in the battery stay where they are). That level is found with a plan of its own, and the
    limit is a steering cost above the dearest chosen hour, so it can always be kept without selling for it.
    Without chosen hours this is solve() itself."""
    for hour in hours:
        hour.ceiling, hour.ceiling_cost = None, 0.0
    runs = chosen_runs(hours) if cfg.battery_size > 0.0 and "grid_charging" not in cfg.unsupported else []
    if not runs:
        return solve(hours, start_level, cfg, *args)
    natural = []
    for index, hour in enumerate(hours):
        hour = replace(hour, forbidden=set(), old_above=None)
        ahead = next((first for first, _ in runs if first > index), None)
        due = (
            cfg.full_deadline is not None and ahead is not None and hour.timestamp <= cfg.full_deadline < hours[ahead].timestamp
            and start_level < cfg.full_level - 1e-6
        )
        if hour.grid == "" and ahead is not None and not due:
            hour.grid, hour.grid_for = GRID_RELEASED, (FOR_STORM, FOR_TARGET)
        natural.append(hour)
    levels = solve(natural, start_level, cfg, *args)[0].levels
    for first, last in runs:
        start = cfg.level_max
        for hour in reversed(hours[first : last + 1]):
            start = _lowest_start(hour, start, cfg)
        before = hours[first - 1]
        before.ceiling = min(max(start, levels[first - 1]) + CEILING_SLACK, cfg.level_max)
        # twice what a kWh bought earlier could save in the chosen hours: the charge of an hour comes in quarters, and one that ends a
        # little over the level is not worth it either
        prices = [hour.buy for hour in hours[first : last + 1]]
        paid = min((hour.buy for hour in hours[:first]), default=0.0)
        before.ceiling_cost = (max(*prices, 0.0) - min(paid, 0.0)) / cfg.efficiency * 2.0 + 0.05 * cfg.price_scale
    return solve(hours, start_level, cfg, *args)


def carry_floor(next_hours: list[OptimizerHour], cfg: OptimizerConfig) -> float | None:
    """The level a day has to end with so that the next day can still reach its storm levels (None: no level is needed).

    Walks back from each hour of the next day that has a level to keep, giving every hour up to it its full charge
    rate: what is left is what the day before has to bring. The next day optimises on its own from the level the day
    before ends with, so without this a storm just after midnight could not be charged for in time.
    """
    if cfg.battery_size <= 0.0:
        return None
    to_percent = 100.0 / cfg.battery_size
    carry = None
    for index, hour in enumerate(next_hours):
        if hour.floor is None:
            continue
        required = hour.floor
        for earlier in next_hours[: index + 1][::-1]:
            if not _grid_open(earlier, FOR_STORM):
                continue  # nothing is charged in it: the hour before has to bring all of it
            # the lowest level the hour can start at and still end at `required` (the battery tapers on the way up)
            if cfg.charge_taper:
                required = max(cfg.level_min, level_before_charge(cfg.charge_taper, required, earlier.fraction, cfg.max_charge, cfg.battery_size / 100.0, cfg.efficiency))
            else:
                required = max(cfg.level_min, required - cfg.max_charge * earlier.fraction * cfg.efficiency * to_percent)
        carry = required if carry is None else max(carry, required)
    return carry if carry is not None and carry > cfg.level_min + 1e-6 else None


def optimize_per_day(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value_per_kwh: float, enabled, solved: Solved | None = None,
) -> tuple[OptimizerResult, list[dict | None]]:
    """optimize_with_rules() for each day on its own (max 24 hours, ends at midnight - use_midnight_battery_level).

    A day starts at the battery level the day before ends with; the energy left at midnight is
    valued like at the end of the period.
    """
    solved = solved or Solved(hours, cfg, end_value_per_kwh, per_day=True)
    merged = OptimizerResult(solved=solved)
    explanations: list[dict | None] = []
    level = start_level
    days: dict = {}
    for hour in hours:
        days.setdefault(hour.timestamp.date(), []).append(hour)
    # full charge: only the day with the deadline has the requirement; a day before it that reaches full ends it
    full_pending = cfg.full_deadline is not None and cfg.full_level is not None and start_level < cfg.full_level - 1e-6
    day_list = list(days.values())
    # battery level target: a day has to end high enough for the targets of the days after it
    ends = dict(zip((id(hour) for hour in hours), target_needs(hours, cfg))) if has_level_target(hours) else {}
    for position, day_hours in enumerate(day_list):
        offset = len(merged.actions)
        # a storm level in the first hours of the next day: this day has to end high enough for it to be reachable
        carry = carry_floor(day_list[position + 1], cfg) if position + 1 < len(day_list) else None
        last_floor = day_hours[-1].floor
        if carry is not None:
            day_hours[-1].floor = max(last_floor or 0.0, carry)
        day_hours[-1].target_end = ends.get(id(day_hours[-1])) if position + 1 < len(day_list) else None
        # what the earlier days charged is part of the age of the energy
        day_cfg = cfg
        if cfg.max_age_hours is not None:
            unaged = cfg.unaged if merged.unaged_end is None else merged.unaged_end
            day_cfg = replace(cfg, charged_before=(*cfg.charged_before, *merged.charged), unaged=unaged)
        # the last day that starts before the deadline (its hour itself may be missing from the hours)
        deadline_day = full_pending and day_hours[0].timestamp <= cfg.full_deadline and (
            position + 1 == len(day_list) or day_list[position + 1][0].timestamp > cfg.full_deadline
        )
        if cfg.full_deadline is not None and not deadline_day:
            day_cfg = replace(day_cfg, full_deadline=None, full_level=None)
        result, day_explanations = optimize_with_rules(day_hours, level, day_cfg, end_value_per_kwh, enabled, solved=solved)
        # (copies: what the day has to end with for the next one is taken off its last hour again below)
        merged.reruns.extend(replace(rerun, hours=[replace(hour) for hour in rerun.hours]) for rerun in result.reruns)
        day_hours[-1].floor = last_floor
        day_hours[-1].target_end = None
        if full_pending:
            reached = result.full_reached
            if reached is None and not deadline_day:
                reached = next((j for j, value in enumerate(result.levels) if value >= cfg.full_level - 1e-6), None)
            if reached is not None:
                merged.full_reached, full_pending = offset + reached, False
            elif deadline_day:
                merged.full_dropped, full_pending = result.full_dropped, False
        for name in ("actions", "levels", "costs", "grid_kwh", "sold_kwh", "charged", "old", "limits"):
            getattr(merged, name).extend(getattr(result, name))
        merged.held_old += result.held_old
        merged.unaged_end = result.unaged_end
        merged.converged = merged.converged and result.converged
        for explanation in day_explanations:
            if explanation is not None:
                explanation = dict(explanation)
                if explanation.get("target") is not None:
                    explanation["target"] += offset
                if "forbid" in explanation:
                    explanation["forbid"] = (explanation["forbid"][0] + offset, explanation["forbid"][1])
            explanations.append(explanation)
        level = result.levels[-1] if result.levels else level
    merged.end_value = (level - cfg.level_min) * cfg.battery_size / 100.0 * end_value_per_kwh
    merged.total = sum(merged.costs) - merged.end_value
    return merged, explanations
