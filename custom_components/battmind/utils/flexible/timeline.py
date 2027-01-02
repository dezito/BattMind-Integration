"""The window in real time, and the price slots inside it as segments."""
from __future__ import annotations

import datetime
import math
from typing import Sequence

from .models import _UTC, FlexibleSettings, PriceSlot, _Segment

# the cost key of the optimizer is an integer (price x seconds x COST_SCALE / 3600), so equal prices give exactly equal
# costs and the earliest plan wins ties deterministically (float sums in another order could differ in the last bit)
COST_SCALE = 1_000_000_000


# ---------------------------------------------------------------------- #
# Window and input helpers
# ---------------------------------------------------------------------- #


def _window_on(day: datetime.date, window_start: datetime.time, window_end: datetime.time) -> tuple[datetime.datetime, datetime.datetime]:
    """The window instance that starts on `day` (date arithmetic only: no 24-hour timedelta)."""
    start = datetime.datetime.combine(day, window_start)
    end_day = day + datetime.timedelta(days=1) if window_end <= window_start else day
    return start, datetime.datetime.combine(end_day, window_end)


def current_window(now: datetime.datetime, window_start: datetime.time, window_end: datetime.time) -> tuple[datetime.datetime, datetime.datetime]:
    """The window instance that contains `now` (start <= now < end), else the next one to start.

    A window that crosses midnight (end <= start) belongs to the day it starts; equal times give a window of one calendar
    day from window_start. `now == window_end` is outside (the next instance is returned)."""
    day = now.date()
    for candidate in (day - datetime.timedelta(days=1), day):
        start, end = _window_on(candidate, window_start, window_end)
        if start <= now < end:
            return start, end
    for candidate in (day, day + datetime.timedelta(days=1)):
        start, end = _window_on(candidate, window_start, window_end)
        if start > now:
            return start, end
    return _window_on(day + datetime.timedelta(days=2), window_start, window_end)  # not reached for valid times


def real_time(local: datetime.datetime, tz: datetime.tzinfo) -> datetime.datetime:
    """A naive local wall-clock time (a window edge) as a real moment in UTC: the first of the two moments of a time of the
    repeated autumn hour, and for a time of the missing spring hour the moment the clock jumps over it (an edge at 02:30 on
    the spring day is the jump at 03:00, not 03:30). Every other time is simply converted."""
    first = local.replace(tzinfo=tz, fold=0).astimezone(_UTC)
    if first.astimezone(tz).replace(tzinfo=None) == local:
        return first
    second = local.replace(tzinfo=tz, fold=1).astimezone(_UTC)
    low, high = min(first, second), max(first, second)
    # the jump lies between: the first whole second whose wall-clock time is at `local` or later (the time zone database
    # changes on whole seconds)
    below, above = 0, int(math.ceil((high - low).total_seconds()))
    while above - below > 1:
        middle = (below + above) // 2
        if (low + datetime.timedelta(seconds=middle)).astimezone(tz).replace(tzinfo=None) >= local:
            above = middle
        else:
            below = middle
    return low + datetime.timedelta(seconds=above)


def offset_change(start: datetime.datetime, end: datetime.datetime, tz: datetime.tzinfo) -> datetime.datetime | None:
    """The first change of the UTC offset of `tz` after the aware moment `start`, up to `end` (a daylight saving change), else
    None. On whole seconds, like the time zone database."""
    offset = start.astimezone(tz).utcoffset()
    if end <= start or end.astimezone(tz).utcoffset() == offset:
        return None
    low, high = start, end
    while high - low > datetime.timedelta(milliseconds=1):
        middle = low + (high - low) / 2
        if middle.astimezone(tz).utcoffset() == offset:
            low = middle
        else:
            high = middle
    whole = high.replace(microsecond=0)
    return whole if whole > start and whole.astimezone(tz).utcoffset() != offset else high


