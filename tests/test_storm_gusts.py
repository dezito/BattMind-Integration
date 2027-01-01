"""The storm warning from the wind gusts of an hourly weather forecast (option storm_gust_entity_id): the pure rules
(utils/storm_gusts.py), the plan, the reading of the forecast, the settings page and the repair."""
from __future__ import annotations

import asyncio
import datetime
import json
import time
import zoneinfo
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from homeassistant.components.weather import WeatherEntityFeature
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.battmind.const import DOMAIN, build_config
from custom_components.battmind.coordinator import data as coordinator_data
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.storm import (
    SOURCE_GUSTS, SOURCE_WARNING, STATUS_ACTIVE, STATUS_COMING, StormWindow, join_windows,
)
from custom_components.battmind.management.dependency_checks import ISSUE_STORM_GUSTS
from custom_components.battmind.management.health_checks import HealthWatcher
from custom_components.battmind.utils import storm_gusts as gusts
from custom_components.battmind.utils.formatting import load_texts

from .conftest import MOCK_OPTIONS, PREFIX, async_unload_and_join, form_defaults, set_source_states
from .test_engine import DAY, OPTIONS, TEXTS, _power_values_db
from .test_planner_rules import realistic_snapshot
from .test_storm_plan import ENTITY as ALARM, at, end_level, meteoalarm, storm_sessions

WEATHER = "weather.home"
TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")
NOW = datetime.datetime.combine(DAY, datetime.time(10, 30))
SENSOR = f"sensor.{PREFIX}_storm_warning"
H = 3600


def epoch(moment: datetime.datetime) -> int:
    return int(moment.replace(tzinfo=TZ).timestamp())


def forecast(speeds: dict[int, float | None] | None = None, *, calm: float | None = 6.0, hours: int = 48, read: datetime.datetime = NOW, unit="m/s", problem=None) -> dict:
    """An hourly forecast from the hour going on: calm gusts, and speeds {hours from midnight today: gust}."""
    first = read.replace(minute=0)
    midnight = datetime.datetime.combine(DAY, datetime.time())
    wanted = {midnight + datetime.timedelta(hours=hour): gust for hour, gust in (speeds or {}).items()}
    rows = []
    for step in range(hours):
        time = first + datetime.timedelta(hours=step)
        rows.append([time.replace(tzinfo=TZ).isoformat(), wanted.get(time, calm)])
    return {"entity_id": WEATHER, "unit": unit, "problem": problem, "fetched": float(epoch(read)), "rows": rows}


def judge(given: dict, now: datetime.datetime = NOW, limit: float = 25.0, state: dict | None = None):
    """(result, state): the state goes through the stored form, like after a restart."""
    result, new = gusts.evaluate(given, epoch(now), limit, gusts.clean_state(state, WEATHER), TZ)
    return result, json.loads(json.dumps(gusts.store_state(new)))


def spans(result) -> list[tuple[datetime.datetime, datetime.datetime, float]]:
    def local(moment):
        return datetime.datetime.fromtimestamp(moment, TZ).replace(tzinfo=None)

    return [(local(window.start), local(window.end), window.gust) for window in result.windows]


# --- units and rows ----------------------------------------------------------------------------------------------------


def test_the_units_of_the_weather_entity_are_converted() -> None:
    for value, unit in ((25.0, "m/s"), (90.0, "km/h"), (55.923, "mph"), (48.596, "kn"), (82.021, "ft/s")):
        assert gusts.to_ms(value, unit) == pytest.approx(25.0, abs=0.001), unit
        assert gusts.from_ms(25.0, unit) == pytest.approx(value, abs=0.01), unit
    assert gusts.to_ms(10, "Beaufort") == pytest.approx(26.4, abs=0.1)
    # nothing is guessed: no unit, an unknown one, no number, impossible values
    for value, unit in ((25.0, None), (25.0, "m/min"), (None, "m/s"), ("25", "m/s"), (True, "m/s"), (-1.0, "m/s"), (float("nan"), "m/s"), (900.0, "m/s")):
        assert gusts.to_ms(value, unit) is None, (value, unit)
    assert (gusts.shown_unit("mph"), gusts.shown_unit("Beaufort"), gusts.shown_unit(None)) == ("mph", "m/s", "m/s")
    assert (gusts.shown_speed(25.0, "km/h"), gusts.shown_speed(25.04, "m/s")) == (90.0, 25.0)


@pytest.mark.parametrize(("limit", "unit"), [(90.0, "km/h"), (56.0, "mph"), (49.0, "kn")])
def test_a_gust_that_is_the_users_limit_counts_in_every_unit(limit: float, unit: str) -> None:
    assert judge(forecast({20: limit}, unit=unit), limit=gusts.to_ms(limit, unit))[0].windows
    assert not judge(forecast({20: limit - 1}, unit=unit), limit=gusts.to_ms(limit, unit))[0].windows


