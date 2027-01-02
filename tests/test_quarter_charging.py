"""Charging on 15 minute prices: which periods of an hour a plan charges in, and when the charge runs.

The plan chooses its hours on the average price of each hour (the same hours as on hourly prices); inside an hour it uses
the cheapest periods that have not ended, and the charge runs in the period it is planned for, not from the hour's start.
"""
from __future__ import annotations

import datetime
from collections import defaultdict

import pytest

from custom_components.battmind.utils.helpers import reset_time_to_hour

from .engine_helpers import TZ
from .planner_helpers import OFF
from .test_reference_scenarios import _run

RULE_ONLY = {**OFF, "cheapest_hour_fill_planner": True}
ONE_KW = {"powerwall_charging_power_limit": 1000}


def _sessions(engine, rule: str | None = None) -> dict[datetime.datetime, float]:
    return {
        timestamp: float(session["kWh"]) for timestamp, session in engine.charge_hours.items()
        if isinstance(timestamp, datetime.datetime) and (rule is None or session.get(rule))
    }


def _per_hour(sessions: dict[datetime.datetime, float]) -> dict[datetime.datetime, float]:
    hours: dict[datetime.datetime, float] = defaultdict(float)
    for timestamp, kwh in sessions.items():
        hours[reset_time_to_hour(timestamp)] += kwh
    return {hour: round(kwh, 2) for hour, kwh in hours.items()}


def test_cheapest_periods_rule_charges_the_hours_of_hourly_prices_in_their_cheapest_quarters() -> None:
    """15 minute prices whose hourly averages are the hourly prices: the rule picks the same hours, and inside each hour
    it books the cheapest quarters that have not ended (it used to look for its cheap periods among the quarters and
    book one quarter of every hour of the evening, at whatever minute the lowest quarter had). A quarter that costs more
    than *increase for cheapest price* above the cheapest hour is left out, so an hour can get less than on hourly
    prices, never more. A quarter is also left out where the battery has no room left (grid_headroom_kwh), which the
    15 kWh battery here never reaches."""
    # a battery with room for every charge of the rule: a quarter is left out only for its price, not for lack of room
    options = {**ONE_KW, "powerwall_battery_size": 15.0}
    hourly, _, now = _run(0, 20, RULE_ONLY, options=options)
    quarters, _, _ = _run(0, 20, RULE_ONLY, quarters=True, shaped=True, options=options)
    current_hour = reset_time_to_hour(now)
    threshold = quarters.number("cheapest_price_rise_threshold")

    # the other rules (most_expensive_planner) pick periods of their own; this compares what this rule books
    rule = "cheapest_hour_fill_planner"
    expected = {hour: kwh for hour, kwh in _per_hour(_sessions(hourly, rule)).items() if hour > current_hour}
    booked = _sessions(quarters, rule)
    got = {hour: kwh for hour, kwh in _per_hour(booked).items() if hour > current_hour}
    assert expected and got.keys() == expected.keys(), (sorted(got), sorted(expected))
    assert sum(got.values()) >= 0.7 * sum(expected.values()), (got, expected)

    buy = quarters.price_provider.get_buy_prices()
    cheapest_hour = min(price for timestamp, price in hourly.price_provider.get_buy_prices().items() if timestamp >= current_hour)
    for hour, kwh in got.items():
        assert kwh <= expected[hour] + 0.02, (hour, kwh, expected[hour])
        slots = [timestamp for timestamp in buy if reset_time_to_hour(timestamp) == hour]
        chosen = [timestamp for timestamp in slots if timestamp in booked]
        others = [timestamp for timestamp in slots if timestamp not in booked]
        assert chosen
        if others:
            assert max(buy[timestamp] for timestamp in chosen) <= min(buy[timestamp] for timestamp in others), (hour, chosen)
        if kwh < expected[hour] - 0.02:
            # what is left out is over the limit
            assert all(buy[timestamp] - cheapest_hour > threshold for timestamp in others), (hour, others)


def test_cheapest_periods_rule_never_books_a_quarter_that_has_ended() -> None:
    """At 00:30 the quarters 00:00 and 00:15 are over: nothing is booked in them."""
    engine, _, now = _run(0, 20, RULE_ONLY, quarters=True, shaped=True, options=ONE_KW)
    provider = engine.price_provider
    ended = [timestamp for timestamp in _sessions(engine) if provider.buy_period_end(timestamp) <= now]
    assert not ended, ended


