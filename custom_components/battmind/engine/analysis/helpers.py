"""Constants and pure functions of the analysis."""
from __future__ import annotations

import datetime
import math
from statistics import median
from typing import Callable

from ...utils.helpers import reset_time_to_hour


ANALYSIS_DAYS = 400  # days kept in the database


# raised when the backfill reads more: the days from the statistics are read again (2: prices with state_class total,
# 3: the energy of the days recorded before FLOWS_VERSION is read again from the statistics)
ANALYSIS_BACKFILL_VERSION = 3


# analysis_db[BILL_BACKFILL_KEY]: the grid bills of the days without one have been made from the hourly statistics (month_bill.py). Its own
# marker, so the days above are not read again
BILL_BACKFILL_KEY = "bill_backfilled"
BILL_BACKFILL_VERSION = 1
# analysis_db[BILL_DAYS_KEY]: {date: the grid bill} of a day that has no entry in "days" (after a restored backup). Not in "days": a day
# with only a bill would count as one with an energy of 0 there
BILL_DAYS_KEY = "bill_days"


# the energy of a recorded day (charged, discharged ...) is measured with the states held until the next change;
# days without this marker were measured with lines between the rows, which counted a battery that blinks on a
# full battery as hours of charging: the backfill corrects them from the long-term statistics (the hourly means)
FLOWS_VERSION = 2


# a recorded day stays as it is (with its score) when the energy from the statistics differs less than this (kWh) in
# charged and discharged: its hours are no longer there, and the score needs the sell prices, which the statistics
# don't have
FLOWS_SCORE_TOLERANCE_KWH = 0.25


ANALYSIS_MONTHS = 13  # months published


ANALYSIS_LIST_DAYS = 31  # days published for the daily charts
FORECAST_WEEKDAY_DAYS = 56  # days the consumption forecast's error per weekday is shown for (8 of each weekday)


ANALYSIS_TABLE_DAYS = 14  # days published for the daily tables
ANALYSIS_SCORE_DAYS = 30  # days published for the hindsight score table and calendar (the 30 day figure counts these days)


EXPENSIVE_HOURS = 4  # the most expensive hours of a day that are checked for an empty battery


EMPTY_MARGIN = 2.0  # % above the minimum battery level that counts as empty


SCORE_STEP_KWH = 0.05  # the battery level step of the hindsight optimisation (kWh); big moves are whole steps, small ones are exact
# with intervals shorter than an hour: the share of the day's prices, cheapest first, whose average says what the part of a
# level step is worth to the second plan kept per step. 0.7 kept 15 and 5 minute days about as close to a much finer level
# step as days of whole hours are
SCORE_CARRY_PRICE_SHARE = 0.7


SCORE_STEPS_MIN = 60  # battery levels in the hindsight optimisation at least (a small battery)


SCORE_STEPS_MAX = 200  # and at most (a big battery): the run time grows with the square of it


SCORE_VERSION = 4  # raised when the hindsight model changes: older scores are published marked "old", outside the 30 day figure (2: efficiency per power, profit requirements; 3: level neutral baseline, exact small moves, ignored consumers left out, standby, real hourly mean prices; 4: per price interval where the prices differ within an hour, no sale under the reserve for the house, a resting battery's standby flows left out)


SCORE_MIN_POSSIBLE = 0.05  # currency: a day with less possible saving than this (or than its stored "noise") has no score of its own


SCORE_TARGET_MARGIN = 0.05  # share of the usable battery the energy the day's plan nets may lie outside the battery's range before the day is not scored


SCORE_MAX_DRIFT = 0.3  # share of the usable battery the day's energy balance may be off by (a level jump, a missed hour) before the day is not scored


SCORE_STANDBY_KW = 0.1  # a battery charging and discharging under this average power may be resting (standby_flows()); the same 100 W as the plan check's "doesn't move"


SCORE_GAP_MIN_POINTS = 80  # of the 100 points of an hour a battery power or consumption sensor needs numbers for (fewer: it was lost, the hour is not scored)


LOSS_DAY_MIN_CHARGED = 0.2  # battery sizes a day has to charge for its measured loss


LOSS_OUTLIER_MADS = 3.0  # a day whose loss is more than this many (scaled) median absolute deviations from the median is left out


LOSS_OUTLIER_MIN_DAYS = 10  # days with a measured loss needed before outliers are left out


FORECAST_TYPES = ("ema", "trend", "average")


FORECAST_AUTO_DAYS = 30  # days the automatic forecast type is judged over (switch auto_forecast_type)


FORECAST_AUTO_MIN_DAYS = 7  # days with a recorded forecast needed before the type is chosen automatically


FORECAST_AUTO_MARGIN = 0.05  # how much smaller another type's error must be before the automatic choice changes


# rules that charge from the grid / that discharge (sell) the battery, see CHARGING_TYPES
CHARGE_RULES = (
    "cheapest_hour_fill_planner", "most_expensive_planner", "needed_before_max_level_planner",
    "negative_price_planner", "full_charge_planner", "level_target", "chosen_hour", "grid_charge_to_sell",
)


SALE_RULES = (
    "most_profit", "sell_excess_kwh_available", "force_powerwall_max_hours_old_discharge",
    "discharge_before_solar", "grid_charge_to_sell",
)


DAY_SUMS = (
    "home", "ignored", "solar", "charged", "discharged", "solar_home", "battery_home", "grid_home",
    "solar_battery", "grid_battery", "export_solar", "export_battery", "solar_surplus",
)


PRICE_FORECAST_DAYS = 7  # days ahead a price forecast is recorded for


PRICE_HOURS_DAYS = 7  # days the hourly forecasts and real prices are kept


