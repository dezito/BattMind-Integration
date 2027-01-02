"""battmind.hold_battery: a source keeps the battery from discharging for a few minutes (engine/battery_hold.py).

The plan's action is set directly where a test needs one (the engine's own state: a test of the hold, not of the planner).
"""
from __future__ import annotations

import asyncio
import datetime

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.battmind.const import BATTERY_HOLD_MAX_MINUTES, DOMAIN, build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.battery_hold import hold_effect
from custom_components.battmind.services import HOLD_BATTERY_SCHEMA

from .test_automation_test import _at, _run, _snap
from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, started_engine
from .test_max_age import plan_with_history

SUPPORTED = frozenset()
DEGREE_DEALER = "degree_dealer.living_room"
OTHER = "degree_dealer.kitchen"


def _plan(engine: BattMindEngine, action: str, old_energy: bool = False) -> None:
    """The plan's action as the test sets it (engine state), with the rule the plan would show."""
    engine.last_powerwall_action = action
    engine._published_action = action
    engine._plan_old_energy = old_energy
    engine._plan_rule = f"plan says {action}"


def _engine(options: dict | None = None) -> BattMindEngine:
    engine = started_engine(_at(12, 30), 50.0, options=options)
    _run(engine, _at(12, 30), engine.charge_if_needed, True)
    return engine


@pytest.mark.parametrize(
    ("action", "unsupported", "old_energy", "expected"),
    [
        ("discharge_allowed", SUPPORTED, False, ("force_solar_only_charging", None)),
        ("discharge_allowed", frozenset({"force_solar_only_charging"}), False, ("discharge_allowed", "not_supported")),
        ("discharge_allowed", SUPPORTED, True, ("discharge_allowed", "old_energy")),
        ("force_discharge", SUPPORTED, False, ("force_discharge", "planned_sale")),
        ("blocked_solar_charge", SUPPORTED, False, ("blocked_solar_charge", "blocked_solar_charge")),
        ("grid_charging", SUPPORTED, False, ("grid_charging", None)),
        ("battery_stopped", SUPPORTED, False, ("battery_stopped", None)),
        ("force_solar_only_charging", SUPPORTED, False, ("force_solar_only_charging", None)),
        ("", SUPPORTED, False, ("", "not_running")),
    ],
)
def test_the_published_action_while_held(action, unsupported, old_energy, expected) -> None:
    assert hold_effect(action, unsupported, old_energy) == expected


def test_a_hold_is_published_at_once_and_releasing_it_puts_the_plan_back() -> None:
    engine = _engine()
    _plan(engine, "discharge_allowed")
    held = _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert held.states["powerwall_action"] == "force_solar_only_charging"
    assert held.attributes["powerwall_action"]["held_by"] == [DEGREE_DEALER]
    assert held.attributes["powerwall_action"]["held_until"] == "2026-10-22T12:50:00+02:00"
    assert held.value["next_expiry"] == _utc(_at(12, 50))
    assert held.value["held"] is True and held.value["reason"] is None
    # the plan is not changed by the hold
    assert engine.last_powerwall_action == "discharge_allowed"
    released = _run(engine, _at(12, 41), engine.battery_hold_set, DEGREE_DEALER, 0)
    assert released.states["powerwall_action"] == "discharge_allowed"
    assert released.attributes["powerwall_action"]["held_by"] is None and released.attributes["powerwall_action"]["held_until"] is None
    assert released.value == {"held": False, "until": None, "reason": "released", "next_expiry": None}