def test_a_row_covers_the_hours_until_the_next_one_and_bad_rows_are_left_out() -> None:
    day = "2026-10-22T"
    rows = [[f"{day}12:00:00+02:00", 10.0], [f"{day}15:00:00+02:00", 20.0], [f"{day}16:00:00+02:00", None], [f"{day}22:00:00+02:00", 5.0]]
    found, covered = gusts.hourly_gusts([*rows, ["nonsense", 40.0], [None, 40.0], "row", [f"{day}23:00:00+02:00"]], "m/s", TZ)
    start = epoch(at(12))
    # 12:00 covers three hours; 16:00 has no gust (not known, not calm) and 22:00 is too far from it to be covered by it
    assert found == {start: 10.0, start + H: 10.0, start + 2 * H: 10.0, start + 3 * H: 20.0, start + 10 * H: 5.0}
    assert covered == 6
    # two rows in one hour: the strongest; a time without an offset is local, one in UTC is the same hour
    assert gusts.hourly_gusts([[f"{day}12:00:00", 8.0], [f"{day}10:30:00Z", 9.0]], "m/s", TZ)[0] == {start: 9.0}


def test_the_hours_of_a_daylight_saving_change_are_kept_apart() -> None:
    """2026-10-25 02:00 comes twice: with an offset both hours are there, so the storm is an hour longer in real time."""
    rows = [[f"2026-10-25T{clock}", 30.0] for clock in ("01:00:00+02:00", "02:00:00+02:00", "02:00:00+01:00", "03:00:00+01:00")]
    found, _ = gusts.hourly_gusts(rows, "m/s", TZ)
    assert len(found) == 4 and max(found) - min(found) == 3 * H
    given = {"entity_id": WEATHER, "unit": "m/s", "problem": None, "fetched": float(epoch(datetime.datetime(2026, 10, 24, 20))), "rows": rows}
    window = judge(given, datetime.datetime(2026, 10, 24, 20))[0].windows[0]
    assert window.end - window.start == 4 * H


# --- the rules of a storm ----------------------------------------------------------------------------------------------


def test_a_storm_is_the_hours_at_the_limit_with_the_ones_next_to_it() -> None:
    result, _ = judge(forecast({17: 22.0, 18: 23.0, 19: 26.0, 20: 29.0, 21: 23.0}))
    assert spans(result) == [(at(18), at(22), 29.0)]  # 22 m/s is under 90 % of 25
    assert result.known and not result.no_gusts and result.missing is False
    assert (result.highest, result.highest_at) == (29.0, epoch(at(20)))


def test_below_the_limit_is_no_storm_and_that_is_known() -> None:
    result, state = judge(forecast({20: 24.9}))
    assert result.windows == [] and result.known and not result.lost and state["open"] is False


def test_a_lull_does_not_split_a_storm_but_two_storms_are_two() -> None:
    assert len(judge(forecast({18: 26.0, 22: 26.0}))[0].windows) == 1  # three hours between them
    assert spans(judge(forecast({18: 26.0, 23: 27.0}))[0]) == [(at(18), at(19), 26.0), (at(23), at(24), 27.0)]


def test_a_forecast_that_moves_around_the_limit_does_not_switch_the_storm_on_and_off() -> None:
    state, seen = None, []
    for step, gust in enumerate((24.8, 25.1, 24.6, 25.3, 23.0, 24.9, 22.0, 24.9)):
        read = NOW + datetime.timedelta(minutes=30 * step)
        result, state = judge(forecast({22: gust}, read=read), read, state=state)
        seen.append(bool(result.windows))
    # found at 25, kept down to 90 % of it (22.5), and only a new hour at the limit starts it again
    assert seen == [False, True, True, True, True, True, False, False]


def test_days_of_wind_just_under_the_limit_are_not_one_long_storm() -> None:
    """The storm ends at most 12 hours after its last hour at the limit, and starts at most 12 hours before the first."""
    given = {hour: 23.0 for hour in range(14, 14 + 60)}
    result, state = judge(forecast({**given, 40: 27.0, 42: 26.0}, hours=80))
    assert spans(result) == [(at(28), at(55), 27.0)]
    # asked again it is the same storm, and it does not move on when the hours pass
    for step in (0, 6, 12, 24, 30):
        read = NOW + datetime.timedelta(hours=step)
        again, state = judge(forecast({**given, 40: 27.0, 42: 26.0}, hours=80, read=read), read, state=state)
        assert spans(again) == [(at(28), at(55), 27.0)], step
    # the gusts fall under the limit in a newer forecast: its hours are still what it is counted from
    held, state = judge(forecast(given, hours=80, read=at(41)), at(41), state=state)
    assert spans(held)[0][1] <= at(55) and len(held.windows) == 1
    # an hour at the limit further on makes it last from there
    later, _ = judge(forecast({**given, 60: 25.0}, hours=80, read=at(41)), at(41), state=state)
    assert spans(later)[-1][1] == at(73)


def test_a_storm_that_is_moved_in_time_is_the_same_storm_but_not_for_ever() -> None:
    _, state = judge(forecast({20: 26.0}))
    moved, state = judge(forecast({26: 24.0}), state=state)
    assert spans(moved) == [(at(26), at(27), 24.0)]
    # a day later it is not that storm: under the limit it is none
    far, state = judge(forecast({40: 24.0}), state=state)
    assert far.windows == [] and state["open"] is False


