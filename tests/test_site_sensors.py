"""The main fuse's own entities (the site entry): what its phase sensors show, what is left, its status and the batteries behind
it. They only observe: the limits and the options come from the same place as before (utils/site.py, coordinator/grid_limit.py)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send

from custom_components.battmind.const import (
    DOMAIN,
    SIGNAL_SITE_REFRESH,
    SIGNAL_SITE_VALUES,
    SITE_DEFAULTS,
    SITE_ISLANDED_KEY,
    SITE_SENSOR_KEYS,
    SITE_STATUSES,
)
from custom_components.battmind.coordinator.site import REFRESH_INTERVAL
from custom_components.battmind.utils import grid_limit
from custom_components.battmind.utils.site import SiteBattery, site_values

from .conftest import BATTERY_FLOW, async_advance, async_unload_and_join
from .grid_limit_helpers import SENSOR, _load, _phases, _site

COMPONENT = Path(__file__).parents[1] / "custom_components" / "battmind"
LANGUAGES = ("da", "de", "en", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
PHASES = {f"phase_l{i}_entity_id": f"sensor.site_l{i}" for i in (1, 2, 3)}
OPTIONS = {**SITE_DEFAULTS, **PHASES}  # 25 A per phase, margin 1 A, 230 V, the protection on


def entity(key: str) -> str:
    return f"sensor.battmind_{key}"


def value(hass: HomeAssistant, key: str) -> str:
    state = hass.states.get(entity(key))
    assert state is not None, key
    return state.state


async def _start(hass: HomeAssistant, **options):
    site = _site(hass, **options)
    assert await hass.config_entries.async_setup(site.entry_id)
    await hass.async_block_till_done()
    return site


# --------------------------------------------------------------------------- #
# The values (pure)
# --------------------------------------------------------------------------- #


def test_the_values_follow_the_fuse_the_margin_and_the_meter() -> None:
    values = site_values(OPTIONS, [10.0, 12.04, 8.0])
    assert values.status == "active" and values.protection is True
    assert values.grid == (10.0, 12.0, 8.0)
    assert values.available == (14.0, 12.0, 16.0)  # 25 - 1 - the reading
    assert values.load == 48.2  # the busiest phase against the raw fuse: 12.04 / 25
    assert values.members == 0 and values.allocated == 0 and values.batteries == ()


@pytest.mark.parametrize(
    ("options", "readings", "status"),
    [
        ({}, [1.0, 1.0, 1.0], "active"),
        ({"fuse_protection": False}, [1.0, 1.0, 1.0], "off"),
        ({"fuse_protection": False}, [None, None, None], "off"),  # off wins: the protection is not the question then
        ({"phase_l1_entity_id": "", "phase_l2_entity_id": "", "phase_l3_entity_id": ""}, [None, None, None], "no_sensors"),
        ({}, [1.0, None, 1.0], "no_measurement"),
        ({}, [26.0, None, 1.0], "no_measurement"),  # a missing phase is the verdict even when another is over
        ({}, [25.5, 1.0, 1.0], "overloaded"),
        ({}, [25.0, 1.0, 1.0], "active"),  # at the fuse is not over it
    ],
)
def test_the_status(options, readings, status) -> None:
    assert site_values({**OPTIONS, **options}, readings).status == status


def test_a_phase_without_a_sensor_shows_nothing_and_does_not_count() -> None:
    options = {**OPTIONS, "phase_l3_entity_id": ""}
    values = site_values(options, [10.0, 12.0, 99.0])  # the reading of a phase without a sensor is not read
    assert values.grid == (10.0, 12.0, None) and values.available == (14.0, 12.0, None)
    assert values.status == "active" and values.load == 48.0


def test_a_missing_phase_gives_no_number_never_zero_or_the_fuse() -> None:
    values = site_values(OPTIONS, [10.0, None, 8.0])
    assert values.grid == (10.0, None, 8.0) and values.available == (14.0, None, 16.0)
    assert values.load is None  # the busiest phase can't be told
    assert values.status == "no_measurement"


def test_what_is_left_is_never_negative_and_the_load_can_pass_100() -> None:
    values = site_values(OPTIONS, [30.0, 10.0, 10.0])
    assert values.available == (0.0, 14.0, 14.0) and values.load == 120.0 and values.status == "overloaded"


def test_a_fuse_of_zero_gives_no_load() -> None:
    assert site_values({**OPTIONS, "fuse_l2": 0.0}, [1.0, 1.0, 1.0]).load is None


def test_only_the_batteries_that_charge_from_the_grid_count_as_allowed() -> None:
    batteries = (
        SiteBattery("a", 4000, "limited", True),
        SiteBattery("b", 2000, "limited", False),  # not grid charging: its limit is no power it takes
    )
    values = site_values(OPTIONS, [1.0, 1.0, 1.0], batteries)
    assert values.members == 2 and values.allocated == 4000


def test_a_grid_charging_battery_without_a_limit_makes_the_total_unknown() -> None:
    """A partial sum is no total: unavailable, not a number that is too low."""
    batteries = (SiteBattery("a", 4000, "limited", True), SiteBattery("c", None, None, True))
    assert site_values(OPTIONS, [1.0, 1.0, 1.0], batteries).allocated is None
    assert site_values(OPTIONS, [1.0, 1.0, 1.0], (SiteBattery("c", None, None, False),)).allocated == 0  # not charging: nothing


def test_the_house_is_the_meter_less_the_cars_and_the_batteries() -> None:
    batteries = (SiteBattery("a", 0, None, False, (2.0, 2.0, 2.0)), SiteBattery("b", 0, None, False, (-1.0, 0.0, 0.0)))
    values = site_values(OPTIONS, [10.0, 12.0, 8.0], batteries, [9.0, 11.0, 7.0], 3000)  # 9 A without the cars
    assert values.house == (8.0, 9.0, 5.0)  # a battery that discharges 1 A hides that much of the house from the meter
    assert values.cars_allocated == 3000


def test_the_house_is_unknown_when_a_part_of_it_is_unknown() -> None:
    known = SiteBattery("a", 0, None, False, (1.0, 1.0, 1.0))
    unknown = SiteBattery("b", 0, None, False, None)  # no power sensor, or not a fresh number: never a guess
    assert site_values(OPTIONS, [1.0, 1.0, 1.0], (known,), None).house == (None, None, None)  # no cars' part (no site of Cable Juice Planner)
    assert site_values(OPTIONS, [1.0, 1.0, 1.0], (known, unknown), [5.0, 5.0, 5.0]).house == (None, None, None)
    assert site_values(OPTIONS, [1.0, 1.0, 1.0], (), [5.0, 5.0, 5.0]).house == (5.0, 5.0, 5.0)  # no battery: nothing to take off
    assert site_values(OPTIONS, [1.0, 1.0, 1.0], (known,), [0.5, 5.0, 5.0]).house == (0.0, 4.0, 4.0)  # never below 0


def test_island_operation_needs_the_protection_a_limit_and_a_grid_that_is_off() -> None:
    island = {**OPTIONS, "grid_available_entity_id": "binary_sensor.grid", "offgrid_limit": 10.0}
    values = site_values(island, [10.0, 12.0, 8.0], (), [9.0, 9.0, 9.0], 0, True)
    assert values.islanded and values.status == "islanded" and values.island_limit == 10.0
    # the phase sensors are on the grid side: nothing is read from them, never a valid 0
    assert values.grid == values.available == values.house == (None, None, None) and values.load is None
    assert not site_values(island, [10.0, 12.0, 8.0], (), None, 0, False).islanded
    assert site_values({**island, "offgrid_limit": 0.0}, [1.0, 1.0, 1.0], grid_off=True).status == "active"  # no limit: no island
    assert site_values({**island, "fuse_protection": False}, [1.0, 1.0, 1.0], grid_off=True).status == "off"  # the fields count only while on


# --------------------------------------------------------------------------- #
# The entities
# --------------------------------------------------------------------------- #


async def test_the_site_shows_its_phase_sensors_without_any_battery(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    site = await _start(hass)
    assert [float(value(hass, f"site_available_l{i}")) for i in (1, 2, 3)] == [14.0, 12.0, 16.0]
    assert [float(value(hass, f"site_grid_l{i}")) for i in (1, 2, 3)] == [10.0, 12.0, 8.0]
    assert value(hass, "site_status") == "active" and float(value(hass, "site_load")) == 48.0
    assert value(hass, "site_members") == "0" and value(hass, "site_allocated") == "0"
    state = hass.states.get(entity("site_available_l1"))
    assert state.attributes["unit_of_measurement"] == "A" and state.attributes["device_class"] == "current"
    assert hass.states.get(entity("site_status")).attributes["fuse"] == [25.0, 25.0, 25.0]
    # one device of its own, with all of them
    registry = er.async_get(hass)
    entries = [registry.async_get(entity(key)) for key in SITE_SENSOR_KEYS]
    assert all(entry is not None and entry.unique_id == f"{site.entry_id}_{key}" for entry, key in zip(entries, SITE_SENSOR_KEYS))
    assert len({entry.device_id for entry in entries}) == 1 and entries[0].config_entry_id == site.entry_id


async def test_a_new_reading_is_shown_at_once(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    await _start(hass)
    _phases(hass, "site", (20.0, 12.0, 8.0))
    await hass.async_block_till_done()
    assert float(value(hass, "site_available_l1")) == 4.0 and float(value(hass, "site_grid_l1")) == 20.0
    assert float(value(hass, "site_load")) == 80.0


async def test_a_missing_or_silent_phase_sensor_makes_the_numbers_unavailable(hass: HomeAssistant, monkeypatch) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    await _start(hass)
    # no sensor at all on L2 (the entity is gone)
    hass.states.async_remove("sensor.site_l2")
    await hass.async_block_till_done()
    assert value(hass, "site_available_l2") == "unavailable" and value(hass, "site_grid_l2") == "unavailable"
    assert value(hass, "site_load") == "unavailable"  # the busiest phase can't be told
    assert float(value(hass, "site_available_l1")) == 14.0  # the others are still read
    assert value(hass, "site_status") == "no_measurement"
    # back, but in a unit that is no current
    hass.states.async_set("sensor.site_l2", "12", {"unit_of_measurement": "kWh"})
    await hass.async_block_till_done()
    assert value(hass, "site_available_l2") == "unavailable" and value(hass, "site_status") == "no_measurement"
    # back in amps, then silent for too long: no event, only the site's own timer finds it
    _phases(hass, "site", (10.0, 12.0, 8.0))
    await hass.async_block_till_done()
    assert value(hass, "site_status") == "active"
    monkeypatch.setattr(grid_limit.models, "STALE_SECONDS", -1)
    await async_advance(hass, REFRESH_INTERVAL.total_seconds() + 1)
    assert value(hass, "site_available_l1") == "unavailable" and value(hass, "site_status") == "no_measurement"
    # the batteries' side does not need the meter: the count and the power stay
    assert value(hass, "site_members") == "0" and value(hass, "site_allocated") == "0"


async def test_the_numbers_are_shown_while_the_protection_is_off(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    site = await _start(hass, fuse_protection=False)
    assert value(hass, "site_status") == "off" and float(value(hass, "site_available_l1")) == 14.0
    hass.config_entries.async_update_entry(site, options={**site.options, "fuse_protection": True})
    await hass.async_block_till_done()
    assert value(hass, "site_status") == "active"


async def test_the_site_without_phase_sensors_has_no_numbers(hass: HomeAssistant) -> None:
    await _start(hass, phase_l1_entity_id="", phase_l2_entity_id="", phase_l3_entity_id="")
    assert value(hass, "site_status") == "no_sensors"
    assert all(value(hass, key) == "unavailable" for key in ("site_available_l1", "site_grid_l3", "site_load"))


async def test_a_changed_phase_sensor_is_followed_and_an_overload_is_told(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    hass.states.async_set("sensor.other_l1", "30", {"unit_of_measurement": "A"})
    site = await _start(hass)
    hass.config_entries.async_update_entry(site, options={**site.options, "phase_l1_entity_id": "sensor.other_l1"})
    await hass.async_block_till_done()
    assert float(value(hass, "site_grid_l1")) == 30.0 and value(hass, "site_available_l1") == "0.0"
    assert value(hass, "site_status") == "overloaded" and float(value(hass, "site_load")) == 120.0
    # the old sensor is no longer followed
    hass.states.async_set("sensor.site_l1", "1", {"unit_of_measurement": "A"})
    await hass.async_block_till_done()
    assert float(value(hass, "site_grid_l1")) == 30.0


async def test_nothing_is_written_when_nothing_changed(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    site = await _start(hass)
    written = []
    unsub = async_dispatcher_connect(hass, SIGNAL_SITE_VALUES, lambda: written.append(1))
    for _ in range(5):  # every battery's timer asks for the numbers
        site.runtime_data.refresh()
    _phases(hass, "site", (10.01, 12.0, 8.0))  # the same at the shown precision
    await hass.async_block_till_done()
    assert written == []
    _phases(hass, "site", (11.0, 12.0, 8.0))
    await hass.async_block_till_done()
    assert written == [1]
    unsub()


async def test_an_entity_is_written_only_when_what_it_shows_changed(hass: HomeAssistant) -> None:
    """The signal is shared by all of the site's entities: another phase moving is nothing new for this one."""
    _phases(hass, "site", (10.0, 12.0, 8.0))
    await _start(hass)
    events = []
    unsubs = [
        hass.bus.async_listen(name, callback(lambda event: events.append(event.data["entity_id"])), event_filter=callback(lambda data: True))
        for name in ("state_changed", "state_reported")
    ]
    _phases(hass, "site", (14.0, 12.0, 8.0))  # L1 becomes the busiest phase, so the load moves too
    await hass.async_block_till_done()
    for unsub in unsubs:
        unsub()
    touched = {entity_id for entity_id in events if entity_id.startswith("sensor.battmind_site_")}
    assert entity("site_available_l1") in touched and entity("site_grid_l1") in touched and entity("site_load") in touched
    assert entity("site_available_l2") not in touched and entity("site_grid_l3") not in touched
    assert entity("site_members") not in touched and entity("site_status") not in touched


