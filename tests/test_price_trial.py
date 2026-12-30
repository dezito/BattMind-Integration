"""Pieces of the price change check that run without the coordinator: a trial's interval warnings are not recorded (and so not lost
for the live provider), and a tariff that went missing from Energi Data Service does not block the trigger (the read completes its
prices, see test_eds_tariff_fallback.py). The copy of the provider and the real coordinator are in test_price_trigger_loaded.py."""
from __future__ import annotations

import datetime
import logging
from types import SimpleNamespace

from custom_components.battmind.const import build_config, default_options
from custom_components.battmind.prices import create_price_provider
from custom_components.battmind.prices import intervals
from custom_components.battmind.prices.intervals import common_interval_minutes, quiet_warnings
from tests.conftest import price_rows
from tests.test_prices import NOW

EDS_BUY = "sensor.eds"
EDS_SELL = "sensor.eds_sell"


def _state(state: str = "1.0", attributes: dict | None = None):
    return SimpleNamespace(state=state, attributes=attributes or {})


def _tariffs(hours: range = range(24)) -> dict:
    """A tariffs attribute of Energi Data Service: the three additional tariffs and the grid tariff of each hour."""
    return {
        "additional_tariffs": {"transmissions_nettarif": 0.1, "systemtarif": 0.05, "elafgift": 0.9},
        "tariffs": {str(hour): 0.3 for hour in hours},
    }


def _eds_with_sell(sell_attributes: dict):
    """The Energi Data Service provider with a buy and a sell sensor, updated from the sell sensor's attributes."""
    config = build_config({**default_options(), EDS_BUY_KEY: EDS_BUY, EDS_SELL_KEY: EDS_SELL})
    provider = create_price_provider(config)
    states = {
        EDS_BUY: _state(attributes={"raw_today": price_rows(NOW.date(), 1.0), "raw_tomorrow": [], "unit_of_measurement": "DKK/kWh"}),
        EDS_SELL: _state(attributes=sell_attributes),
    }
    snapshot = provider.snapshot(lambda entity_id: states.get(entity_id))
    provider.update_prices(snapshot, NOW)
    return provider, states


EDS_BUY_KEY = "energidataservice_buy_entity_id"
EDS_SELL_KEY = "energidataservice_sell_entity_id"


def test_an_interval_warning_of_a_trial_is_neither_logged_nor_recorded_for_the_live_provider(caplog) -> None:
    caplog.set_level(logging.WARNING)
    before = set(intervals._WARNED_INTERVALS)
    with quiet_warnings():
        common_interval_minutes([datetime.timedelta(minutes=7)])
    assert intervals._WARNED_INTERVALS == before
    assert [r for r in caplog.records if "does not divide an hour" in r.getMessage()] == []
    # outside a trial the same length is warned about once, and recorded (so the warning is not repeated)
    common_interval_minutes([datetime.timedelta(minutes=7)])
    common_interval_minutes([datetime.timedelta(minutes=7)])
    assert len([r for r in caplog.records if "does not divide an hour" in r.getMessage()]) == 1
    intervals._WARNED_INTERVALS.discard(7.0)


def test_energi_data_service_tariffs_that_go_missing_do_not_block_the_trigger_the_read_completes_or_drops_its_prices() -> None:
    """A tariff that went missing is no reason to refuse a check: the read completes the prices from the last complete read, or
    leaves them out (the judge then stores nothing that loses an hour). Their tests are in test_eds_tariff_fallback.py."""
    provider, states = _eds_with_sell({"tariffs": _tariffs()})
    assert provider.usable(states.get)
    states[EDS_SELL] = _state(attributes={})  # the attribute has disappeared: not in use, as before
    assert provider.usable(states.get)
    states[EDS_SELL] = _state(attributes={"tariffs": {"additional_tariffs": {}, "tariffs": {}}})  # incomplete: lost
    assert provider.usable(states.get)
    states[EDS_SELL] = _state(attributes={"tariffs": _tariffs()})  # it is back
    assert provider.usable(states.get)


