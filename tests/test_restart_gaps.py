"""A forced mode is also ended when the data for a calculation can't be collected, when nothing was stored before (the
recorder knows what the sensor showed), and when a restart cut off a stop held by the automation test."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant, SupportsResponse

from custom_components.battmind.const import build_config
from custom_components.battmind.diagnostics import async_get_config_entry_diagnostics
from custom_components.battmind.engine import BattMindEngine, JobResult
from custom_components.battmind.management.action_store import ActionStore

from .conftest import PREFIX, async_unload_and_join, set_source_states
from .test_engine import OPTIONS, TEXTS, _power_values_db, snapshot
from .test_failure_paths import NOW, _calculate, _failing_engine

ACTION_SENSOR = f"sensor.{PREFIX}_powerwall_action"
STATISTICS = "custom_components.battmind.coordinator.data.CoordinatorData._async_refresh_statistics"
TEMPERATURE = {"battery_temperature_entity_id": "sensor.battery_temperature",
               "battery_temperature_min": 0, "battery_temperature_max": 50}


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _stored(entry: MockConfigEntry, **data) -> dict:
    return {"version": 1, "minor_version": 1, "key": f"battmind.{entry.entry_id}.action", "data": data}


# --- the data for a calculation can't be collected ---------------------------------------------------------------------


def test_data_that_can_not_be_collected_counts_like_a_failed_calculation() -> None:
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(NOW, 50), engine.startup, {"power_values": _power_values_db()}).error is None
    engine.last_powerwall_action = engine._published_action = "grid_charging"
    results = [engine.run_job(snapshot(NOW, 50), engine.calculation_failed, "no data") for _ in range(4)]
    assert "powerwall_action" not in results[0].states
    assert results[1].states["powerwall_action"] == "discharge_allowed"
    assert results[2].conditions["job_failing"][0] is True
    # never a reload: it can't bring the data back, and a start that fails on it would stop BattMind until a restart
    assert not any(result.request_reload for result in results)
    assert not any(result.db_saves for result in results)
    assert engine.run_job(snapshot(NOW, 50), engine.charge_if_needed, True).error is None
    assert engine.error_count == 0  # the data is back


async def test_failing_statistics_end_a_forced_mode(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    await _setup(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    coordinator.engine.last_powerwall_action = coordinator.engine._published_action = "grid_charging"
    await coordinator._async_publish(JobResult(states={"powerwall_action": "grid_charging"}), "charge_if_needed")
    with patch(STATISTICS, side_effect=RuntimeError("recorder")):
        for expected in ("grid_charging", "discharge_allowed"):
            with pytest.raises(RuntimeError):  # the caller still sees the error, as before
                await coordinator.async_run_job("charge_if_needed", False, include_forecast=True)
            await hass.async_block_till_done()
            assert hass.states.get(ACTION_SENSOR).state == expected
        rule = coordinator.data["current_charging_rule"]
        assert "recorder" in rule and "<class" not in rule  # the message, as for a calculation that fails
        assert [job["job"] for job in coordinator.debug.jobs][-2:] == ["calculation_failed", "calculation_failed"]
        # other jobs only fail
        with pytest.raises(RuntimeError):
            await coordinator.async_run_job("hour_end", NOW)
    assert coordinator.engine.error_count == 2
    json.dumps(await async_get_config_entry_diagnostics(hass, mock_entry))  # the debug export still serialises
    await async_unload_and_join(hass, mock_entry)


async def test_a_start_that_dies_in_the_statistics_ends_a_forced_mode(hass, hass_storage, mock_entry) -> None:
    hass_storage[f"battmind.{mock_entry.entry_id}.action"] = _stored(mock_entry, action="force_discharge")
    with patch(STATISTICS, side_effect=RuntimeError("recorder")):
        await _setup(hass, mock_entry)
        assert not mock_entry.runtime_data.started
        assert hass.states.get(ACTION_SENSOR).state == "discharge_allowed"
        await async_unload_and_join(hass, mock_entry)


@pytest.mark.parametrize("response", ["raises", "no list"])
async def test_a_weather_integration_that_misbehaves_only_gives_no_forecast(hass, mock_entry, response: str) -> None:
    await _setup(hass, mock_entry)
    coordinator = mock_entry.runtime_data

    async def get_forecasts(call):
        if response == "raises":
            raise KeyError("forecast")
        return {"weather.home": {"forecast": None}}

    hass.services.async_register("weather", "get_forecasts", get_forecasts, supports_response=SupportsResponse.ONLY)
    hass.states.async_set("weather.home", "sunny")
    coordinator.config["forecast"]["entity_ids"]["hourly_service_entity_id"] = "weather.home"
    assert (await coordinator._async_weather_forecasts())["hourly"] == []
    await async_unload_and_join(hass, mock_entry)


# --- nothing was stored: the recorder (reading it: tests/test_action_recorder.py) ---------------------------------------


@pytest.mark.parametrize(("stored", "restored"), [(None, "grid_charging"), ("discharge_allowed", "discharge_allowed")],
                         ids=["no store", "the store wins"])
async def test_the_recorder_is_only_used_without_a_store(hass, hass_storage, mock_entry, stored, restored) -> None:
    if stored:
        hass_storage[f"battmind.{mock_entry.entry_id}.action"] = _stored(mock_entry, action=stored)

    async def recorded(*args) -> str:
        return "grid_charging"

    with patch("custom_components.battmind.coordinator.lifecycle.async_recorded_action", recorded):
        await _setup(hass, mock_entry)
    assert mock_entry.runtime_data.engine.restored_action == restored
    await async_unload_and_join(hass, mock_entry)


# --- a stop held by the automation test --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("test_hold", "temperature", "published"),
    [(True, "20", "discharge_allowed"), (True, "unavailable", "battery_stopped"), (False, "20", None)],
    ids=["test, safe", "test, unknown temperature", "a real stop"],
)
def test_a_stop_of_the_automation_test_is_ended_after_a_restart(monkeypatch, test_hold, temperature, published) -> None:
    engine = _failing_engine(monkeypatch, "", TEMPERATURE)
    engine._published_action = None
    engine.restored_action, engine.restored_test = "battery_stopped", test_hold
    states = {"sensor.battery_temperature": temperature}
    _calculate(engine, 5, states)
    assert _calculate(engine, 10, states).states.get("powerwall_action") == published


def test_a_published_test_hold_is_marked_in_the_result() -> None:
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(NOW, 50), engine.startup, {"power_values": _power_values_db()}).error is None
    assert engine.run_job(snapshot(NOW, 50), engine.charge_if_needed, True).held is False
    held = engine.run_job(snapshot(NOW, 50), engine.automation_test_hold, "battery_stopped", 900)
    assert held.value == "ok" and held.held is True
    assert engine.run_job(snapshot(NOW, 50), engine.automation_test_release).held is False


async def test_the_mark_of_a_test_is_stored_and_cleared(hass, hass_storage, mock_entry) -> None:
    await _setup(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    key = f"battmind.{mock_entry.entry_id}.action"
    await coordinator._async_publish(JobResult(states={"powerwall_action": "battery_stopped"}, held=True), "automation_test_hold")
    await hass.async_block_till_done()
    assert hass_storage[key]["data"] == {"action": "battery_stopped", "test": True}
    await coordinator._async_publish(JobResult(states={"powerwall_action": "battery_stopped"}), "charge_if_needed")
    await hass.async_block_till_done()
    assert hass_storage[key]["data"] == {"action": "battery_stopped", "test": False}
    await async_unload_and_join(hass, mock_entry)


async def test_a_store_without_the_mark_is_not_a_test(hass, hass_storage) -> None:
    key = "battmind.entry.action"
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": {"action": "battery_stopped"}}
    store = ActionStore(hass, "entry")
    assert await store.async_load() == "battery_stopped"
    assert store.test is False
