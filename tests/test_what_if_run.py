"""The what-if view: its input entities, running and stopping a simulation, and the published result."""
from __future__ import annotations

import asyncio
import datetime
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
import yaml
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.template import Template

from custom_components.battmind.const import DOMAIN, WHAT_IF_FLAGS, WHAT_IF_OVERRIDE_NUMBERS, WHAT_IF_RULE_SELECTS
from custom_components.battmind.engine import BattMindEngine, JobResult, Snapshot
from custom_components.battmind.engine.whatif.replay import WhatIfCancelled, replay_history
from custom_components.battmind.management.backup import _collect_settings
from custom_components.battmind.management.dashboard_build import render_dashboard
from custom_components.battmind.management.what_if_request import what_if_module_options
from custom_components.battmind.management.what_if_storage import DashboardJob
from .conftest import PREFIX, async_join_workers
from .test_analysis import _measured_engine
from .engine_helpers import snapshot as analysis_snapshot
from .engine_helpers import DAY
from .planner_helpers import _what_if_data, planned, realistic_snapshot
from .test_what_if_view import module_comparison, simulation


async def press(hass, key: str) -> None:
    if key in ("run_what_if", "stop_what_if"):  # one switch: on runs the simulation, off stops it
        service = "turn_on" if key == "run_what_if" else "turn_off"
        await hass.services.async_call("switch", service, {"entity_id": f"switch.{PREFIX}_what_if_run"}, blocking=True)
        return
    await hass.services.async_call("button", "press", {"entity_id": f"button.{PREFIX}_{key}"}, blocking=True)


async def set_number(hass, key: str, value: float) -> None:
    await hass.services.async_call("number", "set_value", {"entity_id": f"number.{PREFIX}_{key}", "value": value}, blocking=True)


async def select(hass, key: str, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": f"select.{PREFIX}_{key}", "option": option}, blocking=True)


async def switch(hass, key: str, on: bool) -> None:
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": f"switch.{PREFIX}_{key}"}, blocking=True)


def status(hass):
    return hass.states.get(f"sensor.{PREFIX}_what_if_status")


def result(hass):
    return hass.states.get(f"sensor.{PREFIX}_what_if")


async def run(hass) -> None:
    await press(hass, "run_what_if")
    await hass.async_block_till_done(wait_background_tasks=True)


# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #


async def test_inputs_start_with_the_form_defaults_and_scenario_values_are_current(hass, loaded_entry):
    states = hass.states
    assert states.get(f"number.{PREFIX}_what_if_history_days").state == "365.0"
    assert states.get(f"number.{PREFIX}_what_if_battery_size").state == "20.0"
    assert states.get(f"number.{PREFIX}_what_if_range_step").state == "5.0"
    assert states.get(f"number.{PREFIX}_what_if_module_count").state == "5.0"
    assert states.get(f"switch.{PREFIX}_what_if_range").state == "off"
    assert states.get(f"switch.{PREFIX}_what_if_modules").state == "off"
    for key in WHAT_IF_RULE_SELECTS:
        assert states.get(f"select.{PREFIX}_{key}").state == "current", key
    # a scenario setting has no value, and so no override, until one is entered
    for key in WHAT_IF_OVERRIDE_NUMBERS:
        assert states.get(f"number.{PREFIX}_{key}").state == "unknown", key
    assert states.get(f"text.{PREFIX}_what_if_exclude_sell_hours").state == "unknown"
    assert status(hass).state == "idle"
    assert result(hass).state == "unknown"
    assert all(states.get(f"binary_sensor.{PREFIX}_{key}").state == "off" for key in WHAT_IF_FLAGS)


async def test_inputs_are_not_planner_settings_and_never_replan(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    before = dict(coordinator.settings)
    with patch.object(coordinator, "async_request_charge") as request:
        await set_number(hass, "what_if_battery_size", 33)
        await set_number(hass, "what_if_usage_reserve", 40)
        await select(hass, "what_if_most_profit", "off")
        await switch(hass, "what_if_range", True)
        await hass.services.async_call(
            "text", "set_value", {"entity_id": f"text.{PREFIX}_what_if_exclude_sell_hours", "value": "1,2"}, blocking=True
        )
        assert coordinator._settings_debounce is None
    request.assert_not_called()
    assert coordinator.settings == before
    assert coordinator.what_if_inputs["what_if_battery_size"] == 33.0
    assert coordinator.what_if_inputs["what_if_exclude_sell_hours"] == "1,2"
    # nor are they part of a backup
    assert not [key for key in _collect_settings(hass, loaded_entry.entry_id) if "what_if" in key]


async def test_inputs_and_overrides_survive_a_reload_and_reset_returns_to_current(hass, loaded_entry):
    await set_number(hass, "what_if_battery_size", 33)
    await set_number(hass, "what_if_min_sell_kwh", 0.5)
    await select(hass, "what_if_most_profit", "on")
    await switch(hass, "what_if_modules", True)

    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(f"number.{PREFIX}_what_if_battery_size").state == "33.0"
    assert hass.states.get(f"number.{PREFIX}_what_if_min_sell_kwh").state == "0.5"
    assert hass.states.get(f"number.{PREFIX}_what_if_usage_reserve").state == "unknown"
    assert hass.states.get(f"select.{PREFIX}_what_if_most_profit").state == "on"
    assert hass.states.get(f"switch.{PREFIX}_what_if_modules").state == "on"

    await press(hass, "reset_what_if_settings")
    await hass.async_block_till_done()
    assert hass.states.get(f"number.{PREFIX}_what_if_min_sell_kwh").state == "unknown"
    assert hass.states.get(f"select.{PREFIX}_what_if_most_profit").state == "current"
    # the form's own inputs are not scenario overrides: the reset keeps them
    assert hass.states.get(f"number.{PREFIX}_what_if_battery_size").state == "33.0"
    assert hass.states.get(f"switch.{PREFIX}_what_if_modules").state == "on"


# --------------------------------------------------------------------------- #
# Running
# --------------------------------------------------------------------------- #


async def test_run_publishes_the_result_without_notifications(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    sim = simulation()
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=sim))
    with patch("custom_components.battmind.services.persistent_notification.async_create") as notification:
        await run(hass)
    notification.assert_not_called()

    assert coordinator.async_what_if.call_args.args[:2] == ({"battery_size": 20.0}, 365)
    assert set(coordinator.async_what_if.call_args.kwargs) == {"cancel_check"}
    assert status(hass).state == "idle"
    sensor = result(hass)
    assert float(sensor.state) == 50.0 and sensor.attributes["unit_of_measurement"]
    assert sensor.attributes["result"] == sim
    assert sensor.attributes["inputs"] == {"history_days": 365, "battery_size": 20.0}
    assert sensor.attributes["view"]["summary"]["profit"]["difference"] == 50.0
    assert hass.states.get(f"binary_sensor.{PREFIX}_what_if_has_months").state == "on"
    assert hass.states.get(f"binary_sensor.{PREFIX}_what_if_has_range").state == "off"
    assert hass.states.get(f"binary_sensor.{PREFIX}_what_if_has_modules").state == "off"
    record = await coordinator.what_if_store.load()
    assert record["simulation"] == sim and record["inputs"] == sensor.attributes["inputs"]


async def test_range_modules_and_scenario_overrides_reach_the_simulation(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    sim = simulation(module_comparison=module_comparison(), range=[{"battery_size": 0.0, "profit": 0.0, "bill": 1.0}])
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=sim))
    await set_number(hass, "what_if_history_days", 30)
    await set_number(hass, "what_if_battery_size", 24)
    await switch(hass, "what_if_range", True)
    await set_number(hass, "what_if_range_start", 0)
    await set_number(hass, "what_if_range_end", 10)
    await set_number(hass, "what_if_range_step", 5)
    await switch(hass, "what_if_modules", True)
    await set_number(hass, "what_if_module_capacity", 2.5)
    await set_number(hass, "what_if_module_price", 0)
    await set_number(hass, "what_if_module_count", 3)
    await select(hass, "what_if_most_profit", "off")
    await select(hass, "what_if_solar_charging", "on")
    await select(hass, "what_if_negative_price_planner", "current")
    await set_number(hass, "what_if_usage_reserve", 0)  # 0 is a real value, not "current"
    await hass.services.async_call(
        "text", "set_value", {"entity_id": f"text.{PREFIX}_what_if_exclude_sell_hours", "value": "17,18"}, blocking=True
    )

    await run(hass)

    call = coordinator.async_what_if.call_args
    assert call.args[:2] == (
        {
            "battery_size": 24.0, "most_profit": False, "solar_charging": True, "usage_reserve": 0.0,
            "exclude_sell_hours": "17,18",
        },
        30,
    )
    assert call.kwargs["capacity_range"] == [0.0, 5.0, 10.0]
    assert call.kwargs["module_comparison"] == {"module_capacity": 2.5, "module_price": 0.0, "module_count": 3}
    record = await coordinator.what_if_store.load()
    assert record["inputs"]["range_end"] == 10.0 and record["inputs"]["module_count"] == 3.0
    assert hass.states.get(f"binary_sensor.{PREFIX}_what_if_has_range").state == "on"
    assert hass.states.get(f"binary_sensor.{PREFIX}_what_if_has_modules").state == "on"


