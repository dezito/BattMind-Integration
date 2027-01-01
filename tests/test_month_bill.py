"""The expected electricity bill of the month: the rules (utils/month_bill.py) with a backtest on synthetic months, the recording and
the sensor (engine/analysis/month_bill.py), and the dashboard."""
from __future__ import annotations

import datetime
import math
import random
import statistics
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.battmind.const import LIVE_SETTINGS, MONTH_BILL_SENSOR_KEY, NUMBER_SETTINGS, build_config
from custom_components.battmind.engine.analysis.helpers import SCORE_VERSION
from custom_components.battmind.engine.optimizer import OptimizerConfig, OptimizerHour, breakdown, grid_costs
from custom_components.battmind.engine.planner.future.optimizer import FutureOptimizer
from custom_components.battmind.engine.planner.replay import ReplayInputs
from custom_components.battmind.management.dashboard_build import render_dashboard
from custom_components.battmind.utils.month_bill import (
    NO_SELL_PRICE, TOO_FEW_DAYS, USUAL_DAYS, USUAL_MIN_DAYS, clean_bill, day_bill, month_bill, usual_day,
)

from .conftest import PREFIX
from .test_analysis import _run_day
from .test_engine import DAY, OPTIONS, plan, snapshot, started_engine

KEY = MONTH_BILL_SENSOR_KEY
HOUR = datetime.timedelta(hours=1)


def same(price: float) -> float:
    return price


def _row(home: float, solar: float = 0.0, charge: float = 0.0, discharge: float = 0.0, buy=2.0, sell=1.0, **extra) -> dict:
    return {"home": home, "solar": solar, "charge": charge, "discharge": discharge, "buy": buy, "sell": sell, "sv": SCORE_VERSION, **extra}


def _bill(*rows: dict, buy=same, sell=same) -> dict | None:
    return day_bill(list(rows), SCORE_VERSION, buy, sell)


# --- the bill of a day --------------------------------------------------------------------------------------------------


def test_the_bill_of_a_day_is_what_the_house_bought_and_sold() -> None:
    bill = _bill(
        _row(2.0),  # bought 2
        _row(1.0, charge=3.0, buy=1.0),  # bought 4 (the battery too)
        _row(1.0, solar=0.5, discharge=0.25),  # bought 0.25
        _row(1.0, solar=3.0),  # sold 2
        _row(0.5, discharge=2.0, sell=3.0),  # sold 1.5 from the battery
    )
    assert bill == {"n": 5, "paid": 4.0 + 4.0 + 0.5, "earned": 2.0 + 4.5, "bought": 6.25, "sold": 3.5, "other": 0.0}


def test_the_bill_uses_what_a_bought_and_a_sold_kwh_are_worth() -> None:
    bill = _bill(_row(2.0), _row(0.0, solar=1.0), buy=lambda price: price - 0.5, sell=lambda price: 4.0 - price)
    assert bill["paid"] == pytest.approx(3.0) and bill["earned"] == pytest.approx(3.0)


def test_an_hour_with_differing_prices_is_counted_interval_by_interval() -> None:
    slots = [_row(1.0, buy=1.0), _row(1.0, buy=5.0)]
    assert _bill(_row(2.0, slots=slots))["paid"] == pytest.approx(6.0)
    # one interval that sells and one that buys are not netted
    slots = [_row(0.0, solar=1.0, buy=5.0, sell=1.0), _row(1.0, buy=5.0, sell=1.0)]
    assert _bill(_row(1.0, solar=1.0, slots=slots)) | {"n": 0} == {"n": 0, "paid": 5.0, "earned": 1.0, "bought": 1.0, "sold": 1.0, "other": 0.0}


@pytest.mark.parametrize("change", [{"buy": None}, {"gap": True}, {"sun": False}, {"sv": SCORE_VERSION - 1}, {"home": None}, {"solar": math.nan}])
def test_an_hour_without_a_price_or_a_sensor_is_not_known_and_never_0(change: dict) -> None:
    assert _bill(_row(1.0), {**_row(1.0), **change})["n"] == 1
    assert _bill({**_row(1.0), **change}) is None


def test_a_missing_sell_price_matters_only_when_something_was_sold() -> None:
    assert _bill(_row(1.0, sell=None))["paid"] == 2.0  # a house without solar panels has no sell price
    assert _bill(_row(0.0, solar=1.0, sell=None)) == {"n": 0, "paid": 0.0, "earned": 0.0, "bought": 0.0, "sold": 0.0, "other": 0.0, "unsold": 1}
    assert _bill(_row(1.0), _row(0.0, solar=1.0, sell=None)) | {"n": 0} == _bill(_row(1.0)) | {"n": 0, "unsold": 1}
    assert _bill(_row(0.0, solar=1.0, buy=None))["earned"] == 1.0
    # an hour that lacks something else is not a matter of the sell price
    assert _bill(_row(0.0, solar=1.0, sell=None, gap=True)) is None and _bill({**_row(0.0, solar=1.0, sell=None), "home": None}) is None


def test_the_noise_of_the_meters_is_no_sale_that_needs_a_price() -> None:
    assert _bill(_row(1.0, solar=1.02, sell=None)) == {"n": 1, "paid": 0.0, "earned": 0.0, "bought": 0.0, "sold": 0.0, "other": 0.0}
    assert _bill(_row(1.0, solar=1.04, sell=None))["n"] == 1 and _bill(_row(1.0, solar=1.06, sell=None))["n"] == 0
    assert _bill(_row(1.0, solar=1.02))["sold"] == pytest.approx(0.02)  # with a price it is counted as it is
    assert _bill(_row(1.02, solar=1.0, buy=None)) is None  # what is bought is never left out, however little
    # a quarter of an hour has a quarter of it
    for solar, counted in ((0.26, 1), (0.27, 0)):
        slots = [_row(0.25, solar=solar, sell=None, h=0.25), *([_row(0.25, h=0.25)] * 3)]
        assert _bill(_row(1.0, slots=slots))["n"] == counted, solar