def window_instance(now: datetime.datetime, window_start: datetime.time, window_end: datetime.time,
                    tz: datetime.tzinfo) -> tuple[datetime.datetime, datetime.datetime]:
    """The window instance (naive local bounds) going on at the aware moment `now` in REAL time, real_time(start) <= now <
    real_time(end), else the next one to start. Unlike current_window() the wall clock going back in the autumn can't take it
    back to an instance that has ended; an instance that lies wholly in the missing spring hour is no time and is skipped."""
    day = now.astimezone(tz).date()
    for offset in (-1, 0, 1, 2):
        start, end = _window_on(day + datetime.timedelta(days=offset), window_start, window_end)
        real_start, real_end = real_time(start, tz), real_time(end, tz)
        if now < real_end and real_start < real_end:
            return start, end
    return _window_on(day + datetime.timedelta(days=3), window_start, window_end)  # not reached for valid times


def _number(value) -> float | None:
    """A finite float, else None (bools and non-numbers are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _local(value, tz: datetime.tzinfo | None) -> datetime.datetime | None:
    """A naive local datetime, else None. An aware value is converted to `tz` when given, else its own wall time is kept."""
    if not isinstance(value, datetime.datetime):
        return None
    if value.tzinfo is not None:
        if tz is not None:
            value = value.astimezone(tz)
        value = value.replace(tzinfo=None)
    return value.replace(fold=0)  # a wall-clock time: the pass of the repeated autumn hour is not kept in it


def _real_seconds(start: datetime.datetime, end: datetime.datetime, tz: datetime.tzinfo | None) -> float:
    """Real seconds between two naive local times: through UTC when the zone is known (real_time(): the missing spring hour is the
    moment the clock jumps, so a stretch inside it is 0 seconds)."""
    if tz is None:
        return (end - start).total_seconds()
    return (real_time(end, tz) - real_time(start, tz)).total_seconds()


def _piece_end(start: datetime.datetime, end: datetime.datetime, start_real: datetime.datetime, tz: datetime.tzinfo,
               to_change: bool = False) -> datetime.datetime:
    """The real moment (aware UTC) at which the naive stretch [start, end) ends, when it starts at the real moment `start_real`.

    With the autumn change (the wall clock going back) within two days ahead, a stretch that starts in the first pass is read in the
    first pass, so its wall-clock end 03:00 is the change itself (the stretch is 40 minutes from 02:20 CEST, not 100), and a stretch
    that reaches past the first pass continues in the second pass, from the change on. Otherwise it is the first real moment of
    `end` at or after `start_real` (the second pass of a repeated time when the first is before it); the missing spring hour is
    the moment the clock jumps. Only a forced stretch that ends at the lock's end (`to_change`) and that ends at the first pass's
    end is read as ending at the change itself: any other stretch that reaches the first pass's end runs on into the second
    pass, so the next stretch starts where the second pass is still to come."""
    before = start_real.astimezone(tz).utcoffset()
    change = offset_change(start_real, start_real + datetime.timedelta(days=2), tz)
    if change is not None and change.astimezone(tz).utcoffset() < before:
        after = change.astimezone(tz).utcoffset()
        first_end = (change + before).replace(tzinfo=None)  # the wall-clock end of the first pass
        if end < first_end or (to_change and end == first_end):
            return start_real + (end - start)
        return (end - after).replace(tzinfo=_UTC)
    first = real_time(end, tz)
    if first >= start_real:
        return first
    second = end.replace(tzinfo=tz, fold=1).astimezone(_UTC)
    if second >= start_real and second.astimezone(tz).replace(tzinfo=None) == end:
        return second
    return start_real  # no time at all after the start


def _add_real(moment: datetime.datetime, seconds: float, tz: datetime.tzinfo | None) -> datetime.datetime:
    """moment plus real seconds, as a naive local time (added in UTC when the zone is known)."""
    if tz is None:
        return moment + datetime.timedelta(seconds=seconds)
    aware = moment.replace(tzinfo=tz).astimezone(_UTC) + datetime.timedelta(seconds=seconds)
    return aware.astimezone(tz).replace(tzinfo=None)


def settings_errors(settings: FlexibleSettings) -> tuple[str, ...]:
    """Reason codes for settings that cannot be planned (empty when valid). For the config flow; plan_flexible() returns
    status invalid_settings with the first code instead of raising."""
    errors: list[str] = []
    hours = _number(getattr(settings, "hours", None))
    if hours is None or hours <= 0 or hours > 24:
        errors.append("invalid_hours")
    for name in ("window_start", "window_end"):
        value = getattr(settings, name, None)
        if not isinstance(value, datetime.time) or value.tzinfo is not None:
            errors.append("invalid_window")
            break
    min_run = _number(getattr(settings, "min_run_minutes", None))
    if min_run is None or min_run < 0:
        errors.append("invalid_min_run")
    max_starts = getattr(settings, "max_starts", None)
    if isinstance(max_starts, bool) or not isinstance(max_starts, int) or max_starts < 0:
        errors.append("invalid_max_starts")
    return tuple(errors)


def _clean_slots(slots: Sequence[PriceSlot] | None, tz: datetime.tzinfo | None) -> list[tuple[datetime.datetime, datetime.datetime, float | None]]:
    """Sorted slots without overlaps. The earlier start wins an overlap, and of equal starts the first given (also when its
    price is None: an unpriced duplicate is never replaced by a guess); a later slot keeps only its part after the slots
    before it. Slots without valid times or with end <= start are dropped."""
    items = []
    for order, slot in enumerate(slots or ()):
        start = _local(getattr(slot, "start", None), tz)
        end = _local(getattr(slot, "end", None), tz)
        if start is None or end is None or end <= start:
            continue
        items.append((start, order, end, _number(getattr(slot, "price", None))))
    items.sort(key=lambda item: (item[0], item[1]))
    cleaned: list[tuple[datetime.datetime, datetime.datetime, float | None]] = []
    last_end: datetime.datetime | None = None
    for start, _order, end, price in items:
        if last_end is not None and start < last_end:
            if end <= last_end:
                continue
            start = last_end
        cleaned.append((start, end, price))
        last_end = end
    return cleaned


def _timeline(begin: datetime.datetime, end: datetime.datetime, slots, tz: datetime.tzinfo | None,
              split: datetime.datetime | None = None, begin_real: datetime.datetime | None = None) -> list[_Segment]:
    """Segments covering [begin, end): the priced slots clipped to it, and the stretches between them without a price.
    A priced slot lasts its naive length (the common grid); a stretch without a price lasts its real length when the zone
    is known, so the spring hole (no time at all) is not counted as time without a price. A stretch without a price is
    cut at `split` (the end of the min run lock): it is no grid slot, so the lock must not take all of it. `begin_real`, when
    given, is the real moment of `begin` (a planned now in the second pass of the repeated autumn hour)."""
    segments: list[_Segment] = []
    cursor = begin
    # the real moment of the cursor (UTC), moved over every stretch and priced slot in turn: a stretch starts where the one before it
    # really ended, so the time of a wall-clock stretch is counted from the real moment it begins (not from its wall-clock time)
    real = None if tz is None else (begin_real if begin_real is not None else real_time(begin, tz))

    def advance(piece_start: datetime.datetime, piece_end: datetime.datetime, to_change: bool = False) -> float:
        nonlocal real
        if tz is None:
            return (piece_end - piece_start).total_seconds()
        done = _piece_end(piece_start, piece_end, real, tz, to_change)
        seconds = (done - real).total_seconds()
        real = done
        return seconds

    def gap(until: datetime.datetime) -> None:
        pieces = [cursor, split, until] if split is not None and cursor < split < until else [cursor, until]
        for piece_start, piece_end in zip(pieces, pieces[1:]):
            seconds = int(round(advance(piece_start, piece_end, split is not None and piece_end == split)))
            if seconds > 0:
                segments.append(_Segment(piece_start, piece_end, seconds, None, None))

    for slot_start, slot_end, price in slots:
        if price is None:
            continue
        start, stop = max(slot_start, cursor), min(slot_end, end)
        if stop <= start:
            continue
        seconds = int((stop - start).total_seconds())
        if seconds <= 0:
            continue
        if start > cursor:
            gap(start)
        advance(start, stop)  # a priced slot is planned in its wall-clock length; the real cursor moves over it
        segments.append(_Segment(start, stop, seconds, price, int(round(price * seconds * COST_SCALE / 3600))))
        cursor = stop
    if cursor < end:
        gap(end)
    return segments
