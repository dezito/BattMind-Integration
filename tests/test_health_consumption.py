"""The health checks of the use of the house: a holiday that is forgotten, and a consumption sensor that is frozen."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
import asyncio
import dataclasses
import datetime
from typing import Any

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.health_checks import (
    CONSUMPTION_GRACE,
    FROZEN_AFTER,
    RECHECK_INTERVAL,
    SAVES_KEY,
    _frozen_value,
    _pending_saves,
    async_remove_health_store,
    store_key,
)

from .conftest import CONSUMPTION, MOCK_OPTIONS, PREFIX, set_source_states
from .health_helpers import (  # noqa: F401 - with the fixtures
    RAISED,
    TEXT_PLACEHOLDERS,
    _HOURS,
    _stop_watchers,
    age_consumption,
    clock,
    config_dir,
    entry,
    hourly_check,
    issue,
    plan,
    set_consumption,
    show_holiday,
    show_plan,
    start_watcher,
    stored,
)


# --- holiday_forgotten ----------------------------------------------------------------------------------------------

NEVER_LOW = {**RAISED, "kind": "normal", "changed": None, "level": 0.85, "up": 0}


async def test_a_home_again_verdict_is_a_repair_with_the_times(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    show_holiday(hass, RAISED)
    await start_watcher(hass, entry)
    found = issue(hass, entry, "holiday_forgotten")
    assert found is not None and not found.is_fixable and found.translation_key == "holiday_forgotten"
    assert found.translation_placeholders["since"] == "2026-12-25 00:00"
    assert found.translation_placeholders["changed"] == "2026-12-30 06:00"
    assert found.translation_placeholders["level"] == "10 %" and found.translation_placeholders["up"] == "8"


async def test_the_repair_clears_when_the_verdict_says_so_and_never_on_unknown(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    show_holiday(hass, RAISED)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "holiday_forgotten") is not None
    show_holiday(hass, {**RAISED, "found": None})  # unclear: the repair stays as it is
    await hourly_check(hass)
    assert issue(hass, entry, "holiday_forgotten") is not None
    show_holiday(hass, {**RAISED, "found": False})  # switch off, or the use low again
    await hass.async_block_till_done(wait_background_tasks=True)  # judged when it is published, not at the next hour
    assert issue(hass, entry, "holiday_forgotten") is None


async def test_a_use_that_never_fell_has_its_own_text_without_a_level_or_a_time(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    show_holiday(hass, NEVER_LOW)
    await start_watcher(hass, entry)
    found = issue(hass, entry, "holiday_forgotten")
    assert found is not None and found.translation_key == "holiday_forgotten_never_low"
    assert set(found.translation_placeholders) == TEXT_PLACEHOLDERS["holiday_forgotten_never_low"]
    assert found.translation_placeholders["since"] == "2026-12-25 00:00"


async def test_without_the_attribute_nothing_is_judged(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """An action sensor without holiday_check (before the first analysis) neither raises nor clears the repair."""
    set_source_states(hass)
    show_holiday(hass, None)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "holiday_forgotten") is None


# --- consumption_frozen: the house consumption sensor that shows the same value for FROZEN_AFTER -----------------------


def saved_frozen(hass_storage: dict[str, Any], entry: MockConfigEntry) -> Any:
    return (stored(hass_storage, entry) or {}).get("consumption_frozen")


def hold_health_writes(monkeypatch: pytest.MonkeyPatch, store: Store) -> tuple[asyncio.Event, asyncio.Event]:
    """The writes of one health store wait at a gate (on this instance only, so the class is left as the test storage has it).
    The write runs as a task of its own, as an executor job does: `entered` is set when a write starts, the write goes on once
    `gate` is set, and cancelling the save that started it does not stop it."""
    gate, entered = asyncio.Event(), asyncio.Event()
    written = store._async_write_data

    async def gated(data: dict) -> None:
        await gate.wait()
        await written(data)

    async def held(data: dict) -> None:
        write = asyncio.ensure_future(gated(data))
        entered.set()
        await asyncio.shield(write)

    monkeypatch.setattr(store, "_async_write_data", held)
    return gate, entered


async def remove_while_held(hass: HomeAssistant, entry: MockConfigEntry, gate: asyncio.Event) -> None:
    """Start the removal of the entry's health store while a write is held at the gate, check that it waits, then let the
    write go on and wait for the removal. The removal has run up to its first wait when this test continues."""
    under_way = asyncio.Event()

    async def removing() -> None:
        under_way.set()
        await async_remove_health_store(hass, entry.entry_id)

    removal = asyncio.ensure_future(removing())
    try:
        await under_way.wait()
        assert not removal.done(), "the store is not deleted while a save of it is still being written"
    finally:
        gate.set()
    await removal


async def test_a_consumption_that_is_the_same_for_six_hours_is_a_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)

    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and not found.is_fixable and found.severity == ir.IssueSeverity.WARNING
    assert found.translation_placeholders["entity"] == CONSUMPTION
    assert found.translation_placeholders["value"] == "413"  # number_text: three significant digits
    last_changed = hass.states.get(CONSUMPTION).last_changed
    assert found.translation_placeholders["since"] == dt_util.as_local(last_changed).strftime("%Y-%m-%d %H:%M")
    assert saved_frozen(hass_storage, entry) == {"entity": CONSUMPTION, "value": "412.7", "since": last_changed.isoformat()}


async def test_a_consumption_that_is_the_same_for_five_hours_is_no_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, datetime.timedelta(hours=5))
    await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


@pytest.mark.parametrize("state", ["unavailable", "unknown", "not a number"])
async def test_a_consumption_without_a_number_is_no_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], state: str
) -> None:
    set_source_states(hass)
    set_consumption(hass, state)
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


async def test_an_unavailable_consumption_keeps_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None

    set_consumption(hass, "unavailable")
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is not None
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"


async def test_the_frozen_value_keeps_the_repair_after_a_restart(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    since = issue(hass, entry, "consumption_frozen").translation_placeholders["since"]
    first.stop()

    # Home Assistant starts again: the sensor is set up with the same value, so its last_changed is new
    set_consumption(hass, "412.7")
    clock[0] = hass.states.get(CONSUMPTION).last_changed
    await start_watcher(hass, entry)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None
    assert found.translation_placeholders["since"] == since, "the earlier time of the saved value is shown"
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"


async def test_a_changed_value_deletes_the_repair(hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None

    set_consumption(hass, "412.70")  # the same number: the repair stays
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is not None

    clock[0] += CONSUMPTION_GRACE  # the grace is over: the next check judges the value
    set_consumption(hass, "415")
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


async def test_a_consumption_that_is_no_longer_configured_removes_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None
    first.stop()

    await start_watcher(hass, entry, config={**MOCK_OPTIONS, "power_consumption_entity_id": ""})
    assert issue(hass, entry, "consumption_frozen") is not None, "the grace keeps the repair"
    assert saved_frozen(hass_storage, entry) is not None
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)  # the configuration answer comes at the first check after the grace
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


async def test_a_replaced_consumption_sensor_removes_the_repair_of_the_old_one(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None
    first.stop()

    # another sensor is chosen: it is not frozen, and the repair was about the sensor that is no longer used
    hass.states.async_set("sensor.other_consumption", "100", {"unit_of_measurement": "W"})
    await start_watcher(hass, entry, config={**MOCK_OPTIONS, "power_consumption_entity_id": "sensor.other_consumption"})
    assert issue(hass, entry, "consumption_frozen") is not None, "the grace keeps the repair of the old sensor"
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


async def test_an_ignored_consumption_repair_stays_ignored(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_consumption_frozen", True)

    await hourly_check(hass)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.dismissed_version is not None


async def test_the_frozen_check_waits_until_home_assistant_has_started(hass: HomeAssistant, entry: MockConfigEntry, clock) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    hass.set_state(CoreState.starting)
    try:
        await start_watcher(hass, entry)
        assert issue(hass, entry, "consumption_frozen") is None
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done(wait_background_tasks=True)
    finally:
        hass.set_state(CoreState.running)
    assert issue(hass, entry, "consumption_frozen") is not None


@pytest.mark.parametrize("saved", [None, "412.7", {"entity": CONSUMPTION, "value": "412.7"}], ids=["missing", "not_a_dict", "no_time"])
async def test_a_lost_or_malformed_saved_value_keeps_the_repair_until_the_value_changes(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], saved: Any
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None
    first.stop()

    data = hass_storage[store_key(entry.entry_id)]["data"]
    if saved is None:
        data.pop("consumption_frozen")
    else:
        data["consumption_frozen"] = saved
    # the restart: during the grace the repair stays, and no baseline is taken from the lost or malformed store
    set_consumption(hass, "412.7")
    clock[0] = hass.states.get(CONSUMPTION).last_changed
    await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None

    # after the grace the first check takes the value seen as the baseline: the repair stays, and a later change removes it
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is not None
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"

    hass.states.async_set(CONSUMPTION, "420", {"unit_of_measurement": "W"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "consumption_frozen") is None


@pytest.mark.parametrize(
    "saved",
    [
        {"entity": CONSUMPTION, "value": "412.7", "since": "2026-11-20T10:00:00"},  # no time zone
        {"entity": CONSUMPTION, "value": "nan", "since": "2026-11-20T10:00:00+00:00"},
        {"entity": CONSUMPTION, "value": "inf", "since": "2026-11-20T10:00:00+00:00"},
        {"entity": "", "value": "412.7", "since": "2026-11-20T10:00:00+00:00"},
        {"entity": CONSUMPTION, "value": "412.7", "since": 1234},
        None,
    ],
    ids=["no_time_zone", "nan", "inf", "no_entity", "since_not_text", "missing"],
)
def test_a_saved_frozen_value_that_is_not_in_the_shape_of_the_check_is_judged_anew(saved: Any) -> None:
    assert _frozen_value(saved) is None


async def test_a_saved_time_in_the_future_is_set_back_to_the_last_change(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    first.stop()

    hass_storage[store_key(entry.entry_id)]["data"]["consumption_frozen"] = {
        "entity": CONSUMPTION,
        "value": "412.7",
        "since": (dt_util.utcnow() + datetime.timedelta(days=1)).isoformat(),
    }
    set_consumption(hass, "412.7")
    last_changed = hass.states.get(CONSUMPTION).last_changed
    clock[0] = last_changed + FROZEN_AFTER
    await start_watcher(hass, entry)
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)  # the grace is over: the check sets the saved time back to the last change

    found = issue(hass, entry, "consumption_frozen")
    assert found is not None
    assert found.translation_placeholders["since"] == dt_util.as_local(last_changed).strftime("%Y-%m-%d %H:%M")
    assert saved_frozen(hass_storage, entry)["since"] == last_changed.isoformat()


async def test_a_value_that_changes_and_comes_back_between_two_checks_removes_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)  # the grace is over

    set_consumption(hass, "415")  # the change is seen as it happens, not at the next check
    set_consumption(hass, "412.7")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None

    clock[0] = hass.states.get(CONSUMPTION).last_changed  # the value is new now: not frozen for long
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


async def test_an_unavailable_consumption_that_comes_back_to_the_same_value_keeps_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    since = issue(hass, entry, "consumption_frozen").translation_placeholders["since"]

    set_consumption(hass, "unavailable")
    set_consumption(hass, "412.7")
    await hass.async_block_till_done(wait_background_tasks=True)
    await hourly_check(hass)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.translation_placeholders["since"] == since
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"


async def test_a_saved_time_keeps_the_repair_when_the_repair_is_gone_from_the_registry(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    since = issue(hass, entry, "consumption_frozen").translation_placeholders["since"]
    first.stop()
    ir.async_delete_issue(hass, DOMAIN, f"{entry.entry_id}_consumption_frozen")

    # a restart: the value was set again just now (last_changed starts again), the saved time is still six hours old
    set_consumption(hass, "412.7")
    await start_watcher(hass, entry)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.translation_placeholders["since"] == since


async def test_a_repair_that_names_another_sensor_is_removed_when_the_saved_value_is_lost(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None
    first.stop()
    hass_storage[store_key(entry.entry_id)]["data"].pop("consumption_frozen")

    # the sensor was changed in the options and the store was lost: the old sensor's repair is no longer right
    hass.states.async_set("sensor.other_consumption", "100", {"unit_of_measurement": "W"})
    clock[0] = hass.states.get("sensor.other_consumption").last_changed
    await start_watcher(hass, entry, config={**MOCK_OPTIONS, "power_consumption_entity_id": "sensor.other_consumption"})
    assert issue(hass, entry, "consumption_frozen") is not None, "the grace keeps the repair"
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


def restore_issue_as_after_a_restart(hass: HomeAssistant, entry: MockConfigEntry, name: str, **changes: Any) -> None:
    """The issue registry after a restart: a non-persistent issue comes back inactive with its texts unset (the way
    issue_registry._async_load builds it), so it still exists while its placeholders are None."""
    registry = ir.async_get(hass)
    key = (DOMAIN, f"{entry.entry_id}_{name}")
    registry.issues[key] = dataclasses.replace(
        registry.issues[key],
        active=False,
        breaks_in_ha_version=None,
        data=None,
        is_fixable=None,
        issue_domain=None,
        learn_more_url=None,
        severity=None,
        translation_key=None,
        translation_placeholders=None,
        **changes,
    )


async def test_a_restored_repair_without_placeholders_is_judged_by_the_six_hours_after_a_lost_store(
    hass: HomeAssistant, entry: MockConfigEntry, clock
) -> None:
    """The store is lost and the issue registry brought the repair back inactive, without its placeholders: a sensor that
    changed just now is not raised at once, and it is raised once it has shown the same value for six hours."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_consumption_frozen",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="consumption_frozen",
        translation_placeholders={"prefix": PREFIX, "entity": CONSUMPTION, "value": "413", "since": "2026-11-20 10:00"},
    )
    restore_issue_as_after_a_restart(hass, entry, "consumption_frozen", dismissed_version="2026.1.0")

    await start_watcher(hass, entry)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.active is False and found.translation_placeholders is None
    await hourly_check(hass)  # the check that a bare "the issue exists" would raise on
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.active is False and found.translation_placeholders is None

    age_consumption(hass, clock, FROZEN_AFTER)
    await hourly_check(hass)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.active is True
    assert found.translation_placeholders["entity"] == CONSUMPTION
    assert found.dismissed_version == "2026.1.0", "the user's ignore is kept"


