"""Energi Data Service reads without their tariffs, as a separate sell sensor, a raw sell sensor and the export stop see them.

Literal numbers as in test_eds_tariff_fallback: buy at hour 3 with spot 1.0 is 2.05, its complete sell price 0.97, and a raw sell price
(no tariffs in it) at spot 2.0 is 2.5."""
from __future__ import annotations

import datetime

import pytest

from tests.test_export_stop import NEGATIVE, _publish, _stop
from tests.test_export_stop import at as stop_at
from tests.engine_helpers import started_engine
from tests.test_prices import NOW, TODAY, TOMORROW

from .test_eds_tariff_fallback import EMPTY, attribute, at, complete, provider, rows, sensor, update


def test_a_separate_sell_sensor_lacking_its_hourly_tariffs_keeps_the_sell_price_of_its_kept_hour() -> None:
    combined = provider()
    complete(combined)
    update(
        combined,
        sensor(rows(TODAY, 1.0), attribute()),
        sensor(rows(TODAY, 1.0, hourly=False), attribute(hourly=False)),
        NOW + datetime.timedelta(hours=1),
    )
    assert combined.get_buy_prices()[at(TODAY, 3)] == pytest.approx(2.05, abs=0.011)  # the buy sensor is complete: its own price
    assert combined.get_sell_prices()[at(TODAY, 3)] == pytest.approx(0.97, abs=0.011)  # the sell price kept from the complete read
    assert combined.price_source(at(TODAY, 3), sell_prices=True) == "energidataservice:real"


def test_a_raw_sell_sensor_with_a_lost_buy_sensor_takes_the_costs_of_the_memory() -> None:
    """Buy lost, sell a raw price without tariffs: the sell price pays the net and system tariff of the memory (0.1 + 0.15)."""
    combined = provider()
    complete(combined)
    raw = rows(TODAY, 2.0, hourly=False, additional=False)
    update(combined, sensor(raw, EMPTY), sensor(raw), NOW + datetime.timedelta(hours=1))
    assert combined.get_sell_prices()[at(TODAY, 3)] == pytest.approx(2.5 - 0.03 - 0.1 - 0.15, abs=0.011)


def test_a_raw_sell_sensor_with_a_lost_buy_sensor_and_no_memory_has_no_sell_price() -> None:
    combined = provider()
    raw = rows(TODAY, 2.0, hourly=False, additional=False)
    update(combined, sensor(raw, EMPTY), sensor(raw))
    assert combined.get_sell_prices() == {}


def test_a_completed_sell_price_of_the_current_hour_stops_the_export(monkeypatch) -> None:
    """The export stop accepts a sell price from the :corrected source (a completed price), as it does :real."""
    engine = started_engine(stop_at(12, 10), 50.0)
    monkeypatch.setattr(engine.price_provider, "price_source", lambda timestamp, sell_prices=False: "energidataservice:corrected")
    on, attributes = _stop(_publish(engine, stop_at(12, 10)))
    assert on is True and attributes["reason"] == "stopping"
    assert attributes["sell_price"] == pytest.approx(NEGATIVE - 0.03)


def test_a_forecast_sell_price_of_the_current_hour_does_not_stop_the_export(monkeypatch) -> None:
    engine = started_engine(stop_at(12, 10), 50.0)
    monkeypatch.setattr(engine.price_provider, "price_source", lambda timestamp, sell_prices=False: "energidataservice:forecast")
    on, attributes = _stop(_publish(engine, stop_at(12, 10)))
    assert not (on is True and attributes.get("reason") == "stopping")


def test_the_sell_sensor_of_a_complete_read_is_labelled_real_and_a_completed_tomorrow_corrected() -> None:
    combined = provider()
    complete(combined)
    update(combined, sensor(rows(TODAY, 1.0, hourly=False), attribute(hourly=False), raw_tomorrow=rows(TOMORROW, 2.0, hourly=False)))
    assert combined.price_source(at(TODAY, 3)) == "energidataservice:real"
    assert combined.price_source(at(TOMORROW, 3)) == "energidataservice:corrected"
