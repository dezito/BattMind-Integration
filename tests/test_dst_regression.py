"""Daylight saving regressions: plans, prices and the stored hours across the two clock changes.

The autumn change repeats one clock hour (02:00-02:59 happens twice, hour_end runs twice in it); the spring change has no
02:xx. Prices are stepped in real hours (UTC from local midnight) like the providers' rows, not built from local clock
times (the fixture _price_rows does that and invents an 02:00 on the spring day).

Where the code does not do what the real hours need, the test locks today's behaviour with the numbers found and says so in
its name (test_KNOWN_LIMITATION_...): those are economic or statistics findings and are not fixed here.
"""
from __future__ import annotations

import datetime
import math

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine

from .engine_helpers import DAY, EXPENSIVE_HOURS, OPTIONS, TEXTS, TZ, _power_values_db, charge_hours, snapshot

UTC = datetime.timezone.utc
SPRING_2026 = datetime.date(2026, 3, 29)
SPRING_2027 = datetime.date(2027, 3, 28)
AUTUMN_2026 = datetime.date(2026, 10, 25)
AUTUMN_2027 = datetime.date(2027, 10, 31)
DAYS = {
    "spring 2026": (SPRING_2026, 23),
    "spring 2027": (SPRING_2027, 23),
    "autumn 2026": (AUTUMN_2026, 25),
    "autumn 2027": (AUTUMN_2027, 25),
    "ordinary": (DAY, 24),
}


def stepped_rows(day: datetime.date, base: float, step: datetime.timedelta = datetime.timedelta(hours=1)) -> list[dict]:
    """The rows of one local day, one per real step from its midnight (UTC steps): 23 or 25 hourly rows, 92 or 96 quarters."""
    moment = datetime.datetime.combine(day, datetime.time(0), tzinfo=TZ).astimezone(UTC)
    rows = []
    while moment.astimezone(TZ).date() == day:
        local = moment.astimezone(TZ)
        price = base + (1.5 if local.hour in EXPENSIVE_HOURS else 0.6 if 7 <= local.hour <= 16 else 0.0) + local.hour / 100
        rows.append({"hour": local.isoformat(), "price": round(price, 3)})
        moment += step
    return rows


def stepped_snapshot(now: datetime.datetime, level: float = 50.0, step: datetime.timedelta = datetime.timedelta(hours=1)):
    snap = snapshot(now, level)
    tomorrow = now.date() + datetime.timedelta(days=1)
    prices = snap.price_data["attributes"]["sensor.price"]  # the same dict as snap.attributes
    prices["raw_today"] = stepped_rows(now.date(), 1.0, step)
    prices["raw_tomorrow"] = stepped_rows(tomorrow, 0.8, step)
    prices["forecast"] = stepped_rows(tomorrow + datetime.timedelta(days=1), 0.9, step) + stepped_rows(
        tomorrow + datetime.timedelta(days=2), 1.1, step
    )
    return snap


def run_at(now: datetime.datetime, level: float = 50.0, step: datetime.timedelta = datetime.timedelta(hours=1), settings=None):
    """An engine started at now and a plan made then (charge_if_needed); returns (engine, result)."""
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    snap = stepped_snapshot(now, level, step)
    if settings:
        snap.settings.update(settings)
    started = engine.run_job(snap, engine.startup, {"power_values": _power_values_db()})
    assert started.error is None, started.error
    result = engine.run_job(snap, engine.charge_if_needed, True)
    return engine, result


def _keys_of(engine: BattMindEngine, day: datetime.date) -> list[datetime.datetime]:
    return sorted(key for key in engine.price_provider.get_buy_prices() if key.date() == day)


def _prediction(engine: BattMindEngine, day_offset: int, forecast_type: str = "ema") -> dict:
    """The planner's consumption prediction per clock hour of one plan day (hour -> {"kwh": ...})."""
    return engine.plan[day_offset]["hour_cost_prediction"][forecast_type]


