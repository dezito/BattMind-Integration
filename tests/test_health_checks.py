"""Health checks (management/health_checks/): repairs for what was set up earlier and has gone wrong since: a sensor that is gone, the life of a repair, the texts."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
import datetime
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.engine.analysis.plan_check import CHECKED_ACTIONS
from custom_components.battmind.management.dependency_checks import (
    RECHECK_DELAY,
    DependencyWatcher,
    remove_dependency_issues,
    remove_issues,
)
from custom_components.battmind.management.health_checks import FROZEN_AFTER, HealthWatcher, async_remove_health_store
from custom_components.battmind.utils.solcast import solcast_endings_for_days

from .conftest import (
    BATTERY_FLOW,
    BATTERY_LEVEL,
    CONSUMPTION,
    MOCK_OPTIONS,
    PREFIX,
    PRICE,
    PRODUCTION,
    async_unload_and_join,
    set_source_states,
)
from .health_helpers import (  # noqa: F401 - with the fixtures
    AUTOMATION,
    BLUEPRINT_AUTOMATION,
    CONFIGURED,
    DISABLED,
    EXPORT_AUTOMATION,
    HEALTH,
    KW_HISTORY,
    RAISED,
    SHARE_HISTORY,
    STOP,
    TEXT_PLACEHOLDERS,
    _meter,
    _register_stop,
    _stop_watchers,
    age_consumption,
    clock,
    config_dir,
    entry,
    hourly_check,
    issue,
    plan,
    recorded,
    register_automation,
    set_consumption,
    show_holiday,
    show_plan,
    start_watcher,
    stored,
    write_automations,
)

# the placeholders each repair's texts use, and the watcher passes (checked in every language below)
EXPECTED_PLACEHOLDERS = {
    "entities_missing": {"prefix", "disabled", "missing"},
    "entity_units": {"prefix", "entities"},
    "blueprint_automation_lost": {"prefix", "automations"},
    "power_without_unit": {"prefix", "entities", "max", "days"},
    "battery_level_fraction": {"prefix", "entities", "days"},
    "price_unit_scale": {"prefix", "entities"},
    "plan_not_followed": {"prefix", "days", "checked", "mismatches", "percent", "min_checked", "min_mismatches", "max_percent", "latest"},
    "battery_not_following": {"prefix", "entity", "findings"},
    "consumption_frozen": {"prefix", "entity", "value", "since"},
    "sell_price_near_buy": {"prefix", "judged", "near"},
    "export_stop_not_working": {"prefix", "power", "limit"},
    "battery_sign_wrong": {"prefix", "entity"},
    "battery_power_unsigned": {"prefix", "entity"},
    "holiday_forgotten": {"prefix", "since", "changed", "level", "recent", "up"},
}


# --- entities_missing -----------------------------------------------------------------------------------------------


async def test_a_disabled_sensor_is_a_repair_until_it_is_enabled(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    # registry first: Home Assistant gives a new registry entry another id when a state already has that id
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", "test", "consumption", suggested_object_id="house_consumption", disabled_by=DISABLED)
    set_source_states(hass)
    await start_watcher(hass, entry)

    found = issue(hass, entry, "entities_missing")
    assert found is not None and not found.is_fixable and found.severity == ir.IssueSeverity.WARNING
    assert found.config_entry_id == entry.entry_id  # removed with the entry
    assert found.translation_placeholders["prefix"] == PREFIX
    assert found.translation_placeholders["disabled"] == f"- {CONSUMPTION}"
    assert found.translation_placeholders["missing"] == "–"

    registry.async_update_entity(CONSUMPTION, disabled_by=None)
    await hourly_check(hass)
    assert issue(hass, entry, "entities_missing") is None


async def test_an_ignored_missing_sensor_stays_ignored(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    er.async_get(hass).async_get_or_create("sensor", "test", "consumption", suggested_object_id="house_consumption", disabled_by=DISABLED)
    set_source_states(hass)
    await start_watcher(hass, entry)
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_entities_missing", True)

    await hourly_check(hass)

    found = issue(hass, entry, "entities_missing")
    assert found is not None and found.dismissed_version is not None


async def test_a_sensor_that_is_in_neither_registry_nor_states_is_missing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    hass.states.async_remove(PRODUCTION)  # deleted or renamed: nothing in the registry or the states
    await start_watcher(hass, entry)

    assert issue(hass, entry, "entities_missing").translation_placeholders["missing"] == f"- {PRODUCTION}"
    # a state without a registry entry (YAML without a unique id) is fine
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "entities_missing") is None


async def test_a_registry_entry_without_a_state_is_not_missing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """An integration that is not loaded keeps its registry entries and has no states: that is not a deleted sensor."""
    er.async_get(hass).async_get_or_create("sensor", "test", "production", suggested_object_id="solar_production")
    set_source_states(hass)
    hass.states.async_remove(PRODUCTION)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "entities_missing") is None


async def test_a_sensor_judged_by_the_strom_or_solcast_repair_is_left_out(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    er.async_get(hass).async_get_or_create("sensor", "stromligning", "buy", suggested_object_id="strom_buy", disabled_by=DISABLED)
    await start_watcher(hass, entry, covered={"sensor.strom_buy"}, entities=[*CONFIGURED, "sensor.strom_buy"])
    assert issue(hass, entry, "entities_missing") is None


@pytest.mark.parametrize(
    ("platform", "unique_id", "entity_id", "unit"),
    [
        ("helios_forecast", "x_power_now", "sensor.helios_forecast_power_now", "W"),
        ("forecast_solar", "x_energy_production_today", "sensor.energy_production_today", "kWh"),
    ],
)
async def test_a_forecast_solar_or_helios_sensor_gets_only_the_missing_check(
    hass: HomeAssistant, entry: MockConfigEntry, platform: str, unique_id: str, entity_id: str, unit: str
) -> None:
    """The Solcast repair is silent for these sensors and their unit (W or kWh) is not judged: the forecast comes from the
    energy platform. Unavailable is no repair; a sensor that is gone is (entities_missing)."""
    set_source_states(hass)
    registry = er.async_get(hass)
    assert registry.async_get_or_create("sensor", platform, unique_id, suggested_object_id=entity_id.split(".")[1]).entity_id == entity_id
    hass.states.async_set(entity_id, "1200", {"unit_of_measurement": unit})
    config = {**MOCK_OPTIONS, "forecast_entity_id": entity_id}
    dependency = DependencyWatcher(hass, entry, PREFIX, [], entity_id, solcast_endings_for_days(7))
    dependency.start()
    try:
        assert dependency.covered_entities() == set()
        await start_watcher(hass, entry, covered=dependency.covered_entities(), entities=[*CONFIGURED, entity_id], config=config)
        for name in ("entities_missing", "entity_units", "power_without_unit", "solcast_entities"):
            assert issue(hass, entry, name) is None, name
        hass.states.async_set(entity_id, "unavailable")
        await hourly_check(hass)
        assert issue(hass, entry, "entities_missing") is None
        registry.async_remove(entity_id)
        hass.states.async_remove(entity_id)
        await hourly_check(hass)
        assert f"- {entity_id}" in issue(hass, entry, "entities_missing").translation_placeholders["missing"]
    finally:
        dependency.stop()


async def test_the_missing_check_waits_until_home_assistant_has_started(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    hass.states.async_remove(PRODUCTION)
    hass.set_state(CoreState.starting)
    try:
        await start_watcher(hass, entry)
        assert issue(hass, entry, "entities_missing") is None
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done(wait_background_tasks=True)
    finally:
        hass.set_state(CoreState.running)
    assert issue(hass, entry, "entities_missing") is not None


async def test_a_registry_change_is_checked_a_minute_later(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", "test", "production", suggested_object_id="solar_production")
    set_source_states(hass)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "entities_missing") is None

    registry.async_update_entity(PRODUCTION, disabled_by=DISABLED)
    await hass.async_block_till_done()
    assert issue(hass, entry, "entities_missing") is None, "Home Assistant reloads the integration first"

    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=RECHECK_DELAY + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "entities_missing").translation_placeholders["disabled"] == f"- {PRODUCTION}"


# --- lifecycle: stop, dismissal, removal ----------------------------------------------------------------------------


async def test_stopping_the_watcher_keeps_its_repairs(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    watcher = await start_watcher(hass, entry)
    watcher.stop()
    assert issue(hass, entry, "entity_units") is not None

    # nothing is judged after the stop: a repair that would be deleted stays
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "entity_units") is not None


async def test_a_dependency_check_with_nothing_to_watch_keeps_the_health_repairs(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Regression: the Strømligning and Solcast watcher with nothing to watch must not delete the health repairs, or the
    user's "ignore" would be lost at every start."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    await start_watcher(hass, entry)
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_entity_units", True)

    DependencyWatcher(hass, entry, PREFIX, [], "", solcast_endings_for_days(7)).start()
    await hass.async_block_till_done()

    found = issue(hass, entry, "entity_units")
    assert found is not None and found.dismissed_version is not None


async def test_an_ignored_repair_stays_ignored_over_a_reload(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, mock_entry, "entity_units") is not None
    ir.async_ignore_issue(hass, DOMAIN, f"{mock_entry.entry_id}_entity_units", True)

    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    found = issue(hass, mock_entry, "entity_units")
    assert found is not None and found.dismissed_version is not None
    await async_unload_and_join(hass, mock_entry)


async def test_removing_the_entry_removes_its_repairs_and_its_store(
    hass: HomeAssistant, mock_entry: MockConfigEntry, config_dir: Path, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, mock_entry, "entity_units") is not None
    assert stored(hass_storage, mock_entry)["automation_seen"] is True

    await async_unload_and_join(hass, mock_entry)
    assert issue(hass, mock_entry, "entity_units") is not None, "an unload keeps the repair"
    assert stored(hass_storage, mock_entry) is not None, "an unload keeps the store"

    await hass.config_entries.async_remove(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, mock_entry, "entity_units") is None
    assert issue(hass, mock_entry, "blueprint_automation_lost") is None
    assert stored(hass_storage, mock_entry) is None


async def test_the_store_and_the_repairs_are_removed_with_the_entry(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    watcher = await start_watcher(hass, entry)
    watcher.stop()
    assert stored(hass_storage, entry) is not None

    remove_issues(hass, entry.entry_id)
    await async_remove_health_store(hass, entry.entry_id)
    assert issue(hass, entry, "entity_units") is None
    assert stored(hass_storage, entry) is None


@pytest.mark.parametrize("error", [OSError("permission denied"), HomeAssistantError("unreadable")])
async def test_an_unreadable_store_starts_with_the_safe_defaults(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """A store that can't be read must not stop the entry: no automation seen (no blueprint repair), the checks still run."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "off")
    with patch("custom_components.battmind.management.health_checks.watcher.Store.async_load", AsyncMock(side_effect=error)):
        watcher = await start_watcher(hass, entry)
    assert "Could not read the BattMind health check store" in caplog.text
    assert watcher._automation_seen is False
    assert issue(hass, entry, "blueprint_automation_lost") is None, "an automation never seen on is no repair"
    assert issue(hass, entry, "entity_units") is not None, "the other checks still run"


