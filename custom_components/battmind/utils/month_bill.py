"""What the electricity is expected to cost this month: known so far + the plan's hours + an estimate for the rest.

Pure functions (no Home Assistant, no engine). engine/analysis/month_bill.py records the days and publishes the sensor. Nothing here is
read by the planner: the bill never changes the plan.

- known: the grid bill of every recorded hour (day_bill()): all the house meter measures, the consumers BattMind leaves out of its plan
  too, bought at the buy price and sold at what a sale is worth. An hour without a price or with a lost sensor is not known, never 0.
- planned: the grid bill of the plan's hours that are not over, and the usual cost of the consumers the plan leaves out.
- estimated: every other hour of the month, past or to come, at the usual cost of a day (usual_day()). The plan's hours too when it is
  not known what the consumers outside the plan cost.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Callable
from dataclasses import dataclass

# the days the usual cost is made from, and how fast an old day loses its weight: the sun and the prices follow the season
USUAL_DAYS = 28
USUAL_HALF_LIFE = 10.0
USUAL_MIN_DAYS = 7
# weekdays and weekends count on their own when there are this many days of each
CLASS_MIN_DAYS = 4
# a day with fewer hours known than this is no example of a usual day (one hour may be missing: the repeated hour of the 25 hour day)
USUAL_MIN_HOURS = 23
# the range holds about 8 of 10 months (the normal distribution's 80 %)
RANGE_Z = 1.28
# a mild week follows a mild week and the prices of a week follow each other: the days are not independent. Measured from so few days it
# comes out too low, so it gets an addition (with it and the drift about 8 of 10 synthetic months ended inside: tests/test_month_bill.py)
CORRELATION_ADDED = 0.2
CORRELATION_LIMITS = (0.3, 0.8)
# the season moves the usual cost during the month. The slope of the last days is too rough to move the estimate by, so it only widens
# the range, by this share of where it would lead
DRIFT_SHARE = 0.7
# the plan of a day hits closer than the usual cost of a day does: its share of the spread
PLANNED_SPREAD = 0.5
# the average price needs some kWh to be one
AVERAGE_MIN_KWH = 1.0

# The days left out for want of a sell price are the sunny ones, so the others cost more than a usual day. Up to this share of the weight of
# the days they do not matter: on 420 synthetic months with panels the days that were left moved the bill by 3 % of the turnover at 5-10 %,
# 5 % at 10-15 %, 11 % at 25-30 % and 32 % above 50 %, where the figure is about 20 % off anyway
UNSOLD_SHARE = 0.10

# a sale this small per hour is the noise of the meters: without a sell price it counts as nothing sold, and earns nothing
SALE_NOISE_KWH = 0.05

# an hour that sold beside a charger on its own meter whose use is not known: how much of it was sold is not known
OWN_LOST = "own_lost"
TOO_FEW_DAYS = "too_few_days"
NO_SELL_PRICE = "no_sell_price"
OTHER_BATTERIES = "other_batteries"


def number(value) -> float | None:
    """A finite number, else None (a bool is no number)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def day_bill(rows: list[dict], version: int, buy_value: Callable[[float], float], sell_value: Callable[[float], float]) -> dict | None:
    """The grid bill of the recorded hours of a day: {"n": hours counted, "paid", "earned", "bought", "sold", "other"}, None without one.

    Per hour (per price interval when the prices in it differ): the house meter's use - the sun + what the battery took - what it gave.
    Above 0 it is bought at buy_value(), below it is sold at sell_value(). A charger on its own meter ("own") buys on that meter: it
    only takes from what would have been sold ("own" None: what it took is not known, so an hour that sold is not either). other: the part
    of paid - earned that comes from the consumers the plan leaves out ("ignored" None: not known).

    Only an hour with real prices and with every sensor counts. A sell price is needed only by an hour that sold more than
    SALE_NOISE_KWH; "unsold" counts the hours left out for want of one ("n" is 0 when that is all of them), and "own_lost" those of
    them that lack what the charger on its own meter took instead: also a sale that is lost. Would the hour only have
    sold without the consumers outside the plan, it counts, but what they cost is not known: "other" is of "other_n" hours then.
    """
    totals = dict.fromkeys(("paid", "earned", "bought", "sold", "other"), 0.0)
    counted = others = unsold = own_lost = 0
    for row in rows:
        if row.get("sv") != version or row.get("gap") or row.get("sun") is False:
            continue
        hour = _hour_bill(row.get("slots") or [row], buy_value, sell_value)
        if hour is None:
            continue
        if isinstance(hour, str):
            unsold += 1
            own_lost += hour == OWN_LOST
            continue
        others += hour["other"] is not None
        for key, value in hour.items():
            totals[key] += value or 0.0
        counted += 1
    if not counted and not unsold:
        return None
    bill = {"n": counted, **{key: round(value, 4) for key, value in totals.items()}}
    if others != counted:
        bill["other_n"] = others
    if unsold:
        bill["unsold"] = unsold
    if own_lost:
        bill["own_lost"] = own_lost
    return bill


