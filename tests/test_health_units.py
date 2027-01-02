"""The health checks of units and values: a unit the code cannot read, a power in kW, a share for a percentage, a price in a subunit or near the other price."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
import datetime
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.dependency_checks import remove_issues
from custom_components.battmind.management.health_checks import store_key
from custom_components.battmind.management.value_checks import VALUE_RECHECK

from .conftest import BATTERY_FLOW, BATTERY_LEVEL, CONSUMPTION, PREFIX, PRICE, PRODUCTION, set_source_states
from .health_helpers import (  # noqa: F401 - with the fixtures
    HEALTH,
    KW_HISTORY,
    SHARE_HISTORY,
    _stop_watchers,
    clock,
    config_dir,
    entry,
    hourly_check,
    issue,
    plan,
    recorded,
    show_plan,
    start_watcher,
    stored,
)


# --- entity_units ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("unit", "flagged"),
    [("kVA", True), ("A", True), ("kW", False), ("W", False), ("kWh", False), ("Wh", False), ("", False), (None, False), ("MW", False)],
)
async def test_a_power_sensor_with_a_unit_the_code_can_not_read(hass: HomeAssistant, entry: MockConfigEntry, unit: str | None, flagged: bool) -> None:
    set_source_states(hass)
    attributes = {"device_class": "power"} | ({"unit_of_measurement": unit} if unit is not None else {})
    hass.states.async_set(BATTERY_FLOW, "0", attributes)
    await start_watcher(hass, entry)

    found = issue(hass, entry, "entity_units")
    assert (found is not None) == flagged
    if flagged:
        assert found.translation_placeholders["entities"] == f"- {BATTERY_FLOW} ({unit})"


async def test_a_battery_level_in_another_unit_than_percent(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    hass.states.async_set(BATTERY_LEVEL, "50", {"unit_of_measurement": "kWh"})
    await start_watcher(hass, entry)
    assert issue(hass, entry, "entity_units").translation_placeholders["entities"] == f"- {BATTERY_LEVEL} (kWh)"


async def test_a_sensor_without_a_state_keeps_its_verdict(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    watcher = await start_watcher(hass, entry)
    assert issue(hass, entry, "entity_units") is not None

    # unavailable is not a verdict: the repair stays, and so does the sensor's unit it was flagged with
    hass.states.async_set(PRODUCTION, "unavailable", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "entity_units") is not None

    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "entity_units") is None
    watcher.stop()


async def test_after_a_restart_an_unreadable_sensor_keeps_the_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """A new watcher remembers nothing: a sensor it can't read yet must not take the repair away."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    first = await start_watcher(hass, entry)
    first.stop()
    assert issue(hass, entry, "entity_units") is not None

    hass.states.async_set(PRODUCTION, "unavailable")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "entity_units") is not None

    # with every sensor readable and fine the repair goes
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "entity_units") is None


async def test_a_fixed_sensor_removes_the_repair_while_another_sensor_can_not_be_judged(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The repair lists the sensors it was raised for: the one that is fixed leaves it, an unreadable one that was never
    flagged does not keep it."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    await start_watcher(hass, entry)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(BATTERY_FLOW, "unavailable")
    await hourly_check(hass)
    assert issue(hass, entry, "entity_units") is None


# --- the unit repair keeps the sensors it lists -------------------------------------------------------------------------


async def test_the_flagged_sensors_are_kept_in_the_store(hass: HomeAssistant, entry: MockConfigEntry, hass_storage: dict[str, Any]) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    await start_watcher(hass, entry)
    assert stored(hass_storage, entry)["units_flagged"] == {PRODUCTION: "kVA"}


async def test_a_fixed_sensor_leaves_the_others_in_the_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "kVA"})
    hass.states.async_set(BATTERY_LEVEL, "50", {"unit_of_measurement": "kWh"})
    await start_watcher(hass, entry)
    assert issue(hass, entry, "entity_units").translation_placeholders["entities"].split("\n") == sorted(
        [f"- {PRODUCTION} (kVA)", f"- {BATTERY_LEVEL} (kWh)"]
    )

    hass.states.async_set(PRODUCTION, "0", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "entity_units").translation_placeholders["entities"] == f"- {BATTERY_LEVEL} (kWh)"


