"""Why the plan charges nothing from the grid on a day, and what a kWh in the battery is worth to it.

Both are read off the plan that was just made and never change it. They use the optimiser's own tables (optimizer.py Rerun, Solved): the
tables hold what the rest of the plan costs from every battery level, so the plan from another level, or with a charge in an hour where
it has none, is followed through them. New tables are only made where a rule that is off, the age of the energy or a chosen hour makes
that plan go another way (MAX_NEW_TABLES), and once to see whether a limit on sales is what keeps a charge out. What can't be told for
sure is None or the code "unknown", never a guess.

With the rules in control the plan has no such tables: the value is unknown, and a reason is given only when the rules' own check
(the price, the loss, the wear and the min. profit per kWh) fails for the best price there is, or when nothing else can be the reason.
"""
from __future__ import annotations

import datetime
import logging
import math
from collections.abc import Container
from dataclasses import dataclass, field, replace

from ..const import price_decimals
from ..utils.flexible_overview import without_marker
from ..utils.helpers import days_between, reset_time_to_hour
from .level_target import _exists
from .optimizer import (
    CHOSEN_HOUR_RULE,
    FRACTIONS,
    FULL_CHARGE_RULE,
    GRID_CHARGE_SWITCHES,
    GRID_CLOSED,
    GRID_RELEASED,
    LEVEL_TARGET_MARGIN,
    LEVEL_TARGET_RULE,
    MIN_GRID_CHARGE_KWH,
    RULE_SWITCHES,
    OptimizerConfig,
    OptimizerHour,
    OptimizerResult,
    Rerun,
    TooMuchWork,
    _step_in_plan,
    explain,
    optimize,
    optimize_chosen,
    optimize_per_day,
    optimize_with_rules,
    target_levels,
)
from .storm import STORM_RULE

_LOGGER = logging.getLogger(__name__)

# the rules without a switch: an action of theirs is never forbidden (optimize_with_rules())
_NO_SWITCH = (STORM_RULE, FULL_CHARGE_RULE, LEVEL_TARGET_RULE, CHOSEN_HOUR_RULE)
# the value is that of 1 kWh, in a big battery of this part of it: the tables have a step of 0.5 %
VALUE_MIN_SHARE = 0.02
# more of the kWh than this still in the battery when the plan ends: its value would be the estimate for the energy left, not the plan's
VALUE_MAX_KEPT = 0.1
# hours of a day a charge is tried in, of those that are open for one and of those that are not
MAX_TRIES = 4
# the plan from another level may take the work of this many tables of the whole plan more, else the value is unknown
MAX_NEW_TABLES = 2
# a part of the kWh that decides what became of it
MOST = 0.5
# kWh: less is rounding
NOISE_KWH = 0.05
# the start of the value's row in the overview
STORED_VALUE_ROW = "| **💎 "
# the name of the setting a reason is about
SETTING_TEXTS = {
    "rule_off": "dashboard.what_if_rule_cheapest_hour_fill_planner",
    "sale_off": "dashboard.what_if_rule_grid_charge_to_sell",
    "sale_profit": "dashboard.what_if_rule_min_total_profit",
}


@dataclass
class PlanRun:
    """What the plan was made of, kept until it has been explained."""

    hours: list[OptimizerHour]
    start_level: float
    cfg: OptimizerConfig
    optimal: OptimizerResult
    rule_actions: list[str]
    rule_limits: list[float | None]
    sales: dict = field(default_factory=dict, repr=False)  # the plans of _sale_reason(), which every day may ask for


