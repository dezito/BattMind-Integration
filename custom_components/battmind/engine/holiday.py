"""Holiday mode: the house is empty for a while, so its consumption is not normal use (the switch holiday_mode).

While the switch is on, the hours it covers are kept out of the learned consumption, for good: the consumption history (the
measurements written every hour and the statistics backfill), the solar surplus history and the forecast rows the plan and
the analysis read (the same weekday's or every day's rows, the learning days, the forecast backtest). The forecast of a
normal day therefore stays the learned one. The 48 hour correction of the forecast (planner.py) is the only reader that
follows the low use while the switch is on: it counts the holiday hours then, so the forecast of the holiday comes down. As
soon as the switch is off, the holiday hours count as neutral in the correction (measured = forecast), so the first days at
home start from the normal learned use and the correction moves only with the hours at home.

The periods are stored in analysis_db["holiday"] as naive local start and end times (end None while the switch is on), so a
restart or a reload keeps them; an hour counts when the period covers any part of it. A period is forgotten once the
consumption history no longer keeps its day (HOLIDAY_KEEP_DAYS: the highest value of the setting, so a lower setting never
forgets a period early). The costs, the savings, the charging history and the hours of the analysis are not changed: they
keep the holiday days.

The "home again" judgment only tells: it never switches the holiday mode off. Every hour end while a period is open stores the
hour's measured use and its normal forecast with the period (its "watch": record_holiday_hour()), because the history buffers
hold only about two days. watch_hour() judges from those stored hours alone and keeps its last positive answer, so a restart
or hours that can't be judged change nothing. It is published as the attribute holiday_check of the action sensor and raised
as a repair by management/health_checks.py. The watch goes with the period: a closed period has none.
"""
from __future__ import annotations

import datetime
import logging
import math

from ..utils.consumption_history import weekday_rows
from ..utils.helpers import reset_time_to_hour, start_of_day
from .extra_consumption import ExtraPeriod, elapsed_hours

_LOGGER = logging.getLogger(__name__)

DB_KEY = "holiday"
SWITCH_KEY = "holiday_mode"
# the end of a period that is still on: later than any hour the plan can ever reach
OPEN_END = datetime.datetime.max.replace(tzinfo=None)
# the highest value of the setting power_values_db_data_to_save (flow/schema.py): periods are kept for it, whatever it is now
HOLIDAY_KEEP_DAYS = 100

HOUR = datetime.timedelta(hours=1)
DAY = datetime.timedelta(hours=24)

# The home again judgment. A day is 24 hours of the clock; its share is the use as a part of the normal forecast, each hour
# counted up to its own forecast at most (a car charge or a sauna counts as one normal hour, never as many).
WATCH_HOURS = 96  # hours kept with the open period: the three days of the rule without a low level, and one more
DAY_MIN_HOURS = 22  # stored hours a day needs to be judged (a restart or the partly covered first hour may miss)
LOW_LEVEL = 0.5  # the use has been clearly low when the lowest day is at most this share (a day at home is rarely below 0.6)
RISE_SHARE = 0.6  # home: the last day has come this part of the way from the lowest day to the normal forecast (1.0)
CLEAR_SHARE = 0.15  # really low again: the last day is at most this part of the way up from the lowest day ...
CLEAR_DAYS = 2  # ... or this many days in a row were low days (_is_low()): an empty house in a cold spell
LOW_SHARE = 0.5  # a low day: at most LOW_LEVEL, and less than this part of the way from the lowest day to RISE_SHARE
UP_SHARE = 0.5  # an hour is up when it has come this part of the way from the holiday's own use around that hour to its forecast ...
UP_MIN_W = 50.0  # ... and the two are this far apart (a night hour that is nearly the same when nobody is home says nothing)
UP_MIN_HOURS = 6  # hours of the last day that must be up
RISE_GAP = datetime.timedelta(hours=12)  # up hours no further apart belong to the same rise (a night, a day at work)
RISE_SPAN = datetime.timedelta(hours=20)  # first to last up hour: longer than an evening, a night's visit or a car charge
RISE_REST_HOURS = 4  # up hours outside the longest unbroken stretch, unless that alone lasts longer than RISE_SPAN: one evening and an
# appliance or two of the empty house at hours not seen before are no return
NEAR_DAYS = 3  # home too, whatever the lowest day was (after a level of 0.4 to 0.5 a normal day may not reach RISE_SHARE): this many days in a row ...
NEAR_SHARE = 0.7  # ... with at least this share each (use that varies loses its peaks to the cap: a normal day is 0.75 to 1)

