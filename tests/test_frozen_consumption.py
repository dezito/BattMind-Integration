"""Hours in which the house consumption sensor stood still (engine/frozen_consumption.py)."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from custom_components.battmind.const import LEARNING_MIN_DAYS
from custom_components.battmind.engine.frozen_consumption import DB_KEY, FROZEN_SECONDS, frozen_runs, run_hours
from custom_components.battmind.engine.holiday import open_watch
from custom_components.battmind.management.backup import _async_with_holiday_periods
from custom_components.battmind.management.health_checks import FROZEN_AFTER
from custom_components.battmind.utils.codec import decode, encode

from .engine_helpers import DAY, TZ, snapshot, started_engine

H = 3600.0
KEY = "power_consumption_without_all_exclusion"


def _day(hour: int, minute: int = 0, days: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(DAY + datetime.timedelta(days=days), datetime.time(hour, minute))


def _ts(moment: datetime.datetime) -> float:
    return moment.replace(tzinfo=TZ).timestamp()


def test_the_time_is_the_same_as_the_repairs() -> None:
    assert FROZEN_SECONDS == FROZEN_AFTER.total_seconds()


def test_a_stretch_needs_six_hours_of_the_same_number() -> None:
    assert frozen_runs([(0.0, 400.0)], 6 * H) == [(0.0, 6 * H, 400.0)]
    assert frozen_runs([(0.0, 400.0)], 6 * H - 1) == []
    assert frozen_runs([(0.0, 400.0), (3 * H, 401.0)], 8 * H) == []
    assert frozen_runs([(0.0, 400.0), (3 * H, 400.0), (7 * H, 500.0)], 8 * H) == [(0.0, 7 * H, 400.0)]  # written again is no change
    assert frozen_runs([], 8 * H) == []


def test_a_lost_sensor_does_not_end_a_stretch_but_is_no_part_of_its_end() -> None:
    restart = [(0.0, 400.0), (3 * H, None), (3 * H + 60, 400.0)]
    assert frozen_runs(restart, 7 * H) == [(0.0, 7 * H, 400.0)]
    assert frozen_runs([(0.0, 400.0), (5 * H, None)], 9 * H) == []  # five hours known, then lost
    assert frozen_runs([(0.0, 400.0), (7 * H, None), (9 * H, 500.0)], 10 * H) == [(0.0, 7 * H, 400.0)]
    assert frozen_runs([(0.0, None)], 9 * H) == []


def test_a_partly_covered_hour_counts_and_the_next_one_does_not() -> None:
    hours = run_hours([(_ts(_day(1, 30)), _ts(_day(8)), 400.0)], TZ)
    assert hours == {_day(hour) for hour in range(1, 8)}


def test_the_hours_over_a_clock_change_are_real_hours() -> None:
    """25 October 2026: 02 is there twice, so 7 real hours from 00:00 end at 06:00."""
    start = datetime.datetime(2026, 10, 25, tzinfo=TZ).timestamp()
    assert run_hours([(start, start + 7 * H, 400.0)], TZ) == {datetime.datetime(2026, 10, 25, hour) for hour in range(6)}


def _hour_end(engine, now: datetime.datetime, rows: list):
    snap = snapshot(now, 50)
    snap.buffers = {"sensor.consumption": rows}
    result = engine.run_job(snap, engine.hour_end, now.replace(minute=0))
    assert result.error is None, result.error
    return result


def _learned(engine, now: datetime.datetime, hour: int) -> list:
    result = engine.run_job(snapshot(now, 50), lambda: engine.learned_rows(engine.power_values_db[hour][KEY]))
    assert result.error is None, result.error
    return result.value


def _stuck(since: datetime.datetime) -> list:
    """A sensor that lives until since, then shows 5000 W for ever."""
    first = _ts(_day(0))
    return [*((first + index * 600, 600.0 + index % 2) for index in range(int((_ts(since) - first) // 600))), (_ts(since), 5000.0)]


def test_the_hours_from_the_first_one_are_left_out_of_what_is_learned() -> None:
    engine = started_engine(_day(5), 50)
    rows = _stuck(_day(6))
    for hour in range(6, 11):
        _hour_end(engine, _day(hour, 59), rows)
    now = _day(11, 59)
    assert DB_KEY not in engine.analysis_db or engine.analysis_db[DB_KEY] == []
    assert len(_learned(engine, now, 6)) == 11  # five hours: the sensor may be steady
    _hour_end(engine, _day(12, 59), rows)
    assert engine.analysis_db[DB_KEY] == [_day(hour) for hour in range(6, 13)]
    learned = _learned(engine, now, 6)
    assert len(learned) == 10 and all(row[0].date() != DAY for row in learned)
    assert len(engine.power_values_db[6][KEY]) == 11  # never deleted
    # the sensor lives again: the later hours count, the marked ones stay out
    _hour_end(engine, _day(14, 59), [*rows, (_ts(_day(13)), 610.0), (_ts(_day(13, 30)), 620.0)])
    assert engine.analysis_db[DB_KEY] == [_day(hour) for hour in range(6, 13)]
    assert len(_learned(engine, _day(14, 59), 14)) == 11


def test_a_sensor_that_is_steady_every_night_does_not_lose_its_nights() -> None:
    engine = started_engine(_day(12), 50)
    stamps = [row[0] for row in engine.power_values_db[3][KEY]]
    marked = [stamp.replace(minute=0) for stamp in stamps]
    assert len(stamps) == 10
    for count, left in ((4, 6), (5, 10), (7, 10), (10, 10)):  # only a minority is stuck; most nights the same is how the sensor is
        engine.analysis_db[DB_KEY] = sorted(marked[:count])
        assert len(_learned(engine, _day(12), 3)) == left
    result = engine.run_job(snapshot(_day(12), 50), engine.is_learning)
    assert result.value is False
    result = engine.run_job(snapshot(_day(12), 50), lambda: engine.unfrozen_rows([[marked[0], 1.0], [_day(3), 2.0], [_day(4), 2.0]], LEARNING_MIN_DAYS))
    assert len(result.value) == 3  # too few others


@pytest.mark.parametrize(("included", "marked"), [(False, False), (True, True)])
def test_a_sensor_at_zero_while_the_battery_covers_the_house_is_not_stuck(included: bool, marked: bool) -> None:
    engine = started_engine(_day(5), 50, options={"power_consumption_entity_id_include_powerwall_discharging": included})
    snap = snapshot(_day(12, 59), 50)
    first = _ts(_day(0))
    sign = -1 if engine.config["home"]["invert_powerwall_watt_flow_entity_id"] else 1
    snap.buffers = {"sensor.consumption": [(first, 0.0)], "sensor.battery_power": [(first, sign * 500.0)]}
    assert engine.run_job(snap, engine.remember_frozen_hours).error is None
    assert bool(engine.analysis_db.get(DB_KEY)) is marked


def test_the_first_hours_leave_the_judgement_of_a_day_that_is_closed() -> None:
    engine = started_engine(_day(0), 50)
    yesterday = _day(0, days=-1)
    pred = {"ema": 1.0, "trend": 1.0, "average": 1.0}
    engine.analysis_db["hours"] = {
        yesterday.replace(hour=hour).strftime("%Y-%m-%dT%H"): {"use": 5.0 if hour >= 20 else 1.0, "pred": dict(pred)} for hour in range(24)
    }
    engine.analysis_db["days"][yesterday.date().isoformat()] = {"final": True, "home": 7.0, "forecast": {"hours": 24, "use": 40.0, "ema": [16.0, -16.0]}}
    snap = snapshot(_day(2, 59), 50)
    snap.buffers = {"sensor.consumption": [(_ts(_day(0, days=-1)), 600.0), (_ts(_day(18, days=-1)), 1000.0), (_ts(_day(20, days=-1)), 5000.0)]}
    # 600 W for 18 hours is a stretch too: only 18 and 19 are left
    assert engine.run_job(snap, engine.remember_frozen_hours).error is None
    day = engine.analysis_db["days"][yesterday.date().isoformat()]
    assert day["forecast"]["hours"] == 2 and day["forecast"]["ema"] == [0.0, 0.0]
    assert day["home"] == 7.0 and day["final"] is True


def test_the_holiday_watch_does_not_store_a_stuck_hour() -> None:
    engine = started_engine(_day(5), 50)
    engine.analysis_db["holiday"] = [{"start": _day(0), "end": None}]
    now = _day(12, 59)

    def stored(marked: list) -> list:
        engine.analysis_db[DB_KEY] = marked
        snap = snapshot(now, 50, {"holiday_mode": True})
        rows = [(_ts(_day(0)) + index * 600, 600.0 + index % 2) for index in range(78)]
        snap.buffers = {"sensor.consumption": rows, "sensor.battery_power": [(stamp, 0.0) for stamp, _ in rows], "sensor.battery_level": [(stamp, 50.0) for stamp, _ in rows]}
        assert engine.run_job(snap, engine.record_holiday_hour, _day(12)).error is None
        return (open_watch(engine.analysis_db["holiday"]) or {"hours": []})["hours"]

    assert stored([_day(12)]) == []
    assert len(stored([])) == 1


async def test_a_restore_keeps_the_marks_of_now() -> None:
    async def load() -> dict:
        return {"analysis": encode({DB_KEY: [_day(3), _day(4)]})}

    async def run(fn):
        return fn()

    storage = SimpleNamespace(async_load_raw=load, hass=SimpleNamespace(async_add_executor_job=run))
    raw = encode({DB_KEY: [_day(1)], "days": {"x": 1}})
    merged = decode(await _async_with_holiday_periods(storage, raw, None))  # type: ignore[arg-type]
    assert merged[DB_KEY] == [_day(1), _day(3), _day(4)] and merged["days"] == {"x": 1}


def test_the_solar_surplus_leaves_the_hours_out() -> None:
    engine = started_engine(_day(12), 50)
    scores = engine.solar_available_db[12]
    score = next(iter(scores))
    for key in scores:
        scores[key] = []
    scores[score] = [[_day(12, 59, -1), 9000.0], [_day(12, 59, -2), 1000.0], [_day(12, 59, -3), 1000.0]]

    def surplus(marked: list) -> float:
        engine.analysis_db[DB_KEY] = marked
        result = engine.run_job(snapshot(_day(12), 50), engine._database_solar, score, _day(12))
        assert result.error is None, result.error
        return result.value[0]

    assert surplus([_day(12, days=-1)]) == pytest.approx(1.0)
    assert surplus([]) > 1.5


def test_the_correction_does_not_follow_a_stuck_sensor() -> None:
    now = _day(12, 30)

    def correction(marked: list, stuck: float = 5000.0) -> float:
        engine = started_engine(now, 50)
        engine.analysis_db[DB_KEY] = marked
        snap = snapshot(now, 50)
        base = _ts(_day(0, days=-3))
        snap.buffers = {"sensor.consumption": [(base, 600.0), (_ts(_day(2)), stuck)]}
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        return engine.plan[0]["hour_cost_prediction"]["correction_factor"]

    marked = [_day(hour) for hour in range(2, 13)]
    assert correction([]) > 1.5
    assert correction(marked) == correction(marked, 600.0) < 1.0  # whatever number it is stuck on


def test_the_judged_forecast_of_the_hours_is_dropped_and_a_bad_store_is_cleaned() -> None:
    engine = started_engine(_day(5), 50)
    engine.analysis_db["hours"] = {"%sT07" % DAY.isoformat(): {"pred": {"ema": 0.6}}, "%sT05" % DAY.isoformat(): {"pred": {"ema": 0.6}}}
    snap = snapshot(_day(12, 59), 50)
    snap.buffers = {"sensor.consumption": _stuck(_day(6))}
    assert engine.run_job(snap, engine.remember_frozen_hours).error is None
    assert engine.analysis_db["hours"]["%sT07" % DAY.isoformat()]["pred"] == {}
    assert engine.analysis_db["hours"]["%sT05" % DAY.isoformat()]["pred"] == {"ema": 0.6}
    engine.load_analysis_db({DB_KEY: [_day(3), "junk", None, _day(4, 30)]})
    assert engine.analysis_db[DB_KEY] == [_day(3)]


def _stuck_days(engine, hour: int) -> list:
    """The hour's rows of three days (3 to 5 days ago) hold what the sensor was stuck on; returns their marks."""
    marked = [_day(hour, days=-days) for days in (3, 4, 5)]
    for row in engine.power_values_db[hour][KEY]:
        if row[0].replace(minute=0) in marked:
            row[1] = 5000.0
    return sorted(marked)


