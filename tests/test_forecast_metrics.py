"""The measures of the consumption forecast (utils/forecast_metrics.py): errors, the naive baselines, skill and the backtest.

The module and this test are the same files in BattMind and Cable Juice Planner: change both together. The module is
loaded from its file, so this file needs no integration name.
"""
from __future__ import annotations

import datetime
import importlib.util
import math
from pathlib import Path

import pytest


def _load_module():
    [path] = sorted((Path(__file__).resolve().parents[1] / "custom_components").rglob("forecast_metrics.py"))
    spec = importlib.util.spec_from_file_location("forecast_metrics_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fm = _load_module()
DAY0 = datetime.date(2026, 10, 1)
HOUR = 18
DAYS = 40  # 33 targets: day 7 .. day 39 (7 earlier rows, a yesterday and a last week row)
TARGETS = 33


def _keep_all(rows, moment):
    return rows


def _last(values):
    """The forecast of the newest earlier row (values are oldest first)."""
    return values[-1]


def _linear(day: int) -> float:
    return 1000.0 + 10.0 * day


def _series(days: int = DAYS, value=_linear, hour: int = HOUR, skip=()) -> dict:
    """One hour of history, newest first: a row per day (day 0 the oldest), stamped 59 minutes past the hour."""
    rows = []
    for day in range(days):
        if day in skip:
            continue
        moment = datetime.datetime.combine(DAY0 + datetime.timedelta(days=day), datetime.time(hour, 59))
        rows.append([moment, value(day)])
    return {hour: list(reversed(rows))}


def _day(index: int) -> datetime.date:
    return DAY0 + datetime.timedelta(days=index)


def test_a_linear_history_has_known_errors_and_skill() -> None:
    result = fm.backtest(_series(), {"last": _last}, _keep_all)
    assert result["n"] == TARGETS and result["days"] == TARGETS
    last = result["kinds"]["last"]
    # the forecast is yesterday's value: -10 W, -0.01 kWh per hour; the yesterday baseline is the same, the last week one -70 W
    assert last["mae"] == pytest.approx(0.01) and last["rmse"] == pytest.approx(0.01) and last["bias"] == pytest.approx(-0.01)
    assert result["baselines"]["yesterday"]["mae"] == pytest.approx(0.01)
    assert result["baselines"]["last_week"]["mae"] == pytest.approx(0.07)
    assert last["skill_yesterday"] == 0.0
    assert last["skill_last_week"] == pytest.approx(0.857)


def test_the_result_keeps_the_minimum_history_it_was_made_with() -> None:
    assert fm.backtest(_series(), {"last": _last}, _keep_all, min_history=8)["n"] == TARGETS - 1


@pytest.mark.parametrize("errors, mae, rmse, bias", [([3.0, -4.0], 3.5, math.sqrt(12.5), -0.5), ([2.0], 2.0, 2.0, 2.0)])
def test_error_measures_of_known_numbers(errors, mae, rmse, bias) -> None:
    assert fm.mae(errors) == pytest.approx(mae)
    assert fm.rmse(errors) == pytest.approx(rmse)
    assert fm.bias(errors) == pytest.approx(bias)


def test_error_measures_are_none_without_errors() -> None:
    assert fm.mae([]) is None and fm.rmse([]) is None and fm.bias([]) is None


@pytest.mark.parametrize("errors", [[1.0], [0.5, -2.0, 3.0], [-0.1] * 7, [0.0, 0.0]])
def test_rmse_is_never_below_mae(errors) -> None:
    assert fm.rmse(errors) >= fm.mae(errors) - 1e-12


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True, "12"])
def test_a_missing_or_non_finite_number_is_left_out_of_the_differences(bad) -> None:
    assert fm.differences([(bad, 1.0), (2.0, bad), (3.0, 1.0)]) == [2.0]