def _at(hour: int, minute: int = 0, days: int = 0) -> datetime.datetime:
    from .engine_helpers import DAY

    return datetime.datetime.combine(DAY + datetime.timedelta(days=days), datetime.time(hour, minute))


def _matched(engine, moment: datetime.datetime):
    engine.now = lambda: moment
    try:
        return engine.current_hour_in_charge_hours()
    finally:
        del engine.now


def test_a_charge_session_runs_in_its_own_quarter_not_from_the_start_of_the_hour() -> None:
    engine, _, _ = _run(0, 60, {}, quarters=True, shaped=True)
    session = {"Cost": 0.3, "kWh": 1.0, "battery_level": 5.0, "Price": 0.3, "cheapest_hour_fill_planner": True}
    engine.charge_hours = {_at(5, 30): session}
    assert _matched(engine, _at(5, 0)) is None
    assert _matched(engine, _at(5, 29)) is None
    assert _matched(engine, _at(5, 30)) == _at(5, 30)
    assert _matched(engine, _at(5, 44)) == _at(5, 30)
    assert _matched(engine, _at(5, 45)) is None


def test_an_hour_filled_from_the_price_history_is_charged_the_whole_hour() -> None:
    """An hour without prices of its own next to 15 minute prices (filled from the price history) is one period: the
    session at :00 charges until the hour ends."""
    engine, _, _ = _run(0, 60, {}, quarters=True)
    provider = engine.price_provider
    for timestamp in [timestamp for timestamp in provider.buy_prices if reset_time_to_hour(timestamp) == _at(4)]:
        del provider.buy_prices[timestamp]
    assert provider.buy_period_end(_at(4)) == _at(5)
    engine.charge_hours = {_at(4): {"Cost": 0.1, "kWh": 1.0, "battery_level": 5.0, "Price": 0.1, "cheapest_hour_fill_planner": True}}
    assert all(_matched(engine, _at(4, minute)) == _at(4) for minute in (0, 15, 30, 59))
    assert _matched(engine, _at(5)) is None


def test_the_optimiser_charges_a_partial_hour_in_its_cheapest_quarters() -> None:
    """The optimiser plans on the average price of each hour; the kWh of a charge hour are put in the cheapest quarters of
    the hour that have not ended, each at its own price (it used to be one session at :00 that ran from the dearest
    quarter of the hour)."""
    engine, _, now = _run(0, 60, {}, quarters=True, shaped=True)
    assert engine.optimizer_shadow.get("controls")
    buy = engine.price_provider.get_buy_prices()
    sessions = _sessions(engine)
    assert sessions
    for hour, kwh in _per_hour(sessions).items():
        chosen = [timestamp for timestamp in sessions if reset_time_to_hour(timestamp) == hour]
        live = [timestamp for timestamp in buy if reset_time_to_hour(timestamp) == hour and engine.price_provider.buy_period_end(timestamp) > now]
        assert set(chosen) <= set(live), (hour, chosen)
        others = [timestamp for timestamp in live if timestamp not in chosen]
        if others:
            assert max(buy[timestamp] for timestamp in chosen) <= min(buy[timestamp] for timestamp in others), (hour, chosen)
        for timestamp in chosen:
            assert engine.charge_hours[timestamp]["Price"] == pytest.approx(buy[timestamp], abs=0.005)
    # a partial hour (less than the hour takes) starts in the cheapest quarter (:30 in this price shape), not at :00
    partial = [hour for hour, kwh in _per_hour(sessions).items() if hour > reset_time_to_hour(now) and kwh < engine.max_kwh_charging - 0.01]
    assert partial
    assert all(min(timestamp for timestamp in sessions if reset_time_to_hour(timestamp) == hour).minute == 30 for hour in partial), partial


