"""Suggestions of the solar and battery power sensors and the battery size from the Energy dashboard
(flow/energy_prefs.py)."""
from __future__ import annotations

import logging
from typing import Any

import pytest

from homeassistant.components.energy import data as energy_data
from homeassistant.components.energy.data import async_get_manager
from homeassistant.core import HomeAssistant

from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.flow.energy_prefs import (
    BATTERY_CAPACITY,
    BATTERY_POWER,
    SOLAR_POWER,
    async_energy_suggestions,
)
from custom_components.battmind.utils.energy_dashboard import energy_dashboard_sources

OPTION_KEYS = {
    SOLAR_POWER: "production_entity_id",
    BATTERY_POWER: "powerwall_watt_flow_entity_id",
    BATTERY_CAPACITY: "powerwall_battery_size",
}
SOLAR = "sensor.energy_solar_power"
BATTERY = "sensor.energy_battery_power"
GENERATED = "sensor.battery_power_generated"
BAT_IN = "sensor.bat_in"  # the sensors of an inverted or a two-sensor battery in the Energy dashboard
BAT_OUT = "sensor.bat_out"
INVERTED = {"stat_rate_inverted": BAT_IN}
TWO_SENSORS = {"stat_rate_from": BAT_OUT, "stat_rate_to": BAT_IN}


async def _suggest(hass: HomeAssistant, sources: Any, **kwargs: Any) -> dict[str, str]:
    """Set the Energy dashboard to the sources (plain dicts on the real manager) and ask for suggestions."""
    hass.config.components.add("energy")
    manager = await async_get_manager(hass)
    manager.data = {"energy_sources": sources, "device_consumption": [], "device_consumption_water": []}
    return await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS, **kwargs)


