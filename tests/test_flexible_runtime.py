"""A flexible load at runtime (coordinator/flexible.py): the entities follow the plan and the clock, only real prices of the
named battery count, missing data gives no plan (off, with a reason), the run time is counted, kept and restored, and the plan
is made in the executor. The battery is a config entry in the LOADED state whose coordinator only has a real combined price
provider (no worker, no engine run)."""
from __future__ import annotations

import dataclasses
import datetime
import json
import threading
from types import SimpleNamespace

from unittest.mock import AsyncMock

import pytest

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

import custom_components.battmind as battmind_module
from custom_components.battmind.const import (
    CONF_ENTITY_PREFIX,
    CONF_FLEXIBLE_LOAD,
    DOMAIN,
    FLEXIBLE_DEFAULTS,
    OPTIONS_VERSION,
    SIGNAL_UPDATE,
    is_battery_entry,
)
from custom_components.battmind.coordinator import BattMindCoordinator
from custom_components.battmind.coordinator import flexible as flexible_module
from custom_components.battmind.diagnostics import async_get_config_entry_diagnostics
from custom_components.battmind.engine.live_values import day_hours
from custom_components.battmind.management.backup import async_export
from custom_components.battmind.prices.base import CombinedPriceProvider
from custom_components.battmind.utils.flexible import PriceSlot

from .conftest import form_defaults

TZ = "Europe/Copenhagen"
DAY = datetime.date(2026, 12, 17)


class FakePrices:
    """One price integration's rows as the combined provider reads them (naive local starts)."""

    def __init__(self, real: dict, forecast: dict | None = None, name: str = "fake") -> None:
        self.source_name = name
        self.buy_real_prices = real
        self.buy_forecast_prices = forecast or {}
        self.sell_real_prices: dict = {}
        self.sell_forecast_prices: dict = {}

    def update(self, *_args) -> None:
        """The rows are given."""


def _provider(real: dict, forecast: dict | None = None, refund: float = 0.0, *more: FakePrices) -> CombinedPriceProvider:
    providers = [FakePrices(real, forecast), *more]
    provider = CombinedPriceProvider({"prices": {"entity_ids": {}, "refund": refund}, "solar": {"production_price": -1.0}}, providers)
    provider.update_prices(None, datetime.datetime.combine(DAY, datetime.time()), None)
    return provider


def _coordinator(provider: CombinedPriceProvider | None) -> BattMindCoordinator:
    """A battery's coordinator as the runtime sees it: only its engine's price provider is read."""
    coordinator = object.__new__(BattMindCoordinator)
    coordinator.engine = SimpleNamespace(price_provider=provider)
    return coordinator


def _hourly(day: datetime.date, prices: dict[int, float], default: float = 2.0) -> dict:
    """Hourly real prices of a day (naive local), `prices` by hour of the day."""
    tz = dt_util.get_default_time_zone()
    return {hour: prices.get(hour.hour, default) for hour in day_hours(day, tz)}


def _battery(hass: HomeAssistant, provider: CombinedPriceProvider | None, entry_id: str = "battery1",
             state: ConfigEntryState = ConfigEntryState.LOADED) -> MockConfigEntry:
    """A battery entry; `state` SETUP_IN_PROGRESS is a battery that Home Assistant is still setting up (a restart sets the entries
    up side by side, so the flexible load often plans before its battery is loaded)."""
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind (bmtest)", data={CONF_ENTITY_PREFIX: "bmtest"}, entry_id=entry_id)
    entry.add_to_hass(hass)
    entry.runtime_data = _coordinator(provider)
    entry.mock_state(hass, state)
    return entry


async def _battery_loaded(hass: HomeAssistant, battery: MockConfigEntry, provider: CombinedPriceProvider | None) -> None:
    """The battery is loaded (again) and publishes its first job."""
    battery.runtime_data = _coordinator(provider)
    battery.mock_state(hass, ConfigEntryState.LOADED)
    async_dispatcher_send(hass, SIGNAL_UPDATE.format(entry_id=battery.entry_id), "current_charging_rule")
    await hass.async_block_till_done()


async def _battery_gone(hass: HomeAssistant, battery: MockConfigEntry) -> None:
    battery.mock_state(hass, ConfigEntryState.NOT_LOADED)
    await hass.async_block_till_done()


def _load(entry: MockConfigEntry):
    return entry.runtime_data


def _at(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=dt_util.get_default_time_zone())


async def _start(hass: HomeAssistant, freezer, moment: datetime.datetime, battery_id: str = "battery1", prefix: str = "pool",
                 entry_id: str | None = None, **options) -> MockConfigEntry:
    freezer.move_to(moment)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"BattMind – {prefix}",
        data={CONF_FLEXIBLE_LOAD: True, CONF_ENTITY_PREFIX: prefix},
        options={**FLEXIBLE_DEFAULTS, "name": prefix, "battery_entry_id": battery_id, **options},
        **({"entry_id": entry_id} if entry_id else {}),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _move(hass: HomeAssistant, freezer, moment: datetime.datetime) -> None:
    freezer.move_to(moment)
    async_fire_time_changed(hass, moment)
    await hass.async_block_till_done()


def _run_now(hass: HomeAssistant, prefix: str = "pool"):
    state = hass.states.get(f"binary_sensor.{prefix}_run_now")
    assert state is not None
    return state


def _stored(hass_storage: dict, entry: MockConfigEntry) -> dict | None:
    stored = hass_storage.get(f"{DOMAIN}.{entry.entry_id}.flexible")
    return None if stored is None else stored["data"]


@pytest.fixture(autouse=True)
async def copenhagen(hass: HomeAssistant) -> None:
    """Danish time, and BattMind's component set up before the fake battery entry exists (a component set up later would set up
    every entry of the domain, the fake battery too)."""
    await hass.config.async_set_time_zone(TZ)
    assert await async_setup_component(hass, DOMAIN, {})
    yield
    # the fake batteries were never set up: nothing to unload at the end
    for entry in hass.config_entries.async_entries(DOMAIN):
        if is_battery_entry(entry) and entry.state is ConfigEntryState.LOADED:
            entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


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
    monkeypatch.setattr(flexible_module, "_utcnow", lambda: clock["now"])
    real_plan = flexible_module.plan_flexible

    def plan(when, slots, *args, **kwargs):
        if slots:  # the first plan takes three minutes (a busy executor); the switch is still not known
            clock["now"] = dt_util.as_utc(now + datetime.timedelta(minutes=3))
        return real_plan(when, slots, *args, **kwargs)

    monkeypatch.setattr(flexible_module, "plan_flexible", plan)
    _battery(hass, _provider(_hourly(DAY, {20: 0.2})))
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=2, running_entity_id="switch.pump")
    assert _load(entry).running and _load(entry).done_seconds == 600.0
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    assert _load(entry).done_seconds == 600.0 and _load(entry).starts_used == 1
    assert _load(entry).running_since == dt_util.as_utc(now - datetime.timedelta(minutes=10))  # the same block, the same lock


