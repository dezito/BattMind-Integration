"""The sell price against the buy price over the real hours of one day: the check behind the repair sell_price_near_buy.

Usually the sell price is much lower than the buy price (the tariffs and taxes are paid on the buy side only). A sell
price that is almost the buy price usually means the wrong sensor, or a buy price without its tariffs. Some setups do have
it (net metering, fixed equal tariffs), so this is only information: it never changes a price or the plan.

Only real prices count: a forecast, a corrected price ("<provider>:corrected") or a price a provider did not read is not
judged. An hour is judged only when both prices are real and above the floor (negative and near-zero prices say nothing
about the spread). Hours are averaged over their intervals, as the rest of the planner does.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Mapping

from collections import Counter

# a sell price of at least this share of the buy price counts as "near" (the repair's wording says 95 %)
NEAR_SHARE = 0.95
# real hours that must be judged before there is a verdict at all: a nearly complete day (a day of 23 or 25 hours has 20 or more
# of them before the evening is over); fewer say nothing, and the repair stays as it is
MIN_HOURS = 20
# the share of the judged hours that must be near before the repair is raised
MIN_NEAR_SHARE = 0.9
# at most this share near clears the repair. Between the two shares there is no verdict (hysteresis): a day that is
# borderline does not switch the repair on and off, and the Ignore the user chose is kept
CLEAR_SHARE = 0.5
# kroner per kWh, scaled to the price currency by the caller: prices at or below it are not judged
FLOOR_KR = 0.1


def _hourly(prices: Mapping[datetime.datetime, object], sources: Mapping[datetime.datetime, object], day: datetime.date,
            now: datetime.datetime) -> dict[datetime.datetime, float]:
    """The average real price of every complete hour of the day that has started (naive local time, as the price dicts hold
    them). An hour is complete when it has as many price entries as the most common hour of the day (one for an hourly price,
    four for quarter hours), so a gap in the prices, or a price a provider did not read, leaves the hour out."""
    by_hour: dict[datetime.datetime, list[float]] = {}
    for timestamp, price in prices.items():
        if timestamp.date() != day or timestamp > now or not str(sources.get(timestamp, "")).endswith(":real"):
            continue
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price):
            continue
        by_hour.setdefault(timestamp.replace(minute=0, second=0, microsecond=0), []).append(float(price))
    if not by_hour:
        return {}
    full = Counter(len(values) for values in by_hour.values()).most_common(1)[0][0]
    return {hour: sum(values) / len(values) for hour, values in by_hour.items() if len(values) == full}


def near_buy_hours(
    buy: Mapping[datetime.datetime, object], sell: Mapping[datetime.datetime, object],
    buy_sources: Mapping[datetime.datetime, object], sell_sources: Mapping[datetime.datetime, object],
    now: datetime.datetime, floor: float,
) -> tuple[int, int] | None:
    """(judged hours, near hours) of today's real prices up to now, or None while there are fewer than MIN_HOURS judged hours
    (no verdict: a repair stays as it is)."""
    day = now.date()
    buy_hours = _hourly(buy, buy_sources, day, now)
    sell_hours = _hourly(sell, sell_sources, day, now)
    judged = [hour for hour in buy_hours if hour in sell_hours and buy_hours[hour] > floor and sell_hours[hour] > floor]
    if len(judged) < MIN_HOURS:
        return None
    near = sum(1 for hour in judged if sell_hours[hour] >= NEAR_SHARE * buy_hours[hour])
    return len(judged), near


def is_near_buy(judged: int, near: int) -> bool | None:
    """The repair's verdict: True (most judged hours have a sell price near the buy price), False (clearly not: at most
    CLEAR_SHARE of them near, or nothing to judge by the configuration, judged 0: a removed sell sensor clears the repair),
    or None (too few judged hours, or a share in between: no verdict, the repair stays)."""
    if judged == 0:
        return False
    if judged < MIN_HOURS:
        return None
    share = near / judged
    if share >= MIN_NEAR_SHARE:
        return True
    if share <= CLEAR_SHARE:
        return False
    return None