@pytest.mark.parametrize(
    ("modules", "cost", "in_modules", "alone"),
    [(True, 30000, 30000.0, None), (True, 0, None, None), (False, 30000, None, 30000.0), (False, 0, None, None)],
)
async def test_the_current_battery_cost_goes_to_the_modules_or_alone(hass, loaded_entry, modules, cost, in_modules, alone):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await set_number(hass, "what_if_battery_size", 20)
    await switch(hass, "what_if_modules", modules)
    await set_number(hass, "what_if_module_price", 100)
    await set_number(hass, "what_if_current_battery_cost", cost)

    await run(hass)

    call = coordinator.async_what_if.call_args
    # never an override of the scenario
    assert call.args[0] == {"battery_size": 20.0}
    assert call.kwargs.get("module_comparison", {}).get("current_battery_cost") == in_modules
    assert call.kwargs.get("current_battery_cost") == alone


@pytest.mark.parametrize(("power", "sent"), [(50, 50.0), (0, None)])
async def test_the_standby_power_is_not_an_override_of_the_scenario(hass, loaded_entry, power, sent):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await set_number(hass, "what_if_battery_size", 20)
    await set_number(hass, "what_if_standby_power", power)

    await run(hass)

    call = coordinator.async_what_if.call_args
    # it applies to Current too, so it is never an override of the scenario
    assert call.args[0] == {"battery_size": 20.0}
    assert call.kwargs.get("standby_power") == sent


@pytest.mark.parametrize(("share", "sent"), [(90, 90.0), (0, None)])
async def test_the_share_expected_in_practice_is_only_kept_with_the_inputs(hass, loaded_entry, share, sent):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await set_number(hass, "what_if_battery_size", 20)
    await set_number(hass, "what_if_practice_share", share)

    await run(hass)

    call = coordinator.async_what_if.call_args
    assert call.args[0] == {"battery_size": 20.0}
    assert "practice_share" not in call.kwargs
    assert result(hass).attributes["inputs"].get("practice_share") == sent


async def test_a_rule_the_battery_cannot_run_is_not_a_scenario_value(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await select(hass, "what_if_most_profit", "on")
    await select(hass, "what_if_grid_charge_to_sell", "on")
    with patch(
        "custom_components.battmind.coordinator.what_if.unsupported_switches", return_value={"grid_charge_to_sell": "grid_charging"}
    ):
        await run(hass)
    assert coordinator.async_what_if.call_args.args[0] == {"battery_size": 20.0, "most_profit": True}


@pytest.mark.parametrize(
    ("inputs", "reason"),
    [
        ({"what_if_range_end": 100, "what_if_range_step": 1}, "range_invalid"),
        ({"what_if_range_start": 20, "what_if_range_end": 10}, "range_invalid"),
    ],
)
async def test_invalid_inputs_fail_with_a_reason_and_keep_the_previous_result(hass, loaded_entry, inputs, reason):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await run(hass)
    previous = await coordinator.what_if_store.load()

    await switch(hass, "what_if_range", True)
    for key, value in inputs.items():
        await set_number(hass, key, value)
    coordinator.async_what_if.reset_mock()
    await press(hass, "run_what_if")
    await hass.async_block_till_done(wait_background_tasks=True)

    coordinator.async_what_if.assert_not_called()
    assert status(hass).state == "failed" and status(hass).attributes["reason"] == reason
    assert await coordinator.what_if_store.load() == previous
    assert float(result(hass).state) == 50.0

    # a valid request clears the failure
    await switch(hass, "what_if_range", False)
    await run(hass)
    assert status(hass).state == "idle" and status(hass).attributes["reason"] is None


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (HomeAssistantError(translation_domain=DOMAIN, translation_key="what_if_no_recorder"), "no_recorder"),
        (HomeAssistantError(translation_domain=DOMAIN, translation_key="what_if_no_buy_price"), "no_buy_price"),
        (HomeAssistantError(translation_domain=DOMAIN, translation_key="what_if_history_failed"), "history_failed"),
        (RuntimeError("boom"), "internal_error"),
    ],
)
async def test_a_failed_simulation_reports_its_reason(hass, loaded_entry, failure, reason):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await run(hass)
    coordinator.async_what_if = AsyncMock(side_effect=failure)
    await run(hass)
    assert status(hass).state == "failed"
    assert status(hass).attributes["reason"] == reason
    assert status(hass).attributes["progress"] is None
    # the previous result is still shown
    assert float(result(hass).state) == 50.0
    # the same for a result that is an error
    coordinator.async_what_if = AsyncMock(return_value=JobResult(error=failure))
    await run(hass)
    assert status(hass).attributes["reason"] == reason


async def test_a_result_that_cannot_be_saved_fails_and_keeps_the_previous_one(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await run(hass)
    previous = await coordinator.what_if_store.load()
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation(difference={"profit": 99.0, "bill": 0.0})))
    with patch.object(Store, "async_save", new=AsyncMock(side_effect=OSError("disk full"))):
        await run(hass)
    assert status(hass).state == "failed" and status(hass).attributes["reason"] == "save_failed"
    assert await coordinator.what_if_store.load() == previous
    assert float(result(hass).state) == 50.0


async def test_a_result_that_cannot_be_summarised_is_still_published(hass, loaded_entry):
    loaded_entry.runtime_data.async_what_if = AsyncMock(return_value=JobResult(value={"ok": True}))
    await run(hass)
    assert status(hass).state == "idle"
    assert result(hass).attributes["result"] == {"ok": True}
    assert result(hass).attributes["view"] is None
    assert all(hass.states.get(f"binary_sensor.{PREFIX}_{key}").state == "off" for key in WHAT_IF_FLAGS)


async def test_the_last_result_is_shown_after_a_restart(hass, loaded_entry):
    sim = simulation()
    loaded_entry.runtime_data.async_what_if = AsyncMock(return_value=JobResult(value=sim))
    await run(hass)
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    sensor = result(hass)
    assert float(sensor.state) == 50.0 and sensor.attributes["result"] == sim
    assert hass.states.get(f"binary_sensor.{PREFIX}_what_if_has_months").state == "on"
    assert status(hass).state == "idle"