@dataclass
class Path:
    """A plan followed hour by hour. Its cost is not rounded, unlike OptimizerResult's."""

    hours: list[OptimizerHour] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    limits: list[float | None] = field(default_factory=list)
    flows: list[dict] = field(default_factory=list)  # the kWh of each hour (step_hour() details)
    levels: list[float] = field(default_factory=list)  # % at the end of each hour
    money: float = 0.0  # what it costs, less the value of the energy left
    steered: float = 0.0  # the same with the min. profits the optimiser adds to choose by

    def append(self, hours: list[OptimizerHour], level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]) -> float:
        """Follow these actions from `level`. Returns the level they end at."""
        for hour, action, limit in zip(hours, actions, limits):
            details: dict = {}
            level, cost, delivered, _ = _step_in_plan(hour, level, action, cfg, limit, details)
            self.money += cost
            self.steered += cost + delivered * cfg.min_profit_per_kwh + (cfg.min_total_profit if action == "force_discharge" else 0.0)
            self.flows.append(details)
            self.levels.append(level)
        self.hours += hours
        self.actions += actions
        self.limits += limits
        return level

    def end(self, level: float, cfg: OptimizerConfig, end_value: float) -> Path:
        worth = (level - cfg.level_min) * cfg.battery_size / 100.0 * end_value
        self.money -= worth
        self.steered -= worth
        return self

    def bought(self, index: int) -> float:
        """kWh from the grid in the hour."""
        flow = self.flows[index]
        return self.hours[index].consumption - flow["house"] + flow["grid"] + flow.get("standby_grid", 0.0)

    def sold(self, index: int) -> float:
        """kWh to the grid in the hour, the sun included."""
        flow = self.flows[index]
        return self.hours[index].solar - flow["solar_in"] - flow.get("standby_sun", 0.0) + flow["sold"]


def plan_path(optimal: OptimizerResult, start_level: float) -> Path:
    """The optimal plan itself."""
    path, level, offset = Path(), start_level, 0
    for rerun in optimal.reruns:
        end = offset + len(rerun.hours)
        level = path.append(rerun.hours, level, rerun.cfg, optimal.actions[offset:end], optimal.limits[offset:end])
        offset = end
    return path.end(level, optimal.reruns[-1].cfg, optimal.reruns[-1].end_value)


def _switched_off(rerun: Rerun, result: OptimizerResult, level: float, enabled) -> list[tuple[int, str]]:
    """(index, action) of the plan's actions whose rule is switched off, as optimize_with_rules() finds them."""
    found = []
    for index, (action, explanation) in enumerate(zip(result.actions, explain(rerun.hours, result, rerun.cfg, level))):
        if explanation and explanation["rule"] not in _NO_SWITCH and not any(enabled(switch) for switch in RULE_SWITCHES[explanation["rule"]]):
            found.append(explanation.get("forbid", (index, action)))
    return found


def path_from(optimal: OptimizerResult, start_level: float, enabled) -> Path | None:
    """The plan the optimiser would make from another battery level now, made in the same way and with the tables it already has. None
    when it would take too much work, or when that plan would not keep to the rules."""
    solved = optimal.solved

    def solve(hours, level, cfg):
        own = replace(solved, hours_left=MAX_NEW_TABLES * len(hours), tables=dict(solved.tables))
        return (optimize_per_day if solved.per_day else optimize_with_rules)(hours, level, cfg, solved.end_value, enabled, solved=own)

    try:
        other, _ = optimize_chosen(solve, [replace(hour, forbidden=set()) for hour in solved.hours], start_level, solved.cfg)
    except TooMuchWork:
        return None
    return plan_path(other, start_level) if other.converged else None


def path_with(
    optimal: OptimizerResult, start_level: float, index: int, action: str, limit: float | None, enabled=None, broken: list | None = None,
) -> Path:
    """The plan with one hour that does something else, and what the optimiser would do after it. broken gets what that plan does for a
    rule that is switched off ((hour, action), the changed hour too): the tables only know what the plan itself was kept from."""
    path, level, offset = Path(), start_level, 0
    known = [*zip(optimal.actions[:index], optimal.limits[:index]), (action, limit)]  # up to the hour it is the plan itself
    for rerun in optimal.reruns:
        result = optimize(rerun.hours, level, rerun.cfg, rerun.end_value, rerun, known[offset:offset + len(rerun.hours)])
        if broken is not None:
            broken += [(offset + hour, what) for hour, what in _switched_off(rerun, result, level, enabled)]
        level = path.append(rerun.hours, level, rerun.cfg, result.actions, result.limits)
        offset += len(rerun.hours)
    return path.end(level, optimal.reruns[-1].cfg, optimal.reruns[-1].end_value)


# ---------------------------------------------------------------------- #
# What a kWh in the battery is worth
# ---------------------------------------------------------------------- #


def value_step(cfg: OptimizerConfig) -> float:
    """The kWh the value is worked out for."""
    return max(1.0, cfg.battery_size * VALUE_MIN_SHARE)


