"""Holiday mode (engine/holiday.py): the periods, the hours they cover, the learned consumption they leave out, the 48 hour
correction while the switch is on and off, and the restart."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.holiday import (
    DB_KEY, clean_periods, holiday_hour_starts, prune_periods, store_periods, update_periods,
)
from custom_components.battmind.engine.planner.planner import consumption_correction_factor

from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, _measured_consumption, plan, snapshot, started_engine


def _day(hour: int, minute: int = 0, days: int = 0) -> datetime.datetime:
    """A naive local time on DAY (the engine tests' day), shifted by days."""
    return datetime.datetime.combine(DAY + datetime.timedelta(days=days), datetime.time(hour, minute))


# --------------------------------------------------------------------------- #
# The periods (pure)
# --------------------------------------------------------------------------- #


def test_an_old_backup_without_the_key_has_no_period_and_no_hour() -> None:
    assert clean_periods(None) == []
    assert clean_periods("junk") == []
    assert holiday_hour_starts([], _day(12), _day(0, days=-3)) == set()


def test_malformed_periods_are_dropped() -> None:
    value = [
        {"start": _day(8), "end": _day(9)},
        {"start": _day(10), "end": _day(10)},  # nothing covered
        {"start": _day(11), "end": _day(9)},  # the end before the start
        {"start": None, "end": _day(12)},
        {"start": _day(13).replace(tzinfo=TZ), "end": None},  # a time with a zone is not a naive local time
        {"start": _day(14), "end": "2027-01-01"},
        "junk",
    ]
    assert clean_periods(value) == [(_day(8), _day(9))]
    assert clean_periods([{"start": _day(15), "end": None}]) == [(_day(15), None)]  # open: still on


def test_switching_on_and_off_stores_the_period_not_only_the_state() -> None:
    periods = update_periods([], True, _day(12, 20))
    assert periods == [(_day(12, 20), None)]
    assert update_periods(periods, True, _day(13)) == periods  # on again: the same open period
    closed = update_periods(periods, False, _day(14, 5))
    assert closed == [(_day(12, 20), _day(14, 5))]
    assert update_periods(closed, False, _day(15)) == closed  # off again: nothing changes
    assert update_periods(periods, False, _day(12, 20)) == []  # switched off in the same instant: nothing was covered


def test_the_stored_periods_survive_a_restart() -> None:
    periods = [(_day(8), _day(9)), (_day(12, 20), None)]
    assert clean_periods(store_periods(periods)) == periods


def test_a_period_is_forgotten_when_the_history_no_longer_keeps_its_days() -> None:
    first = _day(0, days=-56)
    kept = prune_periods([(_day(1, days=-60), _day(2, days=-60)), (_day(1, days=-57), _day(3, days=-50)), (_day(0, days=-5), None)], first)
    assert kept == [(first, _day(3, days=-50)), (_day(0, days=-5), None)]


def test_a_period_across_midnight_covers_both_days() -> None:
    periods = [(_day(22, days=-1), _day(6))]
    hours = holiday_hour_starts(periods, _day(7), _day(0, days=-3))
    assert _day(22, days=-1) in hours and _day(23, days=-1) in hours
    assert _day(0) in hours and _day(5) in hours
    assert _day(6) not in hours and _day(21, days=-1) not in hours


def test_a_partly_covered_hour_counts_as_holiday() -> None:
    hours = holiday_hour_starts([(_day(10, 30), _day(11, 10))], _day(12), _day(0, days=-3))
    assert hours == {_day(10), _day(11)}  # 10:30 is in the 10 o'clock hour, 11:10 in the 11 o'clock one


def test_a_period_over_the_clock_change_keeps_each_local_hour_once() -> None:
    """Naive local hours: the autumn hour that repeats is one local hour (the known limit of the price keys too)."""
    hours = holiday_hour_starts([(_day(1, 30), _day(3, 30))], _day(4), _day(0, days=-3))
    assert hours == {_day(1), _day(2), _day(3)}


def test_an_open_period_covers_the_hours_up_to_now_only() -> None:
    hours = holiday_hour_starts([(_day(8), None)], _day(10, 15), _day(0, days=-3))
    assert hours == {_day(8), _day(9), _day(10)}


# --------------------------------------------------------------------------- #
# The engine: the readers of the learned consumption
# --------------------------------------------------------------------------- #


def _read(engine: BattMindEngine, now: datetime.datetime, fn, *args):
    """A read of the engine inside a job: the clock of the engine is the job's snapshot (outside a job it is the wall clock)."""
    result = engine.run_job(snapshot(now, 50), fn, *args)
    assert result.error is None, result.error
    return result.value


def _set_holiday(engine: BattMindEngine, now: datetime.datetime, switch_on: bool) -> None:
    result = engine.run_job(snapshot(now, 50, {"holiday_mode": switch_on}), engine.sync_holiday_mode, switch_on)
    assert result.error is None, result.error


def test_hours_while_the_switch_is_on_are_not_written_to_the_consumption_history() -> None:
    now = _day(12, 59)
    engine = started_engine(now, 50)
    _set_holiday(engine, _day(12, 20), True)
    result = engine.run_job(snapshot(now, 50, {"holiday_mode": True}), engine.hour_end, _day(12))
    assert result.error is None, result.error
    assert "power_values" not in result.db_saves and "solar_available" not in result.db_saves
    assert engine.analysis_db[DB_KEY] == [{"start": _day(12, 20), "end": None}]


def test_the_forecast_rows_of_a_holiday_are_not_read() -> None:
    now = _day(12, 30)
    engine = started_engine(now, 50)
    rows = engine.power_values_db[9]["power_consumption_without_all_exclusion"]
    stamp = rows[0][0]
    hour = stamp.replace(minute=0, second=0, microsecond=0)
    engine.analysis_db[DB_KEY] = store_periods([(hour, hour + datetime.timedelta(hours=1))])
    engine._job_cache.clear()
    kept = _read(engine, now, engine.holiday_rows, rows)
    assert len(kept) == len(rows) - 1 and all(row[0] != stamp for row in kept)  # only that holiday hour's row is left out


def test_without_holiday_hours_the_rows_are_the_same_list() -> None:
    now = _day(12, 30)
    engine = started_engine(now, 50)
    rows = engine.power_values_db[9]["power_consumption_without_all_exclusion"]
    assert _read(engine, now, engine.holiday_rows, rows) is rows  # no holiday: nothing changes, not even the object


def test_too_few_normal_days_is_the_learning_state_not_a_deleted_history() -> None:
    now = _day(12, 30)
    engine = started_engine(now, 50)
    days_before = _read(engine, now, engine.consumption_days_known)
    assert days_before >= 2
    # a holiday over the whole history: every row of every hour is a holiday row
    engine.analysis_db[DB_KEY] = store_periods([(_day(0, days=-60), _day(0, days=1))])
    engine._job_cache.clear()
    assert _read(engine, now, engine.consumption_days_known) == 0
    assert _read(engine, now, engine.is_learning) is True


def test_a_holiday_switch_on_and_restart_keeps_the_open_period() -> None:
    now = _day(12, 30)
    engine = started_engine(now, 50)
    _set_holiday(engine, _day(12, 20), True)
    restarted = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    restarted_result = restarted.run_job(
        snapshot(_day(13), 50, {"holiday_mode": True}), restarted.startup, {"analysis": {DB_KEY: [{"start": _day(12, 20), "end": None}, "junk"]}},
    )
    assert restarted_result.error is None, restarted_result.error
    assert restarted.holiday_periods() == [(_day(12, 20), None)]
    assert _read(restarted, _day(13, 30), restarted.holiday_hour, _day(13, 30))  # still on: the hour after the restart is a holiday hour


def test_switch_off_closes_the_period_and_the_hours_before_stay_out() -> None:
    now = _day(14, 30)
    engine = started_engine(now, 50)
    _set_holiday(engine, _day(12, 20), True)
    _set_holiday(engine, _day(14, 5), False)
    assert engine.holiday_periods() == [(_day(12, 20), _day(14, 5))]
    assert _read(engine, _day(14, 30), engine.holiday_hour, _day(13))
    assert not _read(engine, _day(14, 30), engine.holiday_hour, _day(15))  # the first hour at home is a normal one


def test_the_correction_leaves_the_holiday_hours_out_once_the_switch_is_off() -> None:
    """Yesterday 02-05 the house was empty: the correction of the forecast is the one without them while the switch is off."""
    now = _day(12, 30)
    base = _measured_consumption(now, 600.0)["sensor.consumption"][0][0]
    yesterday = _day(2, days=-1).replace(tzinfo=TZ).timestamp()

    def correction(buffer: list, periods: list, switch_on: bool) -> float:
        engine = started_engine(now, 50)
        engine.analysis_db[DB_KEY] = store_periods(periods)
        snap = snapshot(now, 50, {"holiday_mode": switch_on})
        snap.buffers = {"sensor.consumption": buffer}
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        return engine.plan[0]["hour_cost_prediction"]["correction_factor"]

    holiday = [(_day(2, days=-1), _day(6, days=-1))]
    # the buffer holds each value until the next one: 100 W from 02:00 to 06:00 yesterday (the holiday), 600 W again after it
    empty = [(base, 600.0), (yesterday, 100.0), (yesterday + 4 * 3600, 600.0)]
    normal = correction([(base, 600.0)], [], False)
    off_with_holiday = correction(empty, holiday, False)
    assert off_with_holiday == pytest.approx(normal, abs=0.02)  # the holiday hours are out: as if the house had not been empty
    # while the switch is on the correction follows the low use of the holiday
    assert correction(empty, holiday, True) < normal - 0.05
    # without the holiday period the 100 W hours count as normal use, the factor is pulled down as well
    assert correction(empty, [], False) < normal - 0.05


def test_a_holiday_correction_that_hits_the_limit_is_the_limit_not_a_new_model() -> None:
    """The correction is limited (0.5 to 3.0). An empty house at 10 % of its normal use gets 0.5 at best: the forecast of the
    holiday stays at 50 % of normal. Numbers for the report: 60 measured hours at 10 % against 100 % forecast."""
    pairs = [(60.0, 600.0)] * 60
    assert consumption_correction_factor(pairs) == 0.5
    assert consumption_correction_factor([(60.0, 600.0)] * 20 + [(600.0, 600.0)] * 28) < 1.0


def test_a_failure_to_update_the_periods_stops_neither_the_plan_nor_the_hour(monkeypatch) -> None:
    def broken(self, switch_on=None):
        raise RuntimeError("broken")

    monkeypatch.setattr(BattMindEngine, "sync_holiday_mode", broken)
    engine = started_engine(_day(12, 30), 50)
    engine.remember_holiday_hours()  # logged, not raised
    assert plan(engine, _day(12, 30), 50).error is None


def test_a_full_plan_on_a_new_installation_with_a_holiday_period_does_not_fail(caplog) -> None:
    """An hour of the day never recorded has no rows (None): a holiday period must not turn that into an error of the plan."""
    now = _day(12, 30)
    engine = started_engine(now, 50)
    engine.power_values_db = {}  # a new installation: nothing recorded yet
    engine.analysis_db[DB_KEY] = store_periods([(_day(6), _day(10))])  # inside the 48 hours the correction reads
    engine._job_cache.clear()
    base = _measured_consumption(now, 600.0)["sensor.consumption"][0][0]
    snap = snapshot(now, 50, {"holiday_mode": False})
    snap.buffers = {"sensor.consumption": [(base, 600.0)]}
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.plan and "correction_factor" in engine.plan[0]["hour_cost_prediction"]


def test_the_hours_of_a_holiday_after_the_switch_is_off_do_not_move_the_correction_much() -> None:
    """47 hours of a holiday that just ended and one normal hour at 3 times its forecast: the holiday hours are neutral (measured
    = forecast), so the correction is about 1.04 (50 / 48), not the 3.0 of the one hour at home."""
    now = _day(12, 30)
    base = _measured_consumption(now, 600.0)["sensor.consumption"][0][0]
    spike_hour = _day(11, days=0).replace(tzinfo=TZ).timestamp()  # 11:00 today: the hour before the current one
    holiday = [(_day(0, days=0) - datetime.timedelta(hours=47), _day(11))]  # the 47 hours before 11:00 (naive local)
    buffer = [(base, 600.0), (spike_hour, 1800.0), (spike_hour + 3600, 600.0)]
    engine = started_engine(now, 50)
    engine.analysis_db[DB_KEY] = store_periods(holiday)
    snap = snapshot(now, 50, {"holiday_mode": False})
    snap.buffers = {"sensor.consumption": buffer}
    engine._job_cache.clear()
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    factor = engine.plan[0]["hour_cost_prediction"]["correction_factor"]
    assert 0.9 < factor < 1.2, factor


def test_the_backfill_from_the_statistics_leaves_the_holiday_hours_out() -> None:
    now = _day(12, 30)
    engine = started_engine(now, 50, with_history=False)
    engine.analysis_db[DB_KEY] = store_periods([(_day(9, 20, days=-1), _day(11, days=-1))])
    hours = [(now.replace(minute=0) - datetime.timedelta(hours=n)).replace(tzinfo=TZ).timestamp() for n in range(1, 48)]
    statistics = {"sensor.consumption": [(hour, 700.0) for hour in hours], "sensor.battery_power": [(hour, 0.0) for hour in hours]}
    result = engine.run_job(snapshot(now, 50), engine.power_values_backfill, statistics)
    assert result.error is None and result.value == 47 - 2
    stamps = {row[0] for values in engine.power_values_db.values() for row in values.get("power_consumption_without_all_exclusion", [])}
    assert _day(9, 59, days=-1) not in stamps and _day(10, 59, days=-1) not in stamps
    assert _day(8, 59, days=-1) in stamps and _day(11, 59, days=-1) in stamps
