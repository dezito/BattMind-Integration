"""The hours the user chooses in Home Assistant: the action choose_hours, the selects and buttons, and what is kept over a restart.

What a choice does to the plan: test_grid_hours.py.
"""
from __future__ import annotations

import asyncio
import datetime
import json
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.coordinator import grid_hours as module
from custom_components.battmind.management.backup import _collect_settings
from custom_components.battmind.management.dashboard_build import unsupported_entities
from custom_components.battmind.management.debug_export import snapshot_dict
from custom_components.battmind.management.hour_choice_store import async_load_hour_choices, async_remove_hour_choices, store_key
from custom_components.battmind.management.notifier import CATEGORIES
from custom_components.battmind.services import CHOOSE_HOURS_SCHEMA
from custom_components.battmind.utils.codec import decode
from custom_components.battmind.utils.grid_hours import AUTOMATIC, CHARGE, HOUR, NO_CHARGE, UTC, clock_text

from .conftest import PREFIX

SENSOR = f"sensor.{PREFIX}_powerwall_action"
HOUR_SELECT, ACTION_SELECT = f"select.{PREFIX}_chosen_hour", f"select.{PREFIX}_chosen_hour_action"
APPLY, CLEAR = f"button.{PREFIX}_apply_chosen_hour", f"button.{PREFIX}_clear_chosen_hours"


