"""What the fast alarm battery_not_following judges (management/follow_watch.py), read once a minute on the event loop.

Only states and what the coordinator published already: no I/O, no history and nothing of the engine. None means that nothing may be
judged now: then the battery is not expected to do what the action sensor says, or nothing is known about it."""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

from homeassistant.core import CoreState, State
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, is_site_entry
from ..management.follow_watch import CHARGE, JUDGED_ACTIONS, Reading
from ..utils.power import power_unit_known, unit_factor_to_w
from ..utils.site import site_entry
from .grid_limit import GRID_LIMIT_KEY, battery_charge_watt
from .site import BattMindSite

if TYPE_CHECKING:
    from .coordinator import BattMindCoordinator


def _number(state: State | None) -> float | None:
    try:
        value = float(state.state) if state is not None else None
    except (TypeError, ValueError):
        return None
    return value if value is not None and math.isfinite(value) else None


def _watts(state: State | None) -> float | None:
    """A power sensor in W without its sign, as the engine reads the house and the sun. None without a number or in an unknown unit."""
    value = _number(state)
    if state is None or value is None or not power_unit_known(unit := state.attributes.get("unit_of_measurement")):
        return None
    return abs(value * unit_factor_to_w(unit))


def _action_counts(attributes: dict) -> bool:
    """The published action is the one of a plan that gets through: not a test, not a failed one, not one that has run out (the
    blueprint's fail-safe runs normal operation then)."""
    if attributes.get("automation_test") or attributes.get("calculation_ok") is not True:
        return False
    until = dt_util.parse_datetime(str(attributes.get("valid_until") or ""))
    return until is not None and until.tzinfo is not None and dt_util.utcnow() < until


def _export(coordinator: BattMindCoordinator) -> float | None:
    """The export now (W, an import is negative) from the power sensor of the user's export stop automation, the only one whose sign is
    known. The lowest when there are several; None without a fresh number of each, or with another battery that may be the one that sells."""
    batteries = [entry for entry in coordinator.hass.config_entries.async_entries(DOMAIN) if not is_site_entry(entry) and not entry.disabled_by]
    watcher = coordinator.health_watcher
    sensors = watcher.export_sensors() if watcher is not None and len(batteries) <= 1 else []
    now_ts = dt_util.utcnow().timestamp()
    found = [battery_charge_watt(coordinator.hass.states.get(entity_id), sign == "positive", now_ts) for entity_id, sign in sensors]
    return min((watts for watts in found if watts is not None), default=None) if None not in found else None


def read_following(coordinator: BattMindCoordinator) -> Reading | None:
    hass, config = coordinator.hass, coordinator.config
    action = coordinator.data.get("powerwall_action")
    if action not in JUDGED_ACTIONS or not coordinator.started or hass.state is not CoreState.running:
        return None
    if not _action_counts(coordinator.attributes.get("powerwall_action") or {}) or coordinator.battery_sign_doubted():
        return None
    site = getattr(site_entry(hass), "runtime_data", None)
    if isinstance(site, BattMindSite) and site.grid_off:
        return None  # an outage: the inverter runs the house by itself
    solar, home = config["solar"], config["home"]
    ids = home["entity_ids"]
    if action == CHARGE:
        asked = abs(float(solar["powerwall_charging_power_limit"]))
        if (coordinator.attributes.get(GRID_LIMIT_KEY) or {}).get("reason") != "off":
            limit = coordinator.data.get(GRID_LIMIT_KEY)  # (0 without a measurement; None: not calculated yet)
            asked = min(asked, float(limit)) if isinstance(limit, (int, float)) else 0.0
    else:
        asked = abs(float(solar["powerwall_discharging_power"]))
    power = hass.states.get(ids["powerwall_watt_flow_entity_id"]) if ids["powerwall_watt_flow_entity_id"] else None
    level = hass.states.get(ids["powerwall_battery_level_entity_id"]) if ids["powerwall_battery_level_entity_id"] else None
    solar_w: float | None = 0.0
    if solar_id := solar["entity_ids"]["production_entity_id"]:
        solar_w = _watts(hass.states.get(solar_id))
        if solar_w is None and (sun := hass.states.get("sun.sun")) is not None and sun.state == "below_horizon":
            solar_w = 0.0  # (many inverters are unavailable at night)
    # only a meter that holds what the battery gives the house says what the house uses (not the default setting)
    house = ids["power_consumption_entity_id"] if home["power_consumption_entity_id_include_powerwall_discharging"] else None
    reserve = coordinator.settings.get("usage_reserve")
    return Reading(
        action=action,
        asked_w=asked,
        battery_w=battery_charge_watt(power, bool(home["invert_powerwall_watt_flow_entity_id"]), dt_util.utcnow().timestamp()),
        level=_number(level),
        level_min=max(float(solar["powerwall_battery_level_min"]), float(reserve) if isinstance(reserve, (int, float)) else 0.0),
        level_max=float(solar["powerwall_battery_level_max"]),
        solar_w=solar_w,
        house_w=_watts(hass.states.get(house)) if house else None,
        export_w=None if action == CHARGE else _export(coordinator),
    )