async def test_a_plan_made_while_the_hold_ended_is_not_used(hass: HomeAssistant, freezer, monkeypatch) -> None:
    clock = {"now": dt_util.as_utc(_at(DAY, 9, 30))}
    monkeypatch.setattr(flexible_module, "_utcnow", lambda: clock["now"])
    real_plan = flexible_module.plan_flexible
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

    monkeypatch.setattr(flexible_module, "plan_flexible", plan)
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
    real_plan = flexible_module.plan_flexible
    failing = {"on": False}

    def plan(now, slots, *args, **kwargs):
        if failing["on"] and slots:
            raise RuntimeError("boom")
        return real_plan(now, slots, *args, **kwargs)

    monkeypatch.setattr(flexible_module, "plan_flexible", plan)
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
    real_plan = flexible_module.plan_flexible

    def plan(*args, **kwargs):
        threads.append(threading.get_ident())
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(flexible_module, "plan_flexible", plan)
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 0, 30))
    assert threads and loop_thread not in threads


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


def _store_data(hass_storage: dict, entry_id: str, **data) -> None:
    hass_storage[f"{DOMAIN}.{entry_id}.flexible"] = {"version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry_id}.flexible", "data": data}


def _utc_iso(moment: datetime.datetime) -> str:
    return dt_util.as_utc(moment).isoformat()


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
# Daylight saving days
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("day", [datetime.date(2026, 10, 25), datetime.date(2027, 3, 28)])
async def test_a_daylight_saving_day_is_planned(hass: HomeAssistant, freezer, day: datetime.date) -> None:
    _battery(hass, _provider(_hourly(day, {1: 0.3, 2: 0.1, 3: 0.2, 5: 0.25})))
    await _start(hass, freezer, _at(day, 0, 30), hours=3)
    state = _run_now(hass)
    assert state.attributes["status"] == "planned" and state.attributes["planned_hours"] == 3.0
    assert float(hass.states.get("sensor.pool_remaining").state) == 3.0
    first = datetime.datetime.fromisoformat(state.attributes["runs"][0][0])
    await _move(hass, freezer, first)
    assert _run_now(hass).state == "on"


def _quarters(day: datetime.date, cheap: set[datetime.time], price: float = 3.0) -> dict:
    """Real 15-minute prices of a local day, one key per wall-clock quarter (the repeated autumn hour is one key per quarter, the
    missing spring hour has none), 0.1 in the `cheap` quarters."""
    tz = dt_util.get_default_time_zone()
    moment = datetime.datetime.combine(day, datetime.time(), tzinfo=tz).astimezone(datetime.UTC)
    end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(), tzinfo=tz).astimezone(datetime.UTC)
    prices = {}
    while moment < end:
        local = moment.astimezone(tz).replace(tzinfo=None)
        prices.setdefault(local, 0.1 if local.time() in cheap else price)
        moment += datetime.timedelta(minutes=15)
    return prices


def _utc(*args: int) -> datetime.datetime:
    return datetime.datetime(*args, tzinfo=datetime.UTC)


@pytest.mark.parametrize(
    ("start_utc", "cheap", "hours", "runs", "next_start", "next_change", "on_utc", "between", "off_utc"),
    [
        # the first pass of the repeated autumn hour (02:10 CEST): the run of the quarters 02:30 and 02:45 runs in the first
        # pass and ends when the wall clock goes back (01:00 UTC = 03:00 CEST = 02:00 CET: the end is the first pass's 03:00 CEST)
        (_utc(2026, 10, 25, 0, 10), {datetime.time(2, 30), datetime.time(2, 45)}, 0.5,
         [["2026-10-25T02:30+02:00", "2026-10-25T02:00+01:00"]], "2026-10-25T00:30:00+00:00", "2026-10-25T02:30+02:00",
         _utc(2026, 10, 25, 0, 30), [], _utc(2026, 10, 25, 1, 0)),
        # the second pass (02:10 CET): the same quarters lie in the second pass; the next start and change are the later of the
        # two UTC times of their wall-clock time, and so are the runs (each edge with the offset of the pass it lies in)
        (_utc(2026, 10, 25, 1, 10), {datetime.time(2, 30), datetime.time(2, 45)}, 0.5,
         [["2026-10-25T02:30+01:00", "2026-10-25T03:00+01:00"]], "2026-10-25T01:30:00+00:00", "2026-10-25T02:30+01:00",
         _utc(2026, 10, 25, 1, 30), [], _utc(2026, 10, 25, 2, 0)),
        # the missing spring hour is no time: one block 01:30-03:30 that lasts one real hour, on over the jump
        (_utc(2027, 3, 28, 0, 10), {datetime.time(1, 30), datetime.time(1, 45), datetime.time(3, 0), datetime.time(3, 15)}, 1.0,
         [["2027-03-28T01:30+01:00", "2027-03-28T03:30+02:00"]], "2027-03-28T00:30:00+00:00", "2027-03-28T01:30+01:00",
         _utc(2027, 3, 28, 0, 30), [_utc(2027, 3, 28, 1, 0)], _utc(2027, 3, 28, 1, 30)),
    ],
)
async def test_daylight_saving_edges_follow_real_time(hass: HomeAssistant, freezer, monkeypatch, start_utc, cheap, hours, runs,
                                                       next_start, next_change, on_utc, between, off_utc) -> None:
    timers: list[tuple[datetime.datetime, datetime.datetime]] = []
    track = flexible_module.async_track_point_in_utc_time

    def recording(hass_, action, when):
        timers.append((flexible_module._utcnow(), when))
        return track(hass_, action, when)

    monkeypatch.setattr(flexible_module, "async_track_point_in_utc_time", recording)
    day = dt_util.as_local(start_utc).date()
    _battery(hass, _provider(_quarters(day, cheap)))
    await _start(hass, freezer, start_utc, contiguous=True, hours=hours)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "planned" and state.attributes["runs"] == runs
    assert hass.states.get("sensor.pool_next_start").state == next_start
    assert state.attributes["next_change"] == next_change
    assert timers and timers[-1][1] == on_utc  # the timer waits for the start of the run in real time
    after_on = len(timers)
    await _move(hass, freezer, on_utc)
    assert _run_now(hass).state == "on"
    for moment in between:
        await _move(hass, freezer, moment)
        assert _run_now(hass).state == "on"
    await _move(hass, freezer, off_utc)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "done"
    assert state.attributes["done_hours"] == hours  # real time, through UTC
    # the run ended by a timer at its real end (not by the next refresh), and every timer waits for a real moment: none is
    # set again one second later (a timer in the past)
    assert off_utc in [when for _now, when in timers[after_on:]]
    assert all(when - now > datetime.timedelta(seconds=1) for now, when in timers)


def _record_on(hass: HomeAssistant, entity_id: str = "binary_sensor.pool_run_now") -> list[tuple[datetime.datetime, str]]:
    """(UTC time, state) of every change of the state (not of the attributes)."""
    changes: list[tuple[datetime.datetime, str]] = []

    @callback
    def changed(event) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if event.data["entity_id"] == entity_id and new is not None and (old is None or old.state != new.state):
            changes.append((flexible_module._utcnow(), new.state))

    hass.bus.async_listen(EVENT_STATE_CHANGED, changed)
    return changes


