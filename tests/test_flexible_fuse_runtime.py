"""A flexible load that waits for room under the main fuse, at runtime (coordinator/flexible_fuse.py with coordinator/flexible.py):
its binary sensor follows the plan and the phase sensors, a pause is no stop and no new start, the batteries and Cable Juice
Planner's cars give way first, and without the option or without a protected main fuse everything is as before."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN, SIGNAL_SITE_UPDATE, SITE_DEFAULTS
from custom_components.battmind.coordinator.grid_limit import GRID_LIMIT_KEY, LOADS_KEY, POOL_KEY, GridChargeLimiter
from custom_components.battmind.diagnostics import async_get_config_entry_diagnostics
from custom_components.battmind.utils.cjp import cjp_cars_unknown

from .test_flexible_runtime import (  # noqa: F401 (copenhagen: the runtime tests' own time zone and set-up)
    DAY, _at, _battery, _battery_gone, _battery_loaded, _hourly, _load, _move, _provider, _run_now, _start, _stored, copenhagen,
)

FUSE = {"fuse_limit": True, "fuse_phases": "l1", "power_kw": 2.3}  # 10 A on L1, 12 A to start
PRICES = {10: 0.1, 11: 0.1}
SECOND = datetime.timedelta(seconds=1)


def _phases(hass: HomeAssistant, l1: float | str, l2: float | str = 5.0, l3: float | str = 5.0) -> None:
    for i, value in enumerate((l1, l2, l3), start=1):
        hass.states.async_set(f"sensor.site_l{i}", str(value), {"unit_of_measurement": "A"})


def _site(hass: HomeAssistant, **options) -> MockConfigEntry:
    sensors = {f"phase_l{i}_entity_id": f"sensor.site_l{i}" for i in (1, 2, 3)}
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options={**SITE_DEFAULTS, **sensors, **options})
    entry.add_to_hass(hass)
    return entry


async def _pass(hass: HomeAssistant, freezer, start: datetime.datetime, seconds: int, l1: float | str, step: int = 10) -> datetime.datetime:
    """The clock goes on for so many seconds with the phase sensors reporting at every step; returns the time then."""
    for offset in range(step, seconds + 1, step):
        freezer.move_to(start + offset * SECOND)
        _phases(hass, l1)
        await _move(hass, freezer, start + offset * SECOND)
    return start + seconds * SECOND


def _fuse(hass: HomeAssistant, prefix: str = "pool") -> tuple[str, str, str | None]:
    state = _run_now(hass, prefix)
    return state.state, state.attributes["fuse_status"], state.attributes["fuse_reason"]


async def _due(hass: HomeAssistant, freezer, l1: float | str = 5.0, prices: dict | None = None, **options) -> MockConfigEntry:
    """A load of 2 hours, due from 10:00, with the phase sensors as given at 10:00."""
    _battery(hass, _provider(_hourly(DAY, prices or PRICES, default=3.0)))
    freezer.move_to(_at(DAY, 9, 59))
    _phases(hass, l1)
    entry = await _start(hass, freezer, _at(DAY, 9, 59), **{"hours": 2, **FUSE, **options})
    freezer.move_to(_at(DAY, 10))
    _phases(hass, l1)
    await _move(hass, freezer, _at(DAY, 10))
    return entry


# --------------------------------------------------------------------------- #
# Not active: as before
# --------------------------------------------------------------------------- #


async def test_without_the_option_nothing_of_it_exists(hass: HomeAssistant, freezer, hass_storage) -> None:
    _site(hass)
    entry = await _due(hass, freezer, l1=60.0, fuse_limit=False)  # far above the fuse
    state = _run_now(hass)
    assert state.state == "on" and not [key for key in state.attributes if key.startswith("fuse")]
    assert _load(entry).fuse is None and LOADS_KEY not in hass.data.get(DOMAIN, {})
    assert "fuse" not in _stored(hass_storage, entry)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert "fuse" not in diagnostics["runtime"]


@pytest.mark.parametrize("site", [None, {"fuse_protection": False}])
async def test_without_a_protected_main_fuse_the_load_follows_its_plan_and_says_so(hass: HomeAssistant, freezer, site) -> None:
    if site is not None:
        _site(hass, **site)
    await _due(hass, freezer, l1=60.0)
    assert _fuse(hass) == ("on", "inactive", "no_main_fuse" if site is None else "protection_off")


@pytest.mark.parametrize("options", [{"power_kw": None}, {"fuse_phases": ""}, {"fuse_phases": "l4"}, {"fuse_phases": None}])
async def test_an_option_that_lacks_the_power_or_the_phases_is_not_active(hass: HomeAssistant, freezer, options) -> None:
    _site(hass)
    await _due(hass, freezer, l1=60.0, **options)
    assert _fuse(hass) == ("on", "inactive", "not_set_up")


# --------------------------------------------------------------------------- #
# The start
# --------------------------------------------------------------------------- #


async def test_a_due_load_with_room_runs_as_planned(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    assert _fuse(hass) == ("on", "running", None)
    assert _run_now(hass).attributes["starts_used"] == 1 and _run_now(hass).attributes["fuse_needed"] == 12.0


async def test_a_due_load_without_room_waits_and_its_waiting_is_no_run_time(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=20.0)
    state = _run_now(hass)
    assert _fuse(hass) == ("off", "waiting", "no_room")
    # the plan is as before
    assert state.attributes["runs"] == [["2026-12-17T10:00+01:00", "2026-12-17T12:00+01:00"]] and state.attributes["status"] == "planned"
    assert state.attributes["next_change"] is None and state.attributes["starts_used"] == 0
    now = await _pass(hass, freezer, _at(DAY, 10), 1200, 20.0, step=60)
    assert _run_now(hass).attributes["done_hours"] == 0.0 and _run_now(hass).attributes["fuse_held_hours"] == pytest.approx(0.33, abs=0.02)
    now = await _pass(hass, freezer, now, 60, 5.0)
    assert _run_now(hass).state == "off"  # the room has to last a minute
    now = await _pass(hass, freezer, now, 10, 5.0)
    assert _fuse(hass) == ("on", "running", None)
    assert _run_now(hass).attributes["starts_used"] == 1


async def test_a_wait_of_a_minute_does_not_move_the_run_to_dearer_hours(hass: HomeAssistant, freezer) -> None:
    """Two cheap hours, all the others far dearer: started late, the run goes on without a break until it has its 2 hours."""
    _site(hass)
    await _due(hass, freezer, l1=20.0)
    now = await _pass(hass, freezer, _at(DAY, 10), 180, 5.0)
    assert _fuse(hass) == ("on", "running", None)
    runs = _run_now(hass).attributes["runs"]
    assert len(runs) == 1 and runs[0][0] == "2026-12-17T10:01+01:00" and runs[0][1] == "2026-12-17T12:01+01:00"
    now = await _pass(hass, freezer, now, 7080, 15.0, step=60)  # planned again every 5 minutes: never off
    assert _run_now(hass).state == "on"
    await _pass(hass, freezer, now, 60, 15.0, step=60)
    assert _run_now(hass).attributes["status"] == "done" and _run_now(hass).attributes["starts_used"] == 1


async def test_only_the_phases_of_the_load_count(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=24.0, fuse_phases="l2")
    assert _fuse(hass) == ("on", "running", None)
    assert _run_now(hass).attributes["fuse_needed"] == 12.0


async def test_a_three_phase_load_needs_room_on_every_phase(hass: HomeAssistant, freezer) -> None:
    _site(hass, fuse_l3=16.0)
    await _due(hass, freezer, l1=5.0, fuse_phases="three", power_kw=6.9)
    assert _fuse(hass) == ("off", "waiting", "no_room")  # L3: 16 - 1 - 5 = 10 A


async def test_a_load_bigger_than_the_fuse_says_so(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=0.0, power_kw=5.5)  # 23.9 A, 26.9 A to start
    assert _fuse(hass) == ("off", "waiting", "too_big")


async def test_no_reading_no_start_until_the_sensor_is_back(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1="unavailable")
    assert _fuse(hass) == ("off", "waiting", "no_measurement")
    now = await _pass(hass, freezer, _at(DAY, 10), 70, 5.0)
    assert _fuse(hass) == ("on", "running", None) and now


async def test_two_loads_with_room_for_one(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    _battery(hass, _provider(_hourly(DAY, PRICES, default=3.0)))
    freezer.move_to(_at(DAY, 9, 59))
    _phases(hass, 5.0)
    first = await _start(hass, freezer, _at(DAY, 9, 59), hours=2, prefix="pool", **FUSE)
    await _start(hass, freezer, _at(DAY, 9, 59), hours=2, prefix="heater", **FUSE)
    _phases(hass, 5.0)
    await _move(hass, freezer, _at(DAY, 10))
    states = sorted([_run_now(hass, "pool").state, _run_now(hass, "heater").state])
    assert states == ["off", "on"]
    now = await _pass(hass, freezer, _at(DAY, 10), 300, 5.0)  # the meter never shows it: its room is still not free
    assert sorted([_run_now(hass, "pool").state, _run_now(hass, "heater").state]) == ["off", "on"]
    now = await _pass(hass, freezer, now, 300, 15.0)  # and it is not when the meter does
    assert sorted([_run_now(hass, "pool").state, _run_now(hass, "heater").state]) == ["off", "on"]
    # the entry that runs is removed: the other one gets its room
    on = "pool" if _run_now(hass, "pool").state == "on" else "heater"
    entry = first if on == "pool" else next(e for e in hass.config_entries.async_entries(DOMAIN) if e.title.endswith("heater"))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _pass(hass, freezer, now, 80, 5.0)
    assert _run_now(hass, "heater" if on == "pool" else "pool").state == "on"


# --------------------------------------------------------------------------- #
# The pause
# --------------------------------------------------------------------------- #


async def test_an_overload_turns_the_load_off_at_the_reading_and_the_run_goes_on_after_the_pause(hass: HomeAssistant, freezer, hass_storage) -> None:
    _site(hass)
    entry = await _due(hass, freezer, l1=5.0, contiguous=True, max_starts=1, min_run_minutes=30)
    now = await _pass(hass, freezer, _at(DAY, 10), 600, 15.0, step=60)
    freezer.move_to(now + 3 * SECOND)
    _phases(hass, 26.0)  # the oven; no timer runs here: the sensor's own report is enough
    await hass.async_block_till_done()
    assert _fuse(hass) == ("off", "paused", "overload")
    state = _run_now(hass)
    assert state.attributes["starts_used"] == 1 and state.attributes["fuse_retry_at"] == "2026-12-17T10:20:03+01:00"
    assert _stored(hass_storage, entry)["fuse"]["paused"] is True
    now = await _pass(hass, freezer, now + 3 * SECOND, 590, 5.0)
    assert _fuse(hass) == ("off", "paused", "overload")  # the minimum pause, though there is room all the time
    now = await _pass(hass, freezer, now, 80, 5.0)
    state = _run_now(hass)
    # the same run: no new start (it only has one), the pause is no run time, and the rest is planned in one go
    assert _fuse(hass) == ("on", "running", None) and state.attributes["starts_used"] == 1
    assert state.attributes["done_hours"] == pytest.approx(0.17, abs=0.02)
    assert state.attributes["runs"][-1][1] >= "2026-12-17T12:11"
    now = await _pass(hass, freezer, now, 6600, 15.0, step=100)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "done" and state.attributes["done_hours"] == pytest.approx(2.0, abs=0.03)


async def test_a_load_that_may_not_be_paused_stays_on_and_says_why_it_is_a_problem(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=5.0, fuse_pause=False)
    now = await _pass(hass, freezer, _at(DAY, 10), 60, 40.0)
    assert _fuse(hass) == ("on", "running", "overload")
    now = await _pass(hass, freezer, now, 60, "unavailable")
    assert _fuse(hass) == ("on", "running", "no_measurement")


async def test_a_phase_sensor_that_goes_quiet_pauses_the_load(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    await _move(hass, freezer, _at(DAY, 10, 5))
    assert _fuse(hass) == ("on", "running", None)
    await _move(hass, freezer, _at(DAY, 10, 5) + 10 * SECOND)  # 310 s without a report
    assert _fuse(hass) == ("off", "paused", "no_measurement")


async def test_an_island_pauses_the_load_and_an_unavailable_grid_sensor_changes_nothing(hass: HomeAssistant, freezer) -> None:
    grid = "binary_sensor.grid"
    hass.states.async_set(grid, "on")
    _site(hass, grid_available_entity_id=grid)
    await _due(hass, freezer, l1=5.0)
    hass.states.async_set(grid, "unavailable")
    await hass.async_block_till_done()
    assert _run_now(hass).state == "on"
    hass.states.async_set(grid, "off")
    await hass.async_block_till_done()
    assert _fuse(hass) == ("off", "paused", "islanded")
    hass.states.async_set(grid, "unavailable")  # the outage takes the sensor along: still without the grid
    await _pass(hass, freezer, _at(DAY, 10), 700, 0.0, step=50)
    assert _fuse(hass) == ("off", "waiting", "islanded")


async def test_a_running_entity_that_follows_the_binary_sensor_is_no_new_start(hass: HomeAssistant, freezer) -> None:
    """The user's automation switches the pump: off in the pause is not a stop, and turning on late is not a new start."""
    pump = "switch.pump"
    hass.states.async_set(pump, "off")
    _site(hass)
    await _due(hass, freezer, l1=5.0, running_entity_id=pump, max_starts=1, contiguous=True)
    hass.states.async_set(pump, "on")
    await hass.async_block_till_done()
    now = await _pass(hass, freezer, _at(DAY, 10), 600, 15.0, step=60)
    _phases(hass, 26.0)
    await hass.async_block_till_done()
    assert _fuse(hass) == ("off", "paused", "overload")
    hass.states.async_set(pump, "off")
    await hass.async_block_till_done()
    now = await _pass(hass, freezer, now, 670, 5.0)
    assert _run_now(hass).state == "on"
    now = await _pass(hass, freezer, now, 30, 5.0)  # the automation is slow
    hass.states.async_set(pump, "on")
    await hass.async_block_till_done()
    state = _run_now(hass)
    assert state.state == "on" and state.attributes["starts_used"] == 1 and state.attributes["done_hours"] == pytest.approx(0.17, abs=0.01)
    # an OFF while the fuse lets it run is a stop, as before
    hass.states.async_set(pump, "off")
    await hass.async_block_till_done()
    assert _run_now(hass).attributes["reason"] == "no_starts_left"