async def choose(hass: HomeAssistant, start=None, choice: str = CHARGE, hours: int = 1, **kwargs) -> list[dict]:
    data = {"choice": choice, "hours": hours, **kwargs}
    if start is not None:
        data["start"] = start
    answer = await hass.services.async_call(DOMAIN, "choose_hours", data, blocking=True, return_response=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(answer) == {"choices"}
    return answer["choices"]


_first_hour: list[datetime.datetime] = []  # the hour the test first asked from


@pytest.fixture(autouse=True)
def new_first_hour() -> None:
    _first_hour.clear()


def ahead(hours: int) -> datetime.datetime:
    """The UTC start of the hour that many hours from now: from the same hour in all of a test, also when the clock passes one meanwhile."""
    if not _first_hour:
        _first_hour.append(module.hour_start(dt_util.utcnow(), dt_util.get_default_time_zone()))
    return _first_hour[0] + hours * HOUR


async def pick(hass: HomeAssistant, entity_id: str, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": entity_id, "option": option}, blocking=True)


async def press(hass: HomeAssistant, entity_id: str, **kwargs) -> None:
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True, **kwargs)
    await hass.async_block_till_done(wait_background_tasks=True)


def test_the_schema_takes_1_to_24_hours_and_the_three_choices() -> None:
    assert CHOOSE_HOURS_SCHEMA({"choice": "charge"})["hours"] == 1
    for wrong in ({"hours": 0}, {"hours": 25}, {"choice": "sell"}, {"start": "tomorrow"}):
        with pytest.raises(vol.Invalid):
            CHOOSE_HOURS_SCHEMA({"choice": "charge", **wrong})
    with pytest.raises(vol.Invalid):
        CHOOSE_HOURS_SCHEMA({"hours": 2})


async def test_the_action_chooses_hours_answers_and_clears(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    assert hass.states.get(SENSOR).attributes.get("grid_hours") is None  # nothing chosen, no quiet hours
    tz = dt_util.get_default_time_zone()
    # a local time without an offset, as the action's form gives it; the minutes don't count
    local = (ahead(3) + datetime.timedelta(minutes=25)).astimezone(tz).replace(tzinfo=None)
    chosen = await choose(hass, local, NO_CHARGE, 2)
    assert [(datetime.datetime.fromisoformat(item["start"]), item["choice"], item["result"]) for item in chosen] == [
        (ahead(3), NO_CHARGE, "no_charge"), (ahead(4), NO_CHARGE, "no_charge"),
    ]
    assert all(clock_text(ahead(3 + index), tz) in item["text"] for index, item in enumerate(chosen))
    # the plan it answered with is the one on the sensor and in the overview
    assert hass.states.get(SENSOR).attributes["grid_hours"]["chosen"] == chosen
    assert chosen[0]["text"] in coordinator.attributes["overview"]["overview"]
    assert coordinator.engine.grid_hour_decision(local) == "skipped"
    # a new choice replaces the one of its hour only
    chosen = await choose(hass, ahead(4).astimezone(tz).replace(tzinfo=None), CHARGE)
    assert [item["choice"] for item in chosen] == [NO_CHARGE, CHARGE]
    # automatic takes the choice of the hour away, and without a start all of them
    chosen = await choose(hass, ahead(3).isoformat(), AUTOMATIC)
    assert [datetime.datetime.fromisoformat(item["start"]) for item in chosen] == [ahead(4)]
    assert await choose(hass, None, AUTOMATIC) == []
    assert hass.states.get(SENSOR).attributes.get("grid_hours") is None and coordinator.grid_choices == {}


async def test_only_whole_requests_inside_the_plan_are_taken(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    end = coordinator.plan_hours()[-1]
    for start, hours, choice, key in (
        (ahead(-1), 1, CHARGE, "hours_not_in_plan"),  # over
        (end + HOUR, 1, CHARGE, "hours_not_in_plan"),
        (end, 2, NO_CHARGE, "hours_not_in_plan"),  # one of the two is outside: neither is chosen
        (None, 1, CHARGE, "hours_not_valid"),
    ):
        with pytest.raises(ServiceValidationError) as refused:
            await choose(hass, start.isoformat() if start else None, choice, hours)
        assert refused.value.translation_key == key
    assert coordinator.grid_choices == {}
    assert len(await choose(hass, end.isoformat(), NO_CHARGE)) == 1


async def test_the_action_names_what_it_can_not_do(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    with pytest.raises(ServiceValidationError) as unknown:
        await choose(hass, ahead(2).isoformat(), config_entry_id="missing")
    assert unknown.value.translation_key == "entry_not_loaded"
    coordinator = loaded_entry.runtime_data
    monkeypatch.setattr(coordinator, "started", False)
    with pytest.raises(ServiceValidationError) as starting:
        await choose(hass, ahead(2).isoformat())
    assert starting.value.translation_key == "history_not_ready" and coordinator.grid_choices == {}
    monkeypatch.setattr("custom_components.battmind.services._coordinators", lambda hass, call: [coordinator, coordinator])
    with pytest.raises(ServiceValidationError) as several:
        await choose(hass, ahead(2).isoformat())
    assert several.value.translation_key == "choose_instance"


async def test_everyone_may_choose_like_hold_battery(hass: HomeAssistant, loaded_entry, hass_read_only_user) -> None:
    await hass.services.async_call(
        DOMAIN, "choose_hours", {"start": ahead(2).isoformat(), "choice": NO_CHARGE}, blocking=True, context=Context(user_id=hass_read_only_user.id)
    )
    assert list(loaded_entry.runtime_data.grid_choices) == [ahead(2)]


async def test_the_dashboard_chooses_with_two_selects_and_a_button(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    state = hass.states.get(HOUR_SELECT)
    tz = dt_util.get_default_time_zone()
    assert state.state == "unknown" and state.attributes["choices"] == []
    assert state.attributes["options"][:3] == [clock_text(ahead(index), tz) for index in range(3)]
    assert len(state.attributes["options"]) <= 48
    assert hass.states.get(ACTION_SELECT).state == CHARGE and hass.states.get(ACTION_SELECT).attributes["options"] == [CHARGE, NO_CHARGE, AUTOMATIC]
    with pytest.raises(ServiceValidationError) as nothing:
        await press(hass, APPLY)
    assert nothing.value.translation_key == "hours_not_picked"
    await pick(hass, HOUR_SELECT, clock_text(ahead(2), tz))
    await pick(hass, ACTION_SELECT, NO_CHARGE)
    assert coordinator.grid_choices == {}  # the selects alone change nothing
    await press(hass, APPLY)
    assert coordinator.grid_choices == {ahead(2): NO_CHARGE}
    state = hass.states.get(HOUR_SELECT)
    assert state.state == clock_text(ahead(2), tz) and [item["choice"] for item in state.attributes["choices"]] == [NO_CHARGE]
    await press(hass, CLEAR)
    assert coordinator.grid_choices == {} and hass.states.get(HOUR_SELECT).attributes["choices"] == []
    # an hour that is over is not picked any more, and never another hour instead
    coordinator.chosen_hour_start = ahead(-1)
    with pytest.raises(ServiceValidationError):
        await press(hass, APPLY)
    assert coordinator.grid_choices == {}


async def test_a_choice_survives_a_reload_and_goes_when_the_entry_is_removed(hass: HomeAssistant, loaded_entry) -> None:
    await choose(hass, ahead(2).isoformat(), NO_CHARGE)
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = loaded_entry.runtime_data
    assert coordinator.grid_choices == {ahead(2): NO_CHARGE}
    # in the first plan already
    assert [item["choice"] for item in hass.states.get(SENSOR).attributes["grid_hours"]["chosen"]] == [NO_CHARGE]
    await async_remove_hour_choices(hass, loaded_entry.entry_id)
    assert await async_load_hour_choices(hass, loaded_entry.entry_id) == {}


async def test_the_stored_hours_that_are_over_or_not_readable_are_left_out(hass: HomeAssistant, loaded_entry, hass_storage) -> None:
    entry_id = loaded_entry.entry_id
    assert await hass.config_entries.async_unload(entry_id)
    hass_storage[store_key(entry_id)] = {"version": 1, "key": store_key(entry_id), "data": {"hours": {
        ahead(-1).isoformat(): CHARGE, ahead(0).isoformat(): NO_CHARGE, ahead(2).isoformat(): "sell", "yesterday": CHARGE,
        ahead(3).replace(tzinfo=None).isoformat(): CHARGE,
    }}}
    assert await hass.config_entries.async_setup(entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.runtime_data.grid_choices == {ahead(0): NO_CHARGE}
    for broken in ([], {"hours": [1]}, None, "x"):
        hass_storage[store_key(entry_id)]["data"] = broken
        assert await async_load_hour_choices(hass, entry_id) == {}


async def test_a_choice_is_forgotten_when_its_hour_is_over(hass: HomeAssistant, loaded_entry, hass_storage) -> None:
    coordinator = loaded_entry.runtime_data
    await choose(hass, ahead(2).isoformat(), NO_CHARGE)
    coordinator.grid_choices = {ahead(-1): CHARGE, **coordinator.grid_choices}
    await coordinator._async_charge_if_needed()
    assert coordinator.grid_choices == {ahead(2): NO_CHARGE}
    assert hass_storage[store_key(loaded_entry.entry_id)]["data"] == {"hours": {ahead(2).isoformat(): NO_CHARGE}}


async def test_the_local_hours_around_the_clock_changes(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    first = datetime.datetime(2026, 10, 25, 0, tzinfo=UTC)  # 02:00 the first time
    clock = [first - 3 * HOUR]
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: clock[0])
    night = datetime.datetime(2026, 10, 25, 2)
    assert coordinator._first_hour(night) == first
    clock[0] = first + HOUR + datetime.timedelta(minutes=5)  # the first of the two is over: the second one is meant
    assert coordinator._first_hour(night) == first + HOUR
    assert coordinator._first_hour(datetime.datetime.fromisoformat("2026-10-25T02:30:00+02:00")) == first
    with pytest.raises(ServiceValidationError) as missing:  # the clocks go forward: there is no 02:00
        coordinator._first_hour(datetime.datetime(2027, 3, 28, 2))
    assert missing.value.translation_key == "hours_not_in_plan"
    # both of the two are offered, each with its own name
    clock[0] = first - HOUR
    flow = [{"hour": datetime.datetime(2026, 10, 25, hour), "battery_level": 50.0} for hour in range(1, 5)]
    monkeypatch.setitem(coordinator.attributes["powerwall_action"], "battery_level_flow", flow)
    assert coordinator.plan_hours() == [first + step * HOUR for step in range(-1, 4)]
    assert list(coordinator.hour_options()) == [
        "25/10 01:00", "25/10 02:00 (+02:00)", "25/10 02:00 (+01:00)", "25/10 03:00", "25/10 04:00",
    ]


async def test_the_backup_has_the_quiet_hours_and_not_the_chosen_hour(hass: HomeAssistant, loaded_entry) -> None:
    await pick(hass, ACTION_SELECT, NO_CHARGE)
    settings = _collect_settings(hass, loaded_entry.entry_id)
    assert settings["switch.quiet_hours"] == "off" and settings["switch.quiet_hours_charge_when_needed"] == "on"
    assert {"time.quiet_hours_start", "time.quiet_hours_end"} <= set(settings)
    assert not [key for key in settings if "chosen_hour" in key]


async def test_the_debug_export_can_replay_the_choices(hass: HomeAssistant, loaded_entry) -> None:
    await choose(hass, ahead(2).isoformat(), NO_CHARGE)
    coordinator = loaded_entry.runtime_data
    assert decode(snapshot_dict(coordinator.debug.planning["snapshot"]))["grid_choices"] == {ahead(2): NO_CHARGE}
    json.dumps(coordinator.engine.debug_state()["grid_hours_plan"])


def test_a_battery_without_grid_charging_shows_neither() -> None:
    hidden = unsupported_entities({"home": {"unsupported_actions": ["grid_charging"]}})
    assert {"switch.battmind_quiet_hours", "select.battmind_chosen_hour", "button.battmind_clear_chosen_hours"} <= hidden
    assert not {"switch.battmind_quiet_hours", "select.battmind_chosen_hour"} & unsupported_entities({"home": {"unsupported_actions": []}})


def test_the_missed_target_is_a_problem_push() -> None:
    assert CATEGORIES["level_target_closed"] == "problems"


async def test_the_new_entities_have_names(hass: HomeAssistant, loaded_entry) -> None:
    registry = er.async_get(hass)
    for entity_id in (HOUR_SELECT, ACTION_SELECT, APPLY, CLEAR, f"switch.{PREFIX}_quiet_hours", f"time.{PREFIX}_quiet_hours_start"):
        assert registry.async_get(entity_id) is not None and hass.states.get(entity_id).name


# --------------------------------------------------------------------------- #
# A plan that can't be made, and an entry that is unloaded meanwhile
# --------------------------------------------------------------------------- #


async def refused(hass: HomeAssistant, start: datetime.datetime, choice: str = NO_CHARGE) -> str:
    with pytest.raises(HomeAssistantError) as error:
        await choose(hass, start.isoformat(), choice)
    assert not isinstance(error.value, ServiceValidationError) and error.value.translation_domain == DOMAIN
    await hass.async_block_till_done(wait_background_tasks=True)
    return error.value.translation_key


@pytest.mark.parametrize("what", ["the data", "the calculation"])
async def test_a_choice_whose_plan_fails_is_kept_told_and_planned_later(hass: HomeAssistant, loaded_entry, what: str) -> None:
    coordinator = loaded_entry.runtime_data
    hour = ahead(3)
    broken = (
        patch.object(coordinator, "_async_snapshot", side_effect=RuntimeError("no data")) if what == "the data"
        else patch.object(coordinator.engine, "future_charging", side_effect=RuntimeError("no plan"))
    )
    with broken:
        assert await refused(hass, hour) == "hours_plan_failed"
        assert coordinator.grid_choices == {hour: NO_CHARGE}
        shown = hass.states.get(HOUR_SELECT).attributes["choices"]
        assert [(item["choice"], item["result"]) for item in shown] == [(NO_CHARGE, None)]
        assert await refused(hass, hour) == "hours_plan_failed"  # the same call again: the plan is still missing
    assert not (hass.states.get(SENSOR).attributes.get("grid_hours") or {}).get("chosen")
    # nothing has changed since, but the plan is made now
    assert [item["result"] for item in await choose(hass, hour.isoformat(), NO_CHARGE)] == ["no_charge"]
    assert hass.states.get(SENSOR).attributes["grid_hours"]["chosen"][0]["result"] == "no_charge"


async def test_the_regular_calculation_plans_a_choice_whose_plan_failed(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    with patch.object(coordinator, "_async_snapshot", side_effect=RuntimeError("no data")):
        assert await refused(hass, ahead(3)) == "hours_plan_failed"
    await coordinator._async_charge_if_needed()
    assert hass.states.get(SENSOR).attributes["grid_hours"]["chosen"][0]["result"] == "no_charge"


async def test_an_hour_closed_by_the_user_ends_the_charge_at_the_first_failure(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    coordinator.engine.last_powerwall_action = "grid_charging"
    with patch.object(coordinator, "_async_snapshot", side_effect=RuntimeError("no data")):
        assert await refused(hass, ahead(0)) == "hours_plan_failed"
    assert hass.states.get(SENSOR).state == "discharge_allowed"


async def slow_store(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """(the store has begun to write, it may finish)."""
    begun, go_on = asyncio.Event(), asyncio.Event()
    save = module.async_save_hour_choices

    async def slowly(*args) -> None:
        begun.set()
        await go_on.wait()
        await save(*args)

    monkeypatch.setattr(module, "async_save_hour_choices", slowly)
    return begun, go_on


async def test_a_choice_that_is_being_stored_is_there_after_the_reload(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    old, hour = loaded_entry.runtime_data, ahead(3)
    begun, go_on = await slow_store(monkeypatch)
    choosing = hass.async_create_task(old.async_choose_hours(hour, 1, NO_CHARGE))
    await begun.wait()
    waiting = hass.async_create_task(old.async_choose_hours(ahead(5), 1, NO_CHARGE))
    reload = hass.async_create_task(hass.config_entries.async_reload(loaded_entry.entry_id))
    for _ in range(20):
        await asyncio.sleep(0)
    go_on.set()
    assert await reload
    results = await asyncio.gather(choosing, waiting, return_exceptions=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    new = loaded_entry.runtime_data
    assert new is not old
    assert new.grid_choices == await async_load_hour_choices(hass, loaded_entry.entry_id) == {hour: NO_CHARGE}
    assert isinstance(results[1], ServiceValidationError) and results[1].translation_key == "history_not_ready"
    # the old entry writes nothing any more, also when an hour is over
    old.grid_choices = {ahead(-3): CHARGE}
    await old.async_expire_grid_choices()
    assert await async_load_hour_choices(hass, loaded_entry.entry_id) == {hour: NO_CHARGE}


async def test_a_choice_that_is_being_stored_does_not_come_back_after_the_removal(
    hass: HomeAssistant, loaded_entry, hass_storage, monkeypatch
) -> None:
    coordinator = loaded_entry.runtime_data
    begun, go_on = await slow_store(monkeypatch)
    choosing = hass.async_create_task(coordinator.async_choose_hours(ahead(3), 1, NO_CHARGE))
    await begun.wait()
    removal = hass.async_create_task(hass.config_entries.async_remove(loaded_entry.entry_id))
    for _ in range(20):
        await asyncio.sleep(0)
    go_on.set()
    await removal
    await asyncio.gather(choosing, return_exceptions=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert store_key(loaded_entry.entry_id) not in hass_storage


async def test_the_engine_is_told_when_the_main_fuse_holds_the_charge(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    assert (await coordinator._async_snapshot()).fuse_stops is False
    now = coordinator._local_now()
    coordinator.grid_limiter._note_held(True, now)
    assert (await coordinator._async_snapshot()).fuse_stops is True
    coordinator.grid_limiter._note_held(False, now)
    assert (await coordinator._async_snapshot()).fuse_stops is False
