"""The hindsight score of a day, and what its hours cost."""
from __future__ import annotations

import math
from typing import Callable

from .helpers import _is_num, _num, grid_cost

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
