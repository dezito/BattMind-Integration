"""Caution with the solar forecast (switch solar_forecast_caution, engine/solar_caution.py and utils/solar_caution.py).

Decided with the user: off by default, and then the plan is exactly as without it. On, the plan counts on less sun the further ahead it
is: Solcast's own low estimate per hour, or a fixed deduction for a forecast without one. It never deducts twice for the same thing
together with the correction with measured production, and it never reaches what is measured.
"""
from __future__ import annotations

import datetime
from copy import deepcopy
from zoneinfo import ZoneInfo

import pytest

from custom_components.battmind.const import SWITCH_SETTINGS, build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.whatif.replay import ReplayInputs
from custom_components.battmind.utils.solar_caution import (
    CAUTION_DEDUCTION,
    CAUTION_FULL_HOURS,
    caution_share,
    caution_weight,
    cautious_factor,
    cautious_net,
    long_factor,
)
from custom_components.battmind.utils.solar_correction import solar_factor

from .engine_helpers import DAY, OPTIONS, SOLAR_OPTIONS, TEXTS, TZ, _power_values_db, _solcast_rows, snapshot, started_engine
from .test_solar_correction import older_days, pairs, recent_days, stored

SWITCH = "solar_forecast_caution"
CORRECTION = "solar_forecast_correction"
NOW = datetime.datetime.combine(DAY, datetime.time(3, 30))
COPENHAGEN = ZoneInfo("Europe/Copenhagen")
NAN = float("nan")


def at(day: int, hour: int) -> datetime.datetime:
    return datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(hour))


# --- the rules --------------------------------------------------------------------------------------------------------------------


def test_the_figures_are_these() -> None:
    assert (CAUTION_FULL_HOURS, CAUTION_DEDUCTION) == (48.0, 0.4)  # chosen from a simulation: docs/how-it-works.md names them


def test_the_caution_grows_evenly_to_two_days_ahead() -> None:
    now = datetime.datetime(2026, 6, 10, 12)
    ahead = {hours: caution_weight(now, now + datetime.timedelta(hours=hours), COPENHAGEN) for hours in (-1, 0, 6, 24, 48, 90)}
    assert ahead == {-1: 0.0, 0: 0.0, 6: 0.125, 24: 0.5, 48: 1.0, 90: 1.0}


@pytest.mark.parametrize(("now", "hour", "real_hours"), [
    (datetime.datetime(2026, 3, 28, 20), datetime.datetime(2026, 3, 29, 20), 23),  # the spring day of 23 hours
    (datetime.datetime(2026, 10, 24, 20), datetime.datetime(2026, 10, 25, 20), 25),  # the autumn day of 25 hours
])
def test_the_hours_ahead_are_real_hours_when_the_clock_changes(now, hour, real_hours: int) -> None:
    assert caution_weight(now, hour, COPENHAGEN) == pytest.approx(real_hours / 48)
    assert caution_weight(now, hour, None) == pytest.approx(0.5)  # without a time zone the clock is used as it is


def test_the_low_estimate_counts_by_how_far_ahead_the_hour_is() -> None:
    assert [caution_share(2.0, 1.0, weight) for weight in (0.0, 0.5, 1.0)] == [1.0, 0.75, 0.5]
    assert caution_share(2.0, 0, 1.0) == 0.0  # an honest 0: the hour may be quite dark
    assert caution_share(2.0, 2.0, 1.0) == 1.0  # a sure hour


@pytest.mark.parametrize("low", [None, "", "1.0x", NAN, float("inf"), -0.1, 2.001, True, [1.0]])
def test_a_low_estimate_that_can_not_be_used_is_never_no_deduction(low) -> None:
    assert caution_share(2.0, low, 1.0) == pytest.approx(0.6)
    assert caution_share(2.0, low, 0.0) == 1.0


@pytest.mark.parametrize("estimate", [None, 0.0, -1.0, NAN])
def test_an_estimate_that_can_not_be_used_gives_the_fixed_deduction(estimate) -> None:
    assert caution_share(estimate, 0.5, 1.0) == pytest.approx(0.6)