async def test_progress_shows_the_loading_phase_the_simulation_and_the_remaining_time(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    stages = [asyncio.Event() for _ in range(4)]
    release = asyncio.Event()

    async def simulate(_overrides, _days, progress, *, cancel_check):
        progress({"phase": "states", "seconds": 5})
        stages[0].set()
        await stages[1].wait()
        progress({"percent": 42, "step": 2, "steps": 3, "hours": 84, "total_hours": 200, "seconds": 25})
        stages[2].set()
        await stages[3].wait()
        progress({"percent": 60, "step": 2, "steps": 3, "hours": 120, "total_hours": 200, "seconds": 70})
        await release.wait()
        return JobResult(value=simulation())

    coordinator.async_what_if = simulate
    await set_number(hass, "what_if_history_days", 90)
    await press(hass, "run_what_if")
    await asyncio.wait_for(stages[0].wait(), 5)
    await hass.async_block_till_done()
    assert status(hass).state == "running"
    progress = status(hass).attributes["progress"]
    assert progress["phase"] == "states" and "90" in progress["message"] and "5" in progress["message"]

    stages[1].set()
    await asyncio.wait_for(stages[2].wait(), 5)
    await hass.async_block_till_done()
    progress = status(hass).attributes["progress"]
    assert progress["percent"] == 42 and "42" in progress["message"] and "eta_seconds" not in progress
    # a second run is ignored while one is running
    await press(hass, "run_what_if")

    stages[3].set()
    await hass.async_block_till_done()
    progress = status(hass).attributes["progress"]
    # (600 - 320 hours left) at the pace of the 36 hours done in 45 seconds
    assert progress["eta_seconds"] == 350 and "6 min" in progress["message"]
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert status(hass).state == "idle" and status(hass).attributes["progress"] is None


async def test_the_progress_sensor_is_zero_when_idle_and_at_least_one_while_it_runs(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    progress = lambda: hass.states.get(f"sensor.{PREFIX}_what_if_progress")  # noqa: E731

    async def publish(**changes):
        coordinator._publish_what_if_status(**changes)
        await hass.async_block_till_done()

    assert progress().state == "0.0" and progress().attributes["status"] == "idle"
    # loading the history: no percent is known yet, and 0 would be the idle value (the progress card shows it as not running)
    await publish(status="running", progress={"phase": "history", "message": "Loading", "seconds": 3})
    assert progress().state == "1.0" and progress().attributes["status"] == "running"
    await publish(progress={"percent": 0, "message": "start"})
    assert progress().state == "1.0"
    await publish(progress={"percent": 37.5, "message": "replay"})
    assert progress().state == "37.5"
    # a value that is not a finite number is not a percent; the percent never leaves 1 to 100
    await publish(progress={"percent": float("nan")})
    assert progress().state == "1.0"
    await publish(progress={"percent": 250})
    assert progress().state == "100.0"
    # stopping keeps the percent; every other status is 0
    await publish(status="stopping", progress={"percent": 60})
    assert progress().state == "60.0" and progress().attributes["status"] == "stopping"
    for status_name in ("stopped", "failed", "idle"):
        await publish(status=status_name, progress={"percent": 60})
        assert progress().state == "0.0" and progress().attributes["status"] == status_name


async def test_stop_stops_the_simulation_and_keeps_the_previous_result(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await run(hass)
    previous = await coordinator.what_if_store.load()
    started, finished = Event(), Event()

    def worker(cancel_check):
        started.set()
        try:
            while True:
                cancel_check()
                Event().wait(0.01)
        finally:
            finished.set()

    async def simulate(_overrides, _days, _progress, *, cancel_check):
        return await hass.loop.run_in_executor(coordinator._what_if_executor, worker, cancel_check)

    coordinator.async_what_if = simulate
    await press(hass, "run_what_if")
    assert await hass.async_add_executor_job(started.wait, 5)
    assert status(hass).state == "running"
    job = coordinator.what_if_job
    await press(hass, "stop_what_if")
    assert status(hass).state == "stopping"
    await hass.async_block_till_done(wait_background_tasks=True)

    assert finished.is_set() and job.cancelled.is_set()
    assert status(hass).state == "stopped" and status(hass).attributes["reason"] is None
    assert coordinator.what_if_job is None
    assert await coordinator.what_if_store.load() == previous
    assert float(result(hass).state) == 50.0
    # the next run is a new job
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await run(hass)
    assert status(hass).state == "idle"


async def test_the_run_switch_is_on_while_it_runs_and_off_stops_it(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    switch = lambda: hass.states.get(f"switch.{PREFIX}_what_if_run")  # noqa: E731
    assert switch().state == "off"
    started, release = asyncio.Event(), asyncio.Event()

    async def simulate(_overrides, _days, _progress, *, cancel_check):
        started.set()
        while not release.is_set():
            cancel_check()
            await asyncio.sleep(0.01)
        return JobResult(value=simulation())

    coordinator.async_what_if = simulate
    # on runs it, and the switch stays on while it runs (turning it on again starts nothing new)
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch().entity_id}, blocking=True)
    await asyncio.wait_for(started.wait(), 5)
    assert switch().state == "on" and status(hass).state == "running"
    job = coordinator.what_if_job
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch().entity_id}, blocking=True)
    assert coordinator.what_if_job is job
    # off asks it to stop: the switch is off at once while the status is stopping, and turning it on then does nothing
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch().entity_id}, blocking=True)
    assert status(hass).state == "stopping" and switch().state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch().entity_id}, blocking=True)
    assert coordinator.what_if_job is job and switch().state == "off"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert status(hass).state == "stopped" and switch().state == "off" and coordinator.what_if_job is None

    # a finished run turns it off by itself, a failed start leaves it off
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch().entity_id}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert status(hass).state == "idle" and switch().state == "off"
    await set_number(hass, "what_if_module_price", 100)
    await hass.services.async_call("switch", "turn_on", {"entity_id": f"switch.{PREFIX}_what_if_modules"}, blocking=True)
    await set_number(hass, "what_if_module_count", 1)
    coordinator.async_what_if = AsyncMock(side_effect=HomeAssistantError(translation_domain=DOMAIN, translation_key="what_if_no_recorder"))
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch().entity_id}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert status(hass).state == "failed" and switch().state == "off"


async def test_stop_without_a_running_simulation_does_nothing(hass, loaded_entry):
    await press(hass, "stop_what_if")
    await hass.async_block_till_done()
    assert status(hass).state == "idle"


async def test_the_save_commit_is_too_late_to_stop(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    started, release = asyncio.Event(), asyncio.Event()
    original = Store.async_save

    async def save(store, data):
        started.set()
        await release.wait()
        await original(store, data)

    with patch.object(Store, "async_save", new=save):
        await press(hass, "run_what_if")
        await asyncio.wait_for(started.wait(), 5)
        await press(hass, "stop_what_if")
        assert status(hass).state == "running"
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert status(hass).state == "idle"
    assert (await coordinator.what_if_store.load())["simulation"] == simulation()
    assert float(result(hass).state) == 50.0


async def test_stop_while_waiting_for_the_store_lock_keeps_the_previous_result(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await run(hass)
    previous = await coordinator.what_if_store.load()
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation(difference={"profit": 1.0, "bill": 0.0})))
    store = coordinator.what_if_store
    await store.lock.acquire()
    try:
        await press(hass, "run_what_if")
        for _ in range(100):
            if coordinator.async_what_if.await_count:
                break
            await asyncio.sleep(0)
        assert coordinator.async_what_if.await_count
        await press(hass, "stop_what_if")
    finally:
        store.lock.release()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert status(hass).state == "stopped"
    assert await store.load() == previous
    assert float(result(hass).state) == 50.0