async def test_without_a_stored_list_an_unreadable_sensor_keeps_an_existing_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The store is gone: nothing says which sensors were flagged, so the repair stays until every sensor can be read."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_entity_units",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="entity_units",
        translation_placeholders={"prefix": PREFIX, "entities": f"- {PRODUCTION} (kVA)"},
    )
    set_source_states(hass)
    hass.states.async_set(BATTERY_FLOW, "unavailable")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "entity_units") is not None

    hass.states.async_set(BATTERY_FLOW, "0", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "entity_units") is None


async def test_a_unit_that_is_not_text_is_flagged_and_the_other_checks_still_run(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    hass.states.async_set(BATTERY_FLOW, "0", {"unit_of_measurement": 5})
    show_plan(hass, plan(30, 20))
    await start_watcher(hass, entry)
    assert issue(hass, entry, "entity_units").translation_placeholders["entities"] == f"- {BATTERY_FLOW} (5)"
    assert issue(hass, entry, "plan_not_followed") is not None


# --- power_without_unit, battery_level_fraction and price_unit_scale ----------------------------------------------------

WHOLE_HISTORY = [10, 20, 30, 40, 15, 25, 35, 45, 12, 18]  # whole numbers under 50: never judged, neither kW nor W


async def test_a_power_without_unit_that_looks_like_kw_is_a_repair(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    found = issue(hass, entry, "power_without_unit")
    assert found is not None
    assert found.translation_placeholders["entities"] == f"- {PRODUCTION} (≤ 4.2)"
    assert found.translation_placeholders["max"] == "50"
    assert found.translation_placeholders["days"] == "3"


async def test_a_power_sensor_with_a_unit_is_judged_without_history(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5", {"unit_of_measurement": "kW"})
    numbers = recorded({PRODUCTION: KW_HISTORY})
    with patch(f"{HEALTH}.units.async_recorded_numbers", numbers):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is None
    assert numbers.await_count == 0


async def test_a_power_sensor_that_gets_a_unit_clears_the_repair(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None

    hass.states.async_set(PRODUCTION, "1.5", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is None


async def test_a_power_above_fifty_in_watts_clears_the_repair(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None

    hass.states.async_set(PRODUCTION, "1200")
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is None


async def test_unclear_values_keep_the_power_repair(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None

    # the history can't be read now (no recorder): nothing is decided, the repair stays
    clock[0] += VALUE_RECHECK
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded(None)):
        await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is not None

    # unavailable is not a verdict either
    hass.states.async_set(PRODUCTION, "unavailable")
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is not None


async def test_without_a_recorder_nothing_is_raised(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is None


async def test_the_history_is_read_at_most_once_per_recheck(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    numbers = recorded({PRODUCTION: KW_HISTORY})
    with patch(f"{HEALTH}.units.async_recorded_numbers", numbers):
        await start_watcher(hass, entry)
        assert numbers.await_count == 1

        clock[0] += datetime.timedelta(hours=1)
        await hourly_check(hass)
        clock[0] += datetime.timedelta(hours=4)
        await hourly_check(hass)
        assert numbers.await_count == 1, "the verdict is kept for VALUE_RECHECK"

        clock[0] += datetime.timedelta(hours=1)
        await hourly_check(hass)
        assert numbers.await_count == 2
    assert issue(hass, entry, "power_without_unit") is not None


async def test_all_flagged_sensors_are_read_in_one_call(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    hass.states.async_set(BATTERY_FLOW, "2.0")
    numbers = recorded({PRODUCTION: KW_HISTORY, BATTERY_FLOW: KW_HISTORY})
    with patch(f"{HEALTH}.units.async_recorded_numbers", numbers):
        await start_watcher(hass, entry)
    assert numbers.await_count == 1
    assert sorted(numbers.await_args.args[1]) == sorted([PRODUCTION, BATTERY_FLOW])
    assert issue(hass, entry, "power_without_unit").translation_placeholders["entities"] == (
        f"- {BATTERY_FLOW} (≤ 4.2)\n- {PRODUCTION} (≤ 4.2)"
    )


async def test_a_flagged_power_sensor_is_kept_in_the_store(hass: HomeAssistant, entry: MockConfigEntry, hass_storage: dict[str, Any]) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        first = await start_watcher(hass, entry)
    assert stored(hass_storage, entry)["values_flagged"] == {PRODUCTION: "power_without_unit"}
    first.stop()

    # a new watcher can't read the sensor yet: the repair stays
    hass.states.async_set(PRODUCTION, "unavailable")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None
    hass.states.async_set(PRODUCTION, "1.5", {"unit_of_measurement": "W"})
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is None


async def test_a_battery_level_that_is_a_share_is_a_repair_until_it_is_a_percentage(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(BATTERY_LEVEL, "0.85", {"unit_of_measurement": "%"})
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({BATTERY_LEVEL: SHARE_HISTORY})):
        await start_watcher(hass, entry)
    found = issue(hass, entry, "battery_level_fraction")
    assert found is not None
    assert found.translation_placeholders["entities"] == f"- {BATTERY_LEVEL} (≤ 0.99)"
    assert found.translation_placeholders["days"] == "3"

    hass.states.async_set(BATTERY_LEVEL, "85", {"unit_of_measurement": "%"})
    await hourly_check(hass)
    assert issue(hass, entry, "battery_level_fraction") is None


@pytest.mark.parametrize(("attributes", "flagged"), [({"unit_of_measurement": "%"}, True), ({}, True), ({"unit_of_measurement": "kWh"}, False)])
async def test_the_unit_of_the_battery_level_decides_whether_it_is_judged(
    hass: HomeAssistant, entry: MockConfigEntry, clock, attributes: dict[str, str], flagged: bool
) -> None:
    set_source_states(hass)
    hass.states.async_set(BATTERY_LEVEL, "0.85", attributes)
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({BATTERY_LEVEL: SHARE_HISTORY})):
        await start_watcher(hass, entry)
    assert (issue(hass, entry, "battery_level_fraction") is not None) == flagged


async def test_a_price_in_a_subunit_is_a_repair_until_it_is_in_kr(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    units: dict[str, Any] = {"result": ([(PRICE, "øre/kWh")], True)}
    await start_watcher(hass, entry, price_units=lambda: units["result"])
    found = issue(hass, entry, "price_unit_scale")
    assert found is not None
    assert found.translation_placeholders["entities"] == f"- {PRICE} (øre/kWh)"

    units["result"] = ([], True)
    await hourly_check(hass)
    assert issue(hass, entry, "price_unit_scale") is None


async def test_a_price_provider_that_can_not_judge_keeps_the_repair(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    units: dict[str, Any] = {"result": ([(PRICE, "ct/kWh")], True)}
    await start_watcher(hass, entry, price_units=lambda: units["result"])
    assert issue(hass, entry, "price_unit_scale") is not None

    # no price provider yet, or a price sensor with no state: nothing is judged, so the repair stays
    units["result"] = None
    await hourly_check(hass)
    assert issue(hass, entry, "price_unit_scale") is not None
    units["result"] = ([], False)
    await hourly_check(hass)
    assert issue(hass, entry, "price_unit_scale") is not None


async def test_removing_the_entry_removes_the_value_and_price_repairs(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    for name in ("power_without_unit", "battery_level_fraction", "price_unit_scale", "consumption_frozen"):
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{entry.entry_id}_{name}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=name,
            translation_placeholders={"prefix": PREFIX},
        )
    remove_issues(hass, entry.entry_id)
    for name in ("power_without_unit", "battery_level_fraction", "price_unit_scale", "consumption_frozen"):
        assert issue(hass, entry, name) is None, name


# --- the value repairs: the stored list, the flapping, a failed read, the language of the numbers ------------------------


async def test_a_fixed_value_sensor_is_deleted_while_another_is_unclear(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None

    hass.states.async_set(PRODUCTION, "1200")  # fixed: positively fine
    hass.states.async_set(BATTERY_FLOW, "unavailable")  # never flagged, and can't be judged now
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is None


async def test_a_fresh_start_without_a_store_knows_its_list_so_a_fixed_sensor_removes_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    """No store and no repair in the registry: nothing could have been forgotten, so the list starts known. A sensor that is
    never judged (whole numbers under 50 W) must not keep the repair of another sensor once that one is fixed."""
    set_source_states(hass)
    hass.states.async_set(CONSUMPTION, "20")  # no unit, whole numbers under 50: never judged
    hass.states.async_set(PRODUCTION, "1.5")  # no unit, kW-like: flagged
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({CONSUMPTION: WHOLE_HISTORY, PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None
    assert "power_without_unit" in stored(hass_storage, entry)["values_known"]

    hass.states.async_set(PRODUCTION, "1.5", {"unit_of_measurement": "kW"})  # the sensor gets a unit: fine
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({CONSUMPTION: WHOLE_HISTORY})):
        await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is None


async def test_a_fixed_value_sensor_is_deleted_after_a_restart_while_another_is_unclear(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        first = await start_watcher(hass, entry)
    assert stored(hass_storage, entry)["values_flagged"] == {PRODUCTION: "power_without_unit"}
    first.stop()

    # the list is read from the store again: the fixed sensor is judged, the unclear one is not flagged
    hass.states.async_set(PRODUCTION, "1200")
    hass.states.async_set(BATTERY_FLOW, "unavailable")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is None


async def test_without_a_stored_list_an_unclear_sensor_keeps_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        first = await start_watcher(hass, entry)
    first.stop()

    # the store is lost: without a known list an unclear sensor keeps the repair, as before
    hass_storage.pop(store_key(entry.entry_id), None)
    hass.states.async_set(PRODUCTION, "1200")
    hass.states.async_set(BATTERY_FLOW, "unavailable")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None


async def test_the_repair_text_follows_the_flagged_list_and_keeps_the_ignore(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    hass.states.async_set(BATTERY_FLOW, "2.0")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY, BATTERY_FLOW: KW_HISTORY})):
        await start_watcher(hass, entry)
    found = issue(hass, entry, "power_without_unit")
    assert found.translation_placeholders["entities"].count("\n") == 1

    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_power_without_unit", True)
    hass.states.async_set(BATTERY_FLOW, "1200")
    await hourly_check(hass)
    found = issue(hass, entry, "power_without_unit")
    assert found.translation_placeholders["entities"] == f"- {PRODUCTION} (≤ 4.2)"
    assert found.dismissed_version is not None, "the Ignore of the user stays"


async def test_a_fine_state_clears_the_cached_verdict_so_an_old_true_is_not_raised_again(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None

    hass.states.async_set(PRODUCTION, "1200")
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is None

    # an hour later it reads like kW again, but the False of the 1200 is kept until VALUE_RECHECK: the history is not read again
    clock[0] += datetime.timedelta(hours=1)
    hass.states.async_set(PRODUCTION, "1.5")
    history = recorded({PRODUCTION: [*KW_HISTORY, 1200.0]})
    with patch(f"{HEALTH}.units.async_recorded_numbers", history):
        await hourly_check(hass)
    history.assert_not_awaited()
    assert issue(hass, entry, "power_without_unit") is None


async def test_a_lost_store_keeps_a_repair_whose_sensor_was_never_judged(hass: HomeAssistant, entry: MockConfigEntry, hass_storage: dict[str, Any], clock) -> None:
    """The known list is per repair: a battery level judged in a check says nothing about the power sensor, which was never judged."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        first = await start_watcher(hass, entry)
    first.stop()
    assert issue(hass, entry, "power_without_unit") is not None

    # the store is lost; the power sensor is unavailable, and the battery level is a share
    hass_storage.pop(store_key(entry.entry_id), None)
    hass.states.async_set(PRODUCTION, "unavailable")
    hass.states.async_set(BATTERY_LEVEL, "0.85", {"unit_of_measurement": "%"})
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({BATTERY_LEVEL: SHARE_HISTORY})):
        await start_watcher(hass, entry)
        assert issue(hass, entry, "battery_level_fraction") is not None
        assert stored(hass_storage, entry)["values_known"] == ["battery_level_fraction"]
        await hourly_check(hass)

    assert issue(hass, entry, "power_without_unit") is not None, "the power sensor was never judged, so its repair stays"


async def test_a_store_without_a_known_list_is_read_as_unknown(hass: HomeAssistant, entry: MockConfigEntry, hass_storage: dict[str, Any], clock) -> None:
    """A store with values_flagged and no values_known is not read as complete: the flagged sensor is fine now, but the
    unclear sensor is not judged, so the repair stays until every sensor of it is judged."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        first = await start_watcher(hass, entry)
    first.stop()
    assert issue(hass, entry, "power_without_unit") is not None
    assert "power_without_unit" in stored(hass_storage, entry)["values_known"]

    del hass_storage[store_key(entry.entry_id)]["data"]["values_known"]
    hass.states.async_set(PRODUCTION, "1200")
    hass.states.async_set(BATTERY_FLOW, "unavailable")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None
    assert "power_without_unit" not in stored(hass_storage, entry)["values_known"]


async def test_a_malformed_entry_in_the_flagged_list_makes_the_known_lists_unknown(
    hass: HomeAssistant, entry: MockConfigEntry, hass_storage: dict[str, Any], clock
) -> None:
    """An entry that is not a value repair means the store was not read intact: no list is known, so the unclear sensor keeps
    the repair."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        first = await start_watcher(hass, entry)
    first.stop()
    assert issue(hass, entry, "power_without_unit") is not None

    hass_storage[store_key(entry.entry_id)]["data"]["values_flagged"]["sensor.old_sensor"] = "some_other_repair"
    hass.states.async_set(PRODUCTION, "1200")
    hass.states.async_set(BATTERY_FLOW, "unavailable")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None
    assert "power_without_unit" not in stored(hass_storage, entry)["values_known"]


async def test_a_lost_store_keeps_a_repair_until_every_sensor_of_it_is_judged(
    hass: HomeAssistant, entry: MockConfigEntry, hass_storage: dict[str, Any], clock
) -> None:
    """Two power sensors in one repair and the store lost: the flagged one is fixed, the other is unavailable, so the repair
    stays; once the other one is judged fine, the repair goes."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    hass.states.async_set(BATTERY_FLOW, "2.0")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY, BATTERY_FLOW: KW_HISTORY})):
        first = await start_watcher(hass, entry)
    first.stop()
    assert issue(hass, entry, "power_without_unit") is not None

    hass_storage.pop(store_key(entry.entry_id), None)
    hass.states.async_set(PRODUCTION, "1200")
    hass.states.async_set(BATTERY_FLOW, "unavailable")
    await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit") is not None
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is not None, "the other sensor is not judged yet"

    hass.states.async_set(BATTERY_FLOW, "1200")
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit") is None


async def test_a_failed_history_read_is_logged_once_and_not_retried_before_the_recheck(
    hass: HomeAssistant, entry: MockConfigEntry, clock, caplog: pytest.LogCaptureFixture
) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)

    numbers = AsyncMock(side_effect=RuntimeError("the recorder is busy"))
    with patch(f"{HEALTH}.units.async_recorded_numbers", numbers), caplog.at_level(logging.DEBUG, logger=HEALTH):
        clock[0] += VALUE_RECHECK
        await hourly_check(hass)
        assert numbers.await_count == 1
        clock[0] += datetime.timedelta(hours=1)
        await hourly_check(hass)
        assert numbers.await_count == 1, "the failed read is not repeated before VALUE_RECHECK"
        clock[0] += VALUE_RECHECK
        await hourly_check(hass)
        assert numbers.await_count == 2

    assert issue(hass, entry, "power_without_unit") is not None, "the verdicts are kept"
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING and "could not read the history" in record.getMessage()]
    assert len(warnings) == 1
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_the_numbers_of_the_repair_text_follow_the_language_of_home_assistant(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    hass.config.language = "da"
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    found = issue(hass, entry, "power_without_unit")
    assert found.translation_placeholders["entities"] == f"- {PRODUCTION} (≤ 4,2)"
    assert found.translation_placeholders["max"] == "50"


async def test_the_highest_value_seen_is_the_current_value_when_it_is_above_the_history(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        await start_watcher(hass, entry)
    hass.states.async_set(PRODUCTION, "4.9")  # no new history read: the clock is not moved
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit").translation_placeholders["entities"] == f"- {PRODUCTION} (≤ 4.9)"
    hass.states.async_set(PRODUCTION, "2.0")  # lower again, still no new history read: the highest value seen stays
    await hourly_check(hass)
    assert issue(hass, entry, "power_without_unit").translation_placeholders["entities"] == f"- {PRODUCTION} (≤ 4.9)"


async def test_the_highest_value_seen_is_rounded_up_so_it_is_never_below_the_value(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: [*KW_HISTORY, 4.234]})):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit").translation_placeholders["entities"] == f"- {PRODUCTION} (≤ 4.24)"


async def test_a_flagged_sensor_without_a_known_highest_value_shows_no_number(
    hass: HomeAssistant, entry: MockConfigEntry, hass_storage: dict[str, Any], clock
) -> None:
    """After a restart with the history not readable, the highest value is not known: the current value alone would be
    below it, so no number is shown."""
    set_source_states(hass)
    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", recorded({PRODUCTION: KW_HISTORY})):
        first = await start_watcher(hass, entry)
    first.stop()

    hass.states.async_set(PRODUCTION, "1.5")
    with patch(f"{HEALTH}.units.async_recorded_numbers", AsyncMock(side_effect=RuntimeError("the recorder is busy"))):
        await start_watcher(hass, entry)
    assert issue(hass, entry, "power_without_unit").translation_placeholders["entities"] == f"- {PRODUCTION}"


def test_the_highest_value_seen_is_said_without_sign_in_every_language() -> None:
    component = Path(__file__).parents[1] / "custom_components" / "battmind"
    phrases = {"strings": "without sign", "da": "uden fortegn", "de": "ohne Vorzeichen", "en": "without sign", "pl": "bez znaku", "uk": "без знака",
               "nl": "zonder teken", "sv": "utan tecken", "nb": "uten fortegn", "fr": "sans signe", "fi": "ilman etumerkkiä", "es": "sin signo", "it": "senza segno"}
    for path in [component / "strings.json", *(component / "translations").glob("*.json")]:
        issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
        for key in ("power_without_unit", "battery_level_fraction"):
            text = issues[key]["description"]
            language = "strings" if path.name == "strings.json" else path.stem
            assert phrases[language] in text, (path.name, key)


async def test_the_price_units_of_the_real_price_provider_raise_and_clear_the_repair(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    assert coordinator._price_unit_problems() == ([], True)

    state = hass.states.get(PRICE)
    hass.states.async_set(PRICE, state.state, {**state.attributes, "unit_of_measurement": "øre/kWh"})
    assert coordinator._price_unit_problems() == ([(PRICE, "øre/kWh")], True)
    await hourly_check(hass)
    found = issue(hass, loaded_entry, "price_unit_scale")
    assert found is not None
    assert found.translation_placeholders["entities"] == f"- {PRICE} (øre/kWh)"

    state = hass.states.get(PRICE)
    hass.states.async_set(PRICE, state.state, {**state.attributes, "unit_of_measurement": "kr/kWh"})
    await hourly_check(hass)
    assert issue(hass, loaded_entry, "price_unit_scale") is None


async def test_without_a_price_provider_the_lifecycle_judges_no_price(hass: HomeAssistant, loaded_entry: MockConfigEntry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    monkeypatch.setattr(coordinator, "engine", None)
    assert coordinator._price_unit_problems() is None


# --- sell_price_near_buy ------------------------------------------------------------------------------------------------


async def test_a_sell_price_near_the_buy_price_is_a_repair_that_clears_itself(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    verdict: dict[str, Any] = {"value": (24, 23)}
    await start_watcher(hass, entry, sell_near_buy=lambda: verdict["value"])
    found = issue(hass, entry, "sell_price_near_buy")
    assert found is not None and found.translation_placeholders["judged"] == "24"
    assert found.translation_placeholders["near"] == "23"
    # the sell price is clearly below the buy price now: the repair is gone
    verdict["value"] = (24, 2)
    await hourly_check(hass)
    assert issue(hass, entry, "sell_price_near_buy") is None
    # not enough real hours yet is no verdict: a repair that is there stays, and one that is not is not raised
    verdict["value"] = (24, 23)
    await hourly_check(hass)
    verdict["value"] = None
    await hourly_check(hass)
    assert issue(hass, entry, "sell_price_near_buy") is not None


async def test_a_fixed_solar_sell_price_or_no_sell_sensor_is_never_the_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await start_watcher(hass, entry, sell_near_buy=lambda: (0, 0))  # judged nothing: nothing is raised, nothing kept
    assert issue(hass, entry, "sell_price_near_buy") is None


async def test_a_sell_price_that_is_mostly_below_the_buy_price_is_not_a_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    verdict: dict[str, Any] = {"value": (24, 23)}
    await start_watcher(hass, entry, sell_near_buy=lambda: verdict["value"])
    assert issue(hass, entry, "sell_price_near_buy") is not None
    # 83 %: between the two shares, no clear answer: the repair stays as it is (hysteresis)
    verdict["value"] = (24, 20)
    await hourly_check(hass)
    assert issue(hass, entry, "sell_price_near_buy") is not None
    # under half of the hours near the buy price: a clear answer, the repair goes
    verdict["value"] = (24, 10)
    await hourly_check(hass)
    assert issue(hass, entry, "sell_price_near_buy") is None


async def test_a_removed_sell_sensor_clears_the_near_buy_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    verdict: dict[str, Any] = {"value": (24, 23)}
    await start_watcher(hass, entry, sell_near_buy=lambda: verdict["value"])
    assert issue(hass, entry, "sell_price_near_buy") is not None
    verdict["value"] = (0, 0)  # the wrong sensor is removed: nothing to judge by the configuration
    await hourly_check(hass)
    assert issue(hass, entry, "sell_price_near_buy") is None
