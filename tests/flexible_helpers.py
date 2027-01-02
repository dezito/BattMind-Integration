"""What the runtime tests of a flexible load share (test_flexible_*.py): the named battery and its prices, a load on a clock that can be moved, the store.

The battery is a config entry in the LOADED state whose coordinator only has a real combined price provider (no worker, no
engine run). `copenhagen` (the time zone and the set-up) is autouse in every test file that imports it."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.battmind.const import (
    CONF_ENTITY_PREFIX,
    CONF_FLEXIBLE_LOAD,
    DOMAIN,
    FLEXIBLE_DEFAULTS,
    SIGNAL_UPDATE,
    is_battery_entry,
)
from custom_components.battmind.coordinator import BattMindCoordinator
from custom_components.battmind.coordinator.flexible import planning as flexible_planning
from custom_components.battmind.engine.live_values import day_hours
from custom_components.battmind.prices.combined import CombinedPriceProvider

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


def _store_data(hass_storage: dict, entry_id: str, **data) -> None:
    hass_storage[f"{DOMAIN}.{entry_id}.flexible"] = {"version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry_id}.flexible", "data": data}


def _utc_iso(moment: datetime.datetime) -> str:
    return dt_util.as_utc(moment).isoformat()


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


def _record_on(hass: HomeAssistant, entity_id: str = "binary_sensor.pool_run_now") -> list[tuple[datetime.datetime, str]]:
    """(UTC time, state) of every change of the state (not of the attributes)."""
    changes: list[tuple[datetime.datetime, str]] = []

    @callback
    def changed(event) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if event.data["entity_id"] == entity_id and new is not None and (old is None or old.state != new.state):
            changes.append((flexible_planning._utcnow(), new.state))

    hass.bus.async_listen(EVENT_STATE_CHANGED, changed)
    return changes


FOLD_DAY = datetime.date(2026, 10, 25)  # the autumn change: 03:00 CEST becomes 02:00 CET, so 02:00-03:00 wall time is repeated
