"""Main fuse protection of grid charging: the sensor with the limit, and the time grid charging is held at 0."""
from __future__ import annotations

import datetime
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.battmind.const import SIGNAL_SITE_UPDATE
from custom_components.battmind.coordinator.grid_limit import GRID_LIMIT_KEY, POWER_HOLD_SECONDS
from custom_components.battmind.utils import grid_limit
from custom_components.battmind.utils.cjp import CJP_DOMAIN
from custom_components.battmind.utils.grid_limit import LimitState

from .conftest import BATTERY_FLOW, async_unload_and_join
from .grid_limit_helpers import SENSOR, _cjp_site, _load, _phases, _site


# --------------------------------------------------------------------------- #
# The sensor
# --------------------------------------------------------------------------- #


async def test_without_a_site_that_protects_the_sensor_shows_the_charge_power(hass: HomeAssistant, loaded_entry) -> None:
    state = hass.states.get(SENSOR)
    assert state.state == "5000" and state.attributes["reason"] == "off"
    assert state.attributes["unit_of_measurement"] == "W"
    # a site that does not protect, or one the user disabled: the same
    site = _site(hass, fuse_protection=False)
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).attributes["reason"] == "off"
    hass.config_entries.async_update_entry(site, options={**site.options, "fuse_protection": True})
    _phases(hass, "site", (4.0, 4.0, 4.0))
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).attributes["reason"] == "full"
    await hass.config_entries.async_set_disabled_by(site.entry_id, config_entries.ConfigEntryDisabler.USER)
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).attributes["reason"] == "off"


async def test_the_sensor_follows_the_phase_sensors_and_gives_nothing_without_them(hass: HomeAssistant, monkeypatch) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    entry = await _load(hass)
    try:
        state = hass.states.get(SENSOR)
        assert state.state == "8280" and state.attributes["reason"] == "limited" and state.attributes["source"] == "site"
        assert state.attributes["batteries"] == 1
        _phases(hass, "site", (10.0, 20.0, 8.0))
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == str(4 * 690)
        # a phase sensor gone quiet: no grid charging
        monkeypatch.setattr(grid_limit.models, "STALE_SECONDS", -1)
        entry.runtime_data.grid_limiter.evaluate()
        await hass.async_block_till_done()
        state = hass.states.get(SENSOR)
        assert state.state == "0" and state.attributes["reason"] == "no_measurement"
    finally:
        await async_unload_and_join(hass, entry)


async def test_the_sites_fuse_and_cable_juice_planners_share_are_used(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 10.0, 10.0))
    _phases(hass, "cjp", (0.0, 0.0, 0.0))
    _cjp_site(hass)  # its own fuse is not BattMind's: the site's counts
    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(home_battery_share=lambda priority: [2.0, 2.0, 2.0])}
    entry = await _load(hass, site={"fuse_l1": 16, "fuse_l2": 16, "fuse_l3": 16, "margin": 0})
    try:
        # what the cars drew before the start is not known: nothing until a reading taken SETTLE_SECONDS after it
        assert hass.states.get(SENSOR).state == "0"
        entry.runtime_data.grid_limiter.clock = lambda: time.monotonic() + grid_limit.SETTLE_SECONDS + 1
        entry.runtime_data.grid_limiter.evaluate()
        await hass.async_block_till_done()
        state = hass.states.get(SENSOR)
        # 16 - 0 - 10 + 2 = 8 A per phase
        assert state.state == str(8 * 690) and state.attributes["source"] == "site"
        assert state.attributes["cars_share"] == [2.0, 2.0, 2.0]
    finally:
        await async_unload_and_join(hass, entry)
        hass.data.pop(CJP_DOMAIN, None)


async def test_two_batteries_share_the_room_and_a_removed_one_frees_it(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 10.0, 10.0))  # 14 A free per phase
    hass.states.async_set("sensor.second_flow", "0", {"unit_of_measurement": "W", "device_class": "power"})
    first = await _load(hass)
    second = await _load(hass, prefix="second", powerwall_watt_flow_entity_id="sensor.second_flow", powerwall_charging_power_limit=5000.0)
    try:
        for entry in (first, second):
            entry.runtime_data.data["powerwall_action"] = "grid_charging"
            entry.runtime_data.grid_limiter.state = LimitState()
        first.runtime_data.grid_limiter.evaluate()
        await hass.async_block_till_done()
        big = float(hass.states.get(SENSOR).state)
        small = float(hass.states.get(f"sensor.second_{GRID_LIMIT_KEY}").state)
        # 14 A split 11 kW : 5 kW, rounded down to 10 W
        assert big + small <= 14 * 690 and big + small >= 14 * 690 - 20
        assert big == pytest.approx(14 * 690 * 11 / 16, abs=10) and hass.states.get(SENSOR).attributes["batteries"] == 2
    finally:
        await async_unload_and_join(hass, second)
    # alone again: the first one is not grid charging yet in the pool's view, so it gets all the room at its next start
    first.runtime_data.grid_limiter.state = LimitState()
    first.runtime_data.grid_limiter.evaluate()
    await hass.async_block_till_done()
    try:
        assert hass.states.get(SENSOR).state == str(14 * 690) and hass.states.get(SENSOR).attributes["batteries"] == 1
    finally:
        await async_unload_and_join(hass, first)