async def test_a_load_that_cannot_finish_because_of_the_fuse_says_so_and_the_next_window_tells_what_was_missed(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=22.0, window_start="09:00", window_end="12:30")
    assert _run_now(hass).attributes["fuse_late"] is False
    now = await _pass(hass, freezer, _at(DAY, 10), 2400, 22.0, step=60)
    state = _run_now(hass)
    assert state.attributes["fuse_late"] is True and state.attributes["fuse_missed_hours"] is None
    now = await _pass(hass, freezer, now, 6600 + 60, 22.0, step=60)
    state = _run_now(hass)
    assert state.attributes["fuse_missed_hours"] == 2.0 and state.attributes["fuse_held_hours"] == 0.0
    assert state.attributes["fuse_late"] is False


# --------------------------------------------------------------------------- #
# The protection comes and goes, and restarts
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("removed", [False, True])
async def test_the_protection_goes_while_a_load_waits_and_comes_back_while_it_runs(hass: HomeAssistant, freezer, removed) -> None:
    site = _site(hass)
    await _due(hass, freezer, l1=24.0)
    assert _run_now(hass).state == "off"
    if removed:
        await hass.config_entries.async_remove(site.entry_id)
    else:
        hass.config_entries.async_update_entry(site, options={**site.options, "fuse_protection": False})
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert _fuse(hass) == ("on", "inactive", "no_main_fuse" if removed else "protection_off")
    if removed:
        _site(hass)
    else:
        hass.config_entries.async_update_entry(site, options={**site.options, "fuse_protection": True})
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    # no running sensor tells that it is on: it starts like any other load
    assert _fuse(hass) == ("off", "waiting", "no_room")


