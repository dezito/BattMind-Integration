"""The hours the user decides about grid charging in: the quiet hours and the hours chosen one by one. Pure, no Home Assistant.

One decision, hour_decision(), is what the rules, the optimiser and the live control all ask, so the battery never does something
else than the plan says. In the order of priority (decided with the user):

 1. The main fuse, the battery's limits and the temperature stop: not decided here, they always hold.
 2. Storm preparation: it may charge in any hour it needs (engine/grid_hours.py releases the hour for it).
 3. The user's choice for one hour: CHARGE or NO_CHARGE.
 4. The quiet hours. A battery level target may have the ones it needs, with the switch quiet_hours_charge_when_needed.
 5. Everything else.

The quiet hours are whole clock hours, because the plan has one action per hour: an hour the times touch is quiet. They are the
clock's, so both of the repeated hours in the autumn are quiet, and the hour that is missing in the spring is nothing.

A choice belongs to one real hour and is kept as the UTC time that hour begins. The plan has one place for the repeated hour in the
autumn, so it holds the choice of the first of the two until that one is over, and then that of the second.
"""
from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any

HOUR = datetime.timedelta(hours=1)
UTC = datetime.timezone.utc

# what the user can choose for an hour (the values of the action choose_hours and of the select)
CHARGE = "charge"
NO_CHARGE = "no_charge"
AUTOMATIC = "automatic"  # no choice: the plan decides
STORED_CHOICES = (CHARGE, NO_CHARGE)
CHOICES = (CHARGE, NO_CHARGE, AUTOMATIC)

# what hour_decision() says about grid charging in an hour
FREE = "free"  # the plan decides
FORCED = "forced"  # the user wants it
SKIPPED = "skipped"  # the user does not want it
QUIET = "quiet"  # a quiet hour
CLOSED = (SKIPPED, QUIET)


def parse_clock(value: Any) -> datetime.time | None:
    """A time of day ("HH:MM", also with seconds), None when it is none."""
    if isinstance(value, datetime.time):
        return value.replace(second=0, microsecond=0, tzinfo=None)
    try:
        return datetime.time.fromisoformat(str(value).strip()).replace(second=0, microsecond=0, tzinfo=None)
    except ValueError:
        return None


def quiet_clock_hours(start: Any, end: Any) -> frozenset[int]:
    """The clock hours (0-23) from start to end, also over midnight. Empty when they are the same time, or when one is no time.

    An hour the times only touch counts in full. Never every hour of the day: the hour the quiet time ends in
    stays open then."""
    first, last = parse_clock(start), parse_clock(end)
    if first is None or last is None or first == last:
        return frozenset()
    begin, stop = first.hour * 60 + first.minute, last.hour * 60 + last.minute
    if stop < begin:
        stop += 24 * 60
    hours = frozenset(hour % 24 for hour in range(begin // 60, (stop + 59) // 60))
    return hours - {last.hour} if len(hours) == 24 else hours


def hour_decision(hour: datetime.datetime, quiet: frozenset[int], choices: Mapping[datetime.datetime, str]) -> str:
    """What the user has decided about grid charging in a plan hour (naive local start of the hour): FREE, FORCED, SKIPPED or QUIET."""
    choice = choices.get(hour)
    if choice == CHARGE:
        return FORCED
    if choice == NO_CHARGE:
        return SKIPPED
    return QUIET if hour.hour in quiet else FREE


def hour_start(moment: datetime.datetime, tz) -> datetime.datetime:
    """The UTC time the local clock hour of an aware moment begins."""
    return moment.astimezone(tz).replace(minute=0, second=0, microsecond=0).astimezone(UTC)


def local_hour(start: datetime.datetime, tz) -> datetime.datetime:
    """The plan hour (naive local) of an hour that begins at a UTC time."""
    return start.astimezone(tz).replace(tzinfo=None, fold=0)


def following_hours(start: datetime.datetime, count: int) -> list[datetime.datetime]:
    """The UTC starts of `count` real hours in a row from an hour's start (over a change of the clock too)."""
    return [start + HOUR * index for index in range(count)]


def read_choices(data: Any) -> dict[datetime.datetime, str]:
    """The stored choices {ISO time in UTC: choice}. What is not a known choice for an hour is left out, never guessed."""
    choices = {}
    for key, choice in (data.items() if isinstance(data, Mapping) else ()):
        if choice not in STORED_CHOICES or not isinstance(key, str):
            continue
        try:
            start = datetime.datetime.fromisoformat(key)
        except ValueError:
            continue
        if start.tzinfo is not None:
            choices[start.astimezone(UTC)] = choice
    return dict(sorted(choices.items()))


def write_choices(choices: Mapping[datetime.datetime, str]) -> dict[str, str]:
    return {start.isoformat(): choice for start, choice in sorted(choices.items())}


def current_choices(choices: Mapping[datetime.datetime, str], now: datetime.datetime) -> dict[datetime.datetime, str]:
    """The choices whose hour is not over."""
    return {start: choice for start, choice in sorted(choices.items()) if start + HOUR > now}


def plan_choices(choices: Mapping[datetime.datetime, str], now: datetime.datetime, tz) -> dict[datetime.datetime, str]:
    """{plan hour (naive local): choice} of the choices whose hour is not over."""
    result = {}
    for start, choice in current_choices(choices, now).items():
        hour = local_hour(start, tz)
        first = hour.replace(tzinfo=tz, fold=0).astimezone(UTC)
        if start != first and first + HOUR > now:
            continue  # the second of the repeated hours: the plan's hour is the first one until that is over
        result[hour] = choice
    return result


# what a closed hour can be released for (engine/grid_hours.py)
FOR_STORM = "storm"
FOR_TARGET = "target"


def may_charge(decision: str, needs: tuple[str, ...] = ()) -> bool:
    """Whether the battery may charge from the grid in an hour with this decision. needs: what the plan has released the hour for.

    Storm preparation goes before everything the user has decided, the battery level target only before the quiet hours."""
    if decision == QUIET:
        return bool(needs)
    if decision == SKIPPED:
        return FOR_STORM in needs
    return True


def clock_text(start: datetime.datetime, tz) -> str:
    """The local time of an hour as it is shown and chosen ("31/12 14:00"), with the UTC offset in the repeated hour of the autumn."""
    local = start.astimezone(tz)
    text = local.strftime("%d/%m %H:%M")
    if local.replace(fold=0).utcoffset() == local.replace(fold=1).utcoffset():
        return text
    offset = local.strftime("%z")
    return f"{text} ({offset[:3]}:{offset[3:5]})"