def test_the_caution_is_on_the_production_and_the_house_takes_its_use_first() -> None:
    # 2 kWh surplus and 1 kWh for the house is 3 kWh of sun: 60 % of it is 1.8, and the house takes its 1 kWh first
    assert cautious_net(2.0, 1.0, 0.6) == pytest.approx(0.8)
    assert cautious_net(0.5, 0.8, 0.6) == pytest.approx(-0.02)  # 1.3 kWh of sun becomes 0.78: 0.02 short of the house's 0.8
    assert cautious_net(0.1, 0.7, 1.0) == 0.1 and cautious_net(0.0, 1.0, 1.0) == 0.0  # no deduction: exactly as it was


# --- together with the correction with measured production ------------------------------------------------------------------------


def test_a_forecast_that_is_always_too_high_is_corrected_and_then_taken_with_caution() -> None:
    correction = solar_factor(pairs(0.7, days=14), DAY)
    factor = long_factor(correction)
    assert correction["factor"] == factor == pytest.approx(0.7)
    assert cautious_factor(factor, factor, 0.6) == pytest.approx(0.42)  # the low estimate is too high by as much


def test_a_grey_spell_is_not_deducted_twice_only_the_larger_deduction_counts() -> None:
    correction = solar_factor({**older_days(1.0, days=10), **recent_days(0.5)}, DAY)
    assert correction["basis"] == "recent"
    usual, lately = long_factor(correction), correction["factor"]
    assert usual == pytest.approx(correction["measured_kwh"] / correction["raw_kwh"]) and lately == pytest.approx(0.5) and usual > 0.8
    assert cautious_factor(lately, usual, 0.9) == lately  # the last days already took off more
    assert cautious_factor(lately, usual, 0.4) == pytest.approx(usual * 0.4)  # not lately x 0.4
    assert usual * 0.4 > lately * 0.4


@pytest.mark.parametrize("correction", [None, {}, solar_factor(pairs(0.5, days=2), DAY)])
def test_without_a_correction_only_the_caution_counts(correction) -> None:
    assert long_factor(correction) == 1.0


def test_the_caution_never_gives_more_sun_than_without_it() -> None:
    for usual, lately in ((1.3, 1.3), (1.3, 0.9), (0.6, 0.6), (1.0, 0.5)):
        for share in (0.0, 0.3, 1.0):
            assert cautious_factor(lately, usual, share) <= lately


# --- the plan ---------------------------------------------------------------------------------------------------------------------


def solar_snapshot(settings: dict | None = None, rows: dict | None = None, level: float = 50):
    snap = snapshot(NOW, level, {"optimizer_control": True, **(settings or {})})
    snap.entity_states["sensor.solar"] = "0"
    snap.solar_source = "solcast"
    snap.forecast_dict = {
        "hourly": [], "daily": [{"datetime": at(day, 0).isoformat(), "condition": "sunny"} for day in range(8)],
    }
    snap.solcast = _solcast_rows() if rows is None else rows
    return snap


def solar_engine(db: dict | None = None, **options) -> BattMindEngine:
    engine = started_engine(NOW, 50, options={**SOLAR_OPTIONS, **options})
    if db is not None:
        engine.analysis_db["solar_correction"] = db
    return engine


def prediction(settings: dict | None = None, rows: dict | None = None, engine: BattMindEngine | None = None) -> dict:
    engine = engine or solar_engine()
    result = engine.run_job(solar_snapshot(settings, rows), engine.local_energy_prediction)
    assert result.error is None, result.error
    return deepcopy(engine.solar_prediction_db)


def planned(engine: BattMindEngine, settings: dict | None = None, rows: dict | None = None, level: float = 50, hourly: list | None = None, meter: str = "650"):
    """meter: the state of the house consumption sensor."""
    snap = solar_snapshot(settings, rows, level)
    snap.forecast_dict["hourly"] = hourly or []
    snap.entity_states["sensor.consumption"] = meter
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return result


def one_day(day: int, sun: dict[int, tuple], first: datetime.date = DAY) -> dict:
    """The rows of one day, every hour with a value: {hour: (estimate, low estimate)}, the others 0."""
    date = first + datetime.timedelta(days=day)
    return {"sensor.solcast_today": [
        {"period_start": datetime.datetime.combine(date, datetime.time(hour), tzinfo=TZ), "pv_estimate": kwh, "pv_estimate10": low}
        for hour in range(24) for kwh, low in (sun.get(hour, (0.0, 0.0)),)
    ]}