async def _restart(hass: HomeAssistant, freezer, entry: MockConfigEntry, moment: datetime.datetime, l1: float | str) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.move_to(moment)
    _phases(hass, l1)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_restart_during_a_pause_does_not_end_the_pause(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    entry = await _due(hass, freezer, l1=5.0, max_starts=1, contiguous=True)
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 15.0)
    now = await _pass(hass, freezer, now, 10, 26.0)
    assert _fuse(hass) == ("off", "paused", "overload")
    await _restart(hass, freezer, entry, now + 120 * SECOND, 5.0)
    assert _fuse(hass) == ("off", "paused", "overload")
    assert _run_now(hass).attributes["fuse_retry_at"] == "2026-12-17T10:12:10+01:00"  # from when it began, not from the restart
    now = await _pass(hass, freezer, now + 120 * SECOND, 470, 5.0)
    assert _run_now(hass).state == "off"
    await _pass(hass, freezer, now, 90, 5.0)
    assert _run_now(hass).state == "on" and _run_now(hass).attributes["starts_used"] == 1


async def test_a_restart_during_a_run_needs_room_again_also_for_a_load_that_may_not_be_paused(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    entry = await _due(hass, freezer, l1=5.0, min_run_minutes=60)
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 15.0)
    await _restart(hass, freezer, entry, now + 30 * SECOND, "unavailable")  # the meter is not back yet
    assert _fuse(hass) == ("off", "waiting", "no_measurement")
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fuse_pause": False})
    now = await _pass(hass, freezer, now + 30 * SECOND, 120, 5.0)
    assert _run_now(hass).state == "on"
    await _restart(hass, freezer, entry, now + 30 * SECOND, "unavailable")
    assert _fuse(hass) == ("off", "waiting", "no_measurement")  # nobody knows whether it is still on
    # after a power cut its plug is off and the house takes 23 A: 10 A more would be 33 A, and nothing would stop it
    now = await _pass(hass, freezer, now + 30 * SECOND, 120, 23.0)
    assert _fuse(hass) == ("off", "waiting", "no_room")