async def test_unload_signals_and_waits_for_the_running_simulation(hass, loaded_entry):
    entered, release, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def simulate(_overrides, _days, _progress, *, cancel_check):
        entered.set()
        await release.wait()
        try:
            cancel_check()
        finally:
            exited.set()
        return JobResult(value=simulation())

    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = simulate
    await press(hass, "run_what_if")
    await asyncio.wait_for(entered.wait(), 5)
    store = coordinator.what_if_store
    unloading = asyncio.create_task(hass.config_entries.async_unload(loaded_entry.entry_id))
    for _ in range(100):
        if store.closed:
            break
        await asyncio.sleep(0)
    assert store.closed
    # unloading asks the running simulation to stop
    assert coordinator.what_if_job.cancelled.is_set()
    assert not unloading.done()
    release.set()
    assert await asyncio.wait_for(unloading, 5)
    assert exited.is_set()
    assert coordinator.what_if_job is None
    assert await store.load() is None
    assert coordinator.what_if_state["status"] == "stopped"


async def test_nothing_runs_on_an_unloading_entry(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await coordinator.what_if_store.close()
    coordinator.async_run_what_if()
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator.async_what_if.assert_not_called()


# --------------------------------------------------------------------------- #
# The action
# --------------------------------------------------------------------------- #


async def test_service_still_notifies_and_updates_the_view(hass, loaded_entry):
    loaded_entry.runtime_data.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    with (
        patch("custom_components.battmind.services.persistent_notification.async_create") as notification,
        patch("custom_components.battmind.services._what_if_notification", return_value="finished"),
    ):
        await hass.services.async_call(
            DOMAIN, "what_if", {"config_entry_id": loaded_entry.entry_id},
            blocking=True, return_response=True,
        )
    assert notification.call_count == 2
    assert notification.call_args.args[1] == "finished"
    # the result of the action is the one the what-if view shows
    assert float(result(hass).state) == 50.0


async def test_service_accepts_optional_module_comparison(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value={"module_comparison": {"rows": []}}))
    with (
        patch("custom_components.battmind.services.persistent_notification.async_create"),
        patch("custom_components.battmind.services._what_if_notification", return_value="finished"),
    ):
        await hass.services.async_call(
            DOMAIN,
            "what_if",
            {
                "config_entry_id": loaded_entry.entry_id,
                "battery_size": 24,
                "module_capacity": 2.5,
                "module_price": 0,
                "module_count": 3,
            },
            blocking=True,
            return_response=True,
        )

    assert coordinator.async_what_if.call_args.args[:2] == ({"battery_size": 24.0}, 365)
    assert coordinator.async_what_if.call_args.kwargs["module_comparison"] == {
        "module_capacity": 2.5,
        "module_price": 0.0,
        "module_count": 3,
    }


async def test_service_passes_the_solar_comparison_and_never_as_an_override(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value={"solar_comparison": {"rows": []}}))
    data = {"config_entry_id": loaded_entry.entry_id, "solar_production": 150}
    with (
        patch("custom_components.battmind.services.persistent_notification.async_create"),
        patch("custom_components.battmind.services._what_if_notification", return_value="finished"),
    ):
        await hass.services.async_call(
            DOMAIN, "what_if", {**data, "solar_step": 25, "solar_step_price": 9000, "solar_step_count": 3}, blocking=True, return_response=True,
        )
        call = coordinator.async_what_if.call_args
        assert call.args[:2] == ({"solar_production": 150.0}, 365)
        assert call.kwargs == {"solar_comparison": {"step": 25.0, "price": 9000.0, "count": 3}}
        coordinator.async_what_if.reset_mock()
        with pytest.raises(HomeAssistantError):  # a price without a step
            await hass.services.async_call(DOMAIN, "what_if", {**data, "solar_step_price": 9000}, blocking=True, return_response=True)
    coordinator.async_what_if.assert_not_called()


async def test_service_passes_the_current_battery_cost_to_the_module_comparison(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value={"module_comparison": {"rows": []}}))
    data = {"config_entry_id": loaded_entry.entry_id, "current_battery_cost": 30000}
    with (
        patch("custom_components.battmind.services.persistent_notification.async_create"),
        patch("custom_components.battmind.services._what_if_notification", return_value="finished"),
    ):
        # a price alone is no module comparison: it asks for the payback of the current battery
        assert what_if_module_options(data) is None and what_if_module_options({"current_battery_cost": 0}) is None
        await hass.services.async_call(DOMAIN, "what_if", data, blocking=True, return_response=True)
        assert coordinator.async_what_if.call_args.kwargs == {"current_battery_cost": 30000.0}
        await hass.services.async_call(
            DOMAIN, "what_if", {**data, "module_capacity": 2.5, "module_price": 1000},
            blocking=True, return_response=True,
        )

    assert coordinator.async_what_if.call_args.args[:2] == ({}, 365)
    assert coordinator.async_what_if.call_args.kwargs["module_comparison"]["current_battery_cost"] == 30000.0


async def test_service_passes_the_standby_power_beside_the_overrides(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value={}))
    with (
        patch("custom_components.battmind.services.persistent_notification.async_create"),
        patch("custom_components.battmind.services._what_if_notification", return_value="finished"),
    ):
        await hass.services.async_call(
            DOMAIN, "what_if", {"config_entry_id": loaded_entry.entry_id, "standby_power": 50},
            blocking=True, return_response=True,
        )

    assert coordinator.async_what_if.call_args.args[:2] == ({}, 365)
    assert coordinator.async_what_if.call_args.kwargs["standby_power"] == 50.0
    for invalid in (-1, 2001):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN, "what_if", {"config_entry_id": loaded_entry.entry_id, "standby_power": invalid},
                blocking=True, return_response=True,
            )


async def test_service_passes_the_solar_production_as_an_override_and_the_sizes_without_solar_beside_it(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value={}))
    data = {"config_entry_id": loaded_entry.entry_id, "solar_production": 150, "without_solar": True}
    with (
        patch("custom_components.battmind.services.persistent_notification.async_create"),
        patch("custom_components.battmind.services._what_if_notification", return_value="finished"),
    ):
        await hass.services.async_call(DOMAIN, "what_if", data, blocking=True, return_response=True)
    assert coordinator.async_what_if.call_args.args[:2] == ({"solar_production": 150.0}, 365)
    assert coordinator.async_what_if.call_args.kwargs["without_solar"] is True
    for invalid in (-1, 1001):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(DOMAIN, "what_if", {**data, "solar_production": invalid}, blocking=True, return_response=True)


async def test_stop_does_not_target_the_ordinary_service(hass, loaded_entry):
    entered, release = asyncio.Event(), asyncio.Event()

    async def simulate(_overrides, _days, _progress):
        entered.set()
        await release.wait()
        return JobResult(value={"service": True})

    loaded_entry.runtime_data.async_what_if = simulate
    with (
        patch("custom_components.battmind.services.persistent_notification.async_create"),
        patch("custom_components.battmind.services._what_if_notification", return_value="finished"),
    ):
        service = asyncio.create_task(hass.services.async_call(
            DOMAIN, "what_if", {"config_entry_id": loaded_entry.entry_id},
            blocking=True, return_response=True,
        ))
        await asyncio.wait_for(entered.wait(), 5)
        assert status(hass).state == "idle"
        await press(hass, "stop_what_if")
        assert not service.done()
        release.set()
        result_ = await asyncio.wait_for(service, 5)
        assert result_["simulations"]["bmtest"] == {"service": True}


