"""battery_not_following: the battery does not do the grid charge or the sale going on now (management/follow_watch.py, the reading of
coordinator/following.py and the repair of management/health_checks/)."""
from __future__ import annotations

import dataclasses
import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.battmind.const import build_config
from custom_components.battmind.coordinator import following
from custom_components.battmind.coordinator.following import read_following
from custom_components.battmind.management.follow_watch import CHARGE, SELL, FollowWatch, Reading, Verdict, can_follow
from custom_components.battmind.management.health_checks import HealthWatcher, store_key
from custom_components.battmind.management.sign_check import UNSIGNED
from custom_components.battmind.utils.formatting import load_texts

from .conftest import BATTERY_FLOW, BATTERY_LEVEL, CONSUMPTION, MOCK_OPTIONS, PREFIX, PRODUCTION, async_unload_and_join, set_source_states
from .health_helpers import (  # noqa: F401  (config_dir, entry and _stop_watchers are fixtures)
    _WATCHERS,
    _da,
    _stop_watchers,
    config_dir,
    entry,
    issue,
    plan,
    show_plan,
    stored,
)

START = datetime.datetime(2026, 12, 1, 1, 0, tzinfo=datetime.timezone.utc)
MINUTE = datetime.timedelta(minutes=1)
IDLE_CHARGE = Reading(action=CHARGE, asked_w=5000.0, battery_w=0.0, level=50.0, level_min=10.0, level_max=100.0, solar_w=0.0, house_w=400.0)
IDLE_SALE = dataclasses.replace(IDLE_CHARGE, action=SELL)


def run(watch: FollowWatch, readings: list[Reading | None], start: datetime.datetime = START) -> list[Verdict | None]:
    return [watch.judge(start + MINUTE * number, reading) for number, reading in enumerate(readings)]


def alarms(readings: list[Reading | None]) -> list[int]:
    """The minutes in which the battery is said not to follow."""
    return [minute for minute, verdict in enumerate(run(FollowWatch(), readings)) if verdict is not None and not verdict.following]


def changed(reading: Reading, **changes: Any) -> Reading:
    return dataclasses.replace(reading, **changes)


# --- the timing (pure) ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("idle", [IDLE_CHARGE, IDLE_SALE])
@pytest.mark.parametrize("toward", [0.0, 99.0, -3000.0])
def test_a_battery_that_does_nothing_or_the_opposite_is_found_after_20_minutes(idle: Reading, toward: float) -> None:
    power = toward if idle.action == CHARGE else -toward
    verdicts = run(FollowWatch(), [changed(idle, battery_w=power)] * 21)
    assert verdicts[:20] == [None] * 20
    assert verdicts[20] == Verdict(False, idle.action, START + 5 * MINUTE, pytest.approx(power))


@pytest.mark.parametrize("toward", [100.0, 700.0, 5000.0])
def test_a_battery_that_moves_as_asked_is_never_an_alarm_however_little(toward: float) -> None:
    """Any real movement may be a limit of the inverter or the battery: less power than asked for is not judged."""
    assert alarms([changed(IDLE_CHARGE, battery_w=toward)] * 60) == []


def test_one_sample_that_follows_begins_the_time_again() -> None:
    idle, moving = IDLE_CHARGE, changed(IDLE_CHARGE, battery_w=2000.0)
    assert alarms([idle] * 18 + [moving] + [idle] * 17)[:1] == [34]  # 15 minutes after minute 19


@pytest.mark.parametrize(
    "reading",
    [
        changed(IDLE_CHARGE, level=95.0),  # nearly full
        changed(IDLE_CHARGE, level=76.0, level_max=80.0),  # the user's highest level
        changed(IDLE_CHARGE, asked_w=0.0),  # the main fuse has no room (or no measurement)
        changed(IDLE_CHARGE, asked_w=499.0),
        changed(IDLE_CHARGE, battery_w=None),  # the sensor is missing or stale
        changed(IDLE_CHARGE, level=None),
        changed(IDLE_SALE, level=15.0),  # nearly at the lowest level
        changed(IDLE_SALE, level=45.0, level_min=40.0),  # the reserve
        changed(IDLE_SALE, level=10.0, level_min=0.0),
        changed(IDLE_SALE, solar_w=2500.0),  # the sun fills the inverter
        changed(IDLE_SALE, solar_w=None),
        changed(IDLE_CHARGE, action="self_consumption"),
        changed(IDLE_CHARGE, action="solar_only"),
        None,
    ],
)
def test_what_can_not_be_judged_is_never_an_alarm(reading: Reading | None) -> None:
    assert alarms([reading] * 60) == []