async def test_a_window_that_ends_in_the_repeated_autumn_hour_is_not_run_again(hass: HomeAssistant, freezer) -> None:
    # 22:00-02:30 ends at the first 02:30 (00:30 UTC); in the second pass the wall clock shows 02:00-02:30 again, which must
    # not take the runtime back to that instance (its counters reset and its run made a second time)
    day = datetime.date(2026, 10, 25)
    cheap = {datetime.time(2, 0), datetime.time(2, 15)}
    _battery(hass, _provider({**_quarters(day - datetime.timedelta(days=1), set()), **_quarters(day, cheap)}))
    changes = _record_on(hass)
    entry = await _start(hass, freezer, _utc(2026, 10, 24, 20, 30), hours=0.5, window_start="22:00", window_end="02:30")
    state = _run_now(hass)
    assert state.attributes["runs"] == [["2026-10-25T02:00+02:00", "2026-10-25T02:30+02:00"]]
    assert state.attributes["window_end"] == "2026-10-25T02:30+02:00"
    for minute in (0, 15, 29, 30, 45, 60, 65, 75, 90, 105, 120):
        await _move(hass, freezer, _utc(2026, 10, 25, 0, 0) + datetime.timedelta(minutes=minute))
    assert [(moment, value) for moment, value in changes if value == "on"] == [(_utc(2026, 10, 25, 0, 0), "on")]
    assert (_utc(2026, 10, 25, 0, 30), "off") in changes
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["window_start"] == "2026-10-25T22:00+01:00"
    assert state.attributes["done_hours"] == 0.0 and state.attributes["starts_used"] == 0
    assert _load(entry).window_start == datetime.datetime(2026, 10, 25, 22, 0)


async def test_a_window_that_starts_in_the_repeated_autumn_hour_keeps_its_block(hass: HomeAssistant, freezer) -> None:
    # 02:30-06:00 starts at the first 02:30 (00:30 UTC). In the second pass the wall clock (02:00-02:30) is before the wall-clock
    # start, but the window has really begun: the block and its lock go on, it is no new start, and its time is real time
    day = datetime.date(2026, 10, 25)
    cheap = {datetime.time(2, 30), datetime.time(2, 45), datetime.time(3, 0), datetime.time(3, 15)}
    _battery(hass, _provider(_quarters(day, cheap)))
    changes = _record_on(hass)
    await _start(hass, freezer, _utc(2026, 10, 25, 0, 10), hours=1, contiguous=True, min_run_minutes=60,
                 window_start="02:30", window_end="06:00")
    # the plan made now ends the run at the wall clock going back (01:00 UTC): the plan is made again there, with the lock that is left
    assert _run_now(hass).attributes["runs"] == [["2026-10-25T02:30+02:00", "2026-10-25T02:00+01:00"]]
    for minute in (30, 45, 60, 61, 75, 89, 90, 120, 150, 180):
        await _move(hass, freezer, _utc(2026, 10, 25, 0, 0) + datetime.timedelta(minutes=minute))
        if minute < 90:
            assert _run_now(hass).state == "on", minute
    assert changes == [(_utc(2026, 10, 25, 0, 10), "off"), (_utc(2026, 10, 25, 0, 30), "on"), (_utc(2026, 10, 25, 1, 30), "off")]
    state = _run_now(hass)
    assert state.attributes["done_hours"] == 1.0 and state.attributes["starts_used"] == 1 and state.attributes["status"] == "done"
    assert state.attributes["window_start"] == "2026-10-25T02:30+02:00"


async def test_the_second_pass_of_the_repeated_hour_inside_the_window_has_its_prices(hass: HomeAssistant, freezer) -> None:
    # 02:30-06:00 began at the first 02:30; at 02:10 CET (the second pass) the quarters 02:00 and 02:15 are inside the window in
    # real time and have their prices: no 'waiting for prices', and the cheap one now is used
    day = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_quarters(day, {datetime.time(2, 15)})))
    await _start(hass, freezer, _utc(2026, 10, 25, 1, 10), hours=0.25, window_start="02:30", window_end="06:00")
    state = _run_now(hass)
    assert state.attributes["status"] == "planned" and state.attributes["reason"] is None
    assert state.attributes["runs"] == [["2026-10-25T02:15+01:00", "2026-10-25T02:30+01:00"]]


async def test_a_whole_day_window_from_the_repeated_autumn_hour_does_not_go_back(hass: HomeAssistant, freezer, hass_storage) -> None:
    hass.states.async_set("switch.pump", "off")
    day = datetime.date(2026, 10, 25)
    _battery(hass, _provider({**_quarters(day, set()), **_quarters(day + datetime.timedelta(days=1), set())}))
    entry = await _start(hass, freezer, _utc(2026, 10, 25, 0, 40), hours=2, running_entity_id="switch.pump",
                         window_start="02:30", window_end="02:30")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    for minute in (50, 60, 70):  # 02:50 CEST, then 02:00 and 02:10 CET: the second pass
        await _move(hass, freezer, _utc(2026, 10, 25, 0, 0) + datetime.timedelta(minutes=minute))
    state = _run_now(hass)
    assert state.attributes["window_start"] == "2026-10-25T02:30+02:00"
    assert state.attributes["done_hours"] == 0.5 and state.attributes["starts_used"] == 1
    assert _stored(hass_storage, entry)["window_start"] == "2026-10-25T00:30:00+00:00"


async def test_a_whole_day_window_from_the_missing_spring_hour_starts_at_the_jump(hass: HomeAssistant, freezer, monkeypatch) -> None:
    timers: list[datetime.datetime] = []
    track = flexible_module.async_track_point_in_utc_time

    def recording(hass_, action, when):
        timers.append(when)
        return track(hass_, action, when)

    monkeypatch.setattr(flexible_module, "async_track_point_in_utc_time", recording)
    hass.states.async_set("switch.pump", "off")
    day = datetime.date(2027, 3, 28)
    _battery(hass, _provider({**_quarters(day, set()), **_quarters(day + datetime.timedelta(days=1), set())}))
    entry = await _start(hass, freezer, _utc(2027, 3, 28, 0, 40), hours=2, running_entity_id="switch.pump",
                         window_start="02:30", window_end="02:30")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    # 02:30 does not exist that day: the instance of the 27th ends, and the one of the 28th begins, at the jump (01:00 UTC)
    assert _run_now(hass).attributes["window_end"] == "2027-03-28T03:00+02:00"
    assert _utc(2027, 3, 28, 1, 0) in timers
    await _move(hass, freezer, _utc(2027, 3, 28, 1, 0))
    state = _run_now(hass)
    assert state.attributes["window_start"] == "2027-03-28T03:00+02:00" and state.attributes["window_end"] == "2027-03-29T02:30+02:00"
    await _move(hass, freezer, _utc(2027, 3, 28, 1, 20))
    state = _run_now(hass)
    assert state.attributes["done_hours"] == pytest.approx(20 / 60, abs=0.01) and state.attributes["starts_used"] == 1
    assert _load(entry)._real_start == _utc(2027, 3, 28, 1, 0)


