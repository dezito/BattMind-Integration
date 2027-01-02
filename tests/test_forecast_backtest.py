"""The pure-forecast backtest in the analysis (engine/analysis/analysis.py): computed at most once a day when an hour ends,
stored with its date, published as forecast.backtest with label "pure", shown in the dashboard table beside the live
columns, and never a change to the plan's forecast type."""
from __future__ import annotations

import datetime
import math
import re

import pytest
import yaml

from homeassistant.core import HomeAssistant

from custom_components.battmind.const import LANGUAGES
from custom_components.battmind.engine.analysis.analysis import FORECASTERS
from custom_components.battmind.utils.consumption_history import weekday_rows
from custom_components.battmind.utils.forecast_metrics import MIN_PAIRS, backtest as reference_backtest
from custom_components.battmind.utils.formatting import load_texts
from custom_components.battmind.utils.helpers import average, calculate_ema, calculate_trend

from .dashboard_helpers import _weekday_forecast, rendered, walk
from .engine_helpers import DAY, snapshot, started_engine

NOW = datetime.datetime.combine(DAY, datetime.time(10, 5))
HOURS = range(24)


def _history(engine, days: int = 40) -> None:
    """Every hour of the day: one row per earlier day, newest first, the consumption rising by 10 W a day."""
    engine.power_values_db = {
        hour: {
            "power_consumption_without_all_exclusion": [
                [datetime.datetime.combine(DAY - datetime.timedelta(days=back), datetime.time(hour, 59)), 1000.0 + 10.0 * (days - back)]
                for back in range(1, days + 1)
            ]
        }
        for hour in HOURS
    }


def _weekday_history(engine, days: int = 56) -> None:
    """Every hour of the day: one row per earlier date, newest first. The weekday of DAY-4 is at 5000 W, every other day at 1000 W."""
    special = (DAY - datetime.timedelta(days=4)).weekday()
    dated = []
    for back in range(1, days + 1):
        date = DAY - datetime.timedelta(days=back)
        dated.append((date, 5000.0 if date.weekday() == special else 1000.0))
    engine.power_values_db = {
        hour: {"power_consumption_without_all_exclusion": [[datetime.datetime.combine(date, datetime.time(hour, 59)), watts] for date, watts in dated]}
        for hour in HOURS
    }


def _hour_end(engine, when: datetime.datetime):
    result = engine.run_job(snapshot(when, 50.0), engine.hour_end, when.replace(minute=0))
    assert result.error is None, result.error
    return result


def test_the_backtest_is_published_as_the_pure_forecast() -> None:
    engine = started_engine(NOW, 50.0)
    _history(engine)
    backtest = _hour_end(engine, NOW).attributes["analysis"]["forecast"]["backtest"]
    assert backtest["label"] == "pure" and backtest["date"] == DAY.isoformat()
    assert backtest["n"] > MIN_PAIRS and backtest["days"] > 0
    assert set(backtest["kinds"]) == {"ema", "trend", "average"}
    assert backtest["kinds"]["ema"]["skill_yesterday"] is not None and backtest["kinds"]["ema"]["rmse"] >= backtest["kinds"]["ema"]["mae"]
    assert backtest["baselines"]["last_week"]["mae"] > 0


def test_the_backtest_is_computed_once_a_day() -> None:
    engine = started_engine(NOW, 50.0)
    _history(engine)
    _hour_end(engine, NOW)
    engine.analysis_db["forecast_backtest"]["result"]["marker"] = True
    _hour_end(engine, NOW.replace(hour=11))
    assert engine.analysis_db["forecast_backtest"]["result"].get("marker") is True  # the same day: kept
    tomorrow = NOW + datetime.timedelta(days=1)
    _hour_end(engine, tomorrow)
    assert "marker" not in engine.analysis_db["forecast_backtest"]["result"]
    assert engine.analysis_db["forecast_backtest"]["date"] == tomorrow.date().isoformat()


def test_without_history_the_backtest_has_no_figures_and_no_error() -> None:
    engine = started_engine(NOW, 50.0)
    engine.power_values_db = {}
    backtest = _hour_end(engine, NOW).attributes["analysis"]["forecast"]["backtest"]
    assert backtest["n"] == 0 and backtest["kinds"]["ema"]["mae"] is None and backtest["kinds"]["ema"]["skill_yesterday"] is None


