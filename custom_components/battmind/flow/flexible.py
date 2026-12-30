"""The flexible load entry's page: its fields, their check, and its options flow.

A flexible load is a config entry of its own (data.flexible_load). It plans when the load runs, in the cheapest part of its
window, on the real prices of the battery entry it names; BattMind never switches the load (the user's automation follows the
binary sensor). The entity prefix is chosen once, when the entry is made.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from ..const import (
    CONF_ENTITY_PREFIX,
    DOMAIN,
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
    FLEXIBLE_POWER_SENSOR_KEYS,
    FLEXIBLE_POWER_STEP_KW,
    FLEXIBLE_RUNNING_DOMAINS,
    FLEXIBLE_TITLE,
    is_battery_entry,
)
from ..utils.flexible_fuse import fits_ever, load_amps, start_amps
from ..utils.flexible_options import flexible_errors, flexible_fuse, flexible_fuse_phases, flexible_options, flexible_power
from ..utils.grid_limit import BATTERY_PHASES
from ..utils.site import protected_site
from .schema import BOOLEAN, _number

FLEXIBLE_STEP = "flexible_load"


def battery_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """BattMind's home batteries that are not disabled (their prices are what a flexible load is planned on: a disabled battery
    has none)."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)
        if is_battery_entry(entry)
    ]


def flexible_title(name: str) -> str:
    return FLEXIBLE_TITLE.format(name=name)


def flexible_defaults(hass: HomeAssistant) -> dict[str, Any]:
    """The values of a new flexible load: the whole day, the first battery."""
    batteries = battery_entries(hass)
    return {**FLEXIBLE_DEFAULTS, "battery_entry_id": batteries[0].entry_id if batteries else ""}


def flexible_schema(hass: HomeAssistant, values: dict[str, Any], *, prefix: str | None = None) -> vol.Schema:
    """The page; with `prefix` (not None) the entity prefix is asked first (only when the entry is made)."""
    batteries = battery_entries(hass)
    battery_ids = [entry.entry_id for entry in batteries]
    battery = values.get("battery_entry_id")
    schema: dict[Any, Any] = {}
    if prefix is not None:
        schema[vol.Required(CONF_ENTITY_PREFIX, description={"suggested_value": prefix or None})] = selector.TextSelector()
    schema[vol.Required("name", description={"suggested_value": values.get("name") or None})] = selector.TextSelector()
    schema[vol.Required("battery_entry_id", default=battery if battery in battery_ids else (battery_ids[0] if battery_ids else vol.UNDEFINED))] = (
        selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[selector.SelectOptionDict(value=entry.entry_id, label=entry.title) for entry in batteries],
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
    )
    schema[vol.Required("hours", default=values.get("hours", FLEXIBLE_DEFAULTS["hours"]))] = _number(
        FLEXIBLE_HOURS_RANGE[0], FLEXIBLE_HOURS_RANGE[1], FLEXIBLE_HOURS_STEP, "h"
    )
    for key in ("window_start", "window_end"):
        schema[vol.Required(key, default=values.get(key) or FLEXIBLE_DEFAULTS[key])] = selector.TimeSelector()
    schema[vol.Required("min_run_minutes", default=values.get("min_run_minutes", FLEXIBLE_DEFAULTS["min_run_minutes"]))] = _number(
        0, FLEXIBLE_MIN_RUN_MAX, 1, "min"
    )
    schema[vol.Required("contiguous", default=bool(values.get("contiguous", FLEXIBLE_DEFAULTS["contiguous"])))] = BOOLEAN
    schema[vol.Required("max_starts", default=values.get("max_starts", FLEXIBLE_DEFAULTS["max_starts"]))] = _number(
        0, FLEXIBLE_MAX_STARTS_MAX, 1
    )
    schema[vol.Optional("running_entity_id", description={"suggested_value": values.get("running_entity_id") or None})] = (
        selector.EntitySelector(selector.EntitySelectorConfig(domain=FLEXIBLE_RUNNING_DOMAINS))
    )
    # optional, no default: an empty field stores no power (see utils/flexible_options.py)
    schema[vol.Optional(FLEXIBLE_POWER_KEY, description={"suggested_value": values.get(FLEXIBLE_POWER_KEY)})] = _number(
        FLEXIBLE_POWER_STEP_KW, FLEXIBLE_POWER_MAX_KW, FLEXIBLE_POWER_STEP_KW, "kW"
    )
    # the main fuse: off, no phases and may be paused are what a load without these options has
    schema[vol.Required(FLEXIBLE_FUSE_KEY, default=flexible_fuse(values))] = BOOLEAN
    phases = values.get(FLEXIBLE_FUSE_PHASES_KEY)
    schema[vol.Optional(FLEXIBLE_FUSE_PHASES_KEY, description={"suggested_value": phases if phases in BATTERY_PHASES else None})] = (
        selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(BATTERY_PHASES), translation_key="grid_battery_phases", mode=selector.SelectSelectorMode.DROPDOWN
            )
        )
    )
    schema[vol.Required(FLEXIBLE_FUSE_PAUSE_KEY, default=values.get(FLEXIBLE_FUSE_PAUSE_KEY) is not False)] = BOOLEAN
    return vol.Schema(schema)


