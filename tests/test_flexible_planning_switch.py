"""The planning switch of a flexible load: on by default, off pauses it (nothing planned or run, status paused), kept in the
flexible store across restarts and reloads, and on again plans at once. Also the dashboard row and the overview line."""

from __future__ import annotations

import datetime
import threading

import pytest

from homeassistant.core import HomeAssistant

from custom_components.battmind.coordinator.flexible import planning as flexible_planning

from custom_components.battmind.utils.flexible_overview import FlexibleSummary, render_section
from custom_components.battmind.utils.formatting import load_texts

from .test_flexible_dashboard import FlexibleView, POWER, RUN, _content, _rows
from .flexible_helpers import (  # noqa: F401 (copenhagen: the autouse time zone)
    _at, _battery, _load, _move, _provider, _quarters, _record_on, _run_now, _start, _stored, _store_data, _utc, _utc_iso, copenhagen,
)

SWITCH = "switch.pool_planning"
CHEAP = {datetime.time(1, 0), datetime.time(1, 15), datetime.time(1, 30), datetime.time(1, 45), datetime.time(2, 0),
         datetime.time(2, 15), datetime.time(2, 30), datetime.time(2, 45), datetime.time(3, 0), datetime.time(3, 15),
         datetime.time(3, 30), datetime.time(3, 45)}
DAY = datetime.date(2026, 12, 20)


def _row(section: str) -> str:
    """The one line of a load in a rendered section (the rows start with '- ')."""
    return next(line for line in section.splitlines() if line.startswith("- "))


async def _planned(hass: HomeAssistant, freezer, **options):
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    return await _start(hass, freezer, _at(DAY, 0, 30), hours=3, **options)


async def _switch(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call("switch", service, {"entity_id": SWITCH}, blocking=True)
    await hass.async_block_till_done()


async def test_the_switch_is_on_by_default_and_the_load_is_planned(hass: HomeAssistant, freezer) -> None:
    await _planned(hass, freezer)
    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get("sensor.pool_next_start").state == "2026-12-20T00:00:00+00:00"


async def test_switching_off_pauses_the_load_nothing_planned_nothing_run(hass: HomeAssistant, freezer) -> None:
    entry = await _planned(hass, freezer)
    await _switch(hass, "turn_off")
    assert hass.states.get(SWITCH).state == "off"
    run = hass.states.get("binary_sensor.pool_run_now")
    assert run.state == "off" and run.attributes["status"] == "paused" and run.attributes["reason"] == "paused"
    nxt = hass.states.get("sensor.pool_next_start")
    assert nxt.state == "unknown" and nxt.attributes["next_end"] is None
    assert _load(entry).planned_figures_now() == (None, None)  # unknown, not 0
    assert _load(entry).plan is None


async def test_switching_on_again_plans_at_once_for_the_rest_of_the_window(hass: HomeAssistant, freezer) -> None:
    entry = await _planned(hass, freezer)
    await _switch(hass, "turn_off")
    await _move(hass, freezer, _utc(2026, 12, 19, 23, 40))  # not an edge of the plan: nothing would replan by itself
    await _switch(hass, "turn_on")
    load = _load(entry)
    assert hass.states.get(SWITCH).state == "on"
    assert load.plan is not None and load.plan.runs, "a plan is made at once, not at the next hour"
    now = _utc(2026, 12, 19, 23, 40)
    for start, _end in load.runs_real():
        assert start.astimezone(datetime.UTC) >= now.replace(second=0)  # no run in the past


async def test_a_plan_made_before_the_pause_is_not_reused(hass: HomeAssistant, freezer) -> None:
    entry = await _planned(hass, freezer)
    old = _load(entry).plan
    assert old is not None
    shown = _record_shown(_load(entry))
    await _switch(hass, "turn_off")
    assert _load(entry).plan is None
    made = _load(entry).calculations
    await _switch(hass, "turn_on")
    assert _load(entry).calculations == made + 1, "the plan is made again, once"
    assert not any(plan is old for plan in shown), "the old plan is never shown again, not even for a moment"
    assert _load(entry).plan is not old and _load(entry).plan.runs == old.runs  # a new plan for the same clock and prices


async def test_pausing_stops_a_run_at_once_and_keeps_the_time_it_had(hass: HomeAssistant, freezer) -> None:
    entry = await _planned(hass, freezer)
    load = _load(entry)
    load.running, load.running_since = True, _utc(2026, 12, 19, 23, 0)
    load.done_seconds = 600.0
    load.set_planning(False)
    await hass.async_block_till_done()
    assert load.running is False and load.running_since is None
    assert load.done_seconds == 600.0  # the time counted so far stays, nothing is counted again
    await _move(hass, freezer, _utc(2026, 12, 19, 23, 45))  # paused: the clock going on counts nothing
    assert load.done_seconds == 600.0 and load.running is False
    assert hass.states.get("binary_sensor.pool_run_now").state == "off"


async def test_the_switch_is_kept_across_a_restart_and_a_reload(hass: HomeAssistant, freezer, hass_storage) -> None:
    entry = await _planned(hass, freezer)
    await _switch(hass, "turn_off")
    assert _stored(hass_storage, entry)["planning"] is False
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SWITCH).state == "off"
    assert _load(entry).plan is None and _load(entry).planning is False  # the reloaded entry is paused too
    run = hass.states.get("binary_sensor.pool_run_now")
    assert run.state == "off" and run.attributes["status"] == "paused"


