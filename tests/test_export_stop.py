"""The export stop at negative sell prices (utils/export_stop.py rules, engine/export_stop.py): on only for a real published sell price
of the period going on below the user's threshold, never by a guess; the stops of a local day counted and kept over a restart; the
hours with a stop left out of the solar history and the solar forecast correction. The entity is in test_export_stop_entity.py."""
from __future__ import annotations

import datetime
import math

import pytest

from custom_components.battmind.const import LIVE_SETTINGS, NUMBER_SETTINGS, SWITCH_SETTINGS, build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.prices import price_at
from custom_components.battmind.utils.codec import decode
from custom_components.battmind.utils.export_stop import (
    REASONS,
    StopCount,
    clean_count,
    clean_hours,
    decide,
    period_bounds,
)
from custom_components.battmind.utils.solar_correction import skip_reason, solar_factor

from .test_analysis import _buffers
from .test_engine import DAY, OPTIONS, SOLAR_OPTIONS, TEXTS, TZ, snapshot, started_engine
from .test_solar_correction import engine_with, hour_snapshot, key, record, stored

KEY = "export_stop"
ON = {"export_stop_enabled": True, "export_stop_threshold": 0.0, "export_stop_max_per_day": 6}
OFF_STOP = {"export_stop_enabled": False}  # (a switch that is missing is its default, which is on)
NEGATIVE = -0.47  # a raw price: the sell price is 0.03 (the sell fee) lower
SPRING = datetime.date(2026, 3, 29)
AUTUMN = datetime.date(2026, 10, 25)


def at(hour: int, minute: int = 0, day: datetime.date = DAY, fold: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute, fold=fold))


def _day_rows(day: datetime.date, price, minutes: int) -> list[dict]:
    """Energi Data Service rows of the local day in UTC, every `minutes`: price(local aware time), None leaves the row out."""
    rows = []
    moment = datetime.datetime.combine(day, datetime.time(), tzinfo=TZ).astimezone(datetime.UTC)
    end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(), tzinfo=TZ).astimezone(datetime.UTC)
    while moment < end:
        value = price(moment.astimezone(TZ))
        if value is not None:
            rows.append({"hour": moment.isoformat(), "price": value})
        moment += datetime.timedelta(minutes=minutes)
    return rows


def _snap(now: datetime.datetime, settings: dict | None = ON, price=lambda local: NEGATIVE, minutes: int = 60, features_off: bool = True):
    snap = snapshot(now, 50.0, dict(settings or {}), features_off=features_off)
    tomorrow = now.date() + datetime.timedelta(days=1)
    snap.price_data["attributes"]["sensor.price"] = {
        "raw_today": _day_rows(now.date(), price, minutes), "raw_tomorrow": _day_rows(tomorrow, price, minutes), "tomorrow_valid": True, "forecast": [],
    }
    return snap


def _publish(engine: BattMindEngine, now: datetime.datetime, settings: dict | None = ON, price=lambda local: NEGATIVE, minutes: int = 60, features_off: bool = True):
    def job():
        engine.update_grid_prices(initial_run=True)
        engine.publish_live_values()

    result = engine.run_job(_snap(now, settings, price, minutes, features_off), job)
    assert result.error is None, result.error
    return result


def _stop(result) -> tuple[bool, dict]:
    return result.states[KEY], result.attributes[KEY]


def _iso(moment: datetime.datetime) -> str:
    return moment.replace(tzinfo=TZ).isoformat(timespec="minutes")


def alternating(local: datetime.datetime) -> float:
    """15 minute prices: negative in the even quarters of the day (12:00, 12:30, 13:00 ...), positive in the odd ones."""
    return NEGATIVE if (local.hour * 60 + local.minute) // 15 % 2 == 0 else 1.0


# ---------------------------------------------------------------------- #
# The pure rules
# ---------------------------------------------------------------------- #