KIND_LEVEL = "level"  # the use was clearly low and has risen again
KIND_NORMAL = "normal"  # the use has never been clearly low


def clean_periods(value) -> list[tuple[datetime.datetime, datetime.datetime | None]]:
    """The stored periods of analysis_db["holiday"]: (start, end) naive local times, end None while on, sorted by start.

    A malformed entry, a start without a time, an end that is not after the start or a time with a zone are dropped."""
    if not isinstance(value, list):
        return []
    periods = []
    for item in value:
        if not isinstance(item, dict):
            continue
        start, end = item.get("start"), item.get("end")
        if not isinstance(start, datetime.datetime) or start.tzinfo is not None:
            continue
        if end is None:
            periods.append((start, None))
        elif isinstance(end, datetime.datetime) and end.tzinfo is None and end > start:
            periods.append((start, end))
    return sorted(periods, key=lambda period: period[0])


def store_periods(periods: list[tuple[datetime.datetime, datetime.datetime | None]], watch: dict | None = None) -> list[dict]:
    """The periods as analysis_db["holiday"] stores them, the open one with its watch (when it has one)."""
    return [{"start": start, "end": end, **({"watch": watch} if end is None and watch else {})} for start, end in periods]


def merge_periods(current, restored, created: datetime.datetime | None = None) -> list[tuple[datetime.datetime, datetime.datetime | None]]:
    """The periods of the current databases and those of a restored backup together (a restore of an older backup must not
    lose a holiday that is running or was kept). Only the current databases may give an open period: one that was open in the
    backup is the current one when that holds the same period, else it ends when the backup was made (created, naive local
    time), so the days since then stay normal days. Without that time its end is not known and it is left out."""
    closed = [period for period in restored if period[1] is not None]
    for start in (start for start, end in restored if end is None):
        same = any(
            known == start or (known < start and (end is None or (created is not None and end >= created))) for known, end in current
        )
        if not same and created is not None and created > start:
            closed.append((start, created))
    return sorted(dict.fromkeys([*current, *closed]), key=lambda period: period[0])  # the same period in both is kept once


def holiday_hour_starts(periods, now: datetime.datetime, first: datetime.datetime) -> set[datetime.datetime]:
    """The hour starts (naive local) a period covers up to now, the oldest of them not before first. A partly covered hour counts."""
    hours: set[datetime.datetime] = set()
    for start, end in periods:
        hours.update(elapsed_hours(ExtraPeriod(start, end or OPEN_END, 0.0, 0.0), now, first))
    return hours


def update_periods(periods, switch_on: bool, at: datetime.datetime) -> list[tuple[datetime.datetime, datetime.datetime | None]]:
    """The periods after the switch was seen at time at: switched on opens one (unless one is open), switched off closes the
    open one at at. A period that was closed in the same instant it opened is dropped (nothing was covered)."""
    result = list(periods)
    open_index = next((index for index, (_, end) in enumerate(result) if end is None), None)
    if switch_on and open_index is None:
        result.append((at, None))
    elif not switch_on and open_index is not None:
        start, _ = result[open_index]
        if at > start:
            result[open_index] = (start, at)
        else:
            del result[open_index]
    return result


def prune_periods(periods, first: datetime.datetime) -> list[tuple[datetime.datetime, datetime.datetime | None]]:
    """The periods the consumption history still keeps: a closed period that ended before first is forgotten, the others start
    no earlier than first."""
    result = []
    for start, end in periods:
        if end is not None and end <= first:
            continue
        result.append((max(start, first), end))
    return result


