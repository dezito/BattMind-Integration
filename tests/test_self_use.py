"""What a day saved against plain self-use, the inverter's own control: the replay, the carried level, the days left out, the
month and what is published and shown."""
from __future__ import annotations

import datetime
import json
import math
import random
import re
from pathlib import Path

import pytest
import yaml
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.helpers.template import Template
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN, LANGUAGES, build_config, default_options
from custom_components.battmind.engine.analysis.score import SCORE_STANDBY_KW, SCORE_VERSION, day_score
from custom_components.battmind.engine.analysis.self_use import carried_value, previous_state, replay_day
from custom_components.battmind.management.dashboard_build import render_dashboard
from custom_components.battmind.utils.codec import decode, encode
from custom_components.battmind.utils.formatting import load_texts

from .test_analysis import _buffers
from .engine_helpers import DAY, TZ, snapshot, started_engine
from .test_hindsight_score import _engine, _hours, _record_day

ONE = lambda _: 1.0  # noqa: E731  (a battery without losses)
LOSSY = lambda _: 0.9  # noqa: E731  (10 % lost each way)


def _replay(hours: list[dict], start: float = 1.0, end: float = 1.0, efficiency=ONE, **kwargs) -> dict:
    """A 10 kWh battery between 1 and 9 kWh, 3 kW both ways, without losses."""
    figures, reason = _replay_or_reason(hours, start, end, efficiency, **kwargs)
    assert reason is None and figures is not None, reason
    return figures


def _replay_or_reason(hours: list[dict], start: float = 1.0, end: float = 1.0, efficiency=ONE, **kwargs) -> tuple[dict | None, str | None]:
    arguments = {"levels": [start, end], "low": 1.0, "high": 9.0, "max_charge": 3.0, "max_discharge": 3.0, "wear": 0.0, **kwargs}
    return replay_day(hours, start, end, charge_efficiency=efficiency, discharge_efficiency=efficiency, **arguments)