def changed(rows: dict, change) -> dict:
    """The rows with change(row) done to each."""
    for day_rows in rows.values():
        for row in day_rows:
            change(row)
    return rows


def without_low(row: dict) -> None:
    row.pop("pv_estimate10", None)


def test_the_switch_is_off_by_default_and_then_the_low_estimate_changes_nothing() -> None:
    assert SWITCH_SETTINGS[SWITCH]["default"] is False
    plain = changed(_solcast_rows(), without_low)
    off, never = solar_engine(), solar_engine()
    first, second = planned(off, {SWITCH: False}), planned(never, rows=plain)
    assert off.plan == never.plan and off.solar_prediction_db == never.solar_prediction_db and first.states == second.states
    assert all("total_normal" not in day for day in off.solar_prediction_db.values())
    assert "solar_caution" not in first.attributes["powerwall_action"]


def test_on_the_plan_counts_on_less_the_further_ahead() -> None:
    off, on = prediction(), prediction({SWITCH: True})
    # the low estimate of these rows is 70 % of the estimate; the house uses 0.6 kWh
    shares = []
    for day in range(3):
        sun, cautious = off[day]["total"][12] + 0.6, on[day]["total"][12] + 0.6
        shares.append(cautious / sun)
        assert on[day]["total_normal"] == off[day]["total"]
        assert on[day]["known_hours"] == off[day]["known_hours"] and len(on[day]["total"]) == len(off[day]["total"])
        assert all(low <= normal for low, normal in zip(on[day]["total"], off[day]["total"]))
    assert shares == pytest.approx([1 - 8.5 / 48 * 0.3, 1 - 32.5 / 48 * 0.3, 0.7], abs=0.03)


def test_every_other_figure_of_the_prediction_is_without_the_caution() -> None:
    """The analysis measures how good the forecast is from these, not how cautious the plan was."""
    off, on = prediction(), prediction({SWITCH: True})
    for day, figures in off.items():
        for name in ("total_sell", "total_database", "total_database_sell", "total_forecast", "total_forecast_sell"):
            assert on[day][name] == figures[name], (day, name)


def test_a_forecast_without_a_low_estimate_gets_the_fixed_deduction() -> None:
    rows = changed(_solcast_rows(), without_low)
    off, on = prediction(rows=rows), prediction({SWITCH: True}, rows=rows)
    assert on[2]["total"][12] + 0.6 == pytest.approx((off[2]["total"][12] + 0.6) * 0.6, abs=0.11)


@pytest.mark.parametrize("low", [None, NAN, -1.0, 99.0, "unknown"])
def test_one_broken_low_estimate_changes_only_its_own_hour_and_never_drops_it(low) -> None:
    rows = _solcast_rows()
    rows["sensor.solcast_day_3"][12]["pv_estimate10"] = low
    good, broken = prediction({SWITCH: True}), prediction({SWITCH: True}, rows=rows)
    assert broken[2]["known_hours"] == good[2]["known_hours"]
    assert broken[2]["total"][12] < good[2]["total"][12]  # 40 % off and not 30 %: never read as no deduction
    assert broken[2]["total"][:12] + broken[2]["total"][13:] == good[2]["total"][:12] + good[2]["total"][13:]


# --- an hour whose whole surplus the caution takes: the sun still covers a part of the house ---------------------------------------


def house_engine(kw: float = 0.8, rows: int = 10) -> BattMindEngine:
    """An engine whose house has used `kw` in every hour."""
    engine = solar_engine()
    for hour in engine.power_values_db:
        engine.power_values_db[hour]["power_consumption_without_all_exclusion"] = [[at(-day - 1, hour) + datetime.timedelta(minutes=59), kw * 1000.0] for day in range(rows)]
    return engine


