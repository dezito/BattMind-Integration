"""The solar forecast corrected with the production that was measured (switch solar_forecast_correction).

Decided with the user: off by default (the plan is then exactly as before; the measuring always runs, the switch only decides if the
plan counts on it). The measured production of an hour is compared with the RAW forecast of the integration for that hour, taken
before the hour started. The factor multiplies the integration's forecast before the house consumption is taken off; it never
touches the stored raw value, the weather history or the dashboard's own chart. Only an hour whose solar sensor was lost is left out
(the user removed the rules for a sell price of 0 or below and for a full battery: with them the power is just sold, the sun is not
cut, so those hours count as they are).
"""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.planner.replay import ReplayInputs
from custom_components.battmind.utils.solar_correction import (
    SOLAR_CORRECTION_DAYS,
    SOLAR_CORRECTION_HIGH,
    SOLAR_CORRECTION_LOW,
    SOLAR_CORRECTION_MIN_HOUR_KWH,
    clean_solar_correction,
    skip_reason,
    solar_factor,
)

from .test_analysis import _buffers
from .test_engine import DAY, OPTIONS, SOLAR_OPTIONS, TEXTS, TZ, snapshot, started_engine

SWITCH = "solar_forecast_correction"


def key(hour: int, day: datetime.date = DAY) -> str:
    return datetime.datetime.combine(day, datetime.time(hour)).strftime("%Y-%m-%dT%H")


def pairs(ratio: float, days: int = 8, hours: range = range(9, 15), raw: float = 2.0, first: int = 1) -> dict:
    """Closed hours of earlier days: the integration said `raw` kWh, the sun gave raw x ratio."""
    return {
        key(hour, DAY - datetime.timedelta(days=day)): {"raw": raw, "meas": round(raw * ratio, 3)}
        for day in range(first, first + days) for hour in hours
    }


def stored(ratio: float | None = None, source: str | None = "solcast", **kwargs) -> dict:
    return {"source": source, "pairs": pairs(ratio, **kwargs) if ratio is not None else {}, "pending": {}}


def solcast_rows(raw: dict[int, float], utc: bool = False) -> dict:
    def stamp(hour: int) -> str:
        moment = datetime.datetime.combine(DAY, datetime.time(hour)).replace(tzinfo=TZ)
        return (moment.astimezone(datetime.timezone.utc) if utc else moment).isoformat()

    return {"sensor.solcast_today": [{"period_start": stamp(hour), "pv_estimate": kwh} for hour, kwh in raw.items()]}


