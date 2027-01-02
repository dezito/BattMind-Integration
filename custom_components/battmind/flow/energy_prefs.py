"""Suggest the solar and battery power sensors and the battery size from the Energy dashboard of Home Assistant (nothing
is saved here).

The dashboard's sources are read through the energy manager API only; its storage file is never opened. The names of the
types and keys here are those from before Home Assistant 2027.1 (utils/energy_dashboard.py translates). A suggestion is
made only when the answer is unambiguous: exactly one source of the type, a power sensor that exists in Home Assistant
and has a unit the integration reads as a power (the same rule as flow/detection.py), and - with ``skip_used`` - no
other config entry of the same integration already uses that sensor for the same field. Anything else gives no
suggestion. An error or an unexpected shape of the sources (not a list, a source that is not a mapping) gives no
suggestions at all; an unexpected value of one source only gives no suggestion for its own field.

Battery power: a plain ``stat_rate`` in ``power_config`` is used as it is. For an inverted, a two-sensor or a
per-direction setup (``stat_rate_from_grid``, ``stat_rate_from_solar``, ``stat_rate_to_home``, ``stat_rate_to_grid``,
Home Assistant 2026.12+) the top-level ``stat_rate`` (the sensor Home Assistant generates for it) is used, and only when
it exists. A ``power_config`` that is not a mapping, or a mapping with none of these keys (or with a key whose value is
not a string), gives no battery suggestion. The sign of the battery power is never taken from the dashboard: the caller
reads it from the recorder.

Battery size: the battery's usable capacity in kWh, from its ``capacity`` or from the state of its ``entity_capacity``
sensor in an energy unit (converted to kWh). It is rounded down to 0.1 kWh (a conservative value) and only suggested
between 0.1 and 1000 kWh (the battery size field of both integrations); a missing, unavailable or non-numeric value or
another unit gives none. With
``skip_used`` it is not suggested when the battery's power sensor is left out because another entry uses it: the size
belongs to that battery.

BattMind and Cable Juice Planner have the same file; change both together.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any

from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_conversion import EnergyConverter

from ..utils.energy_dashboard import energy_dashboard_sources
from .detection import unit_factor_to_w

_LOGGER = logging.getLogger(__name__)

SOLAR_POWER = "solar_power"  # the solar source's power sensor
BATTERY_POWER = "battery_power"  # the battery source's power sensor
BATTERY_CAPACITY = "battery_capacity"  # the battery source's usable capacity in kWh

# the battery's power per direction (Home Assistant 2026.12+): Home Assistant generates one power sensor from them
_DIRECTION_RATES = ("stat_rate_from_grid", "stat_rate_from_solar", "stat_rate_to_home", "stat_rate_to_grid")
_CAPACITY_KWH = (0.1, 1000.0)  # the range of the battery size field in both integrations


def _power_sensor(hass: HomeAssistant, entity_id: Any) -> bool:
    """A sensor of Home Assistant whose unit is a power unit (kWh and units without a unit are not)."""
    if not isinstance(entity_id, str) or not entity_id.startswith("sensor."):
        return False  # a statistic id such as "tibber:power" is not an entity
    state = hass.states.get(entity_id)
    if state is None:
        return False
    unit = state.attributes.get("unit_of_measurement")
    return isinstance(unit, str) and unit_factor_to_w(unit) is not None


def _sources_of(data: Mapping[str, Any], kind: str) -> list[Mapping[str, Any]]:
    """The sources of one type; a source that is not a mapping is an unexpected shape and raises."""
    sources = energy_dashboard_sources(data)
    if not isinstance(sources, list) or not all(isinstance(source, Mapping) for source in sources):
        raise ValueError("unexpected sources")
    return [source for source in sources if source.get("type") == kind]


def _battery_sensor(battery: Mapping[str, Any]) -> Any:
    """The power sensor of a battery source, or None when its power configuration is not one this reads."""
    if "power_config" not in battery:
        return battery.get("stat_rate")  # a plain stat_rate of the source
    config = battery["power_config"]
    if not isinstance(config, Mapping):
        return None  # an unexpected shape: no suggestion, and not the top-level stat_rate
    if "stat_rate" in config:
        return config["stat_rate"]
    inverted = isinstance(config.get("stat_rate_inverted"), str)
    two_sensors = isinstance(config.get("stat_rate_from"), str) and isinstance(config.get("stat_rate_to"), str)
    directions = any(isinstance(config.get(key), str) for key in _DIRECTION_RATES)
    if inverted or two_sensors or directions:
        return battery.get("stat_rate")  # the sensor Home Assistant generates for an inverted, two-sensor or direction setup
    return None  # none of the keys, or one of them is not a string


def _capacity_sensor_kwh(hass: HomeAssistant, entity_id: Any) -> float | None:
    """The state of a capacity sensor in kWh; None unless it is a number in an energy unit."""
    if not isinstance(entity_id, str) or not entity_id.startswith("sensor."):
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if not isinstance(unit, str) or unit not in EnergyConverter.VALID_UNITS:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None  # unavailable, unknown or not a number
    if not math.isfinite(value):
        return None
    return EnergyConverter.convert(value, unit, UnitOfEnergy.KILO_WATT_HOUR)


def _battery_capacity(hass: HomeAssistant, battery: Mapping[str, Any]) -> float | None:
    """The usable capacity of a battery source in kWh (its capacity, or its capacity sensor), or None."""
    if "capacity" in battery:
        value = battery["capacity"]
        kwh = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    else:
        kwh = _capacity_sensor_kwh(hass, battery.get("entity_capacity"))
    if kwh is None or not math.isfinite(kwh):
        return None
    kwh = math.floor(round(kwh * 10, 6)) / 10  # down to 0.1 kWh; round() first keeps 13.5 from becoming 13.4999...
    return kwh if _CAPACITY_KWH[0] <= kwh <= _CAPACITY_KWH[1] else None


def _candidates(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, Any]:
    """The power sensor of the one solar source and of the one battery source (before the checks of their states), and
    the battery's size."""
    found: dict[str, Any] = {}
    solar = _sources_of(data, "solar")
    if len(solar) == 1:
        found[SOLAR_POWER] = solar[0].get("stat_rate")
    batteries = _sources_of(data, "battery")
    if len(batteries) == 1:
        found[BATTERY_POWER] = _battery_sensor(batteries[0])
        found[BATTERY_CAPACITY] = _battery_capacity(hass, batteries[0])
    return found