def _hour_bill(parts: list[dict], buy_value, sell_value) -> dict[str, float | None] | str | None:
    """The hour, None when it is not known, or what alone is missing of its sale: NO_SELL_PRICE, or OWN_LOST (with the price known)."""
    result: dict[str, float | None] = dict.fromkeys(("paid", "earned", "bought", "sold", "other"), 0.0)
    lost = None
    for part in parts:
        home, solar, charge, discharge = (number(part.get(key)) for key in ("home", "solar", "charge", "discharge"))
        if home is None or solar is None or charge is None or discharge is None:
            return None
        own, ignored = (max(number(part.get(key, 0.0)) or 0.0, 0.0) for key in ("own", "ignored"))
        own_known, ignored_known = (number(part.get(key, 0.0)) is not None for key in ("own", "ignored"))
        net = home - solar + charge - discharge
        flows = (_after_own(net, own), _after_own(net - ignored, own))
        buy, sell = number(part.get("buy")), number(part.get("sell"))
        if sell is None or not own_known:
            noise = SALE_NOISE_KWH * (number(part.get("h")) or 1.0)
            flows = tuple(0.0 if -noise <= flow < 0.0 else flow for flow in flows)
        if buy is None and max(flows) > 0.0:
            return None
        if sell is None and flows[0] < 0.0:
            lost = NO_SELL_PRICE
            continue
        if not own_known and flows[0] < 0.0:
            lost = lost or OWN_LOST
            continue
        costs = [
            flow * buy_value(buy) if flow > 0.0 else None if flow < 0.0 and sell is None else flow * sell_value(sell) if flow < 0.0 else 0.0
            for flow in flows
        ]
        if flows[0] > 0.0:
            result["bought"] += flows[0]
            result["paid"] += costs[0]
        else:
            result["sold"] -= flows[0]
            result["earned"] -= costs[0]
        if not ignored_known or (not own_known and flows[1] < 0.0):
            costs[1] = None
        # (one interval of the hour without it: the hour's is not known)
        result["other"] = None if costs[1] is None or result["other"] is None else result["other"] + costs[0] - costs[1]
    return lost or result


def _after_own(net: float, own: float) -> float:
    """The house's grid energy when a charger on its own meter takes from the surplus."""
    return min(net + own, 0.0) if net < 0.0 else net


def clean_bill(bill) -> dict | None:
    """The stored bill of a day when it is one day_bill() can have written, else None (a restored backup may hold anything)."""
    if not isinstance(bill, dict):
        return None
    hours, paid, earned = (number(bill.get(key)) for key in ("n", "paid", "earned"))
    unsold = number(bill.get("unsold")) or 0.0
    if hours is None or not 0.0 <= hours <= 25.0 or not 1.0 <= hours + unsold <= 25.0 or paid is None or earned is None:
        return None
    others = number(bill.get("other_n"))
    return {
        "n": hours, "cost": paid - earned, "paid": paid, "bought": number(bill.get("bought")),
        "other": number(bill.get("other")) or 0.0, "other_n": hours if others is None else min(max(others, 0.0), hours),
        "unsold": unsold, "own_lost": min(max(number(bill.get("own_lost")) or 0.0, 0.0), unsold), "odd": bill.get("odd") is True,
    }


@dataclass(frozen=True)
class Usual:
    """The usual cost of a day of 24 hours."""

    days: int
    weekday: float
    weekend: float
    other: float | None  # the part that comes from the consumers the plan leaves out, None when it is not known of enough days
    variance: float  # of a day around its usual cost
    correlation: float  # of a day with the next
    weight_days: float  # what the days are worth as independent ones of the same weight
    slope: float  # how much a day more costs than the day before, over the days it is made from
    age: float  # how many days ago the days it is made from lie, on average

    def of(self, date: datetime.date) -> float:
        return self.weekend if date.weekday() >= 5 else self.weekday