def hour_snapshot(
    hour: int, raw: dict[int, float] | None = None, settings: dict | None = None, production: float | None = 1800.0, source: str | None = "solcast",
    utc: bool = False,
):
    """The snapshot at the end of `hour`: the sun gave `production` W all hour (None: the sensor has no numbers)."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(hour, 59)), 60.0, settings)
    snap.solar_source = source
    snap.solcast = solcast_rows(raw or {}, utc)
    snap.units["sensor.solar"] = "W"
    if production is not None:
        snap.buffers = {**snap.buffers, "sensor.solar": [(datetime.datetime.combine(DAY, datetime.time(0), tzinfo=TZ).timestamp() - 3600, production)]}
    return snap


def engine_with(db: dict | None = None) -> BattMindEngine:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50, options=SOLAR_OPTIONS)
    if db is not None:
        engine.analysis_db["solar_correction"] = db
    return engine


def record(engine: BattMindEngine, hour: int, **kwargs) -> None:
    result = engine.run_job(hour_snapshot(hour, **kwargs), engine.solar_correction_record, datetime.datetime.combine(DAY, datetime.time(hour)))
    assert result.error is None, result.error


# --- which hours count ------------------------------------------------------------------------------------------------------------


def test_only_an_hour_whose_solar_sensor_was_lost_is_left_out() -> None:
    assert skip_reason(True) is None
    assert skip_reason(False) == "gap"


# --- the factor -------------------------------------------------------------------------------------------------------------------


def test_the_factor_is_what_was_measured_over_what_the_integration_said() -> None:
    result = solar_factor(pairs(0.8), DAY)
    assert result["factor"] == pytest.approx(0.8) and result["status"] == "ok" and result["capped"] is False
    assert result["days"] == 8 and result["hours"] == 48 and result["raw_kwh"] == pytest.approx(96.0) and result["measured_kwh"] == pytest.approx(76.8)


def test_the_hours_are_summed_so_a_big_hour_counts_more_than_a_small_one() -> None:
    data = {**pairs(1.5, days=6, hours=range(9, 10)), **pairs(0.5, days=6, hours=range(9, 14), first=7)}
    result = solar_factor(data, DAY)
    assert result["factor"] == pytest.approx((6 * 3.0 + 30 * 1.0) / 72.0, abs=0.001)


def test_hours_that_were_left_out_do_not_count_whatever_they_gave() -> None:
    data = pairs(1.0)
    data[key(15, DAY - datetime.timedelta(days=2))] = {"raw": 2.0, "meas": 0.0, "skip": "gap"}  # would pull the factor down if it counted
    result = solar_factor(data, DAY)
    assert result["factor"] == pytest.approx(1.0) and result["hours"] == 48 and result["excluded"] == {"gap": 1}


@pytest.mark.parametrize(("kwargs", "why"), [({"days": 6}, "days"), ({"days": 8, "hours": range(9, 11)}, "hours"), ({"raw": 0.2}, "kwh")])
def test_too_little_data_gives_no_correction_never_a_guess(kwargs: dict, why: str) -> None:
    result = solar_factor(pairs(0.5, **kwargs), DAY)
    assert result["factor"] == 1.0 and result["status"] == "too_little", why


@pytest.mark.parametrize(("ratio", "expected", "capped"), [(3.0, SOLAR_CORRECTION_HIGH, True), (0.1, SOLAR_CORRECTION_LOW, True), (1.2, 1.2, False)])
def test_the_factor_is_kept_between_the_limits(ratio: float, expected: float, capped: bool) -> None:
    result = solar_factor(pairs(ratio), DAY)
    assert result["factor"] == pytest.approx(expected) and result["capped"] is capped


def test_only_the_last_days_count() -> None:
    old = pairs(3.0, days=8, first=SOLAR_CORRECTION_DAYS + 1)  # all older than the window
    result = solar_factor({**old, **pairs(0.9)}, DAY)
    assert result["factor"] == pytest.approx(0.9) and result["hours"] == 48


def test_the_window_is_today_and_the_13_days_before() -> None:
    """14 days: the 13th day before today counts, the 14th does not."""
    data = {**pairs(1.0, days=7), **pairs(1.0, days=1, first=SOLAR_CORRECTION_DAYS - 1), **pairs(5.0, days=1, first=SOLAR_CORRECTION_DAYS)}
    result = solar_factor(data, DAY)
    assert result["days"] == 8 and result["factor"] == pytest.approx(1.0)


def test_today_counts() -> None:
    noon = {key(hour): {"raw": 2.0, "meas": 1.0} for hour in range(9, 12)}
    result = solar_factor({**pairs(1.0, days=7), **noon}, DAY)
    assert result["days"] == 8 and result["factor"] == pytest.approx((7 * 12.0 + 3.0) / (7 * 12.0 + 6.0), abs=0.001)


# --- the measuring ----------------------------------------------------------------------------------------------------------------


def test_the_raw_forecast_of_the_next_hour_is_stored_as_the_integration_gives_it_also_with_the_switch_on() -> None:
    engine = engine_with(stored(0.8))  # a factor of 0.8 that the plan would count on
    record(engine, 11, raw={12: 2.5, 13: 3.1}, settings={SWITCH: True})
    assert engine.analysis_db["solar_correction"]["pending"] == {key(12): 2.5}  # never 2.0: the factor is not on the stored value


def test_what_was_measured_in_the_hour_is_paired_with_the_forecast_taken_before_it() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={12: 2.5})
    record(engine, 12, raw={13: 2.0})
    db = engine.analysis_db["solar_correction"]
    assert db["pairs"][key(12)] == {"raw": 2.5, "meas": 1.8} and key(12) not in db["pending"] and db["pending"] == {key(13): 2.0}


def test_the_measuring_runs_with_the_switch_off() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={12: 2.5}, settings={SWITCH: False})
    record(engine, 12, settings={SWITCH: False})
    assert key(12) in engine.analysis_db["solar_correction"]["pairs"]


def test_an_hour_with_a_lost_solar_sensor_is_kept_with_its_reason_not_counted() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={12: 2.5})
    record(engine, 12, production=None)
    assert engine.analysis_db["solar_correction"]["pairs"][key(12)]["skip"] == "gap"


def test_an_hour_with_a_full_battery_or_a_sell_price_of_zero_counts_as_it_is() -> None:
    """The user's decision: then the power is just sold, the sun is not cut, so those hours are not left out."""
    engine = engine_with(stored())
    engine.analysis_db["hours"][key(11)] = {"soc": 100.0}
    engine.analysis_db["hours"][key(12)] = {"soc": 100.0}
    engine.real_hour_price = lambda hour, sell_prices=False: 0.0
    record(engine, 11, raw={12: 2.5})
    record(engine, 12)
    assert engine.analysis_db["solar_correction"]["pairs"][key(12)] == {"raw": 2.5, "meas": 1.8}