def test_skill_is_one_minus_the_ratio_of_the_maes() -> None:
    assert fm.skill(0.5, 1.0, 30) == 0.5
    assert fm.skill(2.0, 1.0, 30) == -1.0  # worse than the naive forecast: below 0
    zero = fm.skill(1.0, 1.0, 30)
    assert zero == 0.0 and math.copysign(1.0, zero) > 0  # never a negative zero


def test_skill_is_none_without_a_naive_error_or_enough_pairs() -> None:
    assert fm.skill(0.5, 0.0, 100) is None
    assert fm.skill(0.5, None, 100) is None
    assert fm.skill(None, 1.0, 100) is None
    assert fm.skill(0.5, 1.0, fm.MIN_PAIRS - 1) is None
    assert fm.skill(0.5, 1.0, fm.MIN_PAIRS) == 0.5


def test_valid_rows_keep_one_row_per_date_newest_first() -> None:
    first = datetime.datetime(2026, 10, 2, 18, 59)
    second = datetime.datetime(2026, 10, 1, 18, 59)
    assert fm.valid_rows([[second, 1.0], [first, 2.0], [first, 3.0]]) == [[first, 2.0], [second, 1.0]]
    assert fm.valid_rows("x") == [] and fm.valid_rows(None) == []


def test_rows_without_a_datetime_or_a_number_are_left_out() -> None:
    base = fm.backtest(_series(), {"last": _last}, _keep_all)
    rows = _series()
    later = datetime.datetime.combine(_day(DAYS + 3), datetime.time(HOUR, 59))
    rows[HOUR] += [
        ["not a time", 500.0], [later, None], [later, True], [later, float("nan")], "x", [later],
    ]
    assert fm.backtest(rows, {"last": _last}, _keep_all) == base


def test_a_repeated_autumn_hour_counts_once() -> None:
    base = fm.backtest(_series(), {"last": _last}, _keep_all)
    rows = _series()
    repeated = datetime.datetime.combine(_day(24), datetime.time(HOUR, 59))  # the second pass of the hour
    rows[HOUR].append([repeated, 9999.0])
    assert fm.backtest(rows, {"last": _last}, _keep_all) == base


def test_a_spring_hour_that_does_not_exist_is_not_required() -> None:
    """The spring change has no 02:xx: a day without an hour 2 row skips the targets that need it, nothing else."""
    rows = {**_series(), **_series(hour=2, skip=(24,))}
    result = fm.backtest(rows, {"last": _last}, _keep_all)
    assert result["n"] == TARGETS + (TARGETS - 3)  # hour 2: day 24 itself and the two days that use it as a baseline are gone


def test_a_missing_baseline_row_skips_its_target_for_both_baselines() -> None:
    without_day_20 = fm.backtest(_series(skip=(20,)), {"last": _last}, _keep_all)
    assert without_day_20["n"] == TARGETS - 3  # day 20 itself, day 21 (yesterday) and day 27 (last week)
    assert without_day_20["n"] >= fm.MIN_PAIRS
    with_none = fm.backtest(_series(value=lambda day: None if day == 20 else _linear(day)), {"last": _last}, _keep_all)
    assert with_none == without_day_20


def test_a_target_is_skipped_for_every_type_when_one_type_has_no_forecast() -> None:
    def long_history_only(values):
        return None if len(values) < 10 else 0.0

    result = fm.backtest(_series(), {"last": _last, "zero": long_history_only}, _keep_all)
    assert result["n"] == TARGETS - 3  # days 7, 8 and 9 have fewer than 10 earlier rows
    assert set(result["kinds"]) == {"last", "zero"}


def test_an_hour_without_enough_earlier_rows_is_skipped() -> None:
    result = fm.backtest(_series(days=7), {"last": _last}, _keep_all)
    assert result["n"] == 0 and result["kinds"]["last"]["mae"] is None


def _inputs(value) -> dict:
    seen = {}

    def record(rows, moment):
        assert all(row[0].date() < moment.date() for row in rows)  # strictly earlier dates only
        seen[moment.date()] = [row[1] for row in rows]
        return rows

    fm.backtest(_series(value=value), {"last": _last}, record)
    return seen