def _number(value) -> float | None:
    """A finite number of 0 or more, else None (missing). 0 W is a measurement: the battery's charging and the ignored consumers
    are taken off the use, which then stops at 0 (a house with solar panels has such hours every sunny day)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0.0:
        return None
    return float(value)


def clean_watch(value) -> dict:
    """The watch of an open period: hours [[hour start, measured W, forecast W], ...] (oldest first), level (the lowest share of
    a day, None: not known yet) with own (the use of that day per hour of the day), high (the highest use of the low days per
    hour of the day, with the share of the day it was measured in: [W, share]), and the last positive answer (True: home, False:
    low, None: none yet) with the figures it was given on, and cleared (when a raised answer was taken back: a new rise starts
    after it). Anything malformed is dropped."""
    value = value if isinstance(value, dict) else {}
    hours = {}
    for row in value.get("hours") if isinstance(value.get("hours"), list) else []:
        if not isinstance(row, (list, tuple)) or len(row) != 3 or not isinstance(row[0], datetime.datetime) or row[0].tzinfo is not None:
            continue
        measured, forecast = _number(row[1]), _number(row[2])
        if measured is not None and forecast is not None:
            hours[row[0]] = [row[0], measured, forecast]
    own = value.get("own") if isinstance(value.get("own"), dict) else {}
    high = {}
    for hour, pair in value["high"].items() if isinstance(value.get("high"), dict) else ():
        if type(hour) is int and 0 <= hour < 24 and isinstance(pair, (list, tuple)) and len(pair) == 2 and None not in map(_number, pair):
            high[hour] = [float(pair[0]), float(pair[1])]
    cleared = value.get("cleared")
    watch = {
        "hours": [hours[start] for start in sorted(hours)][-WATCH_HOURS:],
        "level": _number(value.get("level")),
        "own": {hour: float(watt) for hour, watt in own.items() if type(hour) is int and 0 <= hour < 24 and _number(watt) is not None},
        "high": high,
        "cleared": cleared if isinstance(cleared, datetime.datetime) and cleared.tzinfo is None else None,
        "answer": None, "kind": None, "changed": None, "recent": None, "up": 0,
    }
    changed = value.get("changed")
    changed = changed if isinstance(changed, datetime.datetime) and changed.tzinfo is None else None
    if value.get("answer") is False:
        watch["answer"] = False
    elif value.get("answer") is True and (value.get("kind") == KIND_NORMAL or (value.get("kind") == KIND_LEVEL and changed and watch["level"] is not None)):
        up = value.get("up")
        watch.update(answer=True, kind=value["kind"], changed=changed, recent=_number(value.get("recent")), up=up if type(up) is int else 0)
    return watch


def open_watch(value) -> dict | None:
    """The watch of the open period of the stored periods, None without one."""
    found = next((item.get("watch") for item in value if isinstance(item, dict) and item.get("end") is None), None) if isinstance(value, list) else None
    return clean_watch(found) if found else None


def _day(hours: list, end: datetime.datetime) -> list | None:
    """The stored hours of the 24 hours before end, None when they are too few to be a day."""
    day = [row for row in hours if end - DAY <= row[0] < end]
    return day if len(day) >= DAY_MIN_HOURS else None


def _share(day: list | None) -> float | None:
    """The use of the hours as a part of their forecast, each hour counted up to its forecast at most (an hour with a forecast of
    0 has no weight). None without a day, or when nothing is expected in it."""
    expected = sum(forecast for _, _, forecast in day or [])
    return sum(min(measured, forecast) for _, measured, forecast in day) / expected if expected > 0.0 else None


def _is_low(level: float, share: float | None) -> bool:
    """A day of an empty house: clearly low, and less than halfway from the lowest day to the bar of a house in use."""
    return share is not None and share <= LOW_LEVEL and share < level + LOW_SHARE * RISE_SHARE * (1.0 - level)


def _own_use(watch: dict) -> dict[int, float]:
    """The holiday's own use (W) per hour of the day: the highest of the lowest day and the low days, in that hour or the one
    before or after it (an appliance in the empty house does not start at the same time every day)."""
    known = {hour: [watt] for hour, watt in watch["own"].items()}
    for hour, (watt, share) in watch["high"].items():
        if _is_low(watch["level"], share):  # a day that was low against an earlier, higher level may not be one any more
            known.setdefault(hour, []).append(watt)
    around = {hour: [watt for near in (hour - 1, hour, hour + 1) for watt in known.get(near % 24, [])] for hour in range(24)}
    return {hour: max(watts) for hour, watts in around.items() if watts}


def _learn_own_use(watch: dict, end: datetime.datetime, share: float) -> dict[int, list[float]]:
    """high with the hour a day ago added, when both the 24 hours up to it and the 24 hours from it were low days. So neither the
    first hours of a return nor the last ones of a visit are ever taken for the empty house's own use."""
    start = end - DAY
    before = _share(_day(watch["hours"], start + HOUR))
    row = next((row for row in watch["hours"] if row[0] == start), None)
    if row is None or before is None or not _is_low(watch["level"], max(before, share)):
        return watch["high"]
    known = watch["high"].get(start.hour)
    if known is not None and known[0] > row[1] and _is_low(watch["level"], known[1]):
        return watch["high"]
    return {**watch["high"], start.hour: [row[1], round(max(before, share), 3)]}


