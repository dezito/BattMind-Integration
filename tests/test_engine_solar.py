"""The solar side of the engine without Home Assistant: the forecast sources, the weather, and every hour in its own place."""
from __future__ import annotations

import datetime
import math
import zoneinfo
from copy import deepcopy

import pytest

from .engine_helpers import DAY, SOLAR_OPTIONS, TZ, _solar_kw, _solcast_rows, snapshot, started_engine


@pytest.mark.parametrize("solar_history", [False, True])
def test_solcast_alone_when_there_is_no_solar_history(solar_history: bool) -> None:
    """No solar history for the hour and weather: Solcast alone, not averaged with an unknown 0."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    noon = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(12))
    if solar_history:
        score = engine.forecast_score({"condition": "sunny"})
        engine.solar_available_db[12][score] = [[noon - datetime.timedelta(days=day + 1), 1000.0] for day in range(10)]
    engine.get_solar_kwh_forecast = lambda: {noon: (2.0, 0.5)}
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    daily = [{"datetime": datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)]
    snap.forecast_dict = {"hourly": [{"datetime": noon.isoformat(), "condition": "sunny"}], "daily": daily}
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    prediction = engine.solar_prediction_db[1]["total"]
    # weighted 1:3 with the history, else Solcast alone (an unknown database used to make it 0.75 x Solcast)
    # (the prediction is rounded to 0.1 kWh)
    assert prediction[12] == pytest.approx((1.0 * 0.5 + 2.0 * 1.5) / 2 if solar_history else 2.0, abs=0.051)


def _as_utc(moment: datetime.datetime) -> datetime.datetime:
    return moment.replace(tzinfo=TZ).astimezone(datetime.timezone.utc)


def test_weather_forecast_times_are_read_in_the_home_assistant_time_zone() -> None:
    """Home Assistant gives forecast times in UTC: 12:00 local (CEST) is 10:00 UTC, and a day starts at 22:00 UTC the day before."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    tomorrow = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(0))
    hourly = {"datetime": _as_utc(tomorrow.replace(hour=12)).isoformat(), "condition": "sunny"}
    daily = {"datetime": _as_utc(tomorrow).isoformat(), "condition": "rainy"}
    snap = snapshot(now, 50)
    snap.forecast_dict = {"hourly": [hourly], "daily": [daily]}
    for moment, expected in (
        (tomorrow.replace(hour=12), hourly),
        (tomorrow.replace(hour=5), daily),
        (tomorrow - datetime.timedelta(hours=1), None),  # 23:00 the evening before is still the day before
    ):
        result = engine.run_job(snap, engine.get_forecast, moment)
        assert result.error is None, result.error
        assert result.value == expected


@pytest.mark.parametrize("stamp", ["2026-10-23T00:00:00+00:00", "2026-10-23T04:00:00+00:00", "2026-10-23T00:00:00-04:00"])
def test_a_daily_forecast_keeps_its_day_west_of_utc(stamp: str) -> None:
    """New York: a daily row stamped with the date at 00:00Z, the local midnight in UTC (04:00Z) and the local midnight keep the 23rd."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    daily = {"datetime": stamp, "condition": "rainy"}
    snap = snapshot(now, 50)
    snap.tz = zoneinfo.ZoneInfo("America/New_York")
    snap.forecast_dict = {"hourly": [], "daily": [daily]}
    for moment, expected in ((datetime.datetime(2026, 10, 23, 5), daily), (datetime.datetime(2026, 10, 22, 23), None)):
        result = engine.run_job(snap, engine.get_forecast, moment)
        assert result.error is None, result.error
        assert result.value == expected


@pytest.mark.parametrize("period_start", [
    lambda noon: noon.replace(tzinfo=TZ).astimezone(datetime.timezone.utc),
    lambda noon: noon.replace(tzinfo=TZ),
    lambda noon: noon.replace(tzinfo=TZ).astimezone(datetime.timezone.utc).isoformat(),
], ids=["utc", "local-offset", "text"])
def test_solcast_hours_are_read_in_the_home_assistant_time_zone(period_start) -> None:
    """Solcast's period_start has its own offset: the hour of the price is the one in Home Assistant's time zone."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    snap = snapshot(now, 50)
    snap.solcast = {"sensor.solcast_today": [{"period_start": period_start(noon), "pv_estimate": 2.0}]}
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert list(result.value) == [noon]