PRICE_CHART_DAYS = 2  # past days published for the hourly price chart


PRICE_CHART_LEADS = tuple(range(1, PRICE_FORECAST_DAYS + 1))  # days ahead shown in the charts


PRICE_DAY_MIN_HOURS = 20  # forecast hours needed to judge a day


PRICE_RANK_HOURS = 4  # the cheapest / most expensive hours of a day the forecast should find


PRICE_CORRECTION_DAYS = 30  # days the bias of the price forecast is measured over


PRICE_CORRECTION_MIN_DAYS = 7  # days needed per days ahead before the forecast is corrected


PRICE_CORRECTION_MAX = 0.5  # currency/kWh the forecast is corrected by at most


MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)


def _num(value) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _r(value, decimals: int = 3):
    return round(float(value), decimals) if _is_num(value) else None


def split_flows(home: float, solar: float, charge: float, discharge: float) -> dict[str, float]:
    """kWh of an hour by source: solar first to the house, then the battery, the rest from the grid."""
    solar_home = min(solar, home)
    battery_home = min(discharge, home - solar_home)
    solar_left = solar - solar_home
    solar_battery = min(charge, solar_left)
    return {
        "solar_home": solar_home,
        "battery_home": battery_home,
        "grid_home": max(home - solar_home - battery_home, 0.0),
        "solar_battery": solar_battery,
        "grid_battery": charge - solar_battery,
        "export_solar": solar_left - solar_battery,
        "export_battery": discharge - battery_home,
    }


def grid_cost(kwh: float, buy: float, sell: float) -> float:
    """Cost of kWh from the grid (negative kWh: sold at the sell price)."""
    return kwh * buy if kwh > 0 else kwh * sell


def score_steps(usable: float) -> int:
    """Battery levels of the hindsight optimisation for a battery with this usable capacity (kWh)."""
    return min(max(math.ceil(usable / SCORE_STEP_KWH), SCORE_STEPS_MIN), SCORE_STEPS_MAX)