def test_a_storm_going_on_keeps_its_start_and_ends_with_its_last_hour() -> None:
    _, state = judge(forecast({12: 26.0, 13: 28.0, 14: 26.0}))
    now = at(13) + datetime.timedelta(minutes=30)
    result, state = judge(forecast({13: 28.0, 14: 26.0}, read=now), now, state=state)
    assert spans(result) == [(at(12), at(15), 28.0)]
    result, state = judge(forecast(read=at(15)), at(15), state=state)
    assert result.windows == [] and result.known and state["open"] is False and state["hours"] == []


# --- no gusts, no forecast ---------------------------------------------------------------------------------------------


def test_a_forecast_without_gusts_is_neither_a_storm_nor_calm() -> None:
    result, state = judge(forecast(calm=None))
    assert result.windows == [] and result.no_gusts and not result.known and result.highest is None
    assert result.missing is False and state["without"] == epoch(NOW)  # not said at the first look
    later = NOW + datetime.timedelta(hours=1)
    assert judge(forecast(calm=None, read=later), later, state=state)[0].missing is True


def test_an_entity_that_has_given_gusts_before_may_leave_them_out_for_a_week() -> None:
    _, state = judge(forecast())
    for days, missing in ((1, False), (6, False), (8, True)):
        now = NOW + datetime.timedelta(days=days)
        result, state = judge(forecast(calm=None, read=now), now, state=state)
        assert result.missing is missing, days
    back = NOW + datetime.timedelta(days=9)
    result, state = judge(forecast(read=back), back, state=state)
    assert result.missing is False and state["without"] is None


@pytest.mark.parametrize("problem", gusts.LASTING_PROBLEMS)
def test_an_entity_without_an_hourly_forecast_is_told_too(problem: str) -> None:
    given = {"entity_id": WEATHER, "unit": None, "problem": problem, "fetched": None, "rows": []}
    result, state = judge(given)
    assert result.no_gusts and not result.known and result.missing is False
    assert judge(given, NOW + datetime.timedelta(hours=1), state=state)[0].missing is True


@pytest.mark.parametrize("problem", [gusts.PROBLEM_FAILED, gusts.PROBLEM_UNAVAILABLE])
def test_a_forecast_that_was_never_read_says_nothing(problem: str) -> None:
    given = {"entity_id": WEATHER, "unit": None, "problem": problem, "fetched": None, "rows": []}
    result, state = judge(given)
    assert (result.known, result.no_gusts, result.missing, result.lost, result.windows) == (False, False, None, False, [])
    assert judge(given, NOW + datetime.timedelta(days=9), state=state)[0].missing is None  # a failing service is not "no gusts"


def test_a_lost_forecast_keeps_its_storm_for_a_day_and_then_it_is_not_known() -> None:
    """The internet connection is often lost in the storm itself."""
    old = forecast({44: 28.0, 45: 28.0}, problem=gusts.PROBLEM_FAILED)  # tomorrow 20:00-22:00
    _, state = judge(forecast({44: 28.0, 45: 28.0}))
    held, state = judge(old, NOW + datetime.timedelta(hours=23), state=state)
    assert spans(held) == [(at(44), at(46), 28.0)]
    lost, state = judge(old, NOW + datetime.timedelta(hours=25), state=state)
    assert lost.windows == [] and lost.lost and not lost.known  # not "no storm": nothing says so
    assert state["open"] is True
    over, state = judge(old, at(46), state=state)
    assert not over.lost and state["open"] is False  # its hours have passed: nothing to wait for


def test_a_short_forecast_does_not_say_that_there_is_no_storm() -> None:
    assert judge(forecast(hours=gusts.GUST_MIN_HOURS))[0].known
    assert not judge(forecast(hours=gusts.GUST_MIN_HOURS - 1))[0].known
    # and the hours it has nothing for keep what the last forecast said
    _, state = judge(forecast({30: 27.0}))
    result, _ = judge(forecast(hours=4), state=state)
    assert spans(result) == [(at(30), at(31), 27.0)]


@pytest.mark.parametrize("stored", [None, [], "x", {"entity": "weather.other", "open": True, "core": [1]}, {"entity": WEATHER, "hours": [[1], "x", [1, None, 2]], "core": "x", "open": 1, "gust_at": "x"}])
def test_a_malformed_state_or_one_of_another_entity_is_dropped(stored) -> None:
    clean = gusts.clean_state(stored, WEATHER)
    assert clean == {"entity": WEATHER, "hours": {}, "core": set(), "open": False, "gust_at": None, "without": None}


def test_the_state_is_not_written_at_every_forecast() -> None:
    first = gusts.evaluate(forecast({20: 27.0}), epoch(NOW), 25.0, gusts.clean_state(None, WEATHER), TZ)[1]
    soon, later = (NOW + datetime.timedelta(hours=hours) for hours in (0.5, 4))
    assert not gusts.worth_saving(first, gusts.evaluate(forecast({20: 27.2}, read=soon), epoch(soon), 25.0, first, TZ)[1])
    assert gusts.worth_saving(first, gusts.evaluate(forecast({20: 27.0}, read=later), epoch(later), 25.0, first, TZ)[1])
    assert gusts.worth_saving(first, gusts.evaluate(forecast({21: 27.0}, read=soon), epoch(soon), 25.0, first, TZ)[1])