async def _save_like_the_dashboard(hass: HomeAssistant, monkeypatch, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Save the sources through Home Assistant's energy manager, as the Energy dashboard does; returns the stored sources."""
    hass.config.components.add("energy")
    manager = await async_get_manager(hass)
    # the storage write is delayed by Home Assistant; no timer is left running in the test
    monkeypatch.setattr(manager._store, "async_delay_save", lambda *args, **kwargs: None)
    if convert := getattr(energy_data, "source_from_legacy", None):  # Home Assistant 2027.1+
        await manager.async_update({"sources": [convert(source) for source in sources]})
    else:
        await manager.async_update({"energy_sources": sources})
    return energy_dashboard_sources(manager.data)


def _sensors(hass: HomeAssistant, *entity_ids: str, unit: str = "W") -> None:
    for entity_id in entity_ids:
        hass.states.async_set(entity_id, "1000", {"unit_of_measurement": unit, "device_class": "power"})


def _solar(stat_rate: Any = SOLAR) -> dict[str, Any]:
    source: dict[str, Any] = {"type": "solar", "stat_energy_from": "sensor.solar_energy"}
    if stat_rate is not None:
        source["stat_rate"] = stat_rate
    return source


def _battery(**extra: Any) -> dict[str, Any]:
    return {"type": "battery", "stat_energy_from": "sensor.battery_in", "stat_energy_to": "sensor.battery_out", **extra}


async def test_plain_stat_rate_of_solar_and_battery(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, BATTERY)
    result = await _suggest(hass, [_solar(), _battery(stat_rate=BATTERY)])
    assert result == {SOLAR_POWER: SOLAR, BATTERY_POWER: BATTERY}


async def test_power_config_with_a_plain_stat_rate(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, BATTERY)
    result = await _suggest(hass, [_solar(), _battery(power_config={"stat_rate": BATTERY}, stat_rate=BATTERY)])
    assert result[BATTERY_POWER] == BATTERY


@pytest.mark.parametrize("power_config", [INVERTED, TWO_SENSORS])
async def test_inverted_or_two_sensors_use_the_generated_sensor_when_it_exists(hass: HomeAssistant, power_config) -> None:
    _sensors(hass, SOLAR, GENERATED)
    result = await _suggest(hass, [_solar(), _battery(power_config=power_config, stat_rate=GENERATED)])
    assert result == {SOLAR_POWER: SOLAR, BATTERY_POWER: GENERATED}


@pytest.mark.parametrize("power_config", [INVERTED, TWO_SENSORS])
async def test_inverted_or_two_sensors_without_the_generated_sensor_give_no_battery(hass: HomeAssistant, power_config) -> None:
    _sensors(hass, SOLAR, BATTERY)  # the input sensors exist, the generated one does not
    result = await _suggest(hass, [_solar(), _battery(power_config=power_config, stat_rate=GENERATED)])
    assert result == {SOLAR_POWER: SOLAR}


async def test_sources_without_a_power_sensor_give_nothing(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, BATTERY)
    result = await _suggest(hass, [_solar(None), _battery(power_config=INVERTED)])
    assert result == {}  # neither source has a stat_rate: the battery's generated sensor is missing too


async def test_two_solar_sources_give_no_solar_suggestion(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, "sensor.second_solar_power", BATTERY)
    result = await _suggest(hass, [_solar(), _solar("sensor.second_solar_power"), _battery(stat_rate=BATTERY)])
    assert result == {BATTERY_POWER: BATTERY}


async def test_two_battery_sources_give_no_battery_suggestion(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, BATTERY)
    result = await _suggest(hass, [_solar(), _battery(stat_rate=BATTERY), _battery(stat_rate=BATTERY)])
    assert result == {SOLAR_POWER: SOLAR}


async def test_a_statistic_id_is_not_an_entity(hass: HomeAssistant) -> None:
    _sensors(hass, BATTERY)
    result = await _suggest(hass, [_solar("tibber:solar_power"), _battery(stat_rate=BATTERY)])
    assert result == {BATTERY_POWER: BATTERY}


async def test_an_entity_that_does_not_exist_is_not_suggested(hass: HomeAssistant) -> None:
    _sensors(hass, BATTERY)  # SOLAR has no state
    result = await _suggest(hass, [_solar(), _battery(stat_rate=BATTERY)])
    assert result == {BATTERY_POWER: BATTERY}


@pytest.mark.parametrize("unit", ["kWh", "%", None])
async def test_a_sensor_with_a_unit_that_is_not_a_power_is_not_suggested(hass: HomeAssistant, unit: str | None) -> None:
    _sensors(hass, BATTERY)
    hass.states.async_set(SOLAR, "1", {} if unit is None else {"unit_of_measurement": unit})
    result = await _suggest(hass, [_solar(), _battery(stat_rate=BATTERY)])
    assert result == {BATTERY_POWER: BATTERY}


async def test_kilowatt_is_a_power_unit(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, BATTERY, unit="kW")
    result = await _suggest(hass, [_solar(), _battery(stat_rate=BATTERY)])
    assert result == {SOLAR_POWER: SOLAR, BATTERY_POWER: BATTERY}


async def test_an_entity_used_by_another_entry_is_not_suggested(hass: HomeAssistant) -> None:
    """BattMind: one battery per entry, so a sensor another entry uses is left out (skip_used defaults to True)."""
    _sensors(hass, SOLAR, BATTERY)
    other = MockConfigEntry(domain=DOMAIN, title="Other", data={}, options={"powerwall_watt_flow_entity_id": BATTERY})
    other.add_to_hass(hass)
    result = await _suggest(hass, [_solar(), _battery(stat_rate=BATTERY)])
    assert result == {SOLAR_POWER: SOLAR}


async def test_an_entity_used_by_another_entry_is_suggested_when_skip_used_is_false(hass: HomeAssistant) -> None:
    """Cable Juice Planner: the cars of one house share its sensors, so the other entry does not hide the suggestion."""
    _sensors(hass, SOLAR, BATTERY)
    other = MockConfigEntry(domain=DOMAIN, title="Other", data={}, options={"powerwall_watt_flow_entity_id": BATTERY})
    other.add_to_hass(hass)
    result = await _suggest(hass, [_solar(), _battery(stat_rate=BATTERY)], skip_used=False)
    assert result == {SOLAR_POWER: SOLAR, BATTERY_POWER: BATTERY}


async def test_the_same_sensor_used_for_another_field_is_still_suggested(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR)
    other = MockConfigEntry(domain=DOMAIN, title="Other", data={}, options={"powerwall_watt_flow_entity_id": SOLAR})
    other.add_to_hass(hass)
    result = await _suggest(hass, [_solar()])
    assert result == {SOLAR_POWER: SOLAR}


async def test_the_format_from_home_assistant_2027_1(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, GENERATED)
    hass.config.components.add("energy")
    (await async_get_manager(hass)).data = {
        "sources": [
            {"resource": "electricity", "type": "production", "stat_energy_from": "sensor.solar_energy", "stat_rate": SOLAR},
            {"resource": "electricity", "type": "storage", "rate_config": INVERTED, "stat_rate": GENERATED, "capacity": 13.5},
        ],
        "devices": [],
        "fixed_costs": [],
    }
    result = await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS)
    assert result == {SOLAR_POWER: SOLAR, BATTERY_POWER: GENERATED, BATTERY_CAPACITY: 13.5}