def noon_of_plan(engine: BattMindEngine, sun: tuple, settings: dict | None = None, day: int = 2, **more) -> dict:
    """What the plan counts on at 12:00: its forecast of the house, and the use and the sun of the optimiser's hour."""
    seen = {}
    optimise = engine.shadow_optimize

    def watched(hours, *args, **kwargs):
        seen.setdefault("hour", next((hour for hour in hours if hour.timestamp == at(day, 12)), None))
        return optimise(hours, *args, **kwargs)

    engine.shadow_optimize = watched
    try:
        planned(engine, {SWITCH: True, **(settings or {})}, one_day(day, {12: sun}), **more)
    finally:
        del engine.shadow_optimize
    return {"house": engine.plan[day]["hour_cost_prediction"][engine.forecast_type][12], "use": seen["hour"].consumption, "sun": seen["hour"].solar}


def test_an_hour_the_caution_leaves_without_a_surplus_still_has_the_sun_it_counts_on() -> None:
    """1.3 kWh of sun and 0.8 for the house: 60 % of the sun is 0.78, so 0.02 is left for the battery or the grid, not 0.8."""
    seen = noon_of_plan(house_engine(), (1.3, None))
    assert seen["sun"] == 0.0 and seen["use"] == pytest.approx(0.02)
    assert seen["house"]["kwh"] == pytest.approx(0.02) and seen["house"]["percentage"] == pytest.approx(0.2)  # the rules (10 kWh battery)
    assert seen["house"]["gross_kwh"] == pytest.approx(0.8) and seen["house"]["gross_percentage"] == pytest.approx(8.0)  # storm, no sun
    assert seen["house"]["cost"] == pytest.approx(seen["house"]["price"] * 0.02)


def test_the_use_grows_evenly_as_the_cautious_sun_gets_smaller() -> None:
    """No jump from 0 to the whole use where the surplus becomes 0 (60 % of the sun against 0.8 kWh for the house)."""
    uses = [noon_of_plan(house_engine(), (sun, None))["use"] for sun in (1.5, 1.4, 1.35, 1.33, 1.3, 1.2, 1.0, 0.9)]
    assert uses == pytest.approx([0.0, 0.0, 0.0, 0.002, 0.02, 0.08, 0.2, 0.26])


def test_with_the_switch_off_the_hour_is_counted_as_before() -> None:
    off = {SWITCH: False}
    sunny = noon_of_plan(house_engine(), (1.3, None), off)
    assert (sunny["use"], sunny["sun"]) == (0.0, 0.5) and sunny["house"]["kwh"] == pytest.approx(0.8) and "gross_kwh" not in sunny["house"]
    # (older behaviour, the same with the switch on: production just under the house's use counts as no sun at all)
    for settings in (off, {SWITCH: True}):
        assert noon_of_plan(house_engine(), (0.79, None), settings)["use"] == pytest.approx(0.8)


def test_the_extra_consumption_of_such_an_hour_is_added_to_what_the_sun_leaves() -> None:
    extra = {"extra_consumption_kw": 1.0, "extra_consumption_start": at(2, 12), "extra_consumption_end": at(2, 13)}
    seen = noon_of_plan(house_engine(), (1.3, None), extra)
    assert seen["use"] == pytest.approx(1.02) and seen["house"]["gross_kwh"] == pytest.approx(1.8)


def test_the_earlier_days_count_in_what_the_sun_leaves() -> None:
    """The forecast counts 75 % and the weather history 25 %: (1.3 x 0.6 - 0.8) x 0.75 + ((0.3 + 0.8) x 0.6 - 0.8) x 0.25 = -0.05."""
    engine = house_engine()
    weather_history(engine, 300.0)
    hourly = [{"datetime": at(2, 12).isoformat(), "condition": "sunny"}]
    assert noon_of_plan(engine, (1.3, None), hourly=hourly)["use"] == pytest.approx(0.05)


def test_the_hour_going_on_has_no_deduction() -> None:
    engine = house_engine()
    snap = solar_snapshot({SWITCH: True}, one_day(0, {12: (1.3, 0.0), 13: (30.0, 0.0)}))
    snap.now = at(0, 12) + datetime.timedelta(minutes=30)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    figures = engine.solar_prediction_db[0]
    assert figures["total"][12] == figures["total_normal"][12] == 0.2 and figures["house_left"][12] is None
    assert figures["total"][13] == pytest.approx(28.9, abs=0.051) and figures["total_normal"][13] == 29.2  # half an hour ahead: 1/96 off