def test_a_real_zero_is_a_measurement_a_lost_sensor_is_not() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={12: 2.5})
    record(engine, 12, production=0.0)  # snow on the panels
    assert engine.analysis_db["solar_correction"]["pairs"][key(12)] == {"raw": 2.5, "meas": 0.0}  # counts, and pulls the factor down


def test_the_hour_end_of_the_engine_measures() -> None:
    """hour_end() pairs the forecast with the production (and never fails the hour)."""
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50, options=SOLAR_OPTIONS)
    for hour in (11, 12):
        snap = hour_snapshot(hour, raw={12: 2.5} if hour == 11 else {})
        snap.buffers = {**_buffers(), **snap.buffers}
        result = engine.run_job(snap, engine.hour_end, datetime.datetime.combine(DAY, datetime.time(hour)))
        assert result.error is None, result.error
    assert engine.analysis_db["solar_correction"]["pairs"][key(12)] == {"raw": 2.5, "meas": 1.8}


def test_an_hour_without_a_forecast_when_it_was_taken_is_not_measured() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={})  # the integration had no row for hour 12
    record(engine, 12)
    assert engine.analysis_db["solar_correction"]["pairs"] == {}


def test_a_very_small_forecast_is_not_taken() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={12: SOLAR_CORRECTION_MIN_HOUR_KWH - 0.01, 13: 0.0})
    assert engine.analysis_db["solar_correction"]["pending"] == {}


def test_a_forecast_row_in_utc_is_the_local_hour_and_a_small_forecast_of_exactly_the_limit_counts() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={12: SOLAR_CORRECTION_MIN_HOUR_KWH}, utc=True)
    assert engine.analysis_db["solar_correction"]["pending"] == {key(12): SOLAR_CORRECTION_MIN_HOUR_KWH}


def test_a_new_forecast_source_starts_again() -> None:
    engine = engine_with({"source": "forecast_solar", "pairs": pairs(0.8), "pending": {key(12): 1.0}})
    record(engine, 11, raw={12: 2.5})
    db = engine.analysis_db["solar_correction"]
    assert db["source"] == "solcast" and db["pairs"] == {} and db["pending"] == {key(12): 2.5}


def test_without_a_forecast_integration_nothing_is_measured() -> None:
    engine = engine_with(stored(0.8))
    record(engine, 11, raw={12: 2.5}, source=None)
    assert engine.analysis_db["solar_correction"]["pending"] == {}


def test_the_prune_keeps_14_days_back_and_a_day_more() -> None:
    engine = engine_with({"source": "solcast", "pairs": {**pairs(1.0, days=1, first=SOLAR_CORRECTION_DAYS), **pairs(1.0, days=1, first=SOLAR_CORRECTION_DAYS + 1)}, "pending": {}})
    record(engine, 11, raw={})
    assert {entry[:10] for entry in engine.analysis_db["solar_correction"]["pairs"]} == {(DAY - datetime.timedelta(days=SOLAR_CORRECTION_DAYS)).isoformat()}


def test_old_hours_are_forgotten() -> None:
    engine = engine_with({"source": "solcast", "pairs": {**pairs(0.8, days=2, first=SOLAR_CORRECTION_DAYS + 3), **pairs(0.8, days=2)}, "pending": {key(9, DAY - datetime.timedelta(days=5)): 2.0}})
    record(engine, 11, raw={})
    db = engine.analysis_db["solar_correction"]
    assert len(db["pairs"]) == 12 and db["pending"] == {}


def test_an_hour_left_out_for_a_reason_this_version_does_not_know_stays_left_out() -> None:
    data = clean_solar_correction({"source": "solcast", "pairs": {key(12): {"raw": 3.0, "meas": 0.4, "skip": "curtailed"}, key(13): {"raw": 3.0, "meas": 0.4, "skip": 7}}})
    assert data["pairs"] == {key(12): {"raw": 3.0, "meas": 0.4, "skip": "curtailed"}}
    assert solar_factor(data["pairs"], DAY)["excluded"] == {"curtailed": 1}
    assert clean_solar_correction({"pairs": {key(12): {"raw": 3.0, "meas": 0.4, "skip": ""}}})["pairs"] == {}


