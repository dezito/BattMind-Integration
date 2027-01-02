"""The preview of a change: the battery, the permission and what the change would do, worked out from the state now (no write)."""
from __future__ import annotations

import datetime
import math
from typing import Any

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..const import (
    BATTERY_HOLD_ACTION, DOMAIN, EXTRA_CONSUMPTION_DATETIMES, EXTRA_CONSUMPTION_KEYS, EXTRA_CONSUMPTION_NUMBERS, EXTRA_CONSUMPTION_RESET,
    is_battery_entry,
)
from ..coordinator.control_state import CODE_VALID, Pending, plain
from ..engine.extra_consumption import next_midnight
from ..engine.planning import FORCED_ACTION_FAILURES

SOURCE = "ai_assistant"  # the source of the holds this API takes: other sources' holds are never changed
HOLD_MIN_MINUTES, HOLD_MAX_MINUTES = 5, 180
KW_MAX, PERCENT_MAX = 20.0, 300.0
PERIOD_MAX = datetime.timedelta(days=7)
START_GRACE = datetime.timedelta(minutes=10)  # a start this old is "now"; an older start is refused
READ_BACK_TOLERANCE = datetime.timedelta(seconds=30)
KW, PERCENT = EXTRA_CONSUMPTION_NUMBERS
START, END = EXTRA_CONSUMPTION_DATETIMES

# the entities the dashboard uses for the same change (unique ids f"<entry id>_<key>"); the hold has no entity of its own: it
# changes what the action sensor publishes, so the permission is checked on that sensor
_ENTITIES = {
    "hold": (("sensor", "powerwall_action"),),
    "release": (("sensor", "powerwall_action"),),
    "extra_set": (("number", KW), ("number", PERCENT), ("datetime", START), ("datetime", END)),
    "extra_clear": (("button", EXTRA_CONSUMPTION_RESET),),
}


def _refused(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "refused", "changes_nothing": True, "reason": reason, **extra}


def _tz() -> datetime.tzinfo:
    return dt_util.get_default_time_zone()


def _show(moment: datetime.datetime | None, tz: datetime.tzinfo) -> str | None:
    """An aware UTC moment or a naive local one as a local ISO time with its offset."""
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=tz).isoformat(timespec="minutes")
    return moment.astimezone(tz).isoformat(timespec="minutes")


def _local_time(text: Any, tz: datetime.tzinfo) -> tuple[datetime.datetime | None, str | None]:
    """A time of the user as a naive local time (the settings' form). An aware time is converted; a naive one is local.
    A local time that is missing or repeated in the time zone is refused (the settings store a naive local time)."""
    if not isinstance(text, str) or not text.strip():
        return None, "invalid_time"
    try:
        parsed = dt_util.parse_datetime(text.strip())  # raises on an impossible date (30 February)
    except ValueError:
        return None, "invalid_time"
    if parsed is None:
        return None, "invalid_time"
    if parsed.tzinfo is not None:
        local = parsed.astimezone(tz)
        if local.fold == 1:  # the second pass of a repeated hour: the stored local time would mean the first pass
            return None, "ambiguous_local_time"
        return local.replace(tzinfo=None), None
    first = parsed.replace(tzinfo=tz, fold=0)
    second = parsed.replace(tzinfo=tz, fold=1)
    if first.astimezone(datetime.timezone.utc).astimezone(tz).replace(tzinfo=None) != parsed:
        return None, "invalid_time"  # missing (the clock jumps over it)
    if first.utcoffset() != second.utcoffset():
        return None, "ambiguous_local_time"  # repeated (the clock falls back over it)
    return parsed, None


def _whole(value: Any) -> int | None:
    """Whole minutes from a number or a text ("30", 30.0 and 30 are the same); anything else is None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _amount(value: Any) -> tuple[bool, float | None]:
    """(given, number): an amount that is not a finite number is given but None (refused, not ignored)."""
    if value is None or value == "":
        return False, None
    if isinstance(value, bool):
        return True, None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return True, None
    return True, (number if math.isfinite(number) else None)


def _number(value: Any) -> float | None:
    """A number of the settings (None when there is none)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# ---------------------------------------------------------------------- #