# --- with the MeteoAlarm warning ---------------------------------------------------------------------------------------


def test_windows_that_overlap_are_their_union_and_the_others_stay() -> None:
    warning = StormWindow(STATUS_COMING, at(18), at(22), level=3, kind=1, end_from="entity")

    def gust(start, end, speed=28.0):
        return StormWindow(STATUS_COMING, start, end, end_from=SOURCE_GUSTS, sources=(SOURCE_GUSTS,), gust=speed)

    assert join_windows([warning], NOW) == [warning]
    [joined] = join_windows([warning, gust(at(16), at(20))], NOW)
    assert (joined.start, joined.end, joined.level, joined.gust, joined.end_from) == (at(16), at(22), 3, 28.0, "entity")
    assert joined.sources == (SOURCE_WARNING, SOURCE_GUSTS)
    [joined] = join_windows([gust(at(24), at(26)), warning], at(19))
    assert (joined.start, joined.end, joined.status, joined.end_from) == (at(18), at(26), STATUS_ACTIVE, SOURCE_GUSTS)
    first, second = join_windows([gust(at(30), at(32)), warning], NOW)
    assert first == warning and second.start == at(30)


# --- the plan ----------------------------------------------------------------------------------------------------------


def engine_for(weather: bool = True, alarm: bool = False, database: dict | None = None, **options) -> BattMindEngine:
    options = {
        **OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", **({"storm_gust_entity_id": WEATHER} if weather else {}),
        **({"storm_warning_entity_id": ALARM} if alarm else {}), **options,
    }
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    databases = {"power_values": _power_values_db(), **({"analysis": database} if database else {})}
    assert engine.run_job(realistic_snapshot(NOW, 20.0), engine.startup, databases).error is None
    return engine


def run(engine: BattMindEngine, given: dict | None, alarm: dict | None = None, now: datetime.datetime = NOW):
    snap = realistic_snapshot(now, 20.0)
    snap.storm_gusts = given
    if alarm is not None:
        snap.storm_alert = {"entity_id": ALARM, "state": "on" if alarm else "off", "attributes": alarm}
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return result


STORM_EVENING = {20: 27.0, 21: 28.0, 22: 27.0}


@pytest.fixture(scope="module")
def by_gusts():
    engine = engine_for()
    return engine, run(engine, forecast(STORM_EVENING))


@pytest.fixture(scope="module")
def without_storm():
    engine = engine_for()
    return engine, run(engine, forecast())


def test_the_plan_charges_for_the_forecast_gusts_like_for_a_warning(by_gusts, without_storm) -> None:
    engine, result = by_gusts
    assert result.states["storm_warning"] == "coming"
    attributes = result.attributes["storm_warning"]
    assert attributes["start"] == at(20).replace(tzinfo=TZ).isoformat() and attributes["end"] == at(23).replace(tzinfo=TZ).isoformat()
    assert attributes["end_from"] == "gusts" and attributes["sources"] == ["gusts"] and attributes["awareness_level"] is None
    assert (attributes["gust_unit"], attributes["gust_limit"], attributes["highest_gust"], attributes["gusts_missing"]) == ("m/s", 25.0, 28.0, False)
    assert attributes["highest_gust_text"] == "28 m/s (22/10 21:00)" and "28 m/s" in attributes["cause"]
    keep = attributes["keep_percent"]
    assert end_level(engine, 19) >= keep - 1.0 > end_level(without_storm[0], 19) + 4.0
    assert storm_sessions(engine)
    # the same hours from a MeteoAlarm warning give the same levels to keep: it is one mechanism
    alarm = engine_for(weather=False, alarm=True)
    run(alarm, None, meteoalarm(at(20), at(23), tz=TZ))
    assert alarm.storm_state["plan"].floors == engine.storm_state["plan"].floors
    assert alarm.optimizer_shadow["hours"] == engine.optimizer_shadow["hours"]
    # the line of the plan says what it is for
    reasons = [item["reason"] for day in engine.plan.values() if isinstance(day, dict) for item in day["charging_sessions"].values()]
    assert any("🌪️" in reason and "28 m/s" in reason for reason in reasons)


def test_without_the_option_the_plan_the_hash_and_the_outputs_are_the_same(without_storm) -> None:
    """A forecast in the snapshot does nothing by itself, and the option without a storm gives the plan of an installation without it."""
    plain = engine_for(weather=False)
    result = run(plain, None)
    assert "storm_warning" not in result.states and "storm_gusts" not in plain.analysis_db
    assert plain.optimizer_shadow["hours"] == without_storm[0].optimizer_shadow["hours"]
    assert plain.charge_hours == without_storm[0].charge_hours
    # with a warning only: the hash sees the alert as before, and the attributes are the ones of before
    alarm = engine_for(weather=False, alarm=True)
    result = run(alarm, None, meteoalarm(at(20), at(23), tz=TZ))
    alarm._snap = realistic_snapshot(NOW, 20.0)
    alarm._snap.storm_alert = {"entity_id": ALARM, "state": "off", "attributes": {}}
    assert alarm.storm_hash() == alarm._snap.storm_alert
    assert not {"sources", "cause", "gust_limit", "windows", "gusts_missing"} & set(result.attributes["storm_warning"])
    assert set(result.conditions["storm"][1]) == {"level", "start", "end", "keep"}