def test_the_holiday_watch_compares_with_a_forecast_without_the_stuck_rows() -> None:
    engine = started_engine(_day(5), 50)
    engine.analysis_db["holiday"] = [{"start": _day(0), "end": None}]
    engine.analysis_db[DB_KEY] = _stuck_days(engine, 12)
    snap = snapshot(_day(12, 59), 50, {"holiday_mode": True})
    rows = [(_ts(_day(0)) + index * 600, 600.0 + index % 2) for index in range(78)]
    snap.buffers = {"sensor.consumption": rows, "sensor.battery_power": [(stamp, 0.0) for stamp, _ in rows]}
    assert engine.run_job(snap, engine.record_holiday_hour, _day(12)).error is None
    assert open_watch(engine.analysis_db["holiday"])["hours"][-1][2] == 600.0


def test_a_neutral_holiday_hour_has_the_weight_of_a_normal_one() -> None:
    now = _day(12, 30)

    def correction(stuck: bool) -> float:
        engine = started_engine(now, 50)
        engine.analysis_db["holiday"] = [{"start": _day(5, days=-1), "end": _day(6, days=-1)}]
        if stuck:
            engine.analysis_db[DB_KEY] = _stuck_days(engine, 5)
        snap = snapshot(now, 50)
        snap.buffers = {"sensor.consumption": [(_ts(_day(0, days=-3)), 900.0)]}
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        return engine.plan[0]["hour_cost_prediction"]["correction_factor"]

    assert correction(True) == correction(False) != 1.0
