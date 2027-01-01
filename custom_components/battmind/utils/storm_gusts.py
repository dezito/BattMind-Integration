"""The storm warning from the wind gusts of an hourly weather forecast (option storm_gust_entity_id): the hours it covers.

Pure functions, no Home Assistant objects. The coordinator reads the forecast (coordinator/data.py), the engine part of the storm
warning (storm_warning.py) joins the hours found here with the ones of the warning entity: either of them is enough.

Rules:
 * Only a gust value counts. A forecast that only has the plain wind speed says nothing (STATUS_NO_GUSTS): it is never read as gusts
   and never as "no storm".
 * A storm needs an hour with gusts at or above the user's limit. The hours next to it from GUST_LOW_SHARE of the limit belong to it,
   and a lull of up to STORM_GAP_HOURS does not split it.
 * A storm reaches at most GUST_NEAR_HOURS before its first and after its last hour at the limit: days of wind just under the limit are
   no storm.
 * Once a storm is found it stays until the gusts near it are below GUST_LOW_SHARE of the limit, so a forecast that moves around the
   limit does not switch the storm on and off at every update.
 * An hour the newest forecast says nothing about keeps the value of the last forecast that did, for GUST_KEEP_HOURS: the internet
   connection is often lost in the very storm. After that the hour is not known, which is neither a storm nor its end.
"""
from __future__ import annotations

import datetime
import math
from dataclasses import dataclass, field

GUST_DEFAULT_LIMIT = 25.0  # m/s (90 km/h): a whole gale, where trees fall and the grid is at risk
GUST_LIMITS = (10.0, 60.0)  # m/s: what can be chosen
GUST_LOW_SHARE = 0.9  # a storm that is found keeps the hours from this part of the limit
GUST_NEAR_HOURS = 12  # and this close to its hours at the limit (a storm that is moved in time is the same storm)
GUST_KEEP_HOURS = 24  # how long a value counts when no newer forecast has the hour
GUST_MIN_HOURS = 6  # a forecast with gusts for fewer hours ahead than this does not say that there is no storm
GUST_MAX = 150.0  # m/s: more than any gust ever measured is not a gust
GUST_ROW_HOURS = 3  # a forecast with a row every 2 or 3 hours: a row covers the hours until the next one, at most this many
STORM_GAP_HOURS = 3  # two windows with no more than this between them are one: the battery can hardly be filled in between
# no gusts in the forecast: told (a repair) after this long, or after GUST_SEEN_DAYS when the entity has given gusts before (some
# weather services leave them out in calm weather)
GUST_MISSING_AFTER = 3600.0
GUST_SEEN_DAYS = 7
# "gusts seen" is only written again when it is this old: the database is not saved for it at every forecast
_SEEN_STEP = 43200.0
_MARGIN = 0.005  # m/s: a limit and a gust that are the same number in km/h, mph or kn are the same in m/s

HOUR = 3600

# why the coordinator has no forecast to give
PROBLEM_UNAVAILABLE = "unavailable"  # the weather entity is unavailable
PROBLEM_FAILED = "failed"  # the forecast could not be read (this time)
PROBLEM_NO_HOURLY = "no_hourly"  # the weather entity has no hourly forecast
PROBLEM_MISSING = "missing"  # there is no such entity
# the ones that do not go away by themselves
LASTING_PROBLEMS = (PROBLEM_NO_HOURLY, PROBLEM_MISSING)

# unit of a weather entity -> m/s
_TO_MS = {"m/s": 1.0, "km/h": 1 / 3.6, "mph": 0.44704, "kn": 1852 / 3600, "ft/s": 0.3048}
_BEAUFORT = "Beaufort"  # not a scale of its own: v = 0.836 * B^1.5


def to_ms(value, unit: str | None) -> float | None:
    """A gust in m/s, None when it is no number, impossible or in a unit that is not known (never guessed)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0.0:
        return None
    if unit == _BEAUFORT:
        speed = 0.836 * value ** 1.5
    elif unit in _TO_MS:
        speed = value * _TO_MS[unit]
    else:
        return None
    return speed if speed <= GUST_MAX else None


def shown_unit(unit: str | None) -> str:
    """The unit the user sees: the weather entity's own, m/s for Beaufort (a limit of 25 m/s is between two numbers) and unknown ones."""
    return unit if unit in _TO_MS else "m/s"


