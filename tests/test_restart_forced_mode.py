"""A forced mode from before a restart or reload: the action last published is kept, and it is ended when no calculation
succeeds afterwards. It is never sent again, and a stopped battery is never lifted."""
from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.storage import Store

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine, JobResult
from custom_components.battmind.management.action_store import ActionStore

from .conftest import PREFIX, async_join_workers, async_unload_and_join, set_source_states
from .test_engine import OPTIONS, TEXTS, plan, snapshot
from .test_failure_paths import FORCED, NOW, _broken, _calculate, _failing_engine

ACTION_SENSOR = f"sensor.{PREFIX}_powerwall_action"
TEMPERATURE = {"battery_temperature_entity_id": "sensor.battery_temperature",
               "battery_temperature_min": 0, "battery_temperature_max": 50}


# --- the engine --------------------------------------------------------------------------------------------------------


def _restarted_engine(monkeypatch, restored: str, options: dict | None = None) -> BattMindEngine:
    """An engine that has not calculated anything yet, with the action the sensor showed before."""
    engine = _failing_engine(monkeypatch, "", options)
    engine._published_action = None
    engine.restored_action = restored
    return engine


@pytest.mark.parametrize("forced", FORCED)
def test_a_forced_mode_from_before_a_restart_ends_after_two_failures(monkeypatch, forced: str) -> None:
    engine = _restarted_engine(monkeypatch, forced)
    assert "powerwall_action" not in _calculate(engine, 5).states  # never sent again, also not after one failure
    result = _calculate(engine, 10)
    assert result.states["powerwall_action"] == "discharge_allowed"
    assert engine.last_powerwall_action == engine._published_action == "discharge_allowed"
    assert {"updated", "valid_until"}.isdisjoint(result.attributes.get("powerwall_action", {}))


@pytest.mark.parametrize("restored", ["battery_stopped", "discharge_allowed", ""])
def test_nothing_is_published_for_an_action_that_needs_no_end(monkeypatch, restored: str) -> None:
    engine = _restarted_engine(monkeypatch, restored)
    for minutes in (5, 10):
        assert "powerwall_action" not in _calculate(engine, minutes).states


def test_an_unsafe_temperature_stops_the_battery_instead(monkeypatch) -> None:
    engine = _restarted_engine(monkeypatch, "grid_charging", TEMPERATURE)
    states = {"sensor.battery_temperature": "unavailable"}
    _calculate(engine, 5, states)
    assert _calculate(engine, 10, states).states["powerwall_action"] == "battery_stopped"


def test_after_a_successful_calculation_the_old_action_does_not_count(monkeypatch) -> None:
    engine = _restarted_engine(monkeypatch, "grid_charging")
    monkeypatch.undo()
    plan(engine, NOW, 50)
    assert engine.last_powerwall_action  # set by the calculation that succeeded
    engine.last_powerwall_action = engine._published_action = "discharge_allowed"
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", _broken)
    for minutes in (5, 10):
        assert "powerwall_action" not in _calculate(engine, minutes).states


def test_a_restored_action_does_not_make_the_automation_test_ready(monkeypatch) -> None:
    engine = _restarted_engine(monkeypatch, "grid_charging")
    assert engine.run_job(_snapshot_at(0), engine.automation_test_begin).value["reason"] == "not_ready"


@pytest.mark.parametrize(
    ("restored", "published"), [("force_discharge", "discharge_allowed"), ("battery_stopped", None)]
)
def test_a_failed_start_ends_a_forced_mode_at_once(restored: str, published: str | None) -> None:
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)  # its start never got to the databases
    engine.restored_action = restored
    result = engine.run_job(_snapshot_at(0), engine.end_action_after_failed_start)
    assert result.error is None, result.error
    assert result.states.get("powerwall_action") == published
    assert not result.db_saves  # the databases may not be loaded: nothing may be written over them


def test_a_failed_start_with_an_unsafe_temperature_stops_the_battery() -> None:
    engine = BattMindEngine(build_config({**OPTIONS, **TEMPERATURE}), "test", TEXTS)
    engine.restored_action = "grid_charging"
    snap = _snapshot_at(0)
    snap.entity_states["sensor.battery_temperature"] = "unavailable"
    assert engine.run_job(snap, engine.end_action_after_failed_start).states["powerwall_action"] == "battery_stopped"


def _snapshot_at(minutes: int):
    return snapshot(NOW + datetime.timedelta(minutes=minutes), 50)


# --- the config entry --------------------------------------------------------------------------------------------------


def _stored(entry: MockConfigEntry, action: str) -> dict:
    return {"version": 1, "minor_version": 1, "key": f"battmind.{entry.entry_id}.action", "data": {"action": action}}


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_published_action_is_stored_and_removed_with_the_entry(hass, hass_storage, mock_entry) -> None:
    await _setup(hass, mock_entry)
    key = f"battmind.{mock_entry.entry_id}.action"
    assert hass_storage[key]["data"]["action"] == hass.states.get(ACTION_SENSOR).state
    coordinator = mock_entry.runtime_data
    await async_unload_and_join(hass, mock_entry)
    assert key in hass_storage  # kept over a reload and a restart
    # without the backup a removal writes: it would stay in the shared test config folder and be offered to every later flow
    with patch("custom_components.battmind.async_export"):
        await hass.config_entries.async_remove(mock_entry.entry_id)
        await hass.async_block_till_done()
    assert key not in hass_storage
    assert coordinator.engine.restored_action == ""  # nothing was stored before the first start


