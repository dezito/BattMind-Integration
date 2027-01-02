"""The solar forecast corrected with the production that was measured (switch solar_forecast_correction).

Decided with the user: on by default (with the switch off the plan is exactly as before; the measuring always runs, the switch only decides if the
plan counts on it). The measured production of an hour is compared with the RAW forecast of the integration for that hour, taken
before the hour started. The factor multiplies the integration's forecast before the house consumption is taken off; it never
touches the stored raw value, the weather history or the dashboard's own chart. Only an hour whose solar sensor was lost is left out
(the user removed the rules for a sell price of 0 or below and for a full battery: with them the power is just sold, the sun is not
cut, so those hours count as they are). A system that limits its export says so in the setup (option solar_export_limited): then
the hours with a full battery, blocked solar charging, a stopped or force selling battery, and the hours that can't be judged, are
left out too.
"""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.whatif.replay import ReplayInputs
from custom_components.battmind.utils import solar_forecast
from custom_components.battmind.utils.solar_correction import (
    SOLAR_CORRECTION_DAYS,
    SOLAR_CORRECTION_HIGH,
    SOLAR_CORRECTION_LOW,
    SOLAR_CORRECTION_MIN_HOUR_KWH,
    SOLAR_CORRECTION_READING,
    SOLAR_RECENT_DAYS,
    SOLAR_RECENT_MARGIN,
    SOLAR_RECENT_MIN_DAYS,
    SOLAR_RECENT_MIN_HOURS,
    SOLAR_RECENT_MIN_KWH,
    clean_solar_correction,
    skip_reason,
    solar_factor,
)

from .test_analysis import _buffers
from .engine_helpers import DAY, OPTIONS, SOLAR_OPTIONS, TEXTS, TZ, snapshot, started_engine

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


def engine_with(db: dict | None = None, limited: bool = False) -> BattMindEngine:
    """limited: the setup says that the system limits its export (option solar_export_limited)."""
    options = {**SOLAR_OPTIONS, "solar_export_limited": limited}
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50, options=options)
    if db is not None:
        engine.analysis_db["solar_correction"] = db
    return engine


def measured(entry: dict) -> dict:
    """A stored hour without its mark of what could have cut the sun (these snapshots have no battery level to judge it)."""
    return {name: value for name, value in entry.items() if name != "limit"}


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
    assert result["days"] == 8 and result["measured_kwh"] == pytest.approx(7 * 12.0 + 3.0) and result["raw_kwh"] == pytest.approx(7 * 12.0 + 6.0)


# --- the recent factor: a grey spell is counted on at once, a sunny one is not ------------------------------------------------------

LAST = SOLAR_RECENT_DAYS - 1  # the days before today inside the recent window (today has no pairs in these helpers)


def recent_days(ratio: float, **kwargs) -> dict:
    """The three closed days before today, which are inside the recent window."""
    return pairs(ratio, days=LAST, **kwargs)


def older_days(ratio: float, days: int = 6) -> dict:
    """Days in the 14 day window but outside the recent one."""
    return pairs(ratio, days=days, first=SOLAR_RECENT_DAYS)


def test_a_grey_spell_lowers_the_factor_below_what_the_14_days_say() -> None:
    """The 14 days gave a good deal more, the last days only 0.3: the plan counts on what the last days gave."""
    result = solar_factor({**recent_days(0.3), **older_days(1.0)}, DAY)
    assert result["basis"] == "recent" and result["factor"] == pytest.approx(0.3) and result["capped"] is False
    assert result["recent"] == {
        "factor": pytest.approx(0.3), "status": "ok", "capped": False, "days": LAST, "hours": 18, "raw_kwh": pytest.approx(36.0), "measured_kwh": pytest.approx(10.8),
    }
    assert result["status"] == "ok" and result["days"] == LAST + 6  # the 14 day figures stay those of the 14 days
    assert solar_factor({**recent_days(1.0), **older_days(1.0)}, DAY)["factor"] == pytest.approx(1.0)


def test_a_sunny_spell_never_raises_the_factor_above_the_14_days() -> None:
    result = solar_factor({**recent_days(1.4), **older_days(0.6)}, DAY)
    expected = (LAST * 6 * 2.0 * 1.4 + 6 * 6 * 2.0 * 0.6) / ((LAST + 6) * 6 * 2.0)  # what the 14 days say, the sunny days included
    assert result["basis"] == "long" and result["recent"]["factor"] > result["factor"] and result["factor"] == pytest.approx(expected, abs=0.001)