def test_a_reserve_counts_what_the_sun_leaves_and_an_hour_it_covers_is_not_an_unknown_one() -> None:
    """The larger reserve adds up the house's use of the next 12 hours: 0.8 kWh in each, but at 12:00 (8.5 hours ahead, a low estimate
    of 0: 82.3 % of the sun) the cautious sun leaves a part of it."""
    need = {}
    for sun in ((0.0, 0.0), (0.9, 0.0), (0.996, 0.0)):
        engine = house_engine()
        planned(engine, {SWITCH: True, "forecast_error_reserve": True}, one_day(0, {12: sun}))
        assert engine.reserve_state["complete"] is True
        need[sun[0]] = engine.reserve_state["need_kwh"]
    assert need[0.0] - need[0.9] == pytest.approx(0.9 * (1 - 8.5 / 48), abs=0.001)
    assert need[0.0] - need[0.996] == pytest.approx(0.8, abs=0.001)  # 0.82 kWh of sun: the whole hour, with a surplus that rounds to 0


def test_the_accuracy_of_the_consumption_forecast_is_of_the_whole_use() -> None:
    """A plan that could not be made again can still hold an hour the caution took the surplus of."""
    engine = house_engine()
    noon_of_plan(engine, (1.3, None))
    snap = solar_snapshot({SWITCH: True})
    snap.now = at(2, 12) + datetime.timedelta(minutes=59)
    engine.plan = {0: engine.plan[2]}
    assert engine.run_job(snap, engine._analysis_record_hour, at(2, 12)).error is None
    assert engine.analysis_db["hours"][at(2, 12).strftime("%Y-%m-%dT%H")]["pred"][engine.forecast_type] == pytest.approx(0.8)


@pytest.mark.parametrize(("saturday", "real_hours", "known"), [(datetime.date(2026, 3, 28), 15, 23), (datetime.date(2026, 10, 24), 17, 24)])
def test_the_skipped_and_the_repeated_hour_keep_their_place_in_the_prediction(saturday, real_hours: int, known: int) -> None:
    """From 20:00 to the noon after the clock changed is 15 or 17 real hours: 30 kWh of sun less 40 % x those hours / 48, less the
    house. The skipped hour has no row and is a 0 in its place, of the repeated hour the first row counts."""
    now = datetime.datetime.combine(saturday, datetime.time(20))
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    midnight = datetime.datetime.combine(saturday + datetime.timedelta(days=1), datetime.time(0), tzinfo=TZ).astimezone(datetime.UTC)
    rows, seen = [], 0
    for step in range(known if known == 23 else 25):
        start = midnight + datetime.timedelta(hours=step)
        local = start.astimezone(TZ)
        seen += local.hour == 2
        rows.append({"period_start": start.isoformat(), "pv_estimate": 30.0 if local.hour == 12 else {1: 10.0, 2: 20.0}[seen] if local.hour == 2 else 0.0})
    snap = snapshot(now, 50, {SWITCH: True})
    snap.solcast = {"sensor.solcast_today": rows}
    assert engine.run_job(snap, engine.local_energy_prediction).error is None
    figures = engine.solar_prediction_db[1]
    house = 0.6
    assert len(figures["total"]) == len(figures["total_normal"]) == len(figures["house_left"]) == 24 and figures["known_hours"] == known
    assert figures["total_normal"][12] == 29.4 and figures["total"][12] == pytest.approx(30 * (1 - 0.4 * real_hours / 48) - house, abs=0.051)
    if known == 23:
        assert figures["total"][2] == figures["total_normal"][2] == 0.0 and figures["house_left"][2] is None
    else:
        assert figures["total_normal"][2] == 9.4 and figures["total"][2] == pytest.approx(10 * (1 - 0.4 * 6 / 48) - house, abs=0.051)


def weather_history(engine: BattMindEngine, watts: float = 2000.0) -> None:
    score = engine.forecast_score({"condition": "sunny"})
    engine.solar_available_db[12][score] = [[at(-day - 1, 12), watts] for day in range(10)]