def test_each_source_has_its_own_expiry_and_the_battery_is_released_after_the_last() -> None:
    engine = _engine()
    _plan(engine, "discharge_allowed")
    _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    second = _run(engine, _at(12, 40), engine.battery_hold_set, OTHER, 30)
    assert second.attributes["powerwall_action"]["held_by"] == [OTHER, DEGREE_DEALER]  # sorted
    assert second.value["until"] == "2026-10-22T13:10:00+02:00"
    # asking again replaces the source's expiry (12:45 + 10 min), it does not add to it
    renewed = _run(engine, _at(12, 45), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert renewed.value["until"] == "2026-10-22T12:55:00+02:00"
    # the first source ran out: the other still holds the battery, and the timer is for its expiry
    after_first = _run(engine, _at(12, 55, 1), engine.battery_hold_refresh)
    assert engine._published_action == "force_solar_only_charging"  # unchanged: nothing is written to the sensor
    assert after_first.attributes["powerwall_action"]["held_by"] == [OTHER]
    assert after_first.value["next_expiry"] == _utc(_at(13, 10))
    ended = _run(engine, _at(13, 10, 1), engine.battery_hold_refresh)
    assert ended.states["powerwall_action"] == "discharge_allowed"
    assert ended.attributes["powerwall_action"]["held_by"] is None
    assert engine._source_holds == {} and ended.value["next_expiry"] is None


def test_a_calculation_keeps_the_hold_and_says_why_in_the_rule() -> None:
    engine = _engine()
    _plan(engine, "discharge_allowed")
    _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    # this calculation plans a normal hour (this scenario's own plan is grid charging at 12:45): the plan's discharge hour
    engine.current_hour_in_charge_hours = lambda: None
    engine.current_period_in_force_discharge = lambda: None
    engine._current_hour_in = lambda key: _at(12) if key == "discharge_timestamps" else None
    result = _run(engine, _at(12, 45), engine.charge_if_needed, False)
    assert engine.last_powerwall_action == "discharge_allowed"
    assert result.states["powerwall_action"] == "force_solar_only_charging"
    rule = result.states["current_charging_rule"]
    assert DEGREE_DEALER in rule and "Afladning tilladt" in rule  # the hold's text, then the plan's rule (the test's texts are Danish)
    assert "ui.battery_hold" not in rule  # the text is translated, not the key
    assert "🧪" not in rule  # not the automation test's text
    assert engine.last_powerwall_action == "discharge_allowed"  # the plan's action stays what the plan decided
    # the hold changes what is published, so the plan check does not judge that time as the plan's action
    assert engine._plan_tally["action"] == "test"


def test_a_planned_sale_is_never_held() -> None:
    engine = _engine()
    _plan(engine, "force_discharge")
    answer = _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert answer.value["held"] is False and answer.value["until"] is None and answer.value["reason"] == "planned_sale"
    assert answer.states.get("powerwall_action", "force_discharge") == "force_discharge"
    assert answer.attributes.get("powerwall_action", {}).get("held_by") is None


def test_old_energy_that_must_leave_the_battery_is_not_held() -> None:
    engine = _engine()
    _plan(engine, "discharge_allowed", old_energy=True)
    answer = _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert answer.value["held"] is False and answer.value["reason"] == "old_energy"
    assert engine._published_action == "discharge_allowed"


def test_an_inverter_without_force_solar_only_charging_says_not_supported() -> None:
    engine = _engine({"unsupported_actions": ["force_solar_only_charging"]})
    _plan(engine, "discharge_allowed")
    answer = _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert answer.value["held"] is False and answer.value["until"] is None and answer.value["reason"] == "not_supported"
    assert engine._published_action == "discharge_allowed"


def test_a_battery_that_does_not_discharge_anyway_is_held_without_a_change() -> None:
    engine = _engine()
    _plan(engine, "grid_charging")
    answer = _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert answer.value["held"] is True and answer.value["until"] == "2026-10-22T12:50:00+02:00"
    assert answer.states.get("powerwall_action", "grid_charging") == "grid_charging"
    assert answer.attributes.get("powerwall_action", {}).get("held_by") is None  # nothing was changed by the hold


def test_the_automation_test_is_never_overridden() -> None:
    engine = _engine()
    _run(engine, _at(12, 40), engine.automation_test_hold, "discharge_allowed", 300)
    answer = _run(engine, _at(12, 41), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert answer.value["held"] is False and answer.value["reason"] == "automation_test"
    assert "powerwall_action" not in answer.states  # the test's own action stays on the sensor
    _run(engine, _at(12, 42), engine.automation_test_release)


def test_a_failing_calculation_keeps_the_hold_once_and_ends_it_at_the_second() -> None:
    engine = _engine()
    _plan(engine, "discharge_allowed")
    _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    _run(engine, _at(12, 42), engine._calculation_failed, "first failure")
    assert engine._published_action == "force_solar_only_charging" and engine._source_holds
    _run(engine, _at(12, 44), engine._calculation_failed, "second failure")
    assert engine._source_holds == {}
    assert engine._published_action == "discharge_allowed"


def test_a_hold_that_ran_out_is_dropped_by_the_next_calculation() -> None:
    engine = _engine()
    _plan(engine, "discharge_allowed")
    _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 1)
    result = _run(engine, _at(12, 41, 1), engine.charge_if_needed, False)
    assert result.states["powerwall_action"] == engine.last_powerwall_action
    assert engine._source_holds == {}


def test_a_restart_leaves_no_hold() -> None:
    engine = _engine()
    _plan(engine, "discharge_allowed")
    _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 60)
    fresh = BattMindEngine(build_config({**OPTIONS}), "test", TEXTS)
    assert fresh._source_holds == {}
    answer = _run(fresh, _at(12, 45), fresh.battery_hold_refresh, DEGREE_DEALER)
    assert answer.value == {"held": False, "until": None, "reason": "not_running", "next_expiry": None}


