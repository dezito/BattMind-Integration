"""Battery level plausibility (utils/level_guard.py). A reading the battery cannot have reached is held, not believed, for the time
it is shown (LEVEL_HOLD_SECONDS). Rules, in order: a range clamp (-2..102 %), an exact 0 held from a level above 5 %, a reading
after a believed 0 believed at once, otherwise the power and the size decide. The published action and the automation test go
through the engine; the judgement is the same whichever path reads it."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.engine.battery import Battery
from custom_components.battmind.utils.level_guard import (
    LEVEL_HOLD_SECONDS,
    LevelLimits,
    clamp_level,
    live_level,
    scan_levels,
)
from custom_components.battmind.utils.power import WindowCalculator

from .engine_helpers import DAY, TZ, snapshot, started_engine

BASE = datetime.datetime.combine(DAY, datetime.time(10, 0), tzinfo=TZ)
LIMITS = LevelLimits(size_kwh=10.0, power_kw=5.0)  # 0.5C: 60 points an hour with the margin
ONE_C = LevelLimits(size_kwh=10.0, power_kw=10.0)  # 1C: 120 points an hour
TWO_C = LevelLimits(size_kwh=10.0, power_kw=20.0)  # 2C: 240 points an hour
ENTITY = "sensor.level"  # the Stub config
BATTERY_ENTITY = "sensor.battery_level"  # the engine's configured level sensor (tests/engine_helpers.py)


def at(minutes: float) -> float:
    """Epoch seconds of a row `minutes` after BASE."""
    return (BASE + datetime.timedelta(minutes=minutes)).timestamp()


def naive(minutes: float) -> datetime.datetime:
    """The time `minutes` after BASE as the engine gives it (naive, local)."""
    return (BASE + datetime.timedelta(minutes=minutes)).replace(tzinfo=None)


def levels(rows: list, limits: LevelLimits = LIMITS) -> list:
    """The believed level after each row."""
    return scan_levels(rows, limits)[0]


class Stub(Battery):
    def __init__(self, rows, state: str, now: datetime.datetime, solar: bool = True, power: float = 5.0) -> None:
        self.config = {"home": {"entity_ids": {"powerwall_battery_level_entity_id": ENTITY}}}
        if solar:
            self.config["solar"] = {"powerwall_battery_size": 10.0}
        self.max_kwh_charging = power
        self.max_kwh_discharging = -power
        self._wc = WindowCalculator({ENTITY: rows}, {}, {}, TZ)
        self._job_cache = {}
        self._state = state
        self._now = now

    def entity_state(self, entity_id):
        return self._state

    def now(self):
        return self._now


def _ts(when: datetime.datetime) -> float:
    return when.replace(tzinfo=TZ).timestamp()


def _measured(result) -> float | None:
    return result.attributes["powerwall_action"]["battery_level_measured"]["percent"]


def _plan(result) -> dict:
    """The published plan: the whole action attribute but the measurement."""
    return {key: value for key, value in result.attributes["powerwall_action"].items() if key != "battery_level_measured"}


# --- the range ------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [(-2.0, 0.0), (-0.3, 0.0), (0.0, 0.0), (50.5, 50.5), (100.0, 100.0),
                                              (100.4, 100.0), (102.0, 100.0)])
def test_small_overshoots_are_clamped_to_0_or_100(raw: float, expected: float) -> None:
    assert clamp_level(raw) == expected


@pytest.mark.parametrize("raw", [-2.5, 102.5, 150.0, float("nan"), float("inf"), True, None, "50"])
def test_further_out_or_not_a_number_is_no_level(raw) -> None:
    assert clamp_level(raw) is None


def test_a_level_that_stays_above_100_for_over_two_hours_is_100_and_believed() -> None:
    rows = [(at(-200), 90.0), (at(-120), 100.4), (at(0), 100.4)]  # 100.4 for two hours: clamped, not an outage
    assert levels(rows)[-1] == 100.0
    stub = Stub([(at(-200), 90.0), (at(-120), 100.4)], "100.4", naive(0))
    assert stub.get_battery_level_or_none(stale_ok=False) == 100.0  # believed live, not the fail-safe path


def test_a_small_negative_reading_counts_as_the_clamped_0_for_the_zero_rule() -> None:
    # -0.3 is clamped to 0 and rule b uses that clamped value: an exact-0 reading from 60 % is held, whatever the time
    assert levels([(at(-2), 60.0), (at(0), -0.3)]) == [60.0, 60.0]
    assert levels([(at(-200), 60.0), (at(0), -0.3)]) == [60.0, 60.0]
    # a reading of 0.4 is an ordinary reading in 0-100: judged by the rate, like any other
    assert levels([(at(-2), 60.0), (at(0), 0.4)]) == [60.0, 60.0]
    assert levels([(at(-200), 60.0), (at(0), 0.4)]) == [60.0, 0.4]


def test_a_reading_further_out_than_the_clamp_is_no_level_for_any_length_of_time() -> None:
    rows = [(at(0), 60.0), (at(5), 150.0), (at(300), 150.0)]  # still 150 five hours later
    assert levels(rows) == [60.0, 60.0, 60.0]


# --- an exact 0 -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("limits", [LIMITS, ONE_C, TWO_C], ids=["0.5C", "1C", "2C"])
@pytest.mark.parametrize("believed", [10.0, 30.0, 60.0])
def test_a_false_zero_is_held_from_10_30_and_60_percent_at_every_c_rate(believed: float, limits: LevelLimits) -> None:
    rows = [(at(-2), believed), (at(0), 0.0)]
    assert levels(rows, limits) == [believed, believed]
    stub = Stub([(at(-2), believed), (at(0), 0.0)], "0", naive(0), power=limits.power_kw)
    assert stub.get_battery_level_or_none(stale_ok=False) is None
    assert stub.get_battery_level_or_none() == believed


def test_an_exact_zero_from_5_percent_is_not_held_by_the_zero_rule() -> None:
    # the zero rule starts above 5 %: from 5 % the rate decides (5 points in 2 minutes is possible)
    assert levels([(at(-2), 5.0), (at(0), 0.0)]) == [5.0, 0.0]


def test_a_zero_from_a_level_above_5_percent_is_held_however_long_it_has_been_since_that_level() -> None:
    rows = [(at(-600), 60.0), (at(0), 0.0)]  # 10 hours after the 60 %, the zero is still held at first
    assert levels(rows) == [60.0, 60.0]


def test_a_zero_that_persists_is_believed_after_the_hold() -> None:
    rows = [(at(-15), 60.0), (at(-5), 0.0)]
    stub = Stub(rows, "0", naive(6))
    assert stub.get_battery_level_or_none(stale_ok=False) == 0.0  # 11 minutes shown at 06:00 after the zero at -5 min


# --- after a believed 0 -----------------------------------------------------------------------------------------------------


def test_any_reading_after_a_believed_zero_is_believed_at_once() -> None:
    rows = [(at(-30), 60.0), (at(-20), 0.0), (at(-9), 0.0), (at(-8), 50.0)]  # held, then believed, then 50 at once
    assert levels(rows) == [60.0, 60.0, 0.0, 50.0]


def test_a_false_first_zero_without_history_is_believed_as_it_is_the_only_level() -> None:
    assert levels([(at(0), 0.0)]) == [0.0]


def test_repeated_zero_rows_after_a_believed_zero_stay_zero() -> None:
    rows = [(at(-30), 60.0), (at(-20), 0.0), (at(-9), 0.0), (at(-1), 0.0)]
    assert levels(rows)[-1] == 0.0


# --- the rate: power and size since the believed row, or since the level was lost ------------------------------------------


def test_a_change_the_power_and_size_allow_is_believed_at_once() -> None:
    rows = [(at(-60), 60.0), (at(0), 40.0)]  # 20 points in an hour at 0.5C
    assert levels(rows) == [60.0, 40.0]


def test_a_change_too_large_for_the_time_since_the_believed_row_is_held() -> None:
    rows = [(at(-1), 60.0), (at(0), 20.0)]  # 40 points in one minute: not possible
    assert levels(rows) == [60.0, 60.0]


def test_after_a_gap_the_change_is_allowed_from_the_moment_the_level_was_lost() -> None:
    # 60 %, then unavailable from 10:00 to 10:30, then 20 % at 10:30: 30 minutes lost, 50 points at 0.5C is allowed
    rows = [(at(-30), 60.0), (at(0), None), (at(30), 20.0)]
    assert levels(rows) == [60.0, 60.0, 20.0]


def test_a_recalibrated_level_that_stays_is_believed_after_the_hold() -> None:
    rows = [(at(0), 60.0), (at(1), 95.0), (at(10), 95.0), (at(11), 95.0)]  # 35 points in a minute: held
    assert levels(rows) == [60.0, 60.0, 60.0, 95.0]  # 9 minutes shown at 10: held; 10 minutes shown at 11: believed
    assert levels(rows[:3]) == [60.0, 60.0, 60.0]


# --- the hold: time shown, gaps pause it, runs belong to their value -----------------------------------------------------


def test_the_hold_is_600_seconds_of_shown_time() -> None:
    assert LEVEL_HOLD_SECONDS == 600.0
    rows = [(at(0), 60.0), (at(1), 0.0), (at(10), 0.0), (at(10.9), 0.0), (at(11), 0.0)]
    assert levels(rows) == [60.0, 60.0, 60.0, 60.0, 0.0]  # held for 9.9 minutes, believed at 11 min


def test_a_gap_pauses_the_hold_and_does_not_end_it() -> None:
    # 60, then 0 for 1 minute, unavailable for 29 minutes, then 0 again: 1 minute shown so far, still held
    rows = [(at(0), 60.0), (at(1), 0.0), (at(2), None), (at(31), 0.0)]
    assert levels(rows) == [60.0, 60.0, 60.0, 60.0]
    # 9 more minutes shown (10 in all): believed
    rows += [(at(40), 0.0)]
    assert levels(rows)[-1] == 0.0


def test_a_real_zero_on_a_sensor_that_drops_out_often_is_believed_in_the_end() -> None:
    rows = [(at(0), 60.0)]
    minute = 1.0
    while minute < 60:  # 0 for 2 minutes, gap for 2 minutes, repeated
        rows += [(at(minute), 0.0), (at(minute + 2), None)]
        minute += 4
    assert levels(rows)[-1] == 0.0


def test_a_zero_then_a_real_level_within_the_run_is_judged_as_the_real_level() -> None:
    # 60, then 0 for 9 minutes, then 95 for 1 minute: the 9 minutes of zero must not accept the 95
    rows = [(at(0), 60.0), (at(1), 0.0), (at(10), 95.0), (at(11), 95.0)]
    assert levels(rows) == [60.0, 60.0, 60.0, 60.0]  # 95 at 10 min: 35 points is more than the 27 allowed since the 60 %
    assert levels(rows + [(at(17), 95.0)])[-1] == 60.0  # 33 allowed by then, and 7 minutes of 95 shown: still held
    assert levels(rows + [(at(20), 95.0)])[-1] == 95.0  # 10 minutes of 95 shown: believed


def test_small_movement_of_non_zero_readings_does_not_restart_the_hold() -> None:
    # held readings 1 and 2 alternating (no change between 0 and non-zero): one count, believed at 10 minutes shown
    rows = [(at(0), 60.0)] + [(at(minute), 1.0 if minute % 2 else 2.0) for minute in range(1, 11)]
    assert levels(rows)[-2] == 60.0  # 9 minutes shown
    assert levels(rows + [(at(11), 2.0)])[-1] == 2.0  # 10 minutes shown: the level is believed


def test_alternating_zero_and_non_zero_restarts_the_count_each_reading_so_the_old_level_stays() -> None:
    # a change between exact 0 and non-zero starts a new count: 60, then 0 and 1 alternating is never believed; the last
    # believed level (60) stays for as long as the sensor flaps like this. After about 45 minutes the rate allows the 1 % reading
    # from the 60 % row, so the first 30 minutes are checked here
    rows = [(at(0), 60.0)] + [(at(minute), 0.0 if minute % 2 else 1.0) for minute in range(1, 31)]
    assert set(levels(rows)) == {60.0}


def test_a_level_falling_4_points_every_5_minutes_after_a_40_point_jump_is_believed_within_600_seconds() -> None:
    rows = [(at(0), 60.0), (at(1), 30.0)]  # a 30-point drop in a minute: held
    value = 30.0
    for minute in range(6, 32, 5):  # 4 points lower every 5 minutes, still falling: 26, 22, 18, 14, 10, 6 (at 6, 11 ... 31 min)
        value -= 4.0
        rows.append((at(minute), value))
    judged = levels(rows)
    first = next(index for index, level in enumerate(judged) if level != 60.0)
    assert rows[first][0] - at(1) <= 600.0 + 1e-6  # believed when 600 s have been shown (the reading at 11 min)
    assert judged[-1] == rows[-1][1] == 6.0  # the falling level is followed to its end


def test_noise_of_3_points_after_a_40_point_jump_is_believed_within_600_seconds_of_shown_time() -> None:
    noise = [3.0, -3.0, 2.0, -2.0, 3.0, -3.0, 1.0, -1.0, 3.0, -3.0, 2.0, -2.0, 0.0, 3.0]
    rows = [(at(0), 60.0)] + [(at(1 + index), 20.0 + offset) for index, offset in enumerate(noise)]
    judged = levels(rows)
    first = next(index for index, level in enumerate(judged) if level != 60.0)
    assert rows[first][0] - at(1) <= 600.0 + 1e-6
    assert abs(judged[first] - 20.0) <= 3.0 + 1e-6  # the believed level is one of the readings: 20 % +- 3


def test_0_13_kw_per_kwh_with_readings_every_9_minutes_believes_each_drop_after_the_hold() -> None:
    # 1.3 kW on 10 kWh: 13 points an hour. A drop of 20 points in one reading is held, then 2 points less every 9 minutes.
    limits = LevelLimits(10.0, 1.3)
    rows = [(at(0), 60.0)]
    value = 40.0
    for minute in range(9, 91, 9):
        rows.append((at(minute), value))
        value -= 2.0
    judged = levels(rows, limits)
    first = next(index for index, level in enumerate(judged) if level != 60.0)
    # 600 s of shown time is reached at the reading after 10 minutes of shown time: the count is 9-minute steps, so the
    # believed moment is at most one reading interval after the 600 s (the sensor shows a level only between its readings)
    assert rows[first][0] - at(9) <= 600.0 + 540.0 + 1e-6
    assert judged[-1] < 60.0  # the falling level is followed to its end


def test_flapping_between_a_level_and_0_never_believes_the_0() -> None:
    rows = [(at(0), 60.0)]
    for minute in range(1, 31):
        rows.append((at(minute), 0.0 if minute % 2 else 60.0))
    assert set(levels(rows)) == {60.0}


def test_a_sensor_frozen_for_2_hours_then_a_real_drop_from_60_to_20_is_believed() -> None:
    rows = [(at(-120), 60.0), (at(0), 20.0)]  # no rows in between: the sensor reported 60 and nothing else
    assert levels(rows) == [60.0, 20.0]


# --- the state is kept and probed without change --------------------------------------------------------------------------


def test_the_live_reading_is_judged_against_the_history_and_the_state_is_not_changed() -> None:
    rows = [(at(0), 60.0), (at(2), 0.0)]
    _levels, state = scan_levels(rows, LIMITS)
    assert live_level(state, 0.0, at(8), LIMITS)[:2] == (60.0, True)  # 6 minutes shown: held
    assert live_level(state, 0.0, at(12), LIMITS)[:2] == (0.0, False)  # 10 minutes shown: believed
    assert state.value == 60.0 and state.run_last == at(2)  # the probe changed nothing


def test_daylight_saving_counts_the_real_time_between_two_readings() -> None:
    # 01:50 CET to 03:05 CEST on the spring change: 15 minutes of real time
    ref = datetime.datetime(2026, 3, 29, 1, 50, tzinfo=TZ).timestamp()
    bad = datetime.datetime(2026, 3, 29, 3, 5, tzinfo=TZ).timestamp()
    # 55 points in 15 minutes is not possible at 0.5C (32 allowed with the lag); counted on the clock (75 minutes) it would be
    assert levels([(ref, 60.0), (bad, 5.0)]) == [60.0, 60.0]


# --- the level the plan and the notifications use -------------------------------------------------------------------------


def test_a_false_zero_is_held_at_the_last_credible_level_for_the_plan_and_not_for_a_measurement() -> None:
    stub = Stub([(at(-2), 60.0), (at(0), 0.0)], "0", naive(0))
    assert stub.get_battery_level_or_none() == 60.0
    assert stub.get_battery_level() == 60.0
    assert stub.get_battery_level_or_none(stale_ok=False) is None


def test_a_held_level_is_logged_once_per_job(caplog: pytest.LogCaptureFixture) -> None:
    stub = Stub([(at(-2), 60.0), (at(0), 0.0)], "0", naive(0))
    with caplog.at_level("WARNING"):
        assert stub.get_battery_level() == 60.0
        assert stub.get_battery_level_or_none() == 60.0
    assert len(caplog.records) == 1 and "cannot have reached" in caplog.records[0].getMessage()
    stub._job_cache = {}  # the next job logs again
    with caplog.at_level("WARNING"):
        stub.get_battery_level()
    assert len(caplog.records) == 2


def test_unavailable_after_a_false_zero_keeps_the_last_credible_level() -> None:
    stub = Stub([(at(-30), 60.0), (at(-2), 0.0), (at(-1), None)], "unavailable", naive(0))
    assert stub.get_battery_level_or_none() == 60.0
    assert stub.get_battery_level_or_none(stale_ok=False) is None
    assert stub.get_battery_level() == 60.0


def test_a_zero_that_ran_the_hold_before_the_sensor_was_lost_is_believed() -> None:
    stub = Stub([(at(-30), 60.0), (at(-20), 0.0), (at(-1), None)], "unavailable", naive(0))
    assert stub.get_battery_level_or_none() == 0.0
    assert stub.get_battery_level() == 0.0  # not the 100 % fail-safe


def test_out_of_range_reading_is_no_level_and_the_last_credible_level_is_used() -> None:
    stub = Stub([(at(-30), 60.0), (at(-1), 150.0)], "150", naive(0))
    assert stub.get_battery_level_or_none() == 60.0
    assert stub.get_battery_level_or_none(stale_ok=False) is None


def test_out_of_range_for_longer_than_the_lost_limit_is_the_fail_safe() -> None:
    stub = Stub([(at(-180), 60.0), (at(-170), 150.0)], "150", naive(0))
    assert stub.get_battery_level_or_none() is None
    assert stub.get_battery_level() == 100.0


def test_a_restart_without_an_earlier_level_believes_the_reading() -> None:
    assert Stub([(at(-1), 0.0)], "0", naive(0)).get_battery_level_or_none() == 0.0


def test_without_a_battery_size_the_zero_rule_still_holds_and_the_rate_is_not_judged() -> None:
    # rule b does not depend on the size: an exact 0 from 60 % is held; the rate (which needs the size) judges nothing
    assert Stub([(at(-2), 60.0), (at(0), 0.0)], "0", naive(0), solar=False).get_battery_level_or_none(stale_ok=False) is None
    assert Stub([(at(-1), 60.0), (at(0), 20.0)], "20", naive(0), solar=False).get_battery_level_or_none(stale_ok=False) == 20.0


# --- the published action (through the plan) -----------------------------------------------------------------------------


def test_the_published_action_does_not_follow_a_false_zero() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    guarded = started_engine(now, 60)
    control_60 = started_engine(now, 60)
    control_0 = started_engine(now, 0)
    snap = snapshot(now, 0)  # the sensor says 0 now ...
    snap.buffers = {BATTERY_ENTITY: [((now - datetime.timedelta(minutes=2)).replace(tzinfo=TZ).timestamp(), 60.0),
                                     (now.replace(tzinfo=TZ).timestamp(), 0.0)]}  # ... after 60 two minutes ago
    result = guarded.run_job(snap, guarded.charge_if_needed, True)
    at_60 = control_60.run_job(snapshot(now, 60), control_60.charge_if_needed, True)
    at_0 = control_0.run_job(snapshot(now, 0), control_0.charge_if_needed, True)
    assert result.error is None and at_60.error is None and at_0.error is None, (result.error, at_60.error, at_0.error)
    assert _plan(at_0) != _plan(at_60)  # the test proves something: a 0 % reading would publish another plan
    assert _plan(result) == _plan(at_60)  # the plan starts from the held 60 %
    assert _measured(result) is None  # a held reading is no measurement
    assert result.conditions["battery_level_lost"][0] is False  # a held level is a level: no push


def test_the_published_action_follows_a_zero_that_persists() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    guarded = started_engine(now, 60)
    control_60 = started_engine(now, 60)
    control_0 = started_engine(now, 0)
    snap = snapshot(now, 0)
    snap.buffers = {BATTERY_ENTITY: [(_ts(now - datetime.timedelta(minutes=30)), 60.0), (_ts(now - datetime.timedelta(minutes=15)), 0.0)]}
    result = guarded.run_job(snap, guarded.charge_if_needed, True)
    at_60 = control_60.run_job(snapshot(now, 60), control_60.charge_if_needed, True)
    at_0 = control_0.run_job(snapshot(now, 0), control_0.charge_if_needed, True)
    assert result.error is None and at_60.error is None and at_0.error is None, (result.error, at_60.error, at_0.error)
    assert _plan(at_0) != _plan(at_60)
    assert _measured(result) == 0.0  # 15 minutes shown: believed
    assert _plan(result) == _plan(at_0)


def test_the_published_action_keeps_the_last_credible_level_when_the_sensor_is_lost_after_a_false_zero() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    guarded = started_engine(now, 60)
    control_60 = started_engine(now, 60)
    control_0 = started_engine(now, 0)
    snap = snapshot(now, 0)
    snap.entity_states[BATTERY_ENTITY] = "unavailable"
    snap.buffers = {BATTERY_ENTITY: [(_ts(now - datetime.timedelta(minutes=30)), 60.0),
                                     (_ts(now - datetime.timedelta(minutes=2)), 0.0),
                                     (_ts(now - datetime.timedelta(minutes=1)), None)]}
    result = guarded.run_job(snap, guarded.charge_if_needed, True)
    at_60 = control_60.run_job(snapshot(now, 60), control_60.charge_if_needed, True)
    at_0 = control_0.run_job(snapshot(now, 0), control_0.charge_if_needed, True)
    assert result.error is None and at_60.error is None and at_0.error is None, (result.error, at_60.error, at_0.error)
    assert _plan(at_0) != _plan(at_60)
    assert _measured(result) is None  # a lost sensor is no measurement, as before ...
    assert _plan(result) == _plan(at_60)  # ... the plan starts from the held 60 %


def test_the_automation_test_takes_no_held_level() -> None:
    """The automation test reads the measurement: during a hold there is none."""
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    engine = started_engine(now, 60)
    snap = snapshot(now, 0)
    snap.buffers = {BATTERY_ENTITY: [(_ts(now - datetime.timedelta(minutes=2)), 60.0), (_ts(now), 0.0)]}
    result = engine.run_job(snap, engine._automation_level)
    assert result.error is None, result.error
    assert result.value is None

# --- the sensor's own rhythm: full power, sampled ----------------------------------------------------------------------------


def _full_power_rows(size: float, power: float, step: int, start: float = 10.0, stop: float = 50.0) -> list:
    """A battery charged at full power to 100 %, idle for an hour (the sensor reports changes only), then discharged at full
    power down to `stop`, one row per `step` minutes. Every row is a change the power allows."""
    rate = power / size * 100.0 * step / 60.0
    rows, level, minute = [], start, 0
    while level < 100.0:
        level = min(100.0, level + rate)
        rows.append((at(minute), level))
        minute += step
    minute += 60
    while level > stop:
        level = max(stop, level - rate)
        rows.append((at(minute), level))
        minute += step
    return rows


@pytest.mark.parametrize("step", [1, 5, 15], ids=["1min", "5min", "15min"])
@pytest.mark.parametrize("power", [5.0, 10.0, 20.0], ids=["0.5C", "1C", "2C"])
def test_full_power_charge_and_discharge_sampled_every_1_5_or_15_minutes_is_never_held(power: float, step: int) -> None:
    rows = _full_power_rows(10.0, power, step)
    judged = levels(rows, LevelLimits(10.0, power))
    assert len(rows) >= 3  # 2C at 15-minute samples: three rows for the whole charge and discharge
    assert judged == pytest.approx([value for _ts_, value in rows])  # every reading believed as it is


@pytest.mark.parametrize("power", [5.0, 10.0, 20.0], ids=["0.5C", "1C", "2C"])
def test_a_fast_sensor_at_full_power_is_not_held_by_the_lag_or_the_slack(power: float) -> None:
    # one row a minute for the whole run: 1 % every 6 minutes at 0.5C is well within the allowance
    rows = [(at(minute), 60.0 + minute * 0.5) for minute in range(0, 60)]
    assert levels(rows, LevelLimits(10.0, power)) == pytest.approx([value for _ts_, value in rows])


# --- what the rate is counted from, and the memo of the scan ----------------------------------------------------------------


def test_after_a_gap_the_rate_counts_from_the_loss_not_from_the_old_row() -> None:
    # 60 % two hours ago, then unavailable from 1 minute ago, then 20 % at once: 40 points in 1 minute is not possible
    rows = [(at(-120), 60.0), (at(-1), None), (at(0), 20.0)]
    assert levels(rows) == [60.0, 60.0, 60.0]


def test_a_lost_sensor_whose_last_level_is_older_than_the_row_gap_is_still_the_level() -> None:
    # the level's row is 3 hours old, but the sensor stopped giving numbers 1 minute ago: that gap is recent, the level counts
    stub = Stub([(at(-180), 60.0), (at(-1), None)], "unavailable", naive(0))
    assert stub.get_battery_level_or_none() == 60.0


def test_the_scan_memo_follows_a_replaced_buffer_with_the_same_length_and_last_row() -> None:
    old_rows = [(at(-2), 60.0), (at(0), 55.0)]
    new_rows = [(at(-2), 30.0), (at(0), 55.0)]  # same length, same last row, different history
    wc = WindowCalculator({ENTITY: old_rows}, {}, {}, TZ)
    assert wc.level_scan(ENTITY, LIMITS)[0] == [60.0, 55.0]
    wc.buffers[ENTITY] = new_rows  # merge_rows replaces the list: the memo must not answer with the old one
    assert wc.level_scan(ENTITY, LIMITS)[0] == [30.0, 30.0]


# --- a held reading after a long outage is no level ----------------------------------------------------------------------


def test_a_held_reading_after_the_level_was_lost_over_2_hours_ago_is_no_level() -> None:
    stub = Stub([(at(-360), 60.0), (at(-300), None)], "0", naive(0))  # lost 5 hours ago, now an exact 0
    assert stub.get_battery_level_or_none() is None  # not the old 60 %: a sale may not rest on it
    assert stub.get_battery_level_or_none(stale_ok=False) is None


def test_a_held_reading_after_the_level_was_lost_within_2_hours_keeps_the_level() -> None:
    stub = Stub([(at(-120), 60.0), (at(-60), None)], "0", naive(0))  # lost 1 hour ago
    assert stub.get_battery_level_or_none() == 60.0


def test_60_then_unavailable_5_hours_then_exact_0_gives_the_same_plan_as_no_level_at_all() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    guarded = started_engine(now, 60)
    no_level = started_engine(now, 60)
    zero = started_engine(now, 0)
    snap = snapshot(now, 0)  # the sensor says 0 now ...
    snap.buffers = {BATTERY_ENTITY: [(_ts(now - datetime.timedelta(hours=5)), 60.0),
                                     (_ts(now - datetime.timedelta(hours=5) + datetime.timedelta(minutes=1)), None),
                                     (_ts(now), 0.0)]}
    result = guarded.run_job(snap, guarded.charge_if_needed, True)
    lost = snapshot(now, 60)
    lost.entity_states[BATTERY_ENTITY] = "unavailable"
    lost.buffers = {BATTERY_ENTITY: [(_ts(now - datetime.timedelta(hours=5)), 60.0),
                                     (_ts(now - datetime.timedelta(hours=5) + datetime.timedelta(minutes=1)), None)]}
    expected = no_level.run_job(lost, no_level.charge_if_needed, True)
    at_zero = zero.run_job(snapshot(now, 0), zero.charge_if_needed, True)
    assert result.error is None and expected.error is None and at_zero.error is None, (result.error, expected.error, at_zero.error)
    assert _plan(at_zero) != _plan(expected)  # the test proves something: a true 0 % would publish another plan
    assert _measured(result) is None
    assert _plan(result) == _plan(expected)  # no number: the same plan as a lost sensor, no force discharge
    assert result.states["powerwall_action"] != "force_discharge"