async def test_a_forced_mode_is_ended_after_a_restart_whose_calculations_fail(hass, hass_storage, mock_entry) -> None:
    key = f"battmind.{mock_entry.entry_id}.action"
    hass_storage[key] = _stored(mock_entry, "grid_charging")
    with patch.object(BattMindEngine, "cheap_grid_charge_hours", _broken):
        await _setup(hass, mock_entry)
        # one failed calculation: the old action is not sent again
        assert hass.states.get(ACTION_SENSOR).state in ("unknown", "unavailable")
        mock_entry.runtime_data.async_request_charge()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(ACTION_SENSOR).state == "discharge_allowed"
        assert hass_storage[key]["data"]["action"] == "discharge_allowed"
        await async_unload_and_join(hass, mock_entry)


async def test_a_forced_mode_is_ended_when_the_start_fails(hass, hass_storage, mock_entry) -> None:
    hass_storage[f"battmind.{mock_entry.entry_id}.action"] = _stored(mock_entry, "force_discharge")
    with patch(
        "custom_components.battmind.coordinator.data.CoordinatorData._async_power_values_backfill",
        side_effect=RuntimeError("recorder"),
    ):
        await _setup(hass, mock_entry)
    assert not mock_entry.runtime_data.started
    assert hass.states.get(ACTION_SENSOR).state == "discharge_allowed"
    await async_unload_and_join(hass, mock_entry)


def _published(action: str) -> JobResult:
    return JobResult(states={"powerwall_action": action})


@pytest.mark.parametrize("gone", ["unloaded", "stopping"])
async def test_a_forced_mode_stays_stored_when_what_ends_it_never_reaches_the_sensor(hass, hass_storage, mock_entry, gone: str) -> None:
    """A calculation that is still running when the entry unloads (or Home Assistant stops) publishes to nobody: the
    inverter keeps the forced mode, so the store must too. A forced mode is stored whether it arrived or not."""
    await _setup(hass, mock_entry)
    key = f"battmind.{mock_entry.entry_id}.action"
    coordinator = mock_entry.runtime_data
    await coordinator._async_publish(_published("grid_charging"), "charge_if_needed")
    assert hass_storage[key]["data"]["action"] == "grid_charging"
    if gone == "unloaded":
        await async_unload_and_join(hass, mock_entry)
    else:
        hass.set_state(CoreState.stopping)
    # (asked of the store itself: while Home Assistant stops, its writes wait for the last one)
    await coordinator._async_publish(_published("discharge_allowed"), "charge_if_needed")
    assert coordinator.action_store.action == "grid_charging"
    await coordinator._async_publish(_published("force_discharge"), "charge_if_needed")
    assert coordinator.action_store.action == "force_discharge"
    if gone == "stopping":
        hass.set_state(CoreState.running)
        await async_unload_and_join(hass, mock_entry)


async def test_a_reload_hands_the_stored_action_to_the_new_engine(hass, hass_storage, mock_entry) -> None:
    await _setup(hass, mock_entry)
    old = mock_entry.runtime_data
    shown = hass.states.get(ACTION_SENSOR).state
    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_join_workers(hass, old)
    assert mock_entry.runtime_data.engine.restored_action == shown
    await async_unload_and_join(hass, mock_entry)


async def test_a_failed_write_of_the_action_is_tried_again(hass, hass_storage) -> None:
    store = ActionStore(hass, "entry")
    with patch.object(Store, "async_save", side_effect=OSError("disk")):
        await store.async_save("grid_charging")
    assert "battmind.entry.action" not in hass_storage
    await store.async_save("grid_charging")
    assert hass_storage["battmind.entry.action"]["data"] == {"action": "grid_charging", "test": False}


async def test_a_start_that_fails_early_ends_a_forced_mode(hass, hass_storage, mock_entry) -> None:
    hass_storage[f"battmind.{mock_entry.entry_id}.action"] = _stored(mock_entry, "grid_charging")
    with patch("custom_components.battmind.management.storage.BattMindStorage.async_load", side_effect=OSError("disk")):
        await _setup(hass, mock_entry)
    assert not mock_entry.runtime_data.started
    assert hass.states.get(ACTION_SENSOR).state == "discharge_allowed"
    await async_unload_and_join(hass, mock_entry)


@pytest.mark.parametrize("data", [{"action": "explode"}, {"action": 5}, [], None], ids=["unknown", "number", "list", "empty"])
async def test_a_malformed_store_is_ignored(hass, hass_storage, data) -> None:
    key = "battmind.entry.action"
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": data}
    assert await ActionStore(hass, "entry").async_load() is None  # as without a store: the recorder is asked