async def test_a_load_that_went_off_at_a_battery_reload_starts_only_with_room_also_when_it_may_not_be_paused(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    prices = _hourly(DAY, PRICES, default=3.0)
    battery = _battery(hass, _provider(prices))
    freezer.move_to(_at(DAY, 9, 59))
    _phases(hass, 5.0)
    await _start(hass, freezer, _at(DAY, 9, 59), hours=2, **FUSE, fuse_pause=False)
    _phases(hass, 5.0)
    await _move(hass, freezer, _at(DAY, 10))
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 15.0)
    await _battery_gone(hass, battery)
    assert _run_now(hass).state == "off"  # no plan, no lock: as before
    _phases(hass, 23.0)
    await _battery_loaded(hass, battery, _provider(prices))
    # its automation turned it off with the binary sensor: 23 A is the house alone now, so 10 A more would be 33 A
    assert _fuse(hass) == ("off", "waiting", "no_room")
    now = await _pass(hass, freezer, now, 80, 5.0)
    assert _fuse(hass) == ("on", "running", None) and _run_now(hass).attributes["starts_used"] == 1  # still the same run


@pytest.mark.parametrize(("report", "status"), [
    (None, ("off", "waiting", "no_room")),  # its sensor polls every minute: "on" is from before the off
    (15, ("off", "waiting", "no_room")),  # the automation and the device need a moment
    (25, ("on", "running", None)),  # still on: nothing turned it off
])
async def test_a_running_sensor_that_says_on_from_before_run_now_went_off_is_no_proof(hass: HomeAssistant, freezer, report, status) -> None:
    wash = "switch.wash"
    _site(hass)
    prices = _hourly(DAY, PRICES, default=3.0)
    battery = _battery(hass, _provider(prices))
    freezer.move_to(_at(DAY, 9, 59))
    hass.states.async_set(wash, "off")
    _phases(hass, 5.0)
    await _start(hass, freezer, _at(DAY, 9, 59), hours=2, **FUSE, fuse_pause=False, running_entity_id=wash)
    freezer.move_to(_at(DAY, 10))
    _phases(hass, 5.0)
    await _move(hass, freezer, _at(DAY, 10))
    hass.states.async_set(wash, "on")
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 15.0)
    await _battery_gone(hass, battery)
    assert _run_now(hass).state == "off"
    # its automation turns it off: the 23 A are the house alone
    now = await _pass(hass, freezer, now, 10, 23.0)
    if report == 15:
        freezer.move_to(now + 5 * SECOND)
        hass.states.async_set(wash, "on")
    now = await _pass(hass, freezer, now, 10, 23.0)
    if report == 25:
        freezer.move_to(now + 5 * SECOND)
        hass.states.async_set(wash, "on")
    await _battery_loaded(hass, battery, _provider(prices))
    await _pass(hass, freezer, now, 10, 23.0)
    assert _fuse(hass) == status
    if status[0] == "off":
        hass.states.async_set(wash, "off")  # the sensor tells it at last
        await _pass(hass, freezer, now, 60, 23.0)
        assert _fuse(hass) == ("off", "waiting", "no_room")


@pytest.mark.parametrize("off_before", [True, False])
async def test_a_running_sensor_first_seen_at_start_up_is_no_proof_after_an_off(hass: HomeAssistant, freezer, off_before) -> None:
    """Home Assistant restarts. Run now was off when it stopped (the load waits, its automation turned it off): what the sensor's
    integration shows first may be an old state. It was on when it stopped: nothing turned it off."""
    wash = "switch.wash"
    _site(hass)
    freezer.move_to(_at(DAY, 9, 58))
    hass.states.async_set(wash, "off")
    entry = await _due(hass, freezer, l1=24.0 if off_before else 5.0, fuse_pause=False, running_entity_id=wash, min_run_minutes=60)
    now = await _pass(hass, freezer, _at(DAY, 10), 30, 24.0 if off_before else 5.0)
    if not off_before:
        hass.states.async_set(wash, "on")
        now = await _pass(hass, freezer, now, 60, 15.0)
    assert _run_now(hass).state == ("off" if off_before else "on")
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_remove(wash)
    hass.set_state(CoreState.starting)
    now += 60 * SECOND
    if not off_before:
        freezer.move_to(now)
        hass.states.async_set(wash, "on")
    await _restart_from_unloaded(hass, freezer, entry, now, 23.0)
    if not off_before:
        assert _fuse(hass) == ("on", "running", None)
        return
    now = await _pass(hass, freezer, now, 40, 23.0)
    hass.states.async_set(wash, "on")
    now = await _pass(hass, freezer, now, 60, 23.0)
    assert _fuse(hass) == ("off", "waiting", "no_room")
    hass.states.async_set(wash, "on")  # it reports again: that is the device
    await _pass(hass, freezer, now, 10, 23.0)
    assert _fuse(hass) == ("on", "running", None)