def _new_hours(watch: dict) -> list:
    """The stored hours a rise may be made of: those since a raised answer was taken back, else all."""
    return [row for row in watch["hours"] if watch["cleared"] is None or row[0] >= watch["cleared"]]


def _up_hours(watch: dict, own_use: dict[int, float]) -> list[datetime.datetime]:
    """The hours clearly above the holiday's own use around that hour of the day (or its share of the forecast for an hour that
    is not known)."""
    found = []
    for start, measured, forecast in _new_hours(watch):
        own = own_use.get(start.hour, watch["level"] * forecast)
        if forecast - own >= UP_MIN_W and measured >= own + UP_SHARE * (forecast - own):
            found.append(start)
    return found


def _first_hour(hours: list[datetime.datetime]) -> datetime.datetime | None:
    """The first of the hours that the next one follows at once (one alone before that is an appliance of the empty house, not the
    return), else the first; None without any."""
    known = set(hours)
    return next((start for start in hours if start + HOUR in known), hours[0] if hours else None)


def _lasting_rise(up: list[datetime.datetime], end: datetime.datetime) -> datetime.datetime | None:
    """The first hour of the rise that is still going on at end, None when there is none, or it has not lasted RISE_SPAN, or it is
    one visit and little else (RISE_REST_HOURS)."""
    if not up or end - up[-1] > RISE_GAP:
        return None
    rise = [up[-1]]
    for start in reversed(up[:-1]):
        if rise[0] - start > RISE_GAP:
            break
        rise.insert(0, start)
    stretches = [0]
    for index, start in enumerate(rise):
        if index and start - rise[index - 1] == HOUR:
            stretches[-1] += 1
        else:
            stretches.append(1)
    longest = max(stretches)
    if rise[-1] - rise[0] < RISE_SPAN or (len(rise) - longest < RISE_REST_HOURS and longest * HOUR <= RISE_SPAN):
        return None
    return _first_hour(rise)


def _first_near_hour(watch: dict, own_use: dict[int, float], end: datetime.datetime) -> datetime.datetime | None:
    """The first hour of the last NEAR_DAYS days near its forecast and above the holiday's own use, None without one."""
    return _first_hour([
        start for start, measured, forecast in _new_hours(watch)
        if start >= end - NEAR_DAYS * DAY and forecast > 0.0 and measured >= NEAR_SHARE * forecast
        and measured > own_use.get(start.hour, watch["level"] * forecast)
    ])


