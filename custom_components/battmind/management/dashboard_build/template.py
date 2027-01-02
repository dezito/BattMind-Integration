"""The dashboard template and its includes, and which of its entities a configuration has."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ...const import unsupported_actions, unsupported_switches
from ...utils.solar_forecast import KEY_SEMANTICS
from ...prices import price_dashboard_entities

TEMPLATE = Path(__file__).parent.parent.parent / "dashboard" / "battmind.yaml"

_INCLUDE = re.compile(r"^(?P<indent> *)# @include (?P<name>\S+) *$", re.MULTILINE)
_SOLCAST_DAYS = ("tomorrow", "day_3", "day_4", "day_5", "day_6", "day_7")


def expand_includes(text: str, directory: Path = TEMPLATE.parent) -> str:
    """Replace every ``# @include <file>`` line by the lines of directory/<file>, indented like the marker.

    The price chart is such a file, dashboard/price_chart.yaml. A missing file raises: a card must never vanish silently.
    """

    def expand(match: re.Match[str]) -> str:
        lines = (directory / match["name"]).read_text(encoding="utf-8").removesuffix("\n").split("\n")
        return "\n".join(f"{match['indent']}{line}" if line else "" for line in lines)

    return _INCLUDE.sub(expand, text)


def template_text() -> str:
    """The dashboard template with its included files (blocking file I/O). Everything reads the template through this."""
    return expand_includes(TEMPLATE.read_text(encoding="utf-8"))


def external_entities(config: dict[str, Any], forecast_platform: str | None = None) -> dict[str, str]:
    """Template entity id -> configured entity id ("" = not configured).

    forecast_platform: the integration of the solar forecast sensor (entity registry), None when unknown.
    """
    prices = config["prices"]["entity_ids"]
    home = config["home"]["entity_ids"]
    production = config["solar"]["entity_ids"]["production_entity_id"]
    storm_warning, storm_gusts = home.get("storm_warning_entity_id"), home.get("storm_gust_entity_id")
    mapping = {
        # status section on the overview
        "sensor.powerwall_charge": home["powerwall_battery_level_entity_id"],
        "sensor.powerwall_battery_now": home["powerwall_watt_flow_entity_id"],
        "sensor.house_power_consumption": home["power_consumption_entity_id"],
        "sensor.solar_power_production": production,
        # only created with solar production (sensor.py); the prefix is replaced afterwards
        "sensor.battmind_kwh_charged_by_solar": "sensor.battmind_kwh_charged_by_solar" if production else "",
        # only created with a storm warning entity or a weather entity for its gusts (sensor.py; the number needs the first one):
        # without them the storm section is left out. storm_warning_gusts is no entity: the rows that only the gusts fill
        "sensor.battmind_storm_warning": "sensor.battmind_storm_warning" if storm_warning or storm_gusts else "",
        "sensor.battmind_storm_warning_gusts": "sensor.battmind_storm_warning" if storm_gusts else "",
        "number.battmind_storm_cover_hours": "number.battmind_storm_cover_hours" if storm_warning else "",
        # the caution with the solar forecast only means something with a forecast: without one its switch and card are left out
        "switch.battmind_solar_forecast_caution": (
            "switch.battmind_solar_forecast_caution" if config["solar"]["entity_ids"]["forecast_entity_id"] else ""
        ),
        **price_dashboard_entities(prices),
    }
    # Solcast: forecast_today plus the per-day sensors next to it. The charts read their detailedHourly, which
    # Forecast.Solar and Helios Forecast don't have (and Forecast.Solar's energy_production_today would match the
    # _today rule): with those the Solcast entities stay unmapped, so the charts show no solar forecast
    forecast = config["solar"]["entity_ids"]["forecast_entity_id"] if forecast_platform not in KEY_SEMANTICS else ""
    base = forecast[: -len("today")] if forecast.endswith("_today") else ""
    mapping["sensor.solcast_pv_forecast_forecast_today"] = forecast
    for day in _SOLCAST_DAYS:
        mapping[f"sensor.solcast_pv_forecast_forecast_{day}"] = f"{base}{day}" if base else ""
    return mapping


# settings only used by the rules of an action: hidden with the rule switches when the action is unsupported
_ACTION_SETTINGS = {
    "grid_charging": (
        "number.battmind_cheap_price_periods",
        "number.battmind_cheap_price_period_rise_threshold",
        "number.battmind_cheapest_price_rise_threshold",
        # the full charge is a grid charge: its number and sensor mean nothing without grid charging
        "number.battmind_full_charge_recommended",
        "sensor.battmind_last_full_charge",
        # nothing to keep quiet and nothing to choose
        "switch.battmind_quiet_hours",
        "switch.battmind_quiet_hours_charge_when_needed",
        "time.battmind_quiet_hours_start",
        "time.battmind_quiet_hours_end",
        "select.battmind_chosen_hour",
        "select.battmind_chosen_hour_action",
        "button.battmind_apply_chosen_hour",
        "button.battmind_clear_chosen_hours",
    ),
}


def unsupported_entities(config: dict[str, Any]) -> set[str]:
    """Template entity ids of the rules that need an action the battery can't run."""
    unsupported = unsupported_actions(config)
    keys = unsupported_switches(unsupported)
    entities = {f"switch.battmind_{key}" for key in keys}
    # the what-if view has a scenario value for each rule and setting as well
    entities.update(f"select.battmind_what_if_{key}" for key in keys)
    for action in unsupported:
        for entity in _ACTION_SETTINGS.get(action, ()):
            entities.add(entity)
            domain, name = entity.split(".battmind_", 1)
            entities.add(f"{domain}.battmind_what_if_{name}")
    return entities