def stored_kwh_value(run: PlanRun, enabled, no_sell_price: Container = ()) -> tuple[float | None, str | None]:
    """(what the plan would cost more with one kWh less in the battery now, per kWh; None) or (None, why it is not known).

    The kWh is one in the battery: what its use saves or earns, less the discharging loss and the wear. Real money, so the min. profits
    only decide what it is used for. no_sell_price: the hours without a sell price of their own."""
    cfg = run.cfg
    if cfg.battery_size <= 0.0 or run.optimal.solved is None:
        return None, "unknown"
    to_kwh = cfg.battery_size / 100.0
    kwh = value_step(cfg)
    less = run.start_level - kwh / to_kwh
    if less < cfg.level_min - 1e-9:
        return None, "empty"
    plan, other = plan_path(run.optimal, run.start_level), path_from(run.optimal, less, enabled)
    if other is None:
        return None, "unknown"
    kept = (plan.levels[-1] - other.levels[-1]) * to_kwh
    if abs(kept) > VALUE_MAX_KEPT * kwh:
        # the kWh itself is still there, or the two plans charge in other quarters of an hour's power and end at another level for that
        moved = sum(abs(one["grid"] - two["grid"]) + abs(one["solar_in"] - two["solar_in"]) for one, two in zip(plan.flows, other.flows))
        return None, "end" if kept > MOST * kwh and moved <= NOISE_KWH else "unknown"
    for index, hour in enumerate(plan.hours):
        if not hour.priced and abs(plan.bought(index) - other.bought(index)) > NOISE_KWH:
            return None, "no_prices"
        if hour.timestamp in no_sell_price and abs(plan.sold(index) - other.sold(index)) > NOISE_KWH:
            return None, "no_prices"
    # a battery level target the plan has without being made for it (level_target_optimize()): with less energy it could be missed, and
    # what it would take to have it is not in these tables
    reached = target_levels(run.hours, run.start_level, cfg, plan.actions, plan.limits)
    for index, level in target_levels(run.hours, less, cfg, other.actions, other.limits).items():
        if level < min(run.hours[index].target, reached[index]) - LEVEL_TARGET_MARGIN:
            return None, "unknown"
    value = (other.money - plan.money) / kwh
    return (value, None) if math.isfinite(value) else (None, "unknown")


# ---------------------------------------------------------------------- #
# Why nothing is charged from the grid
# ---------------------------------------------------------------------- #


@dataclass
class _Try:
    """A charge in an hour where the plan has none, against the same hour without it."""

    index: int
    limit: float  # the charge tried (kWh)
    grid: float  # kWh from the grid
    stored: float  # kWh it leaves in the battery
    out: float  # kWh the battery gives back of them
    missing: float  # what it lacks to pay, per kWh out of the battery
    pays: bool  # the plan would have been better with it: then something else than the price keeps it out
    charged: Path
    held: Path


def _closed(hour: OptimizerHour) -> bool:
    return hour.grid in (GRID_CLOSED, GRID_RELEASED)


def _stopped(hour: OptimizerHour) -> bool:
    """The plan may not charge in it."""
    return _closed(hour) or "grid_charging" in hour.forbidden


def _full_all_day(indices: list[int], start_level: float, levels: list[float], cfg: OptimizerConfig) -> bool:
    """No hour of the day starts with room for a charge the plan would run."""
    room = MIN_GRID_CHARGE_KWH * 100.0 / cfg.battery_size
    return all((levels[index - 1] if index else start_level) > cfg.level_max - room for index in indices)


def _covered(path: Path, first: int) -> dict | None:
    """The plan buys nothing from hour `first` on, for the house or the battery: until when, and whether the sun has a part in it."""
    if sum(flow["grid"] for flow in path.flows[first:]) > NOISE_KWH:
        return None
    use = sum(hour.consumption for hour in path.hours[first:])
    bought = use - sum(flow["house"] for flow in path.flows[first:])
    if use <= NOISE_KWH or bought > NOISE_KWH:
        return None
    sun = sum(flow["solar_in"] for flow in path.flows[first:]) > NOISE_KWH
    return {"code": "covered_solar" if sun else "covered", "until": path.hours[-1].timestamp + datetime.timedelta(hours=1)}