# Choosing the battery, the actor, the entities and the permission
# ---------------------------------------------------------------------- #


def _loaded_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED and is_battery_entry(entry) and getattr(entry, "runtime_data", None) is not None
    ]


def _select(hass: HomeAssistant, args: dict[str, Any]) -> tuple[ConfigEntry | None, dict[str, Any] | None]:
    """The one battery the change is for. Two with the same name, or none named while there are several: refused, never the first."""
    entries = _loaded_entries(hass)
    if not entries:
        return None, _refused("not_loaded")
    wanted = args.get("name")
    if isinstance(wanted, str) and wanted.strip():
        matches = [entry for entry in entries if entry.title.casefold() == wanted.strip().casefold()]
        if not matches:
            return None, _refused("unknown_name", valid_names=[entry.title for entry in entries])
        if len(matches) > 1:
            return None, _refused("ambiguous_name", valid_names=[entry.title for entry in matches])
        return matches[0], None
    if len(entries) > 1:
        return None, _refused("ambiguous_name", valid_names=[entry.title for entry in entries])
    return entries[0], None


def _actor(llm_context: Any) -> tuple[Any, ...]:
    """The conversation agent, the platform and the user of a request: a code works only for the one that asked for it."""
    context = getattr(llm_context, "context", None)
    agent = getattr(llm_context, "agent_id", None) or getattr(llm_context, "assistant", None)
    return (agent, getattr(llm_context, "platform", None), getattr(context, "user_id", None))


def _entity_ids(hass: HomeAssistant, entry: ConfigEntry, kind: str) -> tuple[list[str], dict[str, Any] | None]:
    registry = er.async_get(hass)
    found = []
    for domain, key in _ENTITIES[kind]:
        entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}_{key}")
        if entity_id is None:
            return [], _refused("entity_missing", entity=key)
        found.append(entity_id)
    return found, None


async def _permission(hass: HomeAssistant, user_id: str | None, entity_ids: list[str]) -> dict[str, Any] | None:
    """A known user needs the control policy on every entity of the change (administrators have it); no user in the context
    (a conversation without one) is not checked here. An unknown user or a missing entity is refused."""
    if user_id is None:
        return None
    user = await hass.auth.async_get_user(user_id)
    if user is None:
        return _refused("user_unknown")
    for entity_id in entity_ids:
        if not user.permissions.check_entity(entity_id, POLICY_CONTROL):
            return _refused("no_permission", entity=entity_id)
    return None


def _current(entry: ConfigEntry, coordinator: Any) -> bool:
    """The entry is loaded, its coordinator is still this one, and that coordinator is started and not closed."""
    return (
        entry.state is ConfigEntryState.LOADED
        and entry.runtime_data is coordinator
        and bool(getattr(coordinator, "started", False))
        and not coordinator.battery_hold_closed()
    )


# ---------------------------------------------------------------------- #
# The plans: what a change would do, worked out from the state now (no write)
# ---------------------------------------------------------------------- #


def _hold_fingerprint(coordinator: Any, tz: datetime.tzinfo) -> Any:
    status = coordinator.battery_hold_status()
    return (
        tuple(sorted((source, _show(until, tz)) for source, until in status["holds"].items())),
        status["failing"],
        status["automation_test"],
        status["action"],
        status["hold_reason_now"],
    )


def _extra_fingerprint(coordinator: Any, tz: datetime.tzinfo) -> Any:
    return tuple((key, plain(coordinator.settings.get(key))) for key in EXTRA_CONSUMPTION_KEYS)


def _has_period(settings: dict[str, Any]) -> bool:
    return any((_number(settings.get(key)) or 0.0) > 0 for key in EXTRA_CONSUMPTION_NUMBERS) or any(
        isinstance(settings.get(key), datetime.datetime) for key in EXTRA_CONSUMPTION_DATETIMES)