def test_solcast_keeps_the_first_row_of_a_repeated_hour() -> None:
    """The repeated hour of the autumn change has one key: the first row wins, like in the weather forecast."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    snap = snapshot(now, 50)
    snap.solcast = {"sensor.solcast_today": [{"period_start": noon, "pv_estimate": 1.0}, {"period_start": noon, "pv_estimate": 3.0}]}
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert 0.0 < result.value[noon][0] < 1.0  # 1 kWh from the first row less the house use; the second row (3 kWh) would be above 2


def _helios_wh_hours() -> dict[str, float]:
    """The same forecast as Helios Forecast gives the Energy dashboard: Wh per UTC hour, keyed by its start."""
    return {
        datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(hour), tzinfo=TZ).astimezone(datetime.UTC).isoformat(): _solar_kw(day, hour) * 1000
        for day in range(3)
        for hour in range(24)
    }


def _plan_with_solar_rows(rows: dict[str, list], forecast_entity: str):
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options={**SOLAR_OPTIONS, "forecast_entity_id": forecast_entity})
    snap = snapshot(now, 50, {"optimizer_control": True})
    snap.entity_states["sensor.solar"] = "0"
    snap.forecast_dict = {
        "hourly": [],
        "daily": [{"datetime": datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)],
    }
    snap.solcast = rows
    forecast = engine.run_job(snap, engine.get_solar_kwh_forecast)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert forecast.error is None and result.error is None, (forecast.error, result.error)
    return forecast.value, deepcopy(engine.solar_prediction_db), result.states, deepcopy(engine.plan)


def test_energy_platform_rows_plan_like_the_same_solcast_rows() -> None:
    """Helios Forecast's wh_hours, normalised by utils/solar_forecast.py, give exactly the plan of the same numbers from
    Solcast: the engine reads both the same way."""
    from custom_components.battmind.utils.solar_forecast import rows_from_wh_hours

    helios_rows = rows_from_wh_hours([_helios_wh_hours()], "start", TZ)
    assert len(helios_rows) == 72
    solcast = _plan_with_solar_rows(_solcast_rows(), "sensor.solcast_today")
    helios = _plan_with_solar_rows({"sensor.helios_forecast_power_now": helios_rows}, "sensor.helios_forecast_power_now")
    assert helios == solcast
    # the forecast is really used: surplus = production - the consumption history (600 W by day)
    noon = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(12))
    assert solcast[0][noon][0] == round(_solar_kw(1, 12) - 0.6, 3)


def test_solcast_rows_are_read_as_before() -> None:
    """Regression: the Solcast surplus per hour from detailedHourly is the same calculation as before the other sources:
    pv_estimate (kW over the hour) minus the consumption history, never below 0, every hour of every day sensor."""
    forecast = _plan_with_solar_rows(_solcast_rows(), "sensor.solcast_today")[0]
    expected = {
        datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(hour)): round(max(_solar_kw(day, hour) * 1000 - (1500 if 17 <= hour <= 21 else 600), 0) / 1000, 3)
        for day in range(3)
        for hour in range(24)
    }
    assert {key: value[0] for key, value in forecast.items()} == expected


def _surplus(day: int, hour: int) -> float:
    """The surplus the engine predicts from _solar_kw alone (no weather): minus the consumption history, rounded."""
    return round(round(max(_solar_kw(day, hour) * 1000 - (1500 if 17 <= hour <= 21 else 600), 0) / 1000, 3), 1)


def _prediction_without_weather(wh_hours: dict[str, float]) -> dict:
    """solar_prediction_db from Forecast.Solar-shaped rows (end keys) with no weather forecast at all."""
    from custom_components.battmind.utils.solar_forecast import rows_from_wh_hours

    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options={**SOLAR_OPTIONS, "forecast_entity_id": "sensor.energy_production_today"})
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    snap.forecast_dict = {}
    snap.solcast = {"sensor.energy_production_today": rows_from_wh_hours([wh_hours], "end", TZ)}
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    return engine.solar_prediction_db


def _forecast_solar_wh_hours(days: int = 2) -> dict[str, float]:
    """Forecast.Solar's Energy dashboard forecast: the key is the end of the period, the first key (07:00) has no start."""
    return {
        datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(hour), tzinfo=TZ).isoformat(): _solar_kw(day, hour - 1) * 1000
        for day in range(days)
        for hour in range(7, 20)
    }


def test_hours_without_any_value_keep_the_later_hours_in_their_place() -> None:
    """Regression: no weather and a forecast that starts after sunrise. The list is read by hour (solar[hour]), so the
    hours before the first row are 0.0 (no known sun) instead of moving the 08:00 sun to midnight."""
    prediction = _prediction_without_weather(_forecast_solar_wh_hours())
    # today: rows from 07:00 (the key at 07:00 has no start, so 00:00-07:00 has none) and the night after the sunset
    today = prediction[0]
    assert today["known_hours"] == 17 and len(today["total"]) == len(today["total_sell"]) == 24
    assert today["total"] == [0.0] * 7 + [_surplus(0, hour) for hour in range(7, 24)]
    assert today["total"][12] == _surplus(0, 12) > 3.0
    # tomorrow: the night period covers 00:00-07:00, the forecast ends at 19:00, so the later hours stay absent
    tomorrow = prediction[1]
    assert tomorrow["known_hours"] == 19 and tomorrow["total"] == [_surplus(1, hour) for hour in range(19)]
    # the days after the forecast's horizon (2 days) have no known hour: no list, as before
    assert prediction[2]["total"] == [] and prediction[2]["known_hours"] == 0