def _self_use_day(source: random.Random, level: float, efficiency: float, parts: int, flicker: float) -> tuple[list[dict], float]:
    """The rows of a day an inverter ran in plain self-use, and its end level. Written apart from the code under test: it reacts
    every 5 minutes, and only the sums of a row are kept, as BattMind records them. Battery 1..9 kWh, 5 kW, sun up to 5 kW."""
    rows, step = [], 1.0 / 12.0
    peak, base = 5.0 * source.uniform(0.1, 1.0), source.uniform(1.0, 2.5)
    for hour in range(24):
        for _ in range(parts):
            price = base * (0.6 if hour < 6 else 1.6 if 17 <= hour <= 20 else 1.0) * source.uniform(0.9, 1.1)
            row = {"use": 0.0, "solar": 0.0, "ignored": 0.0, "charge": 0.0, "discharge": 0.0, "buy": price, "sell": 0.4 * price, "hours": 1.0 / parts}
            load, sun = source.uniform(0.2, 1.0), peak * max(math.sin((hour - 6) / 12 * math.pi), 0.0)
            for _ in range(12 // parts):
                use, solar = load * source.uniform(0.7, 1.3) * step, sun * source.uniform(1.0 - flicker, 1.0 + flicker) * step
                charge = min(max(solar - use, 0.0), 5.0 * step, (9.0 - level) / efficiency)
                level += charge * efficiency
                discharge = min(max(use - solar, 0.0), 5.0 * step, (level - 1.0) * efficiency)
                level -= discharge / efficiency
                for key, kwh in (("use", use), ("solar", solar), ("charge", charge), ("discharge", discharge)):
                    row[key] += kwh
            rows.append(row)
    return rows, level


# the replay ------------------------------------------------------------------------------------------------------------


def test_a_day_calculated_by_hand() -> None:
    """2 kWh of sun beyond the house at 12:00, 1 kWh of house an hour at 18-20, and BattMind bought 3 kWh at 02:00.

    Battery 1..9 kWh, 10 % lost each way, wear 0.10 per charged kWh; buy 1.00 at night, 2.00 from 6, 3.00 from 17; sell 0.50."""
    hours = _hours(price=lambda hour: 1.0 if hour < 6 else 3.0 if hour >= 17 else 2.0, load=0.0,
                   charge={2: 3.0, 12: 2.0}, discharge={18: 1.0, 19: 1.0, 20: 1.0}, h12={"solar": 2.0},
                   h18={"use": 1.0}, h19={"use": 1.0}, h20={"use": 1.0})
    # the real battery: 1 + 3 * 0.9 + 2 * 0.9 - 3 / 0.9 = 2.1667 kWh at the end
    end = 1.0 + 2.7 + 1.8 - 3.0 / 0.9
    figures = _replay(hours, 1.0, end, LOSSY, wear=0.1)
    # the day: 3 kWh bought at 1.00 and 5 kWh of wear
    assert figures["actual"] == pytest.approx(3.0 * 1.0 + 5.0 * 0.1)
    # plain self-use: the 2 kWh of sun give 1.8 kWh in the battery and 1.62 kWh out of it; the other 1.38 kWh are bought at 3.00
    assert figures["cost"] == pytest.approx((3.0 - 1.62) * 3.0 + 2.0 * 0.1)
    # BattMind has 1.1667 kWh more left, worth the day's average price 2.0417 (6 * 1 + 11 * 2 + 7 * 3 = 49, / 24) less 10 %
    assert figures["ahead"] == pytest.approx(end - 1.0, abs=0.001)
    assert figures["value"] == pytest.approx((end - 1.0) * 49.0 / 24.0 * 0.9, abs=0.001)
    assert figures["saved"] == pytest.approx(4.34 - 3.5 + 2.14375, abs=0.001)


def test_buying_cheap_and_using_it_later_is_a_saving() -> None:
    hours = _hours(charge={0: 3.0, 1: 3.0, 2: 2.0}, discharge=dict.fromkeys(range(3, 19), 0.5))
    figures = _replay(hours)
    assert figures["saved"] == pytest.approx(8.0 * (3.0 - 1.0))  # without sun plain self-use leaves the battery empty
    assert (figures["ahead"], figures["value"]) == (0.0, 0.0)


def test_a_day_that_did_worse_is_negative() -> None:
    """The battery was held at the dear hours and used at the cheap ones."""
    price = lambda hour: 1.0 if hour < 12 else 3.0  # noqa: E731
    hours = _hours(price=price, load=1.0, charge={12: 3.0}, discharge={})  # bought at 3.00 from a battery that was full enough
    figures = _replay(hours, 4.0, 7.0)
    # plain self-use covers the hours 0-2 with 3 kWh: cost 9 * 1 + 12 * 3 = 45; the day: 12 * 1 + 12 * 3 + 3 * 3 = 57; 6 kWh more at 2.00
    assert figures["cost"] == pytest.approx(45.0) and figures["actual"] == pytest.approx(57.0)
    assert figures["value"] == pytest.approx(6.0 * 2.0)
    held = _hours(price=price, load=1.0, charge={}, discharge={0: 1.0, 1: 1.0, 2: 1.0, 3: 1.0, 4: 1.0})
    held[0]["use"] = 0.0  # one of them was sold at 0.50
    assert _replay(held, 6.0, 1.0)["saved"] < 0.0


@pytest.mark.parametrize("flicker", [0.0, 0.4, 0.9], ids=["clear", "some_clouds", "clouds"])
@pytest.mark.parametrize("parts", [1, 4], ids=["hours", "quarters"])
def test_a_battery_that_ran_plain_self_use_saved_nothing(parts: int, flicker: float) -> None:
    """Whatever the house, sun, prices and losses were: the same control is a difference of 0 on average, and no day is far from it.

    A day is not exactly 0, because a row only has sums: the last bit before the battery is empty (under SCORE_STANDBY_KW) is read as
    standby use, and what came first in an hour the battery got full in is not known. Without that this test would be exact."""
    source, saved = random.Random(14), []
    for _run in range(15):
        efficiency, level, previous = source.uniform(0.88, 0.98), source.uniform(1.0, 9.0), None
        for _day in range(10):
            hours, end = _self_use_day(source, level, efficiency, parts, flicker)
            ahead, value = previous_state(previous)
            previous = _replay(hours, level, end, lambda _: efficiency, wear=0.1, max_charge=5.0, max_discharge=5.0, ahead=ahead, value=value)
            saved.append(previous["saved"])
            level = end
    assert max(map(abs, saved)) < 0.4  # (a day costs around 25)
    assert sum(saved) / len(saved) == pytest.approx(0.0, abs=0.03)


def test_a_battery_that_followed_the_rule_with_steady_hours_saved_exactly_nothing() -> None:
    """Without anything hidden inside the rows the difference is 0 to the last digit, also with losses, wear and a full battery."""
    hours = _hours(price=lambda hour: 1.0 + hour % 5, load=0.0, h10={"solar": 3.0}, h11={"solar": 3.0}, h12={"solar": 3.0, "sell": -0.4},
                   h13={"solar": 3.0}, h19={"use": 2.0}, h20={"use": 1.0}, h21={"use": 3.5})
    level = 2.0
    for hour in hours:
        hour["charge"] = min(max(hour["solar"] - hour["use"], 0.0), 3.0, (9.0 - level) / 0.9)
        hour["discharge"] = min(max(hour["use"] - hour["solar"], 0.0), 3.0, (level - 1.0) * 0.9)
        level += hour["charge"] * 0.9 - hour["discharge"] / 0.9
    figures = _replay(hours, 2.0, level, LOSSY, wear=0.1)
    assert (figures["saved"], figures["ahead"]) == (0.0, 0.0)


def test_the_cost_of_the_day_is_the_one_of_the_score() -> None:
    """The same basis: ignored consumers, chargers on their own meter, standby, losses, wear and price intervals."""
    hours = _hours(charge={0: 3.0, 1: 3.0, 12: 1.0, 22: 0.03}, discharge={7: 2.5, **dict.fromkeys(range(15, 20), 0.5)},
                   h7={"ignored": 1.0}, h12={"solar": 3.0, "ignored": 0.5}, h13={"sell": -0.4, "solar": 2.0})
    hours[14:15] = [{**hours[14], "use": 0.125, "discharge": 0.1, "hours": 0.25, "buy": float(price)} for price in range(1, 5)]
    end = 1.0 + 7.0 * 0.9 - 5.4 / 0.9
    score, reason = day_score(hours, 1.0, end, 1.0, 9.0, [1.0, end], 3.0, 3.0, LOSSY, LOSSY, 0.1)
    assert reason is None
    # only the 1 kWh the battery gave the ignored consumer is told apart: it saved a purchase at 3.00
    assert _replay(hours, 1.0, end, LOSSY, wear=0.1)["actual"] == pytest.approx(score["actual"], abs=0.001)


def test_what_an_ignored_consumer_took_is_the_same_for_both() -> None:
    """The car got 2 kWh of the battery at 18:00: the replay's battery gives it the same, so self-use that did it saved nothing."""
    hours = _hours(price=lambda hour: 2.0, load=0.5, discharge={18: 2.5, 19: 0.5}, h18={"ignored": 7.0})
    hours[20:] = [{**hour, "use": 0.0} for hour in hours[20:]]
    hours[:18] = [{**hour, "use": 0.0} for hour in hours[:18]]
    assert _replay(hours, 5.0, 2.0)["saved"] == pytest.approx(0.0)
    # the sun went to the car first: none of it is a surplus for plain self-use
    sunny = _hours(load=0.0, h12={"solar": 2.0, "ignored": 2.0})
    assert _replay(sunny)["cost"] == pytest.approx(0.0) and _replay(sunny)["saved"] == pytest.approx(0.0)


# the energy left at the end of the day ---------------------------------------------------------------------------------


def test_energy_bought_for_tomorrow_is_not_a_loss_today() -> None:
    """3 kWh bought at 1.00 in the last hour: worth the average price 2.00, and the rest of the gain comes when it is used."""
    price = lambda hour: 1.0 if hour >= 12 else 3.0  # noqa: E731
    first = _replay(_hours(price=price, load=0.0, charge={23: 3.0}), 1.0, 4.0)
    assert (first["ahead"], first["value"], first["saved"]) == (3.0, 6.0, 3.0)
    second = _replay(_hours(price=price, load=1.0, discharge={0: 1.0, 1: 1.0, 2: 1.0}), 4.0, 1.0, ahead=first["ahead"], value=first["value"])
    assert second["ahead"] == 0.0
    assert first["saved"] + second["saved"] == pytest.approx(3.0 * (3.0 - 1.0))  # both days: bought at 1.00, saved 3.00


def test_a_day_that_ends_with_less_is_not_a_gain() -> None:
    """BattMind sold 3 kWh at 2.50 that plain self-use keeps: the energy it is behind is counted against it."""
    figures = _replay(_hours(price=lambda hour: 2.0, load=0.0, discharge={18: 3.0}, h18={"sell": 2.5}), 7.0, 4.0)
    assert figures["ahead"] == -3.0 and figures["value"] == pytest.approx(-6.0)
    assert figures["saved"] == pytest.approx(3.0 * 2.5 - 3.0 * 2.0)


def test_the_errors_of_the_end_level_cancel_out_over_days_in_a_row() -> None:
    """30 days in a row that each buy for the next day: the sum is what the bills say and the value of the last difference, whatever the
    prices of the days (that the energy was valued at) were."""
    source = random.Random(7)
    previous, total, bills, level = None, 0.0, 0.0, 1.0
    for _day in range(30):
        average = source.uniform(0.5, 4.0)
        used = level - 1.0
        hours = _hours(price=lambda hour: average, load=0.5, charge={23: 3.0}, discharge={h: used / 6 for h in range(6)} if used else {})
        ahead, value = previous_state(previous)
        previous = _replay(hours, level, 4.0, ahead=ahead, value=value)
        total += previous["saved"]
        bills += previous["cost"] - previous["actual"]
        level = 4.0
    assert previous["ahead"] == pytest.approx(3.0)
    assert total == pytest.approx(bills + previous["value"], abs=0.05)
    assert 0.0 < previous["value"] < 3.0 * 4.0


def test_every_day_left_out_leaves_one_estimate_in_the_sum() -> None:
    """3 kWh bought at 1.00 every evening, valued at 2.00 and used in a night at 3.00: a day after a day without a figure starts
    equal, so the value of the evening before the break is never settled against what the energy really saved."""
    price = lambda hour: 3.0 if hour < 12 else 1.0  # noqa: E731
    night = _hours(price=price, load=0.5, charge={23: 3.0}, discharge=dict.fromkeys(range(6), 0.5))
    sums = []
    for breaks in ((), (3,), (3, 6)):
        previous, bills, saved, unsettled = None, 0.0, 0.0, 0.0
        for day in range(9):
            if day in breaks:
                unsettled += previous["value"]
                previous = None
                continue
            ahead, value = previous_state(previous)
            previous = _replay(night, 4.0, 4.0, ahead=ahead, value=value)
            saved += previous["saved"]
            bills += previous["cost"] - previous["actual"]
        assert saved == pytest.approx(bills + unsettled + previous["value"], abs=0.01)
        sums.append(unsettled)
    assert sums[0] == 0.0 < sums[1] < sums[2]


def test_a_difference_that_stays_is_no_gain_when_the_prices_change() -> None:
    held = _hours(price=lambda hour: 4.0, load=0.0)
    assert _replay(held, 5.0, 5.0, ahead=3.0, value=3.0)["saved"] == 0.0
    assert carried_value(3.0, 3.0, 1.0, 4.0) == 1.0  # a third is left, with a third of the value
    assert carried_value(3.0, 3.0, 4.0, 2.0) == 5.0  # and 1 kWh more counts at the day's price
    assert carried_value(3.0, 3.0, -1.0, 2.0) == -2.0
    assert carried_value(0.0, 0.0, 0.0, 2.0) == 0.0


def test_standby_use_happens_to_both_batteries() -> None:
    """The level fell 1 kWh without a flow: the replay's battery lost it too, so a battery that only stood still saved nothing."""
    resting = _hours(load=0.0)
    assert _replay(resting, 6.0, 5.0)["saved"] == pytest.approx(0.0, abs=0.001)
    # a level that jumped is no standby use
    assert _replay_or_reason(resting, 6.0, 2.0) == (None, "drift")


def test_a_store_that_can_not_be_read_starts_the_day_equal() -> None:
    assert previous_state({"ahead": 2.0, "value": 3.5}) == (2.0, 3.5)
    for entry in (None, {}, "x", {"ahead": None, "value": 1.0}, {"ahead": float("nan"), "value": 1.0}, {"ahead": True, "value": 1.0}):
        assert previous_state(entry) == (0.0, 0.0)


# prices, sun and limits ------------------------------------------------------------------------------------------------


def test_without_sun_plain_self_use_only_empties_the_battery() -> None:
    hours = _hours(price=lambda hour: 2.0, load=1.0)
    assert _replay(hours, 3.0, 3.0)["cost"] == pytest.approx((24.0 - 2.0) * 2.0)  # the 2 kWh above the minimum are used


def test_sun_that_does_not_fit_is_exported_at_the_sell_price_also_a_negative_one() -> None:
    """3 kWh of sun into 1 kWh of room at a sell price of -0.40: plain self-use pays to export 2 kWh; BattMind had made room."""
    hours = _hours(price=lambda hour: 2.0, load=0.0, charge={12: 3.0}, h12={"solar": 3.0, "sell": -0.4})
    figures = _replay(hours, 6.0, 9.0, ahead=-2.0, value=-1.0)
    assert figures["cost"] == pytest.approx(2.0 * 0.4) and figures["actual"] == pytest.approx(0.0)
    assert figures["saved"] == pytest.approx(0.8 + 1.0)  # and the 2 kWh it was behind are caught up


def test_the_prices_of_every_interval_count() -> None:
    """The battery (0.5 kWh) covers the first quarter of the hour, at its price 4.00, not at the hour's average of 2.50."""
    quarters = [{"use": 0.5, "solar": 0.0, "ignored": 0.0, "charge": 0.0, "discharge": 0.0, "buy": price, "sell": 0.0, "hours": 0.25}
                for price in (4.0, 3.0, 2.0, 1.0)]
    assert _replay(quarters, 1.5, 1.5)["cost"] == pytest.approx(0.5 * (3.0 + 2.0 + 1.0))
    # and the power is a quarter's: 3 kW give at most 0.75 kWh
    quarters[0]["use"] = 2.0
    assert _replay(quarters, 5.0, 5.0)["cost"] == pytest.approx((2.0 - 0.75) * 4.0)


def test_wear_is_paid_for_what_each_side_charged() -> None:
    hours = _hours(price=lambda hour: 2.0, load=0.0, charge={2: 2.0}, h12={"solar": 1.0, "sell": 0.0}, discharge={18: 2.0}, h18={"use": 2.0})
    without, worn = _replay(hours, wear=0.0), _replay(hours, wear=0.5)
    assert worn["actual"] - without["actual"] == pytest.approx(2.0 * 0.5)
    assert worn["cost"] - without["cost"] == pytest.approx(1.0 * 0.5)


@pytest.mark.parametrize(
    ("hour", "start", "end", "ahead", "counted"),
    [
        # both batteries are full: whatever was cut, neither could have stored it
        ({"use": 0.5, "solar": 0.5}, 9.0, 9.0, 0.0, True),
        # BattMind's battery is full, the replay's has room for sun nobody measured
        ({"use": 0.5, "solar": 0.5}, 9.0, 9.0, 4.0, False),
        # the real battery took the sun and had room for more: nothing was cut
        ({"use": 0.5, "solar": 1.5, "charge": 1.0}, 4.0, 5.0, 1.0, True),
        # power was exported all the same: the inverter did not follow the stop
        ({"use": 0.5, "solar": 2.5}, 9.0, 9.0, 4.0, True),
        # it was dark, or the house used all of the sun
        ({"use": 0.5, "solar": 0.0}, 9.0, 9.0, 4.0, True),
        ({"use": 2.0, "solar": 1.0}, 9.0, 9.0, 4.0, True),
    ],
    ids=["both_full", "room", "charging", "exported", "dark", "used"],
)
def test_an_export_stop_leaves_the_day_out_only_when_the_cut_sun_matters(hour: dict, start: float, end: float, ahead: float, counted: bool) -> None:
    hours = _hours(load=0.0, h12={**hour, "sell": -0.3, "cut": "stop"})
    figures, reason = _replay_or_reason(hours, start, end, ahead=ahead, value=ahead)
    assert (figures is not None, reason) == (counted, None if counted else "sun")
    if hour["solar"] == 2.5:  # with a limit that is always there an export says nothing about what was cut above it
        hours[12]["cut"] = "limit"
        assert _replay_or_reason(hours, start, end, ahead=ahead, value=ahead) == (None, "sun")


@pytest.mark.parametrize("cut", ["stop", "limit"])
def test_what_plain_self_use_could_not_export_costs_nothing_where_the_export_is_cut(cut: str) -> None:
    """The replay's battery is full (9 kWh), the real one takes 7 kWh of sun from 2 kWh, at a sell price of -0.40: with the same stop
    or limit the sun would have been cut, not exported, so 7 * 0.40 = 2.80 is no saving."""
    sun = {"solar": 2.0, "sell": -0.4, "cut": cut}
    hours = _hours(price=lambda hour: 2.0, load=0.0, charge={10: 2.0, 11: 2.0, 12: 2.0, 13: 1.0}, h10=dict(sun), h11=dict(sun), h12=dict(sun),
                   h13={**sun, "solar": 1.0})
    figures = _replay(hours, 2.0, 9.0, ahead=-7.0, value=-7.0)
    assert (figures["cost"], figures["actual"], figures["saved"]) == (0.0, 0.0, 7.0)  # (it caught up with what it was behind)
    # what the meter measured did leave the house: 1 of the 2 kWh of the hour counts at the price, the other does not
    hours[10]["charge"], hours[13]["charge"], hours[13]["solar"] = 1.0, 2.0, 2.0
    assert _replay(hours, 2.0, 9.0, ahead=-7.0, value=-7.0)["cost"] == pytest.approx(1.0 * 0.4)
    # a price that pays is counted as in any other hour, and without a cut a negative one is too
    for hour in hours:
        hour["sell"] = 0.5
    assert _replay(hours, 2.0, 9.0, ahead=-7.0, value=-7.0)["cost"] == pytest.approx(-8.0 * 0.5)
    for hour in hours:
        hour["sell"], hour["cut"] = -0.4, None
    assert _replay(hours, 2.0, 9.0, ahead=-7.0, value=-7.0)["cost"] == pytest.approx(8.0 * 0.4)


@pytest.mark.parametrize("cut", ["stop", "limit"])
def test_an_ignored_consumer_does_not_show_that_no_sun_was_cut(cut: str) -> None:
    """A car that takes 11 kW for 15 minutes of an hour with 4 kW of sun to have: 1.375 kWh of sun were measured, the house used 0.5 and
    the car bought 1.875. In the other 45 minutes the full battery let 3.5 kW of sun be cut, which plain self-use had room for: with
    the purchase as a proof of no cut sun the saving was some 4.50 too high at a price of 2.00."""
    hours = _hours(load=0.0, h12={"use": 0.5, "solar": 1.375, "ignored": 2.75, "cut": cut})
    assert _replay_or_reason(hours, 9.0, 9.0, ahead=4.0, value=4.0) == (None, "sun")
    # the battery gave the car the power: the same
    hours[12]["discharge"] = 1.875
    assert _replay_or_reason(hours, 9.0, 7.125, ahead=4.0, value=4.0) == (None, "sun")
    # no room in the replay's battery: it could not have stored more
    hours[12]["discharge"] = 0.0
    assert _replay_or_reason(hours, 9.0, 9.0)[1] is None
    # the house itself used more than the sun gave
    hours[12]["use"] = 2.0
    assert _replay_or_reason(hours, 9.0, 9.0, ahead=4.0, value=4.0)[1] is None


def test_grid_charging_in_a_row_is_not_passing_clouds() -> None:
    """3 kWh bought and 1 kWh given to the house in the same row, with 0.4 kWh of sun: more charged than the sun gave. Plain self-use
    only covers the 0.6 kWh the sun left, without the loss and wear of a round trip."""
    hours = _hours(price=lambda hour: 2.0, load=0.0, h12={"use": 1.0, "solar": 0.4, "charge": 3.0, "discharge": 1.0})
    end = 5.0 + 3.0 * 0.9 - 1.0 / 0.9
    assert _replay(hours, 5.0, end, LOSSY, wear=0.5)["cost"] == 0.0
    # charged by no more than the sun gave: clouds, which any control has the wear of
    hours[12].update(use=1.0, solar=1.0, charge=0.5, discharge=0.5)
    assert _replay(hours, 5.0, 5.0 + 0.45 - 0.5 / 0.9, LOSSY, wear=0.5)["cost"] == pytest.approx(0.5 * 0.5)


def test_a_battery_that_can_not_be_modelled_has_no_figure() -> None:
    assert _replay_or_reason(_hours(), 5.0, 5.0, low=5.0, high=5.0) == (None, "battery")
    assert _replay_or_reason(_hours(), 5.0, 5.0, max_charge=0.0, max_discharge=0.0) == (None, "battery")


# the recording ---------------------------------------------------------------------------------------------------------

KEY = DAY.isoformat()


def test_a_recorded_day_is_compared_and_saved_with_the_database() -> None:
    """The battery takes 9 kWh in the cheap night hours and gives 6 in the dear evening (test_analysis._buffers)."""
    engine = _engine()
    day = _record_day(engine)
    figures = day["self_use"]
    assert set(figures) == {"saved", "cost", "actual", "ahead", "value"} and "no_self_use" not in day
    assert figures["actual"] == pytest.approx(day["score"]["actual"], abs=0.001)
    assert figures["saved"] > 0.0
    assert len(json.dumps(encode(figures))) < 100  # (bytes a day)
    assert decode(json.loads(json.dumps(encode(day))))["self_use"] == figures


def _next_day(engine, rows: list[dict] | None = None, date: datetime.date = DAY + datetime.timedelta(days=1), previous: dict | None = None) -> dict:
    """Close `date` from hour rows (as they are recorded: 0.6 kWh of house an hour at 2.00, the battery still) and return the day."""
    keys = sorted(engine._hour_keys(date.isoformat(), TZ))
    row = {"home": 0.6, "ignored": 0.0, "use": 0.6, "solar": 0.0, "charge": 0.0, "discharge": 0.0, "soc": 50.0, "buy": 2.0, "sell": 1.0,
           "sv": SCORE_VERSION, "flows": 2, "pred": {}}
    rows = rows or [dict(row) for _ in keys]
    before = (date - datetime.timedelta(days=1)).isoformat()
    if previous is not None:
        engine.analysis_db["days"][before] = previous
    engine.analysis_db["hours"].update(zip(keys, rows))
    snap = snapshot(datetime.datetime.combine(date, datetime.time(23, 59)), 50.0)

    def close() -> None:
        engine._analysis_day(date, final=True)

    engine.close_test_day = close
    result = engine.run_job(snap, close)
    assert result.error is None, result.error
    return engine.analysis_db["days"][date.isoformat()]


ENDED = {"final": True, "soc_end": 50.0, "soc_exact": True}


def test_the_level_goes_on_from_the_day_before_also_after_a_restart_and_into_a_new_month() -> None:
    first = datetime.date(2026, 11, 1)
    known = {"saved": 1.0, "cost": 1.0, "actual": 1.0, "ahead": 3.0, "value": 4.5}
    engine = _engine()
    engine.load_analysis_db(decode(json.loads(json.dumps(encode({"days": {"2026-10-31": {**ENDED, "self_use": known}}})))))
    day = _next_day(engine, date=first)
    # 50 % is 5 kWh and the minimum is under 2: the replay starts 3 kWh lower, so it has less for the house
    fresh = _next_day(_engine(), date=first, previous=dict(ENDED))
    assert day["self_use"]["cost"] > fresh["self_use"]["cost"]
    assert day["self_use"]["ahead"] == pytest.approx(fresh["self_use"]["ahead"], abs=SCORE_STANDBY_KW)  # both replays are empty at the end (but for the last bit)


def test_calculating_a_day_again_gives_the_same_figure() -> None:
    engine = _engine()
    before = {**ENDED, "self_use": {"saved": 0.0, "cost": 0.0, "actual": 0.0, "ahead": 1.0, "value": 2.0}}
    day = _next_day(engine, previous=before)
    assert _next_day(engine, previous=before)["self_use"] == day["self_use"]


@pytest.mark.parametrize(
    ("kwargs", "patch", "reason"),
    [
        ({"skip": (5,)}, None, "hours"),
        ({"seed": False}, None, "soc"),
        ({}, "price", "prices"),
        ({}, "sensor", "gap"),
        ({}, "batteries", "batteries"),
    ],
    ids=["hour", "level", "price", "sensor", "several_batteries"],
)
def test_a_day_that_can_not_be_trusted_is_left_out_with_its_reason(kwargs: dict, patch: str | None, reason: str, monkeypatch) -> None:
    engine = _engine()
    buffers = _buffers()
    if patch == "price":
        real = engine.real_hour_price
        monkeypatch.setattr(engine, "real_hour_price", lambda hour, sell_prices=False: None if hour.hour == 9 else real(hour, sell_prices))
    if patch == "sensor":
        lost = datetime.datetime.combine(DAY, datetime.time(7), tzinfo=TZ).timestamp()
        buffers["sensor.consumption"] = [(ts, None if ts == lost else value) for ts, value in buffers["sensor.consumption"]]
    if patch == "batteries":
        compare = engine._analysis_self_use

        def with_another(*args):
            engine._snap.other_batteries = 1
            return compare(*args)

        monkeypatch.setattr(engine, "_analysis_self_use", with_another)
    day = _record_day(engine, buffers, **kwargs)
    assert day["no_self_use"] == reason and "self_use" not in day
    published = engine.run_job(snapshot(datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(0, 30)), 20.0), engine.publish_analysis)
    analysis = published.attributes["analysis"]
    assert analysis["self_use_missing"][reason] == 1 and KEY not in [row["date"] for row in analysis["self_use"]]


