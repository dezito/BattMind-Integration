"""The sell price against the buy price over today's real hours (prices/spread.py, the repair sell_price_near_buy)."""
from __future__ import annotations

import datetime

from custom_components.battmind.prices.combined import CombinedPriceProvider
from custom_components.battmind.prices.spread import MIN_HOURS, is_near_buy, near_buy_hours

DAY = datetime.date(2026, 10, 23)
NOW = datetime.datetime(2026, 10, 23, 23, 30)  # every hour of the day has started
FLOOR = 0.1
REAL, FORECAST, CORRECTED = ":real", ":forecast", ":corrected"


def _hours(price, count: int = 24, source: str = REAL, day: datetime.date = DAY, step: int = 60) -> dict:
    """{timestamp: price} for count hours from midnight, with the source tag of every hour (the provider's own tags)."""
    start = datetime.datetime.combine(day, datetime.time())
    prices = {start + datetime.timedelta(minutes=step * i): price(i) if callable(price) else price for i in range(count)}
    return prices


def _sources(prices: dict, source: str = REAL) -> dict:
    return {timestamp: f"provider{source}" for timestamp in prices}


def _judge(buy: dict, sell: dict, buy_source: str = REAL, sell_source: str = REAL, now: datetime.datetime = NOW):
    return near_buy_hours(buy, sell, _sources(buy, buy_source), _sources(sell, sell_source), now, FLOOR)


def test_a_sell_price_equal_to_the_buy_price_is_judged_near_in_every_hour() -> None:
    buy = _hours(1.5)
    assert _judge(buy, dict(buy)) == (24, 24)


def test_a_sell_price_well_below_the_buy_price_is_judged_not_near() -> None:
    buy = _hours(2.0)
    sell = _hours(0.8)
    judged, near = _judge(buy, sell)
    assert (judged, near) == (24, 0)
    assert is_near_buy(judged, near) is False


def test_the_limit_is_95_percent_of_the_buy_price() -> None:
    buy = _hours(2.0)
    assert _judge(buy, _hours(1.9)) == (24, 24)  # 95 % exactly
    assert _judge(buy, _hours(1.89)) == (24, 0)  # 94.5 %


def test_fewer_judged_hours_than_the_minimum_give_no_verdict_at_all() -> None:
    buy = _hours(1.5, count=MIN_HOURS - 1)
    assert _judge(buy, dict(buy), now=datetime.datetime(2026, 10, 23, 18, 30)) is None  # 19 hours have started


def test_only_the_hours_that_have_started_are_judged() -> None:
    buy = _hours(1.5)
    assert _judge(buy, dict(buy), now=datetime.datetime(2026, 10, 23, 19, 30)) == (20, 20)
    assert _judge(buy, dict(buy), now=datetime.datetime(2026, 10, 23, 11, 30)) is None  # 12 hours: not a day yet


def test_forecast_corrected_and_yesterdays_prices_are_not_judged() -> None:
    buy = _hours(1.5)
    assert _judge(buy, dict(buy), buy_source=FORECAST) is None
    assert _judge(buy, dict(buy), sell_source=CORRECTED) is None
    yesterday = _hours(1.5, day=DAY - datetime.timedelta(days=1))
    assert _judge(yesterday, dict(yesterday)) is None


def test_negative_and_near_zero_prices_say_nothing_about_the_spread() -> None:
    buy = _hours(lambda i: 1.5 if i < 22 else -0.5)  # the last two hours are negative
    sell = dict(buy)
    assert _judge(buy, sell) == (22, 22)  # the negative hours are not judged, the 22 real ones are


def test_an_hour_with_a_missing_or_broken_price_is_left_out() -> None:
    buy = _hours(lambda i: float("nan") if i == 5 else 1.5)
    sell = _hours(1.5)
    judged, near = _judge(buy, sell)
    assert (judged, near) == (23, 23)  # the hour 5 has no price in the buy list


def test_a_gap_in_the_quarter_hours_leaves_the_hour_out() -> None:
    quarters = _hours(1.5, count=96, step=15)
    del quarters[datetime.datetime(2026, 10, 23, 3, 30)]  # 03:00 has three of its four quarters
    # the current hour (23:00 to 23:30 are real at 23:30) is not complete either: 22 of the 24 hours are judged
    judged, near = _judge(quarters, dict(quarters))
    assert judged == 22 and near == 22