def test_a_sale_the_house_would_only_have_made_without_the_other_consumers_is_not_priced() -> None:
    """The hour counts on the bill; what the consumers outside the plan cost in it is not known, and not guessed."""
    bill = _bill(_row(3.0, solar=2.0, ignored=2.0, sell=None), _row(3.0, ignored=1.0, sell=None))
    assert (bill["n"], bill["paid"], bill["other"], bill["other_n"]) == (2, 2.0 + 6.0, 2.0, 1) and "unsold" not in bill
    assert clean_bill(bill)["other_n"] == 1 and clean_bill({**bill, "other_n": 9})["other_n"] == 2
    bills = {date: clean_bill({"n": 24, "paid": 24.0, "earned": 0.0, "other": 4.0, "other_n": 20}) for date in _days(YESTERDAY, 28)}
    assert usual_day(bills, TODAY).other is None and usual_day(bills, TODAY).weekday == pytest.approx(24.0)
    now = datetime.datetime.combine(TODAY, datetime.time(0))
    result = _month(bills, now, _plan(now, 48, 0.1))
    assert result["planned"] == 0.0 and result["hours_planned"] == 0 and result["cost"] == pytest.approx(31 * 24.0)
    # with some days that have it, the others are left out of it; a few are not enough
    bills[YESTERDAY] = _day(24.0, other=12.0)
    assert usual_day(bills, TODAY).other is None
    for offset in range(1, USUAL_MIN_DAYS + 1):
        bills[TODAY - datetime.timedelta(days=offset)] = _day(24.0, other=12.0)
    assert usual_day(bills, TODAY).other == pytest.approx(12.0) and _month(bills, now, _plan(now, 24, 0.1))["planned"] == pytest.approx(14.4)


def test_a_charger_whose_use_is_not_known_leaves_the_hour_on_the_bill() -> None:
    """The house meter has what it took. Only its share of the bill, or on its own meter what it took of the surplus, is not known."""
    bill = _bill(_row(3.0, ignored=None), _row(1.0, ignored=1.0))
    assert (bill["n"], bill["paid"], bill["other"], bill["other_n"]) == (2, 8.0, 2.0, 1)
    assert _bill(_row(3.0, ignored=None, solar=5.0))["sold"] == 2.0
    slots = [_row(1.0, ignored=None), _row(1.0, ignored=0.5)]
    assert _bill(_row(2.0, slots=slots))["other_n"] == 0
    # on its own meter: an hour that bought does not depend on it, one that sold does
    assert _bill(_row(3.0, own=None)) == _bill(_row(3.0))
    empty = {"n": 0, "paid": 0.0, "earned": 0.0, "bought": 0.0, "sold": 0.0, "other": 0.0}
    assert _bill(_row(3.0, solar=5.0, own=None)) == {**empty, "unsold": 1, "own_lost": 1}
    assert _bill(_row(3.0, solar=5.0, own=None, sell=None)) == {**empty, "unsold": 1}  # the price is missing as well
    slots = [_row(1.0, solar=3.0, sell=None), _row(1.0, solar=3.0, own=None)]
    assert _bill(_row(2.0, slots=slots)) == {**empty, "unsold": 1}
    assert _bill(_row(3.0, solar=5.0, own=None, gap=True)) is None and _bill(_row(math.nan, solar=5.0, own=None)) is None
    # the noise of the meters is no sale the charger can have taken something of
    assert _bill(_row(1.0, solar=1.04, own=None)) == {**empty, "n": 1} and _bill(_row(1.0, solar=1.06, own=None))["unsold"] == 1
    assert _bill(_row(3.0, solar=2.0, ignored=2.0, own=None))["other_n"] == 0  # without the ignored ones it would have sold


def test_the_consumers_outside_the_plan_are_on_the_bill_and_known_apart() -> None:
    bill = _bill(_row(5.0, ignored=4.0))
    assert bill["paid"] == 10.0 and bill["other"] == 8.0
    # what they took from the sun was not sold
    bill = _bill(_row(3.0, solar=3.0, ignored=2.0))
    assert bill["paid"] == bill["earned"] == 0.0 and bill["other"] == 2.0


def test_a_charger_on_its_own_meter_takes_the_surplus_and_buys_nothing_here() -> None:
    assert _bill(_row(1.0, solar=3.0, own=1.5))["sold"] == pytest.approx(0.5)
    assert _bill(_row(1.0, solar=3.0, own=7.0)) | {"n": 0} == {"n": 0, "paid": 0.0, "earned": 0.0, "bought": 0.0, "sold": 0.0, "other": 0.0}
    assert _bill(_row(1.0, own=7.0))["bought"] == 1.0


@pytest.mark.parametrize("bill", [None, 5, {}, {"n": 24}, {"n": 0, "paid": 1, "earned": 0}, {"n": 26, "paid": 1, "earned": 0}, {"n": 24, "paid": "1", "earned": 0}, {"n": 24, "paid": math.inf, "earned": 0}, {"n": True, "paid": 1, "earned": 0}])
def test_a_malformed_stored_bill_is_not_known(bill) -> None:
    assert clean_bill(bill) is None


# --- the usual day ------------------------------------------------------------------------------------------------------


def _day(cost: float, hours: int = 24, **extra) -> dict:
    return clean_bill({"n": hours, "paid": cost, "earned": 0.0, "bought": cost / 2.0, **extra})


def _days(last: datetime.date, count: int, cost=lambda date: 24.0) -> dict[datetime.date, dict]:
    dates = [last - datetime.timedelta(days=offset) for offset in range(count)]
    return {date: _day(cost(date)) for date in dates}


TODAY = datetime.date(2026, 3, 16)  # a Monday
YESTERDAY = TODAY - datetime.timedelta(days=1)


def test_the_usual_day_needs_whole_days_that_are_usual() -> None:
    assert usual_day(_days(YESTERDAY, USUAL_MIN_DAYS - 1), TODAY) is None
    bills = _days(YESTERDAY, USUAL_MIN_DAYS)
    assert usual_day(bills, TODAY).weekday == pytest.approx(24.0)
    for change in ({"odd": True}, {"hours": 12}):
        assert usual_day({**bills, YESTERDAY: _day(24.0, **change)}, TODAY) is None
    # 23 of 24 hours is a day: the hour missing is not 0
    assert usual_day({**bills, YESTERDAY: _day(23.0, hours=23)}, TODAY).weekday == pytest.approx(24.0)
    # today is not over, and older days than four weeks are not looked at
    assert usual_day({**bills, TODAY: _day(500.0), TODAY - datetime.timedelta(days=USUAL_DAYS + 1): _day(500.0)}, TODAY).weekday == pytest.approx(24.0)


def _unsold(hours: int = 14) -> dict:
    """A day that sold in the other hours, without a sell price."""
    return clean_bill({"n": hours, "paid": 30.0, "earned": 0.0, "bought": 10.0, "unsold": 24 - hours})