async def test_the_rate_config_from_home_assistant_2027_1_is_read(hass: HomeAssistant) -> None:
    _sensors(hass, BATTERY, GENERATED)
    hass.config.components.add("energy")
    battery = {"resource": "electricity", "type": "storage", "rate_config": {"stat_rate": BATTERY}, "stat_rate": GENERATED}
    (await async_get_manager(hass)).data = {"sources": [battery], "devices": [], "fixed_costs": []}
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {BATTERY_POWER: BATTERY}


async def test_no_energy_dashboard_gives_nothing(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, BATTERY)
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {}  # energy is not set up


async def test_manager_without_data_gives_nothing(hass: HomeAssistant) -> None:
    hass.config.components.add("energy")
    manager = await async_get_manager(hass)
    manager.data = None
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {}


async def test_no_sources_gives_nothing(hass: HomeAssistant) -> None:
    """No sources at all is a normal state, not an error: it is read as an empty list."""
    _sensors(hass, SOLAR)
    assert await _suggest(hass, None) == {}
    assert await _suggest(hass, []) == {}


@pytest.mark.parametrize("sources", [{"type": "solar", "stat_rate": SOLAR}, "solar", 5])
async def test_energy_sources_that_is_not_a_list_gives_nothing(hass: HomeAssistant, sources: Any) -> None:
    _sensors(hass, SOLAR)
    assert await _suggest(hass, sources) == {}


@pytest.mark.parametrize("source", ["not a source", None, 5])
async def test_a_source_that_is_not_a_mapping_gives_nothing(hass: HomeAssistant, source: Any) -> None:
    _sensors(hass, SOLAR)
    assert await _suggest(hass, [source, _solar()]) == {}


async def test_a_stat_rate_that_is_not_a_string_gives_no_suggestion_for_its_field(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, BATTERY)
    assert await _suggest(hass, [_solar(123), _battery(stat_rate=BATTERY)]) == {BATTERY_POWER: BATTERY}
    assert await _suggest(hass, [_solar(), _battery(stat_rate=["x"])]) == {SOLAR_POWER: SOLAR}
    assert await _suggest(hass, [_solar(), _battery(power_config={"stat_rate": 5})]) == {SOLAR_POWER: SOLAR}


