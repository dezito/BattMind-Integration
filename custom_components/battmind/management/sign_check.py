"""Does the sign of the battery power still fit the battery level? (the health checks battery_sign_wrong and
battery_power_unsigned, health_checks.py)

Pure. The config flow suggests the sign once (flow/detection.py); an inverter's firmware, another integration or a changed
template can turn it round later. The same rule is used here, on the whole clock hours before now: in a clear hour the level moves
at least MIN_SOC_MOVE percentage points while the battery flows, nearly all of it the same way against the power.

One hour is not enough: a level that is calibrated jumps, and a slow level lags behind a switch-over. So the newest clear hours
must agree without an exception, and a wrong sign needs hours in which the level rose AND hours in which it fell: a power sensor
without a sign, or one that stands still, is right in one direction and is not called wrong.

A sensor without a sign (it shows the same sign, or 0 W, while the level rises and while it falls) is a finding of its own, because turning
the setting round does not help it (the health check battery_power_unsigned).
"""
from __future__ import annotations

from ..flow.detection import ACTIVE_W, BIN_SECONDS, MIN_SOC_MOVE, Bins, Rows, _bins, _invert

LOOKBACK_HOURS = 48  # what the coordinator's buffers keep
WRONG_HOURS = 3  # the newest clear hours that must all say that the sign is wrong, both directions among them
RIGHT_HOURS = 2  # the newest clear hours that must all say that it is right
UNSIGNED_HOURS = 2  # the clear hours in each direction in which the power must have shown the same sign
SILENT_W = 20.0  # below this the sensor shows no power at all (a sensor for the charging only shows 0 W while it discharges)
SIGNED, DOUBTED, UNSIGNED = 0, 1, 2


def _rose(bins: Bins) -> bool:
    """Whether the level rose in the hour, over the same minutes _invert() judged: only while the battery flows."""
    return sum(
        after[2] - before[2] for before, after in zip(bins, bins[1:])
        if before is not None and after is not None and abs(before[1] + after[1]) / 2 >= ACTIVE_W
    ) > 0


def _silent(bins: Bins) -> bool | None:
    """Whether the level rose in an hour in which it moved while the sensor showed no power at all; None when that did not happen."""
    if not all(item is not None and abs(item[1]) < SILENT_W for item in bins):
        return None
    moved = bins[-1][2] - bins[0][2]
    return moved > 0 if abs(moved) >= MIN_SOC_MOVE else None


def judge_sign(power: Rows, level: Rows, end: float, factor: float, positive_is_charging: bool) -> tuple[bool | None, int | None]:
    """(the sign of the setting is wrong, whether the sensor has a sign: SIGNED, DOUBTED or UNSIGNED), None for what the last
    LOOKBACK_HOURS can't tell.

    power: (timestamp, number or None) as the sensor shows it, factor: its unit to W; level: the same in %; end: now (UTC seconds)."""
    if not power or not level:
        return None, None
    watts: Rows = [(stamp, None if value is None else value * factor) for stamp, value in power]
    end -= end % 3600  # whole clock hours: the same hours at every check, whenever Home Assistant was started
    bins = _bins(watts, watts, level, end, LOOKBACK_HOURS)
    per_hour = 3600 // BIN_SECONDS
    # the clear hours, the newest first: (positive power was charging, None when it showed no power; the level rose)
    hours: list[tuple[bool | None, bool]] = []
    for last in range(len(bins), 0, -per_hour):
        hour = bins[last - per_hour : last]
        found = _invert(hour)
        if found.value is not None:
            hours.append((found.value, _rose(hour)))
        elif (rose := _silent(hour)) is not None:
            hours.append((None, rose))
    wrong = _wrong([(charging, rose) for charging, rose in hours if charging is not None], positive_is_charging)
    # a sign that is wrong in both directions is a sign
    return wrong, SIGNED if wrong else _unsigned(hours, positive_is_charging)


def _wrong(hours: list[tuple[bool, bool]], positive_is_charging: bool) -> bool | None:
    if not hours:
        return None
    newest = hours[0][0]
    rising: set[bool] = set()
    for count, (charging, rose) in enumerate(hours, 1):
        if charging is not newest:
            return None  # the hours contradict each other before there were enough of them
        rising.add(rose)
        if newest is positive_is_charging:
            if count >= RIGHT_HOURS:
                return False
        elif count >= WRONG_HOURS and len(rising) == 2:
            return True
    return None


def _unsigned(hours: list[tuple[bool | None, bool]], positive_is_charging: bool) -> int | None:
    """Judged on the newest hours that show one sign of the power (or none).

    DOUBTED: the level rose in UNSIGNED_HOURS of them and fell in as many. That is also what a sign looks like that was turned round
    once between the two, so it is UNSIGNED only when the direction changed twice. SIGNED: a switch-over of the battery turned
    the sign, as the setting says, and nothing since contradicts it. Older hours never clear a doubt while the newest
    ones hold both directions: the sensor may have lost its sign."""
    signs = [None if charging is None else charging is rose for charging, rose in hours]  # the power was positive
    newest = next((sign for sign in signs if sign is not None), None)
    same = next((index for index, sign in enumerate(signs) if sign is not None and sign is not newest), len(signs))
    run = [rose for _, rose in hours[:same]]
    rises = sum(run)
    if min(rises, same - rises) >= UNSIGNED_HOURS:
        return UNSIGNED if sum(after is not before for before, after in zip(run, run[1:])) >= 2 else DOUBTED
    if same < len(signs) and rises in (0, same) and all(c is None or c is positive_is_charging for c, _ in hours[:same]):
        return SIGNED
    return None