def test_the_days_left_out_for_their_sell_price_do_not_leave_the_dear_ones_as_the_usual() -> None:
    """The days of last month that sold have no sell price, and the grey ones (30.0) have a bill: they are not a usual day (13.0)."""
    today = datetime.date(2026, 4, 1)
    last_month = {date: _unsold() if date.day % 3 else _day(30.0) for date in _days(today - datetime.timedelta(days=1), 28)}
    assert sum(1 for bill in last_month.values() if not bill["unsold"]) >= USUAL_MIN_DAYS and usual_day(last_month, today) is None
    result = _month(last_month, datetime.datetime(2026, 4, 1))
    assert (result["cost"], result["reason"], result["low"], result["estimated"]) == (None, NO_SELL_PRICE, None, None)
    assert result["usual_days"] == 9 and result["unsold_days"] == 19
    # with enough days of the new month they count (nearly) alone, not the grey ones of the last month
    for passed in range(1, 10):
        today = datetime.date(2026, 4, 1) + datetime.timedelta(days=passed)
        usual = usual_day({**last_month, **_days(today - datetime.timedelta(days=1), passed, lambda date: 13.0)}, today)
        assert (usual is None) is (passed < USUAL_MIN_DAYS), passed
        assert usual is None or (13.0 <= usual.weekday < 15.0 and usual.days <= passed + 1)
    # one hour of a day without its price is no whole day either: it is the hour that would have made the day cheaper
    assert usual_day({**_days(YESTERDAY, USUAL_MIN_DAYS), YESTERDAY: _unsold(23)}, TODAY) is None


def test_the_days_lost_to_a_charger_that_is_not_known_count_as_lost_sale_days() -> None:
    """8 grey days (30.0) have a bill, 20 sunny ones (5.0) sold beside a charger on its own meter without statistics."""
    dates = list(_days(YESTERDAY, USUAL_DAYS))
    sunny = clean_bill(_bill(*[_row(1.0)] * 16, *[_row(0.0, solar=2.0, own=None)] * 8))
    assert (sunny["n"], sunny["unsold"], sunny["own_lost"]) == (16, 8, 8)
    bills = {date: _day(30.0) if index % 7 in (1, 4) else sunny for index, date in enumerate(dates)}
    assert sum(1 for bill in bills.values() if not bill["unsold"]) == 8 and usual_day(bills, TODAY) is None
    result = _month(bills, datetime.datetime.combine(TODAY, datetime.time(0)))
    # the sell price is known, so it is not what is told to be missing; the days are those that can be used
    assert (result["cost"], result["reason"], result["usual_days"], result["unsold_days"]) == (None, TOO_FEW_DAYS, 0, 0)
    # the days recorded since have the charger: they count (nearly) alone
    later = TODAY + datetime.timedelta(days=USUAL_MIN_DAYS)
    since = _days(later - datetime.timedelta(days=1), USUAL_MIN_DAYS, lambda date: 5.0)
    usual = usual_day({**bills, **since}, later)
    assert 5.0 <= usual.weekday < 8.0 and usual.days <= USUAL_MIN_DAYS + 1  # (a single lost day is within UNSOLD_SHARE)
    # with both reasons: the sell price is told only when the days it takes would have been enough
    for unpriced, reason in ((6, TOO_FEW_DAYS), (7, NO_SELL_PRICE)):
        mixed = {date: _unsold() if index < unpriced else sunny for index, date in enumerate(dates)}
        assert _month(mixed, datetime.datetime.combine(TODAY, datetime.time(0)))["reason"] == reason, unpriced
    assert clean_bill({"n": 20, "paid": 1.0, "earned": 0.0, "unsold": 2, "own_lost": 9})["own_lost"] == 2
    assert clean_bill({"n": 20, "paid": 1.0, "earned": 0.0, "unsold": 2, "own_lost": "x"})["own_lost"] == 0


def test_a_few_days_without_a_sell_price_do_not_stop_the_figure() -> None:
    bills = _days(YESTERDAY, USUAL_DAYS)
    for offset, kept in ((1, 27), (28, 27)):
        assert usual_day({**bills, TODAY - datetime.timedelta(days=offset): _unsold()}, TODAY).days == kept
    # yesterday and the day before are more than UNSOLD_SHARE of the weight; two old days are not
    assert usual_day({**bills, YESTERDAY: _unsold(), YESTERDAY - datetime.timedelta(days=1): _unsold()}, TODAY) is None
    assert usual_day({**bills, TODAY - datetime.timedelta(days=20): _unsold(), TODAY - datetime.timedelta(days=21): _unsold()}, TODAY).days == 26
    # a day of the holiday without a sell price is no usual day in any case
    holiday = {TODAY - datetime.timedelta(days=offset): {**_unsold(), "odd": True} for offset in range(1, 6)}
    assert usual_day({**bills, **holiday}, TODAY).days == 23


def test_weekends_count_on_their_own_and_the_newest_days_the_most() -> None:
    bills = _days(YESTERDAY, USUAL_DAYS, lambda date: 40.0 if date.weekday() >= 5 else 20.0)
    usual = usual_day(bills, TODAY)
    assert usual.of(TODAY) == pytest.approx(20.0) and usual.of(YESTERDAY) == pytest.approx(40.0)
    assert usual.variance == pytest.approx(0.0, abs=1e-9)
    few = usual_day(_days(YESTERDAY, 8, lambda date: 40.0 if date.weekday() >= 5 else 20.0), TODAY)
    assert few.weekday == few.weekend  # three weekend days are too few to tell them apart
    rising = usual_day(_days(YESTERDAY, USUAL_DAYS, lambda date: 30.0 if (TODAY - date).days <= 7 else 20.0), TODAY)
    assert rising.weekday > 23.0  # a plain mean would be 22.5
    assert rising.slope > 0.0


# --- the month ----------------------------------------------------------------------------------------------------------


def _month(bills: dict, now: datetime.datetime, plan_costs: dict | None = None, hours=lambda date: 24, **kwargs) -> dict:
    return month_bill(bills, plan_costs or {}, now, hours, **kwargs)


def _plan(first: datetime.datetime, hours: int, cost: float) -> dict[datetime.datetime, float]:
    return {first + HOUR * index: cost for index in range(hours)}


