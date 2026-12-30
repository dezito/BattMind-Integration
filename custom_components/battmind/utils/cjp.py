"""The chargers of Cable Juice Planner, whose consumption BattMind leaves out of the house consumption, and its grid
connection (the "site" entry): what its cars hand to the home battery (coordinator/grid_limit.py), and its fuse to pre-fill
BattMind's own site. With BattMind's site protecting the fuse, Cable Juice Planner reads that site instead of its own fields."""
from __future__ import annotations

import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant

_LOGGER = logging.getLogger(__name__)

CJP_DOMAIN = "cable_juice_planner"
# the options of CJP's site entry a new BattMind site is pre-filled with, with CJP's own defaults (its const/site.py
# SITE_DEFAULTS): the fuse per phase (A), the margin kept free (A), the phase voltage, the phase sensors and the island fields
CJP_SITE_DEFAULTS: dict[str, Any] = {
    "fuse_l1": 25.0,
    "fuse_l2": 25.0,
    "fuse_l3": 25.0,
    "margin": 1.0,
    "voltage": 230.0,
    "phase_l1_entity_id": "",
    "phase_l2_entity_id": "",
    "phase_l3_entity_id": "",
    "grid_available_entity_id": "",
    "offgrid_limit": 0.0,
}
# the method of CJP's running site (hass.data[CJP_DOMAIN]["site"]) that tells what its cars hand to the home battery per grid
# phase; an older CJP has none
CJP_BATTERY_SHARE = "home_battery_share"
# the methods of the same site that tell the house current per grid phase (the meter less its cars, the batteries still in it) and
# the power its cars are given; an older CJP has none
CJP_HOUSE_CURRENT = "house_current"
CJP_CARS_ALLOCATED = "allocated_watt"
CJP_CARS_DRAW = "cars_draw"
# sent by CJP's site when a car's plan, its current or a phase sensor changed (after the new values are stored)
CJP_SIGNAL_SITE_UPDATE = "cable_juice_planner_site_update"
# The option of a CJP car entry with the power sensor of its charger: charger_power_entity_id, or the old misspelled
# power_consumtion_entity_id while CJP has not migrated the entry. Never read power_consumption_entity_id: in CJP
# that option is the HOUSE consumption sensor.
CJP_CHARGER_POWER_KEYS = ("charger_power_entity_id", "power_consumtion_entity_id")
# The option of a CJP car entry that says whether the house consumption sensor includes its charger (default True). A car
# with False has its charger on its own meter: the house consumption does not include it, so there is nothing to subtract.
CJP_CHARGER_IN_HOUSE_METER_KEY = "charger_in_house_meter"


def is_cjp_car_entry(entry) -> bool:
    """A Cable Juice Planner entry that is a car: not the grid connection ("site") and, from Cable Juice Planner 2.0, not a charger
    ("charger_unit": an entry of its own, without options; the same rule as CJP's is_car_entry)."""
    return not entry.data.get("site") and not entry.data.get("charger_unit")


def cjp_charger_power_entities(hass: HomeAssistant, *, include_own_meter: bool = False) -> list[str]:
    """The power sensors of the chargers of Cable Juice Planner, sorted and without repeats.

    Read from the config entries, not from a running CJP, so the answer is the same whatever order the integrations start in.
    1.x and 2.x alike: the options of every car (a 2.0 car has the sensor and the settings of the charger it is on NOW in its own
    options: data current_charger, else default_charger). From 2.0 also the other chargers, the charger entries
    (data entities.charger_power_entity_id) that no enabled car is on now; their own-meter setting is the charger's own
    (data settings.charger_in_house_meter, CJP's shared_values(): never a car's option, which is about another charger). A charger
    on its own meter that no car is on is left out of both lists: it is not at the house now, so there is nothing to
    subtract or to check. The shared site entry (no charger) and disabled entries are left out, and so are chargers on their own meter
    (CJP option charger_in_house_meter False) unless include_own_meter: the house consumption does not include
    them, so there is nothing to subtract, but they are still chargers.
    """
    found: set[str] = set()
    entries = [entry for entry in hass.config_entries.async_entries(CJP_DOMAIN) if not entry.data.get("site") and not entry.disabled_by]
    cars = [entry for entry in entries if is_cjp_car_entry(entry)]
    for entry in cars:
        if not include_own_meter and entry.options.get(CJP_CHARGER_IN_HOUSE_METER_KEY, True) is False:
            continue
        for key in CJP_CHARGER_POWER_KEYS:
            entity_id = entry.options.get(key)
            if isinstance(entity_id, str) and entity_id.strip():
                found.add(entity_id.strip())
                break
    on_now = {charger_id for car in cars if (charger_id := car.data.get("current_charger") or car.data.get("default_charger"))}
    for charger in entries:
        if is_cjp_car_entry(charger) or charger.entry_id in on_now:
            continue  # (a charger a car is on now is read from that car, above)
        entity_id = (charger.data.get("entities") or {}).get("charger_power_entity_id")
        if not isinstance(entity_id, str) or not entity_id.strip():
            continue
        if (charger.data.get("settings") or {}).get(CJP_CHARGER_IN_HOUSE_METER_KEY, True) is False:
            continue
        found.add(entity_id.strip())
    return sorted(found)


def cjp_site_options(hass: HomeAssistant) -> dict[str, Any] | None:
    """The fuse and island options of Cable Juice Planner's grid connection (the site entry, data site: one at most), with CJP's
    defaults, when it is enabled; else None. Only to pre-fill BattMind's own site (flow/site.py): the fuse BattMind uses is
    always its own site's."""
    for entry in hass.config_entries.async_entries(CJP_DOMAIN):
        if not entry.data.get("site") or entry.disabled_by:
            continue
        return {**CJP_SITE_DEFAULTS, **{key: entry.options[key] for key in CJP_SITE_DEFAULTS if key in entry.options}}
    return None


