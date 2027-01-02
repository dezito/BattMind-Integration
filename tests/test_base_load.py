"""The constant use of the house at night and what it costs (utils/base_load.py), published as analysis.base_load: display only."""
from __future__ import annotations

import datetime
import math
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.battmind.const import LANGUAGES
from custom_components.battmind.utils.base_load import CHARGING, IGNORED, USE, base_load, mean_price, night_figures
from custom_components.battmind.utils.formatting import load_texts

from .dashboard_helpers import rendered, walk
from .engine_helpers import DAY, snapshot, started_engine

NOW = datetime.datetime.combine(DAY, datetime.time(10, 5))


def history(nights: int = 20, watts: float = 200.0, charging: float = 0.0, ignored: float = 0.0, minute: int = 59) -> dict[int, dict[str, list]]:
    """Every hour of the last nights, this night first; the house uses 1000 W by day."""
    def stamps(hour: int) -> list[datetime.datetime]:
        return [datetime.datetime.combine(DAY - datetime.timedelta(days=back), datetime.time(hour, minute)) for back in range(nights)]

    return {
        hour: {
            USE: [[stamp, watts if hour < 6 else 1000.0] for stamp in stamps(hour)],
            CHARGING: [[stamp, charging] for stamp in stamps(hour)],
            IGNORED: [[stamp, ignored] for stamp in stamps(hour)],
        }
        for hour in range(24)
    }


def figures(values: dict, now: datetime.datetime = NOW, charging_taken_off: bool = True) -> list[float]:
    return list(night_figures(values, now, charging_taken_off).values())


def set_night(values: dict, back: int, key: str, watts: list[Any]) -> None:
    for hour, number in enumerate(watts):
        values[hour][key][back][1] = number


# --- the figure (pure) ------------------------------------------------------------------------------------------------------------


def test_a_night_is_the_mean_of_its_three_lowest_hours() -> None:
    values = history(1)
    set_night(values, 0, USE, [900.0, 230.0, 200.0, 170.0, 500.0, 2400.0])
    assert figures(values) == [200.0]


def test_only_the_last_14_nights_and_not_the_night_going_on() -> None:
    assert len(figures(history(40))) == 14
    values = history(40)
    set_night(values, 0, USE, [50.0] * 6)
    assert min(figures(values, NOW.replace(hour=5))) == 200.0 and min(figures(values, NOW.replace(hour=6))) == 50.0
    assert figures(history(40), NOW + datetime.timedelta(days=30)) == []  # the history has stopped


@pytest.mark.parametrize("bad", [0.0, -5.0, math.nan, math.inf, None, "200", True])
def test_an_hour_without_a_measurement_is_no_use_of_0(bad: Any) -> None:
    values = history(1)
    set_night(values, 0, USE, [bad, bad, bad, 300.0, 300.0, 300.0])
    assert figures(values) == [300.0]
    set_night(values, 0, USE, [bad] * 4 + [300.0, 300.0])
    assert figures(values) == []


@pytest.mark.parametrize("key", [CHARGING, IGNORED])
def test_hours_with_much_taken_off_the_meter_are_not_used(key: str) -> None:
    values = history(1)
    set_night(values, 0, USE, [20.0, 20.0, 20.0, 300.0, 300.0, 300.0])  # (what two sensors that disagree leave of a 5 kW charge)
    set_night(values, 0, key, [5000.0, 5000.0, 5000.0, 400.0, 0.0, 0.0])
    assert figures(values) == [300.0]
    # a meter that does not contain the battery's charging has nothing taken off for it
    assert figures(values, charging_taken_off=False) == ([20.0] if key == CHARGING else [300.0])


def test_an_hour_nobody_knows_what_was_taken_off_of_is_not_used() -> None:
    values = history(3)
    for hour in range(4):
        del values[hour][CHARGING]
    assert figures(values) == [] and len(figures(values, charging_taken_off=False)) == 3


@pytest.mark.parametrize("database", [{}, {0: None}, {0: {USE: None}}, {0: {USE: [[1, 2], "x", [NOW]]}}])
def test_a_malformed_or_empty_history_has_no_night(database: dict) -> None:
    assert figures(database) == []


def test_a_night_with_the_clock_change_counts() -> None:
    """In spring hour 2 does not exist; in autumn the repeated hour keeps one row. Aware times are read as the local clock."""
    tz = ZoneInfo("Europe/Copenhagen")
    spring = datetime.datetime(2027, 3, 28, 10, 0)
    values = {hour: {key: [[datetime.datetime(2027, 3, 28, hour, 59, tzinfo=tz), 0.0 if key != USE else 150.0]] for key in (USE, CHARGING, IGNORED)} for hour in range(6) if hour != 2}
    assert night_figures(values, spring, True) == {spring.date(): 150.0}


def _nights(*watts: float) -> dict[datetime.date, float]:
    return {DAY - datetime.timedelta(days=back): value for back, value in enumerate(watts)}


def test_the_median_ignores_the_odd_night_and_the_cost_follows_the_mean_price() -> None:
    found = base_load(_nights(200, 210, 190, 2000, 200), 2.5, 720, 2)
    assert found["w"] == 200 and found["nights"] == 5
    assert (found["kwh_day"], found["kwh_month"], found["kwh_year"]) == (4.8, 146.0, 1752.0)
    assert (found["cost_day"], found["cost_month"], found["cost_year"]) == (12.0, 365.0, 4380.0)