def test_the_month_is_the_known_hours_the_plan_and_a_usual_day_for_the_rest() -> None:
    now = datetime.datetime(2026, 3, 16, 12)
    bills = {**_days(YESTERDAY, 40), TODAY: _day(6.0, hours=12)}
    result = _month(bills, now, _plan(now, 36, 2.0), fixed=100.0)
    assert result["so_far"] == pytest.approx(15 * 24.0 + 6.0)
    assert result["planned"] == pytest.approx(72.0)
    assert result["estimated"] == pytest.approx(14 * 24.0)
    assert result["cost"] == pytest.approx(366.0 + 72.0 + 336.0 + 100.0)
    assert (result["hours_known"], result["hours_planned"], result["hours_estimated"], result["hours_missing"]) == (15 * 24 + 12, 36, 14 * 24, 0)
    assert result["average_price"] == pytest.approx(2.0)  # (_day() bought half as many kWh as it cost)
    assert result["low"] == pytest.approx(result["cost"]) == pytest.approx(result["high"])  # every day cost the same


def test_the_plan_leaves_out_what_the_other_consumers_cost_so_it_is_added() -> None:
    now = datetime.datetime(2026, 3, 30)
    bills = {date: _day(24.0, other=12.0) for date in _days(now.date() - datetime.timedelta(days=1), 31)}
    result = _month(bills, now, _plan(now, 24, 0.5))
    assert result["planned"] == pytest.approx(12.0 + 12.0)
    assert result["estimated"] == pytest.approx(24.0)  # a usual day has them already


def test_hours_of_the_plan_that_are_over_or_in_the_next_month_do_not_count() -> None:
    now = datetime.datetime(2026, 3, 31, 12)
    bills = {**_days(datetime.date(2026, 3, 30), 31), datetime.date(2026, 3, 31): _day(12.0, hours=12)}
    result = _month(bills, now, _plan(now - 6 * HOUR, 48, 3.0))
    assert result["planned"] == pytest.approx(36.0) and result["hours_planned"] == 12 and result["hours_estimated"] == 0


def test_missing_hours_and_days_are_estimated_and_told_never_0() -> None:
    now = datetime.datetime(2026, 3, 16, 12)
    whole = _days(YESTERDAY, 40)
    bills = {**whole, TODAY: _day(12.0, hours=12)}
    full = _month(bills, now)
    assert full["hours_missing"] == 0
    gone = {date: bill for date, bill in bills.items() if date not in (datetime.date(2026, 3, 3), datetime.date(2026, 3, 4))}
    gone[datetime.date(2026, 3, 5)] = _day(6.0, hours=6)
    gone[TODAY] = _day(9.0, hours=9)
    result = _month(gone, now)
    assert result["cost"] == pytest.approx(full["cost"]) and result["hours_missing"] == 48 + 18 + 3
    assert result["so_far"] == pytest.approx(full["so_far"] - 48.0 - 18.0 - 3.0)


def test_a_month_that_started_in_the_middle_is_told_as_missing() -> None:
    now = datetime.datetime(2026, 3, 25)
    result = _month(_days(datetime.date(2026, 3, 24), 10), now)
    assert result["cost"] == pytest.approx(31 * 24.0) and result["hours_missing"] == 14 * 24 and result["usual_days"] == 10


def test_with_too_few_days_there_is_a_reason_and_no_figure() -> None:
    now = datetime.datetime(2026, 3, 16)
    result = _month(_days(YESTERDAY, USUAL_MIN_DAYS - 1), now, _plan(now, 48, 1.0), fixed=50.0)
    assert result["cost"] is result["low"] is result["high"] is result["planned"] is result["estimated"] is None
    assert result["reason"] == TOO_FEW_DAYS and result["usual_days"] == USUAL_MIN_DAYS - 1
    assert result["so_far"] == pytest.approx(6 * 24.0)  # what is known is still told
    assert _month({}, now)["so_far"] == 0.0 and _month({}, now)["hours_known"] == 0


def test_the_reason_is_the_sell_price_when_that_is_all_the_days_lack() -> None:
    now = datetime.datetime(2026, 3, 16)
    unsold = {date: _day(20.0, hours=20, unsold=4) for date in _days(YESTERDAY, USUAL_MIN_DAYS)}
    result = _month(unsold, now)
    assert result["cost"] is None and result["reason"] == NO_SELL_PRICE and result["usual_days"] == 0
    few = dict(list(unsold.items())[1:])
    assert _month(few, now)["reason"] == TOO_FEW_DAYS
    assert _month({date: _day(20.0, hours=18, unsold=4) for date in unsold}, now)["reason"] == TOO_FEW_DAYS  # something else is missing too
    # a day where every hour lacks it is no day with a cost of 0
    empty = {**_days(YESTERDAY, USUAL_DAYS), YESTERDAY: _day(0.0, hours=0, unsold=24)}
    assert _month(empty, now)["hours_missing"] == 24 and _month(empty, now)["cost"] == pytest.approx(31 * 24.0)


def test_a_new_month_starts_from_the_days_of_the_last_one() -> None:
    last = datetime.date(2026, 2, 28)
    result = _month(_days(last, 28), datetime.datetime(2026, 3, 1))
    assert result["so_far"] == 0.0 and result["cost"] == pytest.approx(31 * 24.0) and result["hours_missing"] == 0
    # its last hour end: the hour that comes is in the next month already, the bill is the whole month that ended
    ended = _month(_days(last, 28), datetime.datetime(2026, 3, 1), month=last)
    assert ended["cost"] == ended["so_far"] == pytest.approx(28 * 24.0) and ended["hours_estimated"] == 0


@pytest.mark.parametrize(("date", "hours"), [(datetime.date(2026, 3, 29), 23), (datetime.date(2026, 10, 25), 25)])
def test_the_days_the_clocks_change_have_their_own_hours(date: datetime.date, hours: int) -> None:
    """One krone an hour: the month costs its hours. The repeated hour is one record, so one hour is missing after the 25 hour day."""
    def lengths(day: datetime.date) -> int:
        return hours if day == date else 24

    last = date.replace(day=28) + datetime.timedelta(days=4)
    total = (last.replace(day=1) - datetime.timedelta(days=1)).day * 24 + hours - 24
    before = datetime.datetime.combine(date, datetime.time(0))
    bills = _days(date - datetime.timedelta(days=1), 28)
    assert _month(bills, before, hours=lengths)["cost"] == pytest.approx(total)
    recorded = min(hours, 24)
    after = _month({**bills, date: _day(float(recorded), hours=recorded)}, before + datetime.timedelta(days=1), hours=lengths)
    assert after["cost"] == pytest.approx(total) and after["hours_missing"] == hours - recorded
    noon = _month({**bills, date: _day(12.0 + recorded - 24, hours=12 + recorded - 24)}, before + 12 * HOUR, hours=lengths)
    assert noon["cost"] == pytest.approx(total) and noon["hours_missing"] == hours - recorded