def _try_order(hours: list[OptimizerHour], indices: list[int]) -> list[int]:
    """The hours of the day to try a charge in: the cheapest ones, every other one before the day's dearest hour (a charge after it
    comes too late for it)."""
    if not indices:
        return []
    cheapest = sorted(indices, key=lambda index: (hours[index].buy, index))
    dearest = max(indices, key=lambda index: (hours[index].buy, -index))
    before = [index for index in cheapest if index < dearest]
    order: list[int] = []
    for pair in zip([*before, *[None] * (len(cheapest) - len(before))], cheapest):
        order += [index for index in pair if index is not None and index not in order]
    return order


def _out_efficiency(cfg: OptimizerConfig, charged: Path, held: Path, stored: float) -> float | None:
    """The part of the charged kWh that comes out of the battery. With a measured curve: of the kWh the plan uses (None: it can't be
    told), and of those it keeps or spares another charge the efficiency the plan values them with."""
    if not cfg.discharge_efficiency_curve:
        return cfg.efficiency
    kept = (charged.levels[-1] - held.levels[-1]) * cfg.battery_size / 100.0
    moved = sum(abs(one["grid"] - two["grid"]) + abs(one["solar_in"] - two["solar_in"]) for one, two in zip(charged.flows, held.flows))
    if kept > MOST * stored or moved - stored > MOST * stored:
        return cfg.efficiency
    used = sum(one["delivered"] - two["delivered"] for one, two in zip(charged.flows, held.flows)) / max(stored - kept, 1e-6)
    rates = [efficiency for _, efficiency in cfg.discharge_efficiency_curve]
    return used if min(rates) - 0.01 <= used <= max(rates) + 0.01 else None


def _tries(run: PlanRun, plan: Path, indices: list[int]) -> list[_Try]:
    """A charge in the best hours. With a measured charging curve at every rate the plan could choose, and the one that lacks least."""
    cfg, hours = run.cfg, plan.hours
    to_kwh = cfg.battery_size / 100.0
    tolerance = 0.005 * cfg.price_scale
    tries: list[_Try] = []
    for index in _try_order(hours, indices):
        rates: list[_Try] = []
        held = None
        for fraction in FRACTIONS if cfg.charge_efficiency_curve else FRACTIONS[:1]:
            limit = cfg.max_charge * fraction
            charged = path_with(run.optimal, run.start_level, index, "grid_charging", limit)
            grid = charged.flows[index]["grid"]
            if grid < MIN_GRID_CHARGE_KWH:
                break  # no room in the battery, or the sun takes the charge power
            held = held or path_with(run.optimal, run.start_level, index, "grid_charging", 0.0)
            stored = (charged.levels[index] - held.levels[index]) * to_kwh
            if stored <= 1e-6:
                continue
            out = stored * (_out_efficiency(cfg, charged, held, stored) or cfg.efficiency)
            pays = charged.steered < plan.steered - tolerance
            rates.append(_Try(index, limit, grid, stored, out, (charged.steered - held.steered) / out, pays, charged, held))
        if rates:
            tries.append(min(rates, key=lambda item: (not item.pays, item.missing)))
        if len(tries) >= MAX_TRIES:
            break
    return tries


def _sale_above(hours: list[OptimizerHour], indices: list[int], cfg: OptimizerConfig, until: int | None = None) -> bool:
    """A later hour (before hour `until`) has a sell price that pays for a charge in one of these hours. When the plan has no such
    charge, something has kept the sale out, and the price is not the reason."""
    if "force_discharge" in cfg.unsupported:
        return False
    best_in = max([cfg.efficiency, *(efficiency for _, efficiency in cfg.charge_efficiency_curve)])
    best_out = max([cfg.efficiency, *(efficiency for _, efficiency in cfg.discharge_efficiency_curve)])
    need = math.inf
    for index, hour in enumerate(hours[:until]):
        if hour.sell > need:
            return True
        if index in indices:
            need = min(need, hour.buy / (best_in * best_out) + cfg.wear + cfg.min_profit_per_kwh)
    return False


