"""What a plan costs, and the rule each of its actions corresponds to."""
from __future__ import annotations

import math
from collections.abc import Container

from ...const import PRICE_TIE_MARGIN
from ...utils.month_bill import SALE_NOISE_KWH
from ..storm import STORM_RULE
from .models import GRID_FORCED, HOLD, NEGATIVE_PRICE_MARGIN, OptimizerConfig, OptimizerHour, OptimizerResult
from .step import step_hour
from .level_target import (
    LEVEL_TARGET_MARGIN, LEVEL_TARGET_RULE, _beyond_target, _step_in_plan, _target_aims, has_level_target, target_shortfall,
)

FULL_CHARGE_RULE = "full_charge_planner"
# the charge (or, in a full battery, the hold) of an hour the user has chosen to charge in (engine/grid_hours.py): never forbidden
CHOSEN_HOUR_RULE = "chosen_hour"


def simulate(
    hours: list[OptimizerHour],
    start_level: float,
    cfg: OptimizerConfig,
    actions: list[str],
    end_value_per_kwh: float,
    limits: list[float | None] | None = None,
) -> OptimizerResult:
    """Cost of a given action per hour (e.g. the rule based plan) with the same model.

    limits: planned kWh per grid charging / force discharge hour (None = the full rate).
    """
    result = OptimizerResult(actions=list(actions))
    level = start_level
    for index_, (hour, action) in enumerate(zip(hours, actions)):
        limit = limits[index_] if limits else None
        level, cost, _, grid_kwh = _step_in_plan(hour, level, action, cfg, limit)
        result.grid_kwh.append(round(grid_kwh, 2))
        result.levels.append(round(level, 1))
        result.costs.append(round(cost, 3))
    result.end_value = (level - cfg.level_min) * cfg.battery_size / 100.0 * end_value_per_kwh
    result.total = sum(result.costs) - result.end_value
    return result


def requirement_cost(
    hours: list[OptimizerHour],
    start_level: float,
    cfg: OptimizerConfig,
    actions: list[str],
    limits: list[float | None] | None = None,
) -> float:
    """What the profit requirements add to a plan in the optimisation's own figure (not money).

    optimize() adds min_profit_per_kwh for every kWh out of the battery and min_total_profit for every hour
    with a sale to the grid to the cost of an action, so that it only chooses actions that earn that much.
    The reported totals are real money without it. The same formula for any plan makes them comparable.
    """
    level, total = start_level, 0.0
    for index, (hour, action) in enumerate(zip(hours, actions)):
        details: dict = {}
        level, _, _, _ = step_hour(hour, level, action, cfg, limits[index] if limits else None, details)
        total += details["delivered"] * cfg.min_profit_per_kwh
        if details["sold"] > 0.01:
            total += cfg.min_total_profit
    return round(total, 2)


