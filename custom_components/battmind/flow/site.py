"""The site entry's page (the main fuse): its fields, their check, and its options flow.

The fields have the names and ranges of Cable Juice Planner's grid connection: with the protection on, Cable Juice Planner
uses these values instead of its own. A new site is pre-filled from Cable Juice Planner's grid connection when there is one.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector

from ..const import HOME_BATTERY_PRIORITIES, SITE_DEFAULTS, SITE_FIELDS
from ..utils.cjp import cjp_site_options
from .schema import BOOLEAN, _entity, _number

SITE_STEP = "site"
ISLAND_FIELDS = ("grid_available_entity_id", "offgrid_limit")
PHASE_SENSOR_CLASSES = ["current", "power", "apparent_power"]
SITE_SELECTORS: dict[str, Any] = {
    "fuse_protection": BOOLEAN,
    "fuse_l1": _number(6, 400, 1, "A"),
    "fuse_l2": _number(6, 400, 1, "A"),
    "fuse_l3": _number(6, 400, 1, "A"),
    "margin": _number(0, 20, 0.5, "A"),
    "voltage": _number(100, 480, 1, "V"),
    # a current (A, mA), a power (W, kW) or an apparent power (VA, kVA) per phase; an energy sensor is no measurement
    "phase_l1_entity_id": _entity("sensor", device_class=PHASE_SENSOR_CLASSES),  # type: ignore[arg-type]
    "phase_l2_entity_id": _entity("sensor", device_class=PHASE_SENSOR_CLASSES),  # type: ignore[arg-type]
    "phase_l3_entity_id": _entity("sensor", device_class=PHASE_SENSOR_CLASSES),  # type: ignore[arg-type]
    "home_battery_priority": selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(HOME_BATTERY_PRIORITIES), translation_key="home_battery_priority", mode=selector.SelectSelectorMode.DROPDOWN
        )
    ),
    "grid_available_entity_id": _entity("binary_sensor"),
    "offgrid_limit": _number(0, 400, 1, "A"),
}


def site_defaults(hass: HomeAssistant) -> dict[str, Any]:
    """The values of a new site: Cable Juice Planner's grid connection where it has one (its fuse, margin, voltage,
    phase sensors and island fields), else the defaults."""
    values = dict(SITE_DEFAULTS)
    cjp = cjp_site_options(hass) or {}
    for key in SITE_FIELDS:
        if key != "fuse_protection" and cjp.get(key) not in (None, ""):
            values[key] = cjp[key]
    return values


def site_schema(values: dict[str, Any]) -> vol.Schema:
    schema: dict[Any, Any] = {}
    for key in SITE_FIELDS:
        if key.endswith("_entity_id"):
            schema[vol.Optional(key, description={"suggested_value": values.get(key) or None})] = SITE_SELECTORS[key]
        else:
            default = values.get(key, SITE_DEFAULTS[key])
            if key == "home_battery_priority" and default not in HOME_BATTERY_PRIORITIES:
                default = SITE_DEFAULTS[key]
            schema[vol.Required(key, default=default)] = SITE_SELECTORS[key]
    return vol.Schema(schema)


def site_options(user_input: dict[str, Any]) -> dict[str, Any]:
    options: dict[str, Any] = {}
    for key in SITE_FIELDS:
        value = user_input.get(key)
        if key.endswith("_entity_id"):
            options[key] = str(value or "").strip()
        elif key == "fuse_protection":
            options[key] = bool(value)
        elif key == "home_battery_priority":
            options[key] = value if value in HOME_BATTERY_PRIORITIES else SITE_DEFAULTS[key]
        else:
            options[key] = float(value if value is not None else SITE_DEFAULTS[key])
    return options


def site_errors(options: dict[str, Any]) -> dict[str, str]:
    """With the protection on: a sensor on every phase (Cable Juice Planner's cars and a battery on any phase use them) and
    a fuse above the margin on every phase. Off, nothing is checked: nothing is limited."""
    errors: dict[str, str] = {}
    if not options.get("fuse_protection"):
        return errors
    for phase in (1, 2, 3):
        if not options[f"phase_l{phase}_entity_id"]:
            errors[f"phase_l{phase}_entity_id"] = "phase_sensor_required"
        if float(options[f"fuse_l{phase}"]) <= float(options["margin"]):
            errors[f"fuse_l{phase}"] = "fuse_below_margin"
    return errors


class BattMindSiteOptionsFlow(OptionsFlow):
    """Change the main fuse."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_site()

    async def async_step_site(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        # a main fuse saved before the island fields has none: its page starts from Cable Juice Planner's own, so the first save
        # does not clear island settings made there (the site uses BattMind's once BattMind protects the main fuse)
        cjp = cjp_site_options(self.hass) or {}
        island = {key: cjp[key] for key in ISLAND_FIELDS if key in cjp and key not in self.config_entry.options}
        values = {**SITE_DEFAULTS, **island, **self.config_entry.options}
        if user_input is not None:
            options = site_options(user_input)
            if not (errors := site_errors(options)):
                return self.async_create_entry(data=options)
            values = {**values, **options}
        return self.async_show_form(step_id=SITE_STEP, data_schema=site_schema(values), errors=errors)
