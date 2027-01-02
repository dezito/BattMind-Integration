"""Shared fixtures: simulated source entities and a loaded BattMind entry."""
from __future__ import annotations

import datetime
from collections.abc import AsyncGenerator
from typing import Any

import pytest

from homeassistant.data_entry_flow import section
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.battmind.const import CONF_ENTITY_PREFIX, DOMAIN, default_options
from custom_components.battmind.coordinator import lifecycle

# helper modules with asserts: without this a failed assert in them tells no values
pytest.register_assert_rewrite("tests.engine_helpers", "tests.flexible_helpers", "tests.grid_limit_helpers", "tests.planner_helpers")

PREFIX = "bmtest"
# the real startup waits, for the test that is about them (the other tests don't wait, see no_startup_waits)
MISSING_ENTITY_RETRY_SECONDS = lifecycle.MISSING_ENTITY_RETRY_SECONDS

BATTERY_LEVEL = "sensor.home_battery_level"
BATTERY_FLOW = "sensor.home_battery_power"
CONSUMPTION = "sensor.house_consumption"
PRODUCTION = "sensor.solar_production"
PRICE = "sensor.energi_data_service"

# Options as the config flow stores them (energidataservice + solar, no solcast/weather)
MOCK_OPTIONS: dict[str, Any] = {
    **default_options(),
    "language": "da",
    "powerwall_battery_level_entity_id": BATTERY_LEVEL,
    "powerwall_watt_flow_entity_id": BATTERY_FLOW,
    "power_consumption_entity_id": CONSUMPTION,
    "energidataservice_buy_entity_id": PRICE,
    "production_entity_id": PRODUCTION,
    "dashboard": False,
}


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Every test gets its own empty config directory. The plugin's shared tests/testing_config does not exist in this
    checkout, and the config flow lists the config directory (find_legacy_sources): a missing directory failed the tests
    that reach the flow, and only passed where another test had made it."""
    return hass_tmp_config_dir


def price_rows(day: datetime.date, base: float) -> list[dict[str, Any]]:
    """24 hourly Energi Data Service rows: cheap at night, expensive at 17-20."""
    tz = dt_util.get_default_time_zone()
    rows = []
    for hour in range(24):
        price = base + (1.5 if 17 <= hour <= 20 else 0.6 if 7 <= hour <= 16 else 0.0) + hour / 100
        start = datetime.datetime.combine(day, datetime.time(hour), tzinfo=tz)
        rows.append({"hour": start.isoformat(), "price": round(price, 3)})
    return rows


def set_source_states(hass: HomeAssistant, *, battery_level: float = 50, solar_w: float = 0) -> None:
    """Create the entities a real installation gets from the inverter/battery/price integrations."""
    today = dt_util.now().date()
    tomorrow = today + datetime.timedelta(days=1)
    hass.states.async_set(BATTERY_LEVEL, str(battery_level), {"unit_of_measurement": "%", "device_class": "battery"})
    hass.states.async_set(BATTERY_FLOW, "0", {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set(CONSUMPTION, "650", {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set(PRODUCTION, str(solar_w), {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set(
        PRICE,
        "1.2",
        {
            "unit_of_measurement": "kr/kWh",
            "raw_today": price_rows(today, 1.0),
            "raw_tomorrow": price_rows(tomorrow, 0.8),
            "tomorrow_valid": True,
            "forecast": [
                *price_rows(tomorrow + datetime.timedelta(days=1), 0.9),
                *price_rows(tomorrow + datetime.timedelta(days=2), 1.1),
            ],
        },
    )


def form_defaults(result) -> dict[str, Any]:
    """The values a user submits by just pressing the button (defaults + suggested values)."""
    return _schema_defaults(result["data_schema"])


def _schema_defaults(schema) -> dict[str, Any]:
    values = {}
    for key, field in schema.schema.items():
        if isinstance(field, section):
            values[str(key)] = _schema_defaults(field.schema)
        elif (suggested := (key.description or {}).get("suggested_value")) not in (None, ""):
            values[str(key)] = suggested
        elif callable(key.default):
            values[str(key)] = key.default()
    return values


async def start_battery_flow(hass: HomeAssistant) -> dict[str, Any]:
    """The config flow at the battery's first page (prefix and language): through the menu while there is no site, or a
    battery already exists (a flexible load can be added then)."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    if result["type"] == "menu":
        assert result["menu_options"] in (["battery", "site"], ["battery", "site", "flexible_load"], ["battery", "flexible_load"])
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "battery"})
    return result


def providers_input(*names: str) -> dict[str, Any]:
    """What the price provider page sends for these providers: each one in its section."""
    from custom_components.battmind.prices import provider_sections

    return {part: {"providers": picked} for part, picked in provider_sections(list(names)).items()}


async def async_advance(hass: HomeAssistant, seconds: float) -> None:
    """Run the timers due within <seconds> (debounce, retry sleeps) without freezing the clock.

    The freezer fixture would turn datetime.now() into a FakeDatetime subclass, which the
    planner's strict type checks (in_between, ported unchanged from PyScript) reject.
    """
    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=seconds))
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow custom_components/battmind to be loaded in every test."""
    yield


@pytest.fixture(autouse=True)
def no_startup_waits(monkeypatch) -> None:
    """A test that leaves a configured entity missing or unavailable would wait 2 real minutes at the start. The same code
    runs, without the waiting."""
    monkeypatch.setattr(lifecycle, "MISSING_ENTITY_RETRY_SECONDS", 0)
    monkeypatch.setattr(lifecycle, "UNAVAILABLE_ENTITY_CHECK_SECONDS", 0)


@pytest.fixture
def mock_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"BattMind ({PREFIX})",
        data={CONF_ENTITY_PREFIX: PREFIX, "legacy_prefix": None, "initial_settings": {}},
        options=dict(MOCK_OPTIONS),
    )


async def async_join_workers(hass: HomeAssistant, coordinator) -> None:
    """Wait for the worker thread and the what-if thread of an unloaded coordinator (the HA test harness fails on
    lingering threads)."""
    for name in ("_executor", "_what_if_executor"):
        await hass.async_add_executor_job(getattr(coordinator, name).shutdown, True)


async def async_unload_and_join(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Unload and wait for the worker threads (the HA test harness fails on lingering threads)."""
    coordinator = entry.runtime_data
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await async_join_workers(hass, coordinator)


@pytest.fixture
async def loaded_entry(hass: HomeAssistant, mock_entry: MockConfigEntry) -> AsyncGenerator[MockConfigEntry]:
    """BattMind set up against the simulated entities, startup sequence finished."""
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    yield mock_entry
    # a test that ends on a saved options flow leaves the reload of the update listener running (NOT_LOADED or
    # SETUP_IN_PROGRESS): wait for it, or the state check below skips the unload and the reloaded entry's timers linger
    await hass.async_block_till_done(wait_background_tasks=True)
    if mock_entry.state is ConfigEntryState.LOADED:
        await async_unload_and_join(hass, mock_entry)