def test_the_recent_days_are_today_and_the_three_before() -> None:
    assert solar_factor({**recent_days(0.4), **older_days(1.0)}, DAY)["recent"]["factor"] == pytest.approx(0.4)
    one_more = {**pairs(0.4, days=LAST + 1), **older_days(1.0, days=5)}  # the 4th day before today is outside the window: it is not counted
    result = solar_factor(one_more, DAY)["recent"]
    assert result["days"] == LAST and result["factor"] == pytest.approx(0.4)
    today = {key(hour): {"raw": 2.0, "meas": 0.0} for hour in range(9, 15)}  # today counts
    assert solar_factor({**recent_days(1.0), **today}, DAY)["recent"]["days"] == SOLAR_RECENT_DAYS


@pytest.mark.parametrize(
    "recent",
    [pairs(0.1, days=2), pairs(0.1, days=LAST, hours=range(9, 10)), pairs(0.1, days=LAST, raw=0.1)],
    ids=["days", "hours", "kwh"],
)
def test_too_little_recent_data_leaves_the_14_day_factor_as_it_is(recent: dict) -> None:
    result = solar_factor({**recent, **older_days(0.9)}, DAY)
    assert result["recent"]["status"] == "too_little" and result["recent"]["factor"] == 1.0
    assert result["basis"] == "long" and result["factor"] > 0.5


def test_the_recent_factor_never_works_alone_under_7_days_there_is_no_correction() -> None:
    """User decision from the 14 days stays: under 7 days of data the factor is exactly 1.0 (the recent figures are only shown)."""
    result = solar_factor(pairs(0.4, days=LAST), DAY)
    assert result["status"] == "too_little" and result["basis"] == "long" and result["factor"] == 1.0
    assert result["recent"]["status"] == "ok" and result["recent"]["factor"] == pytest.approx(0.4)


def test_the_recent_factor_leaves_out_the_hours_the_14_days_leave_out() -> None:
    data = {**recent_days(0.5), key(15, DAY - datetime.timedelta(days=1)): {"raw": 2.0, "meas": 0.0, "skip": "gap"}}
    result = solar_factor(data, DAY)
    assert result["recent"]["factor"] == pytest.approx(0.5) and result["recent"]["hours"] == 18


def test_the_limits_are_these_figures() -> None:
    """Pinned as numbers, not through the constants (user decisions)."""
    assert (SOLAR_CORRECTION_LOW, SOLAR_CORRECTION_HIGH, SOLAR_CORRECTION_MIN_HOUR_KWH) == (0.25, 1.5, 0.1)
    assert SOLAR_RECENT_DAYS == 4 and SOLAR_RECENT_MARGIN == 0.9
    assert (SOLAR_RECENT_MIN_DAYS, SOLAR_RECENT_MIN_HOURS, SOLAR_RECENT_MIN_KWH) == (3, 8, 3.0)


def test_the_recent_factor_must_be_clearly_lower_before_it_counts() -> None:
    """A forecast that is right on average gives a 4 day ratio that swings around the 14 day one: that is no grey spell."""
    older = older_days(1.0)
    # the recent days are part of the 14 days: with 3 recent and 6 older days the 14 day factor is (6 + 3 x r) / 9
    just_over = solar_factor({**recent_days(0.87), **older}, DAY)  # 0.87 is 0.909 of 0.957: not clearly lower
    assert just_over["basis"] == "long" and just_over["recent"]["factor"] < just_over["factor"]
    just_under = solar_factor({**recent_days(0.84), **older}, DAY)  # 0.84 is 0.887 of 0.947: clearly lower
    assert just_under["basis"] == "recent" and just_under["factor"] == pytest.approx(0.84)
    assert solar_factor({**recent_days(0.95), **older}, DAY)["basis"] == "long"


def test_the_published_cap_belongs_to_the_factor_in_use() -> None:
    floor = solar_factor({**recent_days(0.05), **older_days(1.0)}, DAY)
    assert floor["basis"] == "recent" and floor["factor"] == pytest.approx(SOLAR_CORRECTION_LOW) and floor["capped"] is True
    # the 14 days are above the top limit, the recent days are not: the factor in use is not capped
    top = solar_factor({**recent_days(0.5), **older_days(4.0)}, DAY)
    assert top["basis"] == "recent" and top["factor"] == pytest.approx(0.5) and top["capped"] is False
    assert solar_factor({**recent_days(4.0), **older_days(4.0)}, DAY)["capped"] is True