def test_an_hour_recorded_before_the_clocks_go_forward_is_on_the_bill() -> None:
    date = datetime.date(2026, 3, 29)
    bills = _days(date - datetime.timedelta(days=1), 28)
    for hour in (1, 2, 3, 4):  # (at 2 the clock says 3)
        done = hour if hour < 3 else hour - 1
        result = _month({**bills, date: _day(float(done), hours=done)}, datetime.datetime.combine(date, datetime.time(hour)), hours=lambda day: 23 if day == date else 24)
        assert result["so_far"] == pytest.approx(28 * 24.0 + done) and result["hours_missing"] == 0, hour
        assert result["cost"] == pytest.approx(30 * 24.0 + 23.0)


def test_the_average_price_needs_kwh_that_are_known() -> None:
    now = datetime.datetime(2026, 3, 16)
    assert _month({YESTERDAY: _day(1.0)}, now)["average_price"] is None  # half a kWh is no average
    unknown = {**_days(YESTERDAY, 10), YESTERDAY: clean_bill({"n": 24, "paid": 24.0, "earned": 0.0})}
    assert _month(unknown, now)["average_price"] is None


# --- the backtest -------------------------------------------------------------------------------------------------------


def _house(rng: random.Random, solar: bool, first: datetime.date, count: int) -> dict[datetime.date, float]:
    """The grid cost per day of a made up house: prices and use that follow the day before, a season, dearer weekends, and with
    panels a sun that shines or not."""
    price_noise = use_noise = 0.0
    costs = {}
    for offset in range(count):
        date = first + datetime.timedelta(days=offset)
        winter = math.cos(2.0 * math.pi * (date.timetuple().tm_yday - 15) / 365.0)
        price_noise = 0.75 * price_noise + rng.gauss(0.0, 0.2)
        use_noise = 0.5 * use_noise + rng.gauss(0.0, 0.12)
        price = max(2.2 * (1.0 + 0.12 * winter) * (1.0 + price_noise), 0.3)
        use = (12.0 + 5.0 * winter) * (1.12 if date.weekday() >= 5 else 1.0) * (1.0 + use_noise)
        if solar:
            sun = (24.0 - 20.4 * winter) * rng.betavariate(1.6, 1.4)
            direct = min(sun * 0.75, use * 0.8)
            costs[date] = (use - direct) * price * 0.93 - (sun - direct) * price * 0.35
        else:
            costs[date] = use * price
    return costs


# day of the month -> the largest mean error allowed, in % of a month's turnover: without and with solar panels
BACKTEST = {1: (25, 55), 5: (22, 45), 10: (18, 32), 15: (14, 25), 20: (9, 16), 25: (5, 8), 28: (2.5, 5)}


@pytest.mark.parametrize("solar", [False, True], ids=["no solar", "solar"])
def test_the_bill_backwards_on_synthetic_months(solar: bool) -> None:
    """125 months: the error falls through the month, there is no large bias, and about 8 of 10 months end inside the range."""
    found: dict[int, list[tuple[float, bool]]] = {day: [] for day in BACKTEST}
    for year, month in ((2025, 1), (2025, 4), (2025, 7), (2025, 10), (2026, 2)):
        first = datetime.date(year, month, 1)
        length = ((first + datetime.timedelta(days=32)).replace(day=1) - first).days
        for seed in range(25):
            rng = random.Random(seed * 13 + month)
            costs = _house(rng, solar, first - datetime.timedelta(days=40), 75)
            true = sum(costs[first + datetime.timedelta(days=offset)] for offset in range(length))
            turnover = statistics.mean(abs(cost) for cost in costs.values()) * length
            for day in BACKTEST:
                now = datetime.datetime(year, month, day)
                bills = {date: _day(cost) for date, cost in costs.items() if date < now.date()}
                plan_costs = {}
                for ahead in range(2):
                    start = now + datetime.timedelta(days=ahead)
                    plan_costs.update(_plan(start, 24, costs[start.date()] * (1.0 + rng.gauss(0.0, 0.15)) / 24.0))
                result = _month(bills, now, plan_costs)
                found[day].append(((result["cost"] - true) / turnover * 100.0, result["low"] <= true <= result["high"]))
    errors = {day: statistics.mean(abs(error) for error, _ in rows) for day, rows in found.items()}
    inside = {day: statistics.mean(hit for _, hit in rows) for day, rows in found.items()}
    print({day: (round(errors[day], 1), round(inside[day] * 100)) for day in found})
    assert all(errors[day] <= BACKTEST[day][solar] for day in BACKTEST), errors
    assert errors[28] < errors[20] < errors[10] < errors[1]
    assert all(abs(statistics.mean(error for error, _ in rows)) < 7.0 for rows in found.values())
    assert all(share >= 0.68 for share in inside.values()) and statistics.mean(inside.values()) >= 0.76, inside


# --- the plan's part ----------------------------------------------------------------------------------------------------


def _hours(**last) -> list[OptimizerHour]:
    first = datetime.datetime(2026, 1, 1, 10)
    rows = [(1.0, 0.3, 1.0, 0.0), (3.0, 0.5, 1.5, 0.0), (2.0, 0.7, 0.0, 2.5), (4.0, 2.0, 0.5, 0.0)]
    return [OptimizerHour(first + HOUR * index, *row, **(last if index == 0 else {})) for index, row in enumerate(rows)]


CONFIG = OptimizerConfig(battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=3.0, max_discharge=3.0, efficiency=0.95, wear=0.2)


def test_the_cost_per_hour_is_the_bill_of_the_plan_without_wear_and_energy_left() -> None:
    actions = ["grid_charging", "discharge_allowed", "force_solar_only_charging", "force_discharge"]
    for config in (CONFIG, OptimizerConfig(**{**CONFIG.__dict__, "standby_drain": 0.05})):
        hours = _hours()
        costs = grid_costs(hours, 30.0, config, actions)
        column = breakdown(hours, 30.0, config, actions, 1.0)["with"]
        assert column["paid"] and column["earned"]
        assert sum(costs.values()) == pytest.approx(column["paid"] + column["earned"], abs=0.02)


