"""The 48 hour consumption correction: the sum of what the house used over the sum of its forecasts, kept within limits."""
from __future__ import annotations

import datetime
import math

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.planner.planner import (
    CONSUMPTION_CORRECTION_MAX,
    CONSUMPTION_CORRECTION_MIN,
    consumption_correction_factor,
)

from .engine_helpers import DAY, OPTIONS, TEXTS, _measured_consumption, _weekday_history, snapshot


def test_the_limits_are_the_users_choice() -> None:
    assert (CONSUMPTION_CORRECTION_MIN, CONSUMPTION_CORRECTION_MAX) == (0.5, 3.0)


def test_without_an_hour_to_compare_nothing_is_corrected() -> None:
    assert consumption_correction_factor([]) == 1.0


def test_a_house_that_used_what_was_forecast_is_not_corrected() -> None:
    assert consumption_correction_factor([(0.6, 0.6)] * 48) == pytest.approx(1.0)


def test_a_house_that_used_10_percent_more_raises_the_forecast_10_percent() -> None:
    assert consumption_correction_factor([(0.66, 0.6)] * 48) == pytest.approx(1.1)


def test_an_hour_with_a_small_forecast_counts_by_its_energy_not_as_a_ratio_of_its_own() -> None:
    """47 normal hours and one night hour that was forecast 0.02 kWh and used 0.4 kWh: the mean of the ratios was 1.40 (+40 % on
    the whole plan), the energy over the energy is 1.02."""
    pairs = [(0.5, 0.5)] * 47 + [(0.4, 0.02)]
    assert sum(measured / forecast for measured, forecast in pairs) / len(pairs) == pytest.approx(67 / 48)  # 1.396
    assert consumption_correction_factor(pairs) == pytest.approx(23.9 / 23.52)
    assert consumption_correction_factor(pairs) < 1.05


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [(0.1, 0.5), (0.25, 0.5), (0.5, 0.5), (0.75, 0.75), (1.5, 1.5), (2.9, 2.9), (3.0, 3.0), (5.0, 3.0), (40.0, 3.0)],
)
def test_the_factor_stays_within_the_limits(ratio: float, expected: float) -> None:
    assert consumption_correction_factor([(0.6 * ratio, 0.6)] * 48) == pytest.approx(expected)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_an_hour_that_is_not_a_number_is_left_out_and_the_others_still_count(bad: float) -> None:
    assert consumption_correction_factor([(bad, 0.6), (0.9, 0.6), (0.9, 0.6)]) == pytest.approx(1.5)
    assert consumption_correction_factor([(0.9, bad), (0.9, 0.6), (0.9, 0.6)]) == pytest.approx(1.5)


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_only_hours_that_are_not_numbers_are_no_correction(bad: float) -> None:
    assert consumption_correction_factor([(bad, 0.6), (0.6, bad)]) == 1.0


def test_hours_without_any_forecast_are_no_correction() -> None:
    assert consumption_correction_factor([(0.6, 0.0)]) == 1.0


@pytest.mark.parametrize(
    ("watt", "factor"),
    [(600.0, 1.0), (900.0, 1.5), (1800.0, 3.0), (3000.0, 3.0), (300.0, 0.5), (100.0, 0.5)],
)
def test_the_plan_is_made_with_the_limited_factor(watt: float, factor: float) -> None:
    """Every past hour is forecast 600 W (its own weekday): the plan multiplies the forecast of a Friday 18:00 (0.6 kWh) by the factor."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))  # a Thursday
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    snap = snapshot(now, 50)
    snap.buffers = _measured_consumption(now, watt)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    prediction = engine.plan[0]["hour_cost_prediction"]
    assert prediction["correction_factor"] == pytest.approx(factor)
    assert result.attributes["powerwall_action"]["hour_cost_prediction_correction_factor"] == pytest.approx(factor)  # the dashboard's
    assert engine.plan[1]["hour_cost_prediction"]["ema"][18]["kwh"] == pytest.approx(0.6 * factor)


def test_the_plan_compares_the_energy_not_the_ratios_of_hours_with_different_forecasts() -> None:
    """On a Friday morning the last 48 hours hold Thursday's 12:00 (forecast 2000 W) and 18:00 (3000 W), the other 46 hours 600 W, and the
    house used 600 W in all of them: 28800 / 32600 = 0.8834 (the mean of the 48 ratios was 0.9688)."""
    now = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(3, 30))  # a Friday
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    snap = snapshot(now, 50)
    snap.buffers = _measured_consumption(now, 600.0)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.plan[0]["hour_cost_prediction"]["correction_factor"] == pytest.approx(28800 / 32600)
    assert (46 + 600 / 2000 + 600 / 3000) / 48 == pytest.approx(0.9688, abs=0.0001)


def test_the_forecast_from_every_day_on_the_dashboard_has_the_same_limits() -> None:
    """The line shown beside the plan's forecast is corrected the same way: a house that used 5 times the forecast gives 3.0."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    snap = snapshot(now, 50)
    snap.buffers = _measured_consumption(now, 3000.0)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    published = result.attributes["powerwall_action"]["hour_cost_prediction_all_days"]
    by_hour = {(stamp.date(), stamp.hour): value for stamp, value in published.items()}
    assert by_hour[(DAY, 3)] == round(0.6 * CONSUMPTION_CORRECTION_MAX, 2) == 1.8