async def test_a_window_that_ends_in_the_missing_spring_hour_ends_at_the_jump(hass: HomeAssistant, freezer, hass_storage) -> None:
    hass.states.async_set("switch.pump", "off")
    day = datetime.date(2027, 3, 28)
    _battery(hass, _provider({**_quarters(day - datetime.timedelta(days=1), set()), **_quarters(day, set())}))
    entry = await _start(hass, freezer, _utc(2027, 3, 27, 23, 40), hours=3, running_entity_id="switch.pump",
                         window_start="22:00", window_end="02:30")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    await _move(hass, freezer, _utc(2027, 3, 28, 0, 50))
    assert _run_now(hass).attributes["done_hours"] == pytest.approx(70 / 60, abs=0.01)
    await _move(hass, freezer, _utc(2027, 3, 28, 1, 0))  # the jump: the window is over (not at 03:30)
    state = _run_now(hass)
    assert state.attributes["window_start"] == "2027-03-28T22:00+02:00" and state.attributes["done_hours"] == 0.0
    assert _stored(hass_storage, entry)["window_start"] == "2027-03-28T20:00:00+00:00"


async def test_an_autumn_lock_started_at_the_change_holds_for_its_real_length(hass: HomeAssistant, freezer) -> None:
    # 02:00 CEST at the autumn change with a 90 minute min run time: the lock ends at 01:30 UTC (02:30 CET). The wall clock goes back
    # at 01:00 UTC (the plan is made again there); the sensor stays on until the lock is really over
    day = datetime.date(2026, 10, 25)
    hass.states.async_set("switch.pump", "on")
    changes = _record_on(hass)
    _battery(hass, _provider(_quarters(day, set())))
    await _start(hass, freezer, _utc(2026, 10, 25, 0, 0), hours=0.5, min_run_minutes=90, running_entity_id="switch.pump")
    # the plan made at the start runs the lock to the end of the first pass (the naive 03:00, the end of the first pass; the runtime plans again at 01:00 UTC)
    assert _run_now(hass).attributes["runs"] == [["2026-10-25T02:00+02:00", "2026-10-25T03:00+01:00"]]
    for moment, expected in [((0, 0), "on"), ((0, 30), "on"), ((0, 59), "on"), ((1, 0), "on"), ((1, 29), "on"), ((1, 30), "off")]:
        await _move(hass, freezer, _utc(2026, 10, 25, *moment))
        assert _run_now(hass).state == expected, moment
    # the sensor is on from the start to the real end of the lock, with no switch-off before it (the entity's first state is off)
    assert changes == [(_utc(2026, 10, 25, 0, 0), "off"), (_utc(2026, 10, 25, 0, 0), "on"), (_utc(2026, 10, 25, 1, 30), "off")]


async def test_an_autumn_lock_started_before_the_change_holds_for_its_real_length(hass: HomeAssistant, freezer) -> None:
    # 01:30 CEST (23:30 UTC) with a 120 minute min run time: the lock ends at 01:30 UTC (02:30 CET), across the wall clock going back
    day = datetime.date(2026, 10, 25)
    hass.states.async_set("switch.pump", "on")
    changes = _record_on(hass)
    _battery(hass, _provider(_quarters(day, set())))
    await _start(hass, freezer, _utc(2026, 10, 24, 23, 30), hours=0.5, min_run_minutes=120, running_entity_id="switch.pump")
    assert _run_now(hass).attributes["runs"] == [["2026-10-25T01:30+02:00", "2026-10-25T03:00+01:00"]]
    for moment, expected in [((2026, 10, 24, 23, 30), "on"), ((2026, 10, 25, 0, 30), "on"), ((2026, 10, 25, 1, 0), "on"),
                             ((2026, 10, 25, 1, 29), "on"), ((2026, 10, 25, 1, 30), "off")]:
        await _move(hass, freezer, _utc(*moment))
        assert _run_now(hass).state == expected, moment
    assert changes == [(_utc(2026, 10, 24, 23, 30), "off"), (_utc(2026, 10, 24, 23, 30), "on"), (_utc(2026, 10, 25, 1, 30), "off")]


async def test_a_window_that_ends_in_the_missing_spring_hour_is_planned_in_full(hass: HomeAssistant, freezer) -> None:
    # 22:00-02:30 on the spring change day: 02:00-02:30 does not exist, so the window holds four real hours. A one hour need with
    # every price known is planned (not waiting for prices), and it is done at its real end
    day = datetime.date(2027, 3, 28)
    _battery(hass, _provider({**_quarters(day - datetime.timedelta(days=1), set()), **_quarters(day, set())}))
    await _start(hass, freezer, _utc(2027, 3, 27, 21, 0), hours=1, window_start="22:00", window_end="02:30")
    state = _run_now(hass)
    assert state.attributes["status"] == "planned" and state.attributes["reason"] is None
    runs = [(datetime.datetime.fromisoformat(begin), datetime.datetime.fromisoformat(end)) for begin, end in state.attributes["runs"]]
    assert sum((end - begin for begin, end in runs), datetime.timedelta()) == datetime.timedelta(hours=1)
    await _move(hass, freezer, runs[-1][1].astimezone(datetime.UTC))
    state = _run_now(hass)
    assert state.attributes["status"] == "done" and state.attributes["done_hours"] == 1.0


async def test_a_run_after_the_autumn_change_keeps_its_start_in_real_time(hass: HomeAssistant, freezer) -> None:
    # the start (04:00 CET, 03:00 UTC) lies after the change at 01:00 UTC, which is not the start: only a run's end can be cut by it
    day = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_quarters(day, {datetime.time(4, 0), datetime.time(4, 15), datetime.time(4, 30), datetime.time(4, 45)})))
    await _start(hass, freezer, _utc(2026, 10, 24, 22, 30), hours=1)
    assert _run_now(hass).attributes["runs"] == [["2026-10-25T04:00+01:00", "2026-10-25T05:00+01:00"]]
    assert _run_now(hass).attributes["next_change"] == "2026-10-25T04:00+01:00"
    assert hass.states.get("sensor.pool_next_start").state == "2026-10-25T03:00:00+00:00"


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
    real_plan = flexible_module.plan_flexible
    entered, release = threading.Event(), threading.Event()
    blocking = {"on": False}

    def plan(*args, **kwargs):
        if blocking["on"]:
            entered.set()
            release.wait(10)
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(flexible_module, "plan_flexible", plan)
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
    real_plan = flexible_module.plan_flexible
    calls: list[tuple] = []
    clock = {"now": dt_util.as_utc(_at(DAY, 7, 59))}
    monkeypatch.setattr(flexible_module, "_utcnow", lambda: clock["now"])

    def plan(now, slots, *args, **kwargs):
        if slots:  # not the plan without prices shown meanwhile
            calls.append(kwargs["window"])
        if len(calls) == 1:  # the window ends while the first plan is made: that plan is of the window that is over
            clock["now"] = dt_util.as_utc(_at(DAY, 8, 1))
        return real_plan(now, slots, *args, **kwargs)

    monkeypatch.setattr(flexible_module, "plan_flexible", plan)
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
    real_plan = flexible_module.plan_flexible
    calls = {"n": 0}

    def plan(now, slots, settings, state, **kwargs):
        calls["n"] += 1
        result = real_plan(now, slots, settings, state, **kwargs)
        if calls["n"] % 2:  # every other plan runs now, the next one not: each is a start or a stop
            return dataclasses.replace(result, runs=((now, now + datetime.timedelta(hours=1)),))
        return dataclasses.replace(result, runs=())

    monkeypatch.setattr(flexible_module, "plan_flexible", plan)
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