@pytest.mark.parametrize(("interval", "extra"), [
    ("1", None), ("5", None), ("15", [5, 10, 20, 25, 35, 40, 50, 55]), ("10", [5, 15, 25, 35, 45, 55]),
    ("20", [5, 10, 15, 25, 30, 35, 45, 50, 55]), ("30", [5, 10, 15, 20, 25, 35, 40, 45, 50, 55]),
    ("4", [5, 10, 15, 25, 30, 35, 45, 50, 55]),
])
def test_the_planner_runs_at_every_price_period_start(monkeypatch, interval: str, extra: list[int] | None) -> None:
    """A session planned for a price period starts and ends on it: an interval that misses period starts (a quarter, 10 or 5
    minutes) gets a run at them."""
    from types import SimpleNamespace

    from custom_components.battmind.coordinator import events

    calls = []
    signals = []
    monkeypatch.setattr(events, "async_track_time_change", lambda hass, action, **kwargs: calls.append(kwargs) or (lambda: None))
    monkeypatch.setattr(events, "async_dispatcher_connect", lambda hass, signal, action: signals.append((signal, action)) or (lambda: None))
    overview_handler = object()  # the battery's handler of a load change: the listener must be this one, not a stand-in
    coordinator = SimpleNamespace(config={"cron_interval": interval}, hass=None, entry=SimpleNamespace(entry_id="entry-1"), _unsubs=[], _handle_cron=None, _handle_hour_end=None, _handle_price_update=None, _handle_period_start=None, _flexible_overview_changed=overview_handler, _register_price_entities=lambda: None)
    events.CoordinatorEvents._register_triggers(coordinator)
    assert signals == [(events.SIGNAL_FLEXIBLE_OVERVIEW.format(entry_id="entry-1"), overview_handler)]
    cron = [kwargs["minute"] for kwargs in calls if kwargs["minute"] not in (59, 2)]
    assert cron[0] == f"/{interval}"
    assert (cron[1] if len(cron) > 1 else None) == extra


def test_an_extra_run_only_happens_when_a_price_period_starts() -> None:
    """The extra runs at the minutes the interval misses only plan when a buy or a sell price period starts then (hourly
    prices: never), and do when the prices can not be read."""
    from types import SimpleNamespace

    from custom_components.battmind.coordinator import events

    def ticks(provider) -> int:
        runs = []
        coordinator = SimpleNamespace(price_provider=provider, async_request_charge=lambda: runs.append(1))
        events.CoordinatorEvents._handle_period_start(coordinator, _at(2, 20).replace(tzinfo=TZ))
        return len(runs)

    def provider(buy: datetime.datetime, sell: datetime.datetime):
        # the period starts of all prices, the forecast's too
        return SimpleNamespace(get_buy_prices=lambda: {buy: 1.0, _at(3): 1.0}, get_sell_prices=lambda: {sell: 0.5})

    class Broken:
        def get_buy_prices(self):
            raise RuntimeError("dictionary changed size during iteration")

    assert ticks(provider(_at(2, 15), _at(2))) == 0
    assert ticks(provider(_at(2, 20), _at(2))) == 1  # a 10 minute buy period
    assert ticks(provider(_at(2), _at(2, 20))) == 1  # a sell period
    assert ticks(None) == 0
    assert ticks(Broken()) == 1


def test_split_hour_charge_fills_the_cheapest_quarters_and_keeps_an_hourly_hour_whole() -> None:
    from types import SimpleNamespace

    engine, _, _ = _run(0, 60, {}, quarters=True, shaped=True)
    buy = engine.price_provider.get_buy_prices()
    ctx = SimpleNamespace(grid_prices=buy, charging_plan=engine.plan, current_hour=_at(0), max_kwh_charging=engine.max_kwh_charging)
    engine.now = lambda: _at(0, 30)
    try:
        quarter = engine.max_kwh_charging / 4
        # 1.5 quarters of charge in 03: the cheapest quarter (:30) full, the rest in the next cheapest (:15)
        parts = engine.split_hour_charge(ctx, _at(3), 1.5 * quarter, 9.99)
        assert [(timestamp, round(kwh, 3)) for timestamp, kwh, _price in parts] == [(_at(3, 15), round(0.5 * quarter, 3)), (_at(3, 30), round(quarter, 3))]
        assert all(price == buy[timestamp] for timestamp, _kwh, price in parts)
        # a remainder of a few Wh goes with the quarter before it
        parts = engine.split_hour_charge(ctx, _at(3), quarter + 0.05, 9.99)
        assert [(timestamp, round(kwh, 3)) for timestamp, kwh, _price in parts] == [(_at(3, 30), round(quarter + 0.05, 3))]
        # the hour going on: 00:00 and 00:15 are over; more than its two quarters take is spread over them
        parts = engine.split_hour_charge(ctx, _at(0), 3 * quarter, 9.99)
        assert sorted(timestamp for timestamp, _kwh, _price in parts) == [_at(0, 30), _at(0, 45)]
        assert sum(kwh for _timestamp, kwh, _price in parts) == pytest.approx(3 * quarter)
        # at 00:50 only 00:45 is left: its own price, not the hour's
        engine.now = lambda: _at(0, 50)
        assert engine.split_hour_charge(ctx, _at(0), 0.5, 9.99) == [(_at(0, 45), 0.5, buy[_at(0, 45)])]
    finally:
        del engine.now
    # hourly prices: one entry at the hour's price
    hourly, _, _ = _run(0, 60, {})
    ctx = SimpleNamespace(grid_prices=hourly.price_provider.get_buy_prices(), charging_plan=hourly.plan, current_hour=_at(0), max_kwh_charging=hourly.max_kwh_charging)
    hourly.now = lambda: _at(0, 30)
    try:
        assert hourly.split_hour_charge(ctx, _at(3), 2.0, 1.23) == [(_at(3), 2.0, 1.23)]
    finally:
        del hourly.now