def test_a_new_forecast_with_the_same_storm_does_not_make_a_new_plan_and_another_storm_does() -> None:
    engine = engine_for()
    run(engine, forecast(STORM_EVENING))

    def hashed(given):
        engine._snap = realistic_snapshot(NOW, 20.0)
        engine._snap.storm_gusts = given
        return engine.plan_inputs_hash()

    same = hashed(forecast(STORM_EVENING))
    assert hashed(forecast({**STORM_EVENING, 40: 12.0}, calm=7.0)) == same
    assert hashed(forecast({hour: gust + 5.0 for hour, gust in STORM_EVENING.items()})) == same  # stronger, but the same hours
    assert hashed(forecast({**STORM_EVENING, 23: 27.0})) != same


def test_the_status_says_what_is_known(without_storm) -> None:
    _, result = without_storm
    assert result.states["storm_warning"] == "no_warning" and result.conditions["storm"][0] is False
    engine = engine_for()
    no_gusts = run(engine, forecast(calm=None))
    assert no_gusts.states["storm_warning"] == "no_gusts" and no_gusts.attributes["storm_warning"]["highest_gust_text"] == "–"
    failed = run(engine_for(), {"entity_id": WEATHER, "unit": None, "problem": "failed", "fetched": None, "rows": []})
    assert failed.states["storm_warning"] == "forecast_unavailable"
    # with a warning entity too: what is missing is the forecast when the warning answers, and the warning when that does not
    lost = {"entity_id": WEATHER, "unit": None, "problem": "failed", "fetched": None, "rows": []}
    assert run(engine_for(alarm=True), lost, {}).states["storm_warning"] == "forecast_unavailable"
    engine = engine_for(alarm=True)
    snap = realistic_snapshot(NOW, 20.0)
    snap.storm_gusts, snap.storm_alert = lost, {"entity_id": ALARM, "state": "unavailable", "attributes": {}}
    engine._snap = snap
    assert engine.storm_windows()[0][0].status == "entity_unavailable"


def test_a_warning_and_the_gusts_are_joined_and_either_is_enough() -> None:
    engine = engine_for(alarm=True)
    both = run(engine, forecast(STORM_EVENING), meteoalarm(at(18), at(21), tz=TZ))
    attributes = both.attributes["storm_warning"]
    assert (attributes["start"], attributes["end"]) == (at(18).replace(tzinfo=TZ).isoformat(), at(23).replace(tzinfo=TZ).isoformat())
    assert attributes["sources"] == ["warning", "gusts"] and attributes["awareness_level"] == 3 and " + " in attributes["cause"]
    active, params = both.conditions["storm"]
    assert active is True and params["_text"] == "both" and params["gust"] == "28 m/s" and params["limit"] == "25 m/s"
    # only the warning (the gusts are calm), then only the gusts (the warning is off)
    warning = run(engine_for(alarm=True), forecast(), meteoalarm(at(18), at(21), tz=TZ))
    assert warning.states["storm_warning"] == "coming" and "_text" not in warning.conditions["storm"][1]
    gust = run(engine_for(alarm=True), forecast(STORM_EVENING), {})
    assert gust.states["storm_warning"] == "coming" and gust.conditions["storm"][1]["_text"] == "gusts"
    # a warning that has no storm does not hide that the forecast has no gusts, and the other way around a real warning still counts
    assert run(engine_for(alarm=True), forecast(calm=None), {}).states["storm_warning"] == "no_gusts"
    assert run(engine_for(alarm=True), forecast(calm=None), meteoalarm(at(18), at(21), tz=TZ)).states["storm_warning"] == "coming"


def test_two_storms_apart_both_get_their_level() -> None:
    engine = engine_for(alarm=True)
    result = run(engine, forecast({36: 27.0, 37: 27.0}), meteoalarm(at(18), at(20), tz=TZ))
    windows = result.attributes["storm_warning"]["windows"]
    assert [window["sources"] for window in windows] == [["warning"], ["gusts"]]
    floors = engine.storm_state["plan"].floors
    assert {at(17), at(18), at(19), at(35), at(36), at(37)} <= set(floors) and at(27) not in floors
    assert engine.storm_state["plan"].part_at(at(36)).window.gust == 27.0


def test_a_storm_and_its_message_survive_a_restart_with_no_forecast() -> None:
    engine = engine_for()
    first = run(engine, forecast(STORM_EVENING))
    assert first.conditions["storm"][0] is True
    database = json.loads(json.dumps(engine.analysis_db))
    lost = {"entity_id": WEATHER, "unit": "m/s", "problem": "failed", "fetched": None, "rows": []}
    restarted = run(engine_for(database=database), lost, now=NOW + datetime.timedelta(hours=1))
    assert restarted.states["storm_warning"] == "coming" and restarted.conditions["storm"][0] is True


