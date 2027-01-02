"""The pure rules of the caution with the solar forecast (switch solar_forecast_caution, engine/solar_caution.py).

Decided with the user: off by default; the further ahead, the more cautious. What is left of today's sun is nearly unchanged, tomorrow is
about halfway to the cautious figure and the days after count on the cautious figure.

 * How far ahead is the real time from now to the start of the hour, not the calendar day: the deduction grows evenly to its full size
   CAUTION_FULL_HOURS ahead. By calendar day it would all but disappear at midnight, just before the cheap night hours in which the
   battery is charged for the next day.
 * The cautious figure of an hour is the integration's own low estimate (Solcast: pv_estimate10, the sun it expects to be exceeded 9
   times out of 10). An integration without one, and an hour whose low estimate can't be used (missing, no number, negative, or above the
   estimate itself), gets CAUTION_DEDUCTION off at full size: an unusable low estimate is never read as "no deduction".
 * Together with the correction with measured production (utils/solar_correction.py) the same thing is not deducted twice. The 14 day
   factor says how far off the integration usually is: the caution is taken from the forecast corrected with it, because a low
   estimate is off by as much. When the last days gave clearly less, the lower factor of those days and the caution guard against the
   same thing (the sun gives less than the forecast right now), so only the larger of the two deductions counts.
"""
from __future__ import annotations

import datetime

from .solar_correction import SOLAR_CORRECTION_HIGH, SOLAR_CORRECTION_LOW, _number

# Chosen from a simulation with invented weather (the optimiser replanned every third hour, see docs/how-it-works.md): at 24 hours the
# caution cost about three times as much with a right forecast as at 48, 72 was not clearly cheaper, and none gave a measurable saving.
# The weather was not real, so this says what the caution costs compared with other choices, not what it gives
CAUTION_FULL_HOURS = 48.0
# the part taken off at full size without a low estimate: about what the low estimate took off in the same simulation (36-48 %)
CAUTION_DEDUCTION = 0.4


def caution_weight(now: datetime.datetime, hour: datetime.datetime, tz: datetime.tzinfo | None) -> float:
    """How much of the deduction counts in the hour that starts at `hour` (naive local): 0.0 now, 1.0 from CAUTION_FULL_HOURS ahead.

    Counted in real time, so a day of 23 or 25 hours is not an hour off. Without a time zone the clock is used as it is."""
    if tz is not None:
        now, hour = (moment.replace(tzinfo=tz).astimezone(datetime.UTC) for moment in (now, hour))
    return min(max((hour - now).total_seconds() / 3600.0 / CAUTION_FULL_HOURS, 0.0), 1.0)


def caution_share(estimate, estimate10, weight: float) -> float:
    """The part of an hour's production the plan counts on (0..1): the low estimate over the estimate, by weight."""
    normal, low = _number(estimate), _number(estimate10)
    usable = normal is not None and normal > 0.0 and low is not None and 0.0 <= low <= normal
    return 1.0 - weight * (1.0 - low / normal if usable else CAUTION_DEDUCTION)


def long_factor(correction: dict | None) -> float:
    """The 14 day factor of the solar correction, also when the plan uses the lower one of the last days (solar_factor()); 1.0
    without a correction."""
    if not correction or correction.get("status") != "ok":
        return 1.0
    if correction.get("basis") != "recent":
        return correction["factor"]
    return min(max(correction["measured_kwh"] / correction["raw_kwh"], SOLAR_CORRECTION_LOW), SOLAR_CORRECTION_HIGH)


def cautious_factor(factor: float, factor_14_days: float, share: float) -> float:
    """What the integration's forecast is multiplied by: never more than the factor without the caution."""
    return min(factor, factor_14_days * share)


def cautious_net(surplus_kwh: float, consumption_kwh: float, share: float) -> float:
    """The surplus of an hour with the caution: the share is of the production, and the house takes its use of it first. Below 0 the
    cautious sun is that much short of the house's use: the sun still covers the rest of it.

    A surplus of 0 is read as a production of exactly the house's use, as the plan without the caution does when the other source of
    the hour (the forecast integration or the weather history) has a surplus: the caution is a deduction from what the plan
    would count on, so without a deduction it is that plan."""
    return surplus_kwh if share >= 1.0 else (surplus_kwh + consumption_kwh) * share - consumption_kwh