async def async_energy_suggestions(
    hass: HomeAssistant, domain: str, option_keys: Mapping[str, str], *, skip_used: bool = True
) -> dict[str, Any]:
    """The suggestions: the power sensors by SOLAR_POWER / BATTERY_POWER (entity ids) and the battery size by
    BATTERY_CAPACITY (kWh); only the keys that have a suggestion are returned.

    domain: the integration whose config entries are checked. option_keys: the option that each suggestion key fills in
    that integration's entries; a key missing here gets no suggestion. skip_used: a sensor that another config entry of
    the domain already uses for the same field is not suggested (True), or is suggested anyway (False); the battery size
    then follows the battery's power sensor.
    """
    if "energy" not in hass.config.components:
        return {}
    try:
        from homeassistant.components.energy.data import async_get_manager  # noqa: PLC0415

        manager = await async_get_manager(hass)
        if manager.data is None:
            return {}
        found = _candidates(hass, manager.data)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not read the Energy dashboard for the suggestions: %s", err)
        return {}

    entries = hass.config_entries.async_entries(domain)

    def used(key: str) -> bool:
        """Another config entry already uses the sensor found for this key, for the same field."""
        option_key, entity_id = option_keys.get(key), found.get(key)
        return (
            skip_used and option_key is not None and entity_id is not None
            and any(entry.options.get(option_key) == entity_id for entry in entries)
        )

    suggestions: dict[str, Any] = {}
    for key in (SOLAR_POWER, BATTERY_POWER):
        entity_id = found.get(key)
        if key in option_keys and _power_sensor(hass, entity_id) and not used(key):
            suggestions[key] = entity_id
    capacity = found.get(BATTERY_CAPACITY)
    if capacity is not None and BATTERY_CAPACITY in option_keys and not used(BATTERY_POWER):
        suggestions[BATTERY_CAPACITY] = capacity  # not when another entry uses the battery: the size is that battery's
    return suggestions