def hindsight_costs(rows: list[dict], start: float, ends: list[float], low: float, high: float,
                    max_charge: float, max_discharge: float, charge_efficiency: Callable[[float], float],
                    discharge_efficiency: Callable[[float], float], wear: float, min_profit_per_kwh: float = 0.0,
                    min_total_profit: float = 0.0, min_sell_kwh: float = 0.0, reserve: float | None = None,
                    first_rows: int = 0, first_moves: list | None = None) -> list[float | None]:
    """Lowest grid cost of a day with perfect knowledge of consumption, solar and prices, per end level.

    rows: per hour, or per price interval of an hour with differing prices, {"load": kWh house - solar (negative = surplus),
    "buy", "sell", "hours": the row's length in hours (1 without)}. The battery
    starts with start kWh, ends with at least each of ends (kWh) and stays within low..high; charging and
    discharging are limited per row (max_charge / max_discharge kW x its length) and lose the efficiency at that row's
    AC power (charge_efficiency / discharge_efficiency(kW) like the optimiser's curves), min_total_profit and min_sell_kwh
    are per hour and split over the rows of an hour, wear is paid per
    kWh charged. Like the optimiser, min_profit_per_kwh (per kWh out of the battery) and
    min_total_profit (per hour selling to the grid) only steer the choice, and a
    sale needs min_sell_kwh: the result is the real cost of the cheapest plan BattMind may make. reserve (a level in kWh)
    is the reserve for the house: a move that sells to the grid may not end under it, the house may use the energy under it.
    first_moves (optional output) gets, per end level, the net AC kWh the cheapest plan moves in the first first_rows rows
    (charged - discharged, None without a plan); it changes nothing in the result.

    Big moves are whole level steps (SCORE_STEP_KWH). Two exact moves are added in every hour, so a load or
    a surplus smaller than a step is neither lost nor invented: the battery covers the whole house load (a
    load that is not sold, so min_sell_kwh doesn't apply), or stores the whole solar surplus. A row shorter
    than an hour also gets charge and discharge at full power. The part of the battery level that is not a
    whole step is carried with the level.
    """
    nothing: list[float | None] = [None] * len(ends)
    usable = high - low
    if usable <= 0.01 or (max_charge <= 0.0 and max_discharge <= 0.0):
        return nothing

    def ac_kwh(battery_kwh: float, efficiency: Callable[[float], float], charging: bool, hours: float) -> float | None:
        """AC kWh of battery_kwh at the efficiency of its own AC power over hours (two fixed point passes)."""
        ac = battery_kwh
        for _ in range(2):
            value = efficiency(ac / hours)
            if value <= 0.0:
                return None
            ac = battery_kwh / value if charging else battery_kwh * value
        return ac

    steps = score_steps(usable)
    step = usable / steps
    sale_floor = max((reserve or 0.0) - low, 0.0)  # kWh above low a sale may not take the battery under
    # With intervals shorter than an hour (many small moves) two plans of the same level step differ in the part of a step
    # they carry, and keeping only the cheaper one loses energy step after step. No one value of that energy is right in
    # every interval, so there two plans are kept per level step: the cheapest, and the cheapest when the carried energy
    # counts what it costs to charge it (the average of the cheapest SCORE_CARRY_PRICE_SHARE of the prices above 0, with
    # the charge loss, a hair more so that at that price the charge is kept). A day of whole hours keeps the cheapest only.
    carry_values = [0.0]
    if any(row.get("hours", 1.0) < 1.0 for row in rows):
        priced = sorted(row["buy"] for row in rows if row["buy"] > 0.0)
        charged_at = priced[:max(int(len(priced) * SCORE_CARRY_PRICE_SHARE), 1)]
        efficiency = charge_efficiency(max_charge) if max_charge > 0.0 else 1.0
        if charged_at and efficiency > 0.0:
            carry_values.append(sum(charged_at) / len(charged_at) / efficiency * 1.001)
    plans = len(carry_values)

    def offer(states: list, moved: list, level: int, total: float, real: float, carried: float, net: float) -> None:
        """Keep this plan to a level step where it beats the one kept: cheaper (its carried energy counted), else of equal
        plans the one that kept more energy (a step that wastes a part of itself is not it)."""
        for kind, value in enumerate(carry_values):
            at = level * plans + kind
            known = states[at]
            if known is not None:
                ours, theirs = total - carried * value, known[0] - known[2] * value
                if not (ours < theirs - 1e-9 or (ours < theirs + 1e-9 and carried > known[2])):
                    continue
            states[at] = (total, real, carried)
            moved[at] = net

    # AC kWh per number of battery level steps up (charged) and down (delivered) within a row of this length
    moves_by_length: dict[float, tuple[list, list]] = {}

    def moves_of(hours: float) -> tuple[list, list]:
        if hours not in moves_by_length:
            ups, downs = [0.0], [0.0]
            for moves, efficiency, charging, limit in ((ups, charge_efficiency, True, max_charge), (downs, discharge_efficiency, False, max_discharge)):
                while len(moves) <= steps:
                    ac = ac_kwh(len(moves) * step, efficiency, charging, hours)
                    if ac is None or ac > limit * hours + 1e-9:
                        break
                    moves.append(ac)
            moves_by_length[hours] = (ups, downs)
        return moves_by_length[hours]

    # per battery level step and plan kept: (objective incl. the profit requirements, real cost, kWh above the step) or None
    states: list[tuple[float, float, float] | None] = [None] * ((steps + 1) * plans)
    start_rel = min(max(start - low, 0.0), usable)
    level = min(int(start_rel / step + 1e-9), steps)
    states[level * plans] = (0.0, 0.0, max(start_rel - level * step, 0.0))
    moved = [0.0] * len(states)  # per state: the net AC kWh of the plan in the first first_rows rows
    for index, row in enumerate(rows):
        new: list[tuple[float, float, float] | None] = [None] * len(states)
        new_moved = [0.0] * len(states)
        counts = 1.0 if index < first_rows else 0.0
        load, buy, sell = row["load"], row["buy"], row["sell"]
        hours = row.get("hours", 1.0)
        ups, downs = moves_of(hours)
        trace = 0.01 * hours  # a load, surplus or sale under this is rounding, not a move
        idle = grid_cost(load, buy, sell)
        # the exact moves: (battery kWh, objective, real cost)
        cover = absorb = None
        absorbed = 0.0  # AC kWh of the absorb move
        if trace < load <= max_discharge * hours + 1e-9:
            efficiency = discharge_efficiency(load / hours)
            if efficiency > 0.0:
                cover = (load / efficiency, load * min_profit_per_kwh)  # the house load is delivered, nothing is sold
        elif load < -trace and max_charge > 0.0:
            ac = min(-load, max_charge * hours)
            efficiency = charge_efficiency(ac / hours)
            if efficiency > 0.0:
                absorb = (ac * efficiency, grid_cost(load + ac, buy, sell) + wear * ac)
                absorbed = ac
        # in a short interval whole level steps stay far under the power limit, so full power is an exact move too
        # (a day of whole hours does not get them and is calculated as before)
        fill = drain = None
        drain_sells = False
        if hours < 1.0 and max_charge > 0.0:
            ac = max_charge * hours
            efficiency = charge_efficiency(max_charge)
            if efficiency > 0.0:
                real = grid_cost(load + ac, buy, sell) + wear * ac
                fill = (ac * efficiency, real, real)  # (battery kWh, objective, real cost)
        if hours < 1.0 and max_discharge > 0.0:
            ac = max_discharge * hours
            efficiency = discharge_efficiency(max_discharge)
            sold = ac - max(load, 0.0)
            if efficiency > 0.0 and not trace < sold < min_sell_kwh * hours:
                real = grid_cost(load - ac, buy, sell)
                penalty = ac * min_profit_per_kwh + (min_total_profit * hours if sold > trace else 0.0)
                drain = (ac / efficiency, real + penalty, real)
                drain_sells = sold > trace
        expanded: set = set()
        for at, state in enumerate(states):
            i = at // plans
            if state is None or (i, state) in expanded:
                continue
            expanded.add((i, state))
            objective, cost, carry = state
            before = moved[at]
            for j in range(max(i - len(downs) + 1, 0), min(i + len(ups) - 1, steps) + 1):
                if j == steps and carry > 1e-9:
                    continue  # the level step above the top has no room for the part of a step
                if j > i:
                    ac = ups[j - i]
                    real = grid_cost(load + ac, buy, sell) + wear * ac
                    penalty, net = 0.0, ac
                elif j < i:
                    ac = downs[i - j]
                    sold = ac - max(load, 0.0)
                    if trace < sold < min_sell_kwh * hours or (sold > trace and j * step + carry < sale_floor - 1e-9):
                        continue
                    real = grid_cost(load - ac, buy, sell)
                    penalty = ac * min_profit_per_kwh + (min_total_profit * hours if sold > trace else 0.0)
                    net = -ac
                else:
                    real, penalty, net = idle, 0.0, 0.0
                offer(new, new_moved, j, objective + real + penalty, cost + real, carry, before + counts * net)
            energy = i * step + carry
            if carry > 1e-9 and max_charge > 0.0:
                # the top of the range is not on the grid of whole steps: fill the battery exactly
                room = usable - energy
                ac = ac_kwh(room, charge_efficiency, True, hours) if room > 1e-9 else None
                if ac is not None and ac <= max_charge * hours + 1e-9:
                    real = grid_cost(load + ac, buy, sell) + wear * ac
                    offer(new, new_moved, steps, objective + real, cost + real, 0.0, before + counts * ac)
            if cover is not None:
                left = energy - cover[0]
                if left >= -1e-9:
                    left = max(left, 0.0)
                    j = min(int(left / step + 1e-9), steps)
                    offer(new, new_moved, j, objective + cover[1], cost, max(left - j * step, 0.0), before - counts * load)
            if absorb is not None:
                grown = energy + absorb[0]
                if grown <= usable + 1e-9:
                    grown = min(grown, usable)
                    j = min(int(grown / step + 1e-9), steps)
                    offer(new, new_moved, j, objective + absorb[1], cost + absorb[1], max(grown - j * step, 0.0), before + counts * absorbed)
            for move, sign in ((fill, 1.0), (drain, -1.0)):
                if move is None:
                    continue
                left = energy + sign * move[0]
                if sign < 0.0 and move[0] > 0.0 and drain_sells and left < sale_floor - 1e-9:
                    continue
                if -1e-9 <= left <= usable + 1e-9:
                    left = min(max(left, 0.0), usable)
                    j = min(int(left / step + 1e-9), steps)
                    net = (max_charge if sign > 0.0 else -max_discharge) * hours
                    offer(new, new_moved, j, objective + move[1], cost + move[2], max(left - j * step, 0.0), before + counts * net)
        states, moved = new, new_moved
    results: list[float | None] = []
    for end in ends:
        required = min(max(end - low, 0.0), usable) - 1e-9
        best = None
        best_moved = None
        for at, state in enumerate(states):
            level = at // plans
            if state is not None and level * step + state[2] >= required and (best is None or state[:2] < best):
                best, best_moved = state[:2], moved[at]
        results.append(None if best is None else best[1])
        if first_moves is not None:
            first_moves.append(best_moved)
    return results