def _restore_text(settings: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo) -> str:
    """What puts back the period that was set before: with the assistant when its limits, its length and its start allow it,
    else the values to set on the dashboard."""
    kw, percent = _number(settings.get(KW)) or 0.0, _number(settings.get(PERCENT)) or 0.0
    start, end = settings.get(START), settings.get(END)
    if kw <= 0 and percent <= 0:
        return ""
    key, amount = (KW, kw) if kw > 0 else (PERCENT, percent)
    unit = "kW" if key == KW else "%"
    dates = isinstance(start, datetime.datetime) and isinstance(end, datetime.datetime)
    text = f"{amount:g} {unit} from {_show(start, tz)} to {_show(end, tz)}" if dates else f"{amount:g} {unit} (no times were set)"
    now_local = now.astimezone(tz).replace(tzinfo=None)
    within = (
        dates and kw <= KW_MAX and percent <= PERCENT_MAX and start > now_local and end - start <= PERIOD_MAX
    )
    if within:
        return f" The period that was set before can be set again with battmind_set_extra_consumption: {text}."
    return (" The period that was set before is outside what the assistant may set (its limits, its length or a start that has "
            f"passed): set it on the dashboard: {text}.")


def _plan_hold(coordinator: Any, args: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo) -> dict[str, Any]:
    minutes = _whole(args.get("minutes"))
    if minutes is None or not HOLD_MIN_MINUTES <= minutes <= HOLD_MAX_MINUTES:
        return _refused("invalid_minutes", minimum=HOLD_MIN_MINUTES, maximum=HOLD_MAX_MINUTES)  # also in code, not only the schema
    status = coordinator.battery_hold_status()
    if status["automation_test"]:
        return _refused("automation_test_running")  # the test holds the sensor: a hold would not show, so none is taken
    if status["failing"]:
        return _refused("calculation_failing")  # a hold is not taken while the calculation keeps failing (battery_hold_set)
    if status["hold_unsupported"]:
        return _refused("not_supported", hold_action=BATTERY_HOLD_ACTION)  # the battery cannot run the hold's action
    mine = status["holds"].get(SOURCE)
    until = now + datetime.timedelta(minutes=minutes)
    if mine is not None and mine >= until:
        return _refused("already_held", held_until=_show(mine, tz))
    others = {source: moment for source, moment in status["holds"].items() if source != SOURCE}
    effects = [
        "The battery does not discharge into the house until then; the house may buy from the grid meanwhile.",
        "Planned sales, grid charging, blocked solar charging, a temperature stop and the old-energy rule are not changed by a hold.",
        "The action the sensor shows changes at once; the plan itself is not calculated again.",
        f"The hold ends at its time, on a reload or restart of Home Assistant, or when the calculation has failed "
        f"{FORCED_ACTION_FAILURES} times in a row (then no hold is taken).",
    ]
    if status["hold_reason_now"] is not None:
        effects.append(f"With the plan's action now ({status['action'] or 'none'}) the hold would change nothing: {status['hold_reason_now']}.")
    if mine is not None:
        effects.append(f"This replaces the hold set by an AI assistant that runs until {_show(mine, tz)}.")
    if others:
        latest = max(others.values())
        effects.append(f"Another source holds the battery until {_show(latest, tz)}: the battery stays held until the later end; "
                       "that hold is not changed.")
    return {
        "kind": "hold",
        "what": f"Hold the battery from discharging for {minutes} minutes",
        "values": {"minutes": minutes},
        "from": {"held_until": _show(mine, tz)},
        "to": {"held_until": _show(until, tz)},
        "until": _show(until, tz),
        "replaces": {"held_until": _show(mine, tz)} if mine is not None else None,
        "other_holds": {source: _show(moment, tz) for source, moment in others.items()},
        "effects": effects,
        "undo": "Release it with battmind_release_battery_hold. The battery then returns to the plan's action, unless another "
                "source still holds it.",
        "fingerprint": _hold_fingerprint(coordinator, tz),
    }