async def test_a_store_from_before_the_switch_means_on(hass: HomeAssistant, freezer, hass_storage) -> None:
    _store_data(hass_storage, "flexload1", starts_used=0, done_seconds=0.0)
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=3, entry_id="flexload1")
    assert hass.states.get(SWITCH).state == "on"


AUTUMN = datetime.date(2027, 10, 31)  # the repeated hour 02:00-03:00 (CEST, then CET) is the cheap one
AUTUMN_CHEAP = {datetime.time(2, 0), datetime.time(2, 15), datetime.time(2, 30), datetime.time(2, 45)}


async def test_a_pause_in_the_first_pass_of_the_repeated_hour_resumes_in_the_second_pass(hass: HomeAssistant, freezer) -> None:
    """31 Oct 2027: one hour of need, the repeated hour is the cheapest, so the plan runs the repeated hour. Real time: the run
    starts in the first pass (00:00 UTC, 02:00 CEST) and would end at 02:00 UTC (03:00 CET). It is paused at 00:30 UTC (1800 s
    done) and switched on again in the second pass at 01:30 UTC (02:30 CET): the rest (1800 s) runs 01:30-02:00 UTC. Nothing
    runs during the pause, the run is not started twice and the run time is exactly one hour."""
    _battery(hass, _provider(_quarters(AUTUMN, AUTUMN_CHEAP)))
    changes = _record_on(hass)
    entry = await _start(hass, freezer, _utc(2027, 10, 30, 23, 30), window_start="01:00", window_end="05:00", hours=1)
    assert _run_now(hass).attributes["runs"] == [["2027-10-31T02:00+02:00", "2027-10-31T03:00+01:00"]]
    load = _load(entry)
    for minute in range(0, 131):  # 00:00 to 02:10 UTC, minute by minute
        moment = _utc(2027, 10, 31, 0, 0) + datetime.timedelta(minutes=minute)
        await _move(hass, freezer, moment)
        if moment == _utc(2027, 10, 31, 0, 30):
            await _switch(hass, "turn_off")
            assert load.done_seconds == 1800.0 and load.running is False
        if moment == _utc(2027, 10, 31, 1, 30):
            await _switch(hass, "turn_on")
        on = _run_now(hass).state == "on"
        paused = 30 <= minute < 90
        assert on == (minute < 30 or 90 <= minute < 120), minute
        if paused:
            assert _run_now(hass).attributes["status"] == "paused"
    assert changes[0][1] == "off"  # the state when it was added (before the first pass)
    assert changes[1:] == [
        (_utc(2027, 10, 31, 0, 0), "on"), (_utc(2027, 10, 31, 0, 30), "off"),
        (_utc(2027, 10, 31, 1, 30), "on"), (_utc(2027, 10, 31, 2, 0), "off"),
    ]
    state = _run_now(hass)
    assert state.attributes["status"] == "done" and state.attributes["done_hours"] == 1.0
    assert load.done_seconds == 3600.0 and load.starts_used == 2  # the resumed run is a new start, counted once


def test_the_dashboard_puts_the_planning_row_first_in_the_entities_card() -> None:
    texts = load_texts("en")
    rows = _rows(_content(flexible=[FlexibleView("Pool", {"planning": SWITCH, **POWER}, True)]))
    assert rows[0]["entity"] == SWITCH and rows[0]["name"] == texts["dashboard.flex_label_planning"]
    assert [row["entity"] for row in rows[1:3]] == [RUN["run_now"], RUN["next_start"]]


def test_without_the_switch_entity_the_row_is_left_out() -> None:
    rows = _rows(_content(flexible=[FlexibleView("Pool", RUN, False)]))
    assert all(row["entity"] != SWITCH for row in rows)


def test_the_paused_status_reads_as_paused_and_not_as_none_planned() -> None:
    texts = load_texts("en")
    line = _row(render_section([FlexibleSummary("Pool", status="paused", reason="paused")],
                          lambda key, default=None, **fmt: texts.get(key, key), datetime.date(2026, 12, 19)))
    assert line.endswith(texts["dashboard.flex_status_paused"]) and "none planned" not in line


