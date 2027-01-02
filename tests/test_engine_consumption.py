"""The house consumption in the engine without Home Assistant: measured, filled in from the statistics, corrected and forecast by weekday."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.energy.energy import POWER_VALUE_KEYS, derive_power_values

from .engine_helpers import (
    DAY,
    OPTIONS,
    SOLAR_OPTIONS,
    TEXTS,
    TZ,
    _hourly_statistics,
    _measured_consumption,
    _power_values_db,
    _weekday_history,
    plan,
    snapshot,
    started_engine,
)


@pytest.mark.parametrize(
    ("include_charging", "include_discharging", "consumption", "charging", "discharging", "expected"),
    [
        (False, True, 1000.0, 500.0, 0.0, 800.0),
        (True, True, 1500.0, 500.0, 0.0, 800.0),
        (False, False, 600.0, 0.0, 400.0, 800.0),
        (False, True, 100.0, 500.0, 0.0, 0.0),
    ],
)
def test_house_consumption_does_not_subtract_battery_charging_twice(
    include_charging: bool, include_discharging: bool, consumption: float, charging: float, discharging: float, expected: float
) -> None:
    home = {
        "power_consumption_entity_id_include_powerwall_charging": include_charging,
        "power_consumption_entity_id_include_powerwall_discharging": include_discharging,
    }
    values = derive_power_values(home, consumption, 200.0, charging, discharging, 0.0)
    assert values["power_consumption_without_all_exclusion"] == pytest.approx(expected)


def test_hours_without_history_do_not_pull_the_consumption_correction_down() -> None:
    """A new installation has history for a few hours only: the other hours aren't 0 % of the forecast.

    Hour 3 has a real 0 W history: it stays a 0 kWh forecast and doesn't change the factor either.
    """
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    history = {hour: values for hour, values in _power_values_db().items() if hour in (10, 11)}
    history[3] = {key: [[stamp, 0.0] for stamp, _ in rows] for key, rows in _power_values_db()[3].items()}
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": history}).error is None
    snap = snapshot(now, 50)
    snap.buffers = _measured_consumption(now, 600.0)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert engine.plan[0]["hour_cost_prediction"]["correction_factor"] == pytest.approx(1.0)
    assert engine.plan[1]["hour_cost_prediction"]["ema"][3]["kwh"] == 0.0
    assert engine.plan[1]["hour_cost_prediction"]["ema"][10]["kwh"] == pytest.approx(0.6)


def test_the_consumption_forecast_reads_the_same_weekday_once_there_are_enough() -> None:
    """8 weeks of history: a Thursday hour is forecast from the Thursdays only, a Friday hour from the Fridays, with every
    forecast type; the solar surplus takes the same consumption off the sun."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))  # a Thursday
    engine = BattMindEngine(build_config({**OPTIONS, **SOLAR_OPTIONS}), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    plan(engine, now, 50)

    thursday, friday = engine.plan[0], engine.plan[1]
    assert thursday["hour_cost_prediction"]["correction_factor"] == pytest.approx(1.0)
    for kind in ("ema", "trend", "average"):
        assert thursday["hour_cost_prediction"][kind][18]["kwh"] == pytest.approx(3.0)
        assert friday["hour_cost_prediction"][kind][18]["kwh"] == pytest.approx(0.6)
    assert engine.run_job(snapshot(now, 50), engine.consumption_forecast_kwh, now.replace(hour=12), "ema", 1.0).value == pytest.approx(2.0)
    assert engine.run_job(snapshot(now, 50), engine.consumption_days_known).value == 56  # the learning gate counts every day

    snap = snapshot(now, 50)
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    snap.solcast = {"sensor.solcast_today": [
        {"period_start": moment.replace(tzinfo=TZ), "pv_estimate": 4.0} for moment in (noon, noon + datetime.timedelta(days=1))
    ]}
    surplus = engine.run_job(snap, engine.get_solar_kwh_forecast).value
    assert surplus[noon][0] == pytest.approx(2.0)  # 4 kWh of sun - a Thursday's 2 kWh
    assert surplus[noon + datetime.timedelta(days=1)][0] == pytest.approx(3.4)  # - a Friday's 0.6 kWh


def test_a_falling_trend_over_4_weekdays_never_forecasts_a_consumption_below_0() -> None:
    """The trend of 4 Thursdays falling 2000 -> 400 W at 18:00 points to -150 W: the plan counts 0, never power given back
    (more to sell, less reserve)."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))  # a Thursday
    database = _weekday_history(28)
    from custom_components.battmind.utils.helpers import calculate_trend  # noqa: PLC0415

    falling = {7: 400.0, 14: 900.0, 21: 1500.0, 28: 2000.0}  # days back -> W
    for row in database[18]["power_consumption_without_all_exclusion"]:
        back = (DAY - row[0].date()).days
        if back in falling:
            row[1] = falling[back]
    assert calculate_trend([falling[back] for back in (28, 21, 14, 7)]) < 0
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": database}).error is None
    plan(engine, now, 50)
    assert engine.plan[0]["hour_cost_prediction"]["trend"][18]["kwh"] == 0.0
    assert engine.run_job(snapshot(now, 50), engine.consumption_forecast_kwh, now.replace(hour=18), "trend", 1.0).value == 0.0


def test_the_consumption_forecast_reads_every_day_until_a_weekday_has_4_measurements() -> None:
    """3 weeks of history: 3 Thursdays are not enough, the Thursday hour is forecast from all 21 days."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = started_engine(now, 50, with_history=False)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(21)}).error is None
    values = engine.run_job(snapshot(now, 50), engine.consumption_forecast_values, now.replace(hour=18)).value
    assert len(values) == 21
    assert engine.run_job(snapshot(now, 50), engine.consumption_forecast_kwh, now.replace(hour=18), "average", 1.0).value == pytest.approx(
        (3 * 3.0 + 18 * 0.6) / 21
    )
    # one more Thursday (4 weeks) and only the Thursdays count
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(28)}).error is None
    assert engine.run_job(snapshot(now, 50), engine.consumption_forecast_values, now.replace(hour=18)).value == [3000.0] * 4