def _sale_reason(run: PlanRun, plan: Path, indices: list[int], enabled) -> dict:
    """What keeps a charge for a later sale out. Exact: the plan is made once more without the one limit (the min. total profit of a
    sale, or the rule buy to sell that is off), and only when it then charges in one of these hours to sell it is the limit the reason."""
    offset = number = 0
    while indices[0] >= offset + len(run.optimal.reruns[number].hours):
        offset += len(run.optimal.reruns[number].hours)
        number += 1
    rerun = run.optimal.reruns[number]
    bought_to_sell = enabled("grid_charge_to_sell")
    if bought_to_sell and rerun.cfg.min_total_profit <= 0.0:
        return {"code": "unknown"}
    if number not in run.sales:
        level = plan.levels[offset - 1] if offset else run.start_level
        cfg = replace(rerun.cfg, min_total_profit=0.0) if bought_to_sell else rerun.cfg
        hours = [replace(hour, forbidden=hour.forbidden if bought_to_sell else hour.forbidden - {"force_discharge"}) for hour in rerun.hours]
        result = optimize(hours, level, cfg, rerun.end_value)
        explanations = explain(hours, result, cfg, level)
        others = [
            item["rule"] for item in explanations
            if item and item["rule"] not in (*_NO_SWITCH, "grid_charge_to_sell") and not any(enabled(switch) for switch in RULE_SWITCHES[item["rule"]])
        ]
        # (None: it also needs another rule that is off, so more than the one limit is in the way)
        run.sales[number] = None if others else (result, explanations)
    if run.sales[number] is None:
        return {"code": "unknown"}
    result, explanations = run.sales[number]
    for index in indices:
        explanation = explanations[index - offset]
        if result.grid_kwh[index - offset] >= MIN_GRID_CHARGE_KWH and explanation and explanation["rule"] == "grid_charge_to_sell":
            sale = rerun.hours[explanation["target"]]
            return {"code": "sale_profit" if bought_to_sell else "sale_off", "when": sale.timestamp, "sell": sale.sell}
    return {"code": "unknown"}


def optimal_no_charge_reason(run: PlanRun, indices: list[int], enabled) -> dict:
    """{"code": why the optimal plan charges nothing from the grid in these hours (of one day), and its figures}.

    The best hour for a charge is found by trying one: what the plan would cost with it and without it says what the kWh lacks to pay
    with the losses, the wear and the min. profits, and where the kWh goes says why (the sun or a cheaper charge takes its place, the
    house needs no more, or its use is not worth enough). Whatever does not fit is "unknown"."""
    cfg = run.cfg
    plan = plan_path(run.optimal, run.start_level)
    hours = plan.hours  # those the plan was made of, with what it was kept from
    if _full_all_day(indices, run.start_level, plan.levels, cfg):
        return {"code": "full"}

    def broken(item: _Try) -> set:
        found: list = []
        path_with(run.optimal, run.start_level, item.index, "grid_charging", item.limit, enabled, found)
        path_with(run.optimal, run.start_level, item.index, "grid_charging", 0.0, enabled, found)
        return set(found)

    stopped = _tries(run, plan, [index for index in indices if _stopped(hours[index])])
    paying = [item for item in stopped if item.pays]
    if paying:
        item = min(paying, key=lambda item: item.missing)
        if _closed(hours[item.index]):
            return {"code": "unknown" if broken(item) else "closed"}
        # the charge was taken out of the plan because its rule is off: each of the three rules that charge for the house allows it
        return {"code": "unknown" if broken(item) - {(item.index, "grid_charging")} else "rule_off"}
    # without an hour that is open: why it would not have helped to open one
    tries = _tries(run, plan, [index for index in indices if not _stopped(hours[index])]) or stopped
    if not tries:
        return {"code": "unknown"}
    best = min(tries, key=lambda item: (item.missing, item.index))
    hour = hours[best.index]
    if best.pays or best.missing <= 0.0005 * cfg.price_scale:
        return {"code": "unknown"}  # as good as the plan, or better: then the price is not what keeps it out
    if broken(best) - {(best.index, "grid_charging")}:
        return _sale_reason(run, plan, indices, enabled)  # its figures are those of a sale (or a hold) the plan may not make
    later = range(best.index + 1, len(hours))
    sun = {j: best.held.flows[j]["solar_in"] - best.charged.flows[j]["solar_in"] for j in range(best.index, len(hours))}
    if sum(sun.values()) > MOST * best.grid:
        if _sale_above(hours, indices, cfg, next(j for j in sun if sun[j] > NOISE_KWH)):
            return _sale_reason(run, plan, indices, enabled)
        return {"code": "sun"}
    instead = {j: best.held.flows[j]["grid"] - best.charged.flows[j]["grid"] for j in later}
    if sum(instead.values()) > MOST * best.grid:
        # the charge it takes the place of has to be one the plan itself makes
        planned = [j for j in later if instead[j] > NOISE_KWH and plan.flows[j]["grid"] >= MIN_GRID_CHARGE_KWH and j not in indices]
        if not planned:
            return {"code": "unknown"}
        other = max(planned, key=lambda j: (instead[j], -j))
        if _sale_above(hours, indices, cfg, other):
            return _sale_reason(run, plan, indices, enabled)
        if hours[other].priced and hours[other].buy < hour.buy:
            return {"code": "later", "time": hour.timestamp, "buy": hour.buy, "when": hours[other].timestamp, "later": hours[other].buy}
    if _sale_above(hours, indices, cfg):
        return _sale_reason(run, plan, indices, enabled)
    if (best.charged.levels[-1] - best.held.levels[-1]) * cfg.battery_size / 100.0 > MOST * best.stored:
        covered = _covered(plan, indices[0])
        if covered is not None:
            return covered
    if _out_efficiency(cfg, best.charged, best.held, best.stored) is None:
        return {"code": "unknown"}
    need = hour.buy * best.grid / best.out + cfg.wear + cfg.min_profit_per_kwh
    return {"code": "price", "time": hour.timestamp, "buy": hour.buy, "need": need, "worth": need - best.missing, "missing": best.missing}


