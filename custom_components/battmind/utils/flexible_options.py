"""The options of a flexible load entry (const/flexible.py) as the planner's settings (utils/flexible.py), and their check.

Pure: no Home Assistant imports. The config flow stores what flexible_options() returns and refuses what flexible_errors()
names; the runtime only plans with flexible_settings(), which is None for options that cannot be planned (never a guess).
"""
from __future__ import annotations

import datetime
import math
from typing import Any

from ..const.flexible import (
    FLEXIBLE_DEFAULTS,
    FLEXIBLE_FUSE_KEY,
    FLEXIBLE_FUSE_PAUSE_KEY,
    FLEXIBLE_FUSE_PHASES_KEY,
    FLEXIBLE_HOURS_RANGE,
    FLEXIBLE_HOURS_STEP,
    FLEXIBLE_MAX_STARTS_MAX,
    FLEXIBLE_MIN_RUN_MAX,
    FLEXIBLE_POWER_KEY,
    FLEXIBLE_POWER_MAX_KW,
)
from .flexible import FlexibleSettings, settings_errors
from .grid_limit import BATTERY_PHASES

# the codes of settings_errors() and the field each belongs to
ERROR_FIELDS = {
    "invalid_hours": "hours",
    "invalid_window": "window_start",
    "invalid_min_run": "min_run_minutes",
    "invalid_max_starts": "max_starts",
}


def parse_time(value: Any) -> datetime.time | None:
    """'HH:MM' or 'HH:MM:SS' (the time selector) as a naive time of whole minutes, None when it is no time."""
    if isinstance(value, datetime.time):
        moment = value
    elif isinstance(value, str):
        try:
            moment = datetime.time.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is not None:
        return None
    return moment.replace(second=0, microsecond=0)


def _time_text(value: Any) -> str:
    moment = parse_time(value)
    return moment.strftime("%H:%M") if moment is not None else str(value or "")


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _whole(value: Any) -> int | Any:
    """A whole number from the number selector (it gives floats); anything else is kept, so the check names it."""
    number = _finite(value)
    if number is None or number != int(number):
        return value
    return int(number)


def flexible_power(options: dict[str, Any]) -> float | None:
    """The power of the load in kW when the options give a valid one (more than 0, at most FLEXIBLE_POWER_MAX_KW), else None."""
    power = _finite(options.get(FLEXIBLE_POWER_KEY))
    return power if power is not None and 0 < power <= FLEXIBLE_POWER_MAX_KW else None


def flexible_fuse(options: dict[str, Any]) -> bool:
    """The load is to wait for room under the main fuse (a missing key or anything but True: as before, it is not)."""
    return options.get(FLEXIBLE_FUSE_KEY) is True


def flexible_fuse_phases(options: dict[str, Any]) -> tuple[int, ...] | None:
    """The grid phases the load is on, None when they are not given."""
    phases = options.get(FLEXIBLE_FUSE_PHASES_KEY)
    return BATTERY_PHASES.get(phases) if isinstance(phases, str) else None


def flexible_options(user_input: dict[str, Any]) -> dict[str, Any]:
    """The options to store, from a submitted form (the entity prefix is entry data, not an option). The power is stored only
    when one is given: an empty field is no key, never 0. The main fuse's fields are stored only when they say something
    else than before they existed (off, no phases, may be paused)."""
    hours = _finite(user_input.get("hours", FLEXIBLE_DEFAULTS["hours"]))
    options: dict[str, Any] = {
        "name": str(user_input.get("name") or "").strip(),
        "battery_entry_id": str(user_input.get("battery_entry_id") or "").strip(),
        "hours": hours if hours is not None else user_input.get("hours"),
        "window_start": _time_text(user_input.get("window_start", FLEXIBLE_DEFAULTS["window_start"])),
        "window_end": _time_text(user_input.get("window_end", FLEXIBLE_DEFAULTS["window_end"])),
        "min_run_minutes": _whole(user_input.get("min_run_minutes", FLEXIBLE_DEFAULTS["min_run_minutes"])),
        "contiguous": bool(user_input.get("contiguous", FLEXIBLE_DEFAULTS["contiguous"])),
        "max_starts": _whole(user_input.get("max_starts", FLEXIBLE_DEFAULTS["max_starts"])),
        "running_entity_id": str(user_input.get("running_entity_id") or "").strip(),
    }
    power = user_input.get(FLEXIBLE_POWER_KEY)
    if power is not None and power != "":
        number = _finite(power)
        options[FLEXIBLE_POWER_KEY] = number if number is not None else power  # a bad value is kept, so the check names it
    if user_input.get(FLEXIBLE_FUSE_KEY) is True:
        options[FLEXIBLE_FUSE_KEY] = True
    if user_input.get(FLEXIBLE_FUSE_PHASES_KEY):
        options[FLEXIBLE_FUSE_PHASES_KEY] = user_input[FLEXIBLE_FUSE_PHASES_KEY]
    if user_input.get(FLEXIBLE_FUSE_PAUSE_KEY) is False:
        options[FLEXIBLE_FUSE_PAUSE_KEY] = False
    return options