def _decide(**changes) -> tuple[bool, str]:
    inputs = {"enabled": True, "threshold": 0.0, "price": -0.5, "is_real": True, "fixed_price": False, "action": "discharge_allowed",
              "stops_today": 0, "max_stops": 6, "running": False, **changes}
    return decide(**inputs)


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, (True, "stopping")),
    ({"enabled": False, "fixed_price": True, "price": None}, (False, "off")),
    ({"fixed_price": True, "action": "force_discharge", "price": None}, (False, "fixed_price")),
    ({"action": "force_discharge", "price": None}, (False, "force_discharge")),
    ({"price": None, "is_real": False}, (False, "no_prices")),
    ({"is_real": False, "price": 2.0}, (False, "no_real_price")),
    ({"price": 0.5, "stops_today": 6}, (False, "price_ok")),
    ({"stops_today": 6}, (False, "daily_limit")),
    ({"stops_today": 6, "running": True}, (True, "stopping")),
    ({"action": "grid_charging"}, (True, "stopping")),
    ({"action": None}, (True, "stopping")),
], ids=["on", "off first", "fixed price", "force discharge", "no price", "forecast", "price ok", "daily limit", "running stop",
        "other action", "no action"])
def test_the_checks_go_in_a_fixed_order(changes: dict, expected: tuple[bool, str]) -> None:
    assert _decide(**changes) == expected
    assert expected[1] in REASONS


def test_a_price_equal_to_the_threshold_is_not_stopped() -> None:
    assert _decide(price=0.0, threshold=0.0) == (False, "price_ok")
    assert _decide(price=-0.0001, threshold=0.0) == (True, "stopping")
    assert _decide(price=-0.3, threshold=-0.3) == (False, "price_ok")
    assert _decide(price=0.1, threshold=0.2) == (True, "stopping")  # the user's own threshold, also above 0


@pytest.mark.parametrize("price", [math.nan, math.inf, -math.inf, None, True, "-0.5"])
def test_a_price_that_is_no_finite_number_is_never_a_stop(price) -> None:
    assert _decide(price=price) == (False, "no_prices")


def test_the_period_of_now_on_the_grid_of_the_prices() -> None:
    assert period_bounds(at(12, 20), 15) == (at(12, 15), at(12, 30))
    assert period_bounds(at(12, 20), 60) == (at(12), at(13))
    assert period_bounds(at(12, 59) + datetime.timedelta(seconds=30), 5) == (at(12, 55), at(13))
    assert period_bounds(at(12, 20), 45) == (at(12), at(13))  # no divisor of an hour: the hour
    start, _end = period_bounds(at(2, 10, AUTUMN, fold=1), 15)
    assert start.fold == 1  # the second pass of the repeated hour


def test_a_stop_is_a_run_of_periods_in_a_row() -> None:
    utc = datetime.timezone.utc
    first = datetime.datetime(2026, 10, 22, 10, 0, tzinfo=utc)
    quarter = datetime.timedelta(minutes=15)
    count = StopCount().on(DAY, first, first + quarter)
    assert count.stops == 1 and count.running(first) and count.running(first + quarter)
    count = count.on(DAY, first, first + quarter)  # the same period again (another run of the job)
    assert count.stops == 1
    count = count.on(DAY, first + quarter, first + 2 * quarter)  # the next period: the same stop
    assert count.stops == 1
    assert not count.running(first + 3 * quarter)
    count = count.on(DAY, first + 3 * quarter, first + 4 * quarter)  # after a period off: a new stop
    assert count.stops == 2 and count.stops_on(DAY) == 2 and count.stops_on(DAY + datetime.timedelta(days=1)) == 0


def test_a_stop_that_goes_on_over_midnight_is_the_first_of_the_new_day() -> None:
    utc = datetime.timezone.utc
    start = datetime.datetime(2026, 10, 22, 21, 45, tzinfo=utc)
    quarter = datetime.timedelta(minutes=15)
    count = StopCount(DAY, 4).on(DAY, start, start + quarter)
    assert count.stops == 5
    tomorrow = DAY + datetime.timedelta(days=1)
    count = count.on(tomorrow, start + quarter, start + 2 * quarter)
    assert (count.date, count.stops) == (tomorrow, 1)