@pytest.mark.parametrize(
    ("hours_per_day", "status"),
    [((3, 3, 2), "ok"), ((3, 3, 1), "too_little"), ((6, 6), "too_little"), ((6, 6, 1), "ok"), ((1, 1, 1), "too_little")],
    ids=["8 hours", "7 hours", "2 days", "3 days", "3 hours"],
)
def test_the_recent_minimums_are_3_days_and_8_hours(hours_per_day: tuple, status: str) -> None:
    recent = {
        key(hour, DAY - datetime.timedelta(days=day)): {"raw": 2.0, "meas": 0.2}
        for day, count in enumerate(hours_per_day, start=1) for hour in range(9, 9 + count)
    }
    assert solar_factor({**recent, **older_days(1.0)}, DAY)["recent"]["status"] == status


def test_with_the_export_limit_option_the_recent_factor_leaves_out_the_marked_hours_too() -> None:
    marked = {k: {**v, "limit": "full"} for k, v in recent_days(0.2).items()}
    older = older_days(1.0, days=7)  # the 14 days alone are enough for a factor (7 days)
    counted = solar_factor({**marked, **older}, DAY, export_limited=False)
    assert counted["basis"] == "recent" and counted["factor"] == pytest.approx(SOLAR_CORRECTION_LOW) and counted["capped"] is True
    result = solar_factor({**marked, **older}, DAY, export_limited=True)
    assert result["status"] == "ok" and result["recent"]["hours"] == 0 and result["recent"]["status"] == "too_little"
    assert result["basis"] == "long" and result["factor"] == pytest.approx(1.0)


def test_a_dark_week_can_go_under_the_old_floor_of_one_half() -> None:
    result = solar_factor(pairs(0.3, days=8), DAY)
    assert result["factor"] == pytest.approx(0.3) and result["capped"] is False
    capped = solar_factor(pairs(0.05, days=8), DAY)
    assert capped["factor"] == pytest.approx(SOLAR_CORRECTION_LOW) and capped["capped"] is True and SOLAR_CORRECTION_LOW < 0.5


def test_the_plan_counts_on_the_recent_factor_in_the_forecast() -> None:
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    engine = engine_with({"source": "solcast", "pairs": {**recent_days(0.4), **older_days(1.0)}, "pending": {}})
    # the house uses 0.6 kWh at noon: the forecast of 2.0 kWh x 0.4 = 0.8 is 0.2 surplus (the 14 days alone, factor 0.8, would give 1.0; switch off: 1.4)
    assert forecast_of(engine, {SWITCH: True})[noon][0] == pytest.approx(0.2)
    assert forecast_of(engine, {SWITCH: False})[noon][0] == pytest.approx(1.4)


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
    assert measured(db["pairs"][key(12)]) == {"raw": 2.5, "meas": 1.8} and key(12) not in db["pending"] and db["pending"] == {key(13): 2.0}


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
    """The user's decision: then the power is just sold, the sun is not cut, so those hours are not left out. Only the switch
    for a limited export leaves hours out."""
    engine = engine_with(stored())
    engine.analysis_db["hours"][key(11)] = {"soc": 100.0}
    engine.analysis_db["hours"][key(12)] = {"soc": 100.0}
    engine.real_hour_price = lambda hour, sell_prices=False: 0.0
    record(engine, 11, raw={12: 2.5})
    record(engine, 12)
    entry = engine.analysis_db["solar_correction"]["pairs"][key(12)]
    assert entry["raw"] == 2.5 and entry["meas"] == 1.8 and "skip" not in entry
    assert solar_factor(engine.analysis_db["solar_correction"]["pairs"], DAY)["hours"] == 1


# --- a system that limits the export (setup option solar_export_limited) ----------------------------------------------------------------


def _record_hour_12(battery: list[tuple[int, float]] | None, actions: dict | None) -> dict:
    """The pair of 12:00 with these battery level rows (minute of the hour, %; None: no rows) and these seconds per action."""
    engine = engine_with(stored())
    record(engine, 11, raw={12: 2.5})
    if actions is not None:
        engine.analysis_db["hours"][key(12)] = {"actions": actions}
    snap = hour_snapshot(12)
    if battery is not None:
        hour = datetime.datetime.combine(DAY, datetime.time(12), tzinfo=TZ).timestamp()
        snap.buffers = {**snap.buffers, "sensor.battery_level": [(hour - 3600, 60.0), *((hour + minute * 60, level) for minute, level in battery)]}
    result = engine.run_job(snap, engine.solar_correction_record, datetime.datetime.combine(DAY, datetime.time(12)))
    assert result.error is None, result.error
    return engine.analysis_db["solar_correction"]["pairs"][key(12)]


NORMAL = {"discharge_allowed": 3600}