# --------------------------------------------------------------------------- #
# The planned cost and energy of the remaining runs (power_kw, utils/flexible_power.py)
# --------------------------------------------------------------------------- #


async def test_without_a_power_the_entities_and_their_attributes_are_the_same_as_before(hass: HomeAssistant, freezer) -> None:
    """Characterisation: an entry without power_kw has exactly the three entities it had before the power was added, and the planning switch."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2)
    entity_ids = {item.entity_id for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert entity_ids == {"sensor.pool_next_start", "sensor.pool_remaining", "binary_sensor.pool_run_now", "switch.pool_planning"}
    assert hass.states.get("sensor.pool_planned_cost") is None and hass.states.get("sensor.pool_planned_energy") is None
    assert set(hass.states.get("sensor.pool_remaining").attributes) == {"friendly_name", "unit_of_measurement", "device_class"}
    assert set(hass.states.get("sensor.pool_next_start").attributes) == {"friendly_name", "device_class", "next_end"}


async def test_with_a_power_the_planned_cost_and_energy_of_the_remaining_runs_are_shown(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    cost = hass.states.get("sensor.pool_planned_cost")
    energy = hass.states.get("sensor.pool_planned_energy")
    assert cost.attributes["device_class"] == "monetary" and cost.attributes["unit_of_measurement"] == hass.config.currency
    assert energy.attributes["device_class"] == "energy" and energy.attributes["unit_of_measurement"] == "kWh"
    assert "state_class" not in cost.attributes and "state_class" not in energy.attributes  # not a meter for the Energy dashboard
    assert float(cost.state) == pytest.approx(0.75) and float(energy.state) == pytest.approx(3.0)  # 1.5 kW x (0.2 + 0.3), 2 h
    await _move(hass, freezer, _at(DAY, 3))  # the run starts at 03:00
    assert _run_now(hass).state == "on"
    # 03:30: half an hour at 0.2 and an hour at 0.3 are left, 1.5 kW: the figures count from now, the minute refresh shows them
    await _move(hass, freezer, _at(DAY, 3, 30))
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(2.25)
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(1.5 * (0.5 * 0.2 + 1.0 * 0.3))


async def test_the_planned_figures_follow_the_real_time_of_a_run_through_the_repeated_autumn_hour(hass: HomeAssistant, freezer) -> None:
    """Literal figures, not derived from runs_real(). On 2026-10-25 the repeated hour 02:00-03:00 has one price (0.1), the others
    1.0. The planner's run is 00:00 to 03:00 (wall clock) and lasts 4 real hours: 00:00-02:00 CEST (1.0 + 1.0), 02:00-03:00 CEST
    and 02:00-03:00 CET (0.1 + 0.1). At 1 kW: cost 2.2, energy 4.0 kWh. cost_index counts the repeated hour once (2.1): the known
    difference of the planner, not an error."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_hourly(autumn, {2: 0.1}, default=1.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 0), hours=3, power_kw=1.0)
    load = _load(entry)
    assert load.plan.runs == ((datetime.datetime(2026, 10, 25, 0, 0), datetime.datetime(2026, 10, 25, 3, 0)),)
    assert load.plan.cost_index == pytest.approx(2.1)
    cost, energy = load.planned_remaining(dt_util.utcnow())
    assert cost == pytest.approx(2.2) and energy == pytest.approx(4.0)
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(2.2)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(4.0)


async def test_KNOWN_LIMITATION_the_sensors_count_the_repeated_hour_in_real_time_while_the_planner_counts_it_once(hass, freezer) -> None:
    """KNOWN LIMITATION (kept on purpose, see docs/flexible-load.md). The planner's own figures (cost_index, planned_seconds, the
    choice of runs) count a priced repeated hour once. The sensors planned_cost and planned_energy are computed from the runs in
    real time and count both passes. On 2026-10-25, 02:00 costs 0.33 in both passes, the other hours 1.0. A 3 h need over the
    default window (the same shape as the 2.1 test above) takes the cheapest three clock hours: 00:00, 01:00 and 02:00, which is
    four real hours. cost_index 2.33 and planned 10800 s are the planner's own figures. The sensors show the real cost
    1 + 1 + 0.33 + 0.33 = 2.66 and the energy 4.0 kWh at 1 kW. The correct planner values would be 14400 s and 2.65 (0.325 per hour, not rounded)."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_hourly(autumn, {2: 0.33}, default=1.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 0), hours=3, power_kw=1.0)
    load = _load(entry)
    assert load.plan.cost_index == pytest.approx(2.33)  # the planner's own figure (prices and cost rounded to 2 decimals here)
    assert load.plan.planned_seconds == 10800
    cost, energy = load.planned_remaining(dt_util.utcnow())
    assert cost == pytest.approx(2.66) and energy == pytest.approx(4.0)
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(2.66)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(4.0)


async def test_clearing_the_power_removes_the_planned_entities_from_the_registry(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_planned_cost")
    options = {key: value for key, value in entry.options.items() if key != "power_kw"}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_planned_cost") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_planned_energy") is None
    assert hass.states.get("sensor.pool_planned_cost") is None and hass.states.get("sensor.pool_planned_energy") is None
    assert "power_kw" not in entry.options


async def test_without_a_plan_the_planned_cost_and_energy_are_unknown(hass: HomeAssistant, freezer) -> None:
    """Guard: no plan (the battery is missing) with a power: both figures are unknown, never 0."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 0, 30), battery_id="gone", power_kw=1.5)
    state = _run_now(hass)
    assert state.attributes["status"] == "no_prices" and state.attributes["reason"] == "no_battery"
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


def _prices_by_hour(day: datetime.date, prices: dict[int, float]) -> dict:
    """Real prices by hour of a day (naive local) for the hours given only: nothing else is priced."""
    return {datetime.datetime.combine(day, datetime.time(hour)): price for hour, price in prices.items()}


def _quarter_prices(day: datetime.date, cheap: dict[tuple[int, int], float], default: float) -> dict:
    """Quarter-hour real prices of hours 0 to 5 of a day (naive local): `cheap` by (hour, minute), `default` for the others."""
    return {
        datetime.datetime.combine(day, datetime.time(hour, minute)): cheap.get((hour, minute), default)
        for hour in range(6)
        for minute in (0, 15, 30, 45)
    }


