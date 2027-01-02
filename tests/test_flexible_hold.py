"""A flexible load at runtime without a plan for a while: a running block is held, never ended and never started again."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from flexible_helpers.py (pytest needs them by name)
import datetime
import threading

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from custom_components.battmind.const import SIGNAL_UPDATE
from custom_components.battmind.coordinator.flexible import (
    load as flexible_load, planning as flexible_planning, storage as flexible_storage,
)

from .flexible_helpers import (  # noqa: F401 - with the fixtures
    DAY,
    _at,
    _battery,
    _battery_gone,
    _battery_loaded,
    _hourly,
    _load,
    _move,
    _provider,
    _quarters,
    _run_now,
    _start,
    _store_data,
    _stored,
    _utc_iso,
    copenhagen,
)


# --------------------------------------------------------------------------- #
# No plan for a while: a running block is held, never ended and never started again
# --------------------------------------------------------------------------- #


async def test_a_battery_reload_during_a_contiguous_run_keeps_the_block(hass: HomeAssistant, freezer) -> None:
    prices = _hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)
    battery = _battery(hass, _provider(prices))
    entry = await _start(hass, freezer, _at(DAY, 9, 30), hours=2, contiguous=True, min_run_minutes=60)
    await _move(hass, freezer, _at(DAY, 10))
    assert _run_now(hass).state == "on" and _run_now(hass).attributes["starts_used"] == 1

    await _move(hass, freezer, _at(DAY, 10, 20))
    await _battery_gone(hass, battery)  # options saved, or a Cable Juice Planner charger list changed: the battery reloads
    state = _run_now(hass)
    # the min run lock holds without prices: still on, the same block, no new start
    assert state.state == "on" and state.attributes["reason"] == "battery_not_loaded" and state.attributes["status"] == "no_prices"
    assert state.attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T11:00+01:00"]]
    assert state.attributes["starts_used"] == 1 and _load(entry).running

    await _move(hass, freezer, _at(DAY, 10, 40))
    await _battery_loaded(hass, battery, _provider(prices))
    state = _run_now(hass)
    # the block goes on: no second start, no 'no_starts_left'
    assert state.state == "on" and state.attributes["status"] == "planned" and state.attributes["reason"] is None
    assert state.attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T12:00+01:00"]]
    assert state.attributes["starts_used"] == 1
    await _move(hass, freezer, _at(DAY, 12))
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "done" and state.attributes["done_hours"] == 2.0
    assert state.attributes["starts_used"] == 1


async def test_without_a_plan_the_block_runs_only_until_its_lock_ends(hass: HomeAssistant, freezer, hass_storage) -> None:
    prices = _hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)
    battery = _battery(hass, _provider(prices))
    entry = await _start(hass, freezer, _at(DAY, 9, 30), hours=2, contiguous=True, min_run_minutes=60)
    await _move(hass, freezer, _at(DAY, 10))
    await _move(hass, freezer, _at(DAY, 10, 20))
    await _battery_gone(hass, battery)
    await _move(hass, freezer, _at(DAY, 11))  # the lock is over and there is still no price: off, never longer than the lock
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["runs"] == [] and state.attributes["done_hours"] == 1.0
    assert state.attributes["starts_used"] == 1
    await _move(hass, freezer, _at(DAY, 11, 30))  # the time it is off is not run time
    assert _run_now(hass).attributes["done_hours"] == 1.0
    # the battery has been gone longer than the hold: the block has ended
    assert not _load(entry).running and _stored(hass_storage, entry)["running_since"] is None


async def test_a_restart_before_the_battery_is_loaded_keeps_the_running_block(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
        block_counted=True,
    )
    prices = _hourly(DAY, {9: 0.1, 10: 0.1, 11: 0.1}, default=3.0)
    # Home Assistant sets the entries up side by side: the battery is still being set up when the flexible load plans
    battery = _battery(hass, None, state=ConfigEntryState.SETUP_IN_PROGRESS)
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=2, contiguous=True, min_run_minutes=60)
    state = _run_now(hass)
    assert state.state == "on" and state.attributes["reason"] == "battery_not_loaded"
    assert state.attributes["runs"] == [["2026-12-17T09:50+01:00", "2026-12-17T10:50+01:00"]]
    assert state.attributes["starts_used"] == 1
    assert _stored(hass_storage, entry)["running_since"] == _utc_iso(now - datetime.timedelta(minutes=10))

    await _move(hass, freezer, _at(DAY, 10, 5))
    await _battery_loaded(hass, battery, _provider(prices))
    state = _run_now(hass)
    assert state.state == "on" and state.attributes["status"] == "planned" and state.attributes["starts_used"] == 1
    assert state.attributes["runs"] == [["2026-12-17T09:50+01:00", "2026-12-17T12:00+01:00"]]


async def test_a_restart_without_a_min_run_time_holds_the_block_until_the_battery_is_loaded(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
        block_counted=True,
    )
    prices = _hourly(DAY, {9: 0.1, 10: 0.1, 11: 0.1}, default=3.0)
    battery = _battery(hass, None, state=ConfigEntryState.SETUP_IN_PROGRESS)
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=2, contiguous=True)
    state = _run_now(hass)
    # no lock, no price: off (the load is not run on a guess), but the block is not ended either
    assert state.state == "off" and state.attributes["starts_used"] == 1 and _load(entry).running

    await _move(hass, freezer, _at(DAY, 10, 5))
    await _battery_loaded(hass, battery, _provider(prices))
    state = _run_now(hass)
    # the same block goes on: no 'no_starts_left', and the minutes it was off are not run time
    assert state.state == "on" and state.attributes["status"] == "planned" and state.attributes["reason"] is None
    assert state.attributes["starts_used"] == 1 and state.attributes["done_hours"] == pytest.approx(10 / 60, abs=0.01)
    # but it was really off (the binary sensor, which the automation follows): it runs again from 10:05, which is where a min
    # run lock would count from (see the next test)
    assert _load(entry).running_since == dt_util.as_utc(_at(DAY, 10, 5))


async def test_a_held_block_that_runs_again_after_its_lock_gets_a_new_lock_but_no_new_start(hass: HomeAssistant, freezer) -> None:
    cheap = {datetime.time(hour, minute) for hour in (10, 11) for minute in (0, 15, 30, 45)}
    prices = _quarters(DAY, cheap)
    battery = _battery(hass, _provider(prices))
    entry = await _start(hass, freezer, _at(DAY, 9, 30), hours=1.5, min_run_minutes=60)
    await _move(hass, freezer, _at(DAY, 10))
    await _move(hass, freezer, _at(DAY, 10, 55))
    await _battery_gone(hass, battery)  # held until 11:05; the lock of the block (10:00) ends at 11:00
    await _move(hass, freezer, _at(DAY, 11))
    assert _run_now(hass).state == "off" and _load(entry).running and _load(entry).paused
    await _move(hass, freezer, _at(DAY, 11, 3))
    await _battery_loaded(hass, battery, _provider(prices))
    state = _run_now(hass)
    # the load was off from 11:00 to 11:03: a new physical run, with its own hour of lock (to 12:03, the end of its quarter
    # 12:15), though half an hour would cover the need; still the same block (one start), and the 3 minutes off are not run time
    assert state.state == "on" and state.attributes["starts_used"] == 1
    assert state.attributes["runs"] == [["2026-12-17T11:03+01:00", "2026-12-17T12:15+01:00"]]
    assert state.attributes["done_hours"] == 1.0


async def test_a_running_entity_that_turns_off_during_a_hold_is_a_real_stop(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set("switch.pump", "off")
    battery = _battery(hass, _provider(_hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)))
    entry = await _start(hass, freezer, _at(DAY, 9, 30), hours=2, min_run_minutes=60, running_entity_id="switch.pump")
    await _move(hass, freezer, _at(DAY, 10))
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    await _move(hass, freezer, _at(DAY, 10, 20))
    await _battery_gone(hass, battery)
    hass.states.async_set("switch.pump", "off")  # the user (or the automation) switched it off: never swallowed by the hold
    await hass.async_block_till_done()
    assert not _load(entry).running and _run_now(hass).attributes["done_hours"] == pytest.approx(20 / 60, abs=0.01)
    await _move(hass, freezer, _at(DAY, 10, 25))
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    assert _load(entry).running and _run_now(hass).attributes["starts_used"] == 2


async def test_in_one_go_with_a_running_entity_a_stop_without_a_plan_leaves_the_rest_unplanned(hass: HomeAssistant, freezer) -> None:
    # documented limitation (docs/flexible-load.md): with a running entity, a block whose lock is over while there is no plan is not
    # held, so the user's automation switching the load off is a real stop. In one go allows one start per window: when the plan
    # comes back, the rest of the window does not run
    hass.states.async_set("switch.pump", "on")
    battery = _battery(hass, _provider(_hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)))
    entry = await _start(hass, freezer, _at(DAY, 10), hours=2, contiguous=True, min_run_minutes=60, running_entity_id="switch.pump",
                         window_start="08:00", window_end="16:00")
    assert _run_now(hass).state == "on" and _load(entry).starts_used == 1
    await _move(hass, freezer, _at(DAY, 10, 55))
    await _battery_gone(hass, battery)
    await _move(hass, freezer, _at(DAY, 11))  # the lock is over with no plan: off, and the pump still runs
    assert _run_now(hass).state == "off" and _load(entry).running
    await _move(hass, freezer, _at(DAY, 11, 1))
    hass.states.async_set("switch.pump", "off")  # the automation switches it off: a real stop, counted
    await hass.async_block_till_done()
    assert not _load(entry).running and _run_now(hass).attributes["done_hours"] == pytest.approx(61 / 60, abs=0.01)
    await _move(hass, freezer, _at(DAY, 11, 3))
    await _battery_loaded(hass, battery, _provider(_hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)))
    await _move(hass, freezer, _at(DAY, 11, 20))
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "insufficient_window" and state.attributes["reason"] == "no_starts_left"
    assert state.attributes["starts_used"] == 1
    await _move(hass, freezer, _at(DAY, 11, 45))  # 11:00-12:00 is priced and the window goes on: still no start
    assert _run_now(hass).state == "off" and not _load(entry).running


async def test_no_hold_starts_when_nothing_runs(hass: HomeAssistant, freezer) -> None:
    battery = _battery(hass, _provider(_hourly(DAY, {15: 0.1}, default=3.0)))
    entry = await _start(hass, freezer, _at(DAY, 9, 30), hours=1)
    await _battery_gone(hass, battery)
    assert not _load(entry).running and _load(entry)._hold_until is None


async def test_the_counters_are_written_when_home_assistant_stops(hass: HomeAssistant, freezer, hass_storage) -> None:
    hass.states.async_set("switch.pump", "off")
    _battery(hass, _provider(_hourly(DAY, {20: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 10), hours=2, running_entity_id="switch.pump")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    freezer.move_to(_at(DAY, 10, 0) + datetime.timedelta(seconds=40))  # no timer due
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    stored = _stored(hass_storage, entry)
    assert stored["saved_at"] == _utc_iso(_at(DAY, 10) + datetime.timedelta(seconds=40)) and stored["done_seconds"] == 40.0
    assert await hass.config_entries.async_unload(entry.entry_id)  # the listener that fired is not removed again


async def test_a_running_block_is_written_at_least_every_minute(hass: HomeAssistant, freezer, hass_storage) -> None:
    hass.states.async_set("switch.pump", "off")
    _battery(hass, _provider(_hourly(DAY, {20: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 10), hours=2, running_entity_id="switch.pump")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    moment = _at(DAY, 10)
    for _step in range(8):  # the battery publishes every 30 seconds: each event must not push the write back
        moment += datetime.timedelta(seconds=30)
        await _move(hass, freezer, moment)
        async_dispatcher_send(hass, SIGNAL_UPDATE.format(entry_id="battery1"), "current_charging_rule")
        await hass.async_block_till_done()
        saved_at = datetime.datetime.fromisoformat(_stored(hass_storage, entry)["saved_at"])
        assert moment - saved_at <= datetime.timedelta(seconds=61)


async def test_a_restart_after_a_long_gap_with_the_load_on_is_a_new_block(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=1200.0, starts_used=1, block_counted=True,
        running_since=_utc_iso(now - datetime.timedelta(minutes=30)), saved_at=_utc_iso(now - datetime.timedelta(minutes=11)),
    )
    hass.states.async_set("switch.pump", "on")  # it ran on through the restart: its time since the save is not known
    _battery(hass, _provider(_hourly(DAY, {20: 0.2})))
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=2, running_entity_id="switch.pump")
    load = _load(entry)
    assert load.running and load.running_since == dt_util.as_utc(now) and load.starts_used == 2
    assert load.done_seconds == 1200.0


async def test_a_reload_during_a_hold_does_not_make_the_hold_longer(hass: HomeAssistant, freezer, hass_storage) -> None:
    battery = _battery(hass, _provider(_hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)))
    entry = await _start(hass, freezer, _at(DAY, 9, 30), entry_id="flex1", hours=2)
    await _move(hass, freezer, _at(DAY, 10))
    await _move(hass, freezer, _at(DAY, 10, 20))
    await _battery_gone(hass, battery)  # held until 10:30 (no lock: off, its time not counted)
    await _move(hass, freezer, _at(DAY, 10, 25))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    stored = _stored(hass_storage, entry)
    assert stored["paused"] == "off" and stored["hold_until"] == _utc_iso(_at(DAY, 10, 30))
    assert _load(entry).running and _load(entry).paused
    await _move(hass, freezer, _at(DAY, 10, 30))  # the hold ends when it would have without the reload (not at 10:35)
    assert not _load(entry).running and _run_now(hass).attributes["done_hours"] == pytest.approx(20 / 60, abs=0.01)


async def test_the_time_before_a_restored_block_is_seen_running_is_not_run_time(hass: HomeAssistant, freezer, hass_storage, monkeypatch) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1, block_counted=True,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
    )
    clock = {"now": dt_util.as_utc(now)}
    for module in (flexible_load, flexible_planning, flexible_storage):
        monkeypatch.setattr(module, "_utcnow", lambda: clock["now"])
    real_plan = flexible_planning.plan_flexible

    def plan(when, slots, *args, **kwargs):
        if slots:  # the first plan takes three minutes (a busy executor); the switch is still not known
            clock["now"] = dt_util.as_utc(now + datetime.timedelta(minutes=3))
        return real_plan(when, slots, *args, **kwargs)

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    _battery(hass, _provider(_hourly(DAY, {20: 0.2})))
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=2, running_entity_id="switch.pump")
    assert _load(entry).running and _load(entry).done_seconds == 600.0
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    assert _load(entry).done_seconds == 600.0 and _load(entry).starts_used == 1
    assert _load(entry).running_since == dt_util.as_utc(now - datetime.timedelta(minutes=10))  # the same block, the same lock


async def test_a_plan_made_while_the_hold_ended_is_not_used(hass: HomeAssistant, freezer, monkeypatch) -> None:
    clock = {"now": dt_util.as_utc(_at(DAY, 9, 30))}
    for module in (flexible_load, flexible_planning, flexible_storage):
        monkeypatch.setattr(module, "_utcnow", lambda: clock["now"])
    real_plan = flexible_planning.plan_flexible
    racing = {"on": False}
    ticked = threading.Event()

    def tick_then_signal(load) -> None:
        load._tick(False)
        ticked.set()

    def plan(when, slots, *args, **kwargs):
        result = real_plan(when, slots, *args, **kwargs)  # made for the block that is still held
        if slots and racing["on"]:
            racing["on"] = False
            clock["now"] = dt_util.as_utc(_at(DAY, 10, 31))  # meanwhile the hold ends by its timer: the block has stopped
            # the tick runs on the loop and this plan is handed back only after it ran: the order is forced by the event, not by
            # thread timing (this executor thread waits, the loop is free)
            hass.loop.call_soon_threadsafe(tick_then_signal, _load(entry))
            assert ticked.wait(10)
        return result

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    prices = _hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)
    battery = _battery(hass, _provider(prices))
    entry = await _start(hass, freezer, _at(DAY, 9, 30), hours=2, contiguous=True)
    for minute in (0, 20):
        clock["now"] = dt_util.as_utc(_at(DAY, 10, minute))
        await _move(hass, freezer, _at(DAY, 10, minute))
    await _battery_gone(hass, battery)  # held until 10:30 (no lock: off)
    clock["now"] = dt_util.as_utc(_at(DAY, 10, 29))
    racing["on"] = True
    await _battery_loaded(hass, battery, _provider(prices))
    # that plan still continued the block; shown, it would have started it again (a second start of 'in one go')
    load = _load(entry)
    assert not load.running and load.starts_used == 1
    assert _run_now(hass).state == "off" and _run_now(hass).attributes["reason"] == "no_starts_left"


async def test_a_restored_block_whose_start_was_not_known_to_be_counted_is_counted(hass: HomeAssistant, freezer, hass_storage) -> None:
    # stored without block_counted (or with a value that is no bool): its start is counted again, never one too few
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
    )
    _battery(hass, _provider(_hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)))
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=2, min_run_minutes=60)
    assert _load(entry).running and _load(entry).starts_used == 2


async def test_a_failed_calculation_keeps_the_running_block(hass: HomeAssistant, freezer, monkeypatch) -> None:
    real_plan = flexible_planning.plan_flexible
    failing = {"on": False}

    def plan(now, slots, *args, **kwargs):
        if failing["on"] and slots:
            raise RuntimeError("boom")
        return real_plan(now, slots, *args, **kwargs)

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    _battery(hass, _provider(_hourly(DAY, {10: 0.1, 11: 0.1}, default=3.0)))
    entry = await _start(hass, freezer, _at(DAY, 9, 30), hours=2, contiguous=True, min_run_minutes=60)
    await _move(hass, freezer, _at(DAY, 10))
    failing["on"] = True
    await _move(hass, freezer, _at(DAY, 10, 20))
    _load(entry).request()
    await hass.async_block_till_done()
    state = _run_now(hass)
    assert state.attributes["reason"] == "error"
    assert state.state == "on" and state.attributes["starts_used"] == 1 and _load(entry).running
    assert state.attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T11:00+01:00"]]


async def test_invalid_settings_give_no_plan_and_change_nothing(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
        block_counted=True,
    )
    _battery(hass, _provider(_hourly(DAY, {10: 0.1})))
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=0)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] is None and state.attributes["reason"] == "invalid_settings"
    assert state.attributes["done_hours"] is None and hass.states.get("sensor.pool_remaining").state == "unknown"
    assert not _load(entry).running and _load(entry).starts_used == 0
    # nothing is written while the settings are invalid: the stored counters of the window stay as they were (the store is read
    # again when the settings are fixed)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    stored = _stored(hass_storage, entry)
    assert stored["done_seconds"] == 600.0 and stored["starts_used"] == 1
    assert stored["window_start"] == _utc_iso(_at(DAY, 0))


async def test_the_plan_is_made_in_the_executor(hass: HomeAssistant, freezer, monkeypatch) -> None:
    loop_thread = threading.get_ident()
    threads: list[int] = []
    real_plan = flexible_planning.plan_flexible

    def plan(*args, **kwargs):
        threads.append(threading.get_ident())
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 0, 30))
    assert threads and loop_thread not in threads