async def test_a_save_from_a_state_change_survives_the_cancellation_of_the_entry_tasks(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unload cancels the background tasks of the entry; a save that the state listener started must still be written."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    watcher = await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)  # the grace is over, so the change below is an answer

    gate = asyncio.Event()
    written = watcher._store.async_save

    async def slow_save(data: Any) -> None:
        await gate.wait()
        await written(data)

    monkeypatch.setattr(watcher._store, "async_save", slow_save)
    set_consumption(hass, "415")  # the repair is deleted and the save is started
    for task in list(entry._background_tasks):  # what unload does
        task.cancel()
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert saved_frozen(hass_storage, entry) is None, "the save that was started is written"


async def test_a_restored_repair_without_placeholders_is_removed_by_a_change_once_its_baseline_is_kept(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    """The baseline of an unclear restored repair is what lets a later change remove it (the stale repair is cleaned up)."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_consumption_frozen",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="consumption_frozen",
        translation_placeholders={"prefix": PREFIX, "entity": CONSUMPTION, "value": "413", "since": "2026-11-20 10:00"},
    )
    restore_issue_as_after_a_restart(hass, entry, "consumption_frozen")

    await start_watcher(hass, entry)
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)  # the grace is over: the value seen first is the baseline (no placeholders, so nothing is raised)
    assert issue(hass, entry, "consumption_frozen").translation_placeholders is None
    assert saved_frozen(hass_storage, entry)["value"] == "412.7", "the value seen first is the baseline"

    set_consumption(hass, "415")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


async def test_a_save_still_running_when_the_entry_is_removed_is_written_before_the_store_is_deleted(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal waits for a save that is still running: otherwise the save writes the store again after it was deleted. The
    save is the one a state change starts (the listener's own task); its write is held in the store itself."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    watcher = await start_watcher(hass, entry)
    assert stored(hass_storage, entry) is not None
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)  # the grace is over, so the change below is an answer

    gate, entered = hold_health_writes(monkeypatch, watcher._store)
    set_consumption(hass, "415")  # the listener starts the save of the change, and its write waits at the gate
    await asyncio.wait_for(entered.wait(), timeout=10)
    await remove_while_held(hass, entry, gate)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert stored(hass_storage, entry) is None, "the save was written before the store was deleted, so the key is gone"


async def test_a_save_of_a_check_is_still_written_before_the_store_is_deleted_after_the_entry_stops(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unload stops the watcher and cancels its check while the check's save is being written: the write goes on, and the
    removal of the entry waits for it, so the store is deleted after the write and its key is gone."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    watcher = await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is None

    gate, entered = hold_health_writes(monkeypatch, watcher._store)
    try:
        age_consumption(hass, clock, FROZEN_AFTER)
        async_fire_time_changed(hass, dt_util.utcnow() + RECHECK_INTERVAL * next(_HOURS))  # the hourly check raises the repair
        await asyncio.wait_for(entered.wait(), timeout=10)  # the save of that repair is being written, at the gate
        watcher.stop()  # what unload does: the check is cancelled
        await remove_while_held(hass, entry, gate)
    finally:
        gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert stored(hass_storage, entry) is None, "the save was written before the store was deleted, so the key is gone"


async def restart_with_frozen_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, sensor_state: str, *, restored: bool = False
) -> None:
    """A repair for 412.7 that has been there for six hours, ignored by the user; then Home Assistant starts again and the
    house consumption sensor shows sensor_state. restored: the issue registry brings the repair back without its placeholders
    (as after a restart)."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_consumption_frozen", True)
    first.stop()
    if restored:
        restore_issue_as_after_a_restart(hass, entry, "consumption_frozen", dismissed_version="2026.1.0")

    set_consumption(hass, sensor_state)
    await start_watcher(hass, entry)


@pytest.mark.parametrize("restored", [False, True], ids=["repair_in_place", "repair_restored_without_placeholders"])
async def test_a_different_value_during_the_grace_keeps_the_repair_and_its_ignore(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], restored: bool
) -> None:
    """A sensor that shows 0 right after the start is no answer during the grace: the repair stays with its Ignore, and a check
    that reads the saved value again keeps it too."""
    await restart_with_frozen_repair(hass, entry, clock, "0", restored=restored)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.dismissed_version is not None
    assert found.translation_placeholders["value"] == "413"
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"

    set_consumption(hass, "412.7")
    await hourly_check(hass)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.dismissed_version is not None
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"