def test_an_hour_without_a_price_or_nearly_over_is_left_out_and_a_part_counts_as_a_whole_hour() -> None:
    actions = ["discharge_allowed"] * 4
    assert next(iter(grid_costs(_hours(priced=False), 10.0, CONFIG, actions).values())) is None
    assert next(iter(grid_costs(_hours(fraction=0.1), 10.0, CONFIG, actions).values())) is None
    # half of the hour is left and holds 1 kWh at 1.0: 2 kWh in the whole hour
    assert next(iter(grid_costs(_hours(fraction=0.5), 10.0, CONFIG, actions).values())) == pytest.approx(2.0)


def test_an_hour_that_sells_without_a_sell_price_is_left_out_of_the_plan_and_not_worth_0() -> None:
    hours = _hours()
    actions = ["force_discharge", "discharge_allowed", "force_solar_only_charging", "discharge_allowed"]
    everything = {hour.timestamp for hour in hours}
    priced, unpriced = grid_costs(hours, 90.0, CONFIG, actions), grid_costs(hours, 90.0, CONFIG, actions, None, everything)
    sells = [hours[0].timestamp, hours[2].timestamp]  # the battery, and the sun with a battery that holds
    assert {timestamp for timestamp, cost in unpriced.items() if cost is None} <= set(sells) and unpriced[hours[0].timestamp] is None
    assert all(unpriced[timestamp] == priced[timestamp] for timestamp in everything if unpriced[timestamp] is not None)
    assert None not in priced.values()


def test_the_plan_asks_which_hours_have_a_sell_price() -> None:
    engine = started_engine(_at(10, 5), 50)
    plan(engine, _at(10, 5), 50)
    hours = _hours()
    planner = SimpleNamespace(has_sell_price=lambda ctx, timestamp: timestamp != hours[0].timestamp)
    costs = FutureOptimizer.grid_costs_of_plans(planner, hours, 90.0, CONFIG, {"rules": (["force_discharge"] * 4, None)}, None)["rules"]
    assert costs[hours[0].timestamp] is None and costs[hours[1].timestamp] is not None


# --- the engine ---------------------------------------------------------------------------------------------------------


def _at(hour: int, minute: int = 0, date: datetime.date = DAY) -> datetime.datetime:
    return datetime.datetime.combine(date, datetime.time(hour, minute))


def _with_days(engine, count: int, cost: float = 24.0, **extra) -> None:
    for offset in range(1, count + 1):
        engine.analysis_db["days"][(DAY - datetime.timedelta(days=offset)).isoformat()] = {
            "final": True, "bill": {"n": 24, "paid": cost, "earned": 0.0, "bought": cost, "sold": 0.0, "other": 0.0}, **extra}


def _publish(engine, now: datetime.datetime, settings: dict | None = None, hour_end: bool = True) -> dict:
    result = engine.run_job(snapshot(now, 50, settings), engine.month_bill_publish, *([now] if hour_end else []))
    assert result.error is None
    return {"state": result.states.get(KEY), **result.attributes.get(KEY, {})} if KEY in result.states else {}


def test_a_recorded_day_has_its_bill_also_without_solar_panels() -> None:
    engine = started_engine(_at(0, 5), 20.0)
    _run_day(engine)
    day = engine.analysis_db["days"][DAY.isoformat()]
    bill = clean_bill(day["bill"])
    assert bill["n"] == 24 and bill["cost"] > 0.0 and not bill["odd"] and "money" not in day
    # hours of an older version can't be counted again: the bill that is known stays
    for hour in engine.analysis_db["hours"].values():
        hour["sv"] = SCORE_VERSION - 1
    engine.run_job(snapshot(_at(23, 59), 20.0), engine._analysis_day, DAY, True)
    assert engine.analysis_db["days"][DAY.isoformat()]["bill"] == day["bill"]


@pytest.mark.parametrize("reader", ["holiday_hour", "extra_consumption_hour"])
def test_a_day_with_holiday_or_extra_consumption_is_marked(reader: str) -> None:
    engine = started_engine(_at(0, 5), 20.0)
    with patch.object(engine, reader, lambda moment: moment.hour == 9):
        _run_day(engine)
    assert engine.analysis_db["days"][DAY.isoformat()]["bill"]["odd"] is True


def test_a_bill_that_fails_does_not_take_the_day_with_it() -> None:
    engine = started_engine(_at(0, 5), 20.0)
    with patch("custom_components.battmind.engine.analysis.month_bill.day_bill", side_effect=RuntimeError("boom")):
        _run_day(engine)
    day = engine.analysis_db["days"][DAY.isoformat()]
    assert day["final"] is True and "bill" not in day


def test_the_sensor_after_an_hour() -> None:
    engine = started_engine(_at(10, 5), 50)
    _with_days(engine, 28)
    plan(engine, _at(10, 5), 50)
    shown = _publish(engine, _at(10, 59), {"month_fixed_cost": 30.0})
    assert shown["state"] == pytest.approx(shown["so_far"] + shown["planned"] + shown["estimated"] + 30.0, abs=0.03)
    assert shown["month"] == DAY.strftime("%Y-%m") and shown["fixed"] == 30.0 and shown["reason"] is None
    assert shown["so_far"] == pytest.approx((DAY.day - 1) * 24.0) and shown["days_planned"] > 0.5
    assert shown["planned"] > 0.0 and shown["low"] <= shown["state"] <= shown["high"]
    assert shown["data_missing"] is True and shown["days_missing"] == pytest.approx(11 / 24, abs=0.06)  # nothing recorded today
    parts = sum(shown[f"days_{name}"] for name in ("known", "planned", "estimated"))
    assert parts == pytest.approx(((DAY.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)).day, abs=0.2)


def test_it_is_published_after_the_hour_end_with_the_hour_that_ended() -> None:
    engine = started_engine(_at(0, 5), 20.0)
    _with_days(engine, 28)
    result = _run_day(engine)
    shown = result.attributes[KEY]
    assert shown["month"] == DAY.strftime("%Y-%m") and shown["data_missing"] is False
    assert shown["days_known"] == DAY.day and shown["days_missing"] == 0.0
    bill = engine.analysis_db["days"][DAY.isoformat()]["bill"]
    assert shown["so_far"] == pytest.approx((DAY.day - 1) * 24.0 + bill["paid"] - bill["earned"], abs=0.01)