def from_ms(speed: float, unit: str) -> float:
    return speed / _TO_MS[unit]


def shown_speed(speed: float, unit: str) -> float:
    """A speed as it is shown and entered: whole numbers, one decimal in m/s."""
    value = from_ms(speed, unit)
    return round(value, 1) if unit == "m/s" else float(round(value))


@dataclass
class GustWindow:
    """A storm of the forecast: start and end as epoch seconds, the strongest gust in it in m/s."""

    start: int
    end: int
    gust: float


@dataclass
class GustForecast:
    """What the forecast says now."""

    windows: list[GustWindow] = field(default_factory=list)
    # True: the forecast has gusts for enough hours to say so when there is no storm; False: it does not know
    known: bool = False
    # the forecast has no gust values (or there is no such forecast): the plain wind is not used instead
    no_gusts: bool = False
    # no gusts for so long that the user is told (None: can't be judged now)
    missing: bool | None = None
    # a storm was planned for whose hours are still to come, but no forecast is new enough to say anything about them
    lost: bool = False
    # the strongest gust ahead in the newest forecast, and the hour it is in
    highest: float | None = None
    highest_at: int | None = None


def _hour_start(value, tz) -> int | None:
    """The start of the local hour of a forecast row as epoch seconds (a time without an offset is local time)."""
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime.datetime):
        return None
    try:
        moment = value.replace(tzinfo=tz) if value.tzinfo is None else value.astimezone(tz)
        return int(moment.replace(minute=0, second=0, microsecond=0).timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def hourly_gusts(rows, unit: str | None, tz) -> tuple[dict[int, float], int]:
    """({hour: strongest gust in m/s}, number of hours the forecast has a row for).

    rows: (time, gust) of the forecast, the gust in the unit of the weather entity. A row covers the hours until the next one, at
    most GUST_ROW_HOURS; an hour whose row has no gust is left out (it is not known, not calm)."""
    found: dict[int, float | None] = {}
    for row in rows or ():
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            continue
        hour = _hour_start(row[0], tz)
        if hour is None:
            continue
        gust = to_ms(row[1], unit)
        known = found.get(hour)
        found[hour] = gust if known is None else known if gust is None else max(known, gust)
    starts = sorted(found)
    gusts: dict[int, float] = {}
    covered = 0
    for index, hour in enumerate(starts):
        gap = (starts[index + 1] - hour) // HOUR if index + 1 < len(starts) else 1
        for step in range(gap if 1 <= gap <= GUST_ROW_HOURS else 1):
            covered += 1
            if found[hour] is not None:
                gusts[hour + step * HOUR] = found[hour]
    return gusts, covered


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def clean_state(data, entity_id: str) -> dict:
    """The stored state (analysis_db["storm_gusts"]), empty for another weather entity. Anything malformed is dropped.

    hours: [hour, gust in m/s, when the forecast was read] of the storms that are planned for; core: their hours that have been at
    the limit; open: a storm is planned for; gust_at: when the entity last gave a gust; without: since when it gives none."""
    data = data if isinstance(data, dict) and data.get("entity") == entity_id else {}
    hours = {}
    for row in data.get("hours") if isinstance(data.get("hours"), list) else ():
        if isinstance(row, (list, tuple)) and len(row) == 3 and all(_number(value) is not None for value in row):
            hours[int(row[0])] = (float(row[1]), float(row[2]))
    core = data.get("core") if isinstance(data.get("core"), list) else ()
    return {
        "entity": entity_id,
        "hours": hours,
        "core": {int(hour) for hour in core if _number(hour) is not None},
        "open": data.get("open") is True,
        "gust_at": _number(data.get("gust_at")),
        "without": _number(data.get("without")),
    }


def store_state(state: dict) -> dict:
    """The state as the database keeps it (plain lists)."""
    return {
        **state,
        "hours": [[hour, round(gust, 2), int(seen)] for hour, (gust, seen) in sorted(state["hours"].items())],
        "core": sorted(state["core"]),
    }


def evaluate(forecast: dict, now: float, limit: float, state: dict, tz) -> tuple[GustForecast, dict]:
    """(what the forecast says now, the new state).

    forecast: {"rows": [(time, gust)], "unit", "fetched" (epoch seconds, None: never read), "problem"}; now: epoch seconds; limit in
    m/s; state: clean_state(). Asked again with the same forecast it gives the same answer."""
    keep = GUST_KEEP_HOURS * HOUR
    low = limit * GUST_LOW_SHARE
    fetched = _number(forecast.get("fetched"))
    problem = forecast.get("problem")
    fresh = fetched is not None and now - fetched <= keep and problem not in LASTING_PROBLEMS
    gusts, covered = hourly_gusts(forecast.get("rows"), forecast.get("unit"), tz) if fresh else ({}, 0)
    ahead = {hour: gust for hour, gust in gusts.items() if hour + HOUR > now}
    result = GustForecast(known=len(ahead) >= GUST_MIN_HOURS)
    if ahead:
        result.highest_at = max(sorted(ahead), key=ahead.get)
        result.highest = ahead[result.highest_at]

    # what is known per hour: the newest forecast, else the last one that had the hour while it counts. An hour that has passed
    # stays as it was, so a storm keeps its start while it goes on
    values: dict[int, tuple[float, float]] = {}
    aged = False
    for hour, (gust, seen) in state["hours"].items():
        if hour + HOUR <= now or now - seen <= keep:
            values[hour] = (gust, seen)
        else:
            aged = True
    values.update({hour: (gust, fetched) for hour, gust in ahead.items()})

    near = [hour for hour in state["core"] if hour + HOUR > now]
    strong = sorted(hour for hour, (gust, _seen) in values.items() if gust >= low - _MARGIN)
    runs: list[list[int]] = []
    for hour in strong:
        if runs and hour - runs[-1][-1] - HOUR <= STORM_GAP_HOURS * HOUR:
            runs[-1].append(hour)
        else:
            runs.append([hour])
    hours, core = {}, set()
    for run in runs:
        own = {hour for hour in run if values[hour][0] >= limit - _MARGIN or hour in state["core"]}
        anchors = own or set(near)
        if not anchors:
            continue
        reach = GUST_NEAR_HOURS * HOUR
        run = [hour for hour in run if min(anchors) - reach <= hour <= max(anchors) + reach]
        if not run or run[-1] + HOUR <= now:
            continue
        result.windows.append(GustWindow(run[0], run[-1] + HOUR, max(values[hour][0] for hour in run)))
        hours.update({hour: values[hour] for hour in run})
        # a storm that is only held by an earlier one near it keeps that one's hours as its reason: it can't move on hour by hour
        core |= anchors

    result.lost = not result.windows and not result.known and state["open"] and (
        aged or any(hour + HOUR > now for hour in state["hours"])
    )
    lasting = problem in LASTING_PROBLEMS
    judged = lasting or (fresh and problem is None and covered > 0)
    result.no_gusts = lasting or (fresh and covered > 0 and not gusts)
    gust_at, without = state["gust_at"], state["without"]
    if gusts:
        without = None
        gust_at = fetched if gust_at is None or fetched - gust_at >= _SEEN_STEP else gust_at
        result.missing = False
    elif judged:
        without = now if without is None else without
        result.missing = now - without >= GUST_MISSING_AFTER and (gust_at is None or now - gust_at > GUST_SEEN_DAYS * 24 * HOUR)
    new = {
        "entity": state["entity"],
        "hours": hours if hours or not result.lost else dict(state["hours"]),
        "core": core if hours or not result.lost else set(state["core"]),
        "open": bool(result.windows) or result.lost,
        "gust_at": gust_at,
        "without": without,
    }
    return result, new


def worth_saving(old: dict, new: dict) -> bool:
    """Whether the new state must be stored: not for a time that only moves on (a held value within a few hours of its last write)."""
    if any(old[key] != new[key] for key in ("core", "open", "gust_at", "without")) or set(old["hours"]) != set(new["hours"]):
        return True
    return any(
        abs(new["hours"][hour][0] - gust) >= 1.0 or new["hours"][hour][1] - seen >= 3 * HOUR for hour, (gust, seen) in old["hours"].items()
    )