def test_a_stored_count_that_is_malformed_is_dropped() -> None:
    utc = datetime.timezone.utc
    start = datetime.datetime(2026, 10, 22, 10, tzinfo=utc)
    good = {"date": "2026-10-22", "stops": 3, "last_start": start, "last_end": start + datetime.timedelta(minutes=15)}
    assert clean_count(good) == StopCount(DAY, 3, start, start + datetime.timedelta(minutes=15))
    assert clean_count(None) == StopCount()
    assert clean_count({**good, "date": "22/10"}) == StopCount(None, 0, good["last_start"], good["last_end"])
    assert clean_count({**good, "stops": True}).stops == 0 and clean_count({**good, "stops": -1}).stops == 0
    naive = clean_count({**good, "last_start": at(12)})  # a time without an offset is never read as one
    assert (naive.last_start, naive.last_end) == (None, None)
    assert clean_hours([at(12), at(12, 30), "12:00", at(12).replace(tzinfo=TZ), at(11), at(12)]) == [at(11), at(12)]
    assert clean_hours("x") == []


# ---------------------------------------------------------------------- #
# The engine: the price of the period going on
# ---------------------------------------------------------------------- #


def test_a_real_negative_sell_price_stops_the_export() -> None:
    engine = started_engine(at(12, 10), 50.0)
    on, attributes = _stop(_publish(engine, at(12, 10)))
    assert on is True
    assert attributes["reason"] == "stopping"
    assert attributes["sell_price"] == pytest.approx(NEGATIVE - 0.03)  # the sell price: the fee is off already
    assert (attributes["threshold"], attributes["stops_today"], attributes["max_stops"]) == (0.0, 1, 6)
    assert attributes["period_end"] == _iso(at(13))
    assert datetime.datetime.fromisoformat(attributes["valid_until"]) == at(12, 25).replace(tzinfo=TZ)


def test_the_switch_is_on_by_default_and_the_numbers_are_neutral() -> None:
    """Also for an entry, a backup or a PyScript import from before the feature: a setting that is missing is its default."""
    assert SWITCH_SETTINGS["export_stop_enabled"]["default"] is True
    assert NUMBER_SETTINGS["export_stop_threshold"]["default"] == 0.0
    assert NUMBER_SETTINGS["export_stop_max_per_day"] == {"min": 1, "max": 24, "step": 1, "mode": "box", "unit": None, "default": 6}
    engine = started_engine(at(12, 10), 50.0)
    on, attributes = _stop(_publish(engine, at(12, 10), settings={}, features_off=False))  # nothing set: the defaults
    assert on is True and attributes["reason"] == "stopping"
    assert (attributes["threshold"], attributes["max_stops"], attributes["stops_today"]) == (0.0, 6, 1)


def test_with_the_switch_off_nothing_is_stopped_or_stored() -> None:
    engine = started_engine(at(12, 10), 50.0)
    on, attributes = _stop(_publish(engine, at(12, 10), settings=OFF_STOP))
    assert on is False and attributes["reason"] == "off"
    assert (attributes["threshold"], attributes["max_stops"], attributes["stops_today"]) == (0.0, 6, 0)
    assert "export_stop" not in engine.analysis_db  # nothing stored while it is off


def test_the_threshold_is_the_users_own_number_never_scaled() -> None:
    """Prices in euro (price_scale 0.134): the threshold is what the user entered, in their currency."""
    engine = started_engine(at(12, 10), 50.0, options={"price_scale": 0.134})
    on, attributes = _stop(_publish(engine, at(12, 10), settings={**ON, "export_stop_threshold": -0.4}))
    assert attributes["threshold"] == -0.4
    assert on is True  # -0.50 is below -0.40
    on, attributes = _stop(_publish(engine, at(12, 10), settings={**ON, "export_stop_threshold": -0.6}))
    assert on is False and attributes["reason"] == "price_ok"


@pytest.mark.parametrize(("raw", "on"), [(0.03, False), (0.02, True)], ids=["equal", "just below"])
def test_a_sell_price_equal_to_the_threshold_does_not_stop(raw: float, on: bool) -> None:
    engine = started_engine(at(12, 10), 50.0)
    result = _publish(engine, at(12, 10), price=lambda local: raw)
    assert result.states[KEY] is on
    assert result.attributes[KEY]["reason"] == ("stopping" if on else "price_ok")