async def test_only_an_enabled_battery_on_the_same_house_sensor_counts_as_another(hass, loaded_entry) -> None:
    house = loaded_entry.options["power_consumption_entity_id"]
    snapshot_now = loaded_entry.runtime_data._async_snapshot
    assert (await snapshot_now()).other_batteries == 0
    for options, disabled in (({"power_consumption_entity_id": "sensor.another_house"}, None),
                              ({"power_consumption_entity_id": house}, ConfigEntryDisabler.USER), ({}, None)):
        MockConfigEntry(domain=DOMAIN, data={"entity_prefix": "other"}, options=options, disabled_by=disabled).add_to_hass(hass)
    assert (await snapshot_now()).other_batteries == 0
    MockConfigEntry(domain=DOMAIN, data={"entity_prefix": "second"}, options={"power_consumption_entity_id": house}).add_to_hass(hass)
    assert (await snapshot_now()).other_batteries == 1


def test_a_day_corrected_from_the_statistics_loses_the_figure() -> None:
    """Its hours are replaced, so the figure no longer belongs to the day: left out, not kept wrong."""
    engine = _engine()
    keys = sorted(engine._hour_keys(KEY, TZ))
    row = {"home": 0.6, "ignored": 0.0, "use": 0.6, "solar": 0.0, "charge": 1.0, "discharge": 0.0, "soc": 50.0, "buy": 2.0, "sell": 1.0}
    day = {**_figures(1.0), "charged": 0.0, "discharged": 0.0}
    assert engine._analysis_correct_flows(KEY, day, {key: dict(row) for key in keys}, set(keys), 50.0, 10.0, TZ)
    assert day["no_self_use"] == "history" and "self_use" not in day