def _record_shown(load) -> list:
    """Every plan the load shows (its _show() calls) from now on, the None of a pause included."""
    shown: list = []
    original_show = load._show

    def spy(plan, reason, at_once=False, made=None):
        shown.append(plan)
        return original_show(plan, reason, at_once, made)

    load._show = spy
    return shown


async def _switch_now(hass: HomeAssistant, service: str) -> None:
    """The switch without waiting for the tasks (a calculation may be held in the executor on purpose)."""
    await hass.services.async_call("switch", service, {"entity_id": SWITCH}, blocking=True)


@pytest.mark.parametrize("resume", [False, True], ids=["paused_while_calculating", "paused_and_resumed_while_calculating"])
async def test_a_plan_calculated_across_a_switch_change_is_never_shown(hass: HomeAssistant, freezer, monkeypatch, resume: bool) -> None:
    """The plan of a calculation that is held in the executor while the switch is changed is made for a state that is gone: it is
    never shown, not even when the switch was switched off and on again meanwhile (the generation counter), and the plan shown
    afterwards is a new one."""
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=3)
    load = _load(entry)
    real_plan = flexible_planning.plan_flexible
    held: dict[str, object] = {"block": False}
    entered, release = threading.Event(), threading.Event()

    def plan(*args, **kwargs):
        result = real_plan(*args, **kwargs)
        if held["block"]:
            held["block"] = False
            held["stale"] = result
            entered.set()
            release.wait(10)
        return result

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    shown = _record_shown(load)
    held["block"] = True
    load.request()
    await hass.async_add_executor_job(entered.wait, 10)  # the calculation is in the executor now
    await _switch_now(hass, "turn_off")
    if resume:
        await _switch_now(hass, "turn_on")
    release.set()
    await hass.async_block_till_done()
    assert not any(stale is held["stale"] for stale in shown), "a plan made for a state that is gone is never shown"
    if resume:
        assert hass.states.get(SWITCH).state == "on"
        assert load.plan is not None and load.plan is not held["stale"] and load.plan.runs
        assert hass.states.get("binary_sensor.pool_run_now").attributes["status"] == "planned"
    else:
        assert load.plan is None and hass.states.get("binary_sensor.pool_run_now").attributes["status"] == "paused"


async def test_a_pause_held_past_midnight_keeps_the_run_time_and_resuming_counts_on_from_it(hass: HomeAssistant, freezer) -> None:
    """A window from 23:00 to 03:00 with the cheap hour 23:00-00:00: it runs from 23:00 and is paused at 23:30 (1800 s done). Past
    midnight, paused, nothing is planned, runs or counts and the window and its run time are kept. Resumed at 00:30 the rest (1800 s)
    runs 00:30-01:00: the run time is exactly one hour and the window is not begun again at midnight."""
    night = {datetime.time(h, m) for h in (23, 0) for m in (0, 15, 30, 45)}
    _battery(hass, _provider({**_quarters(DAY, night), **_quarters(DAY + datetime.timedelta(days=1), night)}))
    entry = await _start(hass, freezer, _at(DAY, 22, 30), hours=1, window_start="23:00", window_end="03:00")
    load = _load(entry)
    await _move(hass, freezer, _at(DAY, 23, 0))
    assert _run_now(hass).state == "on"
    await _move(hass, freezer, _at(DAY, 23, 30))
    assert load.done_seconds == 1800.0
    await _switch(hass, "turn_off")
    assert load.done_seconds == 1800.0 and load.running is False
    for moment in (_at(DAY + datetime.timedelta(days=1), 0, 0), _at(DAY + datetime.timedelta(days=1), 0, 20)):
        await _move(hass, freezer, moment)
        run = hass.states.get("binary_sensor.pool_run_now")
        assert run.state == "off" and run.attributes["status"] == "paused"
        assert load.plan is None and load.done_seconds == 1800.0 and load.starts_used == 1
    await _move(hass, freezer, _at(DAY + datetime.timedelta(days=1), 0, 30))
    await _switch(hass, "turn_on")
    assert _run_now(hass).state == "on" and load.done_seconds == 1800.0 and load.starts_used == 2
    await _move(hass, freezer, _at(DAY + datetime.timedelta(days=1), 0, 45))
    assert load.done_seconds == 2700.0  # 900 s after the resume at 00:30
    await _move(hass, freezer, _at(DAY + datetime.timedelta(days=1), 1, 0))
    run = _run_now(hass)
    assert run.state == "off" and run.attributes["status"] == "done" and run.attributes["done_hours"] == 1.0
    assert run.attributes["window_start"] == "2026-12-20T23:00+01:00"
    assert load.done_seconds == 3600.0 and load.starts_used == 2