def test_a_forecast_price_is_never_a_stop(monkeypatch) -> None:
    engine = started_engine(at(12, 10), 50.0)
    monkeypatch.setattr(engine.price_provider, "price_source", lambda timestamp, sell_prices=False: "energidataservice:forecast")
    on, attributes = _stop(_publish(engine, at(12, 10)))
    assert on is False and attributes["reason"] == "no_real_price"
    assert attributes["sell_price"] == pytest.approx(NEGATIVE - 0.03)  # what it is, shown, never acted on
    assert "export_stop" not in engine.analysis_db


def test_a_period_without_a_price_is_not_the_period_before_it() -> None:
    """Today's prices end at 11:00: price_at() would give 11:00's negative price for 12:10. The plan fills the hour from the price
    history, which is never a published price."""
    engine = started_engine(at(12, 10), 50.0)
    result = _publish(engine, at(12, 10), price=lambda local: NEGATIVE if local.hour <= 11 or local.date() != DAY else None)
    assert price_at(engine.price_provider.get_sell_prices(), at(12, 10))[0] == at(11)  # the trap
    on, attributes = _stop(result)
    assert on is False and attributes["reason"] == "no_prices" and attributes["sell_price"] is None


def test_a_dropped_quarter_in_the_middle_of_an_hour_is_no_price() -> None:
    """A row the provider dropped (e.g. Strømligning with a tariff that is not known) is a gap, not 15 more minutes of the one before."""
    engine = started_engine(at(12, 20), 50.0)
    dropped = at(12, 15).replace(tzinfo=TZ)
    result = _publish(engine, at(12, 20), price=lambda local: None if local == dropped else NEGATIVE, minutes=15)
    assert _stop(result)[1]["reason"] == "no_prices" and result.states[KEY] is False
    # the quarter after it is judged on its own price
    result = _publish(engine, at(12, 35), price=lambda local: None if local == dropped else NEGATIVE, minutes=15)
    assert result.states[KEY] is True and result.attributes[KEY]["period_end"] == _iso(at(12, 45))


def test_without_a_price_provider_it_is_off(monkeypatch) -> None:
    engine = started_engine(at(12, 10), 50.0)
    engine.price_provider = None
    result = engine.run_job(_snap(at(12, 10)), engine.publish_live_values)
    assert result.error is None and result.states[KEY] is False and result.attributes[KEY]["reason"] == "no_prices"


def test_a_sell_price_that_is_made_up_because_a_provider_sells_nothing_is_no_price() -> None:
    """Octopus without an export tariff: 0 less the sell fee in every hour is below a threshold of 0, and it is no published price."""
    engine = started_engine(at(12, 10), 50.0)
    engine.price_provider.providers[0].sells_nothing = True
    on, attributes = _stop(_publish(engine, at(12, 10), price=lambda local: 0.5))
    assert on is False and attributes["reason"] == "no_prices" and attributes["sell_price"] is None


def test_a_fixed_solar_sell_price_is_never_stopped_for_a_negative_hourly_price() -> None:
    """sell_value() with a fixed price: fixed - hourly price, so a negative hourly price makes the sale worth more."""
    engine = started_engine(at(12, 10), 50.0, options={"production_price": 0.3})
    assert engine.sell_value(NEGATIVE - 0.03) > 0.3
    on, attributes = _stop(_publish(engine, at(12, 10)))
    assert on is False and attributes["reason"] == "fixed_price"


def test_a_planned_sale_goes_first() -> None:
    """force_discharge is a sale the plan chose on purpose: the export is not stopped under it. Every other action follows the price."""
    engine = started_engine(at(12, 10), 50.0)
    engine.last_powerwall_action = engine._published_action = "force_discharge"
    on, attributes = _stop(_publish(engine, at(12, 10)))
    assert on is False and attributes["reason"] == "force_discharge"
    for action in ("discharge_allowed", "force_solar_only_charging", "blocked_solar_charge", "grid_charging", "battery_stopped"):
        engine.last_powerwall_action = engine._published_action = action
        assert _publish(engine, at(12, 10)).states[KEY] is True, action