def _samples(bills: dict[datetime.date, dict], today: datetime.date) -> list[tuple[datetime.date, float, float | None, float]]:
    """The days the usual day is made from, the newest first: (date, cost of 24 hours, the part outside the plan, weight)."""
    samples, unsold = [], []
    for offset in range(1, USUAL_DAYS + 1):
        date = today - datetime.timedelta(days=offset)
        bill = bills.get(date)
        if bill is None or bill["odd"] or bill["n"] + bill["unsold"] < USUAL_MIN_HOURS:
            continue
        if bill["unsold"]:
            unsold.append((offset, 0.5 ** (offset / USUAL_HALF_LIFE)))
            continue
        other = bill["other"] * 24.0 / bill["other_n"] if bill["other_n"] >= USUAL_MIN_HOURS else None
        samples.append((date, bill["cost"] * 24.0 / bill["n"], other, 0.5 ** (offset / USUAL_HALF_LIFE)))
    while unsold and sum(weight for _, weight in unsold) > UNSOLD_SHARE * (sum(weight for _, weight in unsold) + sum(row[3] for row in samples)):
        reach = unsold.pop()[0]
        samples = [row for row in samples if (today - row[0]).days < reach]
    return samples


def usual_day(bills: dict[datetime.date, dict], today: datetime.date, minimum: int = USUAL_MIN_DAYS) -> Usual | None:
    """The usual cost of a day from the last USUAL_DAYS days (clean_bill()), the newest with the most weight. None with fewer than
    minimum whole days. A day of holiday or extra consumption ("odd") is not usual.

    A day with a sale that is lost ("unsold": no sell price, or a charger that is not known) is not one either. When such days have more
    than UNSOLD_SHARE of the weight, only the days since them count, and with too few of those there is no usual day."""
    samples = _samples(bills, today)
    if len(samples) < max(minimum, 1):
        return None

    def mean(rows: list, index: int) -> float:
        return sum(row[index] * row[3] for row in rows) / sum(row[3] for row in rows)

    weekend = [row for row in samples if row[0].weekday() >= 5]
    weekday = [row for row in samples if row[0].weekday() < 5]
    if min(len(weekend), len(weekday)) >= CLASS_MIN_DAYS:
        means = mean(weekday, 1), mean(weekend, 1)
    else:
        means = (mean(samples, 1),) * 2
    left = {row[0]: row[1] - means[row[0].weekday() >= 5] for row in samples}
    weights = [row[3] for row in samples]
    total = sum(weights)
    weight_days = total * total / sum(weight * weight for weight in weights)
    # (the mean is made from the same days, so the spread around it is a little too small)
    variance = sum(row[3] * left[row[0]] ** 2 for row in samples) / total * weight_days / max(weight_days - 1.0, 1.0)
    pairs = [(value, left[date + datetime.timedelta(days=1)]) for date, value in left.items() if date + datetime.timedelta(days=1) in left]
    correlation = sum(a * b for a, b in pairs) / len(pairs) / variance if pairs and variance > 1e-9 else 0.0
    lowest, highest = CORRELATION_LIMITS
    ages = [(today - row[0]).days for row in samples]
    age = sum(days * weight for days, weight in zip(ages, weights)) / total
    slope = sum(weight * (age - days) * left[row[0]] for days, weight, row in zip(ages, weights, samples)) / max(
        sum(weight * (age - days) ** 2 for days, weight in zip(ages, weights)), 1e-9
    )
    others = [row for row in samples if row[2] is not None]
    return Usual(
        len(samples), means[0], means[1], mean(others, 2) if len(others) >= min(USUAL_MIN_DAYS, len(samples)) else None, variance, min(max(correlation + CORRELATION_ADDED, lowest), highest),
        weight_days, slope, age,
    )