def test_the_earlier_days_with_the_same_weather_get_the_caution_too() -> None:
    """Otherwise a quarter of the surplus two days ahead would not be cautious, and an hour only they know not at all."""
    hourly = [{"datetime": at(day, 12).isoformat(), "condition": "sunny"} for day in range(3)]
    for rows in (_solcast_rows(), {}):
        found = {}
        for on in (False, True):
            engine = solar_engine()
            weather_history(engine)
            snap = solar_snapshot({SWITCH: on}, rows)
            snap.forecast_dict["hourly"] = hourly
            assert engine.run_job(snap, engine.local_energy_prediction).error is None
            found[on] = deepcopy(engine.solar_prediction_db[2])
        assert found[True]["total_normal"] == found[False]["total"] and found[True]["total_database"] == found[False]["total_database"]
        assert found[True]["total"][12] < found[False]["total"][12]
        if not rows:  # (2.0 kWh surplus + 0.6 for the house) x 60 % - 0.6
            assert found[False]["total"][12] == pytest.approx(2.0) and found[True]["total"][12] == pytest.approx(1.0, abs=0.051)


def test_the_correction_and_the_caution_together_in_the_plans_forecast() -> None:
    """10 kWh of sun at noon two days ahead, 7 in the low estimate, 0.6 for the house."""
    def noon(db: dict, settings: dict) -> float:
        return prediction(settings, one_day(2, {12: (10.0, 7.0)}), solar_engine(db))[2]["total"][12]

    both = {SWITCH: True, CORRECTION: True}
    biased = stored(0.8, days=12)
    assert noon(biased, {}) == 9.4 and noon(biased, {CORRECTION: True}) == 7.4
    assert noon(biased, both) == 5.0  # 10 x 0.8 x 0.7 - 0.6
    assert noon(biased, {SWITCH: True}) == 6.4  # the correction is off: only the caution
    grey = {**stored(), "pairs": {**older_days(1.0, days=10), **recent_days(0.5)}}
    assert noon(grey, {CORRECTION: True}) == noon(grey, both) == 4.4  # the last days already took off more: 10 x 0.5 - 0.6


def test_the_switch_never_reaches_what_is_measured() -> None:
    """The next hour's forecast is stored as the integration gives it, and the plan against actual of the analysis keeps the
    forecast without the caution: the switch can't teach the integration that the forecast was wrong."""
    found = {}
    for on in (False, True):
        engine = solar_engine(stored(0.8))
        planned(engine, {SWITCH: on, CORRECTION: True})
        snap = solar_snapshot({SWITCH: on, CORRECTION: True})
        snap.now = at(0, 11) + datetime.timedelta(minutes=59)
        assert engine.run_job(snap, engine.solar_correction_record, at(0, 11)).error is None
        assert engine.run_job(solar_snapshot({SWITCH: on, CORRECTION: True}), engine._analysis_record_plan, at(1, 0).date()).error is None
        found[on] = (deepcopy(engine.analysis_db["solar_correction"]), deepcopy(engine.analysis_db["plans"]))
    assert found[True][0] == found[False][0] and found[True][0]["pending"]
    solar = [{day: entry.get("solar") for day, entry in found[on][1].items()} for on in (False, True)]
    assert solar[0] == solar[1] and any(solar[0].values())


def test_turning_the_switch_makes_the_plan_again() -> None:
    engine = solar_engine()
    hashes = [engine.run_job(solar_snapshot({SWITCH: on}), engine.plan_inputs_hash).value for on in (False, True)]
    assert hashes[0] != hashes[1]