@pytest.mark.parametrize(("hours", "days", "missing"), [(23, 0.0, False), (22, 0.1, True)])
def test_missing_hours_are_told_together_with_the_days_they_are(hours: int, days: float, missing: bool) -> None:
    engine = started_engine(_at(10, 5), 50)
    _with_days(engine, 28)
    engine.analysis_db["days"][DAY.isoformat()] = {"bill": {"n": 11, "paid": 11.0, "earned": 0.0, "bought": 11.0}}
    engine.analysis_db["days"][(DAY - datetime.timedelta(days=1)).isoformat()]["bill"]["n"] = hours
    shown = _publish(engine, _at(10, 59))
    assert (shown["days_missing"], shown["data_missing"]) == (days, missing)


def test_the_plan_that_controls_the_battery_is_the_one_that_counts() -> None:
    engine = started_engine(_at(10, 5), 50)
    _with_days(engine, 28)
    plan(engine, _at(10, 5), 50)
    hour = _at(20)
    engine.plan_grid_costs = {"optimal": {hour: 100.0}, "rules": {hour: 7.0, _at(21): None}}
    engine.optimizer_shadow = {**(engine.optimizer_shadow or {}), "controls": True}
    assert _publish(engine, _at(10, 59))["planned"] == pytest.approx(100.0)
    engine.optimizer_shadow["controls"] = False
    assert _publish(engine, _at(10, 59))["planned"] == pytest.approx(7.0)  # (the hour without a price is estimated)


def test_too_few_days_is_unknown_with_a_reason() -> None:
    engine = started_engine(_at(10, 5), 50)
    _with_days(engine, 3)
    shown = _publish(engine, _at(10, 59))
    assert shown["state"] is None and shown["reason"] == TOO_FEW_DAYS and (shown["usual_days"], shown["usual_days_needed"]) == (3, USUAL_MIN_DAYS)
    assert shown["so_far"] == pytest.approx(3 * 24.0) and shown["planned"] is None and shown["low"] is None


def test_it_is_published_when_it_is_news_and_not_after_every_plan() -> None:
    engine = started_engine(_at(10, 5), 50)
    _with_days(engine, 28)
    assert _publish(engine, _at(10, 5), hour_end=False) == {}  # before the first plan: no figure that jumps a minute later
    assert KEY in plan(engine, _at(10, 5), 50).states  # the first plan after a start
    assert KEY not in plan(engine, _at(10, 15), 50).states
    changed = plan(engine, _at(10, 20), 50, {"month_fixed_cost": 99.0})
    assert changed.attributes[KEY]["fixed"] == 99.0
    assert KEY in plan(engine, _at(0, 5, DAY + datetime.timedelta(days=1)), 50, {"month_fixed_cost": 99.0}).states


def test_after_a_start_in_an_hour_that_is_recorded_the_hour_counts_once() -> None:
    engine = started_engine(_at(10, 5), 50)
    _with_days(engine, 28)
    engine.analysis_db["days"][DAY.isoformat()] = {"bill": {"n": 11, "paid": 11.0, "earned": 0.0, "bought": 11.0}}
    engine.plan_grid_costs = {"rules": {_at(hour): 1.0 for hour in range(10, 24)}}
    engine.optimizer_shadow = None
    before = _publish(engine, _at(10, 59), hour_end=False)
    assert before["days_missing"] == 0.0 and before["days_known"] == pytest.approx(DAY.day - 1 + 10 / 24, abs=0.06)
    engine._month_bill_shown = None
    engine.analysis_db["hours"][_at(10).strftime("%Y-%m-%dT%H")] = {}
    after = _publish(engine, _at(10, 59), hour_end=False)
    assert after["planned"] == pytest.approx(13.0) and before["planned"] == pytest.approx(14.0)


def test_a_day_from_before_the_bill_counts_when_its_money_is_the_same() -> None:
    engine = started_engine(_at(10, 5), 50)
    known = {"money": {"n": 24, "of": 24, "bare": 40.0, "solar_only": 30.0, "actual": 24.0}, "self_use": {"saved": 1.0}, "ignored": 0.0}
    key = (DAY - datetime.timedelta(days=1)).isoformat()
    days = engine.analysis_db["days"]
    days[key] = dict(known)
    assert engine._month_bills()[DAY - datetime.timedelta(days=1)]["cost"] == 24.0
    for change in ({"ignored": 1.0}, {"ignored": None}, {"self_use": None}, {"money": {**known["money"], "n": 20}}, {"money": None}, {"bill": {"n": "x"}}):
        days[key] = {**known, **change}
        assert engine._month_bills() == {}, change
    days[key] = dict(known)
    engine.config["home"]["own_meter_charger_entity_ids"] = ["sensor.charger"]
    assert engine._month_bills() == {}
    days["not a date"] = {"bill": {"n": 24, "paid": 1.0, "earned": 0.0}}
    assert engine._month_bills() == {}


def test_imported_history_is_not_in_the_bill() -> None:
    engine = started_engine(_at(10, 5), 50)
    _with_days(engine, 28)
    before = _publish(engine, _at(10, 59))
    engine.analysis_db["imported_history"] = {f"{DAY.replace(day=1).isoformat()}T05": {"charged": {"kWh": 500.0, "cost": 9999.0}}}
    assert _publish(engine, _at(10, 59)) == before


def test_a_failure_is_only_a_missing_figure() -> None:
    engine = started_engine(_at(10, 5), 50)
    with patch("custom_components.battmind.engine.analysis.month_bill.month_bill", side_effect=RuntimeError("boom")):
        assert plan(engine, _at(10, 5), 50).attributes["powerwall_action"]["calculation_ok"] is True
    with patch("custom_components.battmind.engine.planner.future.optimizer.grid_costs", side_effect=RuntimeError("boom")):
        result = plan(engine, _at(11, 5), 50)
    assert engine.plan_grid_costs is None and engine.optimizer_shadow is not None and result.attributes["powerwall_action"]["calculation_ok"] is True