def watch_hour(watch: dict, start: datetime.datetime, measured: float, forecast: float) -> dict:
    """The watch after the hour from start (measured and forecast W, 0 or more). Judged from the stored hours alone.

    The answer changes only on a positive one. True (home): the last day is clearly nearer the normal forecast than the lowest
    day, with several up hours in a rise that has lasted about a day; or the last three days were each near the forecast or above
    (KIND_NORMAL when no day has been clearly low). False: the last day is really low again, or the last two were low days.
    Anything else keeps the answer, and with it the time of the change and the figures, as they were. The two can't both be true:
    a low day is at most LOW_LEVEL, a day near the forecast at least NEAR_SHARE."""
    hours = [row for row in watch["hours"] if start - WATCH_HOURS * HOUR < row[0] < start]
    watch = {**watch, "hours": [*hours, [start, round(measured, 1), round(forecast, 1)]]}
    end = start + HOUR
    days = [_share(_day(watch["hours"], end - number * DAY)) for number in range(NEAR_DAYS)]
    share = days[0]
    if share is None:
        return watch
    if watch["level"] is None or share < watch["level"]:
        watch.update(level=share, own={row[0].hour: row[1] for row in _day(watch["hours"], end)})
    level = watch["level"]
    watch["high"] = _learn_own_use(watch, end, share)
    if level <= LOW_LEVEL and (share <= level + CLEAR_SHARE * (1.0 - level) or all(_is_low(level, day) for day in days[:CLEAR_DAYS])):
        cleared = end if watch["answer"] is True else watch["cleared"]
        watch.update(answer=False, kind=None, changed=None, recent=None, up=0, cleared=cleared)
        return watch
    if watch["answer"] is True:
        return watch
    near = all(day is not None and day >= NEAR_SHARE for day in days)
    if level > LOW_LEVEL:
        if near:
            watch.update(answer=True, kind=KIND_NORMAL, changed=None, recent=share, up=0)
        return watch
    own_use = _own_use(watch)
    up = _up_hours(watch, own_use)
    count = len([hour for hour in up if hour >= end - DAY])
    changed = _lasting_rise(up, end)
    if not (share >= level + RISE_SHARE * (1.0 - level) and count >= UP_MIN_HOURS and changed is not None):
        changed = (changed or _first_near_hour(watch, own_use, end)) if near else None
    if changed is not None:
        watch.update(answer=True, kind=KIND_LEVEL, changed=changed, recent=share, up=count)
    return watch


