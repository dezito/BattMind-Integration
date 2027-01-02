"""The health check of the automations made from the blueprints: one that was on and is now off, disabled or gone."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
import datetime
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.automation_inputs import automations_using_blueprint, blueprint_automation_ids
from custom_components.battmind.management.dependency_checks import RECHECK_DELAY
from custom_components.battmind.management.health_checks import EVENT_AUTOMATION_RELOADED

from .conftest import set_source_states
from .health_helpers import (  # noqa: F401 - with the fixtures
    ACTION,
    AUTOMATION,
    BLUEPRINT_AUTOMATION,
    DISABLED,
    _stop_watchers,
    config_dir,
    entry,
    hourly_check,
    issue,
    register_automation,
    start_watcher,
    stored,
    write_automations,
)

# the same blueprint, but for another action sensor: never the automation of this entry
OTHER_ACTION = """- id: auto2
  alias: Other
  use_blueprint:
    path: battmind/battery_control.yaml
    input:
      battmind_action: sensor.other_powerwall_action
"""
# the same blueprint again, under another id and entity (the automation that replaced the first one)
THIRD_AUTOMATION = """- id: auto3
  alias: Third
  use_blueprint:
    path: battmind/battery_control.yaml
    input:
      battmind_action: """ + ACTION + "\n"


# --- the automation ids in automations.yaml (management/automation_inputs.py) -------------------------------------


def test_the_ids_of_the_blueprint_automations_of_a_sensor(config_dir: Path) -> None:
    write_automations(
        config_dir,
        "\n".join(
            [
                BLUEPRINT_AUTOMATION.rstrip(),
                OTHER_ACTION.rstrip(),
                "- alias: no id",
                "  use_blueprint: {path: battmind/battery_control.yaml, input: {battmind_action: " + ACTION + "}}",
                "- id: 42",
                "  use_blueprint: {path: battmind/battery_control.yaml, input: {battmind_action: " + ACTION + "}}",
                "- id: other_blueprint",
                "  use_blueprint: {path: other/blueprint.yaml, input: {battmind_action: " + ACTION + "}}",
                "- id: plain",
                "  trigger: []",
            ]
        ),
    )
    path = str(config_dir / "automations.yaml")
    assert blueprint_automation_ids(path, ACTION) == ["auto1", "42"]
    assert blueprint_automation_ids(path, "sensor.other_powerwall_action") == ["auto2"]
    # the inputs of the test feature are unchanged: one entry per automation with the blueprint for this sensor,
    # the one without an id included (it is only skipped for the ids)
    assert len(automations_using_blueprint(path, ACTION)) == 3


def test_no_file_and_an_empty_file_hold_no_automation(config_dir: Path) -> None:
    path = str(config_dir / "automations.yaml")
    assert blueprint_automation_ids(path, ACTION) == []
    write_automations(config_dir, "")
    assert blueprint_automation_ids(path, ACTION) == []


@pytest.mark.parametrize(
    "content",
    [
        "- id: auto1\n  use_blueprint: [\n",  # not valid YAML
        "id: auto1\n",  # a mapping, not the list automations.yaml holds
    ],
)
def test_a_file_that_can_not_be_read_is_unknown(config_dir: Path, content: str) -> None:
    write_automations(config_dir, content)
    assert blueprint_automation_ids(str(config_dir / "automations.yaml"), ACTION) is None


def test_a_file_that_is_not_utf8_is_unknown(config_dir: Path) -> None:
    (config_dir / "automations.yaml").write_bytes(b"- id: \xff\xfe\x00broken\n")
    assert blueprint_automation_ids(str(config_dir / "automations.yaml"), ACTION) is None


# --- blueprint_automation_lost ---------------------------------------------------------------------------------------


async def test_an_automation_that_was_on_and_is_now_off_is_a_repair(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)
    assert stored(hass_storage, entry)["automation_seen"] is True, "seen in use: remembered"
    assert issue(hass, entry, "blueprint_automation_lost") is None

    hass.states.async_set(AUTOMATION, "off", {"friendly_name": "Battery control"})
    await hass.async_block_till_done(wait_background_tasks=True)  # the state change alone checks again
    found = issue(hass, entry, "blueprint_automation_lost")
    assert found is not None
    assert found.translation_placeholders["automations"] == "- Battery control"

    hass.states.async_set(AUTOMATION, "on", {"friendly_name": "Battery control"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "blueprint_automation_lost") is None


async def test_a_reloaded_automation_file_is_checked_at_once(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    """The reload of the automations (EVENT_AUTOMATION_RELOADED) checks again without waiting for the hour."""
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "blueprint_automation_lost") is None

    write_automations(config_dir, "[]\n")  # the automation was deleted from the file
    hass.bus.async_fire("automation_reloaded")
    await hass.async_block_till_done(wait_background_tasks=True)

    assert issue(hass, entry, "blueprint_automation_lost").translation_placeholders["automations"] == "–"


async def test_an_automation_that_was_never_seen_on_is_never_a_repair(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "off")
    await start_watcher(hass, entry)
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost") is None
    assert "automation_seen" not in (stored(hass_storage, entry) or {})


async def test_an_automation_outside_automations_yaml_is_never_a_repair(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    """The blueprint is used by an automation in another file (or a packages file): nothing is found, nothing is raised."""
    set_source_states(hass)
    write_automations(config_dir, "")
    hass.states.async_set("automation.in_a_package", "on")
    await start_watcher(hass, entry)
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost") is None


async def test_a_deleted_automation_is_a_repair_once_it_was_seen(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)

    write_automations(config_dir, "[]\n")
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost").translation_placeholders["automations"] == "–"


async def test_an_unreadable_file_or_an_unknown_automation_leaves_the_repair(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)
    hass.states.async_set(AUTOMATION, "off", {"friendly_name": "Battery control"})
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost") is not None

    # the file can't be read: nothing is known, the repair stays
    write_automations(config_dir, "- id: auto1\n  use_blueprint: [\n")
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost") is not None

    # an automation the registry does not know yet, and the one it lists is off: unclear, the repair stays
    write_automations(config_dir, BLUEPRINT_AUTOMATION + "- id: auto3\n  use_blueprint: {path: battmind/battery_control.yaml, input: {battmind_action: " + ACTION + "}}\n")
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost") is not None


async def test_an_unavailable_automation_is_unclear(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)
    hass.states.async_set(AUTOMATION, "off", {"friendly_name": "Battery control"})
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost") is not None

    hass.states.async_set(AUTOMATION, "unavailable", {"friendly_name": "Battery control"})
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost") is not None


async def test_an_automation_disabled_in_the_registry_is_off(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)
    er.async_get(hass).async_update_entity(AUTOMATION, disabled_by=DISABLED)
    hass.states.async_remove(AUTOMATION)
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost").translation_placeholders["automations"] == f"- {AUTOMATION}"
    # named by its registry name when it has one (a disabled automation has no state, so no friendly_name)
    er.async_get(hass).async_update_entity(AUTOMATION, original_name="Battery control")
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost").translation_placeholders["automations"] == "- Battery control"
    er.async_get(hass).async_update_entity(AUTOMATION, name="Batteristyring")
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost").translation_placeholders["automations"] == "- Batteristyring"


async def test_the_seen_flag_survives_a_restart(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    first = await start_watcher(hass, entry)
    first.stop()

    hass.states.async_set(AUTOMATION, "off", {"friendly_name": "Battery control"})
    await start_watcher(hass, entry)
    assert issue(hass, entry, "blueprint_automation_lost") is not None


async def test_an_ignored_automation_repair_stays_ignored(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)
    hass.states.async_set(AUTOMATION, "off", {"friendly_name": "Battery control"})
    await hourly_check(hass)
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_blueprint_automation_lost", True)

    await hourly_check(hass)
    await hourly_check(hass)

    found = issue(hass, entry, "blueprint_automation_lost")
    assert found is not None and found.dismissed_version is not None


# --- the automation state listener and renames ---------------------------------------------------------------------------


async def test_the_state_listener_follows_the_automations_found_last_time(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)

    # the blueprint automation is replaced by another one, which is on
    er.async_get(hass).async_get_or_create("automation", "automation", "auto3", suggested_object_id="third")
    hass.states.async_set("automation.third", "on", {"friendly_name": "Third"})
    write_automations(config_dir, THIRD_AUTOMATION)
    await hourly_check(hass)
    assert issue(hass, entry, "blueprint_automation_lost") is None

    # the new automation is listened to: its change is checked at once, without the hourly timer
    hass.states.async_set("automation.third", "off", {"friendly_name": "Third"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "blueprint_automation_lost").translation_placeholders["automations"] == "- Third"


async def test_a_renamed_automation_is_checked_a_minute_later_under_its_new_id(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path) -> None:
    set_source_states(hass)
    write_automations(config_dir, BLUEPRINT_AUTOMATION)
    register_automation(hass, "on")
    await start_watcher(hass, entry)

    # the automation is renamed (the registry change is announced under the old and the new id), and switched off under
    # its new id; nothing else announces that state, so only the check after the registry change finds it
    er.async_get(hass).async_update_entity(AUTOMATION, new_entity_id="automation.renamed")
    await hass.async_block_till_done()
    hass.states.async_set("automation.renamed", "off", {"friendly_name": "Battery control"})
    await hass.async_block_till_done()
    assert issue(hass, entry, "blueprint_automation_lost") is None, "the registry change is checked a minute later"

    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=RECHECK_DELAY + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "blueprint_automation_lost").translation_placeholders["automations"] == "- Battery control"


def test_the_automation_reloaded_event_is_the_one_home_assistant_fires() -> None:
    from homeassistant.components.automation import EVENT_AUTOMATION_RELOADED as HA_EVENT

    assert EVENT_AUTOMATION_RELOADED == HA_EVENT