def sale_use_prices(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> dict[int, float]:
    """What a kWh sold in each sale hour would be worth used in the house instead (currency per kWh), by hour index.

    For the plan's sale rows: worth used instead and the gain compared with using the energy. A sold kWh could instead
    cover the house in a later hour where the plan buys from the grid, until the battery is refilled (a grid charge, or
    the sun fills it with the kept energy in it): the discharge period of the rule most_profit. The sales are paired from
    the lowest sell price up, each with the most expensive house kWh left in its window, so two sales never count the same
    hour and the cheapest sale meets the best use. Not the plan simulated again without the sale: the kept energy would
    then go to the next hours in time, often cheap ones before an expensive evening, and the sale would look better than
    it is. kWh are AC side on both sides (to the grid or to the house); the wear is the same either way and
    min_profit_per_kwh is a steering figure, so neither is counted. A sale whose kWh don't all find a house hour in its
    window gets no price (left out): what is left has no use there, and it is not valued at 0 or at the end value.
    A sun hour ends the window when the energy still kept there fills the battery: the kWh sold minus all the house can
    use before it, at the level per kWh the sale hour lost. The kept energy of another sale is not added there and the
    discharge taper doesn't cap the use: both can make the use worth a bit more, never the sale look better.
    """
    to_kwh = cfg.battery_size / 100.0
    if to_kwh <= 0.0:
        return {}
    # (level % at the end, kWh sold, house kWh the battery could still cover, grid charge, solar charge, % per kWh delivered)
    flows = []
    level = start_level
    for hour, action, limit in zip(hours, actions, limits):
        details: dict = {}
        previous = level
        level, _, _, _ = step_hour(hour, level, action, cfg, limit, details)
        usable = 0.0
        if action != "grid_charging":  # the battery never charges and discharges in the same hour
            usable = max(min(hour.consumption - details["house"], cfg.max_discharge * hour.fraction - details["delivered"]), 0.0)
        # a sale hour charges nothing: the level it lost per kWh delivered (not the standby use) is the model's own
        # efficiency at that power
        lost = previous - level - details.get("standby_battery", 0.0) / (cfg.battery_size / 100.0)
        per_kwh = lost / details["delivered"] if details["delivered"] > 0.0 else 0.0
        flows.append((level, details["sold"], usable, details["grid"] > 0.01, details["solar_in"] > 0.0, per_kwh))
    usable = [flow[2] for flow in flows]
    prices = {}
    sales = [index for index, (action, flow) in enumerate(zip(actions, flows)) if action == "force_discharge" and flow[1] > 0.01]
    for index in sorted(sales, key=lambda i: (hours[i].sell, i)):
        sold, per_kwh = flows[index][1], flows[index][5]
        window, use_before = [], 0.0
        for later in range(index + 1, len(hours)):
            later_level, _, _, grid, solar, _ = flows[later]
            # the kWh still kept here: at most what the hours before could not use (the least kept, the longest window)
            if grid or (solar and later_level + max(sold - use_before, 0.0) * per_kwh >= cfg.level_max - 1e-6):
                break  # refilled: a kWh kept until here only makes the charge smaller or pushes the sun out
            window.append(later)
            use_before += usable[later]
        left, worth, taken = sold, 0.0, []
        for later in sorted(window, key=lambda j: (-hours[j].buy, j)):
            take = min(left, usable[later])
            if take > 0.0:
                taken.append((later, take))
                worth += take * hours[later].buy
                left -= take
            if left <= 1e-9:
                break
        if left > 0.01:
            continue
        for later, take in taken:
            usable[later] -= take
        prices[index] = worth / (sold - max(left, 0.0))
    return prices


# The rule an optimised action corresponds to -> the switches that allow it. An action whose
# rule is switched off is forbidden in that hour and the period is optimised again.
_USE = ("cheapest_hour_fill_planner", "most_expensive_planner", "needed_before_max_level_planner")
_SELL = ("most_profit", "sell_excess_kwh_available", "force_powerwall_max_hours_old_discharge")
RULE_SWITCHES = {
    "cheapest_hour_fill_planner": _USE,
    "most_expensive_planner": _USE,
    "needed_before_max_level_planner": _USE,
    "negative_price_planner": ("negative_price_planner", *_USE),
    "grid_charge_to_sell": ("grid_charge_to_sell",),
    "most_profit": _SELL,
    "discharge_before_solar": ("discharge_before_solar", *_SELL),
    # held back for a later, more expensive hour / held back without one (using it now doesn't pay):
    # each switch on its own, so switching one off always changes what the optimisation may do
    "prioritize_discharge_hours_by_energy_cost": ("prioritize_discharge_hours_by_energy_cost",),
    "only_discharge_on_profit": ("only_discharge_on_profit",),
    "optimize_solar_charging": ("optimize_solar_charging",),
    # a sale while old energy leaves the battery first (only planned with max_age_hours, i.e. with this switch on)
    "force_powerwall_max_hours_old_discharge": ("force_powerwall_max_hours_old_discharge",),
}

# the switches of the rules that charge from the grid: with all of them off a battery level target is all that may
GRID_CHARGE_SWITCHES = tuple(dict.fromkeys((*RULE_SWITCHES["negative_price_planner"], *RULE_SWITCHES["grid_charge_to_sell"])))


def _full_charge_charges(result: OptimizerResult, cfg: OptimizerConfig, start_level: float | None = None) -> set[int]:
    """The grid charges that bring the plan to full for the full charge requirement (result.full_reached).

    Only the grid charges of the run of hours whose level rises into the first full hour (grid or sun): an earlier charge
    that is used before that (e.g. a cheap night charge for an expensive morning) is its own rule's, so a switch can forbid
    it. start_level: the level before the first hour (None: the first hour counts as rising)."""
    reached = result.full_reached
    if reached is None:
        return set()
    levels = result.levels

    def rises(j: int) -> bool:
        before = levels[j - 1] if j else start_level
        return before is None or levels[j] > before + 1e-6

    first = reached
    while first > 0 and rises(first - 1):
        first -= 1
    return {j for j in range(first, reached + 1) if result.actions[j] == "grid_charging" and result.grid_kwh[j] > 0.01}


def _level_target_hours(
    hours: list[OptimizerHour], result: OptimizerResult, cfg: OptimizerConfig, start_level: float | None, limits: list[float | None], hold: str
) -> set[int]:
    """The charges and holds of the plan that its battery level target needs.

    The charges: the dearest ones are left out one after another as long as the level is still there in time, so what stays is
    the cheapest set the target needs. Only those: a charge beyond it is its own rule's, so a switch can forbid it (looked at one
    by one, no charge of a plan that charges more than the target would be needed, and with the rules off all were forbidden).
    A hold: with the battery used in that hour the plan would be further under the target."""
    targets = [index for index, hour in enumerate(hours) if hour.target is not None or hour.target_end is not None]
    if not targets or start_level is None:
        return set()
    last = targets[-1]

    def shortfall(actions: list[str]) -> float:
        level, total = start_level, 0.0
        for index in range(last + 1):
            end_level = step_hour(hours[index], level, actions[index], cfg, limits[index])[0]
            total += target_shortfall(hours[index], level, actions[index], cfg, limits[index], end_level)
            level = end_level
        return total

    margin = LEVEL_TARGET_MARGIN / 2
    base = shortfall(result.actions)
    needed = set()
    left = list(result.actions)
    # (an hour the user has chosen charges anyway: it is none of the target's, and the others only have to give what it does not)
    charges = [j for j in range(last + 1) if left[j] == "grid_charging" and result.grid_kwh[j] > 0.01 and hours[j].grid != GRID_FORCED]
    for index in sorted(charges, key=lambda j: (-hours[j].buy, j)):
        trial = list(left)
        trial[index] = hold
        if shortfall(trial) > base + margin:
            needed.add(index)
        else:
            left = trial
    if hold == HOLD:
        for index in range(last + 1):
            if result.actions[index] != HOLD or hours[index].consumption <= 0.0:
                continue
            trial = list(result.actions)
            trial[index] = "discharge_allowed"
            if shortfall(trial) > base + margin:
                needed.add(index)
    return needed


def _charges_beyond_target(
    hours: list[OptimizerHour], result: OptimizerResult, cfg: OptimizerConfig, start_level: float, limits: list[float | None], needed: set[int]
) -> set[int]:
    """The charges of _level_target_hours() that give more than the target needs."""
    aims, level, beyond = _target_aims(hours, cfg), start_level, set()
    for index, hour in enumerate(hours):
        if aims[index] is None:
            break
        # (the kWh of the plan are rounded to 0.01, so are those of the check)
        if index in needed and result.actions[index] == "grid_charging" and _beyond_target(aims[index], hour, level, limits[index] - 0.02, cfg):
            beyond.add(index)
        level = step_hour(hour, level, result.actions[index], cfg, limits[index])[0]
    return beyond


def explain(hours: list[OptimizerHour], result: OptimizerResult, cfg: OptimizerConfig, start_level: float | None = None) -> list[dict | None]:
    """Which rule each optimised action corresponds to, and the hour it is for (index into hours).

    {"rule": key of RULE_SWITCHES, "target": index or None, "forbid": (index, action) to forbid when
    the rule is switched off, "kind": detail}, None for plain self consumption. A charge or a hold that the plan
    needs to keep the level of a storm warning is {"rule": STORM_RULE, ...}: it belongs to no switch. start_level
    (the level before the first hour) is what tells that; without it nothing is labelled for a storm in hour 0.
    """
    count = len(hours)
    full = cfg.level_max - 0.5
    empty = cfg.level_min + 0.5
    actions, levels = result.actions, result.levels

    def charging(index: int) -> bool:
        return actions[index] == "grid_charging" and result.grid_kwh[index] > 0.01

    def selling(index: int) -> bool:
        return actions[index] == "force_discharge" and result.sold_kwh[index] > 0.01

    floored = [j for j, hour in enumerate(hours) if hour.floor is not None]
    limits = [
        grid if action == "grid_charging" else sold if action == "force_discharge" else None
        for action, grid, sold in zip(actions, result.grid_kwh, result.sold_kwh)
    ]
    hold = "discharge_allowed" if HOLD in cfg.unsupported else HOLD
    base_shortfall: dict[int, float] = {}  # per hour: how far the plan itself is under the storm level from there on

    def shortfall(plan_actions: list[str], first: int) -> float:
        """% the plan is under the storm level in the hours from `first` on (the levels before it are the result's)."""
        level = (levels[first - 1] if first else start_level)
        total = 0.0
        for j in range(first, floored[-1] + 1):
            level = step_hour(hours[j], level, plan_actions[j], cfg, limits[j])[0]
            if hours[j].floor is not None:
                total += max(hours[j].floor - level, 0.0)
        return total

    def storm_needs(index: int, instead: str) -> bool:
        """The plan is further under the storm level in a later hour when this hour does `instead` of what it does."""
        if not floored or index > floored[-1] or (index == 0 and start_level is None):
            return False
        changed = list(actions)
        changed[index] = instead
        if index not in base_shortfall:
            base_shortfall[index] = shortfall(actions, index)
        return shortfall(changed, index) > base_shortfall[index] + 1e-6

    full_charges = _full_charge_charges(result, cfg, start_level)
    target_hours = _level_target_hours(hours, result, cfg, start_level, limits, hold) if has_level_target(hours) else ()
    beyond = _charges_beyond_target(hours, result, cfg, start_level, limits, target_hours) if target_hours else ()
    explanations: list[dict | None] = []
    for i, hour in enumerate(hours):
        explanation = None
        if hour.grid == GRID_FORCED and actions[i] in ("grid_charging", HOLD):
            explanation = {"rule": CHOSEN_HOUR_RULE, "target": None}  # the user's choice: it belongs to no switch
        elif charging(i):
            # until the next charge block the charged kWh are sold, used before the sun fills the battery, or used
            block_end = next((j for j in range(i + 1, count) if not charging(j)), count)
            end = next((j for j in range(block_end, count) if charging(j)), count)
            # the charged kWh are gone once the battery is empty or the sun has filled it (as for a
            # sale's source below): later sales or uses are not this charge's
            gone = next((j for j in range(block_end, end) if levels[j] <= empty or (hours[j].solar > 0.0 and levels[j] >= full)), None)
            window = range(block_end, end if gone is None else gone + 1)
            sales = [j for j in window if selling(j)]
            uses = [j for j in window if actions[j] in ("discharge_allowed", "force_discharge") and hours[j].consumption > 0.0]
            solar_full = next((j for j in window if hours[j].solar > 0.0 and levels[j] >= full), None)
            # the plan would be under the level a storm warning wants without this charge
            if storm_needs(i, hold):
                explanation = {"rule": STORM_RULE, "target": next((j for j in floored if j >= i), None)}
            elif i in full_charges:
                # full charge: a grid charge on the way to the plan's first full hour (no switch, never forbidden), also in
                # a negative price hour or when it is sold later (the sale itself is explained, and forbidden, on its own)
                explanation = {"rule": FULL_CHARGE_RULE, "target": result.full_reached}
            elif i in target_hours and i not in beyond:
                # the battery level target: also a charge that is used or sold after the time of the target
                explanation = {"rule": LEVEL_TARGET_RULE, "target": next((j for j in range(i, count) if hours[j].target is not None), None)}
            elif sales:
                target = max(sales, key=lambda j: (hours[j].sell, -j))
                # buying to sell switched off: the sale goes, the charge may still be used for the house
                explanation = {"rule": "grid_charge_to_sell", "target": target, "forbid": (target, "force_discharge")}
            elif hour.buy / cfg.efficiency**2 + cfg.wear <= NEGATIVE_PRICE_MARGIN * cfg.price_scale:
                # as the rule: a kWh pays even if it is never used (price incl. the charging loss, plus wear, below -0.01)
                explanation = {"rule": "negative_price_planner", "target": None}
            elif solar_full is not None:
                before = [j for j in uses if j < solar_full]
                explanation = {"rule": "needed_before_max_level_planner", "target": max(before, key=lambda j: (hours[j].buy, -j)) if before else None}
            else:
                same_day = sorted(h.buy for h in hours if h.timestamp.date() == hour.timestamp.date())
                cheapest = hour.buy <= same_day[min(2, len(same_day) - 1)] + PRICE_TIE_MARGIN * cfg.price_scale
                explanation = {
                    "rule": "cheapest_hour_fill_planner" if cheapest else "most_expensive_planner",
                    "target": max(uses, key=lambda j: (hours[j].buy, -j)) if uses else None,
                }
            if i in beyond and explanation["rule"] not in (STORM_RULE, FULL_CHARGE_RULE):
                # the target needs a part of the charge, what is more belongs to its own rule: with that rule off the hour
                # charges what the target needs (optimize_with_rules())
                explanation = {
                    "rule": LEVEL_TARGET_RULE, "target": next((j for j in range(i, count) if hours[j].target is not None), None),
                    "beyond": explanation["rule"],
                }
        elif selling(i):
            source = None
            for j in range(i - 1, -1, -1):
                if charging(j):
                    source = j
                    break
                if levels[j] <= empty or (levels[j] >= full and hours[j].solar > 0.0):
                    break
            refill = recharge = None
            for j in range(i + 1, min(count, i + 24)):
                if charging(j):
                    recharge = j
                    break
                if levels[j] <= empty and hours[j].solar <= 0.0:
                    break
                if hours[j].solar > 0.0 and levels[j] >= full:
                    refill = j
                    break
            if source is not None:
                explanation = {"rule": "grid_charge_to_sell", "target": source, "kind": "bought"}
            elif recharge is not None:
                explanation = {"rule": "grid_charge_to_sell", "target": recharge, "kind": "recharged"}
            elif refill is not None:
                explanation = {"rule": "discharge_before_solar", "target": refill}
            elif i < len(result.old) and result.old[i] > 0.0:
                explanation = {"rule": "force_powerwall_max_hours_old_discharge", "target": None}
            else:
                explanation = {"rule": "most_profit", "target": None}
        elif actions[i] == "force_solar_only_charging" and hour.consumption > 0.0 and (levels[i - 1] if i else levels[i]) > empty:
            target = next(
                (j for j in range(i + 1, count) if actions[j] in ("discharge_allowed", "force_discharge") and hours[j].buy > hour.buy and hours[j].consumption > 0.0),
                None,
            )
            # no later, more expensive use: the energy is held because using it now doesn't pay
            rule = "prioritize_discharge_hours_by_energy_cost" if target is not None else "only_discharge_on_profit"
            explanation = {"rule": rule, "target": target}
            # held for the storm: the battery is at the level a storm warning wants in this or a later hour
            if storm_needs(i, "discharge_allowed"):
                explanation = {"rule": STORM_RULE, "target": next((j for j in floored if j >= i), None)}
            elif i in target_hours:
                explanation = {"rule": LEVEL_TARGET_RULE, "target": next((j for j in range(i, count) if hours[j].target is not None), None)}
        elif actions[i] == "blocked_solar_charge":
            target = next((j for j in range(i + 1, count) if hours[j].solar > 0.0 and actions[j] != "blocked_solar_charge"), None)
            explanation = {"rule": "optimize_solar_charging", "target": target}
        explanations.append(explanation)
    return explanations


def breakdown(
    hours: list[OptimizerHour],
    start_level: float,
    cfg: OptimizerConfig,
    actions: list[str],
    end_value_per_kwh: float,
    limits: list[float | None] | None = None,
    start_energy_as_cost: bool = False,
) -> dict:
    """The electricity bill of the period without and with the battery, item by item.

    Costs are positive, income negative; the items of each column add up to its bill. Without a
    battery the house buys all its consumption, all solar surplus is sold and the energy in the
    battery now stays (its value is deducted); with the battery the plan's flows are used and the
    energy left at the end is deducted. The profit is the difference of the bills. An hour without a price
    counts at the average price of the others, and kwh_without_price says how much of the bill is estimated.

    start_energy_as_cost (what-if): the energy in the battery at the start is not free. The without
    column gets no credit for it and the with column carries it as a cost ("start_value", valued like
    the energy left), so the bill with the battery is comparable between batteries and settings
    that start with different amounts of energy. The profit is the same either way.
    """
    keys = ("house_kwh", "house_cost", "battery_kwh", "battery_cost", "solar_kwh", "solar_income", "sold_kwh", "sold_income", "wear")
    without, with_battery = dict.fromkeys(keys, 0.0), dict.fromkeys(keys, 0.0)
    delivered_house = charged_solar = 0.0
    unpriced = 0.0  # kWh bought with the battery in hours without a price: they are counted at the average of the others
    level = start_level
    for index, (hour, action) in enumerate(zip(hours, actions)):
        details: dict = {}
        level, _, _, _ = _step_in_plan(hour, level, action, cfg, limits[index] if limits else None, details)
        without["house_kwh"] += hour.consumption
        without["house_cost"] += hour.consumption * hour.buy
        without["solar_kwh"] += hour.solar
        without["solar_income"] -= hour.solar * hour.sell
        with_battery["house_kwh"] += hour.consumption - details["house"]
        with_battery["house_cost"] += (hour.consumption - details["house"]) * hour.buy
        with_battery["battery_kwh"] += details["grid"]
        with_battery["battery_cost"] += details["grid"] * hour.buy
        with_battery["solar_kwh"] += hour.solar - details["solar_in"] - details.get("standby_sun", 0.0)
        with_battery["solar_income"] -= (hour.solar - details["solar_in"] - details.get("standby_sun", 0.0)) * hour.sell
        if cfg.standby_drain > 0.0:
            # the battery system's standby use bought from the grid (OptimizerConfig.standby_drain)
            with_battery["standby_kwh"] = with_battery.get("standby_kwh", 0.0) + details["standby_grid"]
            with_battery["standby_cost"] = with_battery.get("standby_cost", 0.0) + details["standby_grid"] * hour.buy
        with_battery["sold_kwh"] += details["sold"]
        with_battery["sold_income"] -= details["sold"] * hour.sell
        with_battery["wear"] += details["delivered"] * cfg.wear
        delivered_house += details["house"]
        charged_solar += details["solar_in"]
        if not hour.priced:
            unpriced += hour.consumption - details["house"] + details["grid"] + details.get("standby_grid", 0.0)
    to_kwh = cfg.battery_size / 100.0
    start_value = (start_level - cfg.level_min) * to_kwh * end_value_per_kwh
    without["energy_value"] = 0.0 if start_energy_as_cost else -start_value
    with_battery["energy_value"] = -(level - cfg.level_min) * to_kwh * end_value_per_kwh
    if start_energy_as_cost:
        without["start_value"] = 0.0
        with_battery["start_value"] = start_value
    for column in (without, with_battery):
        column["paid"] = column["house_cost"] + column["battery_cost"] + column.get("standby_cost", 0.0)
        column["earned"] = column["solar_income"] + column["sold_income"]
        column["bill"] = (
            column["paid"] + column["earned"] + column["wear"] + column["energy_value"] + column.get("start_value", 0.0)
        )
    profit = without["bill"] - with_battery["bill"]
    cycled = delivered_house + with_battery["sold_kwh"]

    def rounded(column: dict) -> dict:
        return {key: round(value, 2) for key, value in column.items()}

    return {
        "without": rounded(without),
        "with": rounded(with_battery),
        "profit": round(profit, 2),
        "profit_per_kwh": round(profit / cycled, 2) if cycled > 0.0 else 0.0,
        "delivered_house_kwh": round(delivered_house, 2),
        "charged_grid_kwh": round(with_battery["battery_kwh"], 2),
        "charged_solar_kwh": round(charged_solar, 2),
        "end_level": round(level, 2),
        "start": hours[0].timestamp if hours else None,
        "end": hours[-1].timestamp if hours else None,
        **({"kwh_without_price": round(unpriced, 2)} if unpriced >= 0.005 else {}),  # the bills are then an estimate
    }


def grid_costs(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None] | None = None,
    no_sell_price: Container = (),
) -> dict:
    """{hour timestamp: what the plan pays the grid in the hour less what it sells for}: the paid and earned of breakdown() hour by
    hour, without wear and without the value of the energy left. The hour going on counts as a whole hour at the pace of the part that
    is left; None when less than a quarter of it is left, for an hour without a price, and for one that sells in no_sell_price (the
    timestamps without a sell price: a sale there is not worth 0)."""
    level, costs = start_level, {}
    for index, (hour, action) in enumerate(zip(hours, actions)):
        details: dict = {}
        level, _, _, _ = _step_in_plan(hour, level, action, cfg, limits[index] if limits else None, details)
        bought = hour.consumption - details["house"] + details["grid"] + (details.get("standby_grid", 0.0) if cfg.standby_drain > 0.0 else 0.0)
        sold = hour.solar - details["solar_in"] - details.get("standby_sun", 0.0) + details["sold"]
        known = hour.priced and hour.fraction >= 0.25 and not (hour.timestamp in no_sell_price and sold / hour.fraction > SALE_NOISE_KWH)
        costs[hour.timestamp] = (bought * hour.buy - sold * hour.sell) / hour.fraction if known else None
    return costs


