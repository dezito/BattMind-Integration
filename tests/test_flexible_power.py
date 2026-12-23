"""The planned cost and energy of a flexible load with a power (utils/flexible_power.py), and the power option (utils/flexible_options.py).

The figures are computed in real time from the planned runs, outside the planner: the planner counts a priced repeated autumn hour
once, a run through it lasts two real hours. The oracle below counts every real minute on its own, with the price of its
wall-clock minute, and must agree with planned_figures().
"""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.battmind.prices.base import WATTCAST_BUY_KEY
from custom_components.battmind.prices.currency import price_currency_of
from custom_components.battmind.prices.factory import PROVIDER_CLASSES
from custom_components.battmind.utils.flexible import PriceSlot
from custom_components.battmind.utils.flexible_options import flexible_errors, flexible_options, flexible_power
from custom_components.battmind.utils.flexible_power import planned_figures

CPH = ZoneInfo("Europe/Copenhagen")
UTC = datetime.timezone.utc
AUTUMN = datetime.date(2026, 10, 25)  # the repeated hour 02:00-03:00
SPRING = datetime.date(2027, 3, 28)  # the missing hour 02:00-03:00
NORMAL = datetime.date(2026, 12, 17)


def wall(day: datetime.date, hour: int, minute: int = 0, fold: int = 0) -> datetime.datetime:
    """A wall-clock time in Copenhagen; fold 0 is the first pass of the repeated autumn hour, fold 1 the second."""
    return datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=CPH, fold=fold)


def hourly(day: datetime.date, price_of, hours: range) -> list[PriceSlot]:
    """One slot per clock hour (the repeated hour has one key), as the common price grid gives them."""
    return [
        PriceSlot(wall(day, hour).replace(tzinfo=None), wall(day, hour).replace(tzinfo=None) + datetime.timedelta(hours=1), price_of(hour))
        for hour in hours
    ]


def minute_oracle(runs, slots, power_kw, now):
    """An independent count: every real minute of the runs from now on, with the price of its own wall-clock minute (a repeated
    hour has one price for both passes). None when a minute has no price."""
    price_of_minute: dict[datetime.datetime, float] = {}
    for slot in slots:
        minute = slot.start
        while minute < slot.end:
            price_of_minute[minute] = slot.price
            minute += datetime.timedelta(minutes=1)
    hours = 0.0
    cost = 0.0
    for start, end in runs:
        moment = max(start.astimezone(UTC), now.astimezone(UTC))
        stop = end.astimezone(UTC)
        while moment < stop:
            key = moment.astimezone(CPH).replace(tzinfo=None)
            if key not in price_of_minute:
                return None
            hours += 1 / 60
            cost += price_of_minute[key] / 60
            moment += datetime.timedelta(minutes=1)
    return power_kw * cost, power_kw * hours


def assert_figures(actual, expected) -> None:
    assert actual[0] == pytest.approx(expected[0], abs=1e-9)
    assert actual[1] == pytest.approx(expected[1], abs=1e-9)


# ---------------------------------------------------------------------- #
# The day of the repeated hour (2026-10-25): real time, not the planner's one hour
# ---------------------------------------------------------------------- #


def test_the_repeated_hour_is_priced_in_both_passes_and_the_run_counts_two_real_hours() -> None:
    # the case: 00:00-06:00, the repeated 02:00 hour priced 0.1 and the other hours 1.0, now 00:00 CEST. The plan's runs are
    # 00:00-02:00 and 02:30-03:30 by the wall clock (the second run goes through the repeated hour: 02:30 CEST to 03:30 CET)
    slots = hourly(AUTUMN, lambda hour: 0.1 if hour == 2 else 1.0, range(0, 7))
    runs = [(wall(AUTUMN, 0), wall(AUTUMN, 2)), (wall(AUTUMN, 2, 30), wall(AUTUMN, 3, 30, fold=1))]
    now = wall(AUTUMN, 0)
    # 00:00-02:00 CEST: 2 h at 1.0 = 2.0; 02:30 CEST - 03:00 CEST: 0.5 h at 0.1; 03:00 CEST - 03:00 CET: 1 h at 0.1 (the second pass);
    # 03:00-03:30 CET: 0.5 h at 1.0. Total 2.65 price x h over 4 real hours
    assert planned_figures(runs, slots, 1.0, CPH, now) == pytest.approx((2.65, 4.0))
    assert_figures(planned_figures(runs, slots, 2.0, CPH, now), (5.3, 8.0))
    assert_figures(planned_figures(runs, slots, 2.0, CPH, now), minute_oracle(runs, slots, 2.0, now))


def test_the_repeated_hour_in_the_second_pass_only_counts_the_time_from_there() -> None:
    slots = hourly(AUTUMN, lambda hour: 0.1 if hour == 2 else 1.0, range(0, 7))
    runs = [(wall(AUTUMN, 2, fold=1), wall(AUTUMN, 3, fold=1))]  # the second pass 02:00-03:00 CET: one real hour at 0.1
    assert planned_figures(runs, slots, 1.0, CPH, wall(AUTUMN, 0)) == pytest.approx((0.1, 1.0))