async def test_an_insufficient_window_with_unpriced_time_after_its_last_price_gives_no_figures(hass: HomeAssistant, freezer) -> None:
    """Fail first: the plan covers the known prices only (until 03:00, the window ends at 06:00). Its figures would be too low, so
    they are unknown until the rest of the prices come."""
    _battery(hass, _provider(_prices_by_hour(DAY, {0: 0.1, 1: 0.1, 2: 0.1})))
    await _start(hass, freezer, _at(DAY, 1, 0), hours=6, power_kw=1.5, window_start="00:00", window_end="06:00")
    state = _run_now(hass)
    assert state.attributes["status"] == "insufficient_window" and state.attributes["known_until"] == "2026-12-17T03:00+01:00"
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_an_insufficient_window_priced_to_its_end_keeps_its_figures(hass: HomeAssistant, freezer) -> None:
    """Guard: every hour of the window is priced, so the plan's runs are the whole truth: 1.5 kW x 3 h x 0.1 = 0.45, 4.5 kWh."""
    _battery(hass, _provider(_prices_by_hour(DAY, {0: 0.1, 1: 0.1, 2: 0.1})))
    await _start(hass, freezer, _at(DAY, 0, 0), hours=4, power_kw=1.5, window_start="00:00", window_end="03:00", contiguous=True)
    state = _run_now(hass)
    assert state.attributes["status"] == "insufficient_window" and state.attributes["known_until"] == "2026-12-17T03:00+01:00"
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(0.45)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(4.5)


async def test_waiting_for_a_window_without_prices_gives_no_figures(hass: HomeAssistant, freezer) -> None:
    """Guard: outside the window, the next window has no price yet: status waiting, and nothing is counted as 0."""
    _battery(hass, _provider(_prices_by_hour(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=0.5, power_kw=1.5, window_start="10:00", window_end="11:00")
    assert _run_now(hass).attributes["status"] == "waiting"
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_a_run_cut_by_the_autumn_change_gives_no_figures_until_the_plan_is_made_again(hass: HomeAssistant, freezer) -> None:
    """Fail first, with the planner's own run: on 2026-10-25 a one-hour run from 02:15 (wall clock, 15-minute prices) is cut at the
    change (03:00 CEST = 02:00 CET), so its real end is not known yet. The figures used to stop at the change (0.3 and 0.75 h), so
    they are unknown now."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_quarter_prices(autumn, {(2, 30): 0.1, (2, 45): 0.1, (3, 0): 0.1}, 1.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 0), hours=1, power_kw=1.0, window_start="00:00", window_end="06:00",
                         contiguous=True)
    assert _load(entry).plan.runs == ((datetime.datetime(2026, 10, 25, 2, 15), datetime.datetime(2026, 10, 25, 3, 15)),)
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_an_autumn_run_across_the_change_gets_its_real_figures(hass: HomeAssistant, freezer) -> None:
    """Guard with fixed figures, not from runs_real(). The run 01:30-03:30 (wall clock) is not cut: the wall clock after the change
    (02:00) lies in it. Real time: 01:30-02:00 CEST at 0.1 (0.5 h), 02:00-03:00 CEST and 02:00-03:00 CET at 0.2 (2 h), 03:00-03:30
    CET at 0.3 (0.5 h). That is 3 h: cost 0.05 + 0.4 + 0.15 = 0.6 at 1 kW, energy 3.0 kWh."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_hourly(autumn, {}, default=2.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 30), hours=1, power_kw=1.0)
    load = _load(entry)
    load._plan_slots = [
        PriceSlot(datetime.datetime.combine(autumn, datetime.time(hour)), datetime.datetime.combine(autumn, datetime.time(hour + 1)), price)
        for hour, price in ((1, 0.1), (2, 0.2), (3, 0.3))
    ]
    load.plan = dataclasses.replace(
        load.plan,
        runs=((datetime.datetime.combine(autumn, datetime.time(1, 30)), datetime.datetime.combine(autumn, datetime.time(3, 30))),),
        status="planned",
        mandatory_only=False,
    )
    cost, energy = load.planned_remaining(dt_util.utcnow())
    assert cost == pytest.approx(0.6) and energy == pytest.approx(3.0)


async def test_the_planned_cost_has_the_currency_of_the_battery_prices(hass: HomeAssistant, freezer) -> None:
    """Fail first: a battery whose price sensor says DKK/kWh gives DKK, not the Home Assistant currency (EUR by default)."""
    battery = _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    hass.states.async_set("sensor.spot_buy", "1.2", {"unit_of_measurement": "kr/kWh"})
    assert hass.config_entries.async_update_entry(battery, options={"energidataservice_buy_entity_id": "sensor.spot_buy"})
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    assert hass.states.get("sensor.pool_planned_cost").attributes["unit_of_measurement"] == "DKK"


async def test_without_a_price_sensor_unit_the_home_currency_is_the_unit(hass: HomeAssistant, freezer) -> None:
    """Guard: no price sensor says its currency, so the Home Assistant currency is used (it is not guessed from the prices)."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    assert hass.states.get("sensor.pool_planned_cost").attributes["unit_of_measurement"] == hass.config.currency


async def test_a_power_added_in_the_options_makes_the_planned_entities(hass: HomeAssistant, freezer) -> None:
    """Guard: an entry without a power gets the two sensors once a power is set in Configure (the entry reloads)."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2)
    assert hass.states.get("sensor.pool_planned_cost") is None
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "power_kw": 1.5})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(0.75)  # 1.5 kW x (0.2 + 0.3)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(3.0)