def month_bill(
    bills: dict[datetime.date, dict], plan: dict[datetime.datetime, float], now: datetime.datetime,
    day_hours: Callable[[datetime.date], int], fixed: float = 0.0, month: datetime.date | None = None,
) -> dict:
    """The bill of the month (any date in it; the month of now without one: at its last hour end now is already in the next).

    bills: clean_bill() per date. plan: hour start (naive local) -> grid cost of the plan's hours without a recording. now: the start
    of the first hour that is not recorded and not over (naive local). day_hours: the hours of a local day (23, 24 or 25).

    {"cost": None when it can't be told, "reason", "so_far", "planned", "estimated", "low", "high", "average_price", "hours_known",
    "hours_planned", "hours_estimated", "hours_missing" (the part of the estimated hours that is over), "usual_days", "unsold_days" (whole days that only lack a sell price)}
    """
    today = now.date()
    usual = usual_day(bills, today)
    if usual is not None and usual.other is None:
        plan = {}  # the plan's hours lack a part nobody knows: a usual day has it
    so_far = planned = estimated = paid = bought = 0.0
    known_hours = planned_hours = estimated_hours = missing_hours = 0.0
    priced = True
    date = first = (month or today).replace(day=1)
    while date.month == first.month:
        hours = day_hours(date)
        over = hours if date < today else 0
        if date == today:
            # (the hours of the day that are still to come have their own names, so the hour a clock change takes or gives is behind)
            # (before the clocks go forward that is one hour short: the hours recorded today are over)
            over = max(hours - (24 - now.hour), min(bills[date]["n"], now.hour) if date in bills else 0, 0) if now.hour else 0
        bill = bills.get(date) if date <= today else None
        known = min(bill["n"], over) if bill else 0.0
        if bill and known:
            so_far += bill["cost"]
            if bill["bought"] is None:
                priced = False
            else:
                paid += bill["paid"]
                bought += bill["bought"]
        ahead = [cost for hour, cost in plan.items() if hour.date() == date and hour >= now] if date >= today else []
        in_plan = min(len(ahead), hours - over)
        if usual is not None and usual.other is not None:
            planned += usual.other * in_plan / 24.0
        planned += sum(ahead)
        missing = over - known
        rest = hours - over - in_plan
        if usual is not None:
            estimated += usual.of(date) * (missing + rest) / 24.0
        known_hours += known
        planned_hours += in_plan
        missing_hours += missing
        estimated_hours += missing + rest
        date += datetime.timedelta(days=1)
    result = {
        "cost": None, "reason": None, "so_far": so_far, "planned": planned, "estimated": estimated, "low": None, "high": None,
        "average_price": paid / bought if priced and bought >= AVERAGE_MIN_KWH else None,
        "hours_known": known_hours, "hours_planned": planned_hours, "hours_estimated": estimated_hours, "hours_missing": missing_hours,
        "usual_days": usual.days if usual else _whole_days(bills, today), "unsold_days": _whole_days(bills, today, unsold=True),
    }
    if usual is None:
        # (also with a plan to the end of the month: what the consumers outside the plan cost is not known either)
        result.update(planned=None, estimated=None)
        priced = {date: {**bill, "n": bill["n"] + bill["unsold"], "unsold": 0.0} if bill["unsold"] > bill["own_lost"] else bill for date, bill in bills.items()}
        if result["unsold_days"] and len(_samples(priced, today)) >= USUAL_MIN_DAYS:
            return {**result, "reason": NO_SELL_PRICE}  # (with the prices there would be enough days)
        return {**result, "reason": TOO_FEW_DAYS, "usual_days": len(_samples(bills, today))}
    cost = so_far + planned + estimated + fixed
    spread = _spread(usual, estimated_hours / 24.0, planned_hours / 24.0)
    return {**result, "cost": cost, "low": cost - RANGE_Z * spread, "high": cost + RANGE_Z * spread}


def _whole_days(bills: dict[datetime.date, dict], today: datetime.date, unsold: bool = False) -> int:
    """The days the usual cost could be made from. unsold: those that only lack the price of what they sold instead."""
    first = today - datetime.timedelta(days=USUAL_DAYS)
    return sum(
        1 for date, bill in bills.items()
        if first <= date < today and not bill["odd"] and bill["n"] + bill["unsold"] >= USUAL_MIN_HOURS
        and (bill["unsold"] > bill["own_lost"] if unsold else not bill["unsold"])
    )


def _spread(usual: Usual, estimated: float, planned: float) -> float:
    """How far (one standard deviation) the bill may be from the estimate: the days themselves, and the usual cost made from few days."""
    together = (1.0 + usual.correlation) / (1.0 - usual.correlation)
    days = estimated * together + planned * PLANNED_SPREAD ** 2
    drift = DRIFT_SHARE * usual.slope * (usual.age + planned + estimated / 2.0) * estimated
    return math.sqrt(usual.variance * (days + estimated ** 2 * together / usual.weight_days) + drift ** 2)
