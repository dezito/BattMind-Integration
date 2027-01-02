"""The sources of the Energy dashboard before and from Home Assistant 2027.1 (utils/energy_dashboard.py).

The module and this test are the same files in BattMind and Cable Juice Planner: change both together.
"""
from __future__ import annotations

import copy
import importlib
from pathlib import Path
from typing import Any

import pytest

from homeassistant.components.energy import const as energy_const


def _load_module():
    [path] = sorted((Path(__file__).resolve().parents[1] / "custom_components").rglob("energy_dashboard.py"))
    return importlib.import_module(f"custom_components.{path.parts[-3]}.utils.energy_dashboard")


energy_dashboard = _load_module()
energy_dashboard_sources = energy_dashboard.energy_dashboard_sources

GRID = {"stat_energy_from": "sensor.grid_in", "stat_energy_to": None, "stat_rate": "sensor.grid_power"}
SOLAR = {"stat_energy_from": "sensor.solar", "config_entry_solar_forecast": ["east", "west"]}
RATE = {"stat_rate_inverted": "sensor.battery_power"}


def test_the_format_before_2027_1_is_returned_as_it_is() -> None:
    sources = [{"type": "grid", **GRID}, {"type": "battery", "power_config": RATE}, "text"]
    assert energy_dashboard_sources({"energy_sources": sources, "device_consumption": []}) is sources


def test_the_format_from_2027_1_is_translated_and_the_data_is_not_changed() -> None:
    data = {
        "sources": [
            {"resource": "electricity", "type": "meter", **GRID},
            {"resource": "electricity", "type": "production", **SOLAR},
            {"resource": "electricity", "type": "storage", "capacity": 10, "rate_config": RATE},
            {"resource": "electricity", "type": "home", "stat_energy_to": "sensor.house"},
            {"resource": "gas", "type": "meter"},
            {"resource": "water", "type": "meter"},
            {"resource": "heat", "type": "meter"},
        ],
        "devices": [],
        "fixed_costs": [],
    }
    before = copy.deepcopy(data)
    assert energy_dashboard_sources(data) == [
        {"type": "grid", **GRID},
        {"type": "solar", **SOLAR},
        {"type": "battery", "capacity": 10, "power_config": RATE},
        {"type": "home", "stat_energy_to": "sensor.house"},
        {"type": "gas"},
        {"type": "water"},
        {"type": "heat"},
    ]
    assert data == before


@pytest.mark.parametrize("source", [{"resource": "steam", "type": "home"}, {"resource": "electricity", "type": "grid"}, {"type": "solar"}])
def test_an_unknown_source_never_looks_like_a_known_one(source: dict[str, Any]) -> None:
    (older,) = energy_dashboard_sources({"sources": [source]})
    assert older["type"] not in ("grid", "solar", "battery", "home", "gas", "water", "heat")
    assert older["type"] not in energy_dashboard.KNOWN_TYPES


@pytest.mark.skipif(not hasattr(energy_const, "LEGACY_SOURCE_TYPES"), reason="Home Assistant before 2027.1")
def test_the_types_are_those_of_home_assistant() -> None:
    assert {older: kind for kind, older in energy_dashboard._TYPES.items()} == energy_const.LEGACY_SOURCE_TYPES


@pytest.mark.parametrize("source", ["text", None, 5, {"resource": "electricity"}])
def test_what_is_no_source_is_left_for_the_reader(source: Any) -> None:
    assert energy_dashboard_sources({"sources": [source]}) == [source]


@pytest.mark.parametrize("data", [None, {"energy_sources": None}, {"energy_sources": []}, {"sources": None}, {"sources": []}])
def test_no_sources(data: Any) -> None:
    assert energy_dashboard_sources(data) == []


@pytest.mark.parametrize("data", [{}, {"devices": []}, ["sources"], "sources"])
def test_data_in_another_format_raises_instead_of_looking_empty(data: Any) -> None:
    with pytest.raises(ValueError, match="Energy dashboard"):
        energy_dashboard_sources(data)