def test_the_schema_allows_0_to_60_minutes_and_a_source() -> None:
    base = {"config_entry_id": "abc", "source": DEGREE_DEALER}
    for minutes in (0, 1, BATTERY_HOLD_MAX_MINUTES):
        assert HOLD_BATTERY_SCHEMA({**base, "minutes": minutes})["minutes"] == minutes
    assert HOLD_BATTERY_SCHEMA({**base, "minutes": "5"})["minutes"] == 5
    for bad in (-1, BATTERY_HOLD_MAX_MINUTES + 1):
        with pytest.raises(vol.Invalid):
            HOLD_BATTERY_SCHEMA({**base, "minutes": bad})
    with pytest.raises(vol.Invalid):
        HOLD_BATTERY_SCHEMA({**base, "minutes": 5, "source": ""})
    with pytest.raises(vol.Invalid):
        HOLD_BATTERY_SCHEMA({"config_entry_id": "abc", "source": DEGREE_DEALER})  # minutes is required


async def test_the_service_answers_publishes_and_times_the_hold(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    answer = await hass.services.async_call(
        DOMAIN,
        "hold_battery",
        {"config_entry_id": loaded_entry.entry_id, "minutes": 10, "source": DEGREE_DEALER},
        blocking=True,
        return_response=True,
    )
    assert set(answer) == {"held", "until", "reason"}
    assert (answer["held"] and answer["until"]) or answer["reason"]  # held for the source, or why not
    assert coordinator._hold_expiry_unsub is not None  # the first expiry is timed
    # the expiry itself: the hold is over, the job releases it and no timer is left
    coordinator.engine._source_holds[DEGREE_DEALER] = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
    await coordinator._async_battery_hold_expired(datetime.datetime.now())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.engine._source_holds == {}
    assert coordinator._hold_expiry_unsub is None
    released = await hass.services.async_call(
        DOMAIN,
        "hold_battery",
        {"config_entry_id": loaded_entry.entry_id, "minutes": 0, "source": DEGREE_DEALER},
        blocking=True,
        return_response=True,
    )
    assert released["until"] is None and released["held"] is False


async def test_the_service_names_an_unknown_entry_with_a_translated_error(hass: HomeAssistant, loaded_entry) -> None:
    with pytest.raises(ServiceValidationError) as unknown:
        await hass.services.async_call(
            DOMAIN, "hold_battery", {"config_entry_id": "missing", "minutes": 5, "source": DEGREE_DEALER}, blocking=True, return_response=True
        )
    assert unknown.value.translation_key == "entry_not_loaded"


def _utc(moment: datetime.datetime) -> datetime.datetime:
    return moment.replace(tzinfo=TZ).astimezone(datetime.timezone.utc)


def _run_at_clock(engine: BattMindEngine, local: datetime.datetime, real: datetime.datetime, func, *args):
    """A job whose local time is local and whose real clock (UTC) is real: the two differ in the repeated hour."""
    snap = _snap(local)
    snap.now_utc = real.replace(tzinfo=datetime.timezone.utc)
    result = engine.run_job(snap, func, *args)
    assert result.error is None, result.error
    return result


def test_a_hold_ends_on_the_real_clock_when_the_clock_goes_back() -> None:
    """26 Oct 2026, 02:30 happens twice. 02:30 CEST (00:30 UTC) + 60 min is 02:30 CET (01:30 UTC), not 03:30."""
    engine = _engine()
    _plan(engine, "discharge_allowed")
    answer = _run_at_clock(engine, datetime.datetime(2026, 10, 25, 2, 30), datetime.datetime(2026, 10, 25, 0, 30), engine.battery_hold_set, DEGREE_DEALER, 60)
    assert answer.value["until"] == "2026-10-25T02:30:00+01:00"
    assert answer.value["next_expiry"] == datetime.datetime(2026, 10, 25, 1, 30, tzinfo=datetime.timezone.utc)
    _run_at_clock(engine, datetime.datetime(2026, 10, 25, 2, 59), datetime.datetime(2026, 10, 25, 1, 29), engine.battery_hold_refresh)
    assert list(engine._source_holds) == [DEGREE_DEALER]
    _run_at_clock(engine, datetime.datetime(2026, 10, 25, 2, 30), datetime.datetime(2026, 10, 25, 1, 30), engine.battery_hold_refresh)
    assert engine._source_holds == {}


def test_a_hold_ends_on_the_real_clock_when_the_clock_goes_forward() -> None:
    """29 Mar 2026: 01:50 CET (00:50 UTC) + 30 min is 03:20 CEST (01:20 UTC); the local clock has no 02:20."""
    engine = _engine()
    _plan(engine, "discharge_allowed")
    answer = _run_at_clock(engine, datetime.datetime(2026, 3, 29, 1, 50), datetime.datetime(2026, 3, 29, 0, 50), engine.battery_hold_set, DEGREE_DEALER, 30)
    assert answer.value["until"] == "2026-03-29T03:20:00+02:00"
    assert answer.value["next_expiry"] == datetime.datetime(2026, 3, 29, 1, 20, tzinfo=datetime.timezone.utc)


def test_a_calculation_that_keeps_failing_takes_no_hold_and_says_not_running() -> None:
    engine = _engine()
    _plan(engine, "discharge_allowed")
    _run(engine, _at(12, 40), engine.battery_hold_set, DEGREE_DEALER, 10)
    _run(engine, _at(12, 41), engine._calculation_failed, "first")
    # one failure: the hold stays, and the sensor keeps its rule text (the error is shown there)
    kept = _run(engine, _at(12, 42), engine.battery_hold_refresh, DEGREE_DEALER)
    assert kept.value["held"] is True and "current_charging_rule" not in kept.states
    _run(engine, _at(12, 43), engine._calculation_failed, "second")
    assert engine._source_holds == {}
    assert engine._published_action == "discharge_allowed"
    answer = _run(engine, _at(12, 44), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert answer.value == {"held": False, "until": None, "reason": "not_running", "next_expiry": None}
    assert answer.attributes.get("powerwall_action", {}).get("held_by") is None


def test_a_running_automation_test_is_always_the_answer() -> None:
    engine = _engine()
    _run(engine, _at(12, 40), engine.automation_test_hold, "grid_charging", 300)
    answer = _run(engine, _at(12, 41), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert answer.value["held"] is False and answer.value["reason"] == "automation_test"
    _run(engine, _at(12, 42), engine.automation_test_release)


def test_a_max_age_hour_is_not_held_even_when_the_plan_also_lists_it_as_a_discharge_hour() -> None:
    """The max. age hours of a real plan (rules mode) that the plan also lists as normal discharge hours. The branch that
    publishes discharge_allowed for the normal discharge hours comes first, so the max. age flag must not depend on it.

    The lists are the real plan's. The planner replans at the new hour (and drops the hour), so the lookup of the current
    hour is answered from the lists of the plan made before: charge_if_needed's branch order is what is tested."""
    charged_at = datetime.datetime.combine(DAY, datetime.time(16))
    engine = plan_with_history(False, 6, True, charged_at)
    marked, listed = set(), set()
    for day in engine.plan:
        if isinstance(day, int):
            marked |= set(engine.plan[day]["force_powerwall_max_hours_old_discharge_timestamps"])
            listed |= set(engine.plan[day]["discharge_timestamps"])
    both = sorted(marked & listed)
    assert both, "the plan lists a max. age hour as a discharge hour too"
    hour = both[0]
    lists = {"discharge_timestamps": listed, "force_powerwall_max_hours_old_discharge_timestamps": marked}
    engine._current_hour_in = lambda key: hour if hour in lists.get(key, ()) else None
    # the replan at the new hour may plan a charge or a sale there: the branches before the discharge ones are pinned off
    engine.current_hour_in_charge_hours = lambda: None
    engine.current_period_in_force_discharge = lambda: None
    _run(engine, hour + datetime.timedelta(minutes=5), engine.charge_if_needed, False)
    assert engine.last_powerwall_action == "discharge_allowed"
    assert engine._plan_old_energy is True
    answer = _run(engine, hour + datetime.timedelta(minutes=6), engine.battery_hold_set, DEGREE_DEALER, 10)
    assert answer.value["held"] is False and answer.value["reason"] == "old_energy"


async def test_a_hold_that_is_asked_for_during_unload_starts_no_timer(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    assert coordinator._battery_hold_closed is True and coordinator._hold_expiry_unsub is None
    coordinator._schedule_battery_hold_expiry(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5))
    assert coordinator._hold_expiry_unsub is None


async def test_a_cancelled_caller_still_gets_the_hold_published(hass: HomeAssistant, loaded_entry) -> None:
    """Degree Dealer waits with asyncio.timeout: a cancelled call must not lose the hold (it is shielded)."""
    coordinator = loaded_entry.runtime_data
    task = hass.async_create_task(coordinator.async_hold_battery(DEGREE_DEALER, 10))
    await asyncio.sleep(0)
    task.cancel()
    for _ in range(200):  # the shielded job runs on its own; wait for the engine, not for a fixed time
        if DEGREE_DEALER in coordinator.engine._source_holds:
            break
        await asyncio.sleep(0.01)
    assert DEGREE_DEALER in coordinator.engine._source_holds
    await hass.async_block_till_done(wait_background_tasks=True)
    await coordinator.async_hold_battery(DEGREE_DEALER, 0)