@pytest.mark.parametrize("between", [None, changed(IDLE_CHARGE, asked_w=0.0), changed(IDLE_SALE), changed(IDLE_CHARGE, level=99.0)])
def test_what_kept_the_battery_from_it_begins_the_time_and_the_settling_again(between: Reading | None) -> None:
    assert alarms([IDLE_CHARGE] * 19 + [between] + [IDLE_CHARGE] * 21)[:1] in ([39], [40])


def test_a_short_gap_in_the_sensor_is_bridged_and_a_long_one_is_not() -> None:
    gone = changed(IDLE_CHARGE, battery_w=None)
    assert alarms([IDLE_CHARGE] * 10 + [gone] * 2 + [IDLE_CHARGE] * 9) == [20]
    assert alarms([IDLE_CHARGE] * 10 + [gone] * 5 + [IDLE_CHARGE] * 15) == []


def test_too_few_samples_are_no_alarm() -> None:
    """A sensor that is there every second minute has 8 samples in 15 minutes."""
    gone = changed(IDLE_CHARGE, battery_w=None)
    assert alarms([IDLE_CHARGE, gone] * 11) == []


def test_samples_far_apart_begin_again() -> None:
    watch = FollowWatch()
    assert [watch.judge(START + 10 * MINUTE * number, IDLE_CHARGE) for number in range(10)] == [None] * 10  # (the host slept)
    watch = FollowWatch()
    run(watch, [IDLE_CHARGE] * 19)
    assert watch.judge(START, IDLE_CHARGE) is None  # the clock was set back
    assert watch.judge(START + 2 * MINUTE, IDLE_CHARGE) is None


def test_a_level_that_moves_as_asked_says_that_it_is_the_power_sensor() -> None:
    rising = [changed(IDLE_CHARGE, level=50.0 + minute * 0.1) for minute in range(60)]
    falling = [changed(IDLE_CHARGE, level=50.0 - minute * 0.1) for minute in range(60)]
    assert alarms(rising) == []
    assert alarms(falling)[:1] == [20]  # the battery is emptied in the charge


@pytest.mark.parametrize(
    ("reading", "proven"),
    [
        (changed(IDLE_CHARGE, battery_w=3000.0), True),
        (changed(IDLE_CHARGE, battery_w=2000.0, solar_w=1950.0), False),  # the sun alone does that
        (changed(IDLE_CHARGE, battery_w=2000.0, solar_w=None), False),
        (changed(IDLE_CHARGE, battery_w=4000.0, solar_w=None), True),
        (changed(IDLE_SALE, battery_w=-3000.0), True),
        (changed(IDLE_SALE, battery_w=-420.0), False),  # the house alone uses that
        (changed(IDLE_SALE, battery_w=-420.0, house_w=None), False),
        (changed(IDLE_SALE, battery_w=-4000.0, house_w=None), True),
        (changed(IDLE_SALE, battery_w=-3500.0, house_w=None), False),  # nobody knows what the house uses
        (changed(IDLE_SALE, battery_w=-3500.0, house_w=None, export_w=2800.0), True),
        (changed(IDLE_SALE, battery_w=-3500.0, house_w=None, export_w=2800.0, solar_w=2450.0), True),
        (changed(IDLE_SALE, battery_w=-3500.0, house_w=None, export_w=1900.0, solar_w=2000.0), False),  # the sun's own export
        (changed(IDLE_SALE, battery_w=-420.0, house_w=None, export_w=-50.0), False),
    ],
)
def test_it_follows_again_only_when_normal_operation_does_not_explain_it(reading: Reading, proven: bool) -> None:
    watch = FollowWatch()
    idle = changed(reading, battery_w=0.0)
    assert run(watch, [idle] * 21)[-1] is not None
    verdicts = run(watch, [reading] * 10, START + 21 * MINUTE)
    assert [verdict is not None and verdict.following for verdict in verdicts] == [proven and minute >= 3 for minute in range(10)]


