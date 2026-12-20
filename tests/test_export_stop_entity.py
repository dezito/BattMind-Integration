"""The export stop's entities (binary_sensor.py BattMindExportStop and its settings): off at the end of the period it was decided for,
unavailable once its valid_until has passed, so a calculation that fails or comes late never leaves an old "on" standing."""
from __future__ import annotations

import datetime

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.battmind.binary_sensor import BattMindExportStop

from .conftest import PREFIX

STOP = f"binary_sensor.{PREFIX}_export_stop"
KEY = "export_stop"


async def _publish(hass: HomeAssistant, coordinator, value, attributes: dict) -> None:
    coordinator.data[KEY] = value
    coordinator.attributes[KEY] = attributes
    async_dispatcher_send(hass, coordinator.signal, KEY)
    await hass.async_block_till_done()


def _quiet(coordinator, monkeypatch) -> None:
    """No calculation of its own during the test: only what the test publishes."""
    monkeypatch.setattr(coordinator, "async_request_charge", lambda *_args, **_kwargs: None)


def _attributes(period_end: datetime.datetime, valid_until: datetime.datetime, reason: str = "stopping") -> dict:
    return {"reason": reason, "sell_price": -0.5, "threshold": 0.0, "stops_today": 1, "max_stops": 6,
            "period_end": period_end.isoformat(), "valid_until": valid_until.isoformat()}


async def test_the_settings_and_the_sensor_exist_with_their_defaults(hass: HomeAssistant, loaded_entry) -> None:
    """A new entry (and so an old one, an old backup or an import without these settings) starts with the export stop on."""
    assert hass.states.get(f"switch.{PREFIX}_export_stop_enabled").state == "on"
    threshold = hass.states.get(f"number.{PREFIX}_export_stop_threshold")
    assert float(threshold.state) == 0.0 and (threshold.attributes["min"], threshold.attributes["max"]) == (-10.0, 10.0)
    per_day = hass.states.get(f"number.{PREFIX}_export_stop_max_per_day")
    assert float(per_day.state) == 6 and (per_day.attributes["min"], per_day.attributes["max"], per_day.attributes["step"]) == (1, 24, 1)
    state = hass.states.get(STOP)
    assert state.state == "off" and state.attributes["reason"] == "price_ok"  # on by default, and no sell price is below the threshold


async def test_on_until_the_end_of_its_period_then_off_without_a_calculation(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    _quiet(coordinator, monkeypatch)
    end = dt_util.utcnow() + datetime.timedelta(days=3)  # in the future: the timers wait for the test to fire them
    clock = [end - datetime.timedelta(minutes=10)]
    monkeypatch.setattr(BattMindExportStop, "_utcnow", staticmethod(lambda: clock[0]))
    await _publish(hass, coordinator, True, _attributes(end, end + datetime.timedelta(minutes=5)))
    state = hass.states.get(STOP)
    assert state.state == "on" and state.attributes["reason"] == "stopping" and state.attributes["stops_today"] == 1
    clock[0] = end
    async_fire_time_changed(hass, end)
    await hass.async_block_till_done()
    state = hass.states.get(STOP)
    assert state.state == "off" and state.attributes["reason"] == "expired"
    # and unavailable once valid_until has passed too
    clock[0] = end + datetime.timedelta(minutes=5)
    async_fire_time_changed(hass, clock[0])
    await hass.async_block_till_done()
    assert hass.states.get(STOP).state == "unavailable"


async def test_a_calculation_that_does_not_come_leaves_no_on_standing(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """valid_until before the period's end (a long period, a job that failed): unavailable at valid_until."""
    coordinator = loaded_entry.runtime_data
    _quiet(coordinator, monkeypatch)
    until = dt_util.utcnow() + datetime.timedelta(days=3)
    clock = [until - datetime.timedelta(minutes=10)]
    monkeypatch.setattr(BattMindExportStop, "_utcnow", staticmethod(lambda: clock[0]))
    await _publish(hass, coordinator, True, _attributes(until + datetime.timedelta(minutes=30), until))
    assert hass.states.get(STOP).state == "on"
    clock[0] = until
    async_fire_time_changed(hass, until)
    await hass.async_block_till_done()
    assert hass.states.get(STOP).state == "unavailable"


async def test_a_value_without_its_times_is_never_on(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    _quiet(coordinator, monkeypatch)
    until = dt_util.utcnow() + datetime.timedelta(minutes=15)
    attributes = _attributes(until, until)
    # a time without an offset is not read as local time
    await _publish(hass, coordinator, True, {**attributes, "period_end": until.replace(tzinfo=None).isoformat()})
    assert hass.states.get(STOP).state == "off"
    await _publish(hass, coordinator, True, {**attributes, "valid_until": None})
    assert hass.states.get(STOP).state == "unavailable"


async def test_off_with_the_reason_of_the_engine(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    _quiet(coordinator, monkeypatch)
    until = dt_util.utcnow() + datetime.timedelta(minutes=15)
    await _publish(hass, coordinator, False, _attributes(until, until, reason="daily_limit"))
    state = hass.states.get(STOP)
    assert state.state == "off" and state.attributes["reason"] == "daily_limit"
    # valid_until and period_end change with every run: not for the recorder
    assert {"valid_until", "period_end"} <= BattMindExportStop._unrecorded_attributes