def cjp_battery_share(hass: HomeAssistant, priority: str) -> list[float] | None:
    """What Cable Juice Planner's cars hand to the home battery per grid phase (A), from CJP's running site: positive what the
    cars behind the battery draw now (CJP limits them when the battery takes it), negative what cars ahead of it still
    want. priority: BattMind's site's home battery priority (which cars are ahead of the battery), passed to CJP. None
    when CJP does not run a site, is older (no such method) or gives no three finite numbers: the battery then shares the
    fuse with the cars as they are, it takes nothing from them."""
    site = (hass.data.get(CJP_DOMAIN) or {}).get("site")
    method = getattr(site, CJP_BATTERY_SHARE, None)
    if not callable(method):
        return None
    try:
        share = method(priority)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Cable Juice Planner gave no share for the home battery", exc_info=True)
        return None
    if not isinstance(share, (list, tuple)) or len(share) != 3:
        return None
    try:
        values = [float(value) for value in share]
    except (TypeError, ValueError):
        return None
    return values if all(math.isfinite(value) for value in values) else None


def _cjp_site_call(hass: HomeAssistant, name: str) -> Any:
    """What a method of CJP's running site gives; None when CJP runs no site, is older (no such method) or the call fails."""
    site = (hass.data.get(CJP_DOMAIN) or {}).get("site")
    method = getattr(site, name, None)
    if not callable(method):
        return None
    try:
        return method()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Cable Juice Planner's site gave no %s", name, exc_info=True)
        return None


def _loading(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """An entry of CJP that is loaded or unloaded now, or whose turn has not come while Home Assistant starts."""
    return not entry.disabled_by and (
        entry.state in (ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.UNLOAD_IN_PROGRESS)
        or (entry.state is ConfigEntryState.NOT_LOADED and hass.state is not CoreState.running)
    )


def cjp_loading(hass: HomeAssistant) -> list[str]:
    """The entries (ids) of CJP's grid connection and its cars that are still to come: loaded or reloaded now, tried again later, or
    loaded while Home Assistant starts (CJP calculates its cars once Home Assistant runs). What the cars draw is then not known, and
    that is not "no cars". Empty without a grid connection (nothing would tell it later either). An entry can be here for as long as
    it is tried again: the caller sets the limit (coordinator/grid_limit.py)."""
    entries = [
        entry for entry in hass.config_entries.async_entries(CJP_DOMAIN)
        if not entry.disabled_by and (entry.data.get("site") or is_cjp_car_entry(entry))
    ]
    if not any(entry.data.get("site") for entry in entries):
        return []
    return [
        entry.entry_id for entry in entries
        if _loading(hass, entry) or entry.state is ConfigEntryState.SETUP_RETRY
        or (entry.state is ConfigEntryState.LOADED and hass.state is not CoreState.running)
    ]


def cjp_cars_unknown(hass: HomeAssistant) -> bool:
    """CJP's running site has the methods that tell what its cars draw and still want, and one of them gives no numbers now (a
    phase sensor without a reading, an error), or its site is still to be loaded: that is not "no cars". An older CJP without a
    method is not meant, nor a site that is disabled or failed to load."""
    site = (hass.data.get(CJP_DOMAIN) or {}).get("site")
    if site is None:
        return any(entry.data.get("site") and _loading(hass, entry) for entry in hass.config_entries.async_entries(CJP_DOMAIN))
    return (callable(getattr(site, CJP_BATTERY_SHARE, None)) and cjp_battery_share(hass, "cars_first") is None) or (
        callable(getattr(site, CJP_HOUSE_CURRENT, None)) and cjp_house_current(hass) is None
    )


def cjp_site_runs(hass: HomeAssistant) -> bool:
    """Cable Juice Planner runs a grid connection: it may give a car current at any time."""
    return (hass.data.get(CJP_DOMAIN) or {}).get("site") is not None


def cjp_house_current(hass: HomeAssistant) -> list[float] | None:
    """The house's current per grid phase (A) by CJP's running site: what the phase sensors show less what its cars draw
    (the home battery is still in it). None without CJP's site, with an older CJP, or while its phase sensors don't measure:
    never 0 and never the fuse."""
    value = _cjp_site_call(hass, CJP_HOUSE_CURRENT)
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    try:
        values = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    return values if all(math.isfinite(item) for item in values) else None


def cjp_cars_draw(hass: HomeAssistant) -> dict[str, list[float]] | None:
    """What each of CJP's cars behind the phase sensors draws now per grid phase (A) by its charger's own power sensor, by a key that
    is the same for a car from call to call. A car whose draw is not known is not in it. None without CJP's site, with an older CJP
    (no such method), or when what it gives is no such table."""
    value = _cjp_site_call(hass, CJP_CARS_DRAW)
    if not isinstance(value, dict):
        return None
    draws: dict[str, list[float]] = {}
    for car, amps in value.items():
        if not isinstance(amps, (list, tuple)) or len(amps) != 3:
            return None
        if any(isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item) or item < 0 for item in amps):
            return None
        draws[str(car)] = [float(item) for item in amps]
    return draws


def cjp_cars_allocated(hass: HomeAssistant) -> int | None:
    """The power CJP's cars are given now (W); None without CJP's site, with an older CJP or without a finite number."""
    value = _cjp_site_call(hass, CJP_CARS_ALLOCATED)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return int(round(value))
