"""Carrying out a previewed change: the writes and the check of what was written."""
from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import EXTRA_CONSUMPTION_KEYS
from ..coordinator.control_state import RATE_LIMIT, ControlState, Pending, plain
from .preview import (
    SOURCE,
    PERIOD_MAX,
    READ_BACK_TOLERANCE,
    START,
    END,
    _refused,
    _tz,
    _show,
    _select,
    _actor,
    _entity_ids,
    _permission,
    _current,
    _extra_fingerprint,
    _plan,
    _preview,
)

_LOGGER = logging.getLogger(__name__)


def _held_by_ai(coordinator: Any) -> datetime.datetime | None:
    return coordinator.battery_hold_status()["holds"].get(SOURCE)


def _apply_values(kind: str, values: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo) -> tuple[dict[str, Any], dict | None]:
    """What an apply writes. A period's start is at least now (the wait for the yes moves it on); a period whose end has passed
    is refused. Other kinds write the previewed values."""
    if kind != "extra_set":
        return dict(values), None
    now_local = now.astimezone(tz).replace(tzinfo=None, second=0, microsecond=0)
    start = max(values[START], now_local)
    end = values[END]
    if end <= now_local:
        return {}, _refused("past_time", field="end")
    if end <= start:
        return {}, _refused("end_not_after_start")
    if end - start > PERIOD_MAX:
        return {}, _refused("period_too_long", limit_days=PERIOD_MAX.days)
    return {**values, START: start}, None


async def _write_hold(entry: ConfigEntry, coordinator: Any, pending: Pending, values: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo) -> dict:
    """Write the hold (or the release), read the held time back and report what it really is."""
    state: ControlState = coordinator.control_state
    kind = pending.kind
    minutes = values.get("minutes", 0)  # a release is 0 minutes: this source's hold is released only
    before = _held_by_ai(coordinator)
    started = dt_util.utcnow()
    answer: dict[str, Any] | None = None
    cancelled = False
    try:
        answer = await coordinator.async_hold_battery(SOURCE, minutes)
    except asyncio.CancelledError:  # e.g. the executor cancelled the job: the read back below says what is set
        cancelled = True
    except Exception:  # noqa: BLE001 - the read back below says what is really set
        _LOGGER.exception("The battery hold of the AI assistant could not be written")
    finished = dt_util.utcnow()
    held = _held_by_ai(coordinator)
    if kind == "hold":  # the job may wait for the lock: its end lies between the call and the answer, plus the minutes
        matches = held is not None and (started + datetime.timedelta(minutes=minutes) - READ_BACK_TOLERANCE <= held
                                        <= finished + datetime.timedelta(minutes=minutes) + READ_BACK_TOLERANCE)
    else:
        matches = held is None
    read = {"hold_by_this_assistant": _show(held, tz), "matches": matches}
    what = plan_what(kind, minutes)
    if not _current(entry, coordinator):
        return {"status": "reloaded", "changed": None, "read_back": read, "what": what}
    if matches:
        state.record(now, now.astimezone(tz).isoformat(timespec="seconds"), "battery hold", _show(before, tz), _show(held, tz))
        _LOGGER.info("The AI assistant changed the battery hold (%s)", kind)
        status = "applied"
    else:
        status = "not_known" if cancelled else "failed"
    result = {"status": status, "changed": None if status == "not_known" else matches, "read_back": read, "what": what,
              "hold_reason": (answer or {}).get("reason")}
    if status == "failed":
        result["reason"] = "write_failed"
    return result


async def _write_extra(entry: ConfigEntry, coordinator: Any, pending: Pending, values: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo) -> dict:
    """Write the period's fields together, read them back and report. A clear first remembers the hours, then the state is checked
    again and the write follows without an await."""
    state: ControlState = coordinator.control_state
    kind = pending.kind
    if kind == "extra_clear":
        await coordinator.async_record_extra_consumption_hours()  # the hours first; never raises
        if pending.expires <= dt_util.utcnow():
            return {"stale": "code_expired"}
        if not _current(entry, coordinator):
            return {"stale": "not_loaded"}
        if _extra_fingerprint(coordinator, tz) != pending.fingerprint:
            return {"stale": "state_changed"}
    previous = {key: coordinator.settings.get(key) for key in EXTRA_CONSUMPTION_KEYS}
    try:
        coordinator.async_apply_extra_consumption(values)
    except Exception:  # noqa: BLE001 - roll back what is still ours, then report
        _LOGGER.exception("The extra consumption could not be written")
        current = {key: coordinator.settings.get(key) for key in EXTRA_CONSUMPTION_KEYS}
        ours = {key: previous[key] for key in values if current.get(key) == values[key]}
        rolled_back = True
        try:
            if ours:
                coordinator.async_apply_extra_consumption(ours)
        except Exception:  # noqa: BLE001 - the read back says what is set
            _LOGGER.exception("The extra consumption could not be rolled back")
            rolled_back = False
        return {"status": "failed", "changed": False, "reason": "write_failed", "read_back": {"rolled_back": rolled_back},
                "what": plan_what(kind, None)}
    now_set = {key: coordinator.settings.get(key) for key in EXTRA_CONSUMPTION_KEYS}
    matches = all(now_set.get(key) == value for key, value in values.items())
    read = {key: plain(now_set[key]) for key in EXTRA_CONSUMPTION_KEYS}
    if not _current(entry, coordinator):
        return {"status": "reloaded", "changed": None, "read_back": read, "what": plan_what(kind, None)}
    if matches:
        state.record(now, now.astimezone(tz).isoformat(timespec="seconds"), "extra consumption",
                     {k: previous[k] for k in EXTRA_CONSUMPTION_KEYS}, now_set)
        _LOGGER.info("The AI assistant changed the extra consumption (%s)", kind)
    result = {"status": "applied" if matches else "failed", "changed": matches, "read_back": read, "what": plan_what(kind, None)}
    if not matches:
        result["reason"] = "write_failed"
    return result