def test_the_backtest_equals_the_pure_forecast_with_the_weekday_rule_and_the_planners_types() -> None:
    """The stored figures are the backtest of the planner's forecast types (EMA, the trend not below 0, average) read through
    the weekday rule, computed here from the helpers directly. A weekday on 5000 W and the rest on 1000 W make the rule matter."""
    engine = started_engine(NOW, 50.0)
    _weekday_history(engine)
    engine.forecast_backtest_update()
    stored = engine.analysis_db["forecast_backtest"]["result"]
    reference = reference_backtest(
        {hour: engine.power_values_db[hour]["power_consumption_without_all_exclusion"] for hour in HOURS},
        {"ema": calculate_ema, "trend": lambda values: max(calculate_trend(values), 0.0), "average": average},
        weekday_rows,
    )
    assert stored == reference


def test_the_literal_weekday_example_has_known_baselines() -> None:
    """56 kept days, one weekday (DAY-4, DAY-11 ...) at 5000 W, the rest at 1000 W. The 49 target days DAY-49 .. DAY-1 each have
    a yesterday and a last week row. Only a target on the special weekday and the day after it differ from yesterday, by 4 kWh:
    14 errors of 4 in 49 days, so MAE 56/49 = 8/7 and RMSE sqrt(224/49) = sqrt(32/7). Last week is the same weekday: 0."""
    engine = started_engine(NOW, 50.0)
    _weekday_history(engine)
    engine.forecast_backtest_update()
    stored = engine.analysis_db["forecast_backtest"]["result"]
    assert stored["n"] == 49 * 24 and stored["days"] == 49
    assert stored["baselines"]["yesterday"]["mae"] == pytest.approx(8 / 7, abs=0.001)
    assert stored["baselines"]["yesterday"]["rmse"] == pytest.approx(math.sqrt(32 / 7), abs=0.001)
    assert stored["baselines"]["last_week"]["mae"] == 0.0
    assert stored["kinds"]["ema"]["skill_last_week"] is None  # a naive error of 0 has no ratio


def test_the_literal_weekday_example_has_known_figures_for_every_type() -> None:
    """The same example, in kWh per hour (every hour is alike). The 28 newest targets (DAY-1 .. DAY-28) use the weekday rule
    (at least 4 same-weekday rows, all with the target's value): error 0. The 21 oldest (DAY-29 .. DAY-49) use every day:
    the average is 1000 W + 4000 W times the share S/N of 5000 W rows (S = 4 .. 1, N = 27 .. 7), so it is 0.4 to 0.7 kWh
    too high, and 3.5 to 3.6 kWh too low on the special targets DAY-32, DAY-39 and DAY-46. Hand sums over the 49 targets:
    absolute 21144.2 W, so MAE 0.4315 kWh; net -114.6 W, so bias -0.0023 kWh. RMSE and the EMA and trend figures come
    from an independent script with the helpers' formulas. The module rounds to 3 decimals."""
    engine = started_engine(NOW, 50.0)
    _weekday_history(engine)
    engine.forecast_backtest_update()
    kinds = engine.analysis_db["forecast_backtest"]["result"]["kinds"]
    assert kinds["average"]["mae"] == pytest.approx(0.432)
    assert kinds["average"]["rmse"] == pytest.approx(0.946)
    assert kinds["average"]["bias"] == pytest.approx(-0.002)
    assert kinds["ema"]["mae"] == pytest.approx(0.473)
    assert kinds["ema"]["rmse"] == pytest.approx(1.067)
    assert kinds["ema"]["bias"] == pytest.approx(-0.002)
    assert kinds["trend"]["mae"] == pytest.approx(0.474)
    assert kinds["trend"]["rmse"] == pytest.approx(1.043)
    assert kinds["trend"]["bias"] == pytest.approx(0.005)


