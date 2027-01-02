"""What the health check tests share (test_health_*.py and others): the watcher, its clock and store, the repairs, the automations, a fake recorder."""
from __future__ import annotations

import datetime
import itertools
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import Any
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.battmind.const import DOMAIN, build_config
from custom_components.battmind.management.health_checks import RECHECK_INTERVAL, HealthWatcher, store_key
from custom_components.battmind.management.value_checks import POWER_SCALE_DAYS
from custom_components.battmind.utils.formatting import load_texts, translate

from .conftest import BATTERY_FLOW, BATTERY_LEVEL, CONSUMPTION, MOCK_OPTIONS, PREFIX, PRICE, PRODUCTION

ACTION = f"sensor.{PREFIX}_powerwall_action"
CONFIGURED = [BATTERY_LEVEL, BATTERY_FLOW, CONSUMPTION, PRODUCTION, PRICE]
DISABLED = er.RegistryEntryDisabler.INTEGRATION
AUTOMATION = "automation.battery_control"
BLUEPRINT_AUTOMATION = f"""- id: auto1
  alias: Battery control
  use_blueprint:
    path: battmind/battery_control.yaml
    input:
      battmind_action: {ACTION}
"""

# the texts of the entry's language (the watcher names the actions of the plan check with them)
DA_TEXTS = load_texts("da")

# the texts a repair above can have instead of its own
TEXT_PLACEHOLDERS = {"holiday_forgotten_never_low": {"prefix", "since"}}
# hours the hourly check fires at, always later than the one before (async_fire_time_changed moves the clock forward)
_HOURS = itertools.count(1)


def _da(key: str, default: str | None = None) -> str:
    return translate(DA_TEXTS, key, default)