@pytest.mark.parametrize("rules", [True, False])
def test_a_charge_hour_never_discharges_in_its_other_quarters(rules: bool) -> None:
    """A session is for its own quarter: the hour's other quarters hold the battery, they never discharge it (a charge planned at
    07:15 used to leave 07:00 a discharge hour, so the battery discharged at 07:00 and was charged again at 07:15)."""
    settings = RULE_ONLY | {"most_expensive_planner": True} if rules else {}
    engine, _, now = _run(0, 20, settings, quarters=True, shaped=True, options=ONE_KW)
    hours = {reset_time_to_hour(timestamp) for timestamp in _sessions(engine)}
    for day in (0, 1):
        discharging = engine.plan[day]["discharge_timestamps"]
        assert not [timestamp for timestamp in discharging if reset_time_to_hour(timestamp) in hours]
    # and what is published: every quarter of a charge hour of today charges or holds
    for hour in sorted(hour for hour in hours if hour.date() == now.date() and hour > reset_time_to_hour(now)):
        for minute in (0, 15, 30, 45):
            engine.now = lambda moment=hour.replace(minute=minute): moment
            try:
                charging = engine.current_hour_in_charge_hours() is not None
                discharge = engine._current_hour_in("discharge_timestamps") is not None
            finally:
                del engine.now
            assert charging or not discharge, (hour, minute)