def rules_no_charge_reason(run: PlanRun, indices: list[int], lowest_buy: dict, highest_sell: dict, for_house: bool = True) -> dict:
    """The same for the rules' plan. Only what is sure: no room, nothing to buy for, a price where not even the dearest later use or sale
    leaves the min. profit per kWh (the check of every charge rule, FutureSupport.charge_kwh_profit()), or a closed hour whose charge
    would have spared a dear purchase the plan makes.

    lowest_buy, highest_sell: the cheapest price period of each hour, and the dearest sell period of the hours with a sell price.
    for_house: a rule that charges for the house is on."""
    cfg, hours = run.cfg, run.hours
    path = Path()
    path.append(hours, run.start_level, cfg, run.rule_actions, run.rule_limits)
    open_hours = [index for index in indices if not _closed(hours[index])]
    enough = 0.0005 * cfg.price_scale
    if _full_all_day(open_hours or indices, run.start_level, path.levels, cfg):
        return {"code": "full"}
    checks, a_sale_pays = [], False
    for index in indices:
        timestamp = hours[index].timestamp
        buy = lowest_buy.get(timestamp, hours[index].buy)
        need = buy / cfg.efficiency**2 + cfg.wear + cfg.min_profit_per_kwh
        uses = [hour.buy for hour in hours[index + 1:] if hour.consumption > 0.0 and hour.priced]
        sales = [highest_sell[hour.timestamp] for hour in hours[index + 1:] if hour.timestamp in highest_sell]
        a_sale_pays = a_sale_pays or need - max(sales, default=-math.inf) <= enough
        if uses or sales:
            worth = max(uses + sales)
            checks.append((index, {"code": "price", "time": timestamp, "buy": buy, "need": need, "worth": worth, "missing": need - worth}))
    paying = [(index, figures) for index, figures in checks if figures["missing"] <= enough]
    if for_house and paying and not any(index in open_hours for index, _ in paying):
        if any(_spares_purchase(run, path, index, figures["need"]) for index, figures in paying):
            return {"code": "closed"}
    if a_sale_pays:
        return {"code": "unknown"}  # a rule, a limit or the plan keeps that sale out: which one is not known here
    covered = _covered(path, indices[0])
    if covered is not None:
        return covered
    if paying:
        return {"code": "unknown"}
    usable = [figures for index, figures in checks if index in open_hours or not open_hours]
    return min(usable, key=lambda figures: figures["missing"]) if usable else {"code": "unknown"}