def hindsight_cost(rows: list[dict], start: float, end: float, low: float, high: float,
                   max_charge: float, max_discharge: float, charge_efficiency: Callable[[float], float],
                   discharge_efficiency: Callable[[float], float], wear: float, min_profit_per_kwh: float = 0.0,
                   min_total_profit: float = 0.0, min_sell_kwh: float = 0.0) -> float | None:
    """hindsight_costs() for one end level."""
    return hindsight_costs(
        rows, start, [end], low, high, max_charge, max_discharge, charge_efficiency, discharge_efficiency, wear,
        min_profit_per_kwh=min_profit_per_kwh, min_total_profit=min_total_profit, min_sell_kwh=min_sell_kwh,
    )[0]


def standby_flows(hour: dict) -> bool:
    """True when what the battery charged and discharged in a row of day_score() is its own standby use, not the plan: both
    are under SCORE_STANDBY_KW, the sun left no surplus to charge from, and what it gave is at most half of what the house
    needed (more than that is a small house the battery covers)."""
    length = hour.get("hours", 1.0)
    charge, discharge = hour["charge"], hour["discharge"]
    surplus = hour["solar"] - hour["use"]
    return (
        max(charge, discharge) < SCORE_STANDBY_KW * length
        and surplus <= 0.01 * length
        and discharge <= 0.5 * max(-surplus, 0.0)
    )