def test_a_trend_forecast_below_zero_counts_as_zero_in_the_backtest() -> None:
    """20 kept days, the 10 newest at 0 W and the older at 1000 W. For the targets DAY-1 .. DAY-5 the regression on the older
    rows points below 0 (-263 W .. -48 W), so the clamp to 0 decides their trend error; the figures are from an independent
    script with the helpers' formulas. Without the clamp the trend MAE would not be 0.174."""
    engine = started_engine(NOW, 50.0)
    engine.power_values_db = {
        hour: {
            "power_consumption_without_all_exclusion": [
                [datetime.datetime.combine(DAY - datetime.timedelta(days=back), datetime.time(hour, 59)), 0.0 if back <= 10 else 1000.0]
                for back in range(1, 21)
            ]
        }
        for hour in HOURS
    }
    engine.forecast_backtest_update()
    result = engine.analysis_db["forecast_backtest"]["result"]
    assert result["n"] == 13 * 24 and result["days"] == 13
    assert result["kinds"]["trend"]["mae"] == pytest.approx(0.174)
    assert result["kinds"]["trend"]["rmse"] == pytest.approx(0.350)
    assert result["kinds"]["trend"]["bias"] == pytest.approx(0.174)
    assert result["kinds"]["average"]["mae"] == pytest.approx(0.553)
    assert result["kinds"]["ema"]["mae"] == pytest.approx(0.227)


def test_the_forecast_types_are_the_planners_ema_average_and_a_trend_not_below_0() -> None:
    assert FORECASTERS["ema"]([1000.0, 0.0]) == pytest.approx(2000 / 3)
    assert FORECASTERS["average"]([1000.0, 0.0]) == pytest.approx(500.0)
    assert FORECASTERS["trend"]([1000.0, 0.0]) == 0.0  # the line falls to -1000 at the next hour: never below 0
    assert FORECASTERS["trend"]([0.0, 1000.0]) == pytest.approx(2000.0)


def test_the_backtest_marks_the_analysis_for_saving() -> None:
    engine = started_engine(NOW, 50.0)
    _history(engine)
    engine._dirty.clear()
    engine.forecast_backtest_update()
    assert "analysis" in engine._dirty


def test_a_failing_backtest_does_not_fail_the_hour(monkeypatch) -> None:
    engine = started_engine(NOW, 50.0)
    _history(engine)

    def boom() -> None:
        raise RuntimeError("the backtest failed")

    later_steps = []
    monkeypatch.setattr(engine, "forecast_backtest_update", boom)
    monkeypatch.setattr(engine, "reasons_hour_end", lambda timestamp: later_steps.append(timestamp))
    result = _hour_end(engine, NOW)
    assert result.error is None
    assert later_steps, "the steps after the backtest must still run"  # the outer handler alone would skip them
    assert NOW.replace(minute=0).strftime("%Y-%m-%dT%H") in engine.analysis_db["hours"]


@pytest.mark.parametrize("stored", ["x", {"date": "2026-12-18"}, {"result": {}}, {"date": 5, "result": {}}])
def test_a_malformed_stored_backtest_is_dropped(stored) -> None:
    engine = started_engine(NOW, 50.0)
    engine.load_analysis_db({"forecast_backtest": stored})
    assert "forecast_backtest" not in engine.analysis_db


@pytest.mark.parametrize("result", [
    {"n": 1, "days": 1, "kinds": "x", "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": 1, "days": 1, "kinds": {"ema": None}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": "1", "days": 1, "kinds": {}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": 1, "days": 1, "kinds": {}, "baselines": {"yesterday": {}}},
    {"n": 1, "days": 1, "kinds": {}, "baselines": "x"},
    {"days": 1, "kinds": {}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": True, "days": 1, "kinds": {}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": 1, "days": False, "kinds": {}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": -1, "days": 1, "kinds": {}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": 1, "days": 1, "kinds": {"ema": {"mae": float("nan")}}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": 1, "days": 1, "kinds": {"ema": {"mae": True}}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": 1, "days": 1, "kinds": {"ema": {"skill_yesterday": float("inf")}}, "baselines": {"yesterday": {}, "last_week": {}}},
    {"n": 1, "days": 1, "kinds": {}, "baselines": {"yesterday": {"rmse": True}, "last_week": {}}},
    {"n": 1, "days": 1, "kinds": {}, "baselines": {"yesterday": {}, "last_week": {"bias": float("-inf")}}},
])
def test_a_stored_backtest_with_a_malformed_inside_is_dropped(result) -> None:
    engine = started_engine(NOW, 50.0)
    engine.load_analysis_db({"forecast_backtest": {"date": DAY.isoformat(), "result": result}})
    assert "forecast_backtest" not in engine.analysis_db


