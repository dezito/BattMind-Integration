"""The refund (user decision): every bought kWh gets it, a sold kWh never does. So a buy price is valued less the refund where
it becomes money or is shown (the plan, the booking, the battery price, the score, the what-if, the price chart), and the
kept prices stay as they are: the provider's prices as published, the price history without the refund."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.const import build_config
from custom_components.battmind.engine.analysis import recording
from custom_components.battmind.engine.whatif import engine_part as what_if_module
from custom_components.battmind.engine.whatif.replay import ReplayInputs
from custom_components.battmind.management.dashboard_build import render_dashboard

from .test_analysis import _buffers, _level
from .engine_helpers import DAY, OPTIONS, charge_hours, snapshot, started_engine
from .planner_helpers import OFF, _what_if_data, planned, realistic_snapshot, sales

REFUND = 1.5
FLAT = 2.0  # every hour costs the same, so only the refund can make buying pay; the sale price is FLAT - 0.9


def _assert_bought_at_the_price_less_the_refund(engine, hours: list, refund: float) -> None:
    """(Later days are forecasts, which are a little dearer than FLAT: compared with the published price of each hour.)"""
    published = engine.grid_price_cache["prices"]
    assert [engine.charge_hours[ts]["Price"] for ts in hours] == pytest.approx([published[ts] - refund for ts in hours], abs=0.011)


def _flat_plan(refund: float, rule: str, level: float = 5, **settings):
    engine, result = planned(0, level, {**OFF, rule: True, **settings}, price_fn=lambda _moment: FLAT, options={"refund": refund})
    return engine, result


@pytest.mark.parametrize(
    ("refund", "settings", "buys"),
    [
        (0.0, {}, False),  # bought for 2.0, sold for 1.1
        (REFUND, {}, True),  # bought for 0.5, sold for 1.1: pays after the loss and the wear
        (REFUND, {"min_profit_per_kwh": 5.0}, False),  # pays, but not what the user asks a sale to earn
    ],
    ids=["a loss without a refund", "pays with the refund", "under the wanted profit"],
)
def test_buy_to_sell_counts_the_refund_on_the_purchase_only_and_still_has_to_pay(refund: float, settings: dict, buys: bool) -> None:
    engine, _ = _flat_plan(refund, "grid_charge_to_sell", **settings)
    bought = [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("grid_charge_to_sell")]
    assert bool(bought) is buys
    if buys:
        sold = [sale for sale in sales(engine).values() if sale["title"] == "Sælger strøm købt billigt"]
        assert sold and all(sale["profit"] > 0.0 for sale in sold)
        _assert_bought_at_the_price_less_the_refund(engine, bought, REFUND)


def test_a_refund_above_the_price_is_a_negative_buy_price() -> None:
    """The refund is paid on every bought kWh, so a price under it pays for charging, like a negative price."""
    without, _ = _flat_plan(0.0, "negative_price_planner", level=30)
    engine, _ = _flat_plan(FLAT + 1.0, "negative_price_planner", level=30)
    assert not [ts for ts in charge_hours(without) if without.charge_hours[ts].get("negative_price_planner")]
    bought = [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("negative_price_planner")]
    assert bought
    _assert_bought_at_the_price_less_the_refund(engine, bought, FLAT + 1.0)
    assert all(engine.charge_hours[ts]["Price"] < 0.0 and engine.charge_hours[ts]["Cost"] < 0.0 for ts in bought)


def test_the_price_chart_shows_what_a_kwh_costs_and_the_kept_prices_stay_as_published() -> None:
    engine, _ = planned(0, 30, {**OFF}, price_fn=lambda _moment: FLAT, options={"refund": REFUND})
    result = engine.run_job(realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(0, 30)), 30), engine.price_chart_rows)
    assert result.error is None, result.error
    rows = [row for row in result.value if row["buy"] is not None]
    assert rows and rows[0]["buy"] == pytest.approx(FLAT - REFUND, abs=0.006)
    assert rows[0]["sell"] == pytest.approx(FLAT - 0.9 - 0.03, abs=0.011)  # the sell price: no refund
    assert engine.grid_price_cache["prices"][datetime.datetime.combine(DAY, datetime.time(0))] == pytest.approx(FLAT, abs=0.006)


def test_a_booking_has_the_refund_off_once_also_when_the_hour_is_booked_again() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = started_engine(now, 50.0, options={"refund": REFUND})
    gross = engine.grid_price_cache["prices"][now.replace(minute=0)]
    first = engine.run_job(snapshot(now, 50.0), engine.charging_history, now, False)
    assert first.error is None, first.error
    prices = first.value["prices"]
    assert prices["buy_price"] == pytest.approx(gross - REFUND, abs=0.002)
    again = engine.run_job(snapshot(now, 50.0), engine.charging_history, now, False, None, None, prices)
    assert again.error is None, again.error
    assert again.value["prices"]["buy_price"] == pytest.approx(prices["buy_price"], abs=0.002)


def test_the_score_and_the_analysis_value_bought_energy_less_the_refund_and_keep_the_hours_as_published(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the hour end of a day: the recording needs no plan (and 24 plans would make the test slow)."""
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0, options={"refund": REFUND})
    engine.analysis_db["days"][(DAY - datetime.timedelta(days=1)).isoformat()] = {"final": True, "soc_end": 20.0, "soc_exact": True}
    scored: list = []
    day_score = recording.day_score

    def spy(hours, *args, **kwargs):
        scored.append(hours)
        return day_score(hours, *args, **kwargs)

    monkeypatch.setattr(recording, "day_score", spy)
    buffers = _buffers()
    for hour in range(24):
        now = datetime.datetime.combine(DAY, datetime.time(hour, 59))
        snap = snapshot(now, _level(hour))
        snap.buffers = buffers
        assert engine.run_job(snap, engine.hour_end, now.replace(minute=0)).error is None
    day = engine.analysis_db["days"][DAY.isoformat()]
    rows = [engine.analysis_db["hours"][f"{DAY.isoformat()}T{hour:02d}"] for hour in range(24)]
    published = [1.0 + (1.5 if 17 <= hour <= 20 else 0.6 if 7 <= hour <= 16 else 0.0) + hour / 100 for hour in range(24)]
    assert [row["buy"] for row in rows] == pytest.approx(published, abs=0.002)  # kept as published
    assert scored and [hour["buy"] for hour in scored[-1]] == pytest.approx([price - REFUND for price in published], abs=0.002)
    assert day["price_sum"] == pytest.approx(sum(published) - 24 * REFUND, abs=0.01)