async def test_unload_waits_for_service_and_preserves_its_save(hass, loaded_entry):
    entered, release = asyncio.Event(), asyncio.Event()

    async def simulate(_overrides, _days, _progress):
        entered.set()
        await release.wait()
        return JobResult(value={"service": True})

    loaded_entry.runtime_data.async_what_if = simulate
    store = loaded_entry.runtime_data.what_if_store
    with (
        patch("custom_components.battmind.services.persistent_notification.async_create"),
        patch("custom_components.battmind.services._what_if_notification", return_value="finished"),
    ):
        service = asyncio.create_task(hass.services.async_call(
            DOMAIN, "what_if", {"config_entry_id": loaded_entry.entry_id},
            blocking=True, return_response=True,
        ))
        await asyncio.wait_for(entered.wait(), 5)
        unloading = asyncio.create_task(hass.config_entries.async_unload(loaded_entry.entry_id))
        for _ in range(100):
            if store.closed:
                break
            await asyncio.sleep(0)
        assert store.closed
        assert not unloading.done()
        release.set()
        result_ = await asyncio.wait_for(service, 5)
        assert result_["simulations"]["bmtest"] == {"service": True}
        assert await asyncio.wait_for(unloading, 5)
    assert (await store.load())["simulation"] == {"service": True}


async def test_a_running_what_if_does_not_hold_up_the_worker(hass, loaded_entry):
    """The simulation runs on a thread and an engine of its own: the live worker keeps planning meanwhile."""
    coordinator = loaded_entry.runtime_data
    entered, release = Event(), Event()
    engines = []

    def blocked_what_if(self, data, overrides, **kwargs):
        engines.append((self, kwargs))
        entered.set()
        release.wait(10)
        return {"simulated": True}

    try:
        with patch.object(BattMindEngine, "what_if", blocked_what_if):
            running = asyncio.create_task(coordinator._async_run_what_if_job({}, {}))
            assert await hass.async_add_executor_job(entered.wait, 5)
            assert not running.done()

            # a job of the live engine needs neither the lock nor the thread the simulation is on
            other = await asyncio.wait_for(coordinator.async_run_job("update_grid_prices", include_prices=True), 5)
            assert other.error is None
            assert not running.done()

            release.set()
            result_ = await asyncio.wait_for(running, 5)
    finally:
        release.set()

    assert result_.error is None and result_.value == {"simulated": True}
    assert "_what_if_" in result_.worker_thread and "_worker_" in other.worker_thread
    assert result_.worker_thread != other.worker_thread
    # it is not the live engine, and it was given the live engine's values instead of reading its databases
    (engine, kwargs), = engines
    assert engine is not coordinator.engine
    assert set(kwargs["live"]) == {"charging_loss", "learned_efficiency"}
    # nothing of it is published or saved (its databases are empty), and the short live job is not shown as the
    # last job of the plan either
    assert result_.db_saves == {} and not result_.states and not result_.attributes
    assert coordinator.last_job["job"] == "update_grid_prices"


