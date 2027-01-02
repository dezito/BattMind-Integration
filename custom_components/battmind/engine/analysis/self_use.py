"""What a closed day cost against the same day with the inverter's own control: plain self-use (an estimate).

Plain self-use: the solar surplus goes into the battery, the battery covers the house, nothing is charged from the grid and
nothing of the battery is sold on purpose. The day is replayed with that rule on the rows the hindsight score is made from
(recording.py _analysis_hours(): the measured use, sun, battery and real prices, per price interval where the prices differ)
and with the score's battery: size, levels, power limits, efficiencies and wear. The day's own cost is the "actual" of
day_score() (pinned by a test), so both sides have the same basis.

Two batteries that start equal do not end equal. The replay's level is therefore carried from day to day and the difference
in energy at the end of a day has a value (see replay_day() and carried_value()). A day's saving counts the change of that value, so
over days in a row the errors of the days cancel out and only the value of the last difference is an estimate. A day that is left
out breaks the row: both batteries start equal after it, and the value of the difference before it stays in the sum as one estimate
that is never settled. A period has one such estimate per break and one at its end, each at most the content of the battery.
"""
from __future__ import annotations

import math
from typing import Callable

from .score import SCORE_MAX_DRIFT, SCORE_STANDBY_KW, standby_flows
from .helpers import _is_num, grid_cost

# share of the usable battery the replay's battery may still have room for in an hour whose sun may have been cut: with more
# room it is not known how much sun plain self-use would have stored, and the day is not counted
SELF_USE_CUT_ROOM = 0.05
# share of the charge power from which the battery may have taken all it can, so sun may have been cut beside it
SELF_USE_FULL_POWER = 0.95


def previous_state(entry) -> tuple[float, float]:
    """(kWh the real battery ended ahead of the replay's, their value) of the day before; without a figure for that day both
    batteries start the day equal. What the difference was estimated to be worth is in the last counted day and stays there."""
    if isinstance(entry, dict) and all(_is_num(entry.get(key)) and math.isfinite(entry[key]) for key in ("ahead", "value")):
        return float(entry["ahead"]), float(entry["value"])
    return 0.0, 0.0


def carried_value(ahead: float, value: float, now_ahead: float, unit: float) -> float:
    """The value of the energy the real battery is ahead (kWh, negative: behind), from the difference and value it started with.

    What is added to the difference counts at unit (this day's price of a kWh in the battery). What is left of a difference
    keeps the value it was given, so a difference that only stays is no gain or loss when the prices change."""
    if ahead * now_ahead <= 0.0:
        return now_ahead * unit
    if abs(now_ahead) <= abs(ahead):
        return value * now_ahead / ahead
    return value + (now_ahead - ahead) * unit


def _ac_kwh(battery_kwh: float, efficiency: Callable[[float], float], length: float, charging: bool) -> float:
    """AC kWh of battery_kwh at the efficiency of its own average power (a few fixed point passes)."""
    ac = battery_kwh
    for _ in range(8):
        value = max(efficiency(ac / length), 0.01)
        ac = battery_kwh / value if charging else battery_kwh * value
    return ac