async def test_a_moment_without_a_power_number_does_not_stop_the_other_battery(hass: HomeAssistant) -> None:
    # both charge at their parts of 20 A and take them: the meter shows 4 A of house and 20 A of batteries
    _phases(hass, "site", (24.0, 24.0, 24.0))
    watt = {"unit_of_measurement": "W", "device_class": "power"}
    first = await _load(hass)
    second = await _load(hass, prefix="second", powerwall_watt_flow_entity_id="sensor.second_flow", powerwall_charging_power_limit=5000.0)
    small_sensor = f"sensor.second_{GRID_LIMIT_KEY}"
    # after the loads (they set the source states): positive is discharging
    hass.states.async_set(BATTERY_FLOW, str(-13.75 * 690), watt)
    hass.states.async_set("sensor.second_flow", str(-6.25 * 690), watt)
    await hass.async_block_till_done()
    try:
        for entry, amps in ((first, 13.75), (second, 6.25)):
            entry.runtime_data.data["powerwall_action"] = "grid_charging"
            entry.runtime_data.grid_limiter.state = LimitState(amps=amps, changed_at=0.0, charging=True)
        first.runtime_data.grid_limiter.clock = lambda: 1000.0
        first.runtime_data.grid_limiter.evaluate()
        await hass.async_block_till_done()
        small = hass.states.get(small_sensor).state
        big_amps = first.runtime_data.grid_limiter.state.amps
        assert big_amps == pytest.approx(13.75) and small == str(int(6.25 * 690 // 10 * 10))
        # the first one's power sensor is unavailable for a moment: its last number counts, nothing changes
        hass.states.async_set(BATTERY_FLOW, "unavailable", watt)
        await hass.async_block_till_done()
        assert hass.states.get(small_sensor).state == small
        assert first.runtime_data.grid_limiter.state.amps == pytest.approx(big_amps)
        # the held number is marked (for the others only), only with other batteries and only while it charges with a limit
        limiter = first.runtime_data.grid_limiter
        args = ((25.0, 25.0, 25.0), 1.0, 230.0, tuple(f"sensor.site_l{i}" for i in (1, 2, 3)), limiter._last_power[1])
        held = limiter.battery(*args, shared=True)
        assert held.power_held and held.battery_w == pytest.approx(13.75 * 690)
        assert limiter.battery(*args).battery_w is None
        charging_state = limiter.state
        limiter.state = replace(charging_state, charging=False)
        assert limiter.battery(*args, shared=True).battery_w is None
        limiter.state = replace(charging_state, amps=0.0)  # it waits at 0: it may discharge
        assert limiter.battery(*args, shared=True).battery_w is None
        limiter.state = charging_state
        # a slowly polled sensor: its number was taken 50 s before it went away, the hold runs from when it was last seen
        number, seen, _taken = limiter._last_power
        limiter._last_power = (number, seen, seen - 50)
        later = limiter.battery(*args[:-1], seen + 20, shared=True)
        assert later.power_held and later.battery_w == pytest.approx(number)
        assert later.power_age == pytest.approx(70)
        # longer than POWER_HOLD_SECONDS: unknown, all it was given and its discharge count, the second is cut
        limiter._last_power = (number, seen - POWER_HOLD_SECONDS - 1, seen - POWER_HOLD_SECONDS - 1)
        limiter.evaluate()
        await hass.async_block_till_done()
        assert hass.states.get(small_sensor).state == "0"
    finally:
        await async_unload_and_join(hass, second)
        await async_unload_and_join(hass, first)


async def test_the_limit_follows_the_action_and_stops_with_the_entry(hass: HomeAssistant) -> None:
    _phases(hass, "site", (20.0, 20.0, 20.0))
    entry = await _load(hass)
    coordinator = entry.runtime_data
    limiter = coordinator.grid_limiter
    clock = [1000.0]
    limiter.clock = lambda: clock[0]
    limiter.evaluate()
    assert limiter.state.charging is False
    coordinator.data["powerwall_action"] = "grid_charging"
    async_dispatcher_send(hass, coordinator.signal, "powerwall_action")
    await hass.async_block_till_done()
    assert limiter.state.charging is True
    # the battery draws its 4 A: the meter shows 24 A, nothing changes
    hass.states.async_set(BATTERY_FLOW, str(-4 * 690), {"unit_of_measurement": "W", "device_class": "power"})  # positive is discharging
    _phases(hass, "site", (24.0, 24.0, 24.0))
    clock[0] += 5
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == str(4 * 690)
    # the oven on L1: down at once
    _phases(hass, "site", (27.0, 24.0, 24.0))
    clock[0] += 5
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == str(1 * 690)
    await async_unload_and_join(hass, entry)
    assert limiter._unsubs == [] and limiter._track_unsub is None


async def test_the_time_grid_charging_is_held_at_0_goes_to_the_plan_check(hass: HomeAssistant, monkeypatch) -> None:
    _phases(hass, "site", (25.0, 25.0, 25.0))  # no room: 25 A fuse - 1 A margin
    entry = await _load(hass)
    coordinator = entry.runtime_data
    limiter = coordinator.grid_limiter
    day = datetime.date(2026, 12, 1)
    now = [datetime.datetime.combine(day, datetime.time(1, 40))]
    clock = [1000.0]
    coordinator._local_now = lambda: now[0]
    limiter.clock = lambda: clock[0]
    try:
        limiter.evaluate()  # not grid charging: a limit of 0 holds nothing
        assert limiter.held_seconds(now[0]) == {}
        coordinator.data["powerwall_action"] = "grid_charging"
        limiter.evaluate()
        assert hass.states.get(SENSOR).state == "0"
        # held from 01:40: split at the hour, and a hold that lasts is counted to the end of the hour that ends next
        now[0] = datetime.datetime.combine(day, datetime.time(2, 10))
        clock[0] += 1800
        limiter.evaluate()
        assert limiter.held_seconds(now[0]) == {"2026-12-01T01": 1200.0, "2026-12-01T02": 3600.0}
        snapshot = await coordinator._async_snapshot()
        assert snapshot.fuse_held == {"2026-12-01T01": 1200.0, "2026-12-01T02": 3600.0}
        # room again at 02:20: the hold ends there
        _phases(hass, "site", (10.0, 10.0, 10.0))
        now[0] = datetime.datetime.combine(day, datetime.time(2, 20))
        clock[0] += 600
        limiter.evaluate()
        assert hass.states.get(SENSOR).state != "0"
        assert limiter.held_seconds(now[0]) == {"2026-12-01T01": 1200.0, "2026-12-01T02": 1200.0}
        # old hours are dropped
        now[0] = datetime.datetime.combine(day, datetime.time(6, 0))
        limiter.evaluate()
        assert limiter.held_seconds(now[0]) == {}
        # a 0 for a missing measurement is a fault, not a fuse without room: the plan check still judges that hour
        monkeypatch.setattr(grid_limit.models, "STALE_SECONDS", -1)
        limiter.evaluate()
        assert hass.states.get(SENSOR).attributes["reason"] == "no_measurement"
        now[0] = datetime.datetime.combine(day, datetime.time(6, 30))
        limiter.evaluate()
        assert limiter.held_seconds(now[0]) == {}
    finally:
        await async_unload_and_join(hass, entry)


async def test_without_a_least_charging_power_a_fuse_without_room_is_held_too(hass: HomeAssistant) -> None:
    _phases(hass, "site", (25.0, 25.0, 25.0))
    entry = await _load(hass, grid_min_power=0.0)
    coordinator = entry.runtime_data
    limiter = coordinator.grid_limiter
    day = datetime.date(2026, 12, 1)
    now = [datetime.datetime.combine(day, datetime.time(1, 0))]
    coordinator._local_now = lambda: now[0]
    try:
        coordinator.data["powerwall_action"] = "grid_charging"
        limiter.evaluate()
        state = hass.states.get(SENSOR)
        assert state.state == "0" and state.attributes["reason"] == "limited"  # 0 is not below a minimum of 0
        now[0] = datetime.datetime.combine(day, datetime.time(1, 20))
        limiter.evaluate()
        assert limiter.held_seconds(now[0])["2026-12-01T01"] == 3600.0
    finally:
        await async_unload_and_join(hass, entry)


async def test_an_error_gives_no_room_and_outside_grid_charging_small_rises_are_not_written(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 10.0, 10.0))
    entry = await _load(hass)
    coordinator = entry.runtime_data
    limiter = coordinator.grid_limiter
    try:
        assert hass.states.get(SENSOR).state == str(14 * 690)
        # the house uses a little more: a fall is always written
        _phases(hass, "site", (10.2, 10.0, 10.0))
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == "9520"
        # and a little less again: a small rise is not (nothing follows the limit outside grid charging)
        _phases(hass, "site", (10.0, 10.0, 10.0))
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == "9520"
        _phases(hass, "site", (9.0, 9.0, 9.0))
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == str(15 * 690)
        # a calculation that fails: 0 W, never the last value

        def broken():
            raise RuntimeError("boom")

        limiter.settings = broken
        limiter.evaluate()
        await hass.async_block_till_done()
        state = hass.states.get(SENSOR)
        assert state.state == "0" and state.attributes["reason"] == "error"
    finally:
        await async_unload_and_join(hass, entry)