def test_can_follow_says_unknown_for_a_missing_number_and_no_for_a_limit() -> None:
    assert can_follow(IDLE_CHARGE) is True and can_follow(IDLE_SALE) is True
    assert can_follow(changed(IDLE_SALE, level=None)) is None
    assert can_follow(changed(IDLE_SALE, level=12.0)) is False


# --- what is judged (coordinator/following.py) ----------------------------------------------------------------------------------


def fake_coordinator(hass: HomeAssistant, action: str = CHARGE, **options: Any) -> Any:
    until = (dt_util.utcnow() + datetime.timedelta(minutes=30)).isoformat()
    return SimpleNamespace(
        hass=hass, started=True, config=build_config({**MOCK_OPTIONS, **options}), settings={"usage_reserve": 0.0},
        data={"powerwall_action": action, "grid_charge_limit": None},
        attributes={"powerwall_action": {"calculation_ok": True, "valid_until": until}, "grid_charge_limit": {"reason": "off"}},
        battery_sign_doubted=lambda: False, health_watcher=None,
    )


@pytest.fixture
def sources(hass: HomeAssistant) -> None:
    set_source_states(hass)
    watt = {"unit_of_measurement": "W"}
    hass.states.async_set(BATTERY_FLOW, "1.5", {"unit_of_measurement": "kW"})  # (without the sign option: + is discharging)
    hass.states.async_set(BATTERY_LEVEL, "50", {"unit_of_measurement": "%"})
    hass.states.async_set(PRODUCTION, "200", watt)
    hass.states.async_set(CONSUMPTION, "600", watt)


async def test_the_reading_of_a_charge_and_a_sale(hass: HomeAssistant, sources: None) -> None:
    options = {"powerwall_charging_power_limit": 4000.0, "powerwall_discharging_power": 3000.0, "invert_powerwall_watt_flow_entity_id": False}
    charge = read_following(fake_coordinator(hass, **options))
    assert charge is not None
    assert (charge.action, charge.asked_w, charge.battery_w, charge.level, charge.solar_w) == (CHARGE, 4000.0, -1500.0, 50.0, 200.0)
    sale = read_following(fake_coordinator(hass, SELL, **{**options, "invert_powerwall_watt_flow_entity_id": True}))
    assert sale is not None and (sale.asked_w, sale.battery_w) == (3000.0, 1500.0)


async def test_the_reserve_and_the_meter_without_the_battery(hass: HomeAssistant, sources: None) -> None:
    key = "power_consumption_entity_id_include_powerwall_discharging"
    coordinator = fake_coordinator(hass, SELL, **{key: True})
    coordinator.settings["usage_reserve"] = 40.0
    reading = read_following(coordinator)
    assert reading is not None and reading.level_min == 40.0 and reading.house_w == 600.0
    without = read_following(fake_coordinator(hass, SELL, **{key: False}))
    assert without is not None and without.house_w is None  # the meter does not show what the battery gives the house


@pytest.mark.parametrize(
    ("reason", "limit", "asked"),
    [("off", None, 5000.0), ("limited", 2000, 2000.0), ("free", 9000, 5000.0), ("no_measurement", 0, 0.0), ("no_room", 0, 0.0), (None, None, 0.0)],
)
async def test_the_main_fuse_lowers_what_is_asked_for(hass: HomeAssistant, sources: None, reason: str | None, limit: Any, asked: float) -> None:
    coordinator = fake_coordinator(hass, powerwall_charging_power_limit=5000.0)
    coordinator.data["grid_charge_limit"], coordinator.attributes["grid_charge_limit"] = limit, {"reason": reason}
    reading = read_following(coordinator)
    assert reading is not None and reading.asked_w == asked