def test_the_action_is_the_one_sent_to_the_inverter() -> None:
    """A test of the user's automation holds discharge_allowed while the plan says force_discharge: nothing is sold, so it follows the price."""
    engine = started_engine(at(12, 10), 50.0)
    engine.last_powerwall_action, engine._published_action = "force_discharge", "discharge_allowed"
    assert _publish(engine, at(12, 10)).states[KEY] is True
    engine.last_powerwall_action, engine._published_action = "discharge_allowed", "force_discharge"
    assert _stop(_publish(engine, at(12, 10)))[1]["reason"] == "force_discharge"


def test_a_failure_is_off_with_its_reason_and_the_other_values_are_still_published(monkeypatch) -> None:
    engine = started_engine(at(12, 10), 50.0)

    def broken():
        raise RuntimeError("broke")

    monkeypatch.setattr(engine, "_export_stop_period", broken)
    result = _publish(engine, at(1, 30), settings={**ON, "price_hours_per_day": 3})
    on, attributes = _stop(result)
    assert on is False and attributes["reason"] == "error" and attributes["valid_until"]
    assert attributes["sell_price"] is None and attributes["period_end"] is None
    assert result.states["cheap_now"] is True


def test_the_settings_are_not_part_of_the_plan() -> None:
    assert {"export_stop_enabled", "export_stop_threshold", "export_stop_max_per_day"} <= set(LIVE_SETTINGS)
    engine = started_engine(at(12, 10), 50.0)
    hashes = {
        engine.run_job(snapshot(at(12, 10), 50.0, settings), engine.plan_inputs_hash).value
        for settings in ({}, ON, {"export_stop_enabled": False, "export_stop_threshold": -2.0, "export_stop_max_per_day": 1})
    }
    assert len(hashes) == 1


def test_the_plan_publishes_it_after_every_calculation() -> None:
    engine = started_engine(at(12, 10), 50.0)

    def job():
        engine.update_grid_prices()
        return engine.charge_if_needed(True)

    result = engine.run_job(_snap(at(12, 10)), job)
    assert result.error is None, result.error
    assert result.states[KEY] is (result.states["powerwall_action"] != "force_discharge")


# ---------------------------------------------------------------------- #
# The stops of the day
# ---------------------------------------------------------------------- #


def test_several_runs_in_one_period_are_one_stop() -> None:
    engine = started_engine(at(12), 50.0)
    for minute in (0, 5, 10):
        assert _stop(_publish(engine, at(12, minute), minutes=15))[1]["stops_today"] == 1
    # off and on again inside the same period (a sale came and went): still the same stop
    engine.last_powerwall_action = engine._published_action = "force_discharge"
    assert _publish(engine, at(12, 11), minutes=15).states[KEY] is False
    engine.last_powerwall_action = engine._published_action = "discharge_allowed"
    assert _stop(_publish(engine, at(12, 12), minutes=15))[1]["stops_today"] == 1
    # the next quarter goes on from it
    assert _stop(_publish(engine, at(12, 15), minutes=15))[1]["stops_today"] == 1


def test_at_most_the_stops_of_the_day_start() -> None:
    engine = started_engine(at(12), 50.0)
    settings = {**ON, "export_stop_max_per_day": 2}
    seen = []
    for minute in (0, 15, 30, 45, 60, 90):
        on, attributes = _stop(_publish(engine, at(12) + datetime.timedelta(minutes=minute), settings, alternating, 15))
        seen.append((on, attributes["reason"], attributes["stops_today"]))
    assert seen == [
        (True, "stopping", 1), (False, "price_ok", 1), (True, "stopping", 2), (False, "price_ok", 2),
        (False, "daily_limit", 2), (False, "daily_limit", 2),
    ]


def test_a_stop_going_on_runs_to_its_end_past_the_limit() -> None:
    engine = started_engine(at(12), 50.0)
    settings = {**ON, "export_stop_max_per_day": 1}
    price = lambda local: 1.0 if (local.hour, local.minute) == (12, 30) else NEGATIVE  # noqa: E731
    assert [_stop(_publish(engine, at(12, minute), settings, price, 15))[1]["reason"] for minute in (0, 15, 30, 45)] == [
        "stopping", "stopping", "price_ok", "daily_limit",
    ]