def test_the_storm_is_over_only_when_something_says_so() -> None:
    engine = engine_for()
    run(engine, forecast(STORM_EVENING))
    # the forecast is lost for more than a day while the storm is still ahead of it: not judged
    engine.analysis_db["storm_gusts"]["hours"] = [[hour, gust, epoch(NOW) - 25 * H] for hour, gust, _ in engine.analysis_db["storm_gusts"]["hours"]]
    lost = {"entity_id": WEATHER, "unit": "m/s", "problem": "failed", "fetched": None, "rows": []}
    result = run(engine, lost)
    assert result.states["storm_warning"] == "forecast_unavailable" and result.conditions["storm"][0] is None
    # a calm forecast says so
    assert run(engine, forecast()).conditions["storm"][0] is False


def test_an_impossible_answer_never_takes_the_plan_with_it() -> None:
    result = run(engine_for(), {"entity_id": WEATHER, "unit": ["m/s"], "fetched": 1.0, "rows": 7, "problem": None})
    assert result.states["storm_warning"] == "forecast_unavailable"
    engine = engine_for()
    given = forecast()
    given["rows"] = 7  # (not iterable: evaluate raises)
    assert run(engine, given).states["storm_warning"] == "forecast_unavailable"


@pytest.mark.parametrize("language", ["da", "de", "en", "es", "fi", "fr", "it", "nb", "nl", "pl", "sv", "uk"])
def test_the_messages_name_the_reason_in_every_language(language: str) -> None:
    texts = load_texts(language, None)
    values = {"level": 3, "gust": "101 km/h", "limit": "90 km/h", "start": "22/10 20:00", "end": "22/10 23:00", "keep": "80"}
    for key, needed in (("problem_gusts", {"gust", "limit", "start", "end", "keep"}), ("problem_both", {"level", "gust", "start", "end", "keep"})):
        message = texts[f"ui.push.storm.{key}"].format(**values)
        assert all(str(values[name]) in message for name in needed), (language, key)
    assert "101 km/h" in texts["ui.storm.cause_gusts"].format(**values) and "3" in texts["ui.storm.cause_warning"].format(**values)


# --- reading the forecast ----------------------------------------------------------------------------------------------


class Service:
    """Home Assistant's weather.get_forecasts for the tests."""

    def __init__(self, hass: HomeAssistant, unit: str = "km/h", features: int = WeatherEntityFeature.FORECAST_HOURLY) -> None:
        self.calls: list[dict] = []
        self.gust: float | None = 40.0
        self.fail: Exception | None = None
        self.rows: list | None = None
        hass.states.async_set(WEATHER, "sunny", {"supported_features": int(features), "wind_speed_unit": unit})
        hass.services.async_register("weather", "get_forecasts", self.answer, supports_response=SupportsResponse.ONLY)

    async def answer(self, call):
        self.calls.append(dict(call.data))
        if self.fail:
            raise self.fail
        return {WEATHER: {"forecast": self.rows if self.rows is not None else hourly(self.gust)}}


def hourly(gust: float | None, hours: int = 48) -> list[dict]:
    first = datetime.datetime.now(datetime.UTC).replace(minute=0, second=0, microsecond=0)
    return [
        {"datetime": (first + datetime.timedelta(hours=step)).isoformat(), "wind_speed": 200.0, **({} if gust is None else {"wind_gust_speed": gust})}
        for step in range(hours)
    ]


async def start(hass: HomeAssistant, mock_entry, **options):
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "storm_gust_entity_id": WEATHER, **options})
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return mock_entry.runtime_data


async def test_the_sensor_is_made_with_only_a_weather_entity_and_the_number_is_not(hass: HomeAssistant, mock_entry) -> None:
    service = Service(hass)
    service.gust = 108.0  # 30 m/s in every hour
    coordinator = await start(hass, mock_entry)
    state = hass.states.get(SENSOR)
    assert state.state == "active" and state.attributes["highest_gust"] == 108.0 and state.attributes["gust_limit"] == 90.0
    assert state.attributes["cause"].endswith("108 km/h")
    assert er.async_get(hass).async_get(f"number.{PREFIX}_storm_cover_hours") is None
    assert service.calls[0] == {"entity_id": WEATHER, "type": "hourly"}
    assert WEATHER not in coordinator.configured_entities  # a weather service that is down does not hold BattMind back
    await async_unload_and_join(hass, mock_entry)