@pytest.mark.parametrize("power_config", ["sensor.battery_power", ["stat_rate"], None, 5])
async def test_a_power_config_that_is_not_a_mapping_gives_no_battery_suggestion(hass: HomeAssistant, power_config: Any) -> None:
    _sensors(hass, SOLAR, BATTERY)
    # the top-level stat_rate is a sensor that exists, but it is not used when power_config has an unexpected shape
    result = await _suggest(hass, [_solar(), _battery(power_config=power_config, stat_rate=BATTERY)])
    assert result == {SOLAR_POWER: SOLAR}


@pytest.mark.parametrize(
    "power_config",
    [
        {},
        {"stat_rate_from": BAT_OUT},
        {"stat_rate_to": BAT_IN},
        {"unknown": BATTERY},
        {"stat_rate_inverted": None},
        {"stat_rate_inverted": 5},
        {"stat_rate_from": 5, "stat_rate_to": BAT_IN},
        {"stat_rate_from": BAT_OUT, "stat_rate_to": None},
    ],
)
async def test_a_power_config_that_is_not_usable_gives_no_battery_suggestion(hass: HomeAssistant, power_config: dict) -> None:
    _sensors(hass, SOLAR, BATTERY)
    result = await _suggest(hass, [_solar(), _battery(power_config=power_config, stat_rate=BATTERY)])
    assert result == {SOLAR_POWER: SOLAR}


async def test_an_error_while_reading_gives_nothing(hass: HomeAssistant, monkeypatch, caplog) -> None:
    async def broken(hass: HomeAssistant):
        raise RuntimeError("storage is gone")

    monkeypatch.setattr("homeassistant.components.energy.data.async_get_manager", broken)
    hass.config.components.add("energy")
    caplog.set_level(logging.DEBUG)
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {}
    assert "Could not read the Energy dashboard" in caplog.text


async def test_manager_data_that_is_not_a_mapping_raises_and_gives_nothing(hass: HomeAssistant, caplog) -> None:
    hass.config.components.add("energy")
    manager = await async_get_manager(hass)
    manager.data = ["not", "a", "mapping"]  # energy_dashboard_sources() raises
    caplog.set_level(logging.DEBUG)
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {}
    assert "Could not read the Energy dashboard" in caplog.text


# Home Assistant's own contract: the sources are saved through the energy manager, which generates the battery's stat_rate
# for an inverted or a two-sensor setup. The generated name is read from the saved data, not written out here.


@pytest.mark.parametrize("power_config", [INVERTED, TWO_SENSORS], ids=["inverted", "two_sensors"])
async def test_the_sensor_home_assistant_generates_is_suggested_when_it_exists(hass: HomeAssistant, monkeypatch, power_config) -> None:
    saved = await _save_like_the_dashboard(hass, monkeypatch, [_solar(), _battery(power_config=power_config)])
    generated = saved[1]["stat_rate"]
    assert isinstance(generated, str) and generated.startswith("sensor.")  # Home Assistant generated a sensor id
    _sensors(hass, SOLAR, generated)
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {SOLAR_POWER: SOLAR, BATTERY_POWER: generated}


@pytest.mark.parametrize("power_config", [INVERTED, TWO_SENSORS], ids=["inverted", "two_sensors"])
async def test_the_generated_sensor_is_not_suggested_when_it_does_not_exist(hass: HomeAssistant, monkeypatch, power_config) -> None:
    saved = await _save_like_the_dashboard(hass, monkeypatch, [_solar(), _battery(power_config=power_config)])
    generated = saved[1]["stat_rate"]
    assert generated not in (BAT_IN, BAT_OUT)
    _sensors(hass, SOLAR, BAT_IN, BAT_OUT)  # the input sensors exist, the generated one does not
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {SOLAR_POWER: SOLAR}


async def test_the_generated_sensor_must_have_a_power_unit(hass: HomeAssistant, monkeypatch) -> None:
    saved = await _save_like_the_dashboard(hass, monkeypatch, [_solar(), _battery(power_config=INVERTED)])
    generated = saved[1]["stat_rate"]
    _sensors(hass, SOLAR)
    hass.states.async_set(generated, "1", {"unit_of_measurement": "kWh"})
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {SOLAR_POWER: SOLAR}