def without_solar_and_battery(hours: list[OptimizerHour], gross_kwh: dict) -> dict | None:
    """The bill of the period with neither solar panels nor battery: all of the house's forecast use is bought at the buy price
    of its hour. gross_kwh: hour timestamp -> the use of the hour before the sun (what the storm warning reads; the part of the
    current hour that is left), the same figures as OptimizerHour.consumption has in an hour without a solar surplus.

    It stays beside breakdown() (never a key of its "without" column: the what-if sums those). An hour with no figure (or one
    that is no number) is never 0: it is estimated at the average use of the hours that have one, and "estimated" counts those
    hours (the overview shows the figures with a ≈). With fewer than half of the hours known it is None: a guess would be most of it.
    Against the column "without battery" it shows what the sun alone saves: the use in the hours with a surplus is then bought
    instead of free, and the surplus is not sold. The plan counts only the solar surplus (see solar_surplus_in_hour()), so an hour
    where the sun covers a part of the house counts as an hour without sun: the saving of the sun is a minimum.
    """

    def known(use) -> bool:
        return not isinstance(use, bool) and isinstance(use, (int, float)) and math.isfinite(use) and use >= 0.0

    uses = [gross_kwh.get(hour.timestamp) for hour in hours]
    figures = [use for use in uses if known(use)]
    if not figures or len(figures) * 2 < len(uses):
        return None
    average = sum(figures) / len(figures)
    kwh = cost = 0.0
    for hour, use in zip(hours, uses):
        use = use if known(use) else average
        kwh += use
        cost += use * hour.buy
    return {
        "house_kwh": round(kwh, 2), "house_cost": round(cost, 2), "paid": round(cost, 2), "bill": round(cost, 2),
        "estimated": len(uses) - len(figures),
    }
