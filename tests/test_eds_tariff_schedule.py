"""The scheduled price read (the update_grid_prices job, minute 2 and the 13:00 read) with Energi Data Service reads that lack their
tariffs, on the running coordinator: the prices are completed from the last complete read, the memory is kept in the price database
and comes back after a restart, and the log says when the reads start and end lacking tariffs."""
from __future__ import annotations

import copy
import datetime
import logging

import pytest
from homeassistant.core import HomeAssistant

from tests.conftest import price_rows
from tests.test_price_trigger_loaded import _lose_tariffs, _set_grid_tariff, _set_prices, _today


def _with_tariffs(rows: list[dict]) -> list[dict]:
    """A complete read: the sensor's prices hold the tariffs of _set_grid_tariff (grid 0.3 + additional 0.1 + 0.05 + 0.9 = 1.35)."""
    return [{**row, "price": round(row["price"] + 1.35, 3)} for row in rows]


async def test_the_scheduled_read_completes_a_read_without_tariffs_from_the_memory_in_the_price_database(
    hass: HomeAssistant, loaded_entry, monkeypatch, caplog
) -> None:
    coordinator = loaded_entry.runtime_data
    tomorrow = _today() + datetime.timedelta(days=1)
    caplog.set_level(logging.INFO, logger="custom_components.battmind.prices.energidataservice")
    _set_prices(hass, _with_tariffs(price_rows(_today(), 1.0)), [])  # no tomorrow yet: nothing of tomorrow is kept from the complete read
    _set_grid_tariff(hass, 0.3)  # complete tariffs: the scheduled read remembers them
    await coordinator.async_run_job("update_grid_prices", include_prices=True)
    memory = coordinator.engine.kwh_avg_prices_db["tariffs"]  # one entry: the newest complete read, with its date
    assert memory["date"] == _today().isoformat()
    assert memory["hourly"][18] == pytest.approx(0.3)
    assert memory["additional"]["elafgift"] == pytest.approx(0.9)

    _lose_tariffs(hass)  # the next 13:00 read has no tariffs, for today and tomorrow
    _set_prices(hass, price_rows(_today(), 1.0), price_rows(tomorrow, 0.5))
    await coordinator.async_run_job("update_grid_prices", include_prices=True)
    await coordinator.async_run_job("update_grid_prices", include_prices=True)  # a second lost read: no second log line

    tomorrow_18 = datetime.datetime.combine(tomorrow, datetime.time(18))
    spot = price_rows(tomorrow, 0.5)[18]["price"]
    buy = coordinator.price_provider.get_buy_prices()
    # the spot price plus the grid tariff and the additional tariffs of the memory (0.3 + 0.1 + 0.05 + 0.9)
    assert buy[tomorrow_18] == pytest.approx(spot + 1.35, abs=0.011)
    assert tomorrow_18 not in coordinator.price_provider.get_buy_real_prices()
    messages = [r.getMessage() for r in caplog.records if r.name == "custom_components.battmind.prices.energidataservice"]
    assert len([m for m in messages if "without their complete tariffs" in m]) == 1


async def test_the_memory_of_the_price_database_is_loaded_again_after_a_restart(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    _set_grid_tariff(hass, 0.3)
    await coordinator.async_run_job("update_grid_prices", include_prices=True)
    engine = coordinator.engine
    stored = copy.deepcopy(engine.kwh_avg_prices_db)
    assert stored["tariffs"]["date"] == _today().isoformat()

    engine.price_provider.load_tariff_memory(None)  # what a restart starts with
    assert engine.price_provider.tariff_memory_for_store() is None
    engine.load_kwh_prices(stored)  # the startup load of the price database
    assert engine.price_provider.tariff_memory_for_store() == stored["tariffs"]


async def test_a_damaged_memory_in_the_price_database_is_ignored_at_startup(hass: HomeAssistant, loaded_entry) -> None:
    engine = loaded_entry.runtime_data.engine
    stored = copy.deepcopy(engine.kwh_avg_prices_db)
    stored["tariffs"] = {"read": "not a date", "hourly": "x", "additional": None}
    engine.load_kwh_prices(stored)
    assert engine.price_provider.tariff_memory_for_store() is None


async def test_the_first_read_after_a_start_uses_the_price_database_loaded_before_it(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """The start order: the price database is loaded before the first price read (engine.startup), so a read without tariffs at the
    start is completed from the stored tariffs of the last good read."""
    coordinator = loaded_entry.runtime_data
    tomorrow = _today() + datetime.timedelta(days=1)
    _set_prices(hass, _with_tariffs(price_rows(_today(), 1.0)), [])
    _set_grid_tariff(hass, 0.3)
    await coordinator.async_run_job("update_grid_prices", include_prices=True)
    stored = copy.deepcopy(coordinator.engine.kwh_avg_prices_db)

    engine = coordinator.engine
    engine.price_provider.load_tariff_memory(None)  # a new process
    engine.load_kwh_prices(stored)  # first, the database
    _lose_tariffs(hass)
    _set_prices(hass, price_rows(_today(), 1.0), price_rows(tomorrow, 0.5))
    await coordinator.async_run_job("update_grid_prices", include_prices=True)  # then the first read
    assert datetime.datetime.combine(tomorrow, datetime.time(18)) in coordinator.price_provider.get_buy_prices()


async def test_the_kept_prices_of_a_good_read_are_saved_in_the_price_database(hass: HomeAssistant, loaded_entry) -> None:
    """The kept prices (per sensor) go into the price database, so a restart keeps the prices of today and tomorrow that were made."""
    coordinator = loaded_entry.runtime_data
    _set_prices(hass, _with_tariffs(price_rows(_today(), 1.0)), [])
    _set_grid_tariff(hass, 0.3)
    await coordinator.async_run_job("update_grid_prices", include_prices=True)
    kept = coordinator.engine.kwh_avg_prices_db["kept_prices"]
    assert kept["buy"]["made"] and kept["buy"]["raw"]
    assert kept["buy"]["entity"] and "sell" in kept