# --- (a) the plan over the day -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("day", "hours"), list(DAYS.values()), ids=list(DAYS))
def test_a_plan_over_the_change_has_no_error_and_one_price_per_clock_hour(day: datetime.date, hours: int) -> None:
    """The plan at 00:30, 12:30 and 22:30 of the day (one engine, the plans made in turn): no error, the day's buy prices
    one per clock hour (the repeated hour of the autumn change is one key, the planner's rule), the optimiser's rows too."""
    expected = 23 if hours == 23 else 24
    engine, first = run_at(datetime.datetime.combine(day, datetime.time(0, 30)))
    assert first.error is None, first.error
    # the optimiser's rows of the 00:30 plan cover the whole day (a later plan only covers the rest of it)
    rows = [row["hour"] for row in engine.optimizer_shadow["hours"] if row["hour"].date() == day]
    assert len(rows) == expected, sorted(set(rows))
    for hour in (12, 22):
        now = datetime.datetime.combine(day, datetime.time(hour, 0))
        result = engine.run_job(stepped_snapshot(now), engine.charge_if_needed, True)
        assert result.error is None, result.error

    keys = _keys_of(engine, day)
    assert len(keys) == expected, [key.isoformat() for key in keys]
    if day in (SPRING_2026, SPRING_2027):
        assert all(key.hour != 2 for key in keys), "no price for the hour that does not exist"


# --- (b) the spring prediction against the optimiser ----------------------------------------------------------------------


def test_KNOWN_LIMITATION_the_spring_prediction_has_a_02_hour_the_optimiser_does_not() -> None:
    """The planner's hour prediction is keyed by clock hour 0-23 (planner.py, consumption_forecast_kwh), so on 2027-03-28 it
    still predicts the 02:00 hour that does not exist (from the history of that clock hour); the optimiser's rows have 23 hours.
    Locked as found: 24 prediction keys, the 02 key with a value. The right value: 23 keys, no 02."""
    engine, result = run_at(datetime.datetime.combine(SPRING_2027, datetime.time(0, 30)), level=5.0, settings={"optimizer_control": False})
    assert result.error is None, result.error
    prediction = _prediction(engine, 0)
    assert len(prediction) == 24
    assert prediction[2]["kwh"] == pytest.approx(0.6, abs=0.05)
    rows = {row["hour"].hour for row in engine.optimizer_shadow["hours"] if row["hour"].date() == SPRING_2027}
    assert len(rows) == 23 and 2 not in rows


# --- (c) the 48 hour correction over the change --------------------------------------------------------------------------


def _window_hours(start: datetime.datetime, end: datetime.datetime) -> float:
    """The real length (h) of a naive clock window as the buffers and the history read it: local time, fold 0 (storage.py,
    analysis/recording.py). A missing 02:00 gives 0 h, the repeated one 2 h."""
    return (end.replace(tzinfo=TZ).timestamp() - start.replace(tzinfo=TZ).timestamp()) / 3600


@pytest.mark.parametrize(("day", "real_hours"), [(AUTUMN_2026, 2.0), (SPRING_2027, 0.0)], ids=["autumn 2026", "spring 2027"])
def test_KNOWN_LIMITATION_the_48_hour_correction_window_of_02_is_not_one_real_hour(
    monkeypatch: pytest.MonkeyPatch, day: datetime.date, real_hours: float
) -> None:
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    snap = stepped_snapshot(datetime.datetime.combine(day, datetime.time(12, 30)))
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None
    windows: list[tuple[datetime.datetime, datetime.datetime]] = []
    original = engine.power_values

    def recording(*args, **kwargs):
        if "from_timestamp" in kwargs:
            windows.append((kwargs["from_timestamp"], kwargs["to_timestamp"]))
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, "power_values", recording)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert len(windows) == 48
    starts = [start for start, _ in windows]
    assert len(starts) == len(set(starts))
    window_02 = [(start, end) for start, end in windows if start.date() == day and start.hour == 2]
    assert len(window_02) == 1
    # KNOWN_LIMITATION: the 02:00 window is 2 real hours on the autumn day and 0 on the spring day; the right value is one
    # real hour (autumn) and the hour that exists (spring: none, so the clock hour should not be read at all).
    assert _window_hours(*window_02[0]) == pytest.approx(real_hours)
    assert math.isfinite(engine.plan[0]["hour_cost_prediction"]["correction_factor"])


# --- (d) the power database: the repeated hour is one row -------------------------------------------------------------------


def test_the_repeated_hour_of_the_autumn_change_keeps_one_power_row() -> None:
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    first = datetime.datetime.combine(AUTUMN_2026, datetime.time(2, 59))
    assert engine.run_job(snapshot(first, 50), engine.startup, {"power_values": _power_values_db()}).error is None
    assert engine.run_job(snapshot(first, 50), engine.power_values_to_db, {"power_consumption": 600.0}).error is None
    assert engine.run_job(snapshot(first, 50), engine.power_values_to_db, {"power_consumption": 900.0}).error is None
    rows = [row for row in engine.power_values_db[2]["power_consumption"] if row[0].date() == AUTUMN_2026]
    assert rows == [[first, 900.0]]


