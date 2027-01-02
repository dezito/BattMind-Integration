"""A flexible load at runtime on daylight saving days, and the real end of the run the next start is."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from flexible_helpers.py (pytest needs them by name)
import datetime

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.battmind.coordinator.flexible import planning as flexible_planning

from .flexible_helpers import (  # noqa: F401 - with the fixtures
    DAY,
    FOLD_DAY,
    _at,
    _battery,
    _hourly,
    _load,
    _move,
    _provider,
    _quarters,
    _record_on,
    _run_now,
    _start,
    _stored,
    _utc,
    copenhagen,
)


# --------------------------------------------------------------------------- #
# Daylight saving days
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("day", [datetime.date(2026, 10, 25), datetime.date(2027, 3, 28)])
async def test_a_daylight_saving_day_is_planned(hass: HomeAssistant, freezer, day: datetime.date) -> None:
    _battery(hass, _provider(_hourly(day, {1: 0.3, 2: 0.1, 3: 0.2, 5: 0.25})))
    await _start(hass, freezer, _at(day, 0, 30), hours=3)
    state = _run_now(hass)
    assert state.attributes["status"] == "planned" and state.attributes["planned_hours"] == 3.0
    assert float(hass.states.get("sensor.pool_remaining").state) == 3.0
    first = datetime.datetime.fromisoformat(state.attributes["runs"][0][0])
    await _move(hass, freezer, first)
    assert _run_now(hass).state == "on"


@pytest.mark.parametrize(
    ("start_utc", "cheap", "hours", "runs", "next_start", "next_change", "on_utc", "between", "off_utc"),
    [
        # the first pass of the repeated autumn hour (02:10 CEST): the run of the quarters 02:30 and 02:45 runs in the first
        # pass and ends when the wall clock goes back (01:00 UTC = 03:00 CEST = 02:00 CET: the end is the first pass's 03:00 CEST)
        (_utc(2026, 10, 25, 0, 10), {datetime.time(2, 30), datetime.time(2, 45)}, 0.5,
         [["2026-10-25T02:30+02:00", "2026-10-25T02:00+01:00"]], "2026-10-25T00:30:00+00:00", "2026-10-25T02:30+02:00",
         _utc(2026, 10, 25, 0, 30), [], _utc(2026, 10, 25, 1, 0)),
        # the second pass (02:10 CET): the same quarters lie in the second pass; the next start and change are the later of the
        # two UTC times of their wall-clock time, and so are the runs (each edge with the offset of the pass it lies in)
        (_utc(2026, 10, 25, 1, 10), {datetime.time(2, 30), datetime.time(2, 45)}, 0.5,
         [["2026-10-25T02:30+01:00", "2026-10-25T03:00+01:00"]], "2026-10-25T01:30:00+00:00", "2026-10-25T02:30+01:00",
         _utc(2026, 10, 25, 1, 30), [], _utc(2026, 10, 25, 2, 0)),
        # the missing spring hour is no time: one block 01:30-03:30 that lasts one real hour, on over the jump
        (_utc(2027, 3, 28, 0, 10), {datetime.time(1, 30), datetime.time(1, 45), datetime.time(3, 0), datetime.time(3, 15)}, 1.0,
         [["2027-03-28T01:30+01:00", "2027-03-28T03:30+02:00"]], "2027-03-28T00:30:00+00:00", "2027-03-28T01:30+01:00",
         _utc(2027, 3, 28, 0, 30), [_utc(2027, 3, 28, 1, 0)], _utc(2027, 3, 28, 1, 30)),
    ],
)
async def test_daylight_saving_edges_follow_real_time(hass: HomeAssistant, freezer, monkeypatch, start_utc, cheap, hours, runs,
                                                       next_start, next_change, on_utc, between, off_utc) -> None:
    timers: list[tuple[datetime.datetime, datetime.datetime]] = []
    track = flexible_planning.async_track_point_in_utc_time

    def recording(hass_, action, when):
        timers.append((flexible_planning._utcnow(), when))
        return track(hass_, action, when)

    monkeypatch.setattr(flexible_planning, "async_track_point_in_utc_time", recording)
    day = dt_util.as_local(start_utc).date()
    _battery(hass, _provider(_quarters(day, cheap)))
    await _start(hass, freezer, start_utc, contiguous=True, hours=hours)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "planned" and state.attributes["runs"] == runs
    assert hass.states.get("sensor.pool_next_start").state == next_start
    assert state.attributes["next_change"] == next_change
    assert timers and timers[-1][1] == on_utc  # the timer waits for the start of the run in real time
    after_on = len(timers)
    await _move(hass, freezer, on_utc)
    assert _run_now(hass).state == "on"
    for moment in between:
        await _move(hass, freezer, moment)
        assert _run_now(hass).state == "on"
    await _move(hass, freezer, off_utc)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "done"
    assert state.attributes["done_hours"] == hours  # real time, through UTC
    # the run ended by a timer at its real end (not by the next refresh), and every timer waits for a real moment: none is
    # set again one second later (a timer in the past)
    assert off_utc in [when for _now, when in timers[after_on:]]
    assert all(when - now > datetime.timedelta(seconds=1) for now, when in timers)


async def test_a_window_that_ends_in_the_repeated_autumn_hour_is_not_run_again(hass: HomeAssistant, freezer) -> None:
    # 22:00-02:30 ends at the first 02:30 (00:30 UTC); in the second pass the wall clock shows 02:00-02:30 again, which must
    # not take the runtime back to that instance (its counters reset and its run made a second time)
    day = datetime.date(2026, 10, 25)
    cheap = {datetime.time(2, 0), datetime.time(2, 15)}
    _battery(hass, _provider({**_quarters(day - datetime.timedelta(days=1), set()), **_quarters(day, cheap)}))
    changes = _record_on(hass)
    entry = await _start(hass, freezer, _utc(2026, 10, 24, 20, 30), hours=0.5, window_start="22:00", window_end="02:30")
    state = _run_now(hass)
    assert state.attributes["runs"] == [["2026-10-25T02:00+02:00", "2026-10-25T02:30+02:00"]]
    assert state.attributes["window_end"] == "2026-10-25T02:30+02:00"
    for minute in (0, 15, 29, 30, 45, 60, 65, 75, 90, 105, 120):
        await _move(hass, freezer, _utc(2026, 10, 25, 0, 0) + datetime.timedelta(minutes=minute))
    assert [(moment, value) for moment, value in changes if value == "on"] == [(_utc(2026, 10, 25, 0, 0), "on")]
    assert (_utc(2026, 10, 25, 0, 30), "off") in changes
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["window_start"] == "2026-10-25T22:00+01:00"
    assert state.attributes["done_hours"] == 0.0 and state.attributes["starts_used"] == 0
    assert _load(entry).window_start == datetime.datetime(2026, 10, 25, 22, 0)


async def test_a_window_that_starts_in_the_repeated_autumn_hour_keeps_its_block(hass: HomeAssistant, freezer) -> None:
    # 02:30-06:00 starts at the first 02:30 (00:30 UTC). In the second pass the wall clock (02:00-02:30) is before the wall-clock
    # start, but the window has really begun: the block and its lock go on, it is no new start, and its time is real time
    day = datetime.date(2026, 10, 25)
    cheap = {datetime.time(2, 30), datetime.time(2, 45), datetime.time(3, 0), datetime.time(3, 15)}
    _battery(hass, _provider(_quarters(day, cheap)))
    changes = _record_on(hass)
    await _start(hass, freezer, _utc(2026, 10, 25, 0, 10), hours=1, contiguous=True, min_run_minutes=60,
                 window_start="02:30", window_end="06:00")
    # the plan made now ends the run at the wall clock going back (01:00 UTC): the plan is made again there, with the lock that is left
    assert _run_now(hass).attributes["runs"] == [["2026-10-25T02:30+02:00", "2026-10-25T02:00+01:00"]]
    for minute in (30, 45, 60, 61, 75, 89, 90, 120, 150, 180):
        await _move(hass, freezer, _utc(2026, 10, 25, 0, 0) + datetime.timedelta(minutes=minute))
        if minute < 90:
            assert _run_now(hass).state == "on", minute
    assert changes == [(_utc(2026, 10, 25, 0, 10), "off"), (_utc(2026, 10, 25, 0, 30), "on"), (_utc(2026, 10, 25, 1, 30), "off")]
    state = _run_now(hass)
    assert state.attributes["done_hours"] == 1.0 and state.attributes["starts_used"] == 1 and state.attributes["status"] == "done"
    assert state.attributes["window_start"] == "2026-10-25T02:30+02:00"


async def test_the_second_pass_of_the_repeated_hour_inside_the_window_has_its_prices(hass: HomeAssistant, freezer) -> None:
    # 02:30-06:00 began at the first 02:30; at 02:10 CET (the second pass) the quarters 02:00 and 02:15 are inside the window in
    # real time and have their prices: no 'waiting for prices', and the cheap one now is used
    day = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_quarters(day, {datetime.time(2, 15)})))
    await _start(hass, freezer, _utc(2026, 10, 25, 1, 10), hours=0.25, window_start="02:30", window_end="06:00")
    state = _run_now(hass)
    assert state.attributes["status"] == "planned" and state.attributes["reason"] is None
    assert state.attributes["runs"] == [["2026-10-25T02:15+01:00", "2026-10-25T02:30+01:00"]]


async def test_a_whole_day_window_from_the_repeated_autumn_hour_does_not_go_back(hass: HomeAssistant, freezer, hass_storage) -> None:
    hass.states.async_set("switch.pump", "off")
    day = datetime.date(2026, 10, 25)
    _battery(hass, _provider({**_quarters(day, set()), **_quarters(day + datetime.timedelta(days=1), set())}))
    entry = await _start(hass, freezer, _utc(2026, 10, 25, 0, 40), hours=2, running_entity_id="switch.pump",
                         window_start="02:30", window_end="02:30")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    for minute in (50, 60, 70):  # 02:50 CEST, then 02:00 and 02:10 CET: the second pass
        await _move(hass, freezer, _utc(2026, 10, 25, 0, 0) + datetime.timedelta(minutes=minute))
    state = _run_now(hass)
    assert state.attributes["window_start"] == "2026-10-25T02:30+02:00"
    assert state.attributes["done_hours"] == 0.5 and state.attributes["starts_used"] == 1
    assert _stored(hass_storage, entry)["window_start"] == "2026-10-25T00:30:00+00:00"


async def test_a_whole_day_window_from_the_missing_spring_hour_starts_at_the_jump(hass: HomeAssistant, freezer, monkeypatch) -> None:
    timers: list[datetime.datetime] = []
    track = flexible_planning.async_track_point_in_utc_time

    def recording(hass_, action, when):
        timers.append(when)
        return track(hass_, action, when)

    monkeypatch.setattr(flexible_planning, "async_track_point_in_utc_time", recording)
    hass.states.async_set("switch.pump", "off")
    day = datetime.date(2027, 3, 28)
    _battery(hass, _provider({**_quarters(day, set()), **_quarters(day + datetime.timedelta(days=1), set())}))
    entry = await _start(hass, freezer, _utc(2027, 3, 28, 0, 40), hours=2, running_entity_id="switch.pump",
                         window_start="02:30", window_end="02:30")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    # 02:30 does not exist that day: the instance of the 27th ends, and the one of the 28th begins, at the jump (01:00 UTC)
    assert _run_now(hass).attributes["window_end"] == "2027-03-28T03:00+02:00"
    assert _utc(2027, 3, 28, 1, 0) in timers
    await _move(hass, freezer, _utc(2027, 3, 28, 1, 0))
    state = _run_now(hass)
    assert state.attributes["window_start"] == "2027-03-28T03:00+02:00" and state.attributes["window_end"] == "2027-03-29T02:30+02:00"
    await _move(hass, freezer, _utc(2027, 3, 28, 1, 20))
    state = _run_now(hass)
    assert state.attributes["done_hours"] == pytest.approx(20 / 60, abs=0.01) and state.attributes["starts_used"] == 1
    assert _load(entry)._real_start == _utc(2027, 3, 28, 1, 0)


async def test_a_window_that_ends_in_the_missing_spring_hour_ends_at_the_jump(hass: HomeAssistant, freezer, hass_storage) -> None:
    hass.states.async_set("switch.pump", "off")
    day = datetime.date(2027, 3, 28)
    _battery(hass, _provider({**_quarters(day - datetime.timedelta(days=1), set()), **_quarters(day, set())}))
    entry = await _start(hass, freezer, _utc(2027, 3, 27, 23, 40), hours=3, running_entity_id="switch.pump",
                         window_start="22:00", window_end="02:30")
    hass.states.async_set("switch.pump", "on")
    await hass.async_block_till_done()
    await _move(hass, freezer, _utc(2027, 3, 28, 0, 50))
    assert _run_now(hass).attributes["done_hours"] == pytest.approx(70 / 60, abs=0.01)
    await _move(hass, freezer, _utc(2027, 3, 28, 1, 0))  # the jump: the window is over (not at 03:30)
    state = _run_now(hass)
    assert state.attributes["window_start"] == "2027-03-28T22:00+02:00" and state.attributes["done_hours"] == 0.0
    assert _stored(hass_storage, entry)["window_start"] == "2027-03-28T20:00:00+00:00"


async def test_an_autumn_lock_started_at_the_change_holds_for_its_real_length(hass: HomeAssistant, freezer) -> None:
    # 02:00 CEST at the autumn change with a 90 minute min run time: the lock ends at 01:30 UTC (02:30 CET). The wall clock goes back
    # at 01:00 UTC (the plan is made again there); the sensor stays on until the lock is really over
    day = datetime.date(2026, 10, 25)
    hass.states.async_set("switch.pump", "on")
    changes = _record_on(hass)
    _battery(hass, _provider(_quarters(day, set())))
    await _start(hass, freezer, _utc(2026, 10, 25, 0, 0), hours=0.5, min_run_minutes=90, running_entity_id="switch.pump")
    # the plan made at the start runs the lock to the end of the first pass (the naive 03:00, the end of the first pass; the runtime plans again at 01:00 UTC)
    assert _run_now(hass).attributes["runs"] == [["2026-10-25T02:00+02:00", "2026-10-25T03:00+01:00"]]
    for moment, expected in [((0, 0), "on"), ((0, 30), "on"), ((0, 59), "on"), ((1, 0), "on"), ((1, 29), "on"), ((1, 30), "off")]:
        await _move(hass, freezer, _utc(2026, 10, 25, *moment))
        assert _run_now(hass).state == expected, moment
    # the sensor is on from the start to the real end of the lock, with no switch-off before it (the entity's first state is off)
    assert changes == [(_utc(2026, 10, 25, 0, 0), "off"), (_utc(2026, 10, 25, 0, 0), "on"), (_utc(2026, 10, 25, 1, 30), "off")]


async def test_an_autumn_lock_started_before_the_change_holds_for_its_real_length(hass: HomeAssistant, freezer) -> None:
    # 01:30 CEST (23:30 UTC) with a 120 minute min run time: the lock ends at 01:30 UTC (02:30 CET), across the wall clock going back
    day = datetime.date(2026, 10, 25)
    hass.states.async_set("switch.pump", "on")
    changes = _record_on(hass)
    _battery(hass, _provider(_quarters(day, set())))
    await _start(hass, freezer, _utc(2026, 10, 24, 23, 30), hours=0.5, min_run_minutes=120, running_entity_id="switch.pump")
    assert _run_now(hass).attributes["runs"] == [["2026-10-25T01:30+02:00", "2026-10-25T03:00+01:00"]]
    for moment, expected in [((2026, 10, 24, 23, 30), "on"), ((2026, 10, 25, 0, 30), "on"), ((2026, 10, 25, 1, 0), "on"),
                             ((2026, 10, 25, 1, 29), "on"), ((2026, 10, 25, 1, 30), "off")]:
        await _move(hass, freezer, _utc(*moment))
        assert _run_now(hass).state == expected, moment
    assert changes == [(_utc(2026, 10, 24, 23, 30), "off"), (_utc(2026, 10, 24, 23, 30), "on"), (_utc(2026, 10, 25, 1, 30), "off")]


async def test_a_window_that_ends_in_the_missing_spring_hour_is_planned_in_full(hass: HomeAssistant, freezer) -> None:
    # 22:00-02:30 on the spring change day: 02:00-02:30 does not exist, so the window holds four real hours. A one hour need with
    # every price known is planned (not waiting for prices), and it is done at its real end
    day = datetime.date(2027, 3, 28)
    _battery(hass, _provider({**_quarters(day - datetime.timedelta(days=1), set()), **_quarters(day, set())}))
    await _start(hass, freezer, _utc(2027, 3, 27, 21, 0), hours=1, window_start="22:00", window_end="02:30")
    state = _run_now(hass)
    assert state.attributes["status"] == "planned" and state.attributes["reason"] is None
    runs = [(datetime.datetime.fromisoformat(begin), datetime.datetime.fromisoformat(end)) for begin, end in state.attributes["runs"]]
    assert sum((end - begin for begin, end in runs), datetime.timedelta()) == datetime.timedelta(hours=1)
    await _move(hass, freezer, runs[-1][1].astimezone(datetime.UTC))
    state = _run_now(hass)
    assert state.attributes["status"] == "done" and state.attributes["done_hours"] == 1.0


async def test_a_run_after_the_autumn_change_keeps_its_start_in_real_time(hass: HomeAssistant, freezer) -> None:
    # the start (04:00 CET, 03:00 UTC) lies after the change at 01:00 UTC, which is not the start: only a run's end can be cut by it
    day = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_quarters(day, {datetime.time(4, 0), datetime.time(4, 15), datetime.time(4, 30), datetime.time(4, 45)})))
    await _start(hass, freezer, _utc(2026, 10, 24, 22, 30), hours=1)
    assert _run_now(hass).attributes["runs"] == [["2026-10-25T04:00+01:00", "2026-10-25T05:00+01:00"]]
    assert _run_now(hass).attributes["next_change"] == "2026-10-25T04:00+01:00"
    assert hass.states.get("sensor.pool_next_start").state == "2026-10-25T03:00:00+00:00"


# --------------------------------------------------------------------------- #
# next_end: the end of the run the next start is, in real time (the same run)
# --------------------------------------------------------------------------- #


async def test_next_end_is_the_end_of_the_run_the_next_start_is(hass: HomeAssistant, freezer) -> None:
    day = datetime.date(2026, 12, 20)
    cheap = {datetime.time(1, 0), datetime.time(1, 15), datetime.time(1, 30), datetime.time(1, 45), datetime.time(2, 0),
             datetime.time(2, 15), datetime.time(2, 30), datetime.time(2, 45), datetime.time(3, 0), datetime.time(3, 15),
             datetime.time(3, 30), datetime.time(3, 45)}
    _battery(hass, _provider(_quarters(day, cheap)))
    await _start(hass, freezer, _at(day, 0, 30), hours=3)
    assert hass.states.get("sensor.pool_next_start").state == "2026-12-20T00:00:00+00:00"  # 01:00 CET
    assert hass.states.get("sensor.pool_next_start").attributes["next_end"] == "2026-12-20T04:00+01:00"


async def test_next_end_crosses_midnight_with_its_own_date(hass: HomeAssistant, freezer) -> None:
    day = datetime.date(2026, 12, 20)
    late = {datetime.time(23, 0), datetime.time(23, 15), datetime.time(23, 30), datetime.time(23, 45)}
    early = {datetime.time(0, 0), datetime.time(0, 15), datetime.time(0, 30), datetime.time(0, 45), datetime.time(1, 0),
             datetime.time(1, 15), datetime.time(1, 30), datetime.time(1, 45)}
    prices = {**_quarters(day, late), **_quarters(day + datetime.timedelta(days=1), early)}
    _battery(hass, _provider(prices))
    await _start(hass, freezer, _at(day, 21, 0), hours=3, window_start="22:00", window_end="06:00")
    state = hass.states.get("sensor.pool_next_start")
    assert state.state == "2026-12-20T22:00:00+00:00"  # 23:00 CET
    assert state.attributes["next_end"] == "2026-12-21T02:00+01:00"


@pytest.mark.parametrize(
    ("start_utc", "cheap", "hours", "next_start", "next_end"),
    [
        # the first pass of the repeated autumn hour: the run ends at the first pass's 03:00 CEST = 02:00 CET
        (_utc(2026, 10, 25, 0, 10), {datetime.time(2, 30), datetime.time(2, 45)}, 0.5,
         "2026-10-25T00:30:00+00:00", "2026-10-25T02:00+01:00"),
        # the second pass: the run lies in the second pass and ends at 03:00 CET
        (_utc(2026, 10, 25, 1, 10), {datetime.time(2, 30), datetime.time(2, 45)}, 0.5,
         "2026-10-25T01:30:00+00:00", "2026-10-25T03:00+01:00"),
        # the missing spring hour: one block 01:30-03:30 that lasts one real hour
        (_utc(2027, 3, 28, 0, 10), {datetime.time(1, 30), datetime.time(1, 45), datetime.time(3, 0), datetime.time(3, 15)}, 1.0,
         "2027-03-28T00:30:00+00:00", "2027-03-28T03:30+02:00"),
    ],
)
async def test_next_end_follows_real_time_at_the_daylight_saving_changes(hass: HomeAssistant, freezer, start_utc, cheap, hours,
                                                                       next_start, next_end) -> None:
    day = dt_util.as_local(start_utc).date()
    _battery(hass, _provider(_quarters(day, cheap)))
    await _start(hass, freezer, start_utc, contiguous=True, hours=hours)
    state = hass.states.get("sensor.pool_next_start")
    assert state.state == next_start and state.attributes["next_end"] == next_end
    # the run lasts its hours in real time (the wall clock of the repeated hour or the missing spring hour is not the length)
    assert datetime.datetime.fromisoformat(state.attributes["next_end"]) - datetime.datetime.fromisoformat(state.state) == datetime.timedelta(hours=hours)


async def test_next_end_is_none_without_a_run(hass: HomeAssistant, freezer) -> None:
    _battery(hass, None)
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2)
    state = hass.states.get("sensor.pool_next_start")
    assert state.state == "unknown" and "next_end" in state.attributes and state.attributes["next_end"] is None


def _wall_instants(wall: datetime.datetime) -> list[datetime.datetime]:
    """Every real (UTC) instant at which the Copenhagen wall clock shows this naive time (none in the missing hour, two in the
    repeated one): an independent oracle for the passes, not the coordinator's own conversion."""
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Europe/Copenhagen")
    found = []
    for fold in (0, 1):
        moment = wall.replace(tzinfo=zone, fold=fold)
        if moment.replace(tzinfo=None) == wall:
            found.append(moment.astimezone(datetime.UTC))
    return sorted(set(found))