def test_too_few_nights_or_prices_are_unknown_and_not_0() -> None:
    few = base_load(_nights(200, 210, 190, 200), 2.5, 720, 2)
    numbers = ("w", "kwh_day", "kwh_month", "kwh_year", "cost_day", "cost_month", "cost_year")
    assert [few[key] for key in numbers] == [None] * 7 and (few["nights"], few["nights_needed"]) == (4, 5)
    no_price = base_load(_nights(*[200] * 6), None, 100, 2)
    assert no_price["w"] == 200 and no_price["kwh_day"] == 4.8
    assert [no_price[key] for key in ("price", "cost_day", "cost_month", "cost_year")] == [None] * 4


def test_the_mean_price_needs_a_week_and_may_be_negative() -> None:
    day = {"price_sum": 48.0, "price_hours": 24}
    assert mean_price([day] * 6) == (None, 144)
    assert mean_price([day] * 7) == (2.0, 168)
    assert mean_price([day] * 7 + [{"price_sum": None, "price_hours": 24}, {}, {"price_sum": 5.0, "price_hours": 0}]) == (2.0, 168)
    assert mean_price([{"price_sum": -24.0, "price_hours": 24}] * 7) == (-1.0, 168)


# --- published by the engine --------------------------------------------------------------------------------------------------------


def _published(engine, when: datetime.datetime = NOW) -> dict:
    result = engine.run_job(snapshot(when, 50.0), engine.hour_end, when.replace(minute=0))
    assert result.error is None, result.error
    return result.attributes["analysis"]["base_load"]


def _priced_days(engine, days: int = 10) -> None:
    for back in range(1, days + 1):
        engine.analysis_db["days"][(DAY - datetime.timedelta(days=back)).isoformat()] = {"price_sum": 48.0, "price_hours": 24}


def test_the_engine_publishes_it_when_the_hour_ends() -> None:
    engine = started_engine(NOW, 50.0)
    engine.power_values_db = history()
    _priced_days(engine)
    found = _published(engine)
    assert found["w"] == 200 and found["nights"] == 14
    assert found["price"] == 2.0 and found["price_hours"] == 240 and found["cost_day"] == 9.6


def _frozen_nights(engine, backs: range) -> None:
    engine.analysis_db["frozen_consumption"] = sorted(
        datetime.datetime.combine(DAY - datetime.timedelta(days=back), datetime.time(hour)) for back in backs for hour in range(6)
    )
    engine._job_cache.clear()


@pytest.mark.parametrize(
    ("backs", "nights"),
    [
        (range(14), 0),  # it has stood still for the nights the figure is made of, after a month of nights that moved: it is stuck
        (range(4), 10),
        (range(40), 14),  # a coarse meter that is steady every night
        (range(0, 40, 2), 14),
    ],
)
def test_a_stuck_meter_is_unknown_and_a_steady_one_counts(backs: range, nights: int) -> None:
    engine = started_engine(NOW, 50.0)
    engine.power_values_db = history(40)
    _frozen_nights(engine, backs)
    found = _published(engine)
    assert found["nights"] == nights and found["w"] == (200 if nights else None)


def test_holiday_nights_do_not_count() -> None:
    engine = started_engine(NOW, 50.0)
    engine.power_values_db = history(40)
    with patch.object(engine, "holiday_hour", side_effect=lambda hour: hour.date() > DAY - datetime.timedelta(days=12)):
        with patch.object(engine, "_holiday_hours", return_value=frozenset({1})):
            assert _published(engine)["nights"] == 2


def test_the_engine_says_unknown_without_history_or_prices() -> None:
    engine = started_engine(NOW, 50.0)
    engine.power_values_db, engine.analysis_db["days"] = {}, {}
    found = _published(engine)
    assert found["w"] is None and found["cost_month"] is None and found["nights"] == 0
    engine.power_values_db = history()
    found = _published(engine)
    assert found["w"] == 200 and found["cost_month"] is None


# --- the card ------------------------------------------------------------------------------------------------------------------------


def _card(language: str) -> str:
    return next(node["content"] for node in walk(yaml.safe_load(rendered(language))) if "'base_load'" in str(node.get("content", "")))


@pytest.mark.parametrize("language", list(LANGUAGES))
async def test_the_card_shows_the_figure_or_says_why_not(hass: HomeAssistant, language: str) -> None:
    texts, content = load_texts(language, None), _card(language)
    text = {key: texts[f"dashboard.base_load_{key}"] for key in ("title", "nights", "note", "cost", "year", "price", "too_few", "no_price")}

    def shown(attributes: dict) -> str:
        hass.states.async_set("sensor.battmind_analysis", "0", attributes)
        return Template(content, hass).async_render(parse_result=False)

    full = shown({"base_load": base_load(_nights(*[200] * 6), 2.5, 720, 2)})
    assert f"**{text['title']}: 200 W** (6 {text['nights']})" in full and text["note"] in full
    lines = full.splitlines()
    table = lines.index("|:---|---:|---:|---:|")
    assert not lines[table - 2].strip() and lines[table - 1].startswith("| |")  # a blank line before it, or it is no table
    assert lines[table + 1] == "| **kWh** | 4.8 | 146 | 1752 |" and "| 12.00 " in lines[table + 2] and "| 4380.00 " in lines[table + 2]
    assert f"{text['price']}: 2.5 " in full and "ha-alert" not in full

    no_price = shown({"base_load": base_load(_nights(*[200] * 6), None, 100, 2)})
    assert "| – | – | – |" in no_price and f"{text['no_price']} (100 / 168)" in no_price

    for attributes in ({"base_load": base_load({}, None, 0, 2)}, {}):  # also before the first hour
        few = shown(attributes)
        assert text["too_few"] in few and "| **kWh**" not in few and "0 W" not in few
    assert f"**{text['title']}**" in texts["dashboard.consumption_forecast_explain"]  # the Read more above it covers it
