"""A flexible load at runtime (coordinator/flexible/): the entities follow the plan and the clock, only real prices of the
named battery count, missing data gives no plan (off, with a reason), the run time is counted, kept and restored, and the plan
is made in the executor. The battery is a config entry in the LOADED state whose coordinator only has a real combined price
provider (no worker, no engine run)."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from flexible_helpers.py (pytest needs them by name)
import dataclasses
import datetime
import json
import threading

from unittest.mock import AsyncMock

import pytest

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

import custom_components.battmind as battmind_module
from custom_components.battmind.const import DOMAIN, FLEXIBLE_DEFAULTS, OPTIONS_VERSION, SIGNAL_UPDATE
from custom_components.battmind.coordinator.flexible import (
    load as flexible_load, planning as flexible_planning, storage as flexible_storage,
)
from custom_components.battmind.diagnostics import async_get_config_entry_diagnostics
from custom_components.battmind.management.backup import async_export

from .flexible_helpers import (  # noqa: F401 - with the fixtures
    DAY,
    FakePrices,
    _at,
    _battery,
    _battery_gone,
    _battery_loaded,
    _coordinator,
    _hourly,
    _load,
    _move,
    _provider,
    _run_now,
    _start,
    _store_data,
    _stored,
    _utc_iso,
    copenhagen,
)


# --------------------------------------------------------------------------- #
# The plan and the clock
# --------------------------------------------------------------------------- #


async def test_the_entities_follow_the_plan_count_the_run_time_and_store_it(hass: HomeAssistant, freezer, hass_storage) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3}), refund=0.1))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2)

    state = _run_now(hass)
    assert state.state == "off"
    assert state.attributes["status"] == "planned" and state.attributes["reason"] is None
    assert state.attributes["runs"] == [["2026-12-17T03:00+01:00", "2026-12-17T05:00+01:00"]]
    assert state.attributes["window_start"] == "2026-12-17T00:00+01:00" and state.attributes["window_end"] == "2026-12-18T00:00+01:00"
    assert state.attributes["cost_index"] == 0.3  # (0.2 - 0.1) + (0.3 - 0.1): the refund comes off every bought kWh
    assert state.attributes["next_change"] == "2026-12-17T03:00+01:00"
    assert state.attributes["resolution_minutes"] is None  # every hour could be chosen on its own
    assert hass.states.get("sensor.pool_next_start").state == "2026-12-17T02:00:00+00:00"
    assert float(hass.states.get("sensor.pool_remaining").state) == 2.0
    assert hass.states.get("sensor.pool_remaining").attributes["unit_of_measurement"] == "h"

    await _move(hass, freezer, _at(DAY, 3))
    assert _run_now(hass).state == "on"
    stored = _stored(hass_storage, entry)
    assert stored["starts_used"] == 1 and stored["running_since"] == "2026-12-17T02:00:00+00:00"
    assert stored["window_start"] == "2026-12-16T23:00:00+00:00"

    await _move(hass, freezer, _at(DAY, 4))
    assert _run_now(hass).state == "on"
    assert _run_now(hass).attributes["done_hours"] == 1.0

    await _move(hass, freezer, _at(DAY, 5))
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "done" and state.attributes["done_hours"] == 2.0
    assert float(hass.states.get("sensor.pool_remaining").state) == 0.0
    assert hass.states.get("sensor.pool_next_start").state == "unknown"
    stored = _stored(hass_storage, entry)
    assert stored["done_seconds"] == 7200.0 and stored["starts_used"] == 1 and stored["running_since"] is None


async def test_only_real_prices_are_planned_never_a_forecast(hass: HomeAssistant, freezer) -> None:
    real = _hourly(DAY, {hour: 1.0 for hour in range(13)})
    real = {hour: price for hour, price in real.items() if hour.hour < 13}
    # a second provider with a cheaper forecast in quarters: the common grid becomes 15 minutes, and the first provider's real
    # hourly prices cover each of their hours on it
    forecast = {
        datetime.datetime.combine(DAY, datetime.time(hour, minute)): (-5.0 if hour == 20 else 0.5)
        for hour in range(13, 24)
        for minute in (0, 15, 30, 45)
    }
    provider = _provider(real, None, 0.0, FakePrices({}, forecast, "quarters"))
    _battery(hass, provider)
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2)

    slots = entry.runtime_data.price_slots(provider)
    assert len(slots) == 13 * 4 and all(slot.end <= datetime.datetime.combine(DAY, datetime.time(13)) for slot in slots)
    assert {slot.end - slot.start for slot in slots} == {datetime.timedelta(minutes=15)}
    assert {slot.price for slot in slots} == {1.0}
    state = _run_now(hass)
    # 11 hours without a real price can still hold the 2 hours: nothing has to run yet, the forecast is never used
    assert state.state == "off" and state.attributes["status"] == "prices_pending" and state.attributes["reason"] == "waiting_for_prices"
    assert state.attributes["runs"] == [] and state.attributes["known_until"] == "2026-12-17T13:00+01:00"


async def test_prices_pending_gives_unknown_planned_cost_and_energy(hass: HomeAssistant, freezer) -> None:
    real = _hourly(DAY, {hour: 1.0 for hour in range(13)})
    real = {hour: price for hour, price in real.items() if hour.hour < 13}
    # a second provider with a cheaper forecast in quarters: the common grid becomes 15 minutes, and the first provider's real
    # hourly prices cover each of their hours on it
    forecast = {
        datetime.datetime.combine(DAY, datetime.time(hour, minute)): (-5.0 if hour == 20 else 0.5)
        for hour in range(13, 24)
        for minute in (0, 15, 30, 45)
    }
    provider = _provider(real, None, 0.0, FakePrices({}, forecast, "quarters"))
    _battery(hass, provider)
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)

    slots = entry.runtime_data.price_slots(provider)
    assert len(slots) == 13 * 4 and all(slot.end <= datetime.datetime.combine(DAY, datetime.time(13)) for slot in slots)
    assert {slot.end - slot.start for slot in slots} == {datetime.timedelta(minutes=15)}
    assert {slot.price for slot in slots} == {1.0}
    state = _run_now(hass)
    # nothing is planned in the known prices and 2 hours are still needed: the figures are unknown, not 0
    assert state.attributes["status"] == "prices_pending" and state.attributes["runs"] == []
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_no_real_prices_give_no_runs(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider({}))
    await _start(hass, freezer, _at(DAY, 0, 30))
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "no_prices" and state.attributes["reason"] == "no_real_prices"
    assert hass.states.get("sensor.pool_next_start").state == "unknown"


async def test_without_the_battery_there_is_no_plan(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 0, 30), battery_id="gone")
    state = _run_now(hass)
    # without prices the planner gets no slots: nothing runs (only a running block's min run lock could), the reason is the
    # runtime's
    assert state.state == "off" and state.attributes["status"] == "no_prices" and state.attributes["reason"] == "no_battery"
    assert state.attributes["runs"] == [] and state.attributes["cost_index"] is None


async def test_a_battery_that_reloads_is_looked_up_again(hass: HomeAssistant, freezer) -> None:
    battery = _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 2, 30), hours=1)
    assert _run_now(hass).attributes["runs"] == [["2026-12-17T03:00+01:00", "2026-12-17T04:00+01:00"]]

    battery.mock_state(hass, ConfigEntryState.NOT_LOADED)
    await hass.async_block_till_done()
    state = _run_now(hass)
    # nothing was running: off, and the plan made on the old prices is gone (never a favourable default)
    assert state.state == "off" and state.attributes["reason"] == "battery_not_loaded" and state.attributes["runs"] == []
    assert state.attributes["status"] == "no_prices" and state.attributes["starts_used"] == 0

    battery.runtime_data = _coordinator(None)  # set up again, no prices yet
    battery.mock_state(hass, ConfigEntryState.LOADED)
    await hass.async_block_till_done()
    assert _run_now(hass).attributes["reason"] == "no_price_provider"

    battery.runtime_data = _coordinator(_provider(_hourly(DAY, {5: 0.1})))  # its first job: new prices, a new coordinator
    async_dispatcher_send(hass, SIGNAL_UPDATE.format(entry_id=battery.entry_id), "current_charging_rule")
    await hass.async_block_till_done()
    assert _run_now(hass).attributes["runs"] == [["2026-12-17T05:00+01:00", "2026-12-17T06:00+01:00"]]
    assert _run_now(hass).attributes["reason"] is None


# --------------------------------------------------------------------------- #
# The window and the run time
# --------------------------------------------------------------------------- #


async def test_a_new_window_starts_the_run_time_again(hass: HomeAssistant, freezer, hass_storage) -> None:
    next_day = DAY + datetime.timedelta(days=1)
    real = {**_hourly(DAY, {23: 0.1}), **_hourly(next_day, {})}
    _battery(hass, _provider(real))
    entry = await _start(hass, freezer, _at(DAY, 22, 30), hours=1, window_start="22:00", window_end="06:00")
    assert _run_now(hass).attributes["runs"] == [["2026-12-17T23:00+01:00", "2026-12-18T00:00+01:00"]]
    await _move(hass, freezer, _at(DAY, 23))
    assert _run_now(hass).state == "on"
    await _move(hass, freezer, _at(next_day, 0))
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "done" and state.attributes["done_hours"] == 1.0

    await _move(hass, freezer, _at(next_day, 6))  # the end of the window: the next instance starts at 22:00
    state = _run_now(hass)
    assert state.attributes["window_start"] == "2026-12-18T22:00+01:00"
    assert state.attributes["done_hours"] == 0.0 and state.attributes["starts_used"] == 0
    assert float(hass.states.get("sensor.pool_remaining").state) == 1.0
    assert _stored(hass_storage, entry)["window_start"] == "2026-12-18T21:00:00+00:00"


async def test_the_running_entity_decides_what_counts_as_run_time(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set("switch.pump", "off")
    _battery(hass, _provider(_hourly(DAY, {20: 0.2, 21: 0.2})))
    await _start(hass, freezer, _at(DAY, 10), hours=2, running_entity_id="switch.pump")
    assert _run_now(hass).state == "off"
    hass.states.async_set("switch.pump", "on")  # the user runs it by hand
    await hass.async_block_till_done()
    await _move(hass, freezer, _at(DAY, 10, 30))
    hass.states.async_set("switch.pump", "off")
    await hass.async_block_till_done()
    state = _run_now(hass)
    assert state.attributes["done_hours"] == 0.5 and state.attributes["starts_used"] == 1
    assert float(hass.states.get("sensor.pool_remaining").state) == 1.5


async def test_a_running_entity_that_drops_out_briefly_is_not_a_stop_and_a_start(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set("switch.pump", "off")
    _battery(hass, _provider(_hourly(DAY, {20: 0.2, 21: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 10), hours=2, running_entity_id="switch.pump", contiguous=True)
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    await _move(hass, freezer, _at(DAY, 10, 20))
    hass.states.async_set("switch.pump", "unavailable")  # a short Wi-Fi drop
    await hass.async_block_till_done()
    await _move(hass, freezer, _at(DAY, 10, 25))
    assert _load(entry).running and _run_now(hass).attributes["starts_used"] == 1
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    await _move(hass, freezer, _at(DAY, 10, 30))
    state = _run_now(hass)
    # the same block: no second start; the minutes nobody knew are not run time
    assert state.attributes["starts_used"] == 1 and state.attributes["done_hours"] == pytest.approx(25 / 60, abs=0.01)


async def test_a_running_entity_unknown_for_long_counts_as_stopped(hass: HomeAssistant, freezer, hass_storage) -> None:
    hass.states.async_set("switch.pump", "off")
    _battery(hass, _provider(_hourly(DAY, {20: 0.2, 21: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 10), hours=2, running_entity_id="switch.pump")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    await _move(hass, freezer, _at(DAY, 10, 20))
    hass.states.async_set("switch.pump", "unknown")
    await hass.async_block_till_done()
    await _move(hass, freezer, _at(DAY, 10, 29))
    assert _load(entry).running
    await _move(hass, freezer, _at(DAY, 10, 30))  # ten minutes without a known state: stopped, by the clock alone
    assert not _load(entry).running and _stored(hass_storage, entry)["running_since"] is None
    state = _run_now(hass)
    assert state.attributes["done_hours"] == pytest.approx(20 / 60, abs=0.01) and state.attributes["starts_used"] == 1
    hass.states.async_set("switch.pump", "on")  # back later: a new block
    await hass.async_block_till_done()
    assert _load(entry).running and _run_now(hass).attributes["starts_used"] == 2


async def test_a_restart_before_the_running_entity_is_loaded_keeps_the_block(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
        block_counted=True,
    )
    _battery(hass, _provider(_hourly(DAY, {20: 0.2, 21: 0.2})))
    # the switch's integration is not set up yet: no state at all
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=2, running_entity_id="switch.pump", contiguous=True)
    assert _load(entry).running and _run_now(hass).attributes["starts_used"] == 1
    await _move(hass, freezer, _at(DAY, 10, 2))
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    assert _load(entry).running and _run_now(hass).attributes["starts_used"] == 1
    assert _stored(hass_storage, entry)["running_since"] == _utc_iso(now - datetime.timedelta(minutes=10))


async def test_two_loads_in_the_same_house_plan_on_their_own(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3, 5: 0.4})))
    await _start(hass, freezer, _at(DAY, 0, 30), prefix="pool", hours=1)
    await _start(hass, freezer, _at(DAY, 0, 30), prefix="heater", hours=3)
    assert _run_now(hass, "pool").attributes["runs"] == [["2026-12-17T03:00+01:00", "2026-12-17T04:00+01:00"]]
    assert _run_now(hass, "heater").attributes["runs"] == [["2026-12-17T03:00+01:00", "2026-12-17T06:00+01:00"]]


# --------------------------------------------------------------------------- #
# Restart
# --------------------------------------------------------------------------- #


async def test_a_restart_keeps_the_run_time_and_a_running_block_within_its_min_run_time(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=3600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
        block_counted=True,
    )
    _battery(hass, _provider(_hourly(DAY, {15: 0.1, 16: 0.1}, default=3.0)))
    await _start(hass, freezer, now, entry_id="flex1", hours=1.25, min_run_minutes=60)
    state = _run_now(hass)
    # the block goes on through the dear hour until its hour is over (the lock), the stored hour still counts
    assert state.state == "on" and state.attributes["starts_used"] == 1
    assert state.attributes["runs"][0] == ["2026-12-17T09:50+01:00", "2026-12-17T11:00+01:00"]
    assert state.attributes["done_hours"] == pytest.approx(1.0, abs=0.01)


async def test_the_first_state_written_after_a_restart_is_the_restored_one(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=3600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
        block_counted=True,
    )
    written: dict[str, list[str]] = {}

    @callback
    def changed(event) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is not None and (old is None or old.state != new.state):  # the states written, not attribute changes
            written.setdefault(event.data["entity_id"], []).append(new.state)

    hass.bus.async_listen(EVENT_STATE_CHANGED, changed)
    _battery(hass, None, state=ConfigEntryState.SETUP_IN_PROGRESS)
    await _start(hass, freezer, now, entry_id="flex1", hours=2, min_run_minutes=60)
    # never the full two hours first, and never off before the restored block's lock: an automation would follow that
    assert written["sensor.pool_remaining"] == ["1.0"]
    assert written["binary_sensor.pool_run_now"] == ["on"]


async def test_after_a_long_gap_the_block_counts_as_stopped(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=3600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=30)), saved_at=_utc_iso(now - datetime.timedelta(minutes=20)),
    )
    _battery(hass, _provider(_hourly(DAY, {15: 0.1, 16: 0.1}, default=3.0)))
    await _start(hass, freezer, now, entry_id="flex1", hours=2, min_run_minutes=60)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["done_hours"] == 1.0 and state.attributes["starts_used"] == 1
    assert state.attributes["runs"] == [["2026-12-17T15:00+01:00", "2026-12-17T16:00+01:00"]]


async def test_the_run_time_of_another_window_is_not_restored(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(hass_storage, "flex1", window_start=_utc_iso(_at(DAY - datetime.timedelta(days=1), 0)), done_seconds=7200.0,
                starts_used=1, running_since=None, saved_at=_utc_iso(now - datetime.timedelta(minutes=1)))
    _battery(hass, _provider(_hourly(DAY, {15: 0.1, 16: 0.1})))
    await _start(hass, freezer, now, entry_id="flex1", hours=2)
    assert _run_now(hass).attributes["done_hours"] == 0.0 and _run_now(hass).attributes["status"] == "planned"


async def test_unload_keeps_the_store_and_removal_deletes_it(hass: HomeAssistant, freezer, hass_storage) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=1)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _stored(hass_storage, entry)["window_start"] == "2026-12-16T23:00:00+00:00"
    assert hass.states.get("binary_sensor.pool_run_now").state == "unavailable"
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert f"{DOMAIN}.{entry.entry_id}.flexible" not in hass_storage


# --------------------------------------------------------------------------- #
# The other parts of the integration leave a flexible load alone
# --------------------------------------------------------------------------- #


async def test_battery_actions_and_the_import_refuse_a_flexible_load(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30))
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "enforce_planning", {"config_entry_id": entry.entry_id}, blocking=True)
    # a flexible load is loaded, but it is not a battery: not 'not loaded'
    assert err.value.translation_key == "not_an_entry"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "enforce_planning", {"config_entry_id": "nothing"}, blocking=True)
    assert err.value.translation_key == "entry_not_loaded"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "import_data", {"config_entry_id": entry.entry_id, "file": "x.json"}, blocking=True)
    assert err.value.translation_key == "not_an_entry"
    with pytest.raises(ServiceValidationError) as err:  # an unknown id: the same answer as the other actions
        await hass.services.async_call(DOMAIN, "import_data", {"config_entry_id": "nothing", "file": "x.json"}, blocking=True)
    assert err.value.translation_key == "entry_not_loaded"
    with pytest.raises(HomeAssistantError):
        await async_export(hass, entry)


async def test_the_diagnostics_of_a_flexible_load_name_no_entity(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set("switch.pump", "off")
    battery = _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), running_entity_id="switch.pump")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics)
    assert "switch.pump" not in text and battery.entry_id not in text
    assert diagnostics["options"]["running_entity_id"] == "<set>" and diagnostics["options"]["battery_entry_id"] == "<set>"
    # the name the user gave the load (it can name a person or a place) is not exported either
    assert diagnostics["options"]["name"] == "<set>" and '"pool"' not in text
    assert diagnostics["runtime"]["plan"]["status"] == "planned"
    assert diagnostics["runtime"]["planning"] is True  # the planning switch is part of the diagnostics (not a name or an entity)


# --------------------------------------------------------------------------- #
# Lifecycle and the edges of the calculation
# --------------------------------------------------------------------------- #


async def test_unload_during_a_calculation_cancels_it_and_leaves_no_timer(hass: HomeAssistant, freezer, monkeypatch) -> None:
    real_plan = flexible_planning.plan_flexible
    entered, release = threading.Event(), threading.Event()
    blocking = {"on": False}

    def plan(*args, **kwargs):
        if blocking["on"]:
            entered.set()
            release.wait(10)
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=1)
    load = _load(entry)
    blocking["on"] = True
    load.request()
    try:
        assert await hass.async_add_executor_job(entered.wait, 10)
        task = load._task
        assert task is not None and not task.done()
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert task.cancelled() or task.done()
    finally:
        release.set()
    await hass.async_block_till_done()
    calculations = load.calculations
    assert load._unsubs == [] and load._edge_unsub is None
    # the clock, the battery and the interval reach it no more
    await _move(hass, freezer, _at(DAY, 4))
    async_dispatcher_send(hass, SIGNAL_UPDATE.format(entry_id="battery1"), "current_charging_rule")
    await hass.async_block_till_done()
    assert load.calculations == calculations
    assert hass.states.get("binary_sensor.pool_run_now").state == "unavailable"


async def test_a_plan_for_another_window_is_made_again(hass: HomeAssistant, freezer, monkeypatch) -> None:
    real_plan = flexible_planning.plan_flexible
    calls: list[tuple] = []
    clock = {"now": dt_util.as_utc(_at(DAY, 7, 59))}
    for module in (flexible_load, flexible_planning, flexible_storage):
        monkeypatch.setattr(module, "_utcnow", lambda: clock["now"])

    def plan(now, slots, *args, **kwargs):
        if slots:  # not the plan without prices shown meanwhile
            calls.append(kwargs["window"])
        if len(calls) == 1:  # the window ends while the first plan is made: that plan is of the window that is over
            clock["now"] = dt_util.as_utc(_at(DAY, 8, 1))
        return real_plan(now, slots, *args, **kwargs)

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    _battery(hass, _provider({**_hourly(DAY, {3: 0.2}), **_hourly(DAY + datetime.timedelta(days=1), {3: 0.2})}))
    entry = await _start(hass, freezer, _at(DAY, 7, 59), hours=1, window_start="00:00", window_end="08:00")
    # once more for the next window, which is passed to the planner: no loop
    next_day = DAY + datetime.timedelta(days=1)
    assert calls == [(at := datetime.datetime.combine(DAY, datetime.time()), at.replace(hour=8)),
                     (at + datetime.timedelta(days=1), datetime.datetime.combine(next_day, datetime.time(8)))]
    assert _load(entry).calculations == 2
    state = _run_now(hass)
    assert state.attributes["window_start"] == "2026-12-18T00:00+01:00"
    assert state.attributes["runs"] == [["2026-12-18T03:00+01:00", "2026-12-18T04:00+01:00"]]


async def test_plans_that_disagree_do_not_keep_the_calculation_busy(hass: HomeAssistant, freezer, monkeypatch) -> None:
    real_plan = flexible_planning.plan_flexible
    calls = {"n": 0}

    def plan(now, slots, settings, state, **kwargs):
        calls["n"] += 1
        result = real_plan(now, slots, settings, state, **kwargs)
        if calls["n"] % 2:  # every other plan runs now, the next one not: each is a start or a stop
            return dataclasses.replace(result, runs=((now, now + datetime.timedelta(hours=1)),))
        return dataclasses.replace(result, runs=())

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=1)
    # the first plan and at most two more for the starts and stops it caused
    assert calls["n"] <= 3


async def test_a_battery_deleted_or_disabled_after_setup_gives_no_plan_but_keeps_the_lock(hass: HomeAssistant, freezer, monkeypatch) -> None:
    # the fake batteries have no databases to back up when they are removed
    monkeypatch.setattr(battmind_module, "async_remove_entry", AsyncMock())
    battery = _battery(hass, _provider(_hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)))
    second = _battery(hass, _provider(_hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)), entry_id="battery2")
    entry = await _start(hass, freezer, _at(DAY, 9, 30), hours=2, min_run_minutes=60)
    other = await _start(hass, freezer, _at(DAY, 9, 30), prefix="heater", battery_id="battery2", hours=2, min_run_minutes=60)
    await _move(hass, freezer, _at(DAY, 10))
    await _move(hass, freezer, _at(DAY, 10, 15))
    assert _run_now(hass).state == "on" and _run_now(hass, "heater").state == "on"

    battery.mock_state(hass, ConfigEntryState.NOT_LOADED)  # never set up for real: there is nothing to unload
    await hass.config_entries.async_remove(battery.entry_id)
    await hass.async_block_till_done()
    second.mock_state(hass, ConfigEntryState.NOT_LOADED)
    assert await hass.config_entries.async_set_disabled_by(second.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    for prefix, reason in (("pool", "no_battery"), ("heater", "battery_not_loaded")):
        state = _run_now(hass, prefix)
        assert state.attributes["reason"] == reason and state.attributes["status"] == "no_prices"
        assert state.state == "on" and state.attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T11:00+01:00"]]
    await _move(hass, freezer, _at(DAY, 11))
    assert _run_now(hass).state == "off" and _run_now(hass, "heater").state == "off"
    assert _load(entry).starts_used == 1 and _load(other).starts_used == 1


async def test_two_loads_on_one_battery_hold_their_own_blocks(hass: HomeAssistant, freezer) -> None:
    prices = _hourly(DAY, {10: 0.1, 11: 0.1, 12: 0.2}, default=3.0)
    battery = _battery(hass, _provider(prices))
    pool = await _start(hass, freezer, _at(DAY, 9, 30), prefix="pool", hours=2, min_run_minutes=90, contiguous=True)
    heater = await _start(hass, freezer, _at(DAY, 9, 30), prefix="heater", hours=1, min_run_minutes=30)
    await _move(hass, freezer, _at(DAY, 10))
    assert _run_now(hass, "pool").state == "on" and _run_now(hass, "heater").state == "on"
    await _move(hass, freezer, _at(DAY, 10, 10))
    await _battery_gone(hass, battery)
    # each keeps its own lock: the pool until 11:30, the heater until 10:30
    assert _run_now(hass, "pool").attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T11:30+01:00"]]
    assert _run_now(hass, "heater").attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T10:30+01:00"]]
    await _move(hass, freezer, _at(DAY, 10, 20))
    await _battery_loaded(hass, battery, _provider(prices))
    assert _run_now(hass, "pool").attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T12:00+01:00"]]
    assert _run_now(hass, "heater").attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T11:00+01:00"]]
    assert _load(pool).starts_used == 1 and _load(heater).starts_used == 1


async def test_an_older_flexible_entry_keeps_its_options(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=1.5)
    assert entry.minor_version == OPTIONS_VERSION
    assert entry.options == {**FLEXIBLE_DEFAULTS, "name": "pool", "battery_entry_id": "battery1", "hours": 1.5}