def test_a_run_that_already_started_counts_only_from_now() -> None:
    slots = hourly(AUTUMN, lambda hour: 0.1 if hour == 2 else 1.0, range(0, 7))
    runs = [(wall(AUTUMN, 0), wall(AUTUMN, 2))]
    # now is 01:30 CEST: the run in progress has 30 minutes left, at 1.0
    assert planned_figures(runs, slots, 1.0, CPH, wall(AUTUMN, 1, 30)) == pytest.approx((0.5, 0.5))


def test_a_run_that_ended_counts_nothing_and_no_run_is_zero_not_unknown() -> None:
    slots = hourly(AUTUMN, lambda hour: 1.0, range(0, 7))
    assert planned_figures([(wall(AUTUMN, 0), wall(AUTUMN, 1))], slots, 1.0, CPH, wall(AUTUMN, 5)) == (0.0, 0.0)
    assert planned_figures([], slots, 1.0, CPH, wall(AUTUMN, 0)) == (0.0, 0.0)


# ---------------------------------------------------------------------- #
# A normal day and the spring day
# ---------------------------------------------------------------------- #


def test_a_normal_day_is_the_power_times_the_price_times_the_hours() -> None:
    slots = hourly(NORMAL, lambda hour: float(hour), range(0, 24))
    runs = [(wall(NORMAL, 3), wall(NORMAL, 5))]  # 03:00-05:00 at 3.0 and 4.0
    assert planned_figures(runs, slots, 1.5, CPH, wall(NORMAL, 0)) == pytest.approx((1.5 * (3.0 + 4.0), 3.0))
    assert_figures(planned_figures(runs, slots, 1.5, CPH, wall(NORMAL, 0)), minute_oracle(runs, slots, 1.5, wall(NORMAL, 0)))


def test_a_run_in_progress_counts_the_rest_of_it_at_its_own_price() -> None:
    slots = hourly(NORMAL, lambda hour: float(hour), range(0, 24))
    runs = [(wall(NORMAL, 3), wall(NORMAL, 5))]
    assert planned_figures(runs, slots, 2.0, CPH, wall(NORMAL, 4)) == pytest.approx((2.0 * 4.0, 2.0))


def test_the_spring_gap_is_no_time_and_its_prices_are_not_counted() -> None:
    # 01:00 CET to 04:00 CEST: 01:00-02:00 CET is 1 real hour at 1.0, 03:00-04:00 CEST is 1 real hour at 3.0; the missing 02:00-03:00
    # hour is no time at all, so the run is 2 real hours
    slots = [slot for slot in hourly(SPRING, lambda hour: 3.0 if hour == 3 else 1.0, range(0, 8)) if slot.start.hour != 2]
    runs = [(wall(SPRING, 1), wall(SPRING, 4))]
    assert planned_figures(runs, slots, 1.0, CPH, wall(SPRING, 0)) == pytest.approx((1.0 + 3.0, 2.0))
    assert_figures(planned_figures(runs, slots, 1.0, CPH, wall(SPRING, 0)), minute_oracle(runs, slots, 1.0, wall(SPRING, 0)))


# ---------------------------------------------------------------------- #
# Missing data: never a favourable number, never 0 for a missing price
# ---------------------------------------------------------------------- #


def test_a_run_through_a_missing_price_is_unknown_not_zero() -> None:
    slots = hourly(NORMAL, lambda hour: 1.0, range(0, 3))  # no price from 03:00
    runs = [(wall(NORMAL, 2), wall(NORMAL, 4))]
    assert planned_figures(runs, slots, 1.0, CPH, wall(NORMAL, 0)) == (None, None)


def test_no_prices_at_all_is_unknown() -> None:
    assert planned_figures([(wall(NORMAL, 3), wall(NORMAL, 4))], [], 1.0, CPH, wall(NORMAL, 0)) == (None, None)


def test_no_power_is_unknown() -> None:
    slots = hourly(NORMAL, lambda hour: 1.0, range(0, 24))
    assert planned_figures([(wall(NORMAL, 3), wall(NORMAL, 4))], slots, None, CPH, wall(NORMAL, 0)) == (None, None)


# ---------------------------------------------------------------------- #
# The power option
# ---------------------------------------------------------------------- #

BASE = {"name": "Pump", "battery_entry_id": "x", "window_start": "22:00", "window_end": "06:00", "hours": 2.0,
        "min_run_minutes": 0, "max_starts": 0}


@pytest.mark.parametrize("empty", [None, ""])
def test_an_empty_power_is_no_key_in_the_options_not_zero(empty) -> None:
    options = flexible_options({**BASE, "power_kw": empty})
    assert "power_kw" not in options
    assert flexible_power(options) is None
    assert flexible_errors(options) == {}