def _spares_purchase(run: PlanRun, path: Path, index: int, need: float) -> bool:
    """A charge in hour `index` of the rules' plan would have been kept until an hour where the battery runs empty and the house buys at
    more than it needs to be worth: nothing in between takes the room or uses the energy, and the rules may charge in it for that day."""
    cfg, hours = run.cfg, run.hours
    full = cfg.level_max - MIN_GRID_CHARGE_KWH * 100.0 / cfg.battery_size
    if (path.levels[index - 1] if index else run.start_level) > full:
        return False
    for j in range(index + 1, len(hours)):
        hour, flow = hours[j], path.flows[j]
        if hour.consumption - flow["house"] > NOISE_KWH:
            midnight = hour.timestamp.replace(hour=0, minute=0, second=0, microsecond=0)
            if hours[index].timestamp < midnight - datetime.timedelta(hours=6):
                return False  # the rules do not charge that early for the day of the purchase (charging_window)
            empty = path.levels[j] <= cfg.level_min + cfg.step and flow["delivered"] + NOISE_KWH < cfg.max_discharge * hour.fraction
            return path.actions[j] == "discharge_allowed" and empty and hour.priced and hour.buy > need
        if path.levels[j] > full or flow["grid"] > NOISE_KWH:
            return False
    return False