async def test_a_failing_live_inputs_job_is_the_error_of_the_result_and_is_not_published(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    last_job = dict(coordinator.last_job)
    started = Event()

    def what_if(self, *_args, **_kwargs):
        started.set()
        return {}

    def failing(_self):
        raise RuntimeError("boom")

    with (
        patch.object(BattMindEngine, "what_if_live_inputs", failing),
        patch.object(BattMindEngine, "what_if", what_if),
    ):
        result_ = await coordinator._async_run_what_if_job({}, {})

    assert isinstance(result_.error, RuntimeError) and result_.value is None
    assert not started.is_set()
    assert coordinator.last_job == last_job


async def test_what_if_cancelled_before_it_starts_never_asks_the_worker(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    job = DashboardJob("00000000-0000-4000-8000-000000000000")
    job.cancelled.set()

    with patch.object(coordinator, "async_run_job", new=AsyncMock()) as run_job:
        with pytest.raises(WhatIfCancelled):
            await coordinator._async_run_what_if_job({}, {}, cancel_check=job.check)
    run_job.assert_not_called()


async def test_a_what_if_running_on_its_thread_stops_at_the_next_check(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    job = DashboardJob("00000000-0000-4000-8000-000000000000")
    entered = Event()

    def looping(_self, _data, _overrides, *, cancel_check, **_kwargs):
        entered.set()
        while True:
            cancel_check()
            Event().wait(0.01)

    with patch.object(BattMindEngine, "what_if", looping):
        running = asyncio.create_task(coordinator._async_run_what_if_job({}, {}, cancel_check=job.check))
        assert await hass.async_add_executor_job(entered.wait, 5)
        assert not running.done()
        job.cancelled.set()
        with pytest.raises(WhatIfCancelled):
            await asyncio.wait_for(running, 5)


async def test_home_assistant_stopping_stops_every_running_what_if_and_closes_the_store(hass, loaded_entry):
    """Stopping Home Assistant does not unload the entry: a simulation with hours left would hold up the stop."""
    coordinator = loaded_entry.runtime_data
    dashboard = DashboardJob("00000000-0000-4000-8000-000000000000")
    coordinator.what_if_store.dashboard_job = dashboard
    entered = Event()

    def looping(_self, _data, _overrides, *, cancel_check, **_kwargs):
        entered.set()
        while True:
            cancel_check()
            Event().wait(0.01)

    with patch.object(BattMindEngine, "what_if", looping):
        # no cancel_check of its own, like a simulation started by the action
        running = asyncio.create_task(
            coordinator._async_run_what_if_job({}, {}, cancel_check=coordinator._what_if_cancel_check(None))
        )
        assert await hass.async_add_executor_job(entered.wait, 5)
        assert not running.done()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        with pytest.raises(WhatIfCancelled):
            await asyncio.wait_for(running, 5)

    assert dashboard.cancelled.is_set()
    assert coordinator.what_if_store.closed
    # a result that is being saved is kept
    committing = DashboardJob("00000000-0000-4000-8000-000000000001")
    committing.committing = True
    coordinator.what_if_store.dashboard_job = committing
    coordinator.what_if_store.stop()
    assert not committing.cancelled.is_set()


async def test_unloading_stops_a_what_if_started_by_the_action_instead_of_waiting_for_it(hass, loaded_entry):
    """The action's run has no dashboard job for the store to cancel: the unload stops it, or waits for hours."""
    coordinator = loaded_entry.runtime_data
    entered = Event()

    def looping(_self, _data, _overrides, *, cancel_check, **_kwargs):
        entered.set()
        while True:
            cancel_check()
            Event().wait(0.01)

    with patch.object(BattMindEngine, "what_if", looping):
        running = asyncio.create_task(
            coordinator._async_run_what_if_job({}, {}, cancel_check=coordinator._what_if_cancel_check(None))
        )
        coordinator.what_if_store.track(running)  # as the action does
        assert coordinator.what_if_store.dashboard_job is None
        assert await hass.async_add_executor_job(entered.wait, 5)

        assert await asyncio.wait_for(hass.config_entries.async_unload(loaded_entry.entry_id), 10)
        assert running.done() and isinstance(running.exception(), WhatIfCancelled)
    await async_join_workers(hass, coordinator)


async def test_the_stop_of_home_assistant_is_added_to_the_cancel_check_of_a_run(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    job = DashboardJob("00000000-0000-4000-8000-000000000000")
    check = coordinator._what_if_cancel_check(job.check)
    check()
    job.cancelled.set()
    with pytest.raises(WhatIfCancelled):
        check()
    job.cancelled.clear()
    check()
    coordinator._what_if_stopping.set()
    with pytest.raises(WhatIfCancelled):
        check()


async def test_a_second_what_if_waits_for_the_running_one_on_the_what_if_thread(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    entered, release = Event(), Event()
    started = []

    def what_if(_self, data, _overrides, **_kwargs):
        started.append(data["n"])
        entered.set()
        release.wait(10)
        return {}

    try:
        with patch.object(BattMindEngine, "what_if", what_if):
            first = asyncio.create_task(coordinator._async_run_what_if_job({"n": 1}, {}))
            assert await hass.async_add_executor_job(entered.wait, 5)
            second = asyncio.create_task(coordinator._async_run_what_if_job({"n": 2}, {}))
            # the second has its live inputs and is queued on the what-if thread, which is busy with the first
            for _ in range(500):
                if coordinator._what_if_executor._work_queue.qsize() == 1:
                    break
                await asyncio.sleep(0.01)
            assert coordinator._what_if_executor._work_queue.qsize() == 1
            assert started == [1] and not second.done()
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), 5)
    finally:
        release.set()
    assert started == [1, 2]


async def test_the_what_if_snapshot_has_the_units_of_every_statistic(hass, loaded_entry):
    """A missing unit would read a kW sensor as W."""
    coordinator = loaded_entry.runtime_data
    consumption = coordinator.config["home"]["entity_ids"]["power_consumption_entity_id"]
    hass.states.async_set(consumption, "1.5", {"unit_of_measurement": "kW"})

    snapshot = coordinator._what_if_snapshot()

    assert set(snapshot.units) == set(coordinator.statistics_entities)
    assert snapshot.units[consumption] == "kW"
    assert snapshot.settings == coordinator.settings
    assert snapshot.tz is not None


def _measure_a_loss(engine) -> None:
    """Analysis days that charged enough full cycles for a measured round trip loss of 20 %."""
    engine.analysis_db["days"].update({
        (DAY - datetime.timedelta(days=100 + number)).isoformat():
        {"charged": 30.0, "discharged": 24.0, "soc_start": 50.0, "soc_end": 50.0} for number in range(40)})


def test_the_what_if_engine_of_its_own_gets_the_same_setup_as_the_live_engine() -> None:
    """The live round trip loss and measured curves reach the replay: a fresh engine has neither."""
    engine, now, _, _ = _measured_engine()
    engine.config["solar"]["use_charge_discharge_loss_from_history"] = True
    _measure_a_loss(engine)
    snap = analysis_snapshot(now, 50)
    overrides = {"battery_size": 30.0, "round_trip_loss": 12.0}
    expected = engine.run_job(snap, engine._what_if_setup, overrides).value
    live = engine.run_job(snap, engine.what_if_live_inputs).value

    fresh = BattMindEngine(deepcopy(engine.config), engine.name, engine.texts)
    assert fresh.run_job(analysis_snapshot(now, 50), fresh._what_if_setup, overrides, live).value == expected
    # without them the fresh engine's empty databases would silently be used
    without = fresh.run_job(analysis_snapshot(now, 50), fresh._what_if_setup, {}).value[0]["solar"]
    current = engine.run_job(snap, engine._what_if_setup, {}).value[0]["solar"]
    assert current["battery_charging_efficiency_curve"] == {"3250": 90.0}
    assert without["battery_charging_efficiency_curve"] == {}
    assert current["powerwall_charge_discharge_loss"] != without["powerwall_charge_discharge_loss"]
    assert current["use_charge_discharge_loss_from_history"] is False


@pytest.mark.parametrize(
    ("optimizer_control", "extra"),
    [
        (True, {}),
        (False, {}),
        # the capacity range and the module comparison set up more cases: each of them needs the live values too
        (True, {"capacity_range": [0.0, 30.0]}),
        (False, {"module_comparison": {"module_capacity": 5.0, "module_price": 1000.0, "module_count": 2}}),
    ],
)
def test_the_simulation_gives_the_same_result_on_an_engine_of_its_own(optimizer_control: bool, extra: dict) -> None:
    settings = {"optimizer_control": optimizer_control}
    engine, _ = planned(3, 40, settings, solar=True)
    data = _what_if_data(engine, days=2)
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, settings)
    # the live engine has measured values of its own
    _measure_a_loss(engine)
    engine.config["solar"]["use_charge_discharge_loss_from_history"] = True

    old = engine.run_job(snap, engine.what_if, data, {"battery_size": 25.0}, **extra)
    assert old.error is None, old.error
    live = engine.run_job(snap, engine.what_if_live_inputs).value

    fresh = BattMindEngine(deepcopy(engine.config), engine.name, engine.texts)
    own = Snapshot(now=snap.now, tz=snap.tz, settings=dict(snap.settings), units=dict(snap.units))
    new = fresh.run_job(own, fresh.what_if, data, {"battery_size": 25.0}, live=live, **extra)
    assert new.error is None, new.error
    assert new.value == old.value
    assert new.db_saves == {}


def test_replay_checks_cancellation_before_constructing_engine():
    def stop():
        raise WhatIfCancelled()

    with pytest.raises(WhatIfCancelled):
        replay_history(object, {}, "test", {}, {}, None, [], {}, 0, cancel_check=stop)


def test_real_replay_stops_after_first_planning_step():
    settings = {"optimizer_control": False}
    engine, _ = planned(3, 40, settings, solar=True)
    data = _what_if_data(engine, days=4)
    snapshot = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, settings)
    stop = Event()
    reports = []

    def progress(info):
        reports.append(info)
        stop.set()

    def check():
        if stop.is_set():
            raise WhatIfCancelled()

    with ThreadPoolExecutor(max_workers=1) as executor:
        result_ = executor.submit(
            engine.run_job, snapshot, engine.what_if, data, {},
            progress=progress, cancel_check=check,
        ).result(timeout=30)
    assert reports
    assert isinstance(result_.error, WhatIfCancelled)
    assert result_.value is None


# --------------------------------------------------------------------------- #
# The dashboard cards render what the sensors publish
# --------------------------------------------------------------------------- #


def _what_if_markdown(coordinator) -> list[str]:
    dashboard = yaml.safe_load(render_dashboard(coordinator.config, PREFIX, currency="DKK"))
    view = next(view for view in dashboard["views"] if view["path"] == "what-if")

    def walk(node):
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from walk(value)
        elif isinstance(node, list):
            for item in node:
                yield from walk(item)

    return [node["content"] for node in walk(view) if node.get("type") in ("markdown", "custom:battmind-markdown-card") and "content" in node]


def _render(hass, content: str) -> str:
    return Template(content, hass).async_render(parse_result=False)


DA_TEXTS = json.loads((Path(__file__).resolve().parents[1] / "custom_components/battmind/texts/da.json").read_text(encoding="utf-8"))["dashboard"]
SELL_HISTORY_KEYS = ("what_if_sell_history_fixed", "what_if_sell_history", "what_if_sell_history_unknown")


@pytest.mark.parametrize(("assumptions", "shown"), [
    ({"sell_price_history_available": False, "fixed_sell_price": True, "sell_history_missing_hours": 30}, "what_if_sell_history_fixed"),
    ({"sell_price_history_available": False, "fixed_sell_price": False, "sell_history_missing_hours": 30}, "what_if_sell_history"),
    ({"sell_price_history_available": False}, "what_if_sell_history_unknown"),
    ({"sell_price_history_available": True, "fixed_sell_price": True, "sell_history_missing_hours": 0}, None),
], ids=["fixed price", "no fixed price", "saved before the count", "sell history"])
async def test_the_result_warns_where_sales_have_no_sell_history(hass, loaded_entry, assumptions, shown):
    """The warning goes with the main result: the fixed price case says that sales are too high and counts the hours,
    the case without a fixed price keeps its zero wording, and a saved result without the count gets the wording that is true either way."""
    coordinator = loaded_entry.runtime_data
    sim = simulation()
    sim["assumptions"] = {**sim["assumptions"], **assumptions}
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=sim))
    cards = _what_if_markdown(coordinator)
    await run(hass)
    rendered = "\n".join(_render(hass, content) for content in cards)
    for key in SELL_HISTORY_KEYS:
        assert (DA_TEXTS[key] in rendered) is (key == shown), key
    if shown == "what_if_sell_history_fixed":
        assert f"{DA_TEXTS['what_if_sell_history_hours']}: 30." in rendered
    assert "None" not in rendered and "Undefined" not in rendered