def day_score(hours: list[dict], start: float, end: float, low: float, high: float, levels: list[float],
              max_charge: float, max_discharge: float, charge_efficiency: Callable[[float], float],
              discharge_efficiency: Callable[[float], float], wear: float, min_profit_per_kwh: float = 0.0,
              min_total_profit: float = 0.0, min_sell_kwh: float = 0.0, reserve: float | None = None,
              details: dict | None = None) -> tuple[dict | None, str | None]:
    """The grid cost of a closed day as it was, without the battery and with the best possible battery use: (score, None),
    or (None, why the day can not be scored).

    hours: per hour, or per price interval of an hour with differing prices, all kWh: {"use": the house (without the ignored
    consumers), "solar", "ignored": what the ignored consumers and the chargers on their own meters took, "charge",
    "discharge": the battery's AC energy, "buy": the price, "sell": what a sold kWh is worth (sell_value()), "hours": the
    length (1 without)}. start/end/low/high/levels are battery levels in kWh: low..high is the configured range and
    levels every level measured in the day. The best plan keeps to the configured range; only where the battery was
    measured outside it does that day's range reach as far as what was measured (user decision).
    reserve (kWh, user decision): the best plan does not sell under the reserve for the house (hindsight_costs()).
    details (optional output, for the reasons of reasons.py) gets what a scored day was calculated from: "rows" (as given to
    hindsight_costs(), with "at" of the given hour), per row "real" (the day's cost), "charge" and "given" (AC kWh of the
    plan), and "level" (the battery in the model when the row starts), and "low", "high" and "target".

    The ignored consumers (and the CJP chargers) are not part of the score. What they took from the solar surplus, then from
    the battery, is taken out of the day's solar and discharge, and the battery energy it was is not asked of the best
    possible plan either.

    The flows of a resting battery (standby_flows()) are left out of both the day and what the best plan must net (user
    decision); only the check that the day's energy adds up is made on all that was measured.

    The best possible plan has to net the same battery energy as the day did, by the efficiencies of the model: the
    battery's standby consumption and the model's own error are the day's loss, which both plans have. That makes the
    baseline "without battery" comparable: optimal_neutral is the best possible cost when the battery ends where it
    started (the saving the battery can make in a day), and actual - optimal (the price of the plan's mistakes) is
    what the published score subtracts from it.
    """
    low, high = min([low, *levels]), max([high, *levels])
    usable = high - low
    if usable <= 0.01:
        return None, "battery"
    loads: list[dict] = []
    stored = taken = given = no_battery = actual = 0.0
    rest_stored = rest_taken = 0.0  # what standby moved: in the measured balance, not in the plan's
    used: dict = {"real": [], "charge": [], "given": [], "level": []}
    for hour in hours:
        use, solar = hour["use"], hour["solar"]
        charge, discharge = hour["charge"], hour["discharge"]
        length = hour.get("hours", 1.0)
        if standby_flows(hour):
            if charge > 0.0:
                efficiency = charge_efficiency(charge / length)
                if efficiency <= 0.0:
                    return None, "battery"
                rest_stored += charge * efficiency
            if discharge > 0.0:
                efficiency = discharge_efficiency(discharge / length)
                if efficiency <= 0.0:
                    return None, "battery"
                rest_taken += discharge / efficiency
            charge = discharge = 0.0
        # the ignored consumers take the solar surplus first, then the battery, then the grid
        from_solar = min(hour["ignored"], max(solar - use, 0.0))
        from_battery = min(max(discharge - max(use - solar, 0.0), 0.0), hour["ignored"] - from_solar)
        load = use - solar + from_solar
        buy, sell = hour["buy"], hour["sell"]
        used["level"].append(start + stored - taken + given)
        if charge > 0.0:
            efficiency = charge_efficiency(charge / length)
            if efficiency <= 0.0:
                return None, "battery"
            stored += charge * efficiency
        if discharge > 0.0:
            efficiency = discharge_efficiency(discharge / length)
            if efficiency <= 0.0:
                return None, "battery"
            taken += discharge / efficiency
            given += from_battery / efficiency
        loads.append({"load": load, "buy": buy, "sell": sell, "hours": length, **({"at": hour["at"]} if "at" in hour else {})})
        no_battery += grid_cost(load, buy, sell)
        real = grid_cost(load + charge - (discharge - from_battery), buy, sell) + wear * charge
        actual += real
        used["real"].append(real)
        used["charge"].append(charge)
        used["given"].append(discharge - from_battery)
    # what the flows say the battery gained against what it did: a jump of the level or a missed hour is not a loss
    if abs(start + stored + rest_stored - taken - rest_taken - end) > SCORE_MAX_DRIFT * usable:
        return None, "drift"
    target = start + stored - (taken - given)
    # the plan nets more energy than the battery has room for (an ignored consumer took the energy it refilled), or less than it can
    # hold: the best plan can not be asked for it, and clamping it would bill the day's plan for what it can not do
    # judged with the standby flows too: at an end of the range the plan alone can net a little more than the battery holds,
    # because the flows that made up for the standby are counted. The best plan is asked for what the range holds
    margin = SCORE_TARGET_MARGIN * usable
    measured = target + rest_stored - rest_taken
    if measured > high + margin or measured < low - margin:
        return None, "drift"
    target = min(max(target, low), high)
    optimal, neutral = hindsight_costs(
        loads, start, [target, start], low, high, max_charge, max_discharge, charge_efficiency, discharge_efficiency, wear,
        min_profit_per_kwh=min_profit_per_kwh, min_total_profit=min_total_profit, min_sell_kwh=min_sell_kwh, reserve=reserve,
    )
    if optimal is None or neutral is None:
        return None, "battery"
    if details is not None:
        details.update(used, rows=loads, low=low, high=high, target=target)
    return {
        "actual": round(actual, 3),
        "no_battery": round(no_battery, 3),
        "optimal": round(min(optimal, actual), 3),
        "optimal_raw": round(optimal, 3),
        "optimal_neutral": round(min(neutral, no_battery), 3),
        # what the rounding of the model can be worth in a day (a few level steps at the dearest price): less possible than this is no score
        "noise": round(2.0 * (usable / score_steps(usable)) * max((abs(hour["buy"]) for hour in hours), default=0.0), 3),
        "v": SCORE_VERSION,
    }, None


def score_figures(score: dict) -> tuple[float, float]:
    """(saved, possible) of a day's stored score (day_score): possible is what the battery could have saved with the level at its
    start (without battery minus the best plan that ends where it started), saved is that minus what the day's plan lost against the
    best plan with the day's own end level (actual minus optimal). The score is saved / possible. Saved is never more than
    possible, so no score, also not of several days together, is over 100 % (user decision): a day that cost less than "the
    best possible" lost nothing."""
    possible = _num(score.get("no_battery")) - _num(score.get("optimal_neutral"))
    return possible - max(_num(score.get("actual")) - _num(score.get("optimal")), 0.0), possible


def old_score_figures(score) -> tuple[float, float] | None:
    """(saved, possible) of a score stored by an older hindsight model, by the formula it was shown with then: from version 3
    (it stores optimal_neutral) score_figures(), version 1-2 saved = without battery - actual, possible = without battery -
    optimal. None without its numbers. Raising SCORE_VERSION to a model with another formula adds the outgoing one here."""
    if not isinstance(score, dict) or not all(_is_num(score.get(key)) for key in ("actual", "no_battery", "optimal")):
        return None
    if "optimal_neutral" in score:
        return score_figures(score) if _is_num(score["optimal_neutral"]) else None
    possible = score["no_battery"] - score["optimal"]
    return min(score["no_battery"] - score["actual"], possible), possible  # never over 100 %, like score_figures()