def test_is_near_buy_needs_enough_hours_and_most_of_them_near() -> None:
    assert is_near_buy(24, 23) is True  # 96 %
    assert is_near_buy(24, 10) is False  # 42 %: clearly not near
    assert is_near_buy(MIN_HOURS - 1, MIN_HOURS - 1) is None  # too few hours: no verdict


def test_between_the_two_shares_there_is_no_verdict_so_the_repair_does_not_flap() -> None:
    assert is_near_buy(24, 20) is None  # 83 %: between 50 % and 90 %, the repair stays as it is
    assert is_near_buy(24, 15) is None  # 62 %
    assert is_near_buy(24, 12) is False  # 50 %: clearly not near, the repair may go


class _Provider:
    """The attributes of a price provider that sell_price_judged reads."""

    def __init__(self, sells_nothing: bool = False) -> None:
        self.sells_nothing = sells_nothing
        self.source_name = "stub"
        self.buy_key = "stub_buy"


def _combined(providers: list, entity_ids: dict, buy: dict, sell: dict) -> CombinedPriceProvider:
    provider = CombinedPriceProvider({"prices": {"entity_ids": entity_ids}, "solar": {"production_price": -1.0}}, providers)
    provider.buy_real_prices = buy
    provider.sell_real_prices = sell
    provider.buy_price_sources = _sources(buy)
    provider.sell_price_sources = _sources(sell)
    return provider


def test_sell_price_judged_judges_the_real_prices_when_a_sell_sensor_is_chosen() -> None:
    buy = _hours(1.5)
    provider = _combined([_Provider()], {"stub_sell_entity_id": "sensor.sell"}, buy, dict(buy))
    assert provider.sell_price_judged(NOW, FLOOR) == (24, 24)
    assert provider.sell_price_judged(datetime.datetime(2026, 10, 23, 10, 0), FLOOR) is None  # too few hours: no verdict


def test_sell_price_judged_is_nothing_for_a_fixed_sell_price_or_without_a_sell_sensor() -> None:
    buy = _hours(1.5)
    fixed = _combined([_Provider(sells_nothing=True)], {"stub_sell_entity_id": "sensor.sell"}, buy, dict(buy))
    assert fixed.sell_price_judged(NOW, FLOOR) == (0, 0)  # the sell price is a fixed number, nothing to judge
    no_sensor = _combined([_Provider()], {}, buy, dict(buy))
    assert no_sensor.sell_price_judged(NOW, FLOOR) == (0, 0)  # the sell price is derived by BattMind


async def test_the_coordinator_judges_the_sell_price_only_with_a_sell_sensor(loaded_entry) -> None:
    """_sell_near_buy: no price provider is None; a fixed solar sell price is (0, 0) and never judged; a sell sensor is judged
    by the provider with the floor of the scaled config."""
    from unittest.mock import patch

    coordinator = loaded_entry.runtime_data
    calls = []

    class Provider:
        def sell_price_judged(self, now, floor):
            calls.append((now, floor))
            return 24, 23

    from unittest.mock import PropertyMock

    with patch.object(type(coordinator), "price_provider", new_callable=PropertyMock, return_value=None):
        assert coordinator._sell_near_buy() is None
    with patch.object(type(coordinator), "price_provider", new_callable=PropertyMock, return_value=Provider()), \
            patch.dict(coordinator.config["solar"], {"production_price": 0.5}):
        assert coordinator._sell_near_buy() == (0, 0)
        assert calls == []  # a fixed price is a settlement, not a sell sensor: nothing judged
    with patch.object(type(coordinator), "price_provider", new_callable=PropertyMock, return_value=Provider()), \
            patch.dict(coordinator.config["solar"], {"production_price": -1.0}):
        assert coordinator._sell_near_buy() == (24, 23)
    assert len(calls) == 1 and calls[0][0].tzinfo is None  # the local time without a zone, the floor in kr


def test_nothing_to_judge_by_the_configuration_is_a_clear_answer() -> None:
    """A removed sell sensor gives (0, 0): the repair goes, while too few judged hours (no verdict) keeps it as it is."""
    from custom_components.battmind.prices.spread import is_near_buy

    assert is_near_buy(0, 0) is False
    assert is_near_buy(MIN_HOURS - 1, MIN_HOURS - 1) is None
