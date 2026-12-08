"""The rows of an hour's consumption history that the forecast is made from (utils/consumption_history.py).

The module and this test are the same files in BattMind and Cable Juice Planner: change both together. The module is
loaded from its file, so this file needs no integration name.
"""
from __future__ import annotations

import datetime
import importlib.util
from pathlib import Path

import pytest


def _load_module():
    [path] = sorted((Path(__file__).resolve().parents[1] / "custom_components").rglob("consumption_history.py"))
    spec = importlib.util.spec_from_file_location("consumption_history_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


consumption_history = _load_module()
weekday_rows = consumption_history.weekday_rows
WEEKDAY_MIN_DAYS = consumption_history.WEEKDAY_MIN_DAYS

THURSDAY = datetime.date(2026, 10, 22)


def _rows(days: int, hour: int = 18) -> list:
    """days of rows of the hour, newest first: a Thursday 3000 W, every other day 600 W."""
    rows = []
    for day in range(days):
        date = THURSDAY - datetime.timedelta(days=day + 1)
        rows.append([datetime.datetime.combine(date, datetime.time(hour, 59)), 3000.0 if date.weekday() == 3 else 600.0])
    return rows


def test_four_weeks_are_needed_before_only_the_weekday_counts() -> None:
    assert WEEKDAY_MIN_DAYS == 4
    rows = _rows(27)  # 3 Thursdays
    assert weekday_rows(rows, THURSDAY) is rows
    rows = _rows(28)  # 4 Thursdays
    assert [row[1] for row in weekday_rows(rows, THURSDAY)] == [3000.0] * 4


def test_the_weekday_rows_keep_their_order_and_follow_the_day_asked_for() -> None:
    rows = _rows(56)
    thursdays = weekday_rows(rows, datetime.datetime.combine(THURSDAY, datetime.time(18)))
    assert [row[0] for row in thursdays] == [row[0] for row in rows if row[0].weekday() == 3]
    assert len(thursdays) == 8
    fridays = weekday_rows(rows, THURSDAY + datetime.timedelta(days=1))
    assert {row[0].weekday() for row in fridays} == {4} and {row[1] for row in fridays} == {600.0}
    assert len(fridays) == 8


@pytest.mark.parametrize("bad", [None, "x", float("nan"), float("inf"), True])
def test_a_row_without_a_number_is_not_a_measurement_of_the_weekday(bad) -> None:
    """Rows without a finite number do not count towards the 4: with one of the 4 Thursdays broken every day is read."""
    rows = _rows(28)
    first_thursday = next(index for index, row in enumerate(rows) if row[0].weekday() == 3)
    rows[first_thursday] = [rows[first_thursday][0], bad]
    assert weekday_rows(rows, THURSDAY) is rows
    # with a fifth Thursday the four good ones are read, the broken one is left out
    rows += [[datetime.datetime.combine(THURSDAY - datetime.timedelta(days=35), datetime.time(18, 59)), 3000.0]]
    assert [row[1] for row in weekday_rows(rows, THURSDAY)] == [3000.0] * 4


@pytest.mark.parametrize("rows", [None, [0.0], [600.0, 700.0], "x", [[None, 600.0]] * 8, [["2026-10-15 18:59", 600.0]] * 8])
def test_a_history_without_times_is_read_as_it_is(rows) -> None:
    """No list, the [0.0] of an hour without history, or rows without a datetime: every value counts, as before."""
    assert weekday_rows(rows, THURSDAY) is rows


def test_the_weekday_of_a_row_is_that_of_its_own_local_time() -> None:
    """The rows of 23:00 are stamped 23:59 of their own day: a Thursday 23:00 hour reads the Thursdays, not the Fridays."""
    rows = _rows(56, hour=23)
    assert {row[0].weekday() for row in weekday_rows(rows, datetime.datetime.combine(THURSDAY, datetime.time(23)))} == {3}