def measured_loss(charged: float, discharged: float, stored: float, charge_efficiency: float) -> float | None:
    """Round trip loss of AC kWh charged and discharged while the battery gained stored kWh (battery side).

    The level change is counted as the AC kWh it took to charge it (stored / charge efficiency), so
    a day that empties or fills the battery is neither too lossy nor too efficient.
    """
    if charge_efficiency <= 0.0:
        return None
    charged_used = charged - stored / charge_efficiency
    return round(1 - discharged / charged_used, 3) if charged_used > 0.0 else None


def loss_days(days: dict[str, dict], kwh_per_percent: float, charge_efficiency: float, min_charged: float) -> tuple[dict[str, tuple[float, float, float]], set[str]]:
    """The days with a measured loss {date: (charged, discharged, stored kWh)} and the dates left out as outliers.

    A day needs min_charged kWh charged and its start and end level. With LOSS_OUTLIER_MIN_DAYS such
    days, a day whose loss is further than LOSS_OUTLIER_MADS scaled median absolute deviations from
    the median (e.g. a jump of the battery level or a day the battery hardly ran) is an outlier.
    """
    values: dict[str, tuple[float, float, float]] = {}
    losses: dict[str, float] = {}
    for date, day in days.items():
        charged, discharged = _num(day.get("charged")), _num(day.get("discharged"))
        if charged < min_charged or not _is_num(day.get("soc_start")) or not _is_num(day.get("soc_end")):
            continue
        stored = (day["soc_end"] - day["soc_start"]) * kwh_per_percent
        loss = measured_loss(charged, discharged, stored, charge_efficiency)
        if loss is not None:
            values[date] = (charged, discharged, stored)
            losses[date] = loss
    outliers: set[str] = set()
    if len(losses) >= LOSS_OUTLIER_MIN_DAYS:
        middle = median(losses.values())
        spread = median(abs(loss - middle) for loss in losses.values())
        limit = LOSS_OUTLIER_MADS * 1.4826 * max(spread, 0.01)
        outliers = {date for date, loss in losses.items() if abs(loss - middle) > limit}
    return values, outliers


def period_loss(values: dict[str, tuple[float, float, float]], outliers: set[str], charge_efficiency: float, min_charged: float,
                first: str = "", last: str = "9999") -> float | None:
    """Measured round trip loss of the days first..last of loss_days(), the outliers left out: what went in and did not come
    out. None while they charged less than min_charged."""
    selected = [value for date, value in values.items() if first <= date <= last and date not in outliers]
    charged = sum(value[0] for value in selected)
    if charged < min_charged:
        return None
    return measured_loss(charged, sum(value[1] for value in selected), sum(value[2] for value in selected), charge_efficiency)


def summarize_day(rows: list[dict], soc_start: float | None, minimum: float) -> dict:
    """The hours of a day (sorted) added up."""
    day = dict.fromkeys(DAY_SUMS, 0.0)
    price_sum = price_hours = 0.0
    errors = {kind: [0.0, 0.0] for kind in FORECAST_TYPES}  # [sum |error|, sum error]
    predicted_hours = 0
    predicted_use = 0.0
    if soc_start is None and rows and _is_num(rows[0].get("soc")):
        # no previous day: the level at the end of the first hour
        soc_start = rows[0]["soc"]
    level = soc_start
    expensive: list[tuple[float, float | None, dict, dict]] = []
    for row in rows:
        home, solar = _num(row.get("home")), _num(row.get("solar"))
        charge, discharge = _num(row.get("charge")), _num(row.get("discharge"))
        flows = split_flows(home, solar, charge, discharge)
        for key, value in flows.items():
            day[key] += value
        day["home"] += home
        day["ignored"] += _num(row.get("ignored"))
        day["solar"] += solar
        day["charged"] += charge
        day["discharged"] += discharge
        day["solar_surplus"] += max(solar - _num(row.get("use")), 0.0)
        if _is_num(row.get("buy")):
            price_sum += row["buy"]
            price_hours += 1
            expensive.append((row["buy"], level, flows, row))
        prediction = row.get("pred") or {}
        if all(_is_num(prediction.get(kind)) for kind in FORECAST_TYPES):
            predicted_hours += 1
            predicted_use += _num(row.get("use"))
            for kind in FORECAST_TYPES:
                error = prediction[kind] - _num(row.get("use"))
                errors[kind][0] += abs(error)
                errors[kind][1] += error
        if _is_num(row.get("soc")):
            level = row["soc"]

    result = {key: round(value, 3) for key, value in day.items()}
    result["hours"] = len(rows)
    result["price_sum"] = round(price_sum, 3)
    result["price_hours"] = int(price_hours)
    result["soc_start"] = _r(soc_start, 1)
    result["soc_end"] = _r(level, 1)
    # the level at the end of the day is the one of its last hour: after a lost sensor in that hour the next day does not start from it
    result["soc_exact"] = bool(rows) and _is_num(rows[-1].get("soc"))
    if predicted_hours:
        result["forecast"] = {
            "hours": predicted_hours,
            "use": round(predicted_use, 3),
            **{kind: [round(errors[kind][0], 3), round(errors[kind][1], 3)] for kind in FORECAST_TYPES},
        }
    # the most expensive hours: was the battery empty while the house used grid power?
    empty = [
        (price, flows["grid_home"]) for price, start_level, flows, _ in sorted(expensive, key=lambda item: item[0], reverse=True)[:EXPENSIVE_HOURS]
        if start_level is not None and start_level <= minimum + EMPTY_MARGIN and flows["grid_home"] >= 0.05
    ]
    if expensive:
        result["expensive"] = {
            "hours": len(empty),
            "kwh": round(sum(kwh for _, kwh in empty), 3),
            "cost": round(sum(price * kwh for price, kwh in empty), 3),
        }
    return result