def test_a_stored_backtest_is_kept_and_an_old_backup_has_none() -> None:
    engine = started_engine(NOW, 50.0)
    stored = {"date": DAY.isoformat(), "result": {"n": 1, "days": 1, "kinds": {"ema": {"mae": 0.1}}, "baselines": {"yesterday": {}, "last_week": {}}}}
    engine.load_analysis_db({"forecast_backtest": stored})
    assert engine.analysis_db["forecast_backtest"] == stored
    engine.load_analysis_db({})
    assert "forecast_backtest" not in engine.analysis_db


def test_a_stored_backtest_without_figures_is_kept() -> None:
    engine = started_engine(NOW, 50.0)
    stored = {"date": DAY.isoformat(), "result": {
        "n": 0, "days": 0, "kinds": {"ema": {"mae": None, "skill_yesterday": None}},
        "baselines": {"yesterday": {"mae": None}, "last_week": {"mae": None}},
    }}
    engine.load_analysis_db({"forecast_backtest": stored})
    assert engine.analysis_db["forecast_backtest"] == stored


def test_the_backtest_does_not_change_the_forecast_type_the_plan_uses() -> None:
    engine = started_engine(NOW, 50.0)
    _history(engine)
    before = engine.get_forecast_type()
    _hour_end(engine, NOW)
    assert engine.get_forecast_type() == before


async def test_the_forecast_table_shows_the_pure_forecast_and_its_baselines_in_every_language(hass: HomeAssistant) -> None:
    from homeassistant.helpers.template import Template  # noqa: PLC0415

    backtest = {
        "n": 792, "days": 33, "min_history": 7, "label": "pure", "date": DAY.isoformat(),
        "kinds": {
            "ema": {"mae": 0.1, "rmse": 0.2, "bias": 0.0, "skill_yesterday": 0.25, "skill_last_week": 0.1},
            "trend": {"mae": 0.2, "rmse": 0.3, "bias": 0.0, "skill_yesterday": None, "skill_last_week": None},
            "average": {"mae": 0.3, "rmse": 0.4, "bias": 0.0, "skill_yesterday": -0.5, "skill_last_week": 0.0},
        },
        "baselines": {"yesterday": {"mae": 0.2, "rmse": 0.4, "bias": 0.0}, "last_week": {"mae": 0.3, "rmse": 0.5, "bias": 0.0}},
    }
    for language in LANGUAGES:
        content = next(node["content"] for node in walk(yaml.safe_load(rendered(language))) if "f.backtest" in str(node.get("content", "")))
        sensor = re.search(r"states\.(sensor\.\w+)\.attributes\.forecast", content).group(1)
        texts = {key.removeprefix("dashboard."): value for key, value in load_texts(language).items() if key.startswith("dashboard.")}
        hass.states.async_set(sensor, "0", {"forecast": {**_weekday_forecast(), "backtest": backtest}})
        out = Template(content, hass).async_render(parse_result=False)
        assert "@@" not in out and "{{" not in out and "{%" not in out, language
        assert f"| {texts['forecast_mae_pure']} | {texts['forecast_rmse']} | {texts['forecast_skill']} |" in out, language
        assert "| 0.1 | 0.2 | 25 % / 10 % |" in out, language
        assert "| 0.2 | 0.3 | – / – |" in out, language
        assert "| 0.3 | 0.4 | -50 % / 0 % |" in out, language
        # no blank line before the naive rows: they are rows of the same table
        assert f"|\n| {texts['forecast_naive_yesterday']} | | | | | | 0.2 | 0.4 | |" in out, language
        assert f"|\n| {texts['forecast_naive_last_week']} | | | | | | 0.3 | 0.5 | |" in out, language
        # the note: days (33) and hours (792) differ, and both placeholders are filled
        assert "{days}" not in out and "{hours}" not in out, language
        assert "33" in out and "792" in out, language
        hass.states.async_set(sensor, "0", {"forecast": _weekday_forecast()})
        out = Template(content, hass).async_render(parse_result=False)
        assert "@@" not in out and "{{" not in out and "– / –" in out, language
        assert texts["forecast_naive_yesterday"] in out, language