def test_a_failure_leaves_the_day_out_and_keeps_the_rest_of_it(monkeypatch) -> None:
    def broken(*_args, **_kwargs):
        raise ValueError("broken")

    monkeypatch.setattr("custom_components.battmind.engine.analysis.recording.replay_day", broken)
    day = _record_day(_engine())
    assert day["no_self_use"] == "battery" and day["score"] and day["charged"] > 0.0


@pytest.mark.parametrize(("date", "hours", "reason"), [(datetime.date(2026, 3, 29), 23, None), (datetime.date(2026, 10, 25), 24, "hours")],
                         ids=["23_hours", "25_hours"])
def test_the_days_of_the_clock_change(date: datetime.date, hours: int, reason: str | None) -> None:
    """The day of 23 hours is whole; on the day of 25 hours the repeated hour has one key and its energy is lost."""
    engine = _engine()
    day = _next_day(engine, date=date, previous=dict(ENDED))
    assert day["hours"] == hours and day.get("no_self_use") == reason
    assert ("self_use" in day) is (reason is None)


def test_hours_recorded_by_an_older_version_keep_the_known_figure() -> None:
    engine = _engine()
    day = _next_day(engine, previous=dict(ENDED))
    date = (DAY + datetime.timedelta(days=1)).isoformat()
    for key, row in engine.analysis_db["hours"].items():
        if key.startswith(date):
            row["sv"] = SCORE_VERSION - 1
    snap = snapshot(datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(23, 59)), 50.0)
    engine.run_job(snap, engine.close_test_day)
    assert engine.analysis_db["days"][date]["self_use"] == day["self_use"]
    del engine.analysis_db["days"][date]
    engine.run_job(snap, engine.close_test_day)
    assert engine.analysis_db["days"][date]["no_self_use"] == "version"