def test_an_old_backup_without_the_data_and_a_broken_one_load() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50, options=SOLAR_OPTIONS)
    for database in ({"hours": {}}, {"solar_correction": "broken"}, {"solar_correction": {"pairs": [1], "pending": "x", "source": 3}}):
        engine.load_analysis_db(database)
        assert engine.analysis_db["solar_correction"] == {"source": None, "pairs": {}, "pending": {}}


# --- the plan ---------------------------------------------------------------------------------------------------------------------


def plan_snapshot(settings: dict):
    """The snapshot of a plan job with a forecast integration (the measured hours count only for the source they were made for)."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50, settings)
    snap.solar_source = "solcast"
    return snap


def forecast_of(engine: BattMindEngine, settings: dict) -> dict:
    snap = hour_snapshot(3, raw={12: 2.0}, settings=settings)
    snap.now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    return result.value


def test_the_factor_is_applied_to_the_forecast_before_the_house_consumption_is_taken_off() -> None:
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    engine = engine_with(stored(0.8))
    # the house uses 0.6 kWh at noon: 2.0 kWh forecast is 1.4 kWh surplus, 2.0 x 0.8 = 1.6 is 1.0 (not 1.4 x 0.8)
    assert forecast_of(engine, {SWITCH: False})[noon][0] == pytest.approx(1.4)
    assert forecast_of(engine, {SWITCH: True})[noon][0] == pytest.approx(1.0)


def test_hours_measured_for_another_source_or_without_one_are_not_counted() -> None:
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    other = engine_with(stored(0.8, source="forecast_solar"))
    assert forecast_of(other, {SWITCH: True})[noon][0] == pytest.approx(1.4)  # the pairs are of another integration
    nameless = engine_with(stored(0.8, source=None))
    snap = hour_snapshot(3, raw={12: 2.0}, settings={SWITCH: True}, source=None)
    snap.now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    assert nameless.run_job(snap, nameless.solar_correction_factor).value == 1.0  # None is not the same source as None


def test_without_enough_measured_data_the_plan_is_as_without_the_switch() -> None:
    engine = engine_with(stored(0.8, days=3))
    assert forecast_of(engine, {SWITCH: True}) == forecast_of(engine, {SWITCH: False})


def test_with_the_switch_off_the_measurements_change_neither_the_forecast_nor_the_hash() -> None:
    plain, measured = engine_with(stored()), engine_with(stored(0.5))
    assert forecast_of(plain, {}) == forecast_of(measured, {})
    snap = plan_snapshot({})
    assert plain.run_job(snap, plain.plan_inputs_hash).value == measured.run_job(snap, measured.plan_inputs_hash).value


def test_the_plan_is_made_again_when_the_factor_changes_only_with_the_switch_on() -> None:
    snap = plan_snapshot({SWITCH: True})
    first, second = engine_with(stored(0.8)), engine_with(stored(1.2))
    assert first.run_job(snap, first.plan_inputs_hash).value != second.run_job(snap, second.plan_inputs_hash).value


def test_the_correction_is_published_and_taken_away_when_the_switch_is_turned_off() -> None:
    engine = engine_with(stored(0.8))
    never = engine_with(stored(0.8))
    assert "solar_correction" not in never.run_job(plan_snapshot({}), never.charge_if_needed, True).attributes["powerwall_action"]
    published = engine.run_job(plan_snapshot({SWITCH: True}), engine.charge_if_needed, True).attributes["powerwall_action"]["solar_correction"]
    assert published == {
        "factor": pytest.approx(0.8), "status": "ok", "capped": False, "days": 8, "hours": 48, "raw_kwh": pytest.approx(96.0),
        "measured_kwh": pytest.approx(76.8), "excluded": {}, "source": "solcast",
    }
    assert engine.run_job(plan_snapshot({}), engine.charge_if_needed, True).attributes["powerwall_action"]["solar_correction"] is None
    assert "solar_correction" not in engine.run_job(plan_snapshot({}), engine.charge_if_needed, True).attributes["powerwall_action"]


def test_the_what_if_replay_keeps_the_forecast_as_it_is() -> None:
    """The replay has no measurements of its own: the switch on must not change what it simulates."""
    replay = type("ReplayEngine", (ReplayInputs, BattMindEngine), {})(build_config(OPTIONS), "test", TEXTS)
    replay.analysis_db["solar_correction"] = stored(0.5)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50, {SWITCH: True})
    assert replay.run_job(snap, replay.solar_correction_factor).value == 1.0
    assert replay.run_job(snap, replay.solar_correction_hash).value is None