def foreign_entity_ids(hass: HomeAssistant, entity_ids: Iterable[str]) -> list[str]:
    """The ids of these entities that already belong to something else: another platform, or a state with no registry entry.
    BattMind's own entities (the platform DOMAIN) are not foreign."""
    ent_reg = er.async_get(hass)
    found = []
    for entity_id in entity_ids:
        entry = ent_reg.async_get(entity_id)
        if (entry is not None and entry.platform != DOMAIN) or (entry is None and hass.states.get(entity_id)):
            found.append(entity_id)
    return found


def flexible_page_errors(hass: HomeAssistant, options: dict[str, Any]) -> dict[str, str]:
    """flexible_errors(), the battery (it must be one of BattMind's home batteries), and the main fuse: a load that could not
    even start alone on its phases would never run."""
    errors = flexible_errors(options)
    if options.get("battery_entry_id") not in {entry.entry_id for entry in battery_entries(hass)}:
        errors["battery_entry_id"] = "battery_required"
    if flexible_fuse(options) and not errors and not _fits_the_fuse(hass, options):
        errors[FLEXIBLE_FUSE_KEY] = "fuse_too_small"
    return errors


def _fits_the_fuse(hass: HomeAssistant, options: dict[str, Any]) -> bool:
    """The load could start with nothing else on its phases (also when no main fuse is protected: then nothing is checked)."""
    site, power, phases = protected_site(hass), flexible_power(options), flexible_fuse_phases(options)
    if site is None or power is None or phases is None:
        return True
    fuses = (float(site["fuse_l1"] or 0.0), float(site["fuse_l2"] or 0.0), float(site["fuse_l3"] or 0.0))
    needed = start_amps(load_amps(power, phases, float(site["voltage"] or 0.0) or 230.0))
    return fits_ever(needed, phases, fuses, float(site["margin"] or 0.0))


class BattMindFlexibleOptionsFlow(OptionsFlow):
    """Change a flexible load (its prefix stays). Saving reloads the entry (the update listener)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_flexible_load()

    async def async_step_flexible_load(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        values = {**FLEXIBLE_DEFAULTS, **self.config_entry.options}
        if user_input is not None:
            options = flexible_options(user_input)
            errors = flexible_page_errors(self.hass, options)
            prefix = self.config_entry.data.get(CONF_ENTITY_PREFIX, "")
            if (
                FLEXIBLE_POWER_KEY in options
                and FLEXIBLE_POWER_KEY not in self.config_entry.options  # added now: a power already saved keeps its entities
                and not errors
                and foreign_entity_ids(self.hass, [f"sensor.{prefix}_{key}" for key in FLEXIBLE_POWER_SENSOR_KEYS])
            ):
                errors[FLEXIBLE_POWER_KEY] = "power_entities_exist"  # the planned cost or energy belongs to something else
            if not errors:
                # the title and the options in one update: one call of the update listener, one reload (the options the
                # flow stores next are then the same and change nothing)
                self.hass.config_entries.async_update_entry(self.config_entry, title=flexible_title(options["name"]), options=options)
                return self.async_create_entry(data=options)
            values = {**values, **options}
            for key in (FLEXIBLE_POWER_KEY, FLEXIBLE_FUSE_KEY, FLEXIBLE_FUSE_PHASES_KEY, FLEXIBLE_FUSE_PAUSE_KEY):
                if key not in options:
                    values.pop(key, None)  # cleared: do not show the stored value again
        return self.async_show_form(
            step_id=FLEXIBLE_STEP,
            data_schema=flexible_schema(self.hass, values),
            errors=errors,
            description_placeholders={"prefix": self.config_entry.data.get(CONF_ENTITY_PREFIX, "")},
        )