# the watchers of a test, stopped when it ends
_WATCHERS: list[HealthWatcher] = []


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    """The automations.yaml and the stores of the watchers are written in the config folder: keep them in a temp folder."""
    hass.config.config_dir = str(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
async def _stop_watchers() -> AsyncGenerator[None]:
    yield
    for watcher in _WATCHERS:
        watcher.stop()
    _WATCHERS.clear()


@pytest.fixture
async def entry(hass: HomeAssistant) -> MockConfigEntry:
    config_entry = MockConfigEntry(domain=DOMAIN, title=f"BattMind ({PREFIX})", options=dict(MOCK_OPTIONS))
    config_entry.add_to_hass(hass)
    return config_entry


async def start_watcher(
    hass: HomeAssistant, entry: MockConfigEntry, *, covered: set[str] = frozenset(), entities: list[str] = CONFIGURED,
    config: dict[str, Any] | None = None, price_units: Any = None, sell_near_buy: Any = None,
) -> HealthWatcher:
    """A started watcher, like the coordinator starts it (its first check has run when this returns)."""
    watcher = HealthWatcher(
        hass, entry, PREFIX, build_config(config or MOCK_OPTIONS), entities, lambda: set(covered), _da, price_units=price_units,
        sell_near_buy=sell_near_buy,
    )
    await watcher.async_load()
    watcher.start()
    await hass.async_block_till_done(wait_background_tasks=True)
    _WATCHERS.append(watcher)
    return watcher


async def hourly_check(hass: HomeAssistant) -> None:
    """What the hourly timer does: every watcher checks again."""
    async_fire_time_changed(hass, dt_util.utcnow() + RECHECK_INTERVAL * next(_HOURS))
    await hass.async_block_till_done(wait_background_tasks=True)


def issue(hass: HomeAssistant, entry: MockConfigEntry, name: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{entry.entry_id}_{name}")


def stored(hass_storage: dict[str, Any], entry: MockConfigEntry) -> dict[str, Any] | None:
    """What the watcher's store holds (the hass fixture keeps every store in hass_storage, not on the disk)."""
    saved = hass_storage.get(store_key(entry.entry_id))
    return saved["data"] if saved else None


def write_automations(config_dir: Path, text: str) -> None:
    (config_dir / "automations.yaml").write_text(text, encoding="utf-8")


def register_automation(hass: HomeAssistant, state: str | None) -> None:
    """The automation of the blueprint as Home Assistant has it: a registry entry (unique id = its id) and a state."""
    er.async_get(hass).async_get_or_create("automation", "automation", "auto1", suggested_object_id="battery_control")
    if state is not None:
        hass.states.async_set(AUTOMATION, state, {"friendly_name": "Battery control"})


def plan(checked: int, matching: int, latest: list[dict] | None = None) -> dict[str, Any]:
    """The plan check as the action sensor publishes it (plan_check.summarize_plan_check)."""
    return {
        "days": 14,
        "checked_hours": checked,
        "matching_hours": matching,
        "skipped_hours": 3,
        "match_percent": round(100 * matching / checked) if checked else None,
        "latest_mismatches": latest
        if latest is not None
        else [{"hour": "2026-11-20T14", "action": "grid_charging", "charged_kwh": 0.0, "discharged_kwh": 0.0}],
    }


def show_plan(hass: HomeAssistant, value: Any, state: str = "grid_charging") -> None:
    hass.states.async_set(ACTION, state, {"plan_check": value})


def show_holiday(hass: HomeAssistant, verdict: Any) -> None:
    state = hass.states.get(ACTION)
    attributes = dict(state.attributes) if state else {}  # the plan check stays on the same sensor
    hass.states.async_set(ACTION, state.state if state else "grid_charging", {**attributes, "holiday_check": verdict})


RAISED = {"found": True, "kind": "level", "since": "2026-12-25T00:00", "changed": "2026-12-30T06:00", "level": 0.1, "recent": 0.9, "up": 8}

HEALTH = "custom_components.battmind.management.health_checks"
# the numbers of the last days as the recorder gives them: power in kW-looking values, a battery level as a share
KW_HISTORY = [0.5, 1.2, 3.4, 0.8, 2.2, 4.2, 1.1, 0.3, 2.5, 3.3]
SHARE_HISTORY = [0.85, 0.9, 0.5, 0.97, 0.12, 0.33, 0.6, 0.7, 0.8, 0.99]


def recorded(history: dict[str, list[float]] | None) -> AsyncMock:
    """async_recorded_numbers, patched: the numbers of each entity asked for, or None (no recorder)."""

    async def numbers(_hass: HomeAssistant, entity_ids: list[str], days: int = POWER_SCALE_DAYS) -> dict[str, list[float]] | None:
        if history is None:
            return None
        return {entity_id: history.get(entity_id, []) for entity_id in entity_ids}

    return AsyncMock(side_effect=numbers)


@pytest.fixture
def clock() -> Iterator[list[datetime.datetime]]:
    """The clock of the history reads (VALUE_RECHECK): the test moves it forward."""
    now = [dt_util.utcnow()]
    with patch(f"{HEALTH}.common.dt_util", SimpleNamespace(utcnow=lambda: now[0])):
        yield now


def set_consumption(hass: HomeAssistant, value: str) -> None:
    """The house consumption sensor in a state. A state of the same value keeps its last_changed, so it is removed first (as a
    sensor that is set up again is)."""
    hass.states.async_remove(CONSUMPTION)
    hass.states.async_set(CONSUMPTION, value, {"unit_of_measurement": "W"})


def age_consumption(hass: HomeAssistant, clock: list[datetime.datetime], age: datetime.timedelta) -> None:
    """The clock of the watcher, the given time after the last change of the consumption sensor."""
    clock[0] = hass.states.get(CONSUMPTION).last_changed + age


STOP = f"binary_sensor.{PREFIX}_export_stop"
METER = "sensor.export_meter_test"
EXPORT_AUTOMATION = f"""- id: exp1
  alias: export stop
  use_blueprint:
    path: battmind/export_stop.yaml
    input:
      export_stop: {STOP}
      export_power: {METER}
      export_limit: 50
      export_sign: positive
"""


def _register_stop(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The export stop sensor as the registry has it: found by its unique id, as management/health_checks/ does."""
    er.async_get(hass).async_get_or_create("binary_sensor", DOMAIN, f"{entry.entry_id}_export_stop", suggested_object_id=f"{PREFIX}_export_stop")
    _sun(hass, "3000")


def _sun(hass: HomeAssistant, value: str) -> None:
    hass.states.async_set("sensor.solar_production", value, {"unit_of_measurement": "W"})


def _meter(hass: HomeAssistant, value: str, unit: str | None = "W") -> None:
    hass.states.async_set(METER, value, {"unit_of_measurement": unit} if unit else {})