def test_energi_data_service_malformed_tariffs_do_not_block_the_trigger() -> None:
    provider, states = _eds_with_sell({"tariffs": _tariffs()})
    broken = _tariffs()
    del broken["tariffs"]["13"]  # one hour of the grid tariff is missing
    states[EDS_SELL] = _state(attributes={"tariffs": broken})
    assert provider.usable(states.get)


def test_a_raw_sell_sensor_takes_its_costs_from_the_buy_sensor_and_its_loss_does_not_block_the_trigger() -> None:
    """A sell sensor without tariffs gets its net and system tariff from the buy sensor (get_sell_costs): when the buy sensor
    loses them, the sell prices are made from the costs it last knew, or left out."""
    config = build_config({**default_options(), EDS_BUY_KEY: EDS_BUY, EDS_SELL_KEY: EDS_SELL})
    provider = create_price_provider(config)
    states = {
        EDS_BUY: _state(attributes={"raw_today": price_rows(NOW.date(), 1.0), "raw_tomorrow": [], "unit_of_measurement": "DKK/kWh",
                                    "tariffs": _tariffs()}),
        EDS_SELL: _state(attributes={"raw_today": price_rows(NOW.date(), 1.0), "unit_of_measurement": "DKK/kWh"}),
    }
    provider.update_prices(provider.snapshot(states.get), NOW)
    assert provider.usable(states.get)
    states[EDS_BUY] = _state(attributes={"raw_today": price_rows(NOW.date(), 1.0), "raw_tomorrow": [], "unit_of_measurement": "DKK/kWh",
                                         "tariffs": {"additional_tariffs": {}, "tariffs": {}}})
    assert provider.usable(states.get)


def test_a_sell_sensor_without_a_state_at_the_last_read_has_no_vanished_tariffs_to_compare() -> None:
    """The stored read had no state for the sell sensor: nothing is compared, and nothing raises."""
    provider, states = _eds_with_sell({"tariffs": _tariffs()})
    for sub in provider.providers:  # the stored read of the provider had no state for the sell sensor
        sub.attributes.pop(EDS_SELL, None)
    states[EDS_SELL] = _state(attributes={"tariffs": _tariffs()})
    assert provider.usable(states.get)


def test_an_unavailable_sensor_with_restored_attributes_still_makes_the_trigger_wait() -> None:
    """Home Assistant writes unavailable with restored: True when an integration unloads and at startup: the sensor is unavailable,
    so usable() says no (the restored attributes do not count)."""
    provider, states = _eds_with_sell({"tariffs": _tariffs()})
    states[EDS_SELL] = _state("unavailable", {"restored": True})
    assert not provider.usable(states.get)
    states[EDS_SELL] = _state(attributes={"tariffs": _tariffs()})  # the recovery: the tariffs are there again
    assert provider.usable(states.get)


def test_a_dead_backup_sensor_does_not_block_while_the_others_work() -> None:
    """A price sensor that gave no prices at the last stored read (permanently dead, or on unknown) does not stop the trigger; one that
    gave prices and is now unavailable does."""
    config = build_config({**default_options(), EDS_BUY_KEY: EDS_BUY, "stromligning_buy_current_price": BACKUP})
    provider = create_price_provider(config)
    states = {EDS_BUY: _state(attributes={"raw_today": price_rows(NOW.date(), 1.0), "raw_tomorrow": [], "unit_of_measurement": "DKK/kWh"}),
              BACKUP: _state("unavailable")}
    provider.update_prices(provider.snapshot(lambda entity_id: states.get(entity_id)), NOW)
    assert provider.usable(states.get)  # the backup gave nothing at the last read: it does not block

    states[BACKUP] = _state("1.0", {"unit_of_measurement": "DKK/kWh"})  # the backup comes back and is read
    provider.update_prices(provider.snapshot(lambda entity_id: states.get(entity_id)), NOW)
    assert provider.usable(states.get)
    states[BACKUP] = _state("unavailable")  # now it gave prices at the last read and is unavailable: it blocks
    assert not provider.usable(states.get)


BACKUP = "sensor.backup_stromligning"