async def test_the_dependency_removal_leaves_the_health_repairs(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """remove_dependency_issues is for the Strømligning and Solcast repairs only; remove_issues (an entry removed) takes all."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    await start_watcher(hass, entry)

    remove_dependency_issues(hass, entry.entry_id)
    assert issue(hass, entry, "entity_units") is not None

    remove_issues(hass, entry.entry_id)
    assert issue(hass, entry, "entity_units") is None


async def test_a_health_store_that_can_not_be_deleted_does_not_stop_the_removal(
    hass: HomeAssistant, mock_entry: MockConfigEntry, config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    failing = MagicMock()
    failing.return_value.async_remove = AsyncMock(side_effect=OSError("access denied"))
    with patch("custom_components.battmind.management.health_checks.watcher.Store", failing):
        await hass.config_entries.async_remove(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert issue(hass, mock_entry, "entity_units") is None, "the repairs are removed before the store"
    assert hass.config_entries.async_get_entry(mock_entry.entry_id) is None, "the removal went on"
    assert "Could not delete the health check state" in caplog.text


async def test_a_failing_check_is_logged_and_the_others_still_run(hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    set_source_states(hass)
    show_plan(hass, plan(30, 20))
    with patch.object(HealthWatcher, "_check_units", AsyncMock(side_effect=RuntimeError("broken unit"))):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "plan_not_followed") is not None
    assert "broken unit" in caplog.text


# --- the texts: every language, and the placeholders the watcher passes -------------------------------------------------


def test_the_repair_texts_are_in_every_language_with_the_same_placeholders() -> None:
    component = Path(__file__).parents[1] / "custom_components" / "battmind"
    sources = [component / "strings.json", *(component / "translations").glob("*.json")]
    assert len(sources) == 13
    for path in sources:
        issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
        for key, placeholders in {**EXPECTED_PLACEHOLDERS, **TEXT_PLACEHOLDERS}.items():
            entry = issues[key]
            assert entry["title"] and entry["description"], (path.name, key)
            assert set(re.findall(r"\{(\w+)\}", entry["title"] + entry["description"])) == placeholders, (path.name, key)


def test_every_language_names_the_actions_of_the_plan_check() -> None:
    texts = Path(__file__).parents[1] / "custom_components" / "battmind" / "texts"
    files = list(texts.glob("*.json"))
    assert len(files) == 12
    for path in files:
        actions = json.loads(path.read_text(encoding="utf-8"))["ui"]["automation_test"]["action"]
        assert set(CHECKED_ACTIONS) <= set(actions), path.name


async def test_every_repair_passes_the_placeholders_its_texts_use(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, clock) -> None:
    # registry first: Home Assistant gives a new registry entry another id when a state already has that id
    er.async_get(hass).async_get_or_create("sensor", "test", "consumption", suggested_object_id="house_consumption", disabled_by=DISABLED)
    set_source_states(hass)
    set_consumption(hass, "412.7")  # the same value for FROZEN_AFTER: the consumption_frozen repair is raised too
    age_consumption(hass, clock, FROZEN_AFTER)
    hass.states.async_set(BATTERY_FLOW, "0", {"unit_of_measurement": "kVA"})
    _register_stop(hass, entry)
    hass.states.async_set(PRODUCTION, "1.5")
    hass.states.async_set(BATTERY_LEVEL, "0.6", {"unit_of_measurement": "%"})
    write_automations(config_dir, BLUEPRINT_AUTOMATION + EXPORT_AUTOMATION)
    register_automation(hass, "on")
    show_plan(hass, plan(30, 20))
    hass.states.async_set(STOP, "on")
    show_holiday(hass, RAISED)
    _meter(hass, "500")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY, BATTERY_LEVEL: SHARE_HISTORY})):
        await start_watcher(hass, entry, price_units=lambda: ([(PRICE, "øre/kWh")], True), sell_near_buy=lambda: (24, 23))
        hass.states.async_set(AUTOMATION, "off", {"friendly_name": "Battery control"})
        await hass.async_block_till_done(wait_background_tasks=True)
        clock[0] += datetime.timedelta(minutes=16)  # the export has been above the limit for the grace
        _meter(hass, "501")
        await hass.async_block_till_done(wait_background_tasks=True)

    for key, placeholders in EXPECTED_PLACEHOLDERS.items():
        if key in ("battery_sign_wrong", "battery_power_unsigned", "battery_not_following"):
            continue  # they need a history or some minutes: raised in test_sign_check.py and test_follow_watch.py
        found = issue(hass, entry, key)
        assert found is not None, key
        assert set(found.translation_placeholders) == placeholders, key