def test_a_missing_hour_mid_day_is_no_sun_and_the_later_hours_keep_their_place() -> None:
    wh_hours = _forecast_solar_wh_hours()
    wh_hours[datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(13), tzinfo=TZ).isoformat()] = math.nan
    tomorrow = _prediction_without_weather(wh_hours)[1]
    total = tomorrow["total"]
    assert _surplus(1, 12) > 3.0 and total[12] == 0.0  # the NaN at 13:00 is the energy of 12:00-13:00
    assert total == [_surplus(1, hour) if hour != 12 else 0.0 for hour in range(19)]
    assert tomorrow["known_hours"] == 18


def test_hourly_weather_from_now_without_a_forecast_integration_keeps_the_hours_in_place() -> None:
    """Regression (also before the other forecast sources): hourly weather starts at the current hour and there is no
    daily weather or forecast integration. Today's list used to start at the current hour, so the noon sun from the
    history was read 3 hours late; now the hours before now are 0.0."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options={**SOLAR_OPTIONS, "forecast_entity_id": ""})
    score = engine.forecast_score({"condition": "sunny"})
    engine.solar_available_db[12][score] = [[datetime.datetime.combine(DAY - datetime.timedelta(days=day + 1), datetime.time(12)), 2000.0] for day in range(10)]
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    first = now.replace(minute=0)
    snap.forecast_dict = {"hourly": [{"datetime": (first + datetime.timedelta(hours=offset)).isoformat(), "condition": "sunny"} for offset in range(45)]}
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    today, tomorrow = engine.solar_prediction_db[0], engine.solar_prediction_db[1]
    assert today["known_hours"] == 21 and len(today["total"]) == 24
    assert today["total"][:3] == [0.0] * 3
    assert today["total"][12] == 2.0 and today["total"][15] == 0.0
    assert tomorrow["known_hours"] == 24 and tomorrow["total"][12] == 2.0
    assert engine.solar_prediction_db[2]["total"] == [] and engine.solar_prediction_db[2]["known_hours"] == 0


def test_complete_days_have_a_value_for_every_hour() -> None:
    """Regression: with Solcast's 24 rows a day and the daily weather every hour has a value, so nothing is padded.
    Without solar history Solcast counts alone (surplus = production - 600 W by day, 1500 W 17:00-21:00)."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    snap.forecast_dict = {
        "hourly": [],
        "daily": [{"datetime": datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)],
    }
    snap.solcast = _solcast_rows()
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    tomorrow = engine.solar_prediction_db[1]
    assert tomorrow["total"] == [0.0] * 8 + [0.7, 1.3, 1.9, 2.5, 3.2, 2.5, 1.9, 1.3, 0.7] + [0.0] * 7
    assert len(tomorrow["total_sell"]) == 24 and tomorrow["known_hours"] == 24
    # a day after Solcast's 3 days: the weather alone (no solar history: 0 kWh), still a value for every hour
    later = engine.solar_prediction_db[3]
    assert later["total"] == [0.0] * 24 and later["known_hours"] == 24


def test_a_plan_from_a_forecast_that_starts_after_sunrise_reads_each_hour_in_its_place() -> None:
    """End to end, Forecast.Solar-shaped rows and no weather: the planner reads the noon surplus at noon (it used to be
    read 7 hours early), counts only the known hours, and the overview has no sentence about the sun (incomplete day)."""
    from custom_components.battmind.utils.solar_forecast import rows_from_wh_hours

    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, options={**SOLAR_OPTIONS, "forecast_entity_id": "sensor.energy_production_today"})
    snap = snapshot(now, 50)
    snap.entity_states["sensor.solar"] = "0"
    snap.forecast_dict = {}
    snap.solcast = {"sensor.energy_production_today": rows_from_wh_hours([_forecast_solar_wh_hours()], "end", TZ)}
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.plan[0]["solar_known_hours"] == 17 and engine.plan[1]["solar_known_hours"] == 19
    current_hour = now.replace(minute=0)
    for day in (0, 1):
        noon = datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(12))
        surplus = engine.run_job(snap, engine.solar_surplus_in_hour, engine.plan, current_hour, noon)
        assert surplus.error is None and surplus.value == _surplus(day, 12) > 3.0
        night = noon.replace(hour=2)
        assert engine.run_job(snap, engine.solar_surplus_in_hour, engine.plan, current_hour, night).value == 0.0
    lines = engine.run_job(snap, engine._solar_day_lines, engine.plan, [0, 1])  # noqa: SLF001
    assert lines.error is None and lines.value == []
