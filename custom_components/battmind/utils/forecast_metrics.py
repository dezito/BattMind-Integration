"""Measures of the consumption forecast: errors, naive baselines, skill and the backtest (utils/forecast_metrics.py).

The backtest replays the consumption forecast on the stored history, the pure forecast: for each row of an hour's
history (one per date and clock hour) the forecast is made only from the rows of the same hour on strictly earlier
dates, with the row selection (``select_rows``, the weekday rule) and the forecast functions (``forecasters``) given by
the caller. A correction that a live forecast may apply is not reproduced, so the backtest measures the forecast
without it. A row is never part of its own forecast or of its own baseline.

Two naive baselines are measured on the same targets: the same hour yesterday and the same hour of the same weekday
last week. A target counts only when both baseline rows have a number. Skill = 1 - MAE(forecast) / MAE(baseline): 0 is
as good as the baseline, 1 is perfect, below 0 is worse. The figures are kWh per hour (a W held for an hour is 1/1000
kWh).

Pure and standard library only; nothing is imported from the integration. This module and its test
(tests/test_forecast_metrics.py) are the same files in BattMind and Cable Juice Planner: change both together.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

MIN_HISTORY = 7  # rows of earlier dates an hour needs before it is forecast
MIN_PAIRS = 30  # targets a skill needs; with fewer the skill is None
WATTS_PER_KWH = 1000.0
BASELINE_DAYS = {"yesterday": 1, "last_week": 7}


def _watts(value: Any) -> float | None:
    """The value as a float when it is a finite number (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _oldest_first(rows: Any) -> list[float]:
    """The W of rows that are valid (from valid_rows), oldest first; no list gives no values."""
    if not isinstance(rows, list):
        return []
    return [value for value in (_watts(row[1]) for row in reversed(rows)) if value is not None]


def differences(pairs: Sequence[tuple[Any, Any]]) -> list[float]:
    """forecast - actual of each (forecast, actual) pair; a pair with a missing or non-finite number is left out."""
    result = []
    for forecast, actual in pairs:
        value, measured = _watts(forecast), _watts(actual)
        if value is not None and measured is not None:
            result.append(value - measured)
    return result


def mae(errors: Sequence[float]) -> float | None:
    """Mean absolute error; None without errors."""
    return sum(abs(error) for error in errors) / len(errors) if errors else None


def rmse(errors: Sequence[float]) -> float | None:
    """Root mean square error; None without errors."""
    return math.sqrt(sum(error * error for error in errors) / len(errors)) if errors else None


def bias(errors: Sequence[float]) -> float | None:
    """Mean error (> 0: the forecast was too high); None without errors."""
    return sum(errors) / len(errors) if errors else None


def skill(mae_model: float | None, mae_naive: float | None, n: int) -> float | None:
    """1 - mae_model / mae_naive. None when the naive error is missing or 0 (no ratio), or with fewer than MIN_PAIRS targets."""
    if mae_model is None or mae_naive is None or mae_naive <= 0 or n < MIN_PAIRS:
        return None
    return round(1 - mae_model / mae_naive, 3) + 0.0


def valid_rows(rows: Any) -> list[list]:
    """The rows of an hour's history with a datetime and a finite number, one per date (the first kept when a date comes
    twice: the repeated hour of the autumn change is one row), newest date first."""
    if not isinstance(rows, list):
        return []
    by_date: dict[datetime.date, list] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 2 or not isinstance(row[0], datetime.datetime):
            continue
        value = _watts(row[1])
        if value is not None:
            by_date.setdefault(row[0].date(), [row[0], value])
    return [by_date[day] for day in sorted(by_date, reverse=True)]


def _measures(errors: list[float]) -> dict[str, float | None]:
    return {"mae": mae(errors), "rmse": rmse(errors), "bias": bias(errors)}


def _rounded(measures: dict[str, float | None]) -> dict[str, float | None]:
    return {key: None if value is None else round(value, 3) + 0.0 for key, value in measures.items()}


def backtest(
    rows_by_hour: Mapping[int, Any],
    forecasters: Mapping[str, Callable[[list[float]], float | None]],
    select_rows: Callable[[list, datetime.datetime], Any],
    min_history: int = MIN_HISTORY,
) -> dict:
    """The pure-forecast backtest of the history of every hour of the day (rows_by_hour: hour -> [[datetime, W], ...]).

    forecasters: kind -> function of the forecast's history in W (oldest first) that returns the forecast in W, or None;
    a target counts for every kind or for none. select_rows(rows, moment): the rows the forecast is made from (newest
    first in, newest first out; the weekday rule of utils/consumption_history.py). min_history counts the earlier rows
    before that selection. Returns n and days (targets and their dates), per kind mae, rmse, bias and the skills against
    both baselines, the baselines' own mae, rmse and bias; all in kWh per hour, None where there is nothing to measure.
    """
    targets: list[tuple[datetime.date, dict[str, float], float, float, float]] = []
    for hour in sorted(rows_by_hour):
        rows = valid_rows(rows_by_hour[hour])
        by_date = {moment.date(): value for moment, value in rows}
        for index, (moment, actual) in enumerate(rows):
            day = moment.date()
            older = rows[index + 1:]  # rows are one per date, newest date first: exactly the rows of the earlier dates
            if len(older) < min_history:
                continue
            yesterday = by_date.get(day - datetime.timedelta(days=BASELINE_DAYS["yesterday"]))
            last_week = by_date.get(day - datetime.timedelta(days=BASELINE_DAYS["last_week"]))
            if yesterday is None or last_week is None:
                continue
            values = _oldest_first(select_rows(older, moment))
            if not values:
                continue
            predicted: dict[str, float] = {}
            for kind, forecast in forecasters.items():
                value = _watts(forecast(values))
                if value is None:
                    break
                predicted[kind] = value
            else:
                targets.append((day, predicted, actual, yesterday, last_week))

    n = len(targets)
    naive = {
        name: [error / WATTS_PER_KWH for error in differences([(target[3 if name == "yesterday" else 4], target[2]) for target in targets])]
        for name in BASELINE_DAYS
    }
    baselines = {name: _rounded(_measures(errors)) for name, errors in naive.items()}
    kinds = {}
    for kind in forecasters:
        errors = [error / WATTS_PER_KWH for error in differences([(target[1][kind], target[2]) for target in targets])]
        model = _measures(errors)
        kinds[kind] = _rounded({
            **model,
            "skill_yesterday": skill(model["mae"], mae(naive["yesterday"]), n),
            "skill_last_week": skill(model["mae"], mae(naive["last_week"]), n),
        })
    return {
        "n": n,
        "days": len({target[0] for target in targets}),
        "min_history": min_history,
        "kinds": kinds,
        "baselines": baselines,
    }