class PlanValue:
    """The engine part: the texts of the plan overview, and the attribute stored_kwh_value."""

    def value_not_known(self, reason: str) -> None:
        """No plan is made now (the calculation failed, or there are no prices): the value of the last one is not that of a kWh now, on
        the sensor and in the overview. Nothing without a plan before it."""
        self.appliance_stopped = "no_prices" if reason == "no_prices" else "calculation_failed"  # engine/appliance_advice.py
        if self.stored_value is not None:
            self.stored_value = {"value": None, "cost": None, "reason": reason, "kwh": None}
            self._publish_stored_value()

    def value_known_again(self) -> None:
        """The plan is kept because nothing it is made of has changed: its value holds again."""
        self.appliance_stopped = None
        if self.stored_value is not self.stored_value_of_plan:
            self.stored_value = self.stored_value_of_plan
            self._publish_stored_value()

    def _publish_stored_value(self) -> None:
        self.set_attr("powerwall_action", "stored_kwh_value", self.stored_value)
        lines = self.overview_text.split("\n")
        for index, line in enumerate(lines):
            if line.startswith(STORED_VALUE_ROW):
                lines[index:index + 1] = self._stored_value_row()
                self.overview_text = "\n".join(lines)
                self.last_overview = without_marker(self.overview_text)
                self.set_attr("overview", "overview", self.overview_text)
                return

    def explain_plan(self, ctx, days) -> None:
        """After the plan is made: the reason of every day without grid charging, and the value of a stored kWh. Each in its own try: a
        failure is no reason and an unknown value, never another plan."""
        run, self.plan_run = self.plan_run, None
        controls = bool((self.optimizer_shadow or {}).get("controls"))
        level_known = self.get_battery_level_or_none() is not None
        self.appliance_stopped = None
        try:
            self.appliance_plan_made(ctx, run, controls, level_known)  # before the tables are let go
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The plan could not be kept for the advice on an appliance")
        try:
            self.stored_value = self._stored_value(ctx, run, controls, level_known)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The value of a kWh in the battery could not be calculated")
            self.stored_value = {"value": None, "cost": None, "reason": "unknown", "kwh": None}
        for day in days:
            data = ctx.charging_plan[day]
            data.pop("charging_sessions_empty", None)
            if data["charging_sessions"]:
                continue
            try:
                data["charging_sessions_empty"] = self._no_charge_text(ctx, run, controls, level_known, day)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("The reason for no grid charging could not be written")

    def _stored_value(self, ctx, run: PlanRun | None, controls: bool, level_known: bool) -> dict:
        unit = ctx.battery_expenses.get("unit")
        decimals = price_decimals(self.config) + 1
        # what the same kWh has cost: with the charging loss, without the discharging loss and the wear the value has taken off
        cost = round(unit / ctx.efficiency, decimals) if isinstance(unit, (int, float)) and math.isfinite(unit) else None
        if run is None:
            value, reason = None, "no_prices" if not ctx.grid_prices else "unknown"
        elif not level_known:
            value, reason = None, "no_level"  # the plan counts on a full battery then, and the value would be that one's
        elif not controls:
            value, reason = None, "rules"
        else:
            no_sell_price = {hour.timestamp for hour in run.hours if not self.has_sell_price(ctx, hour.timestamp)}
            value, reason = stored_kwh_value(run, self.enabled, no_sell_price)
        return {"value": None if value is None else round(value, decimals), "cost": cost, "reason": reason, "kwh": None if run is None else round(value_step(run.cfg), 2)}

    def _no_charge_text(self, ctx, run: PlanRun | None, controls: bool, level_known: bool, day: int) -> str:
        reason = self._no_charge_reason(ctx, run, controls, level_known, day)
        if reason is None:
            return ""
        decimals = price_decimals(self.config)
        amounts = {key: reason[key] for key in ("buy", "later", "need", "worth", "missing", "sell") if key in reason}
        texts = {key: f"{value:.{decimals}f}" for key, value in amounts.items()}
        if texts.get("need") is not None and (texts["need"] == texts["worth"] or float(texts["missing"]) == 0.0) or (
            "later" in texts and texts["later"] == texts["buy"]
        ):
            # two equal figures would read "has to be worth 0.50, but is worth 0.50": show more decimals
            texts = {key: f"{value:.{decimals + 2}f}" for key, value in amounts.items()}
        for key in ("time", "when", "until"):
            if key in reason:
                moment = reason[key]
                same_day = key == "time" and days_between(ctx.current_hour, moment) == day
                texts[key] = moment.strftime("%H:%M" if same_day else "%d/%m %H:%M")
        if reason["code"] in SETTING_TEXTS:
            texts["setting"] = self.t(SETTING_TEXTS[reason["code"]])
        text = ctx.r("no_charge.lead_today" if day == 0 else "no_charge.lead_day", reason=ctx.r(f"no_charge.{reason['code']}", valuta=ctx.valuta_kwh, **texts))
        if reason.get("unpriced"):
            text += f" {ctx.r('no_charge.unpriced', count=reason['unpriced'])}"
        return text

    def _no_charge_reason(self, ctx, run: PlanRun | None, controls: bool, level_known: bool, day: int) -> dict | None:
        """{"code", figures}, None when there is nothing to say about the day."""
        if not self.is_powerwall_configured():
            return None
        if self.supported_action("grid_charging") != "grid_charging":
            return {"code": "unsupported"}
        if not any(self.enabled(switch) for switch in GRID_CHARGE_SWITCHES):
            return {"code": "switch_off"}
        planned = {ctx.charging_plan[day]["start_of_day"].replace(hour=hour) for hour in ctx.charging_plan[day]["battery_level_flow"]}
        # (the plan has 24 hours every day: the one that is missing on the day of the change to summer time has no price to miss)
        planned = {timestamp for timestamp in planned if _exists(timestamp, self._snap.tz)}
        priced = planned & {reset_time_to_hour(timestamp) for timestamp in ctx.grid_prices}
        if not priced:
            return {"code": "no_prices"} if day <= 1 else None  # the days after tomorrow often have none
        if not level_known:
            return {"code": "no_level"}
        if run is None or run.cfg.battery_size <= 0.0:
            return {"code": "unknown"}
        indices = [index for index, hour in enumerate(run.hours) if hour.timestamp in priced]
        if not indices:
            return {"code": "unknown"}
        if controls:
            reason = optimal_no_charge_reason(run, indices, self.enabled)
        else:
            for_house = any(self.enabled(switch) for switch in RULE_SWITCHES["cheapest_hour_fill_planner"])
            reason = rules_no_charge_reason(run, indices, *self._rule_prices(ctx, run), for_house)
        return {**reason, "unpriced": len(planned) - len(priced)}

    def _rule_prices(self, ctx, run: PlanRun) -> tuple[dict, dict]:
        """(the cheapest buy period, the dearest sell period) of each hour. Also the sales a rule or an excluded hour stops: a
        charge that would have paid with one is no matter of the price."""
        lowest: dict = {}
        for timestamp, price in ctx.grid_prices.items():
            hour = reset_time_to_hour(timestamp)
            lowest[hour] = min(lowest.get(hour, price), price)
        highest: dict = {}
        if self.supported_action("force_discharge") == "force_discharge":
            for hour in run.hours:
                prices, _, _ = self.sell_prices_for_window(ctx, hour.timestamp, hour.timestamp + datetime.timedelta(hours=1))
                if prices:
                    highest[hour.timestamp] = max(prices.values())
        return lowest, highest