def plan_what(kind: str, minutes: int | None) -> str:
    if kind == "hold":
        return f"battery hold for {minutes} minutes"
    if kind == "release":
        return "battery hold released"
    if kind == "extra_clear":
        return "extra consumption cleared"
    return "extra consumption set"


async def _apply_in_entry(hass: HomeAssistant, entry: ConfigEntry, coordinator: Any, pending: Pending, args: dict[str, Any]) -> dict:
    """The write of an apply: runs in a task the entry owns, one at a time per battery (the lock). The checks after the lock come
    after every wait, and nothing is awaited between the last check and the write."""
    state: ControlState = coordinator.control_state
    tz = _tz()
    async with state.lock:
        entity_ids, error = _entity_ids(hass, entry, pending.kind)
        if error is not None:
            return error
        denied = await _permission(hass, pending.actor[2], entity_ids)  # the only await before the checks below
        now = dt_util.utcnow()
        if pending.expires <= now:
            return _refused("code_expired")
        if not _current(entry, coordinator):
            return _refused("not_loaded")
        if state.rate_limited(now):
            return _refused("rate_limited", limit=RATE_LIMIT, per="hour")
        if denied is not None:
            return denied
        plan = _plan(pending.kind, pending.request, coordinator, now, tz, at_apply=True)
        if plan.get("status") == "refused":
            return plan
        if plan["fingerprint"] != pending.fingerprint:
            return _preview(entry.title, entry.entry_id, pending.kind, pending.request, coordinator,
                            _ActorContext(pending.actor), now, tz, reason="state_changed")
        values, refusal = _apply_values(pending.kind, pending.values, now, tz)
        if refusal is not None:
            return refusal
        if pending.kind in ("hold", "release"):
            result = await _write_hold(entry, coordinator, pending, values, now, tz)
        else:
            result = await _write_extra(entry, coordinator, pending, values, now, tz)
        if result.get("stale") == "state_changed":
            return _preview(entry.title, entry.entry_id, pending.kind, pending.request, coordinator,
                            _ActorContext(pending.actor), now, tz, reason="state_changed")
        if result.get("stale") == "not_loaded":
            return _refused("not_loaded")
        if result.get("stale") == "code_expired":
            return _refused("code_expired")
        result.update({"battery": entry.title, "device_confirmed": False})
        if result.get("changed") is True:  # an undo is offered for a change that was made, never after a failed write
            result["undo"] = plan["undo"]
        if values.get(START) != pending.values.get(START):
            result["start_moved_to"] = _show(values.get(START), tz)  # a start that had passed by now is moved on to now
        return result


class _ActorContext:
    """The actor of a pending preview, as the llm context the preview functions read it from."""

    def __init__(self, actor: tuple[Any, ...]) -> None:
        self.agent_id, self.platform = actor[0], actor[1]
        self.assistant = actor[0]
        self.context = type("Context", (), {"user_id": actor[2]})()


async def _apply(hass: HomeAssistant, entry: ConfigEntry, kind: str, code: str, args: dict[str, Any], llm_context: Any) -> dict:
    coordinator = entry.runtime_data
    pending = coordinator.control_state.take(code)  # single use: gone after any attempt
    now = dt_util.utcnow()
    if pending is None:
        return _refused("code_unknown")
    if pending.expires <= now:
        return _refused("code_expired")
    if pending.kind != kind:
        return _refused("code_wrong_tool")
    if pending.actor != _actor(llm_context):
        return _refused("code_wrong_actor")
    if pending.request != args:
        return _refused("code_altered")
    task = entry.async_create_task(hass, _apply_in_entry(hass, entry, coordinator, pending, args),
                                   name=f"battmind_{entry.entry_id}_ai_change")
    try:
        # shielded: a cancelled caller does not stop the write; the entry waits for the task on unload
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.cancelled():  # the write task itself was cancelled: nothing is assumed about the write
            return {"status": "not_known", "changed": None, "note": "The change was cancelled while it ran. Ask for the status "
                    "(recent_changes) to see what is set; nothing is assumed."}
        raise  # the caller was cancelled: its cancellation goes on; the write still runs in the entry's task


async def _change(hass: HomeAssistant, llm_context: Any, kind: str, args: dict[str, Any]) -> dict[str, Any]:
    entry, error = _select(hass, args)
    if error is not None:
        return error
    coordinator = entry.runtime_data
    code = args.get("confirmation")
    request = {key: value for key, value in args.items() if key not in ("confirmation", "name") and value not in (None, "")}
    if not isinstance(code, str) or not code.strip():
        now = dt_util.utcnow()
        tz = _tz()
        if not _current(entry, coordinator):
            return _refused("not_loaded")
        entity_ids, error = _entity_ids(hass, entry, kind)
        if error is not None:
            return error
        denied = await _permission(hass, getattr(getattr(llm_context, "context", None), "user_id", None), entity_ids)
        if denied is not None:
            return denied
        return _preview(entry.title, entry.entry_id, kind, request, coordinator, llm_context, now, tz)
    return await _apply(hass, entry, kind, code.strip().upper(), request, llm_context)