def test_a_charge_session_clears_what_else_its_hour_planned() -> None:
    """A session runs in its own period and the rest of its hour holds: discharging, a hold of discharging, a sale of old
    energy and a block of solar charging planned in the hour before the charge are removed (the max. age rule of one day
    runs before rules of the next day that can still add a charge in the hour)."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.support import FutureSupport

    hour = _at(2)
    other = _at(3)
    day = {
        "charging_sessions": {},
        "discharge_timestamps": [hour, hour.replace(minute=45), other],
        "blocked_discharge_timestamps": {hour: "held", other: "held"},
        "force_powerwall_max_hours_old_discharge_timestamps": {hour: {"kwh": 1.0}, other: {"kwh": 1.0}},
        "blocked_solar_charge_timestamps": {hour.replace(minute=15): "blocked", other: "blocked"},
    }
    ctx = SimpleNamespace(charging_plan={0: day}, charge_hours={hour.replace(minute=30): {"kWh": 1.0}})
    FutureSupport.add_charging_session_to_day(SimpleNamespace(), ctx, hour.replace(minute=30), 0, reason="why")
    assert day["discharge_timestamps"] == [other]
    assert list(day["blocked_discharge_timestamps"]) == [other]
    assert list(day["force_powerwall_max_hours_old_discharge_timestamps"]) == [other]
    assert list(day["blocked_solar_charge_timestamps"]) == [other]
    assert day["charging_sessions"][hour.replace(minute=30)]["reason"] == "why"


@pytest.mark.parametrize("quarters", [True, False], ids=["quarters", "hourly"])
def test_the_plan_is_made_again_when_a_price_period_starts(quarters: bool) -> None:
    """A session runs in its own price period: when a period starts, the plan is made again (so the rest of the hour can book
    what an ended period left), also when nothing else changed. Hourly prices give no extra plan."""
    from .planner_helpers import realistic_snapshot

    engine, _, now = _run(2, 20, {}, quarters=quarters)

    def plan_hash(minute: int) -> str:
        return engine.run_job(realistic_snapshot(now.replace(minute=minute), 20.0, quarters=quarters), engine.plan_inputs_hash).value

    assert plan_hash(5) == plan_hash(10)
    assert (plan_hash(10) != plan_hash(20)) is quarters


def test_the_period_going_on_takes_only_what_is_left_of_it() -> None:
    """The price period going on has only its minutes left: at 00:40 the quarter 00:30 takes a third of a quarter, and at
    00:30 on hourly prices the hour takes half an hour (both took the whole period, as if it had just begun). A later
    period is whole."""
    engine, _, _ = _run(0, 60, {}, quarters=True, shaped=True)
    quarter = engine.max_kwh_charging / 4
    engine.now = lambda: _at(0, 40)
    try:
        _, running = engine.kwh_available_in_hour({}, engine.plan, _at(0), engine.max_kwh_charging, _at(0, 30))
        _, later = engine.kwh_available_in_hour({}, engine.plan, _at(0), engine.max_kwh_charging, _at(0, 45))
    finally:
        del engine.now
    assert running == pytest.approx(quarter / 3) and later == pytest.approx(quarter)
    hourly, _, _ = _run(0, 60, {})
    hourly.now = lambda: _at(0, 30)
    try:
        _, running = hourly.kwh_available_in_hour({}, hourly.plan, _at(0), hourly.max_kwh_charging, _at(0))
    finally:
        del hourly.now
    assert running == pytest.approx(hourly.max_kwh_charging / 2)
    # the solar surplus of the hour going on is already only that of its minutes left: it comes off what is left of the
    # rate (half an hour of charging less 1.0 kWh of sun), like the optimiser
    hourly.now = lambda: _at(0, 30)
    hourly.solar_kwh_in_hour = lambda *args: 1.0
    try:
        _, running = hourly.kwh_available_in_hour({}, hourly.plan, _at(0), hourly.max_kwh_charging, _at(0))
    finally:
        del hourly.now, hourly.solar_kwh_in_hour
    assert running == pytest.approx(hourly.max_kwh_charging / 2 - 1.0)


def test_split_hour_charge_gives_the_period_going_on_only_what_is_left_of_it() -> None:
    """At 00:40 the quarter 00:30 (the cheapest) takes a third of a quarter and the rest goes to 00:45; more than the hour
    has left is spread in proportion to what each period takes."""
    from types import SimpleNamespace

    engine, _, _ = _run(0, 60, {}, quarters=True, shaped=True)
    buy = engine.price_provider.get_buy_prices()
    ctx = SimpleNamespace(grid_prices=buy, charging_plan=engine.plan, current_hour=_at(0), max_kwh_charging=engine.max_kwh_charging)
    quarter = engine.max_kwh_charging / 4
    engine.now = lambda: _at(0, 40)
    try:
        parts = {timestamp: kwh for timestamp, kwh, _price in engine.split_hour_charge(ctx, _at(0), quarter, 9.99)}
        over = {timestamp: kwh for timestamp, kwh, _price in engine.split_hour_charge(ctx, _at(0), 2 * quarter, 9.99)}
    finally:
        del engine.now
    assert parts == {_at(0, 30): pytest.approx(quarter / 3), _at(0, 45): pytest.approx(2 * quarter / 3)}
    assert over[_at(0, 45)] == pytest.approx(3 * over[_at(0, 30)]) and sum(over.values()) == pytest.approx(2 * quarter)


def test_a_charge_near_the_end_of_the_period_going_on_is_still_planned() -> None:
    """Two minutes before the hour ends (hourly prices) the hour takes 2/60 of the charge rate. The session is still planned
    (the least a session takes is scaled the same way), so the battery does not switch from charging to idle for the last
    minutes of the period."""
    hourly, _, _ = _run(0, 60, {})
    hourly.now = lambda: _at(0, 58)
    try:
        charge_hours: dict = {}
        _, available = hourly.kwh_available_in_hour(charge_hours, hourly.plan, _at(0), hourly.max_kwh_charging, _at(0))
        hourly.add_to_charge_hours(
            charge_hours, hourly.config, 0.9, lambda kwh: kwh * 10.0, hourly.max_kwh_charging, "test", lambda level: level / 10.0, "kr/kWh",
            5.0, 0.0, 0.0, _at(0), 1.0, available,
        )
    finally:
        del hourly.now
    assert charge_hours[_at(0)]["kWh"] == pytest.approx(hourly.max_kwh_charging * 2 / 60, abs=0.01)


def test_split_hour_charge_fills_periods_that_take_less_than_the_smallest_split() -> None:
    """Where the battery tapers a quarter can take less than SPLIT_MIN_KWH: the charge fills the quarters one by one at what
    each takes (the first quarter used to get the rest of the hour spread on top of its own share)."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.charging import SPLIT_MIN_KWH

    engine, _, _ = _run(0, 60, {}, quarters=True, shaped=True)
    ctx = SimpleNamespace(grid_prices=engine.price_provider.get_buy_prices(), charging_plan=engine.plan, current_hour=_at(0), max_kwh_charging=engine.max_kwh_charging)
    engine.taper_rate_at = lambda *args: 0.2  # 0.05 kWh per quarter
    assert 0.05 < SPLIT_MIN_KWH
    engine.now = lambda: _at(0, 30)
    try:
        parts = engine.split_hour_charge(ctx, _at(3), 0.2, 9.99)
    finally:
        del engine.now
    assert len(parts) == 4 and all(kwh == pytest.approx(0.05) for _timestamp, kwh, _price in parts), parts