async def test_the_markdown_cards_render_the_published_result_and_status(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    months = ["2026-01", "2026-02", "2026-03", "2026-04"]
    sizes = [
        {"battery_size": 0.0, "profit": 0.0, "bill": 1000.0, "months": {key: 0.0 for key in months}},
        {"battery_size": 10.0, "profit": 100.0, "bill": 900.0, "months": {key: 25.0 for key in months}},
        {"battery_size": 20.0, "profit": 150.0, "bill": 850.0, "months": {key: 37.5 for key in months}},
    ]
    sim = simulation(range=sizes, module_comparison=module_comparison(), coverage={"missing_hours": 12}, sell_cost_unknown_hours=5,
                     standby={"power": 50.0, "kwh": 438.0, "cost": 700.0})
    sim["current_assumptions"] = {**sim["current_assumptions"], "round_trip_loss": 15.0}
    sim["assumptions"] = {**sim["assumptions"], "round_trip_loss": 20.6, "efficiency_curves": True}
    for side in ("current", "scenario"):
        sim[side] = {**sim[side], "delivered_house_kwh": 1000.0, "with": {**sim[side]["with"], "sold_kwh": 0.0}}
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=sim))
    cards = _what_if_markdown(coordinator)
    assert len(cards) >= 6

    # nothing has run yet
    rendered = [_render(hass, content) for content in cards]
    assert any("Start en simulering" in text for text in rendered)
    assert not any("Error" in text or "UndefinedError" in text for text in rendered)

    await set_number(hass, "what_if_history_days", 90)
    await set_number(hass, "what_if_practice_share", 80)
    await run(hass)
    rendered = "\n".join(_render(hass, content) for content in cards)
    # the scenario against current, the monthly table, the range, the module comparison and the rules
    for expected in (
        "150.00 kr", "100.00 kr", "50.00 kr", "850.00 kr", "2026-02", "**40.00 kr**",
        "10.0 kWh", "**150.00 kr**", "10.00 kr/kWh", "2000.00 kr", "10.00 år", "12.00 år", "20.00 år",
        "Sammenligning af batteristørrelser", "Modulsammenligning", "Historik (dage): 90",
        "50 W &middot; 438.0 kWh &middot; 700.00 kr", "15.0 %", "20.6 % ¹", "ved maksimal effekt",
        "Fulde cyklusser pr. år", "304 (3042 kWh)", "152 (3042 kWh)", "Simulerede dage: 120.", "Forventet i praksis (80 %)", "80.00 kr",
    ):
        assert expected in rendered, expected
    assert "None" not in rendered and "Undefined" not in rendered
    assert "<ha-alert" in rendered  # the warnings: missing hours and unknown selling costs
    # the profit by size, the profit per added kWh and the payback are chart cards with a tooltip, not images
    assert "<img" not in rendered and "data:image" not in rendered
    view = hass.states.get(f"sensor.{PREFIX}_what_if").attributes["view"]
    assert view["range"]["profit_chart"]["series"] and view["range"]["interval_chart"]["series"]
    assert view["module"]["payback_apex"]["series"]
    assert "█" not in rendered and "<progress" not in rendered

    # while it runs, the status card shows the progress
    release = asyncio.Event()
    started = asyncio.Event()

    async def simulate(_overrides, _days, progress, *, cancel_check):
        progress({"percent": 42, "step": 1, "steps": 1, "hours": 84, "total_hours": 200, "seconds": 5})
        started.set()
        await release.wait()
        return JobResult(value=sim)

    coordinator.async_what_if = simulate
    await press(hass, "run_what_if")
    await asyncio.wait_for(started.wait(), 5)
    await hass.async_block_till_done()
    rendered = "\n".join(_render(hass, content) for content in cards)
    assert "█" not in rendered  # the bar is the progress card of the sensor
    # the progress sensor rises with the simulation and the card shows its message (the loading phase or the replay)
    progress = hass.states.get(f"sensor.{PREFIX}_what_if_progress")
    assert progress.state == "42.0" and progress.attributes["status"] == "running"
    assert status(hass).attributes["progress"]["message"] in rendered
    # the previous result is still shown meanwhile
    assert "150.00 kr" in rendered
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(f"sensor.{PREFIX}_what_if_progress").state == "0.0"

    # and a failure shows its reason
    coordinator.async_what_if = AsyncMock(side_effect=HomeAssistantError(translation_domain=DOMAIN, translation_key="what_if_no_recorder"))
    await run(hass)
    rendered = "\n".join(_render(hass, content) for content in cards)
    assert "Sammenligningen kræver Home Assistants historik (Recorder)" in rendered


async def test_the_cards_show_the_cases_with_and_without_solar_and_battery(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    cards = _what_if_markdown(coordinator)
    cases = {"neither": 1000.0, "solar_only": 700.0, "battery_only": 910.0, "both": 555.0}
    comparison = module_comparison()
    for index, row in enumerate(comparison["rows"]):
        row.update(saved_total=400.0 + index, battery_only_saved=80.0 + index)
    sim = simulation(solar_battery={"current": cases, "scenario": cases}, module_comparison=comparison, range=[
        {"battery_size": 10.0, "profit": 100.0, "bill": 900.0, "saved_total": 345.0, "battery_only_saved": 67.0},
    ])
    sim["assumptions"] = {**sim["assumptions"], "solar_production": 150.0, "sell_price_from_buy_sensor": True}
    sim["standby"] = {"power": 50.0, "kwh": 438.0, "cost": 700.0, "scenario_cost": 650.0}

    async def rendered(value) -> str:
        coordinator.async_what_if = AsyncMock(return_value=JobResult(value=value))
        await run(hass)
        return "\n".join(_render(hass, content) for content in cards)

    text = await rendered(sim)
    assert "| Uden sol og batteri | 1000.00 kr | – | 1000.00 kr | – |" in text
    assert "| 🔋 Kun batteri | 910.00 kr | 90.00 kr | 910.00 kr | 90.00 kr |" in text
    assert "Solproduktion (%): 150." in text and "700.00 kr (Scenarie: 650.00 kr)" in text
    assert DA_TEXTS["what_if_sell_from_buy"] in text
    for value in ("345.00 kr", "67.00 kr", "402.00 kr", "82.00 kr"):
        assert f"| {value} |" in text, value
    # every table row has as many cells as its header
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("|:---"):
            cells = line.count("|")
            assert lines[index - 1].count("|") == cells, lines[index - 1]
            for row in lines[index + 1:]:
                if not row.startswith("|"):
                    break
                assert row.count("|") == cells, row
    assert "None" not in text and "Undefined" not in text

    # a result saved before the cases existed has none of it
    old = await rendered(simulation(range=[{"battery_size": 10.0, "profit": 100.0, "bill": 900.0}]))
    assert "| 🔋 Kun batteri" not in old and DA_TEXTS["what_if_cases_note"] not in old and DA_TEXTS["what_if_solar_changed"] not in old
    assert f"{DA_TEXTS['what_if_saved_neither']} |" not in old and DA_TEXTS["what_if_sell_from_buy"] not in old


async def test_the_solar_inputs_are_sent_only_when_they_change_something(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    entity_ids = coordinator.config["solar"]["entity_ids"]
    entity_ids["production_entity_id"] = "sensor.solar_production"
    assert not {"solar_production", "without_solar"} & set(coordinator.what_if_request())
    await set_number(hass, "what_if_solar_production", 150)
    await switch(hass, "what_if_without_solar", True)
    data = coordinator.what_if_request()
    assert data["solar_production"] == 150.0 and "without_solar" not in data  # no sizes to compare
    await switch(hass, "what_if_range", True)
    assert coordinator.what_if_request()["without_solar"] is True
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await run(hass)
    call = coordinator.async_what_if.call_args
    assert call.args[0]["solar_production"] == 150.0 and "without_solar" not in call.args[0]
    assert call.kwargs["without_solar"] is True and "solar_comparison" not in call.kwargs
    # the comparison of more solar panels: only with its switch on, and never an override of the scenario
    await set_number(hass, "what_if_solar_step", 50)
    await set_number(hass, "what_if_solar_step_price", 9000)
    await set_number(hass, "what_if_solar_step_count", 3)
    assert "solar_step" not in coordinator.what_if_request()
    await switch(hass, "what_if_solar_steps", True)
    coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation()))
    await run(hass)
    call = coordinator.async_what_if.call_args
    assert call.kwargs["solar_comparison"] == {"step": 50.0, "price": 9000.0, "count": 3}
    assert not any(key.startswith("solar_step") for key in call.args[0])
    # more than 1000 % in total is refused with a reason, before anything runs
    await set_number(hass, "what_if_solar_step", 400)
    await run(hass)
    assert status(hass).state == "failed" and status(hass).attributes["reason"] == "solar_invalid"
    text = "\n".join(_render(hass, content) for content in _what_if_markdown(coordinator))
    assert DA_TEXTS["what_if_reason_solar_invalid"] in text
    # without a production sensor the inputs are hidden, so a value left in them is not used
    entity_ids["production_entity_id"] = ""
    assert not {"solar_production", "without_solar", "solar_step"} & set(coordinator.what_if_request())
    shown = render_dashboard(coordinator.config, PREFIX, currency="DKK")
    assert "what_if_solar_production\n" not in shown and "what_if_without_solar\n" not in shown
    assert "what_if_solar_step" not in shown