async def test_a_running_sensor_is_not_counted_during_a_pause_and_counts_again_from_the_resume(hass: HomeAssistant, freezer) -> None:
    """With the pump's own switch as the running sensor: it runs 01:00 (planned) and is paused at 01:30 (1800 s). The pump is switched
    off and on by hand during the pause and stays on: none of it is run time. Resumed at 02:10 the pump is on, so the run counts from
    02:10 (a second start), and it is switched off at 02:40: the run time is exactly one hour."""
    hass.states.async_set("switch.pump", "off")
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=1, window_start="00:00", window_end="06:00", running_entity_id="switch.pump")
    load = _load(entry)

    async def pump(state: str) -> None:
        hass.states.async_set("switch.pump", state)
        await hass.async_block_till_done()

    await _move(hass, freezer, _at(DAY, 1, 0))
    await pump("on")
    assert load.running is True and load.starts_used == 1
    await _move(hass, freezer, _at(DAY, 1, 30))
    assert load.done_seconds == 1800.0
    await _switch(hass, "turn_off")
    assert load.running is False and load.done_seconds == 1800.0
    await _move(hass, freezer, _at(DAY, 1, 40))
    await pump("off")
    await _move(hass, freezer, _at(DAY, 1, 50))
    await pump("on")
    await _move(hass, freezer, _at(DAY, 2, 10))
    assert load.done_seconds == 1800.0 and load.running is False, "nothing is counted during the pause, not even a pump that is on"
    await _switch(hass, "turn_on")
    assert load.running is True and load.starts_used == 2 and load.done_seconds == 1800.0
    await _move(hass, freezer, _at(DAY, 2, 20))
    assert load.done_seconds == 2400.0  # 600 s since the resume
    await _move(hass, freezer, _at(DAY, 2, 40))
    await pump("off")
    assert load.running is False and load.done_seconds == 3600.0 and load.starts_used == 2


async def test_under_a_pause_the_run_sensor_the_next_times_and_the_planned_figures_are_unknown(hass: HomeAssistant, freezer) -> None:
    entry = await _planned(hass, freezer, power_kw=1.0)
    assert float(hass.states.get("sensor.pool_planned_cost").state) >= 0.0
    await _switch(hass, "turn_off")
    run = hass.states.get("binary_sensor.pool_run_now")
    assert run.state == "off" and run.attributes["status"] == "paused" and run.attributes["runs"] == []
    nxt = hass.states.get("sensor.pool_next_start")
    assert nxt.state == "unknown" and nxt.attributes["next_end"] is None
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"
    assert _load(entry).planned_figures_now() == (None, None)


@pytest.mark.parametrize("stored", [None, "false", 0, "off", []], ids=["null", "string", "zero", "string_off", "list"])
async def test_a_stored_switch_that_is_not_false_means_on(hass: HomeAssistant, freezer, hass_storage, stored) -> None:
    """Only a stored False pauses: anything else (null, a string, a number) is on, never a pause by mistake."""
    _store_data(hass_storage, "flexload3", planning=stored, starts_used=0, done_seconds=0.0)
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=3, entry_id="flexload3")
    assert hass.states.get(SWITCH).state == "on" and _load(entry).plan is not None


async def test_a_stored_pause_holds_for_another_window_and_counts_no_run_time(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(hass_storage, "flexload4", window_start=_utc_iso(_at(DAY - datetime.timedelta(days=1), 0)), planning=False,
                done_seconds=7200.0, starts_used=1, saved_at=_utc_iso(now - datetime.timedelta(minutes=1)))
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, now, entry_id="flexload4", hours=2)
    assert hass.states.get(SWITCH).state == "off"
    run = hass.states.get("binary_sensor.pool_run_now")
    assert run.attributes["status"] == "paused" and run.attributes["done_hours"] == 0.0 and run.attributes["starts_used"] == 0
    assert _load(entry).plan is None


async def test_the_switch_is_stored_with_invalid_settings_and_its_counters_are_kept(hass: HomeAssistant, freezer, hass_storage) -> None:
    now = _at(DAY, 10)
    _store_data(hass_storage, "flexload5", window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1,
                saved_at=_utc_iso(now - datetime.timedelta(minutes=2)))
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, now, entry_id="flexload5", hours=0)
    await _switch(hass, "turn_off")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    stored = _stored(hass_storage, entry)
    assert stored["planning"] is False  # the switch survives a restart even though nothing can be planned
    assert stored["done_seconds"] == 600.0 and stored["starts_used"] == 1  # no run state is written with invalid settings
    hass.config_entries.async_update_entry(entry, options={**entry.options, "hours": 2})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SWITCH).state == "off" and _load(entry).planning is False
    assert _load(entry).done_seconds == 600.0