@pytest.mark.parametrize("optimizer", [True, False])
def test_the_plan_buys_more_from_the_grid_before_the_sun(optimizer: bool) -> None:
    """The cautious direction, with half the sun (the evening can use all of it) and a sell price well under the buy price."""
    def cheap_sale(snap):
        prices = deepcopy(snap.price_data["attributes"]["sensor.price"])
        for name in ("raw_today", "raw_tomorrow", "forecast"):
            for row in prices[name]:
                row["price"] = round(row["price"] * 0.3, 3)
        snap.price_data["attributes"]["sensor.sell"] = prices
        return snap

    bought = {}
    for on in (False, True):
        engine = BattMindEngine(build_config({**OPTIONS, **SOLAR_OPTIONS, "energidataservice_sell_entity_id": "sensor.sell"}), "test", TEXTS)
        assert engine.run_job(cheap_sale(snapshot(NOW, 20)), engine.startup, {"power_values": _power_values_db()}).error is None
        rows = changed(_solcast_rows(), lambda row: row.update({name: row[name] * 0.5 for name in ("pv_estimate", "pv_estimate10")}))
        result = engine.run_job(cheap_sale(solar_snapshot({SWITCH: on, "optimizer_control": optimizer}, rows, 20)), engine.charge_if_needed, True)
        assert result.error is None, result.error
        bought[on] = sum(row["kWh"] for timestamp, row in engine.charge_hours.items() if isinstance(timestamp, datetime.datetime))
    assert bought[True] > bought[False] + 1.0


def test_without_a_solar_forecast_a_switch_left_on_does_nothing() -> None:
    engine = solar_engine(forecast_entity_id="")
    weather_history(engine)
    found = prediction({SWITCH: True}, rows={}, engine=engine)
    assert all("total_normal" not in day for day in found.values())
    assert "solar_caution" not in planned(engine, {SWITCH: True}, rows={}).attributes["powerwall_action"]


def test_the_what_if_replay_knows_the_sun_and_is_never_cautious() -> None:
    replay = type("ReplayEngine", (ReplayInputs, BattMindEngine), {})(build_config({**OPTIONS, **SOLAR_OPTIONS}), "test", TEXTS)
    assert replay.run_job(solar_snapshot({SWITCH: True}), replay.solar_caution_on).value is False


# --- what is shown ----------------------------------------------------------------------------------------------------------------


def test_the_deduction_is_published_while_the_switch_is_on_and_then_taken_away() -> None:
    engine = solar_engine()
    settings = {SWITCH: True, "solar_charging": True}
    shown = planned(engine, settings).attributes["powerwall_action"]["solar_caution"]
    figures = engine.solar_prediction_db
    assert [row["date"] for row in shown["days"]] == [(DAY + datetime.timedelta(days=day)).isoformat() for day in range(len(shown["days"]))]
    tomorrow = shown["days"][1]
    assert tomorrow["normal_kwh"] == round(sum(figures[1]["total_normal"]), 1) > tomorrow["kwh"] == round(sum(figures[1]["total"]), 1) > 0
    danish = f"* **I morgen:** {tomorrow['normal_kwh']:.1f} kWh soloverskud i prognosen, planen regner med {tomorrow['kwh']:.1f} kWh"
    assert shown["text"].splitlines()[1] == danish
    assert planned(engine, {"solar_charging": True}).attributes["powerwall_action"]["solar_caution"] is None
    assert "solar_caution" not in planned(engine, {"solar_charging": True}).attributes["powerwall_action"]


AWAY = "unavailable"
NOON = {12: (30.0, 20.0)}  # two days ahead: 29.4 kWh of surplus after 0.6 for the house, 19.4 with the caution


def test_turned_off_while_the_consumption_sensor_is_away_the_plan_goes_back_at_once() -> None:
    """The surplus can't be calculated then and the last one is kept: it must not stay the cautious one."""
    engine = solar_engine()
    planned(engine, {SWITCH: True}, one_day(2, NOON))
    assert engine.plan[2]["solar_kwh_prediction"][12] == 19.4
    planned(engine, {SWITCH: True}, one_day(2, NOON), meter=AWAY)
    assert engine.plan[2]["solar_kwh_prediction"][12] == 19.4  # kept while the switch is on
    shown = planned(engine, {}, one_day(2, NOON), meter=AWAY).attributes["powerwall_action"]
    assert engine.plan[2]["solar_kwh_prediction"][12] == 29.4 and shown["solar_caution"] is None
    assert all("total_normal" not in day and "house_left" not in day for day in engine.solar_prediction_db.values())