async def test_a_disabled_site_shows_nothing_and_the_batteries_go_back_to_the_charge_power(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    battery = await _load(hass)
    site = next(entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get("site"))
    try:
        assert hass.states.get(SENSOR).attributes["reason"] == "limited"
        await hass.config_entries.async_set_disabled_by(site.entry_id, config_entries.ConfigEntryDisabler.USER)
        await hass.async_block_till_done()
        assert hass.states.get(entity("site_status")) is None and hass.states.get(entity("site_available_l1")) is None
        assert hass.states.get(SENSOR).attributes["reason"] == "off"  # the batteries charge with their charge power again
        await hass.config_entries.async_set_disabled_by(site.entry_id, None)
        await hass.async_block_till_done()
        assert value(hass, "site_status") == "active" and hass.states.get(SENSOR).attributes["reason"] == "limited"
    finally:
        await async_unload_and_join(hass, battery)


@pytest.mark.parametrize("option", [{"voltage": "abc"}, {"fuse_l2": "abc"}, {"margin": None, "fuse_l1": "x"}])
async def test_a_malformed_option_shows_nothing_rather_than_a_made_up_number(hass: HomeAssistant, option) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    site = await _start(hass)
    assert value(hass, "site_status") == "active"
    hass.config_entries.async_update_entry(site, options={**site.options, **option})
    await hass.async_block_till_done()
    assert all(value(hass, key) == "unavailable" for key in SITE_SENSOR_KEYS)


async def test_the_batteries_behind_the_fuse_are_counted_and_the_grid_charging_ones_added(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    battery = await _load(hass)  # also adds the site, set up with it
    await hass.async_block_till_done()
    try:
        assert value(hass, "site_members") == "1" and value(hass, "site_allocated") == "0"  # not grid charging
        coordinator = battery.runtime_data
        coordinator.data["powerwall_action"] = "grid_charging"
        coordinator.grid_limiter.evaluate()
        await hass.async_block_till_done()
        limit = int(hass.states.get(SENSOR).state)
        assert limit > 0 and value(hass, "site_allocated") == str(limit)
        listed = hass.states.get(entity("site_allocated")).attributes["batteries"]
        assert listed == [{"prefix": coordinator.prefix, "limit": limit, "reason": "limited", "grid_charging": True}]
    finally:
        await async_unload_and_join(hass, battery)
    await hass.async_block_till_done()
    assert value(hass, "site_members") == "0" and value(hass, "site_allocated") == "0"


async def test_unloading_the_site_takes_its_entities_away_and_loading_it_again_brings_them_back(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    site = await _start(hass)
    runtime = site.runtime_data
    assert await hass.config_entries.async_unload(site.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity("site_status")).state == "unavailable"
    assert runtime._unsubs == [] and runtime._track_unsub is None  # nothing left listening
    written = []
    unsub = async_dispatcher_connect(hass, SIGNAL_SITE_VALUES, lambda: written.append(1))
    async_dispatcher_send(hass, SIGNAL_SITE_REFRESH)  # the pool's calculation goes on
    await hass.async_block_till_done()
    unsub()
    assert written == []
    # a phase sensor that changes while the site is away reaches nothing
    _phases(hass, "site", (20.0, 12.0, 8.0))
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(site.entry_id)
    await hass.async_block_till_done()
    assert float(value(hass, "site_grid_l1")) == 20.0 and value(hass, "site_status") == "active"


async def test_the_site_never_changes_the_limits_of_the_batteries(hass: HomeAssistant) -> None:
    """The entities read the batteries' calculation; the site's options and the phase sensors stay the only input."""
    _phases(hass, "site", (10.0, 12.0, 8.0))
    battery = await _load(hass)
    try:
        before = hass.states.get(SENSOR).state
        site = next(entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get("site"))
        for _ in range(3):
            site.runtime_data.refresh()
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == before == "8280"
    finally:
        await async_unload_and_join(hass, battery)


# --------------------------------------------------------------------------- #
# Texts and icons
# --------------------------------------------------------------------------- #


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", ["strings.json", *(f"translations/{language}.json" for language in LANGUAGES)])
def test_every_site_sensor_has_a_name_and_every_status_a_text(name: str) -> None:
    sensors = _load_json(COMPONENT / name)["entity"]["sensor"]
    for key in SITE_SENSOR_KEYS:
        assert sensors[key]["name"].strip(), (name, key)
    assert set(sensors["site_status"]["state"]) == set(SITE_STATUSES), name
    assert all(text.strip() for text in sensors["site_status"]["state"].values()), name
    assert _load_json(COMPONENT / name)["entity"]["binary_sensor"][SITE_ISLANDED_KEY]["name"].strip(), name


def test_every_site_sensor_has_an_icon() -> None:
    icons = _load_json(COMPONENT / "icons.json")["entity"]["sensor"]
    assert all(icons[key]["default"].startswith("mdi:") for key in SITE_SENSOR_KEYS)
    assert _load_json(COMPONENT / "icons.json")["entity"]["binary_sensor"][SITE_ISLANDED_KEY]["default"].startswith("mdi:")


class _FakeCjpSite:
    """What Cable Juice Planner's running site gives BattMind (its house current and the power its cars are given)."""

    def __init__(self, house, allocated) -> None:
        self._house, self._allocated = house, allocated

    def house_current(self):
        return self._house

    def allocated_watt(self):
        return self._allocated


async def test_the_house_and_the_power_given_to_the_cars_come_from_cable_juice_planners_site(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    await _start(hass)
    assert all(value(hass, f"site_house_l{i}") == "unavailable" for i in (1, 2, 3))  # no site of Cable Juice Planner
    assert value(hass, "site_cars_allocated") == "unavailable"
    hass.data.setdefault("cable_juice_planner", {})["site"] = _FakeCjpSite([9.0, 11.0, 7.0], 2300)
    async_dispatcher_send(hass, SIGNAL_SITE_REFRESH)
    await hass.async_block_till_done()
    assert [float(value(hass, f"site_house_l{i}")) for i in (1, 2, 3)] == [9.0, 11.0, 7.0]  # no battery: nothing to take off
    assert value(hass, "site_cars_allocated") == "2300"
    hass.data["cable_juice_planner"]["site"] = _FakeCjpSite(None, None)  # its phase sensors don't measure
    async_dispatcher_send(hass, SIGNAL_SITE_REFRESH)
    await hass.async_block_till_done()
    assert value(hass, "site_house_l1") == "unavailable" and value(hass, "site_cars_allocated") == "unavailable"


async def test_island_operation_is_shown_when_it_is_configured(hass: HomeAssistant) -> None:
    grid = "binary_sensor.site_grid"
    hass.states.async_set(grid, "on")
    _phases(hass, "site", (10.0, 12.0, 8.0))
    await _start(hass, grid_available_entity_id=grid, offgrid_limit=10.0)
    island = "binary_sensor.battmind_site_islanded"
    assert hass.states.get(island).state == "off" and value(hass, "site_status") == "active"
    hass.states.async_set(grid, "off")
    await hass.async_block_till_done()
    assert hass.states.get(island).state == "on" and value(hass, "site_status") == "islanded"
    assert hass.states.get(island).attributes["island_limit"] == 10.0 and hass.states.get(island).attributes["island_binds"] is True
    assert value(hass, "site_load") == "unavailable" and value(hass, "site_grid_l1") == "unavailable"
    hass.states.async_set(grid, "unavailable")  # an outage often takes the inverter's integration too: the last explicit state stays
    await hass.async_block_till_done()
    assert hass.states.get(island).state == "on"
    hass.states.async_set(grid, "on")
    await hass.async_block_till_done()
    assert hass.states.get(island).state == "off" and value(hass, "site_status") == "active"


async def test_without_a_grid_sensor_or_a_limit_there_is_no_island(hass: HomeAssistant) -> None:
    hass.states.async_set("binary_sensor.site_grid", "off")
    _phases(hass, "site", (10.0, 12.0, 8.0))
    await _start(hass, grid_available_entity_id="binary_sensor.site_grid", offgrid_limit=0.0)  # a limit of 0 is none
    assert hass.states.get("binary_sensor.battmind_site_islanded").state == "off" and value(hass, "site_status") == "active"


async def test_the_house_takes_the_batteries_power_off_the_meter(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    battery = await _load(hass)
    hass.data.setdefault("cable_juice_planner", {})["site"] = _FakeCjpSite([9.0, 11.0, 7.0], 0)
    watt = {"unit_of_measurement": "W", "device_class": "power"}
    try:
        # the test battery's sensor says positive is discharging: it discharges 2070 W, 3 A on each of its three phases, so the
        # meter shows 3 A less than the house takes
        hass.states.async_set(BATTERY_FLOW, "2070", watt)
        async_dispatcher_send(hass, SIGNAL_SITE_REFRESH)
        await hass.async_block_till_done()
        assert [float(value(hass, f"site_house_l{i}")) for i in (1, 2, 3)] == [12.0, 14.0, 10.0]
        hass.states.async_set(BATTERY_FLOW, "unavailable", watt)  # its power is not known: neither is the house
        async_dispatcher_send(hass, SIGNAL_SITE_REFRESH)
        await hass.async_block_till_done()
        assert all(value(hass, f"site_house_l{i}") == "unavailable" for i in (1, 2, 3))
    finally:
        await async_unload_and_join(hass, battery)


async def test_the_house_takes_a_one_phase_batterys_power_off_its_own_phase(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    battery = await _load(hass, grid_battery_phases="l1")
    hass.data.setdefault("cable_juice_planner", {})["site"] = _FakeCjpSite([20.0, 20.0, 20.0], 0)
    try:
        # the test battery's sensor says positive is discharging: -2070 W charges 2070 W on L1 alone, 9 A at 230 V
        hass.states.async_set(BATTERY_FLOW, "-2070", {"unit_of_measurement": "W", "device_class": "power"})
        async_dispatcher_send(hass, SIGNAL_SITE_REFRESH)
        await hass.async_block_till_done()
        assert [float(value(hass, f"site_house_l{i}")) for i in (1, 2, 3)] == [11.0, 20.0, 20.0]
    finally:
        await async_unload_and_join(hass, battery)


async def test_there_is_no_house_while_islanded_and_no_island_without_a_grid_sensor(hass: HomeAssistant) -> None:
    grid = "binary_sensor.site_grid"
    hass.states.async_set(grid, "on")
    _phases(hass, "site", (10.0, 12.0, 8.0))
    hass.data.setdefault("cable_juice_planner", {})["site"] = _FakeCjpSite([9.0, 9.0, 9.0], 1000)
    await _start(hass, grid_available_entity_id=grid, offgrid_limit=10.0)
    assert value(hass, "site_house_l1") == "9.0"
    hass.states.async_set(grid, "off")
    await hass.async_block_till_done()
    assert value(hass, "site_house_l1") == "unavailable" and value(hass, "site_cars_allocated") == "1000"  # the cars' power is not from the meter


def test_island_operation_without_a_grid_sensor_is_never_on() -> None:
    options = {**OPTIONS, "grid_available_entity_id": "", "offgrid_limit": 10.0}
    # the runtime never says grid_off without a sensor, but nothing here depends on it: the sensor decides
    assert site_values(options, [1.0, 1.0, 1.0], grid_off=False).islanded is False