@pytest.mark.parametrize(
    "spoil",
    [
        lambda c: c.data.update(powerwall_action="self_consumption"),
        lambda c: c.data.update(powerwall_action=None),
        lambda c: setattr(c, "started", False),
        lambda c: c.hass.set_state(CoreState.starting),
        lambda c: setattr(c, "battery_sign_doubted", lambda: True),
        lambda c: c.attributes["powerwall_action"].update(automation_test=True),
        lambda c: c.attributes["powerwall_action"].update(calculation_ok=False),
        lambda c: c.attributes["powerwall_action"].pop("calculation_ok"),
        lambda c: c.attributes["powerwall_action"].pop("valid_until"),
        lambda c: c.attributes["powerwall_action"].update(valid_until="2026-01-01T00:00"),  # no time zone
        lambda c: c.attributes["powerwall_action"].update(valid_until=(dt_util.utcnow() - MINUTE).isoformat()),
        lambda c: c.attributes.clear(),
    ],
)
async def test_nothing_is_judged(hass: HomeAssistant, sources: None, spoil: Any) -> None:
    coordinator = fake_coordinator(hass)
    assert read_following(coordinator) is not None
    spoil(coordinator)
    assert read_following(coordinator) is None
    hass.set_state(CoreState.running)


@pytest.mark.parametrize("grid_off", [True, False])
async def test_nothing_is_judged_in_an_outage(hass: HomeAssistant, sources: None, grid_off: bool) -> None:
    site = following.BattMindSite.__new__(following.BattMindSite)
    site._grid_off = grid_off
    with patch.object(following, "site_entry", return_value=SimpleNamespace(runtime_data=site)):
        assert (read_following(fake_coordinator(hass)) is None) is grid_off


@pytest.mark.parametrize("state", ["unavailable", "unknown", "nan", None])
async def test_a_missing_number_is_unknown_and_never_0(hass: HomeAssistant, sources: None, state: str | None) -> None:
    for entity_id in (BATTERY_FLOW, BATTERY_LEVEL, PRODUCTION):
        if state is None:
            hass.states.async_remove(entity_id)
        else:
            hass.states.async_set(entity_id, state)
    reading = read_following(fake_coordinator(hass))
    assert reading is not None and (reading.battery_w, reading.level, reading.solar_w) == (None, None, None)
    hass.states.async_set("sun.sun", "below_horizon")  # an inverter that sleeps at night
    assert read_following(fake_coordinator(hass)).solar_w == 0.0  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("sensors", "export"),
    [
        ([("sensor.grid", "positive")], 2800.0),
        ([("sensor.grid", "negative")], -2800.0),
        ([("sensor.grid", "positive"), ("sensor.grid2", "positive")], 500.0),  # the lowest
        ([("sensor.grid", "positive"), ("sensor.gone", "positive")], None),
        ([("sensor.energy", "positive")], None),
        ([], None),
    ],
)
async def test_the_export_is_read_from_the_sensor_of_the_export_stop(hass: HomeAssistant, sources: None, sensors: list, export: float | None) -> None:
    hass.states.async_set("sensor.grid", "2.8", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.grid2", "500", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.energy", "500", {"unit_of_measurement": "kWh"})
    coordinator = fake_coordinator(hass, SELL)
    coordinator.health_watcher = SimpleNamespace(export_sensors=lambda: sensors)
    assert read_following(coordinator).export_w == export  # type: ignore[union-attr]
    for _ in range(2):
        MockConfigEntry(domain="battmind", options={}).add_to_hass(hass)
    assert read_following(coordinator).export_w is None  # type: ignore[union-attr]  # the other battery may be the one that sells


async def test_a_battery_power_from_long_ago_is_unknown(hass: HomeAssistant, sources: None) -> None:
    with patch.object(following.dt_util, "utcnow", return_value=dt_util.utcnow() + 10 * MINUTE):
        reading = read_following(fake_coordinator(hass))
    assert reading is not None and reading.battery_w is None


# --- the repair (management/health_checks/) ------------------------------------------------------------------------------------