def test_a_new_day_starts_from_none() -> None:
    engine = started_engine(at(22), 50.0)
    settings = {**ON, "export_stop_max_per_day": 1}
    assert _publish(engine, at(22), settings, alternating, 15).states[KEY] is True
    assert _stop(_publish(engine, at(22, 30), settings, alternating, 15))[1]["reason"] == "daily_limit"
    tomorrow = DAY + datetime.timedelta(days=1)
    on, attributes = _stop(_publish(engine, at(0, 30, tomorrow), settings, alternating, 15))
    assert on is True and attributes["stops_today"] == 1
    assert engine.analysis_db["export_stop"]["date"] == tomorrow.isoformat()


def test_a_stop_over_midnight_is_the_first_stop_of_the_new_day() -> None:
    engine = started_engine(at(23, 45), 50.0)
    settings = {**ON, "export_stop_max_per_day": 1}
    assert _stop(_publish(engine, at(23, 45), settings, minutes=15))[1]["stops_today"] == 1
    tomorrow = DAY + datetime.timedelta(days=1)
    on, attributes = _stop(_publish(engine, at(0, 0, tomorrow), settings, minutes=15))
    assert on is True and attributes["stops_today"] == 1  # the same run, counted on the new day too
    price = lambda local: 1.0 if (local.hour, local.minute) == (0, 15) else NEGATIVE  # noqa: E731
    assert _stop(_publish(engine, at(0, 15, tomorrow), settings, price, 15))[1]["reason"] == "price_ok"
    assert _stop(_publish(engine, at(0, 30, tomorrow), settings, price, 15))[1]["reason"] == "daily_limit"


def test_the_spring_gap_is_no_gap_between_two_periods() -> None:
    """01:45 and 03:00 on the day the clocks go forward are next to each other in real time: one stop."""
    engine = started_engine(at(1, 50, SPRING), 50.0)
    assert _stop(_publish(engine, at(1, 50, SPRING), minutes=15))[1]["period_end"] == "2026-03-29T03:00+02:00"
    on, attributes = _stop(_publish(engine, at(3, 5, SPRING), minutes=15))
    assert on is True and attributes["stops_today"] == 1


def test_the_repeated_autumn_hour_is_one_run() -> None:
    """02:45 summer time and 02:00 winter time are next to each other in real time, though their clock times are not."""
    engine = started_engine(at(2, 50, AUTUMN), 50.0)
    first = _stop(_publish(engine, at(2, 50, AUTUMN), minutes=15))[1]
    assert first["period_end"] == "2026-10-25T02:00+01:00"
    on, attributes = _stop(_publish(engine, at(2, 5, AUTUMN, fold=1), minutes=15))
    assert on is True and attributes["stops_today"] == 1 and attributes["period_end"] == "2026-10-25T02:15+01:00"


def test_the_count_of_a_25_hour_day_is_one_local_date() -> None:
    engine = started_engine(at(0, 30, AUTUMN), 50.0)
    seen = []
    for moment in (at(0, 30, AUTUMN), at(2, 30, AUTUMN), at(2, 30, AUTUMN, fold=1), at(23, 30, AUTUMN)):
        on, attributes = _stop(_publish(engine, moment, {**ON, "export_stop_max_per_day": 3}, alternating, 15))
        seen.append((on, attributes["stops_today"]))
    # the two passes of 02:30 are two stops (an hour apart in real time), and the fourth is the daily limit of the one date
    assert seen == [(True, 1), (True, 2), (True, 3), (False, 3)]


def test_the_count_survives_a_restart() -> None:
    engine = started_engine(at(12), 50.0)
    settings = {**ON, "export_stop_max_per_day": 2}
    _publish(engine, at(12), settings, alternating, 15)
    saved = _publish(engine, at(12, 30), settings, alternating, 15).db_saves["analysis"]
    restarted = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert restarted.run_job(snapshot(at(12, 40), 50.0), restarted.startup, {"analysis": decode(saved)}).error is None
    assert _stop(_publish(restarted, at(12, 40), settings, alternating, 15))[1]["stops_today"] == 2
    assert _stop(_publish(restarted, at(13), settings, alternating, 15))[1]["reason"] == "daily_limit"