def test_a_power_is_kept_and_valid() -> None:
    options = flexible_options({**BASE, "power_kw": 1.5})
    assert options["power_kw"] == 1.5
    assert flexible_power(options) == 1.5
    assert flexible_errors(options) == {}


@pytest.mark.parametrize("power", [0, 0.0, -1, 100.5, 1000, "abc", True, float("nan")])
def test_a_power_outside_zero_to_one_hundred_is_refused(power) -> None:
    options = flexible_options({**BASE, "power_kw": power})
    assert flexible_errors(options).get("power_kw") == "invalid_power"
    assert flexible_power(options) is None


def test_a_power_of_one_hundred_is_the_most_allowed() -> None:
    assert flexible_errors(flexible_options({**BASE, "power_kw": 100})) == {}


def test_a_slot_without_a_real_price_gives_no_figures() -> None:
    """Fail first: a slot with no price (None) inside a run gives unknown figures, never an error or a favourable 0."""
    day = datetime.date(2026, 12, 17)
    tz = ZoneInfo("Europe/Copenhagen")
    slots = hourly(day, lambda hour: None if hour == 3 else 0.2, range(2, 5))
    assert planned_figures([(wall(day, 2), wall(day, 5))], slots, 1.0, tz, wall(day, 1)) == (None, None)
    assert planned_figures([(wall(day, 2), wall(day, 3))], slots, 1.0, tz, wall(day, 1)) == pytest.approx((0.2, 1.0))


# ---------------------------------------------------------------- the currency of a battery's prices (price_currency_of)


def _currency(units: dict, ha: str | None = "EUR") -> str | None:
    """price_currency_of for price sensors keyed by their provider's buy key (or another key), with these units (None: no state)."""
    options = {key: f"sensor.{index}" for index, key in enumerate(units)}
    states = {f"sensor.{index}": SimpleNamespace(attributes={"unit_of_measurement": unit})
              for index, (key, unit) in enumerate(units.items()) if unit is not None}
    return price_currency_of(options, lambda entity_id: states.get(entity_id), ha)


def _buy(name: str) -> str:
    key = PROVIDER_CLASSES[name].buy_key
    assert key, name
    return key


def test_the_first_sensor_in_the_detection_order_decides() -> None:
    assert _currency({_buy("stromligning"): "EUR/kWh", _buy("energidataservice"): "kr/kWh"}, "DKK") == "EUR"


def test_subunits_are_skipped_and_a_later_sensor_decides() -> None:
    assert _currency({_buy("stromligning"): "øre/kWh", _buy("energidataservice"): "EUR/kWh"}, "DKK") == "EUR"
    assert _currency({_buy("stromligning"): "cent/kWh", _buy("energidataservice"): "kr/kWh"}, "DKK") == "DKK"
    assert _currency({_buy("energidataservice"): "ct/kWh"}, "DKK") is None  # a subunit: no currency


def test_wattcast_ct_is_euro() -> None:
    assert _currency({WATTCAST_BUY_KEY: "ct/kWh"}, "DKK") == "EUR"


def test_octopus_is_pound() -> None:
    assert _currency({_buy("octopus"): "p/kWh"}, "EUR") == "GBP"


def test_price_per_mwh_has_its_currency() -> None:
    assert _currency({_buy("energidataservice"): "EUR/MWh"}, "DKK") == "EUR"


def test_currencies_the_integration_does_not_know_are_not_guessed() -> None:
    assert _currency({_buy("energidataservice"): "lei/kWh"}, "EUR") is None
    assert _currency({_buy("energidataservice"): "XYZ/kWh"}, "EUR") is None


def test_the_symbols_of_the_currencies_worth_much_less_than_a_krone_are_known() -> None:
    assert _currency({_buy("energidataservice"): "Kč/kWh"}, "EUR") == "CZK"
    assert _currency({_buy("energidataservice"): "Ft/kWh"}, "EUR") == "HUF"
    assert _currency({_buy("energidataservice"): "₴/kWh"}, "EUR") == "UAH"


def test_kr_is_home_assistant_currency_when_that_is_a_krone() -> None:
    assert _currency({_buy("energidataservice"): "kr/kWh"}, "SEK") == "SEK"
    assert _currency({_buy("energidataservice"): "kr/kWh"}, "NOK") == "NOK"
    assert _currency({_buy("energidataservice"): "kr/kWh"}, "DKK") == "DKK"


def test_kr_with_a_non_krone_home_currency_is_danish_kroner() -> None:
    assert _currency({_buy("energidataservice"): "kr/kWh"}, "EUR") == "DKK"


def test_no_unit_or_no_sensor_gives_no_currency() -> None:
    assert _currency({_buy("energidataservice"): None}) is None
    assert _currency({}) is None