async def test_during_the_grace_a_restored_repair_with_ignore_survives_a_plan_check_and_a_change(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    """Grace, restored repair: the sensor starts at 0. One minute later the plan check runs while the sensor still reads 0, and
    then the sensor changes from 0 to a value (a real listener event, ignored during the grace). The repair is kept with its
    Ignore, its texts come from the store, and the store is unchanged."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    first = await start_watcher(hass, entry)
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_consumption_frozen", True)
    first.stop()
    restore_issue_as_after_a_restart(hass, entry, "consumption_frozen", dismissed_version="2026.1.0")

    set_consumption(hass, "0")  # Home Assistant starts with the sensor at 0
    clock[0] = hass.states.get(CONSUMPTION).last_changed
    await start_watcher(hass, entry)
    saved_before = stored(hass_storage, entry)

    clock[0] += datetime.timedelta(minutes=1)
    show_plan(hass, plan(0, 0))  # a check, while the sensor reads 0
    await hass.async_block_till_done(wait_background_tasks=True)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.active is True and found.dismissed_version == "2026.1.0"
    assert found.translation_placeholders["value"] == "413"

    hass.states.async_set(CONSUMPTION, "415", {"unit_of_measurement": "W"})  # 0 -> 415 during the grace: ignored
    await hass.async_block_till_done(wait_background_tasks=True)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.active is True and found.dismissed_version == "2026.1.0"
    assert stored(hass_storage, entry) == saved_before
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"


async def test_during_the_grace_a_real_change_to_zero_and_back_keeps_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    """The listener ignores every change during the grace: a real 412.7 -> 0 -> 412.7 sequence removes nothing."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None

    hass.states.async_set(CONSUMPTION, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(CONSUMPTION, "412.7", {"unit_of_measurement": "W"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "consumption_frozen") is not None
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"


async def test_a_different_number_during_the_grace_is_no_answer_and_the_first_check_after_it_decides(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    """A real change to another number during the grace: the listener ignores it and the repair is kept. Only the check after the
    grace can delete it, and it does."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "consumption_frozen") is not None

    hass.states.async_set(CONSUMPTION, "415", {"unit_of_measurement": "W"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "consumption_frozen") is not None
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"

    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


async def test_after_the_grace_a_real_change_of_the_sensor_removes_the_repair_at_once(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    await start_watcher(hass, entry)
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)  # the grace is over; the value is still the saved one
    assert issue(hass, entry, "consumption_frozen") is not None

    hass.states.async_set(CONSUMPTION, "415", {"unit_of_measurement": "W"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


async def test_a_lost_store_with_a_repair_for_this_sensor_takes_its_baseline_only_after_the_grace(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any]
) -> None:
    """The store is lost and the repair of this sensor is still open. During the grace neither a reading of 0 nor the real value
    is a baseline: the baseline is the value of the first check after the grace. A later change then removes the repair."""
    set_source_states(hass)
    set_consumption(hass, "0")
    started = hass.states.get(CONSUMPTION).last_changed
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_consumption_frozen",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="consumption_frozen",
        translation_placeholders={"prefix": PREFIX, "entity": CONSUMPTION, "value": "413", "since": "2026-11-20 10:00"},
    )
    clock[0] = started
    await start_watcher(hass, entry)
    assert saved_frozen(hass_storage, entry) is None

    clock[0] = started + datetime.timedelta(minutes=1)
    await hourly_check(hass)  # reads 0 during the grace: no baseline
    assert saved_frozen(hass_storage, entry) is None

    set_consumption(hass, "412.7")
    clock[0] = started + datetime.timedelta(minutes=10)
    await hourly_check(hass)  # the real value during the grace: still no baseline
    assert saved_frozen(hass_storage, entry) is None
    assert issue(hass, entry, "consumption_frozen") is not None

    clock[0] = started + CONSUMPTION_GRACE
    await hourly_check(hass)  # the first check after the grace takes the value seen now
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"
    since = hass.states.get(CONSUMPTION).last_changed
    assert issue(hass, entry, "consumption_frozen").translation_placeholders["since"] == dt_util.as_local(since).strftime("%Y-%m-%d %H:%M")

    hass.states.async_set(CONSUMPTION, "415", {"unit_of_measurement": "W"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


@pytest.mark.parametrize("later", ["0", "415"])
async def test_a_different_value_after_the_grace_deletes_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], later: str
) -> None:
    """The sensor shows 0 at the start, which the grace keeps. After the grace the first check that reads a number other than the
    saved one is the answer."""
    await restart_with_frozen_repair(hass, entry, clock, "0")
    assert issue(hass, entry, "consumption_frozen") is not None

    clock[0] += CONSUMPTION_GRACE
    if later != "0":
        set_consumption(hass, later)
    await hourly_check(hass)
    assert issue(hass, entry, "consumption_frozen") is None
    assert saved_frozen(hass_storage, entry) is None


@pytest.mark.parametrize("sensor_state", ["unavailable", "not a number"])
async def test_an_unclear_consumption_after_the_grace_keeps_the_saved_repair(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], sensor_state: str
) -> None:
    await restart_with_frozen_repair(hass, entry, clock, sensor_state)
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)
    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.dismissed_version is not None
    assert saved_frozen(hass_storage, entry)["value"] == "412.7"


@pytest.mark.parametrize("sensor_state", ["unavailable", "not a number"])
async def test_a_restored_repair_without_placeholders_and_a_lost_store_is_unchanged_while_the_sensor_is_unclear(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], sensor_state: str
) -> None:
    """The issue registry restored the repair without placeholders and the store is lost. An unavailable sensor or a text is no
    answer: the repair stays as it is (with its Ignore) and nothing about it is saved."""
    set_source_states(hass)
    set_consumption(hass, sensor_state)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_consumption_frozen",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="consumption_frozen",
        translation_placeholders={"prefix": PREFIX, "entity": CONSUMPTION, "value": "413", "since": "2026-11-20 10:00"},
    )
    restore_issue_as_after_a_restart(hass, entry, "consumption_frozen", dismissed_version="2026.1.0")

    await start_watcher(hass, entry)
    saved_before = stored(hass_storage, entry)
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)  # the grace is over: an unavailable sensor or a text is still no answer

    found = issue(hass, entry, "consumption_frozen")
    assert found is not None and found.active is False and found.translation_placeholders is None
    assert found.dismissed_version == "2026.1.0"
    assert stored(hass_storage, entry) == saved_before
    assert saved_frozen(hass_storage, entry) is None


async def test_a_cancelled_removal_does_not_cancel_the_saves_it_waits_for(
    hass: HomeAssistant, entry: MockConfigEntry, clock, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal waits for the saves of the entry with asyncio.wait: when the removal is cancelled, the saves stay running (gather
    would cancel them, so the store would not be written)."""
    set_source_states(hass)
    set_consumption(hass, "412.7")
    age_consumption(hass, clock, FROZEN_AFTER)
    watcher = await start_watcher(hass, entry)
    clock[0] += CONSUMPTION_GRACE
    await hourly_check(hass)

    gate, entered = hold_health_writes(monkeypatch, watcher._store)
    hass.states.async_set(CONSUMPTION, "415", {"unit_of_measurement": "W"})  # the listener starts a save, written at the gate
    await asyncio.wait_for(entered.wait(), timeout=10)
    saves = set(_pending_saves(hass, entry.entry_id))
    assert saves and not any(task.done() for task in saves)

    under_way = asyncio.Event()

    async def removing() -> None:
        under_way.set()
        await async_remove_health_store(hass, entry.entry_id)

    removal = asyncio.ensure_future(removing())
    await under_way.wait()  # the removal is waiting for the save now
    assert not removal.done()
    removal.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await removal
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not any(task.cancelled() for task in saves), "the cancelled removal did not cancel the saves it waited for"
    assert all(task.done() for task in saves)
    assert stored(hass_storage, entry) is not None, "the save was written; the cancelled removal did not delete the store"


async def test_a_removal_that_completes_forgets_the_saves_of_the_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    _pending_saves(hass, entry.entry_id)
    assert entry.entry_id in hass.data[SAVES_KEY]
    await async_remove_health_store(hass, entry.entry_id)
    assert entry.entry_id not in hass.data[SAVES_KEY]