def flexible_settings(options: dict[str, Any]) -> FlexibleSettings | None:
    """The planner's settings of stored options, None when they cannot be planned (flexible_errors() names why)."""
    hours = _finite(options.get("hours"))
    start, end = parse_time(options.get("window_start")), parse_time(options.get("window_end"))
    min_run, max_starts = options.get("min_run_minutes"), options.get("max_starts")
    if hours is None or start is None or end is None:
        return None
    if isinstance(min_run, bool) or not isinstance(min_run, int) or isinstance(max_starts, bool) or not isinstance(max_starts, int):
        return None
    settings = FlexibleSettings(
        hours=hours,
        window_start=start,
        window_end=end,
        min_run_minutes=min_run,
        contiguous=options.get("contiguous") is True,
        max_starts=max_starts,
    )
    return None if settings_errors(settings) else settings


def window_minutes(start: datetime.time, end: datetime.time) -> int:
    """The length of the window on a normal day (end <= start crosses midnight, equal is the whole day)."""
    minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return minutes if minutes > 0 else minutes + 24 * 60


def flexible_errors(options: dict[str, Any]) -> dict[str, str]:
    """field -> error key (config flow) of options that cannot be stored; empty when they can."""
    errors: dict[str, str] = {}
    if not options.get("name"):
        errors["name"] = "name_required"
    if FLEXIBLE_POWER_KEY in options and flexible_power(options) is None:
        errors[FLEXIBLE_POWER_KEY] = "invalid_power"
    if flexible_fuse(options):  # without the power and the phases nobody can tell whether there is room
        if FLEXIBLE_POWER_KEY not in options:
            errors[FLEXIBLE_POWER_KEY] = "fuse_power_required"
        if flexible_fuse_phases(options) is None:
            errors[FLEXIBLE_FUSE_PHASES_KEY] = "fuse_phases_required"
    hours = _finite(options.get("hours"))
    if (
        hours is None
        or not FLEXIBLE_HOURS_RANGE[0] <= hours <= FLEXIBLE_HOURS_RANGE[1]
        or abs(hours / FLEXIBLE_HOURS_STEP - round(hours / FLEXIBLE_HOURS_STEP)) > 1e-9
    ):
        errors["hours"] = "invalid_hours"
    start, end = parse_time(options.get("window_start")), parse_time(options.get("window_end"))
    if start is None:
        errors["window_start"] = "invalid_window"
    if end is None:
        errors["window_end"] = "invalid_window"
    min_run = options.get("min_run_minutes")
    if isinstance(min_run, bool) or not isinstance(min_run, int) or not 0 <= min_run <= FLEXIBLE_MIN_RUN_MAX:
        errors["min_run_minutes"] = "invalid_min_run"
    max_starts = options.get("max_starts")
    if isinstance(max_starts, bool) or not isinstance(max_starts, int) or not 0 <= max_starts <= FLEXIBLE_MAX_STARTS_MAX:
        errors["max_starts"] = "invalid_max_starts"
    if errors:
        return errors
    settings = FlexibleSettings(hours, start, end, min_run, options.get("contiguous") is True, max_starts)  # type: ignore[arg-type]
    for code in settings_errors(settings):
        errors.setdefault(ERROR_FIELDS.get(code, "hours"), code)
    if not errors and window_minutes(start, end) < hours * 60:  # type: ignore[arg-type]
        errors["hours"] = "window_too_short"
    return errors