def test_the_plan_does_not_know_the_bill() -> None:
    """The same plan and the same hash with and without recorded bills and whatever the fixed amount is."""
    found = []
    for days, settings in ((0, {}), (28, {"month_fixed_cost": 500.0})):
        engine = started_engine(_at(10, 5), 50)
        _with_days(engine, days)
        plan(engine, _at(10, 5), 50, settings)
        found.append((engine.last_plan_hash, engine.shadow_plan_actions, engine.charge_hours, engine.last_powerwall_action))
        engine.run_job(snapshot(_at(10, 5), 50, settings), lambda engine=engine: found.append(engine.plan_inputs_hash()))
    assert found[0] == found[2] and found[1] == found[3]
    assert "month_fixed_cost" in LIVE_SETTINGS and NUMBER_SETTINGS["month_fixed_cost"]["default"] == 0.0


def test_the_what_if_replay_leaves_it_out() -> None:
    assert ReplayInputs().grid_costs_of_plans(_hours(), 30.0, CONFIG, {"rules": (["discharge_allowed"] * 4, None)}) is None


# --- Home Assistant -----------------------------------------------------------------------------------------------------


async def test_the_sensor_and_the_fixed_amount(hass: HomeAssistant, loaded_entry) -> None:
    state = hass.states.get(f"sensor.{PREFIX}_month_bill")
    # in the currency of the prices (kr/kWh), as the figure is, also where Home Assistant's own is another one
    assert hass.config.currency == "EUR"
    assert state.attributes["device_class"] == "monetary" and state.attributes["unit_of_measurement"] == "DKK"
    assert hass.states.get(f"sensor.{PREFIX}_analysis").attributes["unit_of_measurement"] == hass.config.currency  # (as before)
    assert state.state == "unknown" and "state_class" not in state.attributes
    fixed = hass.states.get(f"number.{PREFIX}_month_fixed_cost")
    assert float(fixed.state) == 0.0 and fixed.attributes["min"] == 0.0 and fixed.attributes["unit_of_measurement"] == "DKK"


async def test_the_dashboard_shows_the_figure_as_an_estimate(hass: HomeAssistant) -> None:
    views = yaml.safe_load(render_dashboard(build_config({**OPTIONS, "language": "en"}), "other"))["views"]
    section = next(section for item in views if item["path"] == "analysis" for section in item.get("sections", []) for card in section["cards"] if card.get("heading") == "Expected electricity bill this month")
    explain, content = [card["content"] for card in section["cards"] if "content" in card]
    settings = next(section for item in views if item["path"] == "settings" for section in item.get("sections", []) for card in section["cards"] if card.get("heading") == "Expected electricity bill this month")
    big = content
    small = [card["content"] for card in settings["cards"] if "content" in card][1]
    assert "subscription" in explain and "hourly statistics" in explain and "@@" not in small and "@@" not in content
    assert section["cards"][-1]["entities"][0]["entity"] == "number.other_month_fixed_cost"

    def shown(state: str, **attributes) -> str:
        hass.states.async_set("sensor.other_month_bill", state, attributes)
        return str(Template(content, hass).async_render(parse_result=False))

    figures = {
        "month_name": "Mar 26", "so_far": 300.0, "planned": 50.0, "estimated": 400.5, "fixed": 0.0, "low": 650.0, "high": 851.0, "average_price": 1.876,
        "days_known": 15.0, "days_planned": 2.0, "days_estimated": 14.0, "days_missing": 1.5, "data_missing": False, "reason": None,
    }
    text = shown("750.5", **figures)
    assert "≈ 750.50" in text and "≈ 650.00 – 851.00" in text and "| 300.00 | 15.0 |" in text and "≈ 400.50" in text and "1.88" in text
    assert "Fixed amount" not in text and "ha-alert" not in text
    rows = [line for line in text.splitlines() if line.startswith("|")]
    assert len(rows) == 6 and all(line.count("|") == 4 for line in rows)
    assert "Fixed amount | 30.00" in shown("780.5", **{**figures, "fixed": 30.0})
    assert "1.5</ha-alert>" in shown("750.5", **{**figures, "data_missing": True})
    few = shown("unknown", reason="too_few_days", usual_days=3, usual_days_needed=7, so_far=72.0, days_known=3.0, low=None)
    assert "3 / 7" in few and "72.00" in few and "≈" not in few
    reading = shown("unknown", reason="too_few_days", reading_history=True, usual_days=0, usual_days_needed=7, so_far=40.0, days_known=0.6, low=None)
    assert "tries again every hour" in reading and "0 / 7" in reading and "40.00" in reading and "tries again" not in few
    waiting = shown("unknown", reason="no_sell_price", reading_history=True, usual_days=2, usual_days_needed=7, days_without_sell_price=9, low=None, so_far=40.0, days_known=0.6)
    assert "tries again every hour" in waiting and "2 / 7" in waiting
    assert "ha-alert" in shown("unknown")
    unsold = shown("unknown", reason="no_sell_price", usual_days=12, usual_days_needed=7, days_without_sell_price=9, so_far=72.0, days_known=3.0, low=None)
    assert "price of what was sold" in unsold and "12 / 21" in unsold and "too few whole days" not in unsold
    # the currency of the figure is the sensor's own (the prices'), Home Assistant's only while it has none
    assert hass.config.currency not in ("DKK", "SEK")
    for page in (content, small):
        content = page
        own = shown("750.5", **figures, unit_of_measurement="SEK")
        assert "≈ 750.50 SEK" in own and "– 851.00 SEK" in own and "DKK" not in own and "EUR" not in own
    content = big
    assert "| Mar 26 | SEK |" in shown("750.5", **figures, unit_of_measurement="SEK") and "1.88 SEK/kWh" in shown("750.5", **figures, unit_of_measurement="SEK")
    assert "72.00 SEK" in shown("unknown", reason="too_few_days", usual_days=3, usual_days_needed=7, so_far=72.0, days_known=3.0, low=None, unit_of_measurement="SEK")
    assert "Another BattMind battery" in shown("unknown", reason="other_batteries", low=None)
    # the range is wider than the figure: it is said, on both pages
    wide = {**figures, "low": -100.0, "high": 260.0}
    assert "only a rough guide" in shown("80.5", **wide) and "only a rough guide" not in text
    content = small
    assert "≈ 80.50" in shown("80.5", **wide) and "≈ -100.00 – 260.00" in shown("80.5", **wide) and "only a rough guide" in shown("80.5", **wide)
    assert "only a rough guide" in shown("-80.5", **wide) and "only a rough guide" not in shown("750.5", **figures)
    assert "≈" not in shown("unknown", reason="too_few_days", low=None)