async def test_the_forecast_is_read_at_its_interval_and_a_failure_keeps_the_last_one(hass: HomeAssistant, mock_entry, monkeypatch) -> None:
    clock = SimpleNamespace(now=1000.0)
    service = Service(hass)
    await start(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    monkeypatch.setattr(coordinator_data, "time", SimpleNamespace(monotonic=lambda: clock.now))
    coordinator._gust_forecast, coordinator._gust_next_read = None, 0.0
    service.calls.clear()

    first = await coordinator._async_storm_gusts({})
    assert first["problem"] is None and first["unit"] == "km/h" and first["rows"][0][1] == 40.0
    clock.now += coordinator_data.GUST_REFRESH_SECONDS - 1
    assert await coordinator._async_storm_gusts({}) is first and len(service.calls) == 1
    service.fail = KeyError("forecast")  # whatever the integration raises
    clock.now += 2
    kept = await coordinator._async_storm_gusts({})
    assert kept["problem"] == "failed" and (kept["rows"], kept["fetched"]) == (first["rows"], first["fetched"])
    clock.now += coordinator_data.GUST_RETRY_SECONDS + 1  # tried again sooner than after a good one
    service.fail = None
    assert (await coordinator._async_storm_gusts({}))["problem"] is None and len(service.calls) == 3
    # an entity that is gone has no forecast to keep, one that is only unavailable has
    clock.now += coordinator_data.GUST_REFRESH_SECONDS + 1
    hass.states.async_set(WEATHER, "unavailable")
    assert (await coordinator._async_storm_gusts({}))["rows"]
    clock.now += coordinator_data.GUST_RETRY_SECONDS + 1
    hass.states.async_remove(WEATHER)
    gone = await coordinator._async_storm_gusts({})
    assert gone["problem"] == "missing" and gone["rows"] == [] and len(service.calls) == 3
    await async_unload_and_join(hass, mock_entry)


async def test_a_service_that_hangs_is_only_a_missing_forecast(hass: HomeAssistant) -> None:
    from custom_components.battmind.utils.weather_gusts import async_gust_forecast

    async def hang(call):
        await asyncio.Event().wait()

    Service(hass)
    hass.services.async_register("weather", "get_forecasts", hang, supports_response=SupportsResponse.ONLY)
    asked = time.monotonic()
    assert (await async_gust_forecast(hass, WEATHER, timeout=0.01))["problem"] == "failed"
    assert time.monotonic() - asked < 2.0


async def test_the_first_plan_after_a_start_knows_the_gusts(hass: HomeAssistant, mock_entry) -> None:
    Service(hass)
    coordinator = await start(hass, mock_entry)
    coordinator._gust_forecast, coordinator._gust_next_read = None, 0.0
    assert (await coordinator._async_snapshot(include_forecast=True)).storm_gusts["rows"][0][1] == 40.0
    await async_unload_and_join(hass, mock_entry)


async def test_the_forecast_the_solar_forecast_has_read_is_not_read_twice(hass: HomeAssistant, mock_entry) -> None:
    service = Service(hass)
    coordinator = await start(hass, mock_entry)
    coordinator.config["forecast"]["entity_ids"]["hourly_service_entity_id"] = WEATHER
    coordinator._gust_next_read = 0.0
    service.calls.clear()
    assert (await coordinator._async_storm_gusts({"hourly": hourly(50.0)}))["rows"][0][1] == 50.0 and service.calls == []
    coordinator._gust_next_read = 0.0
    assert (await coordinator._async_storm_gusts({"hourly": []}))["rows"][0][1] == 40.0 and len(service.calls) == 1
    await async_unload_and_join(hass, mock_entry)


async def test_a_service_that_keeps_failing_is_asked_less_and_less_often(hass: HomeAssistant, mock_entry, monkeypatch) -> None:
    service = Service(hass)
    coordinator = await start(hass, mock_entry)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr("custom_components.battmind.coordinator.data.time", SimpleNamespace(monotonic=lambda: clock.now))

    async def wait() -> float:
        coordinator._gust_next_read = 0.0
        await coordinator._async_storm_gusts({})
        return coordinator._gust_next_read - clock.now

    failing = {"entity_id": WEATHER, "unit": None, "problem": "failed", "fetched": None, "rows": []}
    with patch("custom_components.battmind.coordinator.data.async_gust_forecast", return_value=failing):
        assert [await wait() for _ in range(5)] == [300, 600, 1200, 1800, 1800]
    # an entity that is away costs nothing to look at: every 5 minutes
    with patch("custom_components.battmind.coordinator.data.async_gust_forecast", return_value={**failing, "problem": "unavailable"}):
        assert [await wait() for _ in range(3)] == [300, 300, 300]
    with patch("custom_components.battmind.coordinator.data.async_gust_forecast", return_value=failing):
        assert await wait() == 300  # counted from the start again
    assert await wait() == 1800 and service.calls
    await async_unload_and_join(hass, mock_entry)


async def test_without_the_option_nothing_is_read(hass: HomeAssistant, mock_entry) -> None:
    service = Service(hass)
    coordinator = await start(hass, mock_entry, storm_gust_entity_id="")
    assert service.calls == [] and (await coordinator._async_snapshot()).storm_gusts is None and hass.states.get(SENSOR) is None
    await async_unload_and_join(hass, mock_entry)


# --- the settings page -------------------------------------------------------------------------------------------------


async def storm_page(hass: HomeAssistant, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "menu_solar"})
    while result["step_id"] != "storm":
        result = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    return result