FOLD_CHANGE = datetime.datetime(2026, 10, 25, 1, 0, tzinfo=datetime.UTC)  # 03:00 CEST = 02:00 CET


def _oracle(runs: list[tuple[datetime.datetime, datetime.datetime]], now: datetime.datetime):
    """The next run in real time: the earliest real start after now of any run, with the end of that run after the start. A run
    that is on just before the change and whose wall time after the change lies outside it ends at the change (the first pass
    ends there, and the plan is made again then); otherwise the end is the first real end after the start."""
    best = None
    for wall_start, wall_end in runs:
        for start in _wall_instants(wall_start):
            if start < now:
                continue
            ends = [end for end in _wall_instants(wall_end) if end > start]
            if not ends:
                continue
            end = min(ends)
            just_before = datetime.datetime(2026, 10, 25, 2, 59, 59)
            after = datetime.datetime(2026, 10, 25, 2, 0)
            if start < FOLD_CHANGE < end and wall_start <= just_before < wall_end and not wall_start <= after < wall_end:
                end = FOLD_CHANGE
            if best is None or start < best[0]:
                best = (start, end)
    return best


@pytest.mark.parametrize(
    ("cheap", "wall_runs"),
    [
        # a run in the first pass only: 02:15-02:45 (the repeated hour), so the second pass is a later run
        ({datetime.time(2, 15), datetime.time(2, 30)}, [(datetime.datetime(2026, 10, 25, 2, 15), datetime.datetime(2026, 10, 25, 2, 45))]),
        # a run that starts in the first pass and is cut at the change: 02:45-03:15 is on at 02:59 CEST and off at 02:00 CET
        # (the first pass ends at 03:00 CEST = 02:00 CET, and the plan is made again there)
        ({datetime.time(2, 45), datetime.time(3, 0)}, [(datetime.datetime(2026, 10, 25, 2, 45), datetime.datetime(2026, 10, 25, 3, 15))]),
    ],
)
async def test_next_run_is_the_same_run_minute_by_minute_across_the_autumn_change(hass: HomeAssistant, freezer, cheap, wall_runs) -> None:
    """Every minute of the repeated hour (and the hour before and after it): the next start and end come from one run, and they
    are the real times the oracle gives. Covers now in the first pass, in the second pass, a run that starts in the first pass and
    ends in the second, and a run that lies in the second pass only."""
    _battery(hass, _provider(_quarters(FOLD_DAY, cheap)))
    entry = await _start(hass, freezer, _utc(2026, 10, 24, 22, 0), contiguous=True, hours=0.5)
    load = _load(entry)
    assert load.plan is not None and list(load.plan.runs) == wall_runs, list(load.plan.runs)
    moment = _utc(2026, 10, 25, 0, 0)
    checked = 0
    while moment <= _utc(2026, 10, 25, 3, 0):
        freezer.move_to(moment)
        expected = _oracle(wall_runs, moment)
        run = load.next_run()
        if expected is None:
            assert run is None, moment
        else:
            assert run is not None, moment
            assert (run[0].astimezone(datetime.UTC), run[1].astimezone(datetime.UTC)) == expected, moment  # UTC: PEP 495 ==
            assert run[0].astimezone(datetime.UTC) < run[1].astimezone(datetime.UTC), moment  # the start is before the end (real)
            assert run[0].astimezone(datetime.UTC) >= moment, moment  # still to come, never one already started
        checked += 1
        moment += datetime.timedelta(minutes=1)
    assert checked == 181


async def test_next_start_and_next_end_come_from_the_same_run(hass: HomeAssistant, freezer) -> None:
    """The next-start sensor's start is the start of the run that next_end belongs to (one calculation, one result)."""
    day = FOLD_DAY
    _battery(hass, _provider(_quarters(day, {datetime.time(2, 15), datetime.time(2, 30)})))
    entry = await _start(hass, freezer, _utc(2026, 10, 24, 22, 0), contiguous=True, hours=0.5)
    await _move(hass, freezer, _utc(2026, 10, 25, 0, 50))  # after the first pass's run: the one still to come is in the second pass
    state = hass.states.get("sensor.pool_next_start")
    # the planner made the plan again after the first pass: its cheapest run left is 03:00-03:30 CET, and next_end is that run's end
    assert state.state == "2026-10-25T02:00:00+00:00" and state.attributes["next_end"] == "2026-10-25T03:30+01:00"
    assert list(_load(entry).plan.runs) == [(datetime.datetime(2026, 10, 25, 3, 0), datetime.datetime(2026, 10, 25, 3, 30))]