def test_a_row_is_never_part_of_its_own_forecast() -> None:
    base = _inputs(_linear)
    changed = _inputs(lambda day: 5000.0 if day == 20 else _linear(day))
    assert base[_day(20)] == changed[_day(20)]  # the day's own value is not in its forecast
    assert base[_day(21)] != changed[_day(21)]  # the next day's forecast is made from it


def test_the_order_of_the_rows_does_not_matter() -> None:
    rows = _series()
    shuffled = {HOUR: rows[HOUR][::2] + rows[HOUR][1::2]}
    assert fm.backtest(shuffled, {"last": _last}, _keep_all) == fm.backtest(rows, {"last": _last}, _keep_all)


def test_empty_history_gives_no_figures_and_no_error() -> None:
    for rows in ({}, {HOUR: []}, {HOUR: "x"}):
        result = fm.backtest(rows, {"last": _last}, _keep_all)
        assert result["n"] == 0 and result["days"] == 0
        assert result["kinds"]["last"]["mae"] is None and result["kinds"]["last"]["skill_yesterday"] is None
        assert result["baselines"]["yesterday"]["mae"] is None


def test_a_full_history_of_24_hours_and_56_days_is_measured() -> None:
    rows = {hour: _series(56, hour=hour)[hour] for hour in range(24)}
    result = fm.backtest(rows, {"average": lambda values: sum(values) / len(values), "last": _last}, _keep_all)
    assert result["n"] == 24 * (56 - 7) == 1176
    assert result["kinds"]["average"]["mae"] is not None and result["kinds"]["last"]["skill_last_week"] is not None


def test_a_selection_without_rows_skips_the_target() -> None:
    assert fm.backtest(_series(), {"last": _last}, lambda rows, moment: [])["n"] == 0


def test_a_selection_that_is_not_a_list_skips_the_target() -> None:
    assert fm.backtest(_series(), {"last": _last}, lambda rows, moment: None)["n"] == 0


def _spiky(day: int) -> float:
    return _linear(day) + (3000.0 if day in (20, 33) else 0.0)


def test_skill_is_measured_on_the_mean_absolute_error_not_on_the_rmse() -> None:
    def mean_of_two(values):
        return (values[-1] + values[-2]) / 2

    result = fm.backtest(_series(value=_spiky), {"mean2": mean_of_two}, _keep_all)
    kind, base = result["kinds"]["mean2"], result["baselines"]["yesterday"]
    assert abs(kind["mae"] - kind["rmse"]) > 0.01  # the fixture makes the two measures differ
    assert kind["skill_yesterday"] == pytest.approx(1 - kind["mae"] / base["mae"], abs=0.002)
    assert abs(kind["skill_yesterday"] - (1 - kind["rmse"] / base["rmse"])) > 0.01


def _rows_on(days, hour: int = HOUR) -> dict:
    rows = [[datetime.datetime.combine(_day(day), datetime.time(hour, 59)), _linear(day)] for day in days]
    return {hour: list(reversed(rows))}


@pytest.mark.parametrize("earlier, counted", [(6, 0), (7, 1)])
def test_a_target_needs_seven_earlier_rows_and_six_are_skipped(earlier: int, counted: int) -> None:
    """Target day 20 has its yesterday (19) and last week (13) rows and `earlier` rows of earlier dates in all."""
    days = [*range(earlier - 2), 13, 19, 20]
    assert fm.backtest(_rows_on(days), {"last": _last}, _keep_all)["n"] == counted


def test_days_count_the_dates_and_n_the_targets_of_every_hour() -> None:
    result = fm.backtest({HOUR: _series()[HOUR], 2: _series(hour=2)[2]}, {"last": _last}, _keep_all)
    assert result["n"] == 2 * TARGETS and result["days"] == TARGETS