def test_the_what_if_takes_the_refund_off_the_historical_prices_once(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True, options={"refund": REFUND})
    data = _what_if_data(engine)
    published = dict(data["stats"]["sensor.historical_buy"])
    seen: list = []
    planned_prices: list = []
    replay_history, replay_plan = what_if_module.replay_history, ReplayInputs.replay_plan

    def spy_history(engine_class, config, prefix, texts, settings, tz, hours, *args, **kwargs):
        seen.extend(hours)
        return replay_history(engine_class, config, prefix, texts, settings, tz, hours, *args, **kwargs)

    def spy_plan(self, window, sell, execute):
        actions = replay_plan(self, window, sell, execute)
        expected = {hour.timestamp: hour.buy for hour in window}
        planned_prices.extend((row["buy"], expected[row["hour"]]) for row in self.optimizer_shadow["hours"] if row["hour"] in expected)
        return actions

    monkeypatch.setattr(what_if_module, "replay_history", spy_history)
    monkeypatch.setattr(ReplayInputs, "replay_plan", spy_plan)
    result = engine.run_job(realistic_snapshot(now, 40, {"optimizer_control": True}), engine.what_if, data, {})
    assert result.error is None, result.error
    tz = realistic_snapshot(now, 40).tz
    assert seen and all(hour.buy == pytest.approx(published[hour.timestamp.replace(tzinfo=tz).timestamp()] - REFUND) for hour in seen)
    assert planned_prices and all(shown == pytest.approx(given, abs=0.006) for shown, given in planned_prices)  # not off twice


def test_the_price_chart_names_the_refund_only_when_there_is_one() -> None:
    for refund, named in ((0.0, False), (REFUND, True)):
        dashboard = render_dashboard(build_config({**OPTIONS, "refund": refund}), "battmind")
        assert "Inkl. afgifter" in dashboard
        assert ("Inkl. afgifter, minus refusion" in dashboard) is named


def test_a_buy_price_less_the_refund_has_no_float_tail_and_without_a_refund_is_untouched() -> None:
    """The reasons of the plan print the price as it is: 1.23 - 0.9 must not show as 0.32999999999999996."""
    now = datetime.datetime.combine(DAY, datetime.time(0, 5))
    assert started_engine(now, 50.0, options={"refund": 0.9}).buy_value(1.23) == 0.33
    assert started_engine(now, 50.0).buy_value(1.234567) == 1.234567
