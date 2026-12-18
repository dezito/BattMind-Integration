"""The planned cost and energy of a flexible load with a power, in real time, from its planned runs (outside the planner).

The planner (utils/flexible.py) counts a priced repeated autumn hour once, as one hour of its price key, while a run that goes
through it lasts two real hours. So these figures are not read from the planner's cost_index or planned_seconds: every real minute
of the remaining runs is priced with the price of its wall-clock minute (a repeated hour has one price for both passes), and the
time is the real time. The plan itself does not change. Pure: no Home Assistant imports.
"""
from __future__ import annotations

import bisect
import datetime
import math
from collections.abc import Iterable, Sequence

from .flexible import PriceSlot

_UTC = datetime.timezone.utc


def planned_figures(
    runs: Iterable[tuple[datetime.datetime, datetime.datetime]],
    slots: Sequence[PriceSlot],
    power_kw: float | None,
    tz: datetime.tzinfo,
    now: datetime.datetime,
) -> tuple[float | None, float | None]:
    """(cost, energy) of the runs from `now` on: cost = power x the sum of price x hours (in the price currency), energy = power x
    the hours (kWh). The runs are (start, end) aware datetimes in any zone; a run in progress counts from `now`. The slots are the
    price keys: naive local starts and ends, one per key (a repeated hour has one key, whose price is paid for both passes).

    (None, None) when there is no power, no price at all, or a minute of the remaining runs has no price: a missing price is never a
    favourable number. No remaining run gives (0.0, 0.0)."""
    if power_kw is None or not math.isfinite(power_kw) or power_kw <= 0 or not slots:
        return None, None
    ordered = sorted(slots, key=lambda slot: slot.start)
    starts = [slot.start for slot in ordered]
    floor = now.astimezone(_UTC)
    hours = 0.0
    cost = 0.0
    for start, end in runs:
        moment = max(start.astimezone(_UTC), floor)
        stop = end.astimezone(_UTC)
        while moment < stop:
            local = moment.astimezone(tz).replace(tzinfo=None, fold=0)  # the wall clock of this real minute: both passes share a key
            index = bisect.bisect_right(starts, local) - 1
            if index < 0 or local >= ordered[index].end or ordered[index].price is None:
                return None, None
            # a piece up to the next whole minute: the price keys start and end on whole minutes of the wall clock
            next_minute = moment.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
            step_end = min(stop, next_minute)
            piece = (step_end - moment).total_seconds() / 3600
            hours += piece
            cost += ordered[index].price * piece
            moment = step_end
    return power_kw * cost, power_kw * hours