def test_turned_on_while_the_consumption_sensor_is_away_it_says_that_it_can_not_be_calculated() -> None:
    unknown = TEXTS["ui.solar_caution.unknown"]
    engine = solar_engine()
    planned(engine, {}, one_day(2, NOON))
    shown = planned(engine, {SWITCH: True}, one_day(2, NOON), meter=AWAY).attributes["powerwall_action"]["solar_caution"]
    assert shown["days"] == [] and shown["text"] == unknown and engine.plan[2]["solar_kwh_prediction"][12] == 29.4
    restarted = solar_engine()  # no prediction at all yet
    shown = planned(restarted, {SWITCH: True}, one_day(2, NOON), meter=AWAY).attributes["powerwall_action"]["solar_caution"]
    assert shown["days"] == [] and shown["text"] == unknown
    shown = planned(restarted, {SWITCH: True}, one_day(2, NOON)).attributes["powerwall_action"]["solar_caution"]  # the sensor is back
    assert [(row["normal_kwh"], row["kwh"]) for row in shown["days"]] == [(29.4, 19.4)]
    without_rows = planned(solar_engine(), {SWITCH: True}, {}).attributes["powerwall_action"]["solar_caution"]
    assert without_rows["text"] == unknown  # the forecast integration gives nothing: not "no sun"


def test_the_figures_are_after_the_extra_consumption_like_the_plans() -> None:
    """An extra of 5 kW at noon takes the sun first: 29.4 - 5 and 19.4 - 5."""
    engine = solar_engine()
    extra = {"extra_consumption_kw": 5.0, "extra_consumption_start": at(2, 12), "extra_consumption_end": at(2, 13)}
    shown = planned(engine, {SWITCH: True, **extra}, one_day(2, NOON)).attributes["powerwall_action"]["solar_caution"]
    assert [(row["normal_kwh"], row["kwh"]) for row in shown["days"]] == [(24.4, 14.4)]
    assert sum(engine.plan[2]["solar_kwh_prediction"]) == pytest.approx(14.4)


def test_a_day_whose_sun_the_caution_takes_all_of_is_still_told() -> None:
    """Tomorrow 1.1 kWh of sun and 0.6 for the house, a low estimate of 0: nothing is left of the 0.5 kWh surplus."""
    engine = solar_engine()
    rows = one_day(1, {12: (1.1, 0.0)})
    planned(engine, {SWITCH: True}, rows)
    assert "I morgen: solprognosen giver cirka 0.5 kWh overskud, men af forsigtighed regner planen ikke med noget af det." in engine.last_overview
    planned(engine, {}, rows)
    assert "solen giver cirka 0.5 kWh" in engine.last_overview and "forsigtighed" not in engine.last_overview


def test_without_solar_charging_or_without_any_sun_no_figures_are_claimed() -> None:
    assert "solar_caution" not in planned(solar_engine(), {SWITCH: True, "solar_charging": False}).attributes["powerwall_action"]
    dark = changed(_solcast_rows(), lambda row: row.update(pv_estimate=0.0, pv_estimate10=0.0))
    shown = planned(solar_engine(), {SWITCH: True, "solar_charging": True}, dark).attributes["powerwall_action"]["solar_caution"]
    assert shown["days"] == [] and shown["text"] == TEXTS["ui.solar_caution.none"]


def test_the_overview_says_how_much_less_the_plan_counts_on() -> None:
    lines = {}
    for on in (False, True):
        engine = solar_engine()
        planned(engine, {SWITCH: on, "solar_charging": True})
        result = engine.run_job(solar_snapshot({SWITCH: on, "solar_charging": True}), engine._solar_day_lines, engine.plan, [0, 1])
        assert result.error is None, result.error
        lines[on] = "\n".join(result.value)
    taken = round(sum(engine.solar_prediction_db[1]["total_normal"]), 1) - round(sum(engine.solar_prediction_db[1]["total"]), 1)
    assert f"Af forsigtighed regner planen med cirka {taken:.1f} kWh mindre" in lines[True]
    assert "Af forsigtighed" not in lines[False]


def test_a_failure_in_the_text_never_takes_the_plan_away(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = solar_engine()

    def broken() -> dict:
        raise ValueError("no text")

    monkeypatch.setattr(engine, "solar_caution_summary", broken)
    result = planned(engine, {SWITCH: True, "solar_charging": True})
    assert engine.plan and "solar_caution" not in result.attributes["powerwall_action"]