def test_the_count_is_saved_only_when_it_changes() -> None:
    engine = started_engine(at(12), 50.0)
    assert "analysis" in _publish(engine, at(12), minutes=15).db_saves
    assert "analysis" not in _publish(engine, at(12, 5), minutes=15).db_saves
    assert "analysis" not in _publish(engine, at(12, 5), settings=OFF_STOP, minutes=15).db_saves


def test_an_old_backup_without_the_data_and_a_broken_one_load() -> None:
    engine = started_engine(at(12), 50.0)
    engine.load_analysis_db({"hours": {}})
    assert "export_stop" not in engine.analysis_db
    engine.load_analysis_db({"export_stop": {"date": 7, "stops": "x", "last_start": at(12), "hours": ["x", at(12, 30), at(11)]}})
    assert engine.analysis_db["export_stop"] == {"date": None, "stops": 0, "last_start": None, "last_end": None, "hours": [at(11)]}
    assert _stop(_publish(engine, at(12)))[1]["stops_today"] == 1


# ---------------------------------------------------------------------- #
# The hours with a stop: the sun was cut on purpose
# ---------------------------------------------------------------------- #


def test_the_hours_with_a_stop_are_remembered_for_15_days() -> None:
    engine = started_engine(at(12), 50.0)
    old, kept = at(12, day=DAY - datetime.timedelta(days=16)), at(12, day=DAY - datetime.timedelta(days=15))
    engine.analysis_db["export_stop"] = {"date": None, "stops": 0, "last_start": None, "last_end": None, "hours": [old, kept]}
    _publish(engine, at(12, 40), minutes=15)
    assert engine.analysis_db["export_stop"]["hours"] == [kept, at(12)]
    assert engine.export_stop_hour(at(12, 59)) and engine.export_stop_hour(at(12).replace(tzinfo=TZ))
    assert not engine.export_stop_hour(at(11))
    # an hour that was off is not remembered
    _publish(engine, at(13, 10), settings=OFF_STOP)
    assert not engine.export_stop_hour(at(13))


def _solar_rows(engine: BattMindEngine, hour: int) -> list:
    return [row for rows in engine.solar_available_db.get(hour, {}).values() for row in rows if row[0].date() == DAY]


def _consumption_rows(engine: BattMindEngine, hour: int) -> list:
    return [row for row in engine.power_values_db.get(hour, {}).get("power_consumption", []) if row[0].date() == DAY]


def test_an_hour_with_a_stop_is_left_out_of_the_solar_history_but_not_out_of_the_consumption() -> None:
    engine = started_engine(at(3, 30), 50.0, options=SOLAR_OPTIONS)
    _publish(engine, at(12, 10))  # the hourly period 12:00-13:00 is stopped
    for hour in (11, 12):
        snap = hour_snapshot(hour)
        snap.buffers = {**_buffers(), **snap.buffers}
        result = engine.run_job(snap, engine.hour_end, at(hour))
        assert result.error is None, result.error
    assert _solar_rows(engine, 11) and not _solar_rows(engine, 12)
    assert _consumption_rows(engine, 11) and _consumption_rows(engine, 12)


def test_an_hour_with_a_stop_is_left_out_of_the_solar_correction_whatever_the_option() -> None:
    assert skip_reason(True, export_stopped=True) == "export_stop" and skip_reason(False, export_stopped=True) == "gap"
    for limited in (False, True):
        engine = engine_with(stored(), limited=limited)
        record(engine, 10, raw={11: 2.5})
        record(engine, 11, raw={12: 2.5})
        _publish(engine, at(12, 10))
        record(engine, 12)
        pairs = engine.analysis_db["solar_correction"]["pairs"]
        assert "skip" not in pairs[key(11)] and pairs[key(12)]["skip"] == "export_stop"
        assert solar_factor(pairs, DAY, limited)["excluded"]["export_stop"] == 1