async def test_the_limit_is_asked_in_the_unit_of_the_entity_and_stored_in_ms(hass: HomeAssistant, loaded_entry) -> None:
    Service(hass)
    result = await storm_page(hass, loaded_entry)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"storm_gust_entity_id": WEATHER})
    assert result["step_id"] == "storm_gusts"
    assert form_defaults(result) == {"storm_gust_limit": 90.0}
    assert result["description_placeholders"]["highest"] == "40 km/h" and result["description_placeholders"]["entity"] == WEATHER
    field = next(iter(result["data_schema"].schema.values()))
    assert field.config["unit_of_measurement"] == "km/h" and (field.config["min"], field.config["max"]) == (36, 216)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"storm_gust_limit": 72})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.options["storm_gust_entity_id"] == WEATHER and loaded_entry.options["storm_gust_limit"] == pytest.approx(20.0)
    assert loaded_entry.runtime_data.engine.storm_gust_limit() == pytest.approx(20.0)


@pytest.mark.parametrize(("unit", "end", "stored"), [("mph", "min", 10.0), ("kn", "min", 10.0), ("kn", "max", 60.0), ("m/s", "max", 60.0)])
async def test_the_lowest_and_the_highest_limit_can_be_chosen_in_every_unit(hass: HomeAssistant, loaded_entry, unit: str, end: str, stored: float) -> None:
    """22 mph is 9.8 m/s and 117 kn is 60.2: outside the limits, so the page would show the default again and the choice be lost."""
    service = Service(hass)
    state = hass.states.get(WEATHER)
    hass.states.async_set(WEATHER, state.state, {**state.attributes, "wind_speed_unit": unit})
    service.gust = 20.0
    result = await storm_page(hass, loaded_entry)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"storm_gust_entity_id": WEATHER})
    chosen = next(iter(result["data_schema"].schema.values())).config[end]
    await hass.config_entries.options.async_configure(result["flow_id"], {"storm_gust_limit": chosen})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.options["storm_gust_limit"] == stored
    result = await storm_page(hass, loaded_entry)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"storm_gust_entity_id": WEATHER})
    assert form_defaults(result) == {"storm_gust_limit": chosen}


async def test_a_limit_that_is_not_changed_is_not_rounded_and_no_gusts_are_shown(hass: HomeAssistant, loaded_entry) -> None:
    service = Service(hass)
    service.gust = None  # (the plain wind of 200 km/h is not shown as a gust)
    hass.config_entries.async_update_entry(loaded_entry, options={**loaded_entry.options, "storm_gust_limit": 22.35})
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await storm_page(hass, loaded_entry)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"storm_gust_entity_id": WEATHER})
    assert form_defaults(result) == {"storm_gust_limit": 80.0} and result["description_placeholders"]["highest"] == "–"
    await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.options["storm_gust_limit"] == 22.35


async def test_an_entity_without_an_hourly_forecast_is_refused(hass: HomeAssistant, loaded_entry) -> None:
    Service(hass, features=WeatherEntityFeature.FORECAST_DAILY)
    result = await storm_page(hass, loaded_entry)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"storm_gust_entity_id": WEATHER})
    assert result["step_id"] == "storm" and result["errors"] == {"storm_gust_entity_id": "weather_no_hourly"}
    # an empty field is off: no page for the limit
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)


# --- the repair --------------------------------------------------------------------------------------------------------


async def test_the_repair_comes_when_the_gusts_are_missing_and_goes_when_they_are_back(hass: HomeAssistant, mock_entry) -> None:
    from homeassistant.helpers import issue_registry as ir

    mock_entry.add_to_hass(hass)
    answer = SimpleNamespace(value=None)

    def watcher(options: dict) -> HealthWatcher:
        return HealthWatcher(
            hass, mock_entry, PREFIX, build_config({**MOCK_OPTIONS, **options}), [], set, lambda key, **_: key, gusts_missing=lambda: answer.value,
        )

    def issue():
        return ir.async_get(hass).async_get_issue(DOMAIN, f"{mock_entry.entry_id}_{ISSUE_STORM_GUSTS}")

    checks = watcher({"storm_gust_entity_id": WEATHER})
    for value, shown in ((None, False), (False, False), (True, True), (None, True), (True, True), (False, False), (True, True)):
        answer.value = value  # (None: the forecast can't be read now, nothing changes)
        await checks._check_storm_gusts()
        assert (issue() is not None) is shown, value
    assert issue().translation_placeholders["entity"] == WEATHER
    await watcher({})._check_storm_gusts()  # the option was cleared
    assert issue() is None


async def test_the_plan_of_a_debug_export_with_a_gust_storm_is_replayed(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    from . import debug_replay

    hass.config.config_dir = str(tmp_path)
    Service(hass).gust = 108.0
    coordinator = await start(hass, mock_entry)
    await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    response = await hass.services.async_call(DOMAIN, "export_debug", {}, blocking=True, return_response=True)
    export = debug_replay.load_export(str(tmp_path / response["files"][PREFIX]))
    assert export["planning_job"]["snapshot"]["storm_gusts"]["rows"][0][1] == 108.0
    export["planning_job"]["args"] = [True]  # (the job of the 5 minutes may have come after it: it only plans when something changed)
    result = await hass.async_add_executor_job(debug_replay.replay, export)
    assert result.error is None and result.states["storm_warning"] == "active"
    assert result.attributes["storm_warning"]["cause"] == coordinator.attributes["storm_warning"]["cause"]
    assert result.states["current_charging_rule"] == coordinator.data["current_charging_rule"]
    await async_unload_and_join(hass, mock_entry)