async def test_an_insufficient_window_with_a_missing_hour_inside_it_gives_no_figures(hass: HomeAssistant, freezer) -> None:
    """Fail first: prices for 00-02 and 03-06, the hour 02-03 has none, 7 h needed in a 6 h window. The known prices reach the
    window end, so only a check of the real time left (not of the last price) finds the unpriced hour: unknown."""
    _battery(hass, _provider(_prices_by_hour(DAY, {0: 0.1, 1: 0.1, 3: 0.1, 4: 0.1, 5: 0.1})))
    await _start(hass, freezer, _at(DAY, 0, 0), hours=7, power_kw=1.5, window_start="00:00", window_end="06:00")
    assert _run_now(hass).attributes["status"] == "insufficient_window"
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_a_done_plan_with_prices_and_nothing_left_gives_zero_and_without_prices_unknown(hass: HomeAssistant, freezer) -> None:
    """Guard for the decision on a done plan: with price data and no run left, nothing remains to pay: 0. Without any price data
    (no slots), a done plan is unknown, never a favourable 0."""
    _battery(hass, _provider(_prices_by_hour(DAY, {3: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    load = _load(entry)
    load.plan = dataclasses.replace(load.plan, status="done", runs=(), mandatory_only=False)
    load._plan_slots = [PriceSlot(datetime.datetime.combine(DAY, datetime.time(3)), datetime.datetime.combine(DAY, datetime.time(4)), 0.2)]
    assert load.planned_remaining(dt_util.utcnow()) == (0.0, 0.0)
    load._plan_slots = []
    assert load.planned_remaining(dt_util.utcnow()) == (None, None)


async def test_a_fully_priced_window_that_starts_after_now_gives_its_figures(hass: HomeAssistant, freezer) -> None:
    """Fail first: the window 01:00-03:00 is priced, the time before it (00:30-01:00) is not. Its insufficient plan has nothing in
    it, so the figures are 0 for the window, not unknown because of the time before it."""
    _battery(hass, _provider(_prices_by_hour(DAY, {1: 0.1, 2: 0.1})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5, window_start="01:00", window_end="03:00", min_run_minutes=180)
    assert _run_now(hass).attributes["status"] == "insufficient_window"
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(0.0)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(0.0)


async def test_a_cut_run_gets_its_figures_again_once_the_plan_is_made_at_the_change(hass: HomeAssistant, freezer) -> None:
    """Guard for the 02:15 scenario of 2026-10-25: the plan made at 00:00 cuts the run at the change, so the figures are unknown.
    At 01:05 UTC (after the change) the plan is made again in the second pass: the run 02:15-03:15 CET at 1 kW is 0.25 h at 1.0,
    then 0.5 h and 0.25 h at 0.1 (the prices are 0.1 from 02:30 to 03:15): 0.325 and 1.0 kWh."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_quarter_prices(autumn, {(2, 30): 0.1, (2, 45): 0.1, (3, 0): 0.1}, 1.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 0), hours=1, power_kw=1.0, window_start="00:00", window_end="06:00",
                         contiguous=True)
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    await _move(hass, freezer, datetime.datetime(2026, 10, 25, 1, 5, tzinfo=datetime.timezone.utc))
    assert _load(entry).plan.runs == ((datetime.datetime(2026, 10, 25, 2, 15), datetime.datetime(2026, 10, 25, 3, 15)),)
    assert _load(entry).planned_remaining(dt_util.utcnow())[0] == pytest.approx(0.325)  # exact, before the display rounding
    assert hass.states.get("sensor.pool_planned_cost").state == "0.32"  # shown with 2 decimals
    assert hass.states.get("sensor.pool_planned_energy").state == "1.0"


async def test_the_cost_unit_follows_the_battery_prices_once_they_are_known(hass: HomeAssistant, freezer) -> None:
    """Fail first: the battery's price sensors come after the load started. Their unit (DKK) reaches the cost sensor at the next
    minute, and the value does not change: the unit is part of what the sensor writes."""
    battery = _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    cost = hass.states.get("sensor.pool_planned_cost")
    assert cost.attributes["unit_of_measurement"] == hass.config.currency
    value = cost.state
    hass.states.async_set("sensor.spot_buy", "1.2", {"unit_of_measurement": "kr/kWh"})
    assert hass.config_entries.async_update_entry(battery, options={"energidataservice_buy_entity_id": "sensor.spot_buy"})
    await _move(hass, freezer, _at(DAY, 0, 32))
    cost = hass.states.get("sensor.pool_planned_cost")
    assert cost.attributes["unit_of_measurement"] == "DKK" and cost.state == value


async def test_a_plan_made_for_another_utc_offset_gives_no_figures(hass: HomeAssistant, freezer) -> None:
    """Fail first: the UTC offset changed and the plan was made with the old one (its wall-clock runs mean other times now): no
    figures until the plan is made again. Set on the load, as a change of the offset would leave it."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    load = _load(entry)
    assert load.planned_remaining(dt_util.utcnow()) == pytest.approx((0.75, 3.0))
    load._plan_offset = datetime.timedelta(hours=2)  # made with the summer offset, now the winter one (+01:00)
    assert load.planned_remaining(dt_util.utcnow()) == (None, None)


async def test_a_missing_price_inside_the_plan_gives_unknown_figures(hass: HomeAssistant, freezer) -> None:
    """Guard: a price that is None gives no slot (price_slots drops it): the hour without it can't be priced, so the figures are
    unknown, never 0."""
    _battery(hass, _provider(_prices_by_hour(DAY, {3: 0.2, 4: None})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_the_cached_figures_follow_a_new_plan_in_the_same_minute_and_each_load_has_its_own(hass: HomeAssistant, freezer) -> None:
    """Guard for the once-a-minute cache: a new plan in the same minute gives new figures, and another load's figures are its own."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    first = await _start(hass, freezer, _at(DAY, 0, 30), hours=1, power_kw=1.5)
    second = await _start(hass, freezer, _at(DAY, 0, 30), prefix="heater", hours=2, power_kw=1.5)
    assert _load(first).planned_figures_now() == pytest.approx((0.3, 1.5))  # 03:00-04:00 at 0.2
    assert _load(second).planned_figures_now() == pytest.approx((0.75, 3.0))
    _load(first).plan = dataclasses.replace(_load(first).plan, runs=((datetime.datetime.combine(DAY, datetime.time(4)),
                                                                     datetime.datetime.combine(DAY, datetime.time(5))),))
    assert _load(first).planned_figures_now() == pytest.approx((0.45, 1.5))  # 04:00-05:00 at 0.3: a new plan, the same minute
    assert _load(second).planned_figures_now() == pytest.approx((0.75, 3.0))

# --------------------------------------------------------------------------- #
# next_end: the end of the run the next start is, in real time (the same run)
# --------------------------------------------------------------------------- #


async def test_next_end_is_the_end_of_the_run_the_next_start_is(hass: HomeAssistant, freezer) -> None:
    day = datetime.date(2026, 12, 20)
    cheap = {datetime.time(1, 0), datetime.time(1, 15), datetime.time(1, 30), datetime.time(1, 45), datetime.time(2, 0),
             datetime.time(2, 15), datetime.time(2, 30), datetime.time(2, 45), datetime.time(3, 0), datetime.time(3, 15),
             datetime.time(3, 30), datetime.time(3, 45)}
    _battery(hass, _provider(_quarters(day, cheap)))
    await _start(hass, freezer, _at(day, 0, 30), hours=3)
    assert hass.states.get("sensor.pool_next_start").state == "2026-12-20T00:00:00+00:00"  # 01:00 CET
    assert hass.states.get("sensor.pool_next_start").attributes["next_end"] == "2026-12-20T04:00+01:00"


async def test_next_end_crosses_midnight_with_its_own_date(hass: HomeAssistant, freezer) -> None:
    day = datetime.date(2026, 12, 20)
    late = {datetime.time(23, 0), datetime.time(23, 15), datetime.time(23, 30), datetime.time(23, 45)}
    early = {datetime.time(0, 0), datetime.time(0, 15), datetime.time(0, 30), datetime.time(0, 45), datetime.time(1, 0),
             datetime.time(1, 15), datetime.time(1, 30), datetime.time(1, 45)}
    prices = {**_quarters(day, late), **_quarters(day + datetime.timedelta(days=1), early)}
    _battery(hass, _provider(prices))
    await _start(hass, freezer, _at(day, 21, 0), hours=3, window_start="22:00", window_end="06:00")
    state = hass.states.get("sensor.pool_next_start")
    assert state.state == "2026-12-20T22:00:00+00:00"  # 23:00 CET
    assert state.attributes["next_end"] == "2026-12-21T02:00+01:00"


@pytest.mark.parametrize(
    ("start_utc", "cheap", "hours", "next_start", "next_end"),
    [
        # the first pass of the repeated autumn hour: the run ends at the first pass's 03:00 CEST = 02:00 CET
        (_utc(2026, 10, 25, 0, 10), {datetime.time(2, 30), datetime.time(2, 45)}, 0.5,
         "2026-10-25T00:30:00+00:00", "2026-10-25T02:00+01:00"),
        # the second pass: the run lies in the second pass and ends at 03:00 CET
        (_utc(2026, 10, 25, 1, 10), {datetime.time(2, 30), datetime.time(2, 45)}, 0.5,
         "2026-10-25T01:30:00+00:00", "2026-10-25T03:00+01:00"),
        # the missing spring hour: one block 01:30-03:30 that lasts one real hour
        (_utc(2027, 3, 28, 0, 10), {datetime.time(1, 30), datetime.time(1, 45), datetime.time(3, 0), datetime.time(3, 15)}, 1.0,
         "2027-03-28T00:30:00+00:00", "2027-03-28T03:30+02:00"),
    ],
)
async def test_next_end_follows_real_time_at_the_daylight_saving_changes(hass: HomeAssistant, freezer, start_utc, cheap, hours,
                                                                       next_start, next_end) -> None:
    day = dt_util.as_local(start_utc).date()
    _battery(hass, _provider(_quarters(day, cheap)))
    await _start(hass, freezer, start_utc, contiguous=True, hours=hours)
    state = hass.states.get("sensor.pool_next_start")
    assert state.state == next_start and state.attributes["next_end"] == next_end
    # the run lasts its hours in real time (the wall clock of the repeated hour or the missing spring hour is not the length)
    assert datetime.datetime.fromisoformat(state.attributes["next_end"]) - datetime.datetime.fromisoformat(state.state) == datetime.timedelta(hours=hours)


async def test_next_end_is_none_without_a_run(hass: HomeAssistant, freezer) -> None:
    _battery(hass, None)
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2)
    state = hass.states.get("sensor.pool_next_start")
    assert state.state == "unknown" and "next_end" in state.attributes and state.attributes["next_end"] is None


FOLD_DAY = datetime.date(2026, 10, 25)  # the autumn change: 03:00 CEST becomes 02:00 CET, so 02:00-03:00 wall time is repeated


def _wall_instants(wall: datetime.datetime) -> list[datetime.datetime]:
    """Every real (UTC) instant at which the Copenhagen wall clock shows this naive time (none in the missing hour, two in the
    repeated one): an independent oracle for the passes, not the coordinator's own conversion."""
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Europe/Copenhagen")
    found = []
    for fold in (0, 1):
        moment = wall.replace(tzinfo=zone, fold=fold)
        if moment.replace(tzinfo=None) == wall:
            found.append(moment.astimezone(datetime.UTC))
    return sorted(set(found))


FOLD_CHANGE = datetime.datetime(2026, 10, 25, 1, 0, tzinfo=datetime.UTC)  # 03:00 CEST = 02:00 CET


def _oracle(runs: list[tuple[datetime.datetime, datetime.datetime]], now: datetime.datetime):
    """The next run in real time: the earliest real start after now of any run, with the end of that run after the start. A run
    that is on just before the change and whose wall time after the change lies outside it ends at the change (the first pass
    ends there, and the plan is made again then); otherwise the end is the first real end after the start."""
    best = None
    for wall_start, wall_end in runs:
        for start in _wall_instants(wall_start):
            if start < now:
                continue
            ends = [end for end in _wall_instants(wall_end) if end > start]
            if not ends:
                continue
            end = min(ends)
            just_before = datetime.datetime(2026, 10, 25, 2, 59, 59)
            after = datetime.datetime(2026, 10, 25, 2, 0)
            if start < FOLD_CHANGE < end and wall_start <= just_before < wall_end and not wall_start <= after < wall_end:
                end = FOLD_CHANGE
            if best is None or start < best[0]:
                best = (start, end)
    return best


@pytest.mark.parametrize(
    ("cheap", "wall_runs"),
    [
        # a run in the first pass only: 02:15-02:45 (the repeated hour), so the second pass is a later run
        ({datetime.time(2, 15), datetime.time(2, 30)}, [(datetime.datetime(2026, 10, 25, 2, 15), datetime.datetime(2026, 10, 25, 2, 45))]),
        # a run that starts in the first pass and is cut at the change: 02:45-03:15 is on at 02:59 CEST and off at 02:00 CET
        # (the first pass ends at 03:00 CEST = 02:00 CET, and the plan is made again there)
        ({datetime.time(2, 45), datetime.time(3, 0)}, [(datetime.datetime(2026, 10, 25, 2, 45), datetime.datetime(2026, 10, 25, 3, 15))]),
    ],
)
async def test_next_run_is_the_same_run_minute_by_minute_across_the_autumn_change(hass: HomeAssistant, freezer, cheap, wall_runs) -> None:
    """Every minute of the repeated hour (and the hour before and after it): the next start and end come from one run, and they
    are the real times the oracle gives. Covers now in the first pass, in the second pass, a run that starts in the first pass and
    ends in the second, and a run that lies in the second pass only."""
    _battery(hass, _provider(_quarters(FOLD_DAY, cheap)))
    entry = await _start(hass, freezer, _utc(2026, 10, 24, 22, 0), contiguous=True, hours=0.5)
    load = _load(entry)
    assert load.plan is not None and list(load.plan.runs) == wall_runs, list(load.plan.runs)
    moment = _utc(2026, 10, 25, 0, 0)
    checked = 0
    while moment <= _utc(2026, 10, 25, 3, 0):
        freezer.move_to(moment)
        expected = _oracle(wall_runs, moment)
        run = load.next_run()
        if expected is None:
            assert run is None, moment
        else:
            assert run is not None, moment
            assert (run[0].astimezone(datetime.UTC), run[1].astimezone(datetime.UTC)) == expected, moment  # UTC: PEP 495 ==
            assert run[0].astimezone(datetime.UTC) < run[1].astimezone(datetime.UTC), moment  # the start is before the end (real)
            assert run[0].astimezone(datetime.UTC) >= moment, moment  # still to come, never one already started
        checked += 1
        moment += datetime.timedelta(minutes=1)
    assert checked == 181


async def test_next_start_and_next_end_come_from_the_same_run(hass: HomeAssistant, freezer) -> None:
    """The next-start sensor's start is the start of the run that next_end belongs to (one calculation, one result)."""
    day = FOLD_DAY
    _battery(hass, _provider(_quarters(day, {datetime.time(2, 15), datetime.time(2, 30)})))
    entry = await _start(hass, freezer, _utc(2026, 10, 24, 22, 0), contiguous=True, hours=0.5)
    await _move(hass, freezer, _utc(2026, 10, 25, 0, 50))  # after the first pass's run: the one still to come is in the second pass
    state = hass.states.get("sensor.pool_next_start")
    # the planner made the plan again after the first pass: its cheapest run left is 03:00-03:30 CET, and next_end is that run's end
    assert state.state == "2026-10-25T02:00:00+00:00" and state.attributes["next_end"] == "2026-10-25T03:30+01:00"
    assert list(_load(entry).plan.runs) == [(datetime.datetime(2026, 10, 25, 3, 0), datetime.datetime(2026, 10, 25, 3, 30))]