MONEY_KEYS = ("bare", "solar_only", "actual")  # the three bills of the money of a day (day_money())


def day_money(
    rows: list[dict], buy_value: Callable[[float], float], sell_value: Callable[[float], float], expected_hours: int | None = None,
) -> dict | None:
    """What the hours of a day cost with neither solar panels nor battery, with the sun alone, and as they were (the grid bill,
    before wear): {"n": hours counted, "of": hours given, "bare", "solar_only", "actual"}, or None without an hour counted.

    Per hour (or per price interval of an hour whose prices differ, as the score does): the house's use (the house meter "home"
    less the ignored consumers "ignored", like the score) is bought at the buy price without both; with the sun alone it is the use less the solar
    production, a surplus sold at the sell price (grid_cost()); as it was, the battery's charge is added and its discharge taken off.
    The solar saving of a day is bare - solar_only and the battery's saving (in cash: loss included, wear not) solar_only - actual.

    Only an hour recorded with real prices (SCORE_VERSION) and with every sensor that gave a number counts: an hour without a
    price, with a lost sensor or recorded before this model is left out and not counted as 0 - n tells how many were counted of
    the hours of the day (of: expected_hours when it is known, which a day that has ended gives, else the hours given, so an hour
    that was never recorded makes a day partial too). The prices are the published ones as they are stored: buy_value()/sell_value()
    make them what a bought and a sold kWh are worth.

    An ignored consumer and a charger on its own meter ("own": not in the house meter) take what the house leaves of the solar
    surplus and then of the battery's discharge (the order of the score): that energy is not the house's, so it is taken off the
    solar production and the discharge before the house is netted. Without that the sun and the battery would be credited with
    energy the house never used.
    """
    totals = dict.fromkeys(MONEY_KEYS, 0.0)
    counted = 0
    for row in rows:
        if row.get("sv") != SCORE_VERSION or row.get("gap") or not _is_num(row.get("buy")) or not _is_num(row.get("sell")):
            continue
        for part in row.get("slots") or [row]:  # an hour with differing prices interval by interval
            buy, sell = buy_value(part["buy"]), sell_value(part["sell"])
            home, solar = _num(part.get("home")), _num(part.get("solar"))
            charge, discharge = _num(part.get("charge")), _num(part.get("discharge"))
            ignored = max(_num(part.get("ignored")), 0.0)
            use = max(home - ignored, 0.0)  # the house itself: the ignored consumers are not part of it
            # what the ignored consumers (in the meter) and the chargers on their own meter took: the house first, then they take the
            # solar surplus and then the battery, as in the score (day_score): that energy is no saving of the sun or the battery
            skipped = ignored + max(_num(part.get("own")), 0.0)
            from_solar = min(skipped, max(solar - use, 0.0))
            solar -= from_solar
            discharge -= min(max(discharge - max(use - (solar + from_solar), 0.0), 0.0), skipped - from_solar)
            totals["bare"] += use * buy
            totals["solar_only"] += grid_cost(use - solar, buy, sell)
            totals["actual"] += grid_cost(use - solar + charge - discharge, buy, sell)
        counted += 1
    if not counted:
        return None
    return {"n": counted, "of": max(len(rows), expected_hours or 0), **{key: round(value, 3) for key, value in totals.items()}}


def forecast_errors(selected: list[dict]) -> dict | None:
    """The error of each consumption forecast type over the days (summarize_day's "forecast").

    days: the days with a recorded forecast, hours/actual: their hours and the measured kWh per
    hour; per type mae (kWh per hour), bias (> 0: too much), relative (mae / consumption) and
    forecast (what it expected per hour on average). None without a recorded forecast.
    """
    forecasts = [day["forecast"] for day in selected if isinstance(day.get("forecast"), dict) and _num(day["forecast"].get("hours"))]
    hours = sum(_num(forecast.get("hours")) for forecast in forecasts)
    use = sum(_num(forecast.get("use")) for forecast in forecasts)
    if not hours:
        return None
    result = {"days": len(forecasts), "hours": int(hours), "actual": round(use / hours, 3)}
    for kind in FORECAST_TYPES:
        absolute = sum(_num((forecast.get(kind) or [0, 0])[0]) for forecast in forecasts)
        bias = sum(_num((forecast.get(kind) or [0, 0])[1]) for forecast in forecasts)
        result[kind] = {
            "mae": round(absolute / hours, 3),
            "bias": round(bias / hours, 3),
            "relative": round(absolute / use, 3) if use > 0 else None,
            "forecast": round((use + bias) / hours, 3),
        }
    return result


def forecast_errors_by_weekday(closed: dict[str, dict], first: datetime.date) -> list[dict]:
    """forecast_errors() of the closed days from first per weekday: always 7 entries, Monday (0) first, each with its
    "weekday" and "best" (the type with the smallest error); a weekday without a recorded forecast has days 0 only."""
    weekdays = {}
    for date in closed:
        try:
            weekdays[date] = datetime.date.fromisoformat(date).weekday()
        except (TypeError, ValueError):
            continue  # a key that is no date (an old or imported database) is left out, never the whole analysis
    result = []
    for weekday in range(7):
        selected = [
            day for date, day in sorted(closed.items(), key=lambda item: str(item[0]))
            if weekdays.get(date) == weekday and date >= first.isoformat()
        ]
        errors = forecast_errors(selected)
        if errors is None:
            result.append({"weekday": weekday, "days": 0})
            continue
        result.append({"weekday": weekday, **errors, "best": min(FORECAST_TYPES, key=lambda kind: errors[kind]["mae"])})
    return result


