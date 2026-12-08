"""The rows of an hour's consumption history that the consumption forecast is made from.

The history keeps one row per day for every clock hour ([[datetime, W], ...], newest first). Use differs from day to day (a
weekend, a weekly day off, a washing day), so the forecast of an hour reads only the rows of the same weekday once there are
WEEKDAY_MIN_DAYS of them; until then it reads the rows of every day. The forecast types (EMA, trend, average) are the same
either way. A row's weekday is that of its own time (the hour it measured, local time).

This module and its test are the same files in BattMind and Cable Juice Planner: change both together.
"""
from __future__ import annotations

import datetime
import math
from typing import Any

WEEKDAY_MIN_DAYS = 4  # rows of the same weekday before the forecast of an hour reads only them


def _value(row: Any) -> float | None:
    """The W of a history row ([datetime, W]); None when it has no time or no finite number."""
    if not isinstance(row, (list, tuple)) or len(row) < 2 or not isinstance(row[0], datetime.datetime):
        return None
    value = row[1]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def weekday_rows(rows: Any, day: datetime.date) -> Any:
    """The rows of the forecast of an hour on day: those of day's weekday when at least WEEKDAY_MIN_DAYS of them have a
    number, else rows unchanged (every day; also a list without times, or no list at all). The order is kept."""
    if not isinstance(rows, list):
        return rows
    weekday = day.weekday()
    same = [row for row in rows if _value(row) is not None and row[0].weekday() == weekday]
    return same if len(same) >= WEEKDAY_MIN_DAYS else rows