def _solar_engine():
    engine = _engine()
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    return engine


def _solar_rows(**changes) -> list[dict]:
    row = {"home": 0.6, "ignored": 0.0, "use": 0.6, "solar": 0.0, "charge": 0.0, "discharge": 0.0, "soc": 50.0, "buy": 2.0, "sell": 1.0,
           "sv": SCORE_VERSION, "flows": 2, "pred": {}, "sun": True}
    rows = [dict(row) for _ in range(24)]
    rows[12].update(changes)
    return rows


def test_a_lost_solar_sensor_is_not_a_day_without_sun() -> None:
    engine = _solar_engine()
    buffers = _buffers()
    stamp = lambda hour: datetime.datetime.combine(DAY, datetime.time(hour), tzinfo=TZ).timestamp()  # noqa: E731
    midnight = stamp(0) - 3600
    # unavailable in the dark: nothing is missing (no sun events in the snapshot: 07:00-19:00 is the day)
    buffers["sensor.solar_production"] = [(midnight, None), (stamp(7), 0.0), (stamp(12), 100.0), (stamp(13), 0.0), (stamp(18), None)]
    day = _record_day(engine, buffers)
    assert "self_use" in day, day.get("no_self_use")
    # lost at 12:00-13:00: the sun of the hour is not known, for this figure. The score is as it always was
    buffers["sensor.solar_production"] = [(midnight, 0.0), (stamp(12), None), (stamp(13), 0.0)]
    lost = _record_day(_solar_engine(), buffers)
    assert lost["no_self_use"] == "gap" and lost["score"]["actual"] is not None