def auto_forecast_choice(errors: dict | None, current: str, min_count: int, count_key: str) -> str | None:
    """The forecast type to use automatically: current, or another type whose error is
    FORECAST_AUTO_MARGIN smaller (so near-equal types don't swap back and forth).

    None while errors[count_key] (days or drives) is below min_count.
    """
    if not errors or _num(errors.get(count_key)) < min_count:
        return None
    if current not in FORECAST_TYPES:
        current = "ema"
    best = min(FORECAST_TYPES, key=lambda kind: errors[kind]["mae"])
    if errors[best]["mae"] < errors[current]["mae"] * (1 - FORECAST_AUTO_MARGIN):
        return best
    return current


def hourly_prices(prices: dict) -> dict[datetime.datetime, float]:
    """Prices per hour (15 minute prices averaged)."""
    sums: dict[datetime.datetime, list[float]] = {}
    for timestamp, price in prices.items():
        if isinstance(timestamp, datetime.datetime) and _is_num(price):
            bucket = sums.setdefault(reset_time_to_hour(timestamp), [0.0, 0.0])
            bucket[0] += price
            bucket[1] += 1
    return {hour: total / count for hour, (total, count) in sums.items()}


def evaluate_price_day(rows: list[dict]) -> dict[str, dict]:
    """The forecast of a day's hours against the real prices, per days ahead.

    rows: per hour {"real": price, "<days ahead>": forecast}. n hours, abs (sum |error|),
    bias (sum error, > 0: forecast too high), max (worst hour); cheap/dear: how many of the
    PRICE_RANK_HOURS cheapest/most expensive hours by the forecast really were, cheap_miss/
    dear_miss: currency/kWh lost on average by picking those hours instead of the real ones.
    """
    result: dict[str, dict] = {}
    rows = [row for row in rows if _is_num(row.get("real"))]
    for lead in range(1, PRICE_FORECAST_DAYS + 1):
        pairs = [(row[str(lead)], row["real"]) for row in rows if _is_num(row.get(str(lead)))]
        if len(pairs) < PRICE_DAY_MIN_HOURS:
            continue
        errors = [forecast - real for forecast, real in pairs]
        count = min(PRICE_RANK_HOURS, len(pairs))

        def ranked(by_forecast: bool, reverse: bool) -> list[int]:
            return sorted(range(len(pairs)), key=lambda i: pairs[i][0 if by_forecast else 1], reverse=reverse)[:count]

        def real_sum(indexes: list[int]) -> float:
            return sum(pairs[i][1] for i in indexes)

        cheap, cheapest = ranked(True, False), ranked(False, False)
        dear, dearest = ranked(True, True), ranked(False, True)
        result[str(lead)] = {
            "n": len(pairs),
            "abs": round(sum(abs(error) for error in errors), 3),
            "bias": round(sum(errors), 3),
            "max": round(max(abs(error) for error in errors), 3),
            "cheap": len(set(cheap) & set(cheapest)),
            "cheap_miss": round((real_sum(cheap) - real_sum(cheapest)) / count, 3),
            "dear": len(set(dear) & set(dearest)),
            "dear_miss": round((real_sum(dearest) - real_sum(dear)) / count, 3),
        }
    return result


def rules_of_entries(entries: list[dict]) -> dict[str, dict[str, float]]:
    """Charging history entries of a day per rule: charged kWh (c) and cost (cc), discharged kWh (d),
    their value (v: what the house did not buy + sales) and the savings (s)."""
    result: dict[str, dict[str, float]] = {}

    def add(rule: str, share: float, **values: float) -> None:
        bucket = result.setdefault(rule, {"c": 0.0, "cc": 0.0, "d": 0.0, "v": 0.0, "s": 0.0})
        for key, value in values.items():
            bucket[key] += value * share

    for entry in entries:
        rules = {key for key, value in (entry.get("rules") or {}).items() if value is True}
        charged = entry.get("charged") if isinstance(entry.get("charged"), dict) else {}
        discharged = entry.get("discharged") if isinstance(entry.get("discharged"), dict) else {}
        prices = entry.get("prices") if isinstance(entry.get("prices"), dict) else {}
        c_kwh = _num(charged.get("kWh"))
        if c_kwh > 0.0:
            cost = _num(charged.get("cost"))
            local = min(_num(charged.get("kWh_from_local_energy")), c_kwh)
            grid = c_kwh - local
            # the cost split like the charge price: solar at the sell price, the rest at the buy price
            weight_local = local * max(_num(prices.get("sell_price")), 0.0)
            weight_grid = grid * max(_num(prices.get("buy_price")), 0.0)
            local_cost = cost * weight_local / (weight_local + weight_grid) if weight_local + weight_grid > 0 else cost * local / c_kwh
            if local > 0.0:
                add("solar", 1.0, c=local, cc=local_cost)
            if grid > 0.0:
                charge_rules = [rule for rule in CHARGE_RULES if rule in rules] or ["no_rule"]
                for rule in charge_rules:
                    add(rule, 1 / len(charge_rules), c=grid, cc=cost - local_cost)
        d_kwh = _num(discharged.get("kWh"))
        if d_kwh > 0.0:
            savings = _num(discharged.get("savings"))
            value = savings + _num(discharged.get("cost"))
            sale_rules = [rule for rule in SALE_RULES if rule in rules] or (["force_discharge"] if "force_discharge" in rules else ["discharging"])
            for rule in sale_rules:
                add(rule, 1 / len(sale_rules), d=d_kwh, v=value, s=savings)
    return {rule: {key: round(value, 3) for key, value in bucket.items()} for rule, bucket in result.items()}