def replay_day(hours: list[dict], start: float, end: float, low: float, high: float, levels: list[float],
               max_charge: float, max_discharge: float, charge_efficiency: Callable[[float], float],
               discharge_efficiency: Callable[[float], float], wear: float, ahead: float = 0.0, value: float = 0.0,
               ) -> tuple[dict | None, str | None]:
    """The day against plain self-use: (figures, None), or (None, why it can not be told).

    hours, start, end, low, high, levels, the limits, the efficiencies and wear: as day_score() (kWh). A row may have "cut":
    "stop" (the export was stopped in the hour) or "limit" (the system limits its export): sun may have been cut there, and what the
    replay exports beyond the measured export would have been cut too, so it is not paid for at a negative sell price.
    ahead, value: previous_state() of the day before.

    Figures: "saved" = cost - actual + value (end) - value (start), "cost" (plain self-use) and "actual" (the day), both the
    grid bill of the house plus wear, "ahead" (kWh the real battery ends ahead of the replay's) and "value" (what that is worth).

    The replay starts `ahead` under the measured level, within the battery's range. What the measured level changes beyond the
    flows (standby use, the error of the efficiencies) happens to the replay's battery too, spread over the day, so it is not
    a gain or a loss while both hold energy; at an end of its range the replay's battery has nothing to lose (or no room). It
    is not billed for standby use from the grid then, which is the careful side.

    A row in which the sun came and went has both charging and discharging. The replay's battery does that part too: the row's sums
    do not show it, and it costs loss and wear with any control. Not when more was charged than the sun gave: that was the grid.

    What the ignored consumers took is left out as in the score, except the battery energy they got: that saved a purchase in
    the same hour, and the replay's battery gives them the same while it has it.
    """
    low, high = min([low, *levels]), max([high, *levels])
    usable = high - low
    if usable <= 0.01 or (max_charge <= 0.0 and max_discharge <= 0.0):
        return None, "battery"

    def into_battery(kwh: float, length: float) -> float:
        return kwh * max(charge_efficiency(kwh / length), 0.0) if kwh > 0.0 else 0.0

    def out_of_battery(kwh: float, length: float) -> float:
        return kwh / max(discharge_efficiency(kwh / length), 0.01) if kwh > 0.0 else 0.0

    rows: list[dict] = []
    stored = taken = rest = actual = 0.0
    for hour in hours:
        use, solar, length = hour["use"], hour["solar"], hour.get("hours", 1.0)
        charge, discharge = hour["charge"], hour["discharge"]
        if standby_flows(hour):
            rest += into_battery(charge, length) - out_of_battery(discharge, length)
            charge = discharge = 0.0
        from_solar = min(hour["ignored"], max(solar - use, 0.0))
        from_battery = min(max(discharge - max(use - solar, 0.0), 0.0), hour["ignored"] - from_solar)
        solar -= from_solar
        use += from_battery
        stored += into_battery(charge, length)
        taken += out_of_battery(discharge, length)
        actual += grid_cost(use - solar + charge - discharge, hour["buy"], hour["sell"]) + wear * charge
        rows.append({
            "use": use, "solar": solar, "charge": charge, "discharge": discharge, "hours": length, "buy": hour["buy"], "sell": hour["sell"],
            "cut": hour.get("cut"), "level": start + stored - taken, "house": hour["use"],
        })
    total_hours = sum(row["hours"] for row in rows)
    drift = end - (start + stored - taken)
    if total_hours <= 0.0 or abs(drift - rest) > SCORE_MAX_DRIFT * usable:
        return None, "drift"  # the level jumped (a calibration) or an hour was missed

    level = min(max(start - ahead, low), high)
    known = start - level
    known_value = carried_value(ahead, value, known, 0.0)
    cost = passed = 0.0
    for row in rows:
        length = row["hours"]
        passed += length
        level = min(max(level + drift * length / total_hours, low), high)
        load = row["use"] - row["solar"]
        through = min(row["charge"], row["discharge"]) if row["charge"] <= row["solar"] else 0.0
        charge = min(max(-load, 0.0) + through, max_charge * length)
        discharge = min(max(load, 0.0) + through, max_discharge * length)
        into, out = into_battery(charge, length), out_of_battery(discharge, length)
        if level + into - out > high:
            into = max(high - level + out, 0.0)
            charge = min(_ac_kwh(into, charge_efficiency, length, True), charge)
        elif level + into - out < low:
            out = max(level - low + into, 0.0)
            discharge = min(_ac_kwh(out, discharge_efficiency, length, False), discharge)
        if standby_flows({**row, "charge": charge, "discharge": discharge}):
            charge = discharge = into = out = 0.0  # as the measured flows of a battery at rest are left out
        level = min(max(level + into - out, low), high)
        if row["cut"] and charge < SELF_USE_FULL_POWER * max_charge * length and high - level > SELF_USE_CUT_ROOM * usable:
            if _sun_may_be_cut(row, row["level"] + drift * passed / total_hours, high, usable, max_charge):
                return None, "sun"
        grid = load + charge - discharge
        cost += grid_cost(grid, row["buy"], row["sell"]) + wear * charge
        if row["cut"] and row["sell"] < 0.0:
            cost += max(-grid - max(_exported(row), 0.0), 0.0) * row["sell"]  # this part would have been cut, not exported

    now_ahead = end - level
    # a kWh in the battery saves a later purchase: the day's average buy price, less the loss on its way out (its wear is paid)
    price = max(sum(row["buy"] * row["hours"] for row in rows) / total_hours, 0.0)
    now_value = carried_value(known, known_value, now_ahead, price * min(max(discharge_efficiency(max_discharge), 0.0), 1.0))
    return {
        "saved": round(cost - actual + now_value - known_value, 3),
        "cost": round(cost, 3),
        "actual": round(actual, 3),
        "ahead": round(now_ahead, 3),
        "value": round(now_value, 3),
    }, None


def _exported(row: dict) -> float:
    """kWh the house exported in a row as it was (negative: bought, without what the ignored consumers bought)."""
    return row["solar"] - row["use"] - row["charge"] + row["discharge"]


def _sun_may_be_cut(row: dict, level: float, high: float, usable: float, max_charge: float) -> bool:
    """Sun may have been cut in a row marked "cut": it covered the house, and nothing measured shows that there was no more of it
    (the real battery had room and took less than its full power, or, with an export stop, power was exported anyway). What an ignored
    consumer bought or got from the battery shows nothing: it may have run for a part of the row only, and the sun been cut in the rest."""
    length = row["hours"]
    trace = SCORE_STANDBY_KW * length
    if row["solar"] <= trace or row["solar"] < row["house"] - trace:
        return False  # dark, or the house used all of it
    if trace < row["charge"] < SELF_USE_FULL_POWER * max_charge * length and high - level > SELF_USE_CUT_ROOM * usable:
        return False
    return row["cut"] == "limit" or _exported(row) <= trace
