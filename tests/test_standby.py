"""The standby use of the battery system (utils/standby.py): measured while the battery rests at its minimum level, the level
stands still and the battery's power sensor still shows a draw. One value per day, an EMA of the days."""
from __future__ import annotations

import datetime
import zoneinfo

import pytest

from custom_components.battmind.utils.standby import (
    STANDBY_MAX_SECONDS,
    STANDBY_MAX_W,
    STANDBY_MIN_SECONDS,
    STANDBY_MIN_W,
    add_standby_windows,
    clean_standby,
    measure_standby,
    standby_power,
)

T0 = 1_760_000_000.0  # epoch seconds: time zones do not matter to the measuring
HOUR = 3600.0


def measure(flow, levels, start=T0, end=T0 + 2 * HOUR, positive_is_charging=True, level_min=10.0, factor=1.0):
    return measure_standby(flow, levels, start, end, factor, positive_is_charging, level_min)


def test_a_flat_level_at_the_minimum_with_a_draw_is_one_window_measured_from_the_held_values() -> None:
    # one row each: the values are held (a flat level writes no new rows), that is not missing data
    windows, until = measure([(T0 - 60, 30.0)], [(T0 - HOUR, 10.0)])
    assert windows == [(T0, T0 + 2 * HOUR, pytest.approx(30.0))]
    assert until == T0 + 2 * HOUR  # still open at the end, but long enough: closed there


def test_the_power_is_the_average_of_the_held_watts() -> None:
    flow = [(T0, 20.0), (T0 + HOUR, 40.0)]
    windows, _ = measure(flow, [(T0 - HOUR, 10.0)])
    assert windows[0][2] == pytest.approx(30.0)


def test_the_sign_follows_the_sensor_setting_positive_is_into_the_battery() -> None:
    windows, _ = measure([(T0, -25.0)], [(T0 - HOUR, 10.0)], positive_is_charging=False)
    assert windows[0][2] == pytest.approx(25.0)  # the sensor's minus is charging: into the battery system
    windows, _ = measure([(T0, 25.0)], [(T0 - HOUR, 10.0)], positive_is_charging=False)
    assert windows[0][2] == pytest.approx(-25.0)


def test_a_change_of_the_level_ends_a_window_and_a_short_one_does_not_count() -> None:
    levels = [(T0 - HOUR, 10.0), (T0 + 20 * 60, 11.0), (T0 + 25 * 60, 10.0)]
    windows, _ = measure([(T0, 30.0)], levels)
    # 0-20 min is too short, 20-25 is above the minimum, back at 25 min the level has to stand still 15 minutes first
    assert [(start - T0, stop - T0) for start, stop, _ in windows] == [(40 * 60, 2 * HOUR)]


def test_above_the_minimum_nothing_is_measured() -> None:
    windows, until = measure([(T0, 30.0)], [(T0 - HOUR, 10.6)])
    assert windows == [] and until == T0 + 2 * HOUR
    # within the tolerance of a level in whole percent it is; below the configured minimum the battery is not at rest at
    # it (an inverter with a lower floor of its own still supplies the house there)
    assert measure([(T0, 30.0)], [(T0 - HOUR, 10.4)])[0] and measure([(T0, 30.0)], [(T0 - HOUR, 8.0)])[0] == []


@pytest.mark.parametrize("watt", [0.0, STANDBY_MIN_W / 2, STANDBY_MAX_W + 1, -(STANDBY_MAX_W + 1)])
def test_no_draw_or_a_draw_that_is_no_standby_is_not_measured(watt: float) -> None:
    assert measure([(T0, watt)], [(T0 - HOUR, 10.0)])[0] == []


def test_a_gap_in_either_sensor_ends_a_window() -> None:
    flow = [(T0, 30.0), (T0 + HOUR, None), (T0 + HOUR + 60, 30.0)]
    windows, _ = measure(flow, [(T0 - HOUR, 10.0)])
    assert [(start - T0, stop - T0) for start, stop, _ in windows] == [(0, HOUR), (HOUR + 60, 2 * HOUR)]
    levels = [(T0 - HOUR, 10.0), (T0 + HOUR, None), (T0 + HOUR + 60, 10.0)]
    windows, _ = measure([(T0, 30.0)], levels)
    # after a gap of the level it has to stand still 15 minutes again
    assert [(start - T0, stop - T0) for start, stop, _ in windows] == [(0, HOUR), (HOUR + 60 + 900, 2 * HOUR)]
    assert measure([], [(T0 - HOUR, 10.0)])[0] == [] and measure([(T0, 30.0)], [])[0] == []


def test_a_window_still_open_at_the_end_is_measured_whole_the_next_time() -> None:
    flow, levels = [(T0, 30.0)], [(T0 - HOUR, 10.0)]
    windows, until = measure(flow, levels, end=T0 + 20 * 60)
    assert windows == [] and until == T0  # open: not cut at the hour end, not lost either
    windows, until = measure(flow, levels, start=until, end=T0 + 80 * 60)
    assert [(start - T0, stop - T0) for start, stop, _ in windows] == [(0, 80 * 60)]


def test_a_long_rest_is_cut_into_windows_of_at_most_the_max_length() -> None:
    end = T0 + 2 * STANDBY_MAX_SECONDS + STANDBY_MIN_SECONDS / 2
    windows, until = measure([(T0, 30.0)], [(T0 - HOUR, 10.0)], end=end)
    assert [(stop - start) for start, stop, _ in windows] == [STANDBY_MAX_SECONDS, STANDBY_MAX_SECONDS]
    assert until == T0 + 2 * STANDBY_MAX_SECONDS  # the open rest is measured the next time