class HolidayMode:
    """The holiday periods, the hours they cover, and the readers of the consumption history that leave those hours out."""

    def holiday_periods(self) -> list[tuple[datetime.datetime, datetime.datetime | None]]:
        """The stored periods (analysis_db["holiday"]); an old backup has none."""
        return clean_periods(self.analysis_db.get(DB_KEY))

    def _holiday_first_hour(self) -> datetime.datetime:
        """The oldest hour a period is kept for: the highest setting of the consumption history, one day more."""
        return start_of_day(self.now()) - datetime.timedelta(days=HOLIDAY_KEEP_DAYS + 1)

    def _holiday_hours(self) -> frozenset:
        """The hour starts the holiday periods cover, from the stored periods (cached until they change)."""
        if "holiday_hours" not in self._job_cache:
            periods = self.holiday_periods()
            hours = holiday_hour_starts(periods, self.now(), self._holiday_first_hour()) if periods else set()
            self._job_cache["holiday_hours"] = frozenset(hours)
        return self._job_cache["holiday_hours"]

    def holiday_hour(self, moment: datetime.datetime) -> bool:
        """True when the hour of moment (naive or aware local) is a holiday hour: kept out of the learned consumption."""
        hours = self._holiday_hours()
        if not hours:
            return False
        return reset_time_to_hour(moment.replace(tzinfo=None)) in hours

    def holiday_rows(self, rows: list | None) -> list | None:
        """The consumption rows ([time, W] pairs, newest first) without the holiday hours. Without holiday hours, or without
        rows (an hour of the day never recorded: None), the same object comes back, so the numbers are exactly those without
        holiday mode."""
        if not rows or not self._holiday_hours():
            return rows
        kept = []
        for row in rows:
            stamp = row[0] if isinstance(row, (list, tuple)) and row else None
            if isinstance(stamp, datetime.datetime) and self.holiday_hour(stamp):
                continue
            kept.append(row)
        return kept

    def holiday_correction_counts(self) -> bool:
        """The 48 hour correction counts the holiday hours while the switch is on (the forecast follows the low use), never after."""
        return bool(self.enabled(SWITCH_KEY))

    def sync_holiday_mode(self, switch_on: bool | None = None) -> None:
        """Open or close the period from the switch (switch_on: the value the user set, else the plan's setting), and forget the
        periods the consumption history no longer keeps. Stored only when something changed."""
        if switch_on is None:
            switch_on = bool(self.enabled(SWITCH_KEY))
        before = self.holiday_periods()
        periods = prune_periods(update_periods(before, switch_on, self.now().replace(tzinfo=None, microsecond=0)), self._holiday_first_hour())
        self._job_cache.pop("holiday_hours", None)
        self._job_cache.pop("learning", None)
        if periods != before:
            self.analysis_db[DB_KEY] = store_periods(periods, open_watch(self.analysis_db.get(DB_KEY)))
            self.mark_dirty("analysis")
            self.set_attr("powerwall_action", "holiday_check", self.holiday_check())  # a switch turned off clears the repair now

    def remember_holiday_hours(self) -> None:
        """sync_holiday_mode() for the hour end and the plan: a failure is logged and stops nothing."""
        try:
            self.sync_holiday_mode()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The holiday periods could not be updated")
            self._job_cache.pop("holiday_hours", None)

    def _open_holiday(self) -> datetime.datetime | None:
        """The start of the open period, None without one or with the switch off."""
        if not self.enabled(SWITCH_KEY):
            return None
        return next((start for start, end in self.holiday_periods() if end is None), None)

    def record_holiday_hour(self, timestamp: datetime.datetime) -> None:
        """Hour end: store the hour's measured use and its normal forecast with the open period, and judge it (watch_hour()).

        The forecast is the learned one of the hour, without the 48 hour correction and the holiday rows, and never below 0 (as
        in the plan). Not stored: an hour the period covers only in part, one with extra consumption, one with a consumption sensor that stood still, one in which the consumption
        or the battery power sensor was lost (what is left, also 0 W, looks like a low use), and one without any learned hour of
        that time of day. A measured or a forecast use of 0 W is a number like any other. Never fails the hour."""
        try:
            since = self._open_holiday()
            start = reset_time_to_hour(timestamp.replace(tzinfo=None))
            end = start.replace(minute=59, second=59)
            if since is None or start < since or self.is_learning() or self.extra_consumption_hour(start) or self.frozen_hour(start) or self._analysis_gap(start, end):
                return
            measured = _number(self.power_values(start, end)["power_consumption_without_all_exclusion"])
            raw = self.power_values_db.get(start.hour, {}).get("power_consumption_without_all_exclusion")
            rows = weekday_rows(self.learned_rows(raw), start.date())
            forecast = _number(max(self.get_forecast_value(rows), 0.0)) if rows else None
            if measured is None or forecast is None:
                return
            watch = watch_hour(open_watch(self.analysis_db.get(DB_KEY)) or clean_watch(None), start.replace(fold=0), measured, forecast)
            self.analysis_db[DB_KEY] = store_periods(self.holiday_periods(), watch)
            self.mark_dirty("analysis")
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The holiday hour %s could not be judged", timestamp)

    def holiday_check(self) -> dict:
        """The home again judgment, published as holiday_check of the action sensor. found: True (raise the repair), False (clear
        it: the use is really low again, or no period is open), None (cannot tell: the repair stays as it is)."""
        since = self._open_holiday()
        if since is None:
            return {"found": False, "kind": None, "since": None, "changed": None, "level": None, "recent": None, "up": 0}
        watch = open_watch(self.analysis_db.get(DB_KEY)) or clean_watch(None)
        return {
            "found": watch["answer"],
            "kind": watch["kind"],
            "since": since.isoformat(timespec="minutes"),
            "changed": watch["changed"].isoformat(timespec="minutes") if watch["changed"] else None,
            "level": None if watch["level"] is None else round(watch["level"], 2),
            "recent": None if watch["recent"] is None else round(watch["recent"], 2),
            "up": watch["up"],
        }