class Bench:
    """A started watcher whose clock and reading the test sets."""

    def __init__(self, hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
        self.hass, self.entry = hass, config_entry
        self.now = dt_util.utcnow()
        self.reading: Reading | None = IDLE_CHARGE
        self.notifier = MagicMock()
        self.watcher: HealthWatcher = None  # type: ignore[assignment]

    async def start(self, **options: Any) -> None:
        if self.watcher is not None:
            self.watcher.stop()
        self.watcher = HealthWatcher(
            self.hass, self.entry, PREFIX, build_config({**MOCK_OPTIONS, **options}), [BATTERY_FLOW, BATTERY_LEVEL, CONSUMPTION], set, _da,
            notifier=self.notifier, following=lambda: self.reading,
        )
        _WATCHERS.append(self.watcher)
        await self.watcher.async_load()
        self.watcher.start()
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def minutes(self, count: int, reading: Reading | None) -> None:
        self.reading = reading
        for _ in range(count):
            self.now += MINUTE
            self.watcher._follow_tick(self.now)
        await self.hass.async_block_till_done()

    @property
    def issue(self):
        return issue(self.hass, self.entry, "battery_not_following")

    def pushed(self) -> list[bool | None]:
        return [call.args[1] for call in self.notifier.report.call_args_list if call.args[0] == "battery_not_following"]

    def found(self, hass_storage: dict[str, Any]) -> list[str]:
        saved = (stored(hass_storage, self.entry) or {}).get("battery_not_following", {})
        return [item["action"] for item in saved.get("found", [])]


@pytest.fixture
async def bench(hass: HomeAssistant, entry: MockConfigEntry):  # noqa: F811
    set_source_states(hass)
    show_plan(hass, plan(30, 29))  # the battery has followed its actions these days
    made = Bench(hass, entry)
    with patch("custom_components.battmind.management.health_checks.common.dt_util", SimpleNamespace(utcnow=lambda: made.now)):
        yield made


FOLLOWS = changed(IDLE_CHARGE, battery_w=4800.0)


async def test_the_repair_comes_and_goes_with_the_battery(bench: Bench, hass_storage: dict[str, Any]) -> None:
    await bench.start()
    await bench.minutes(20, IDLE_CHARGE)
    assert bench.issue is None
    await bench.minutes(2, IDLE_CHARGE)
    since = stored(hass_storage, bench.entry)["battery_not_following"]["found"][0]["since"]
    action, shown = _da("ui.automation_test.action.grid_charging"), dt_util.as_local(datetime.datetime.fromisoformat(since)).strftime("%Y-%m-%d %H:%M")
    assert bench.issue.translation_placeholders == {
        "prefix": PREFIX, "action": action, "power": "0", "entity": BATTERY_FLOW, "since": shown, "findings": f"- **{action}**: 0 W ({shown})",
    }
    assert bench.pushed() == [True]  # once, not every minute
    await bench.minutes(3, FOLLOWS)
    assert bench.issue is not None
    await bench.minutes(1, FOLLOWS)
    assert bench.issue is None and bench.pushed() == [True, False]
    assert "battery_not_following" not in stored(hass_storage, bench.entry)
    await bench.minutes(20, FOLLOWS)
    assert bench.pushed() == [True, False]


async def test_it_stays_through_other_actions_and_a_restart(bench: Bench) -> None:
    await bench.start()
    await bench.minutes(21, changed(IDLE_CHARGE, battery_w=-800.0))
    assert bench.issue.translation_placeholders["power"] == "-800"
    await bench.minutes(30, None)  # the action ended: nobody knows whether the next charge works
    await bench.minutes(30, changed(IDLE_SALE, battery_w=-4800.0))  # a sale that works says nothing about the charging
    assert bench.issue is not None
    await bench.start()
    assert bench.issue is not None and bench.issue.translation_placeholders["power"] == "-800"
    await bench.minutes(10, FOLLOWS)
    assert bench.issue is None


async def test_a_sale_that_works_does_not_end_the_alarm_about_the_charging(bench: Bench, hass_storage: dict[str, Any]) -> None:
    sells = changed(IDLE_SALE, battery_w=-4800.0)
    await bench.start()
    await bench.minutes(21, IDLE_CHARGE)
    await bench.minutes(21, changed(IDLE_SALE, battery_w=700.0))
    assert bench.found(hass_storage) == [CHARGE, SELL]
    lines = bench.issue.translation_placeholders["findings"].split("\n")
    assert [line.split("**")[1] for line in lines] == [_da(f"ui.automation_test.action.{action}") for action in (CHARGE, SELL)]
    assert ": 0 W" in lines[0] and ": +700 W" in lines[1]
    await bench.start()  # both are kept over a restart
    await bench.minutes(10, sells)
    assert bench.found(hass_storage) == [CHARGE] and len(bench.issue.translation_placeholders["findings"].split("\n")) == 1
    assert False not in bench.pushed()
    await bench.minutes(10, FOLLOWS)
    assert bench.issue is None and bench.found(hass_storage) == [] and bench.pushed()[-1] is False


async def test_a_fault_that_goes_on_is_never_called_over(bench: Bench, hass_storage: dict[str, Any]) -> None:
    """The days are counted from the last failure: a charge that fails every night for weeks is one alarm, since the first night."""
    shown: set[str] = set()
    await bench.start()
    for night in range(20):
        await bench.minutes(30, IDLE_CHARGE)
        shown.add(bench.issue.translation_placeholders["since"])
        bench.now += datetime.timedelta(days=1)
        if night == 10:
            await bench.start()
        await bench.watcher._check_following()
        assert bench.issue is not None
    assert len(shown) == 1
    assert False not in bench.pushed() and not bench.notifier.forget.called
    bench.now += datetime.timedelta(days=14)
    await bench.watcher._check_following()
    assert bench.issue is None and bench.found(hass_storage) == []


@pytest.mark.parametrize("change", ["sign", "old", "action", "doubt"])
async def test_a_finding_that_can_not_be_judged_any_more_is_dropped_and_not_called_over(bench: Bench, change: str, hass_storage: dict[str, Any]) -> None:
    await bench.start()
    await bench.minutes(21, IDLE_CHARGE)
    assert bench.issue is not None
    options: dict[str, Any] = {}
    if change == "sign":
        options["invert_powerwall_watt_flow_entity_id"] = not bench.watcher._sign_about["inverted"]
    elif change == "old":
        bench.now += datetime.timedelta(days=15)
    elif change == "action":
        options["unsupported_actions"] = [CHARGE]
    if change == "doubt":
        bench.watcher._unsigned = UNSIGNED
        await bench.watcher._check_following()
    else:
        await bench.start(**options)
    assert bench.issue is None and bench.pushed() == [True]
    bench.notifier.forget.assert_called_once_with("battery_not_following")
    assert "battery_not_following" not in (stored(hass_storage, bench.entry) or {})


async def test_only_the_action_that_is_not_used_any_more_is_dropped(bench: Bench, hass_storage: dict[str, Any]) -> None:
    await bench.start()
    await bench.minutes(21, IDLE_CHARGE)
    await bench.minutes(21, IDLE_SALE)
    await bench.start(unsupported_actions=[SELL])
    assert bench.found(hass_storage) == [CHARGE] and bench.issue is not None and not bench.notifier.forget.called


async def test_a_single_finding_of_the_first_format_is_read(bench: Bench, hass_storage: dict[str, Any]) -> None:
    key = store_key(bench.entry.entry_id)
    since = (bench.now - datetime.timedelta(days=2)).isoformat()
    saved = {"action": SELL, "since": since, "power": 300, "entity": BATTERY_FLOW, "inverted": build_config(MOCK_OPTIONS)["home"]["invert_powerwall_watt_flow_entity_id"]}
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": {"battery_not_following": saved}}
    await bench.start()
    assert bench.issue.translation_placeholders["power"] == "+300"
    found = bench.watcher._follow_found[SELL]
    assert found.since == found.last == datetime.datetime.fromisoformat(since)


@pytest.mark.parametrize("saved", [7, {}, {"action": "idle"}, {"action": CHARGE, "since": "x", "power": 0}, {"action": CHARGE, "since": "2026-01-01T00:00", "power": 0}, {"found": 3}, {"found": [None, {"action": SELL}]}])
async def test_a_malformed_store_is_no_finding(bench: Bench, saved: Any, hass_storage: dict[str, Any]) -> None:
    if isinstance(saved, dict):
        saved = {**saved, "entity": BATTERY_FLOW, "inverted": build_config(MOCK_OPTIONS)["home"]["invert_powerwall_watt_flow_entity_id"]}
    key = store_key(bench.entry.entry_id)
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": {"battery_not_following": saved}}
    await bench.start()
    assert bench.watcher._follow_found == {} and bench.issue is None


async def test_the_automation_must_be_on(bench: Bench) -> None:
    await bench.start()
    bench.watcher._automations = frozenset({"automation.battery"})
    for state in ("off", "unavailable"):
        bench.hass.states.async_set("automation.battery", state)
        await bench.minutes(30, IDLE_CHARGE)
        assert bench.issue is None
    bench.hass.states.async_set("automation.battery", "on")
    await bench.minutes(20, IDLE_CHARGE)
    assert bench.issue is None  # the time begins when it is switched on
    await bench.minutes(1, IDLE_CHARGE)
    assert bench.issue is not None


@pytest.mark.parametrize(("value", "judged"), [(plan(4, 1), True), (plan(4, 0), False), (plan(0, 0), False), (None, False), ("x", False)])
async def test_without_the_blueprint_the_battery_must_have_followed_before(bench: Bench, value: Any, judged: bool) -> None:
    await bench.start()
    show_plan(bench.hass, value)
    await bench.minutes(30, IDLE_CHARGE)
    assert (bench.issue is not None) is judged
    bench.watcher._automation_seen = True  # the blueprint's automation was there and is deleted
    assert bench.watcher._battery_controlled() is False


async def test_nothing_is_judged_before_the_first_check_or_after_the_stop_and_an_error_is_kept_in(bench: Bench, caplog) -> None:
    await bench.start()
    bench.watcher.checked = False
    await bench.minutes(30, IDLE_CHARGE)
    assert bench.issue is None
    bench.watcher.checked = True
    with patch.object(bench.watcher, "_following", side_effect=ValueError("boom")):
        bench.watcher._follow_tick(bench.now)
    assert "battery_not_following failed" in caplog.text
    caplog.clear()
    bench.watcher.stop()
    await bench.minutes(30, IDLE_CHARGE)
    assert bench.issue is None


async def test_the_minute_timer_runs_until_the_unload(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    watcher = loaded_entry.runtime_data.health_watcher
    assert watcher.checked
    asked: list[None] = []
    watcher._following = lambda: asked.append(None)

    async def after(minutes: int) -> None:
        async_fire_time_changed(hass, dt_util.utcnow() + minutes * MINUTE + datetime.timedelta(seconds=1))
        await hass.async_block_till_done()

    await after(1)
    assert len(asked) == 1
    await after(2)
    assert len(asked) == 2
    await async_unload_and_join(hass, loaded_entry)
    await after(3)
    assert len(asked) == 2


async def test_the_coordinator_gives_the_reading(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """The real wiring: the watcher asks the coordinator, which reads its own action and sensors."""
    coordinator = loaded_entry.runtime_data
    made = fake_coordinator(hass)
    coordinator.data["powerwall_action"] = CHARGE
    coordinator.attributes["powerwall_action"] = made.attributes["powerwall_action"]
    reading = coordinator.health_watcher._following()
    assert reading is not None and reading.action == CHARGE


@pytest.mark.parametrize("language", ["da", "de", "en", "es", "fi", "fr", "it", "nb", "nl", "pl", "sv", "uk"])
def test_the_push_names_the_action_the_power_and_the_time(language: str) -> None:
    texts = load_texts(language, None)
    filled = texts["ui.push.battery_not_following.problem"].format(prefix=PREFIX, action="ACTION", power="-800", since="SINCE", entity=BATTERY_FLOW)
    assert "ACTION" in filled and "-800 " in filled and "SINCE" in filled and "{" not in filled
    assert "{" not in texts["ui.push.battery_not_following.title"] + texts["ui.push.battery_not_following.resolved"]
    if language != "en":
        english = load_texts("en", None)
        assert all(texts[f"ui.push.battery_not_following.{key}"] != english[f"ui.push.battery_not_following.{key}"] for key in ("title", "problem", "resolved"))