def test_the_edges_of_a_rest_are_left_out() -> None:
    """The level just reached the minimum (the last of a discharge for the house that the level does not show yet): a
    window starts only when it has stood still for 15 minutes."""
    windows, _ = measure([(T0, 30.0)], [(T0 - 60, 11.0), (T0, 10.0)])
    assert [(start - T0, stop - T0) for start, stop, _ in windows] == [(900, 2 * HOUR)]


def test_a_draw_that_varies_is_no_standby() -> None:
    """A house that is still supplied from the battery varies; a standby draw is steady (small steps are fine)."""
    varying = [(T0 + minute * 60, 20.0 if minute % 20 else 90.0) for minute in range(0, 120, 10)]
    assert measure(varying, [(T0 - HOUR, 10.0)])[0] == []
    steady = [(T0 + minute * 60, 25.0 if minute % 20 else 40.0) for minute in range(0, 120, 10)]
    assert measure(steady, [(T0 - HOUR, 10.0)])[0]


def test_the_unit_factor_converts_to_watt() -> None:
    windows, _ = measure([(T0, 0.03)], [(T0 - HOUR, 10.0)], factor=1000.0)
    assert windows[0][2] == pytest.approx(30.0)


def local_day(timestamp: float, tz=zoneinfo.ZoneInfo("Europe/Copenhagen")) -> int:
    return datetime.datetime.fromtimestamp(timestamp, tz).date().toordinal()


def test_one_value_per_day_and_an_ema_of_the_days_after_enough_days_and_windows() -> None:
    database = clean_standby(None)
    day = 86400.0
    for index, watt in enumerate([20.0, 20.0, 20.0]):
        add_standby_windows(database, [(T0 + index * day, T0 + index * day + HOUR, watt)], local_day)
    result = standby_power(database)
    assert result["judged"] is False and result["days"] == 3 and result["windows"] == 3  # too few windows
    for index in range(3):
        add_standby_windows(database, [(T0 + index * day + 2 * HOUR, T0 + index * day + 3 * HOUR, 40.0 if index == 2 else 20.0)], local_day)
    result = standby_power(database)
    assert result["judged"] is True and result["windows"] == 6
    # the median of a day: 20 on the first two, 30 on the last; the EMA follows the newest day
    assert 20.0 < result["w"] < 30.0
    assert result["direction"] == "in"


def test_a_day_is_the_local_day_also_on_a_dst_day() -> None:
    database = clean_standby(None)
    tz = zoneinfo.ZoneInfo("Europe/Copenhagen")
    # 2026-10-25 is 25 hours long in Copenhagen: 00:30 and 23:30 local are one day
    first = datetime.datetime(2026, 10, 25, 0, 30, tzinfo=tz).timestamp()
    last = datetime.datetime(2026, 10, 25, 23, 30, tzinfo=tz).timestamp()
    add_standby_windows(database, [(first, first + HOUR, 20.0), (last - HOUR, last, 30.0)], local_day)
    assert list(database["days"]) == [str(datetime.date(2026, 10, 25).toordinal())]


def test_what_is_stored_is_cleaned_and_kept_short() -> None:
    database = clean_standby({"days": {"x": [1.0], "738000": ["a", 20.0, float("nan")], "738001": "bad"}, "until": "soon", "sensors": 3})
    assert database["days"] == {"738000": [20.0]} and database["until"] == 0.0 and database["sensors"] is None
    assert standby_power(clean_standby(None)) == {"w": None, "direction": None, "days": 0, "windows": 0, "judged": False}


def test_the_hour_end_measures_and_publishes_the_standby_use() -> None:
    """The live engine: a battery at its minimum level all night with the power sensor at 30 W (+ is discharging in the
    tests' setup: out of the battery system). Measured at the hour end, never twice, published; the plan does not count on
    it (the switch standby_drain_in_plan is off by default).
    Another power sensor starts over (the level sensor, the sign and the minimum level are kept with it the same way)."""
    from .engine_helpers import DAY, TZ, snapshot, started_engine

    now = datetime.datetime.combine(DAY, datetime.time(4, 59))
    engine = started_engine(now, 10.0)
    level_min = engine.config["solar"]["powerwall_battery_level_min"]
    start = datetime.datetime.combine(DAY, datetime.time(1, 0), tzinfo=TZ).timestamp()
    snap = snapshot(now, level_min)
    snap.buffers = {"sensor.battery_power": [(start, 30.0)], "sensor.battery_level": [(start, float(level_min))]}
    snap.units["sensor.battery_level"] = "%"
    result = engine.run_job(snap, engine.hour_end, now.replace(minute=0))
    assert result.error is None, result.error
    database = engine.analysis_db["standby"]
    assert database["sensors"] == ["sensor.battery_power", "sensor.battery_level", False, round(float(level_min), 1)]
    # 01:15 (the level stood still 15 minutes) - 05:00: a window of the max. length and one of the rest up to the hour end
    assert database["days"] == {str(DAY.toordinal()): [-30.0, -30.0]}
    published = result.attributes["analysis"]["standby"]
    assert published == {"w": -30.0, "direction": "out", "days": 1, "windows": 2, "judged": False, "plan": {"enabled": False, "kwh": 0.0, "reason": "off"}}
    # the same hour again measures nothing twice
    assert engine.run_job(snap, engine.hour_end, now.replace(minute=0)).error is None
    assert engine.analysis_db["standby"]["days"] == {str(DAY.toordinal()): [-30.0, -30.0]}
    # another power sensor: what was measured was another sensor's
    engine.config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"] = "sensor.other_power"
    assert engine.run_job(snap, engine.hour_end, now.replace(minute=0)).error is None
    assert engine.analysis_db["standby"]["days"] == {}