def _plan_release(coordinator: Any, now: datetime.datetime, tz: datetime.tzinfo) -> dict[str, Any]:
    status = coordinator.battery_hold_status()
    mine = status["holds"].get(SOURCE)
    if mine is None:
        return _refused("nothing_to_change")
    others = {source: moment for source, moment in status["holds"].items() if source != SOURCE}
    if others:
        effects = [f"The battery stays held: another source holds it until {_show(max(others.values()), tz)}, and that hold is not changed."]
    else:
        effects = [f"The sensor shows the plan's action again ({status['action'] or 'none'}), unless the plan's action is not held."]
    if status["automation_test"]:
        effects.append("An automation test is running: the sensor shows the test's action until the test ends, so the release shows then.")
    else:
        effects.append("The release shows at once.")
    remaining = mine - now
    minutes_left = int(remaining.total_seconds() // 60)
    if minutes_left >= HOLD_MIN_MINUTES:
        undo = (f"Hold again with battmind_hold_battery for {minutes_left} minutes (the hold ran until {_show(mine, tz)}).")
    else:
        undo = (f"The hold ends at {_show(mine, tz)}, in less than {HOLD_MIN_MINUTES} minutes: a hold can not be taken again for "
                "less than that, so it can not be put back.")
    return {
        "kind": "release",
        "what": "Release the hold that an AI assistant put on the battery",
        "values": {},
        "from": {"held_until": _show(mine, tz)},
        "to": {"held_until": None},
        "until": None,
        "replaces": None,
        "other_holds": {source: _show(moment, tz) for source, moment in others.items()},
        "effects": effects,
        "undo": undo,
        "fingerprint": _hold_fingerprint(coordinator, tz),
    }


def _plan_extra_set(coordinator: Any, args: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo,
                    at_apply: bool = False) -> dict[str, Any]:
    kw_given, kw = _amount(args.get("kw"))
    pc_given, percent = _amount(args.get("percent"))
    if (kw_given and kw is None) or (pc_given and percent is None):
        return _refused("invalid_amount", hint="give a number: kW above 0 up to 20, or a percent above 0 up to 300")
    if (kw is not None and kw < 0) or (percent is not None and percent < 0):
        return _refused("invalid_amount", hint="a negative amount is refused, not ignored")
    positive = [(name, value) for name, value in ((KW, kw), (PERCENT, percent)) if value is not None and value > 0]
    if len(positive) > 1:
        return _refused("both_amounts")
    if not positive:
        return _refused("invalid_amount", hint="give kW or a percent above 0, or clear the period")
    amount_key, amount = positive[0]
    if (amount_key == KW and amount > KW_MAX) or (amount_key == PERCENT and amount > PERCENT_MAX):
        return _refused("amount_above_limit", limit_kw=KW_MAX, limit_percent=PERCENT_MAX)
    now_local = now.astimezone(tz).replace(tzinfo=None, second=0, microsecond=0)
    if args.get("start") in (None, ""):
        start = now_local
    else:
        start, error = _local_time(args.get("start"), tz)
        if error is not None:
            return _refused(error, field="start")
        if not at_apply and start < now_local - START_GRACE:  # judged at the preview; the yes uses the previewed start, moved to now
            return _refused("past_time", field="start")
        start = max(start, now_local)  # a start a few minutes old is now
    if args.get("end") in (None, ""):
        end = next_midnight(start)
    else:
        end, error = _local_time(args.get("end"), tz)
        if error is not None:
            return _refused(error, field="end")
    if end <= now_local:
        return _refused("past_time", field="end")
    if end <= start:
        return _refused("end_not_after_start")
    if end - start > PERIOD_MAX:
        return _refused("period_too_long", limit_days=PERIOD_MAX.days)
    values = {KW: amount if amount_key == KW else 0.0, PERCENT: amount if amount_key == PERCENT else 0.0, START: start, END: end}
    settings = {key: coordinator.settings.get(key) for key in EXTRA_CONSUMPTION_KEYS}
    had = _has_period(settings)
    effects = [
        "The plan is calculated again within a few seconds: a plan question right after may still show the old one.",
        "The new plan may charge the battery before the period starts, and sell or charge differently while it runs.",
        "The period ends at its end time, and then every field is cleared by BattMind.",
    ]
    if had:
        effects.append("This replaces the period that is set now (named under replaces).")
    undo = "Clear it with battmind_clear_extra_consumption. The hours it has covered so far stay out of the consumption history."
    if had:
        undo += _restore_text(settings, now, tz)
    return {
        "kind": "extra_set",
        "what": f"Set extra consumption of {amount:g} {'kW' if amount_key == KW else '%'} from {_show(start, tz)} to {_show(end, tz)}",
        "values": values,
        "from": {key: plain(settings.get(key)) for key in EXTRA_CONSUMPTION_KEYS} if had else None,
        "to": {key: plain(values[key]) for key in values},
        "until": _show(end, tz),
        "replaces": {key: plain(settings.get(key)) for key in EXTRA_CONSUMPTION_KEYS} if had else None,
        "other_holds": {},
        "effects": effects,
        "undo": undo,
        "fingerprint": _extra_fingerprint(coordinator, tz),
    }


def _plan_extra_clear(coordinator: Any, now: datetime.datetime, tz: datetime.tzinfo) -> dict[str, Any]:
    settings = {key: coordinator.settings.get(key) for key in EXTRA_CONSUMPTION_KEYS}
    if not _has_period(settings):
        return _refused("nothing_to_change")
    cleared = {key: 0.0 if key in EXTRA_CONSUMPTION_NUMBERS else None for key in EXTRA_CONSUMPTION_KEYS}
    restore = _restore_text(settings, now, tz)
    return {
        "kind": "extra_clear",
        "what": "Clear the period of extra consumption",
        "values": cleared,
        "from": {key: plain(settings.get(key)) for key in EXTRA_CONSUMPTION_KEYS},
        "to": {key: plain(value) for key, value in cleared.items()},
        "until": None,
        "replaces": None,
        "other_holds": {},
        "effects": [
            "The hours the period has covered are remembered first, so they stay out of the consumption history.",
            "The plan is calculated again without the extra consumption, within a few seconds: a plan question right after may still show the old one.",
        ],
        "undo": f"Put back what was cleared:{restore}" if restore else "Only the times were set, with no amount: there is no extra consumption to put back.",
        "fingerprint": _extra_fingerprint(coordinator, tz),
    }


def _plan(kind: str, args: dict[str, Any], coordinator: Any, now: datetime.datetime, tz: datetime.tzinfo,
          at_apply: bool = False) -> dict[str, Any]:
    if kind == "hold":
        return _plan_hold(coordinator, args, now, tz)
    if kind == "release":
        return _plan_release(coordinator, now, tz)
    if kind == "extra_set":
        return _plan_extra_set(coordinator, args, now, tz, at_apply)
    return _plan_extra_clear(coordinator, now, tz)


# ---------------------------------------------------------------------- #
# Preview and apply
# ---------------------------------------------------------------------- #


def _preview_result(title: str, plan: dict[str, Any], code: str, valid_until: datetime.datetime, reason: str | None = None) -> dict:
    result = {
        "status": "preview",
        "changes_nothing": True,
        "battery": title,
        "what": plan["what"],
        "from": plan["from"],
        "to": plan["to"],
        "until": plan["until"],
        "replaces": plan["replaces"],
        "other_holds": plan["other_holds"],
        "effects": plan["effects"],
        "undo": plan["undo"],
        "code": code,
        "code_valid_until": valid_until.astimezone(_tz()).isoformat(timespec="minutes"),
        "next_step": "Read this preview to the user. Call again with the code only after a clear yes from the user in a new message.",
    }
    if reason is not None:
        result["reason"] = reason
        result["note"] = "The state changed since the first preview: this is a new preview, nothing was changed."
    return result


def _preview(title: str, entry_id: str, kind: str, args: dict[str, Any], coordinator: Any, llm_context: Any,
             now: datetime.datetime, tz: datetime.tzinfo, reason: str | None = None) -> dict[str, Any]:
    plan = _plan(kind, args, coordinator, now, tz)
    if plan.get("status") == "refused":
        return plan
    valid_until = now + CODE_VALID
    pending = Pending(kind=kind, target=entry_id, request=dict(args), values=dict(plan["values"]), fingerprint=plan["fingerprint"],
                      actor=_actor(llm_context), expires=valid_until)
    code = coordinator.control_state.add_pending(pending, now)
    return _preview_result(title, plan, code, valid_until, reason)