# Per-direction battery power (Home Assistant 2026.12+): Home Assistant generates one power sensor from the directions.
DIRECTIONS = {"stat_rate_from_solar": BAT_IN, "stat_rate_to_home": BAT_OUT}


@pytest.mark.parametrize("power_config", [DIRECTIONS, {"stat_rate_to_grid": BAT_OUT}], ids=["two_directions", "one_direction"])
async def test_direction_sensors_use_the_generated_sensor_when_it_exists(hass: HomeAssistant, power_config: dict) -> None:
    _sensors(hass, SOLAR, GENERATED)
    result = await _suggest(hass, [_solar(), _battery(power_config=power_config, stat_rate=GENERATED)])
    assert result == {SOLAR_POWER: SOLAR, BATTERY_POWER: GENERATED}


async def test_direction_sensors_without_the_generated_sensor_give_no_battery(hass: HomeAssistant) -> None:
    _sensors(hass, SOLAR, BAT_IN, BAT_OUT)  # the direction sensors exist, the generated one does not
    result = await _suggest(hass, [_solar(), _battery(power_config=DIRECTIONS, stat_rate=GENERATED)])
    assert result == {SOLAR_POWER: SOLAR}


async def test_the_sensor_home_assistant_generates_for_the_directions_is_suggested(hass: HomeAssistant, monkeypatch) -> None:
    battery = {
        "type": "battery",
        "stat_energy_from_solar": "sensor.battery_from_solar",
        "stat_energy_to_home": "sensor.battery_to_home",
        "power_config": DIRECTIONS,
    }
    saved = await _save_like_the_dashboard(hass, monkeypatch, [_solar(), battery])
    generated = saved[1]["stat_rate"]
    assert isinstance(generated, str) and generated.startswith("sensor.") and generated not in (BAT_IN, BAT_OUT)
    _sensors(hass, SOLAR, generated)
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {SOLAR_POWER: SOLAR, BATTERY_POWER: generated}


# The battery size: the usable capacity of the battery source, in kWh.
CAPACITY = "sensor.battery_usable_capacity"


async def test_the_battery_capacity_is_suggested(hass: HomeAssistant) -> None:
    _sensors(hass, BATTERY)
    result = await _suggest(hass, [_battery(stat_rate=BATTERY, capacity=13.5)])
    assert result == {BATTERY_POWER: BATTERY, BATTERY_CAPACITY: 13.5}


async def test_the_capacity_saved_by_home_assistant_is_suggested(hass: HomeAssistant, monkeypatch) -> None:
    await _save_like_the_dashboard(hass, monkeypatch, [_battery(stat_rate=BATTERY, capacity=13.5)])
    _sensors(hass, BATTERY)
    assert await async_energy_suggestions(hass, DOMAIN, OPTION_KEYS) == {BATTERY_POWER: BATTERY, BATTERY_CAPACITY: 13.5}


@pytest.mark.parametrize(
    ("state", "unit", "expected"),
    [("9.6", "kWh", 9.6), ("13500", "Wh", 13.5), ("0.0135", "MWh", 13.5), ("13.46", "kWh", 13.4), ("13.49", "kWh", 13.4)],
)
async def test_the_capacity_sensor_is_read_in_kwh(hass: HomeAssistant, state: str, unit: str, expected: float) -> None:
    _sensors(hass, BATTERY)
    hass.states.async_set(CAPACITY, state, {"unit_of_measurement": unit, "device_class": "energy_storage"})
    result = await _suggest(hass, [_battery(stat_rate=BATTERY, entity_capacity=CAPACITY)])
    assert result == {BATTERY_POWER: BATTERY, BATTERY_CAPACITY: expected}