@pytest.mark.parametrize(
    ("battery", "actions", "limit"),
    [
        ([(10, 80.0)], NORMAL, None),
        ([(10, 100.0), (20, 90.0)], NORMAL, "full"),  # full for a part of the hour
        ([(10, 80.0)], {"discharge_allowed": 3000, "blocked_solar_charge": 600}, "blocked"),
        ([(10, 80.0)], {"battery_stopped": 3600}, "blocked"),
        (None, NORMAL, "unknown"),  # no battery level rows
        ([(10, 80.0)], None, "unknown"),  # what BattMind published in the hour is not known
        ([(10, 99.0)], NORMAL, "full"),  # the maximum level less the margin that counts as full
        ([(10, 98.9)], NORMAL, None),
        ([(10, 80.0)], {"discharge_allowed": 3000, "force_discharge": 600}, "blocked"),  # a sale takes the export
        ([(10, 80.0)], {"discharge_allowed": 1100}, "unknown"),  # most of the hour is not recorded (a restart)
        ([(10, 80.0)], {"discharge_allowed": 3000, "test": 600}, "unknown"),  # a test of the automation held something else
        ([(10, 80.0)], "broken", "unknown"),
    ],
    ids=["normal", "full", "solar charging blocked", "battery stopped", "no battery level", "no actions", "at the full level",
         "just under it", "forced discharge", "partly recorded", "automation test", "broken row"],
)
def test_the_hour_is_marked_when_the_sun_may_have_been_cut(battery, actions, limit) -> None:
    entry = _record_hour_12(battery, actions)
    assert entry.get("limit") == limit and "skip" not in entry


def _hour_end_pair(actions: tuple[tuple[int, str], ...]) -> dict:
    """The pair of 12:00 after the whole hour_end(), with these actions published from these minutes on."""
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50, options={**SOLAR_OPTIONS, "cron_interval": 60})
    hour = datetime.datetime.combine(DAY, datetime.time(12))
    for minute, action in actions:
        snap = hour_snapshot(12)
        snap.now = hour + datetime.timedelta(minutes=minute)
        assert engine.run_job(snap, engine.plan_check_note, action).error is None
    for at in (11, 12):
        snap = hour_snapshot(at, raw={12: 2.5} if at == 11 else {})
        stamp = datetime.datetime.combine(DAY, datetime.time(10), tzinfo=TZ).timestamp()
        snap.buffers = {**_buffers(), **snap.buffers, "sensor.battery_level": [(stamp, 60.0)]}
        assert engine.run_job(snap, engine.hour_end, datetime.datetime.combine(DAY, datetime.time(at))).error is None
    return engine.analysis_db["solar_correction"]["pairs"][key(12)]


def test_the_hour_end_marks_the_hour_from_what_was_published_in_it() -> None:
    assert _hour_end_pair(((0, "discharge_allowed"),)).get("limit") is None
    assert _hour_end_pair(((0, "discharge_allowed"), (20, "blocked_solar_charge")))["limit"] == "blocked"


def test_a_battery_level_that_starts_inside_the_hour_can_not_be_judged() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={12: 2.5})
    engine.analysis_db["hours"][key(12)] = {"actions": NORMAL}
    snap = hour_snapshot(12)
    stamp = datetime.datetime.combine(DAY, datetime.time(12, 20), tzinfo=TZ).timestamp()
    snap.buffers = {**snap.buffers, "sensor.battery_level": [(stamp, 60.0)]}
    assert engine.run_job(snap, engine.solar_correction_record, datetime.datetime.combine(DAY, datetime.time(12))).error is None
    assert engine.analysis_db["solar_correction"]["pairs"][key(12)]["limit"] == "unknown"


def test_marked_hours_are_left_out_only_with_the_option_set() -> None:
    data = pairs(0.8)
    for hour, reason in ((9, "full"), (10, "blocked"), (11, "unknown")):
        for day in range(1, 9):
            data[key(hour, DAY - datetime.timedelta(days=day))] = {"raw": 2.0, "meas": 0.4, "limit": reason}
    counted = solar_factor(data, DAY)
    assert counted["hours"] == 48 and counted["excluded"] == {}
    assert counted["factor"] == pytest.approx(0.5)  # (24 normal hours at 0.8, 24 cut ones at 0.2)
    left_out = solar_factor(data, DAY, export_limited=True)
    assert left_out["factor"] == pytest.approx(0.8) and left_out["hours"] == 24
    assert left_out["excluded"] == {"blocked": 8, "full": 8, "unknown": 8}