def test_the_plan_publishes_how_long_each_charge_and_sale_period_is() -> None:
    """charge_periods and force_discharge_periods: each session or sale with the end of its own price period (a quarter on 15
    minute prices), for the price chart; charge_timestamps and force_discharge_timestamps stay as they are."""
    engine, result, _ = _run(0, 20, RULE_ONLY | {"most_expensive_planner": True}, quarters=True, shaped=True, options=ONE_KW)
    published = result.attributes["powerwall_action"]
    charges = published["charge_periods"]
    assert charges and [period["start"] for period in charges] == sorted(published["charge_timestamps"])
    assert all(period["end"] == engine.price_provider.buy_period_end(period["start"]) for period in charges)
    assert any(period["end"] - period["start"] == datetime.timedelta(minutes=15) for period in charges)
    sales = published["force_discharge_periods"]
    assert [period["start"] for period in sales] == sorted(published["force_discharge_timestamps"])
    # a sale runs for its hour's sell period length (planning.py current_period_in_force_discharge)
    assert sales and all(period["end"] - period["start"] == datetime.timedelta(minutes=60 / engine.price_provider.sell_periods_in_hour(period["start"])) for period in sales)
    hourly, result, _ = _run(0, 20, RULE_ONLY, options=ONE_KW)
    charges = result.attributes["powerwall_action"]["charge_periods"]
    assert charges and all(period["end"] - period["start"] == datetime.timedelta(hours=1) for period in charges)


def test_the_last_minutes_of_the_period_going_on_do_not_stop_a_rule_from_charging_later_periods() -> None:
    """At 00:43 the quarter 00:30 has two minutes left: a few Wh, too little to be worth a session. Most expensive hours
    skips that period and books the later ones; before, a period that small ended the rule's search for the hour, so none
    of the later periods were charged until the next quarter started (1 kW charger, 15 minute prices)."""
    from custom_components.battmind.const import build_config
    from custom_components.battmind.engine import BattMindEngine

    from .engine_helpers import DAY, OPTIONS, TEXTS, _power_values_db
    from .planner_helpers import realistic_snapshot

    def booked(minute: int) -> dict:
        now = datetime.datetime.combine(DAY, datetime.time(0, minute))
        engine = BattMindEngine(build_config({**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 2, **ONE_KW}), "test", TEXTS)
        assert engine.run_job(realistic_snapshot(now, 20, quarters=True), engine.startup, {"power_values": _power_values_db()}).error is None
        settings = {**OFF, "most_expensive_planner": True}
        assert engine.run_job(realistic_snapshot(now, 20, settings, quarters=True), engine.charge_if_needed, True).error is None
        return _sessions(engine, "most_expensive_planner")

    at_the_start = booked(30)
    near_the_end = booked(43)

    def tonight(sessions: dict) -> set:
        return {timestamp for timestamp in sessions if timestamp.date() == DAY and datetime.time(0, 45) <= timestamp.time() < datetime.time(7)}

    assert len(tonight(at_the_start)) == 25  # the scenario charges every quarter from 00:45 to 06:45 for the expensive hours
    # the 00:30 quarter's two minutes are skipped; the night's later periods are booked as at 00:30 (and more, for what 00:30 no longer takes)
    assert tonight(near_the_end) >= tonight(at_the_start)