async def test_the_run_of_a_taken_over_load_that_finished_is_over(hass: HomeAssistant, freezer) -> None:
    """A washing machine is done 30 minutes after a restart: its run is not held as a pause, and it is not started again."""
    wash = "switch.wash"
    _site(hass)
    hass.states.async_set(wash, "on")
    entry = await _due(hass, freezer, l1=5.0, fuse_pause=False, running_entity_id=wash, min_run_minutes=60, contiguous=True)
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 15.0)
    await _restart(hass, freezer, entry, now + 30 * SECOND, 15.0)
    assert _fuse(hass) == ("on", "running", None)
    now = await _pass(hass, freezer, now + 30 * SECOND, 1800, 23.0, step=60)
    hass.states.async_set(wash, "off")
    await hass.async_block_till_done()
    now = await _pass(hass, freezer, now, 60, 23.0)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["reason"] == "no_starts_left" and state.attributes["fuse_status"] == "ready"
    await _pass(hass, freezer, now, 300, 5.0, step=60)
    assert _run_now(hass).state == "off"


async def test_the_last_load_takes_the_pool_with_it(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    entry = await _due(hass, freezer, l1=5.0)
    assert LOADS_KEY in hass.data[DOMAIN]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert LOADS_KEY not in hass.data[DOMAIN]


async def test_an_error_pauses_what_may_be_paused_and_is_told(hass: HomeAssistant, freezer, monkeypatch, caplog) -> None:
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    monkeypatch.setattr("custom_components.battmind.coordinator.flexible_fuse.read_phases", lambda *_args: 1 / 0)
    _phases(hass, 6.0)
    await hass.async_block_till_done()
    assert _fuse(hass) == ("off", "paused", "error")
    assert caplog.text.count("could not be checked against the main fuse") == 1
    caplog.clear()  # the traceback is the point here


async def test_the_diagnostics_have_the_status_and_not_the_power(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    entry = await _due(hass, freezer, l1=20.0)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    fuse = diagnostics["runtime"]["fuse"]
    assert fuse["status"] == "waiting" and fuse["reason"] == "no_room" and fuse["phases"] == (0,) and fuse["late"] is False
    assert diagnostics["options"]["power_kw"] == "<set>" and "needed" not in fuse


# --------------------------------------------------------------------------- #
# Beside a battery and Cable Juice Planner
# --------------------------------------------------------------------------- #


def _limiter(hass: HomeAssistant, power_w: float) -> GridChargeLimiter:
    """A battery's real limiter (a 5 kW battery on L1) that charges from the grid."""
    hass.states.async_set("sensor.battery", str(power_w), {"unit_of_measurement": "W"})
    coordinator = SimpleNamespace(
        config={
            "home": {"entity_ids": {"powerwall_watt_flow_entity_id": "sensor.battery"}, "invert_powerwall_watt_flow_entity_id": True},
            "solar": {"powerwall_charging_power_limit": 5000.0, "powerwall_discharging_power": 3000.0},
            "grid": {"battery_phases": "l1", "min_power": 500.0},
        },
        data={"powerwall_action": "grid_charging"}, attributes={}, signal="battery_signal", prefix="bm",
        _local_now=lambda: datetime.datetime(2026, 12, 17, 10),
    )
    return GridChargeLimiter(hass, coordinator)  # type: ignore[arg-type]


async def test_a_battery_and_a_load_never_get_the_same_room(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    assert _run_now(hass).state == "on"
    limiter = _limiter(hass, 0.0)
    stop = limiter.start()
    try:
        # the battery starts while the load is not on the meter yet: 25 - 1 - 5 - 12 = 7 A
        assert limiter.coordinator.data[GRID_LIMIT_KEY] == 7 * 230
        assert hass.data[DOMAIN][LOADS_KEY].reserved == [12.0, 0.0, 0.0]
    finally:
        stop()


async def test_a_load_waits_for_what_a_battery_was_given_and_does_not_draw_yet(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    limiter = _limiter(hass, 0.0)
    freezer.move_to(_at(DAY, 9, 58))
    _phases(hass, 5.0)
    stop = limiter.start()
    try:
        assert limiter.coordinator.data[GRID_LIMIT_KEY] == 19 * 230  # all the room
        await _due(hass, freezer, l1=5.0)  # the meter still shows 5 A
        assert _fuse(hass) == ("off", "waiting", "no_room")
    finally:
        stop()


async def test_the_battery_gives_way_before_the_load(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    now = await _pass(hass, freezer, _at(DAY, 10), 60, 15.0)
    limiter = _limiter(hass, 0.0)
    stop = limiter.start()
    try:
        assert limiter.coordinator.data[GRID_LIMIT_KEY] == 9 * 230
        hass.states.async_set("sensor.battery", str(9 * 230.0), {"unit_of_measurement": "W"})
        now = await _pass(hass, freezer, now, 10, 24.0)
        _phases(hass, 29.0)  # 5 A more in the house
        await hass.async_block_till_done()
        assert limiter.coordinator.data[GRID_LIMIT_KEY] == 4 * 230 and _run_now(hass).state == "on"
        hass.states.async_set("sensor.battery", str(4 * 230.0), {"unit_of_measurement": "W"})
        now = await _pass(hass, freezer, now, 70, 24.0)  # that overload is over: long enough within the limit
        assert _run_now(hass).state == "on"
        # a battery that does not follow: the load is paused, at the latest 20 s after the overload began and one timer
        now = await _pass(hass, freezer, now, 10, 27.0)
        assert _run_now(hass).state == "on"
        hass.states.async_set("sensor.battery", str(4 * 230.0), {"unit_of_measurement": "W"})
        now = await _pass(hass, freezer, now, 20, 27.0)
        assert _fuse(hass) == ("off", "paused", "overload")
    finally:
        stop()


class _Cjp:
    """Cable Juice Planner's running site as BattMind may call it."""

    def __init__(self, ahead=(0.0, 0.0, 0.0), behind=(0.0, 0.0, 0.0), house=(5.0, 5.0, 5.0)) -> None:
        self.ahead, self.behind, self.house, self.asked = list(ahead), list(behind), list(house), set()

    def home_battery_share(self, priority):
        self.asked.add(priority)
        return self.ahead if priority == "cars_first" else self.behind

    def house_current(self):
        return self.house


async def test_a_load_leaves_the_cars_what_they_are_about_to_draw(hass: HomeAssistant, freezer) -> None:
    hass.data["cable_juice_planner"] = {"site": _Cjp(ahead=(-10.0, 0.0, 0.0))}
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    assert _fuse(hass) == ("off", "waiting", "kept_for_car")
    assert hass.data["cable_juice_planner"]["site"].asked <= {"cars_first", "battery_first"}  # only what the contract has


@pytest.mark.parametrize("site", [SimpleNamespace(), None])
async def test_an_older_cable_juice_planner_leaves_the_measurement(hass: HomeAssistant, freezer, site) -> None:
    hass.data["cable_juice_planner"] = {"site": site}
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    now = _at(DAY, 10)
    if site is not None:  # its cars may ask for current a moment after the hour: the room has to last a minute
        assert _fuse(hass) == ("off", "waiting", "no_room")
        now = await _pass(hass, freezer, now, 60, 5.0)
    assert _fuse(hass) == ("on", "running", None)
    await _pass(hass, freezer, now, 10, 25.0)  # the cars are not known: nothing is waited for
    assert _fuse(hass) == ("off", "paused", "overload")


def _broken() -> None:
    raise RuntimeError("boom")


@pytest.mark.parametrize("gone", [
    {"home_battery_share": lambda _priority: None, "house_current": lambda: None},  # one of its phases has no number
    {"home_battery_share": lambda _priority: None},
    {"house_current": lambda: None},
    {"house_current": lambda: [5.0, float("nan"), 5.0]},
    {"home_battery_share": lambda: None},  # (a version that takes no priority)
    {"house_current": _broken},
])
async def test_cars_that_cable_juice_planner_cannot_tell_are_not_no_cars(hass: HomeAssistant, freezer, gone) -> None:
    cjp = _Cjp()
    site = SimpleNamespace(**{"home_battery_share": cjp.home_battery_share, "house_current": cjp.house_current, **gone})
    hass.data["cable_juice_planner"] = {"site": site}
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 5.0)
    assert _fuse(hass) == ("off", "waiting", "no_measurement")
    known = {"home_battery_share": cjp.home_battery_share, "house_current": cjp.house_current}
    vars(site).update(known)
    now = await _pass(hass, freezer, now, 70, 5.0)
    assert _fuse(hass) == ("on", "running", None)
    vars(site).update(gone)  # one that runs is measured: it goes on
    now = await _pass(hass, freezer, now, 60, 15.0)
    assert _fuse(hass) == ("on", "running", None)
    if "house_current" in gone:  # and gives way at once: what the cars would give up is not known
        await _pass(hass, freezer, now, 10, 25.0)
        assert _fuse(hass) == ("off", "paused", "overload")


@pytest.mark.parametrize(("state", "running", "disabled", "unknown"), [
    (ConfigEntryState.NOT_LOADED, False, False, True),  # Home Assistant starts: its turn has not come
    (ConfigEntryState.SETUP_IN_PROGRESS, False, False, True),
    (ConfigEntryState.SETUP_IN_PROGRESS, True, False, True),  # a reload
    (ConfigEntryState.UNLOAD_IN_PROGRESS, True, False, True),
    (ConfigEntryState.NOT_LOADED, True, False, False),  # never came
    (ConfigEntryState.SETUP_ERROR, False, False, False),
    (ConfigEntryState.SETUP_RETRY, False, False, False),
    (ConfigEntryState.NOT_LOADED, False, True, False),
])
async def test_cable_juice_planners_cars_are_unknown_until_its_grid_connection_is_loaded(
    hass: HomeAssistant, freezer, state, running, disabled, unknown
) -> None:
    MockConfigEntry(domain="cable_juice_planner", data={}, state=ConfigEntryState.NOT_LOADED).add_to_hass(hass)  # a car is no grid connection
    if not running:
        hass.set_state(CoreState.starting)
    assert cjp_cars_unknown(hass) is False
    grid = MockConfigEntry(
        domain="cable_juice_planner", data={"site": True}, state=state, disabled_by=ConfigEntryDisabler.USER if disabled else None,
    )
    grid.add_to_hass(hass)
    assert cjp_cars_unknown(hass) is unknown
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    assert _fuse(hass) == (("off", "waiting", "no_measurement") if unknown else ("on", "running", None))
    if unknown:
        grid.mock_state(hass, ConfigEntryState.LOADED)
        hass.data["cable_juice_planner"] = {"site": _Cjp()}
        await _pass(hass, freezer, _at(DAY, 10), 70, 5.0)
        assert _fuse(hass) == ("on", "running", None)


async def test_the_cars_get_forty_seconds_to_give_way(hass: HomeAssistant, freezer) -> None:
    cjp = _Cjp()
    hass.data["cable_juice_planner"] = {"site": cjp}
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    now = await _pass(hass, freezer, _at(DAY, 10), 60, 5.0)
    cjp.house = [19.0, 5.0, 5.0]  # of 27 A the car draws 8 A
    now = await _pass(hass, freezer, now, 40, 27.0)  # over since 10:01:10
    assert _run_now(hass).state == "on"
    await _pass(hass, freezer, now, 10, 27.0)
    assert _fuse(hass) == ("off", "paused", "overload")


async def test_the_pool_of_the_batteries_works_without_a_load_and_after_the_last_one(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    freezer.move_to(_at(DAY, 9, 58))
    _phases(hass, 5.0)
    limiter = _limiter(hass, 0.0)
    stop = limiter.start()
    try:
        entry = await _due(hass, freezer, l1=5.0)
        assert limiter.state.seen > 0 and POOL_KEY in hass.data[DOMAIN]  # followed like one of several while a load is there
        assert await hass.config_entries.async_unload(entry.entry_id)
        limiter.evaluate()
        assert limiter.coordinator.data[GRID_LIMIT_KEY] == 19 * 230
    finally:
        stop()


async def test_a_car_that_asks_a_moment_after_the_hour_is_not_given_the_same_room(hass: HomeAssistant, freezer) -> None:
    cjp = _Cjp()
    hass.data["cable_juice_planner"] = {"site": cjp}
    _site(hass)
    await _due(hass, freezer, l1=5.0)
    assert _fuse(hass) == ("off", "waiting", "no_room")
    cjp.ahead = [-16.0, 0.0, 0.0]
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 5.0)
    assert _fuse(hass) == ("off", "waiting", "kept_for_car")
    cjp.ahead = [0.0, 0.0, 0.0]
    await _pass(hass, freezer, now, 70, 5.0)
    assert _fuse(hass) == ("on", "running", None)


async def test_a_battery_that_gives_way_every_time_costs_the_load_no_pause(hass: HomeAssistant, freezer) -> None:
    """The battery fills the fuse up to its limit and the house goes 0.8 A up and down: 0.3 A over for one reading every 70 s, and
    the battery gives way at once every time."""
    _site(hass)
    limiter = _limiter(hass, 0.0)
    limiter.coordinator.data["powerwall_action"] = "idle"
    freezer.move_to(_at(DAY, 9, 58))
    _phases(hass, 4.3)
    stop = limiter.start()
    try:
        await _due(hass, freezer, l1=4.3)
        now = await _pass(hass, freezer, _at(DAY, 10), 120, 14.3)
        limiter.coordinator.data["powerwall_action"] = "grid_charging"
        limiter.evaluate()
        over = 0
        for step in range(120):  # 20 minutes, a reading every 10 s, the battery at its limit before the next one
            now += 10 * SECOND
            freezer.move_to(now)
            draw = limiter.coordinator.data[GRID_LIMIT_KEY] / 230
            reading = 10.0 + draw + (3.5 if step % 7 == 6 else 4.3)
            over += reading > 24.01
            _phases(hass, round(reading, 2))
            hass.states.async_set("sensor.battery", str(round(draw * 230.0)), {"unit_of_measurement": "W"})
            await _move(hass, freezer, now)
            assert _fuse(hass) == ("on", "running", None), step
        assert over > 5
    finally:
        stop()


async def test_a_battery_whose_sensor_is_late_is_not_taken_for_the_load(hass: HomeAssistant, freezer) -> None:
    """The load does not draw yet when the battery starts: the meter rises by what the battery takes, its own sensor (every 60 s)
    says 0. The load's room stays reserved."""
    _site(hass)
    limiter = _limiter(hass, 0.0)
    limiter.coordinator.data["powerwall_action"] = "idle"
    freezer.move_to(_at(DAY, 9, 58))
    _phases(hass, 5.0)
    stop = limiter.start()
    try:
        await _due(hass, freezer, l1=5.0)
        now = await _pass(hass, freezer, _at(DAY, 10), 20, 5.0)
        assert _run_now(hass).state == "on"
        pool = hass.data[DOMAIN][LOADS_KEY]
        limiter.coordinator.data["powerwall_action"] = "grid_charging"
        limiter.evaluate()
        assert limiter.coordinator.data[GRID_LIMIT_KEY] == 7 * 230
        now = await _pass(hass, freezer, now, 60, 12.0)
        assert pool.reserved == [12.0, 0.0, 0.0]
        hass.states.async_set("sensor.battery", str(7 * 230.0), {"unit_of_measurement": "W"})
        now = await _pass(hass, freezer, now, 100, 12.0)
        assert pool.reserved == [12.0, 0.0, 0.0]
    finally:
        stop()


async def test_a_battery_whose_sensor_is_ahead_of_the_meter_gives_no_base(hass: HomeAssistant, freezer) -> None:
    """The battery's own sensor shows 2 A more before the meter does: the load's base must not be 2 A too low."""
    _site(hass)
    limiter = _limiter(hass, 2300.0)
    limiter.coordinator.data["powerwall_action"] = "idle"  # e.g. solar charging: no limit counts
    freezer.move_to(_at(DAY, 9, 58))
    _phases(hass, 10.0)
    stop = limiter.start()
    try:
        await _due(hass, freezer, l1=10.0)
        pool = hass.data[DOMAIN][LOADS_KEY]
        assert _run_now(hass).state == "on"
        entry_id = pool.loads[0].entry.entry_id
        assert pool.rules._group.loads.keys() == {entry_id}
        # the battery takes 6 A less by its own sensor, the meter shows nothing of it yet: no rise of the load
        hass.states.async_set("sensor.battery", str(4 * 230.0), {"unit_of_measurement": "W"})
        await _pass(hass, freezer, _at(DAY, 10), 60, 10.0)
        assert pool.reserved == [12.0, 0.0, 0.0]
    finally:
        stop()


async def test_a_start_needs_a_reading_of_the_last_minute(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    _battery(hass, _provider(_hourly(DAY, PRICES, default=3.0)))
    freezer.move_to(_at(DAY, 9, 56))
    _phases(hass, 5.0)
    await _start(hass, freezer, _at(DAY, 9, 59), hours=2, **FUSE)
    await _move(hass, freezer, _at(DAY, 10))
    assert _fuse(hass) == ("off", "waiting", "no_measurement")  # 4 minutes old: a running load would go on
    freezer.move_to(_at(DAY, 10) + 30 * SECOND)
    _phases(hass, 5.0)
    await hass.async_block_till_done()
    assert _run_now(hass).state == "off"
    await _pass(hass, freezer, _at(DAY, 10) + 30 * SECOND, 30, 5.0)
    assert _fuse(hass) == ("on", "running", None)


async def test_a_meter_that_reports_every_two_minutes_still_starts_the_load(hass: HomeAssistant, freezer) -> None:
    _site(hass)
    await _due(hass, freezer, l1=23.0)
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 5.0, step=120)
    assert _run_now(hass).state == "off"
    for offset in range(5, 120, 10):  # at 55 s the room has not lasted a minute, at 65 s the reading is too old
        await _move(hass, freezer, now + offset * SECOND)
    assert _fuse(hass) == ("off", "waiting", "no_measurement")
    await _pass(hass, freezer, now, 120, 5.0, step=120)
    assert _fuse(hass) == ("on", "running", None)


@pytest.mark.parametrize(("others", "status"), [
    (["6.1"], ("on", "running", None)),
    (["unavailable"], ("off", "waiting", "no_measurement")),
    (["unknown"], ("off", "waiting", "no_measurement")),
    (["unavailable", "unavailable"], ("off", "waiting", "no_measurement")),  # the meter drops out phase by phase
    (["6.1", "unavailable"], ("on", "running", None)),
])
async def test_a_phase_that_stands_still_is_measured_while_its_meter_reports(hass: HomeAssistant, freezer, others, status) -> None:
    """An integration that writes a value only when it changes: L1 says 5.0 for minutes, L2 (and L3) of the same meter moves. One
    that loses its number is no sign of life."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    meter = MockConfigEntry(domain="meter")
    meter.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=meter.entry_id, identifiers={("meter", "1")})
    for i in (1, 2, 3):
        er.async_get(hass).async_get_or_create("sensor", "meter", f"l{i}", suggested_object_id=f"site_l{i}", device_id=device.id)
    _site(hass)
    _battery(hass, _provider(_hourly(DAY, PRICES, default=3.0)))
    freezer.move_to(_at(DAY, 9, 57))
    _phases(hass, 5.0)
    await _start(hass, freezer, _at(DAY, 9, 59), hours=2, **FUSE)
    for i, value in enumerate(others, start=2):
        hass.states.async_set(f"sensor.site_l{i}", value, {"unit_of_measurement": "A"})
        await hass.async_block_till_done()
    await _move(hass, freezer, _at(DAY, 10))
    assert _fuse(hass) == status


@pytest.mark.parametrize(("entity", "l1", "pausable", "status"), [
    ("on", 23.0, True, ("on", "running", None)),  # its own 10 A are in the 23 A
    ("on", 25.0, True, ("off", "waiting", "no_room")),  # already over the limit
    ("on", 23.0, False, ("on", "running", None)),
    ("on", 25.0, False, ("on", "running", "overload")),  # told, never stopped
    *(
        (entity, 23.0, pausable, ("off", "waiting", "no_room"))
        for entity in ("off", "unknown", "unavailable", None) for pausable in (True, False)
    ),
])
async def test_a_restart_within_the_min_run_time_goes_on_only_when_the_load_is_surely_on(
    hass: HomeAssistant, freezer, entity, l1, pausable, status
) -> None:
    pump = "switch.pump"
    _site(hass)
    hass.states.async_set(pump, "on")
    entry = await _due(hass, freezer, l1=5.0, min_run_minutes=60, running_entity_id=pump if entity else "", fuse_pause=pausable)
    now = await _pass(hass, freezer, _at(DAY, 10), 300, 15.0, step=60)
    assert _run_now(hass).state == "on"
    assert await hass.config_entries.async_unload(entry.entry_id)
    if entity:
        hass.states.async_set(pump, entity)
    await _restart_from_unloaded(hass, freezer, entry, now + 30 * SECOND, l1)
    assert _fuse(hass) == status
    if status[0] == "on" and not pausable:  # the sensor was late: the load is off, and starting it again needs room
        hass.states.async_set(pump, "off")
        await hass.async_block_till_done()
        assert _fuse(hass) == ("off", "waiting", "no_room")


async def _restart_from_unloaded(hass: HomeAssistant, freezer, entry: MockConfigEntry, moment: datetime.datetime, l1: float) -> None:
    freezer.move_to(moment)
    _phases(hass, l1)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_the_protection_goes_off_during_a_pause(hass: HomeAssistant, freezer) -> None:
    site = _site(hass)
    await _due(hass, freezer, l1=5.0, max_starts=1)
    now = await _pass(hass, freezer, _at(DAY, 10), 60, 26.0)
    assert _fuse(hass) == ("off", "paused", "overload")
    hass.config_entries.async_update_entry(site, options={**site.options, "fuse_protection": False})
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert _fuse(hass) == ("on", "inactive", "protection_off")  # as without the option: it follows its plan
    assert _run_now(hass).attributes["starts_used"] == 1 and _run_now(hass).attributes["fuse_retry_at"] is None
    hass.config_entries.async_update_entry(site, options={**site.options, "fuse_protection": True})
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await _pass(hass, freezer, now, 10, 26.0)
    assert _fuse(hass) == ("off", "waiting", "no_room")  # no running sensor: it starts like any other load


@pytest.mark.parametrize(("entity", "status"), [
    ("on", ("on", "running", None)), ("unavailable", ("off", "waiting", "no_room")), (None, ("off", "waiting", "no_room")),
])
@pytest.mark.parametrize("pausable", [True, False])
async def test_the_protection_comes_on_while_a_load_runs_that_was_never_judged(hass: HomeAssistant, freezer, entity, status, pausable) -> None:
    site = _site(hass, fuse_protection=False)
    hass.states.async_set("switch.pump", "on")
    await _due(hass, freezer, l1=5.0, running_entity_id="switch.pump" if entity else "", fuse_pause=pausable)
    now = await _pass(hass, freezer, _at(DAY, 10), 120, 22.0)
    if entity:
        hass.states.async_set("switch.pump", entity)
        await hass.async_block_till_done()
    hass.config_entries.async_update_entry(site, options={**site.options, "fuse_protection": True})
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert _fuse(hass) == status
    if status[0] == "off":
        return
    # nobody knows whether the 22 A are with it: its room is kept until it has run for a quarter of an hour, and as long as it
    # runs when nothing could stop it
    assert hass.data[DOMAIN][LOADS_KEY].reserved == [12.0, 0.0, 0.0]
    await _pass(hass, freezer, now, 790, 22.0, step=79)
    assert _run_now(hass).state == "on" and hass.data[DOMAIN][LOADS_KEY].reserved == [0.0 if pausable else 12.0, 0.0, 0.0]