def test_a_solar_sensor_that_is_away_in_the_polar_night_misses_nothing() -> None:
    engine, buffers = _solar_engine(), _buffers()
    midnight = datetime.datetime.combine(DAY, datetime.time(0), tzinfo=TZ).timestamp() - 3600
    buffers["sensor.solar_production"] = [(midnight, None)]
    no_events = {DAY: {"sunrise": None, "sunset": None}}

    def close(polar_night: frozenset) -> list[bool]:
        snap = snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59)), 50.0)
        snap.sun_events, snap.polar_night, snap.buffers = no_events, polar_night, buffers
        known: list[bool] = []

        def read() -> None:
            start = datetime.datetime.combine(DAY, datetime.time(0))
            known.extend(engine._analysis_sun_known(start + datetime.timedelta(hours=hour), start + datetime.timedelta(hours=hour + 1)) for hour in range(23))

        assert engine.run_job(snap, read).error is None
        return known

    assert all(close(frozenset({DAY})))
    # a day without a sunrise may also be one where the sun never sets: there the sensor is needed
    assert not all(close(frozenset()))
    assert not all(close(frozenset({DAY - datetime.timedelta(days=1)})))


async def test_the_polar_night_is_told_from_the_midnight_sun(hass, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    for latitude, date, polar_night in ((78.2, datetime.date(2026, 12, 21), True), (78.2, datetime.date(2026, 6, 21), False),
                                        (-77.8, datetime.date(2026, 6, 21), True), (-77.8, datetime.date(2026, 12, 21), False),
                                        (55.7, datetime.date(2026, 12, 21), False)):
        hass.config.latitude = latitude
        await hass.async_block_till_done()
        coordinator._sun_cache = {}
        events = coordinator._sun_events(datetime.datetime.combine(date, datetime.time(12)))
        assert (events[date]["sunrise"] is None) is (latitude != 55.7), (latitude, date)
        assert (date in coordinator._polar_night(events)) is polar_night, (latitude, date)
    assert (await coordinator._async_snapshot()).polar_night == frozenset()


def test_a_sun_height_that_can_not_be_calculated_never_stops_the_calculation(loaded_entry, monkeypatch) -> None:
    import astral.sun

    def fail(*_args):
        raise ValueError("no sun")

    monkeypatch.setattr(astral.sun, "elevation", fail)
    assert loaded_entry.runtime_data._polar_night({DAY: {"sunrise": None, "sunset": None}}) == frozenset()


def test_a_solar_day_recorded_before_the_sun_was_checked_is_left_out() -> None:
    rows = _solar_rows()
    for row in rows:
        del row["sun"]
    assert _next_day(_solar_engine(), rows, previous=dict(ENDED))["no_self_use"] == "version"


def test_the_hours_of_an_export_stop_reach_the_replay() -> None:
    date = DAY + datetime.timedelta(days=1)
    before = {**ENDED, "self_use": {"saved": 0.0, "cost": 0.0, "actual": 0.0, "ahead": 2.0, "value": 2.0}}
    rows = lambda: _solar_rows(solar=0.6, sell=-0.2)  # noqa: E731
    engine = _solar_engine()
    assert "self_use" in _next_day(engine, rows(), previous=before)
    engine.analysis_db["export_stop"] = {"hours": [datetime.datetime.combine(date, datetime.time(12))]}
    assert _next_day(engine, rows(), previous=before)["no_self_use"] == "sun"
    engine.analysis_db["export_stop"] = {"hours": []}
    engine.config["solar"]["export_limited"] = True
    assert _next_day(engine, rows(), previous=before)["no_self_use"] == "sun"


def test_the_refund_and_the_fixed_sell_price_are_in_both_costs(monkeypatch) -> None:
    """The kept hours have the published prices: a purchase counts at buy_value(), a sale at sell_value()."""
    engine = _solar_engine()
    monkeypatch.setattr(engine, "buy_value", lambda price: price - 0.5)
    monkeypatch.setattr(engine, "sell_value", lambda price: 3.0 - price)
    given: list = []
    monkeypatch.setattr("custom_components.battmind.engine.analysis.recording.replay_day", lambda hours, *args: given.extend(hours) or (None, "test"))
    _next_day(engine, _solar_rows(), previous=dict(ENDED))
    assert len(given) == 24 and {(hour["buy"], hour["sell"]) for hour in given} == {(1.5, 2.0)}


# what is published -----------------------------------------------------------------------------------------------------


def _published(days: dict[str, dict], today: datetime.date) -> dict:
    engine = started_engine(datetime.datetime.combine(today, datetime.time(0, 5)), 20.0)
    engine.analysis_db["days"] = days
    result = engine.run_job(snapshot(datetime.datetime.combine(today, datetime.time(12, 0)), 20.0), engine.publish_analysis)
    return result.attributes["analysis"]


def _figures(saved: float) -> dict:
    return {"final": True, "self_use": {"saved": saved, "cost": 10.0 + saved, "actual": 10.0, "ahead": 0.0, "value": 0.0}}


def test_the_month_adds_the_days_up_and_counts_the_ones_left_out() -> None:
    days = {
        "2026-09-29": _figures(100.0),
        "2026-09-30": {"final": True, "no_self_use": "prices"},
        "2026-10-01": _figures(4.0),
        "2026-10-02": _figures(-1.5),  # a day that did worse
        "2026-10-03": {"final": True, "no_self_use": "gap"},
        # 2026-10-04 was never recorded
        "2026-10-05": _figures(0.0),
        "2026-10-06": {"home": 1.0, "self_use": {"saved": 999.0}},  # today: not over
    }
    analysis = _published(days, datetime.date(2026, 10, 6))
    months = {row["month"]: row for row in analysis["months"]}
    assert (months["2026-09"]["saved_self_use"], months["2026-09"]["self_use_days"], months["2026-09"]["self_use_missing"]) == (100.0, 1, 1)
    assert (months["2026-10"]["saved_self_use"], months["2026-10"]["self_use_days"], months["2026-10"]["self_use_missing"]) == (2.5, 3, 2)
    assert (analysis["total"]["saved_self_use"], analysis["total"]["self_use_days"], analysis["total"]["self_use_missing"]) == (102.5, 4, 3)
    assert [(row["date"][-2:], row["saved"]) for row in analysis["self_use"]] == [("29", 100.0), ("01", 4.0), ("02", -1.5), ("05", 0.0)]
    assert analysis["self_use_missing"] == {"prices": 1, "gap": 1, "hours": 1}


def test_a_month_from_before_the_figure_has_none() -> None:
    analysis = _published({"2026-09-30": {"final": True, "home": 5.0}, "2026-10-01": {"final": True, "home": 5.0}}, datetime.date(2026, 10, 2))
    for row in (*analysis["months"], analysis["total"]):
        assert row["saved_self_use"] is None
    assert all(row["self_use_days"] is None and row["self_use_missing"] is None for row in analysis["months"])
    assert analysis["self_use"] == [] and analysis["self_use_missing"] == {"history": 2}


def test_only_the_last_30_days_are_listed_and_the_month_keeps_all() -> None:
    today = datetime.date(2026, 11, 1)
    days = {(today - datetime.timedelta(days=back)).isoformat(): _figures(1.0) for back in range(1, 41)}
    analysis = _published(days, today)
    assert len(analysis["self_use"]) == 30
    assert {row["month"]: row["saved_self_use"] for row in analysis["months"]} == {"2026-09": 9.0, "2026-10": 31.0}


# the dashboard card and the texts --------------------------------------------------------------------------------------


def _card(language: str, **options) -> str:
    dashboard = yaml.safe_load(render_dashboard(build_config({**default_options(), "language": language, **options}), "mine"))
    cards = [card for view in dashboard["views"] for part in view["sections"] for card in part["cards"]]
    (card,) = [card["content"] for card in cards if "a.self_use_missing" in card.get("content", "")]
    return card


@pytest.mark.parametrize("language", list(LANGUAGES))
async def test_the_card_shows_months_days_and_reasons_in_every_language(hass, language: str) -> None:
    reasons = ("hours", "gap", "prices", "soc", "drift", "battery", "history", "version", "sun", "batteries")
    days = [{"date": f"2026-10-{number:02d}", "saved": -1.25 if number == 20 else 0.5, "cost": 9.0, "actual": 10.25} for number in range(1, 21)]
    hass.states.async_set("sensor.mine_analysis", "0", {
        "months": [{"label": "Sep 26", "saved_self_use": None, "self_use_days": None, "self_use_missing": None},
                   {"label": "Oct 26", "saved_self_use": 8.25, "self_use_days": 20, "self_use_missing": 10},
                   {"label": "Nov 26", "saved_self_use": None, "self_use_days": 0, "self_use_missing": 2}],
        "total": {"saved_self_use": 8.25, "self_use_days": 20, "self_use_missing": 12},
        "self_use": days, "self_use_missing": dict.fromkeys(reasons, 1),
    })
    shown = Template(_card(language), hass).async_render(parse_result=False)
    assert "@@" not in shown
    assert re.search(r"\| \*\*Oct 26\*\* \| ≈8\.25 \| 20 \| 10 \|", shown), shown
    assert re.search(r"\| \*\*Nov 26\*\* \| – \| 0 \| 2 \|", shown), shown  # a month without a day that counts is not 0
    assert "Sep 26" not in shown
    assert "| 19/10 | 9.0 | 10.25 | 1.75 | ≈0.5 |" in shown  # 9.00 - 10.25 + 1.75: the row adds up
    assert "| 20/10 | 9.0 | 10.25 | 0.0 | ≈-1.25 |" in shown  # a worse day is shown as it is
    # 15 rows open, the others folded, each table without an empty line in it
    assert len(re.findall(r"^\| \d\d/10 \|", shown.split("<details>")[0], re.MULTILINE)) == 15
    assert len(re.findall(r"^\| \d\d/10 \|", shown, re.MULTILINE)) == 20
    texts = load_texts(language)
    assert all(texts[f"dashboard.{'self_use' if reason in ('sun', 'batteries') else 'score'}_no_{reason}"] in shown for reason in reasons)


async def test_the_card_says_when_there_is_nothing_yet(hass) -> None:
    hass.states.async_set("sensor.mine_analysis", "0", {"months": [], "total": {}, "self_use": [], "self_use_missing": {}})
    assert load_texts("en")["dashboard.no_data_yet"] in Template(_card("en"), hass).async_render(parse_result=False)


@pytest.mark.parametrize("production", ["", "sensor.solar"], ids=["no_sun", "sun"])
def test_the_section_is_there_with_and_without_solar_panels(production: str) -> None:
    assert _card("en", production_entity_id=production)


def test_the_read_more_names_what_the_card_shows() -> None:
    for language in LANGUAGES:
        texts = load_texts(language)
        explained = texts["dashboard.self_use_explain"]
        for key in ("self_use_cost", "self_use_actual", "self_use_energy", "self_use_saved", "self_use_days", "self_use_left_out"):
            assert texts[f"dashboard.{key}"] in explained, (language, key)


def test_the_docs_describe_the_figure() -> None:
    docs = Path(__file__).parents[1] / "docs"
    analysis = (docs / "dashboard-analysis.md").read_text(encoding="utf-8")
    assert "### Savings against plain self-use" in analysis
    for name in ("saved_self_use", "self_use_days", "self_use_missing"):
        assert f"`{name}`" in analysis
    assert "estimated_saved_vs_self_use" in (docs / "ai-tools.md").read_text(encoding="utf-8")