@pytest.mark.parametrize(
    ("state", "unit"),
    [
        ("unavailable", "kWh"),
        ("unknown", "kWh"),
        ("nan", "kWh"),
        ("13.5", "%"),
        ("13.5", "W"),
        ("13.5", None),
        ("0", "kWh"),
        ("-5", "kWh"),
        ("2000", "kWh"),
    ],
)
async def test_a_capacity_sensor_without_a_usable_value_gives_no_capacity(hass: HomeAssistant, state: str, unit: str | None) -> None:
    _sensors(hass, BATTERY)
    hass.states.async_set(CAPACITY, state, {} if unit is None else {"unit_of_measurement": unit})
    result = await _suggest(hass, [_battery(stat_rate=BATTERY, entity_capacity=CAPACITY)])
    assert result == {BATTERY_POWER: BATTERY}


@pytest.mark.parametrize("entity_id", [CAPACITY, "tibber:battery_capacity", 5, None])
async def test_a_capacity_sensor_that_is_not_an_entity_gives_no_capacity(hass: HomeAssistant, entity_id: Any) -> None:
    _sensors(hass, BATTERY)  # CAPACITY has no state
    result = await _suggest(hass, [_battery(stat_rate=BATTERY, entity_capacity=entity_id)])
    assert result == {BATTERY_POWER: BATTERY}


@pytest.mark.parametrize("capacity", [0, -1, 0.04, 1500, True, "13.5", None, float("nan"), float("inf")])
async def test_a_capacity_out_of_range_or_not_a_number_gives_no_capacity(hass: HomeAssistant, capacity: Any) -> None:
    _sensors(hass, BATTERY)
    result = await _suggest(hass, [_battery(stat_rate=BATTERY, capacity=capacity)])
    assert result == {BATTERY_POWER: BATTERY}


async def test_a_capacity_without_a_battery_power_sensor_is_suggested(hass: HomeAssistant) -> None:
    assert await _suggest(hass, [_battery(capacity=13.5)]) == {BATTERY_CAPACITY: 13.5}


async def test_two_batteries_give_no_capacity(hass: HomeAssistant) -> None:
    _sensors(hass, BATTERY)
    assert await _suggest(hass, [_battery(stat_rate=BATTERY, capacity=10.0), _battery(capacity=5.0)]) == {}


async def test_the_capacity_of_a_battery_another_entry_uses_follows_its_sensor(hass: HomeAssistant) -> None:
    """With skip_used the size of a battery that another entry uses is left out with its sensor; without, both are given."""
    _sensors(hass, BATTERY)
    other = MockConfigEntry(domain=DOMAIN, title="Other", data={}, options={"powerwall_watt_flow_entity_id": BATTERY})
    other.add_to_hass(hass)
    sources = [_battery(stat_rate=BATTERY, capacity=13.5)]
    assert await _suggest(hass, sources) == {}
    assert await _suggest(hass, sources, skip_used=False) == {BATTERY_POWER: BATTERY, BATTERY_CAPACITY: 13.5}


async def test_the_same_size_in_another_entry_does_not_hide_the_capacity(hass: HomeAssistant) -> None:
    _sensors(hass, BATTERY)
    other = MockConfigEntry(domain=DOMAIN, title="Other", data={}, options={"powerwall_battery_size": 13.5})
    other.add_to_hass(hass)
    assert await _suggest(hass, [_battery(stat_rate=BATTERY, capacity=13.5)]) == {BATTERY_POWER: BATTERY, BATTERY_CAPACITY: 13.5}


async def test_no_capacity_without_a_field_for_it(hass: HomeAssistant) -> None:
    _sensors(hass, BATTERY)
    await _suggest(hass, [_battery(stat_rate=BATTERY, capacity=13.5)])
    keys = {BATTERY_POWER: "powerwall_watt_flow_entity_id"}
    assert await async_energy_suggestions(hass, DOMAIN, keys) == {BATTERY_POWER: BATTERY}