def test_the_consumption_correction_compares_each_hour_with_its_own_weekday() -> None:
    """Yesterday (a Wednesday) used what a Wednesday uses: no correction, even though Thursdays use far more at 18:00."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    snap = snapshot(now, 50)
    snap.buffers = _measured_consumption(now, 600.0)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert engine.plan[0]["hour_cost_prediction"]["correction_factor"] == pytest.approx(1.0)


def test_the_dashboard_gets_the_forecast_from_every_day_beside_the_plans_weekday_forecast() -> None:
    """hour_cost_prediction_all_days: the selected type from every day's rows with its own correction by the last 48 hours,
    for comparison on the dashboard only; the plan keeps the same weekday's forecast and its own correction."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))  # a Thursday
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50), engine.startup, {"power_values": _weekday_history(56)}).error is None
    snap = snapshot(now, 50, {"forecast_type": "Average"})
    snap.buffers = _measured_consumption(now, 600.0)  # Tuesday 03:00 - Thursday 02:00 used 600 W every hour
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error

    # the plan: a Tuesday or Wednesday hour forecast from its own weekday is 600 W, so no correction
    assert engine.plan[0]["hour_cost_prediction"]["correction_factor"] == pytest.approx(1.0)
    assert engine.plan[0]["hour_cost_prediction"]["average"][18]["kwh"] == pytest.approx(3.0)
    assert engine.plan[1]["hour_cost_prediction"]["average"][18]["kwh"] == pytest.approx(0.6)
    # every day: 12:00 forecasts 800 W and 18:00 943 W (8 Thursdays among 56 days), the other 44 hours 600 W
    every_day_18 = (8 * 3000.0 + 48 * 600.0) / 56
    correction = (48 * 600.0) / (44 * 600.0 + 2 * every_day_18 + 2 * 800.0)  # the energy used over the energy forecast
    assert correction == pytest.approx(0.9637, abs=0.0001)

    published = result.attributes["powerwall_action"]["hour_cost_prediction_all_days"]
    by_hour = {(stamp.date(), stamp.hour): value for stamp, value in published.items()}
    tomorrow = DAY + datetime.timedelta(days=1)
    assert by_hour[(DAY, 3)] == round(0.6 * correction, 2) == 0.58
    assert by_hour[(DAY, 18)] == round(every_day_18 / 1000 * correction, 2) == 0.91
    assert by_hour[(tomorrow, 18)] == by_hour[(DAY, 18)]  # the same for every weekday


def test_power_values_backfill_fills_only_the_missing_days() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50, with_history=False)
    assert engine.run_job(snapshot(now, 50), engine.is_learning).value
    # the live recording of today 09:59 is kept
    engine.power_values_db[9] = {key: [[now.replace(hour=9, minute=59), 900.0]] for key in POWER_VALUE_KEYS}
    statistics = {"sensor.consumption": _hourly_statistics(now, 5, 0.7), "sensor.battery_power": _hourly_statistics(now, 5, 0.0)}
    snap = snapshot(now, 50)
    snap.units = {**snap.units, "sensor.consumption": "kW"}

    result = engine.run_job(snap, engine.power_values_backfill, statistics)
    assert result.error is None, result.error
    assert result.value == 5 * 24 + 12 - 1  # every hour before 12:00, but not today 09:00
    assert "power_values" in result.db_saves
    consumption = engine.power_values_db[9]["power_consumption_without_all_exclusion"]
    assert consumption[0] == [now.replace(hour=9, minute=59), 900.0]
    assert [row[1] for row in consumption[1:]] == [700.0] * 5
    assert [row[0] for row in consumption] == sorted((row[0] for row in consumption), reverse=True)
    assert engine.power_values_db[13]["power_consumption_without_all_exclusion"][0][0] == datetime.datetime.combine(
        DAY - datetime.timedelta(days=1), datetime.time(13, 59)
    )
    assert engine.run_job(snap, engine.consumption_days_known).value == 5
    assert not engine.run_job(snap, engine.is_learning).value

    # every later start only fills what is still missing
    assert engine.run_job(snap, engine.power_values_backfill, statistics).value == 0


def test_power_values_backfill_skips_hours_without_the_battery_flow() -> None:
    """Without the battery flow the consumption can't be corrected for the battery: the hour is left out."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50, with_history=False)
    statistics = {"sensor.consumption": _hourly_statistics(now, 2, 700.0), "sensor.battery_power": _hourly_statistics(now, 1, 0.0)}
    result = engine.run_job(snapshot(now, 50), engine.power_values_backfill, statistics)
    assert result.value == 24 + 12
    assert engine.run_job(snapshot(now, 50), engine.consumption_days_known).value == 1