# --- (e) quarter hour prices: 92 slots on the spring day, 96 on the autumn day ----------------------------------------------


@pytest.mark.parametrize(("day", "slots"), [(SPRING_2027, 92), (AUTUMN_2026, 96)], ids=["spring 2027", "autumn 2026"])
def test_quarter_hour_prices_have_one_price_per_real_quarter_and_plan_without_duplicates(day: datetime.date, slots: int) -> None:
    quarter = datetime.timedelta(minutes=15)
    engine, result = run_at(datetime.datetime.combine(day, datetime.time(0, 30)), level=5.0, step=quarter)
    assert result.error is None, result.error
    keys = _keys_of(engine, day)
    assert len(keys) == slots, len(keys)
    hours = [ts.isoformat() for ts in charge_hours(engine)]
    assert hours, "a battery at 5 % charges on the day"
    assert len(hours) == len(set(hours))


# --- (f) the night window 22:00-06:00 over the change ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("night", "real_hours"),
    [(SPRING_2027 - datetime.timedelta(days=1), 7), (AUTUMN_2026 - datetime.timedelta(days=1), 9)],
    ids=["night of 03-27 across the spring change", "night of 10-24 across the autumn change"],
)
def test_KNOWN_LIMITATION_the_night_prediction_sums_clock_hours_not_real_hours(night: datetime.date, real_hours: int) -> None:
    """The night 22:00-06:00 is 8 clock hours in the plan's hour prediction (22, 23 of the night's day and 0-5 of the next).
    Across the change it is 7 (spring) or 9 (autumn) real hours. Locked as found: 8 x 0.6 kWh on a flat 600 W history;
    the right value is real_hours x 0.6 kWh."""
    engine, result = run_at(datetime.datetime.combine(night, datetime.time(0, 30)))
    assert result.error is None, result.error
    tonight = _prediction(engine, 0)
    morning = _prediction(engine, 1)
    total = sum(tonight[hour]["kwh"] for hour in (22, 23)) + sum(morning[hour]["kwh"] for hour in range(6))
    assert total == pytest.approx(8 * 0.6, abs=0.05)
    assert total != pytest.approx(real_hours * 0.6, abs=0.05)


# --- (g) hour_end twice in the repeated hour: one analysis row for 02:00 -------------------------------------------------------


def test_KNOWN_LIMITATION_the_repeated_hour_is_one_analysis_row_so_the_day_has_24_of_25_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    start = datetime.datetime.combine(AUTUMN_2026, datetime.time(0, 30))
    assert engine.run_job(snapshot(start, 50), engine.startup, {"power_values": _power_values_db()}).error is None
    original = engine.power_values
    current = {"value": 600.0}

    def measured(*args, **kwargs):
        values = dict(original(*args, **kwargs))
        moment = args[0] if args else kwargs.get("from_timestamp")
        if isinstance(moment, datetime.datetime) and moment.hour == 2:
            values = {key: current["value"] for key in values}
        return values

    monkeypatch.setattr(engine, "power_values", measured)
    for hour in range(24):
        moment = datetime.datetime.combine(AUTUMN_2026, datetime.time(hour, 59))
        assert engine.run_job(snapshot(moment, 50), engine.analysis_hour_end, moment).error is None
    # hour_end runs again at 02:59 (the repeated hour): the second pass overwrites the 02:00 key of the first
    current["value"] = 900.0
    again = datetime.datetime.combine(AUTUMN_2026, datetime.time(2, 59))
    assert engine.run_job(snapshot(again, 50), engine.analysis_hour_end, again).error is None
    keys = sorted(key for key in engine.analysis_db["hours"] if key.startswith(AUTUMN_2026.isoformat()))
    assert len(keys) == 24, keys
    assert engine.analysis_db["hours"][f"{AUTUMN_2026.isoformat()}T02"]["use"] == pytest.approx(0.9)
    # hour_end skips the solar kWh of the second pass: its timestamp compares equal to the first (fold is ignored by ==),
    # see BattMind coordinator events.py and engine hour_end (_solar_kwh_hour)
    first = datetime.datetime(2026, 10, 25, 2, 59, tzinfo=TZ)
    second = first.replace(fold=1)
    assert first == second and first.utcoffset() != second.utcoffset()