async def test_the_solar_comparison_has_its_own_section(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    cards = _what_if_markdown(coordinator)

    def gains(gain, years) -> dict:
        return {"annual_gain": gain, "payback_years": years}

    months = ["2026-01", "2026-02", "2026-03", "2026-04"]
    comparison = {
        "battery_size": 20.0, "step": 25.0, "price": 4000.0, "count": 1,
        "annual": {"method": "estimated", "status_reason": None, "provenance": {"estimated_hours": 100}, "rows": [
            {"module_count": 0, "cumulative_vs_baseline": gains(0.0, None), "marginal_vs_previous": gains(None, None)},
            {"module_count": 1, "cumulative_vs_baseline": gains(400.0, 10.0), "marginal_vs_previous": gains(400.0, 10.0)},
        ]},
        "warnings": {"dst_replay_resets": 2, "raw_unknown_sell_cost_hours": 7},
        "rows": [
            {"steps": 0, "solar_production": 100.0, "bill": 850.0, "saved": 0.0, "months": {key: 0.0 for key in months}},
            {"steps": 1, "solar_production": 125.0, "bill": 725.0, "saved": 125.0, "months": {key: 31.25 for key in months}},
        ],
    }

    async def rendered(value) -> str:
        coordinator.async_what_if = AsyncMock(return_value=JobResult(value=value))
        await run(hass)
        return "\n".join(_render(hass, content) for content in cards)

    text = await rendered(simulation(solar_comparison=comparison))
    assert hass.states.get(f"binary_sensor.{PREFIX}_what_if_has_solar").state == "on"
    assert f"### {DA_TEXTS['what_if_solar_section']}" in text
    assert "| **100 %** | 850.00 kr | – | – | – | – | – | – |" in text
    assert "| **125 %** | 725.00 kr | 125.00 kr | 400.00 kr | 10.00 år | 4000.00 kr | 400.00 kr | 10.00 år |" in text
    assert "| 2026-02 | 31.25 kr |" in text and "antal nulstillinger (2)" in text and "Estimerede timer: 100." in text
    assert f"{DA_TEXTS['what_if_module_missing_sell_cost']} (7)" in text
    assert DA_TEXTS["what_if_solar_no_price"] not in text and "None" not in text and "Undefined" not in text
    # the table is followed by a blank line, so the text below it is not a row
    table = text[text.index("| **125 %**"):].split("\n")
    assert table[1].strip() == ""

    # the note on the colours is only there when the chart has them: not with one step
    assert DA_TEXTS["what_if_solar_color_legend"] not in text
    more = {"steps": 2, "solar_production": 150.0, "bill": 700.0, "saved": 150.0, "months": {key: 37.5 for key in months}}
    text = await rendered(simulation(solar_comparison={**comparison, "rows": [*comparison["rows"], more]}))
    assert f"\n{DA_TEXTS['what_if_solar_color_legend']}" in text

    text = await rendered(simulation(solar_comparison={**comparison, "price": 0.0}))
    assert DA_TEXTS["what_if_solar_no_price"] in text and "0.00 år" not in text
    text = await rendered(simulation())
    assert DA_TEXTS["what_if_solar_section"] not in text
    assert hass.states.get(f"binary_sensor.{PREFIX}_what_if_has_solar").state == "off"


async def test_the_module_table_shows_the_basis_of_the_payback(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    comparison = module_comparison()
    cards = _what_if_markdown(coordinator)

    async def rendered(sim) -> str:
        coordinator.async_what_if = AsyncMock(return_value=JobResult(value=sim))
        await run(hass)
        return "\n".join(_render(hass, content) for content in cards)

    # an older result: after wear, with a hint to run again
    text = await rendered(simulation(module_comparison=comparison))
    assert "tæller to gange" in text and "besparelse pr. år før slid" not in text and "⚠️" not in text

    # a new result: before wear; the current battery does not cover its wear and is flagged
    comparison = deepcopy(comparison)
    for row, (bill, wear) in zip(comparison["annual"]["rows"], [(1300.0, 500.0), (950.0, 200.0), (930.0, 210.0)]):
        row["annual_bill"]["with"] = bill
        row["annual_wear"] = wear
    comparison["annual"]["rows"][1]["marginal_vs_previous"].update(
        annual_gain=350.0, payback_years=2.86, annual_saving_before_wear=50.0, payback_before_wear_years=20.0
    )
    await set_number(hass, "what_if_practice_share", 80)
    text = await rendered(simulation(module_comparison=comparison))
    assert "ekstra besparelse pr. år før slid" in text and "besparelse pr. år før slid mod intet batteri" in text
    assert "5.00 år ⚠️" in text and "20.00 år |" in text and "levetid" in text
    # the current battery does not cover its wear in practice either: 2000 / (80 % of 400)
    assert "6.25 år ⚠️" in text
    assert "tæller to gange" not in text and "None" not in text and "Undefined" not in text


async def test_the_payback_of_the_current_battery_renders_without_the_module_comparison(hass, loaded_entry):
    coordinator = loaded_entry.runtime_data
    cards = _what_if_markdown(coordinator)

    async def rendered(payback) -> str:
        coordinator.async_what_if = AsyncMock(return_value=JobResult(value=simulation(current_payback=payback)))
        await run(hass)
        return "\n".join(_render(hass, content) for content in cards)

    payback = {
        "battery_size": 10.0, "cost": 30000.0, "annual_gain": 2000.0, "annual_wear": 500.0,
        "annual_saving_before_wear": 2500.0, "payback_before_wear_years": 12.0, "method": "estimated",
        "status_reason": None, "estimated_hours": 100,
        "warnings": {"dst_replay_resets": 2, "tariff_estimated_hours": 0, "raw_current_sell_cost_hours": 0},
    }
    await set_number(hass, "what_if_practice_share", 80)
    text = await rendered(payback)
    for expected in (
        "Tilbagebetaling for nuværende batteri (10.0 kWh)", "30000.00", "2500.00", "12 år", "15 år",
        "trækker ikke slid fra", "Estimerede timer: 100.", "antal nulstillinger (2)",
    ):
        assert expected in text, expected
    assert "None" not in text and "Undefined" not in text

    unavailable = {**payback, "annual_saving_before_wear": None, "status_reason": "missing_sell_price"}
    text = await rendered(unavailable)
    assert "Historiske salgspriser mangler" in text and "2500.00" not in text
