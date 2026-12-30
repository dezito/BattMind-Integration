"""Diagnostics (Settings → Devices & services → BattMind → ⋮ → Download diagnostics).

The same anonymised data as the debug export (management/debug_export.py), without the
databases: they can be large, and the debug export has them.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import is_flexible_entry, is_site_entry
from .management.debug_export import async_debug_data, jsonable

# the options of a flexible load that name another entity or entry, or the user's own name of the load (it can name a person or
# a place), and its power: only whether one is set is shown
_FLEXIBLE_REFERENCES = ("running_entity_id", "battery_entry_id", "name", "power_kw")


def _flexible_diagnostics(entry: ConfigEntry) -> dict[str, Any]:
    """A flexible load: its options (references and the name only as set or not), its counters and its plan, without entity ids."""
    options = {
        key: (("<set>" if value else "<unset>") if key in _FLEXIBLE_REFERENCES else value)
        for key, value in entry.options.items()
    }
    result: dict[str, Any] = {"flexible_load": True, "options": options, "disabled": bool(entry.disabled_by)}
    load = getattr(entry, "runtime_data", None)
    if load is None or not hasattr(load, "run_state"):
        return result
    plan = load.plan
    result["runtime"] = {
        "settings_valid": load.settings is not None,
        "power_configured": load.power_kw is not None,
        "window_start": load.iso(load.window_start),
        "window_end": load.iso(load.window_end),
        "done_seconds": round(load.done_seconds, 1),
        "starts_used": load.starts_used,
        "running": load.running,
        "held": load.paused,
        "planning": load.planning,  # the planning switch: on or off
        "running_since": None if load.running_since is None else load.running_since.isoformat(),
        "reason": load.reason,
        "calculations": load.calculations,
        # the main fuse's part (not the current it needs: that is the power, which is shown only as set or not)
        **({} if load.fuse is None else {"fuse": {
            **load.fuse.data(), "status": load.fuse.status, "phases": load.fuse.phases, "pausable": load.fuse.pausable, "late": load.fuse_late(dt_util.utcnow()),
        }}),
        "plan": None if plan is None else {
            "status": plan.status,
            "reason": plan.reason,
            "runs": load.runs_iso(),
            "need_seconds": round(plan.need_seconds, 1),
            "planned_seconds": round(plan.planned_seconds, 1),
            "remaining_seconds": round(plan.remaining_seconds, 1),
            "mandatory_only": plan.mandatory_only,
            "cost_index": plan.cost_index,
            "known_until": load.iso(plan.known_until),
            "resolution_minutes": plan.resolution_minutes,
        },
    }
    return result


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    if is_site_entry(entry):
        # the main fuse: its options only (sensor names, no states)
        return {"site": True, "options": dict(entry.options), "disabled": bool(entry.disabled_by)}
    if is_flexible_entry(entry):
        return _flexible_diagnostics(entry)
    data, redactor = await async_debug_data(hass, entry.runtime_data, dt_util.now(), databases=False)
    return await hass.async_add_executor_job(jsonable, data, redactor)