def test_the_option_changes_the_factor_without_new_measurements() -> None:
    data = stored(0.8)
    for hour in (9, 10, 11):
        for day in range(1, 9):
            data["pairs"][key(hour, DAY - datetime.timedelta(days=day))] = {"raw": 2.0, "meas": 0.4, "limit": "full"}
    factors = []
    for limited in (False, True):
        engine = engine_with(data, limited)
        factors.append(engine.run_job(plan_snapshot({SWITCH: True}), engine.solar_correction_factor).value)
    assert factors == [pytest.approx(0.5), pytest.approx(0.8)]
    assert build_config({})["solar"]["export_limited"] is False


def test_the_mark_survives_a_reload_and_a_backup() -> None:
    data = {"source": "solcast", "pending": {}, "pairs": {
        key(9): {"raw": 2.0, "meas": 1.0, "limit": "full"}, key(10): {"raw": 2.0, "meas": 1.0},
        key(11): {"raw": 2.0, "meas": 1.0, "limit": 7},  # not a text: the hour can not be judged
    }}
    pairs_loaded = clean_solar_correction(data)["pairs"]
    assert pairs_loaded[key(9)]["limit"] == "full" and "limit" not in pairs_loaded[key(10)]
    assert pairs_loaded[key(11)]["limit"] == "unknown"


def test_a_real_zero_is_a_measurement_a_lost_sensor_is_not() -> None:
    engine = engine_with(stored())
    record(engine, 11, raw={12: 2.5})
    record(engine, 12, production=0.0)  # snow on the panels
    assert measured(engine.analysis_db["solar_correction"]["pairs"][key(12)]) == {"raw": 2.5, "meas": 0.0}  # counts, and pulls the factor down


def test_the_hour_end_of_the_engine_measures() -> None:
    """hour_end() pairs the forecast with the production (and never fails the hour)."""
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(3, 30)), 50, options=SOLAR_OPTIONS)
    for hour in (11, 12):
        snap = hour_snapshot(hour, raw={12: 2.5} if hour == 11 else {})
        snap.buffers = {**_buffers(), **snap.buffers}
        result = engine.run_job(snap, engine.hour_end, datetime.datetime.combine(DAY, datetime.time(hour)))
        assert result.error is None, result.error
    assert measured(engine.analysis_db["solar_correction"]["pairs"][key(12)]) == {"raw": 2.5, "meas": 1.8}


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
        assert engine.analysis_db["solar_correction"] == {"source": None, "pairs": {}, "pending": {}, "reading": SOLAR_CORRECTION_READING}


@pytest.mark.parametrize(
    ("minor", "source", "reading", "kept"),
    [
        (11, "forecast_solar", None, False),  # measured against a forecast read one hour early
        (12, "forecast_solar", None, False),
        (10, "forecast_solar", None, True),  # Home Assistant before 2026.11 was read right
        (11, "forecast_solar", SOLAR_CORRECTION_READING, True),
        (11, "solcast_solar", None, True),
        (11, "helios_forecast", None, True),
    ],
)
def test_hours_measured_against_shifted_forecast_solar_keys_are_dropped_once(
    monkeypatch: pytest.MonkeyPatch, minor: int, source: str, reading: int | None, kept: bool
) -> None:
    monkeypatch.setattr(solar_forecast, "MAJOR_VERSION", 2026)
    monkeypatch.setattr(solar_forecast, "MINOR_VERSION", minor)
    engine = engine_with()
    database = {"source": source, "pairs": pairs(0.8), "pending": {key(12): 1.0}, **({"reading": reading} if reading else {})}
    engine.load_analysis_db({"solar_correction": database})
    data = engine.analysis_db["solar_correction"]
    assert (data["pairs"] == pairs(0.8), data["pending"] == {key(12): 1.0}) == (kept, kept)
    assert (data["pairs"] == {}, data["pending"] == {}) == (not kept, not kept)
    assert data["source"] == source and data["reading"] == SOLAR_CORRECTION_READING
    # what is stored from now on stays, also after Home Assistant is upgraded
    monkeypatch.setattr(solar_forecast, "MINOR_VERSION", 11)
    engine.load_analysis_db({"solar_correction": {**data, "pairs": pairs(0.9)}})
    assert engine.analysis_db["solar_correction"]["pairs"] == pairs(0.9)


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
        "measured_kwh": pytest.approx(76.8), "excluded": {}, "source": "solcast", "basis": "long",
        "recent": {"factor": pytest.approx(0.8), "status": "ok", "capped": False, "days": 3, "hours": 18, "raw_kwh": pytest.approx(36.0), "measured_kwh": pytest.approx(28.8)},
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
