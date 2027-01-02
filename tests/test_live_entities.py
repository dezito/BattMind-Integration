"""The entities of the values for other consumers (binary_sensor.py BattMindPriceHours, sensor.py BattMindLiveSensor): they follow
the clock and enforce how long a value counts themselves, so a calculation that fails or comes late never leaves an old value."""
from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest
import yaml

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.battmind.binary_sensor import BattMindPriceHours
from custom_components.battmind.sensor import BattMindLiveSensor

from .conftest import PREFIX
from .dashboard_helpers import rendered

CHEAP = f"binary_sensor.{PREFIX}_cheap_now"
DEAR = f"binary_sensor.{PREFIX}_expensive_now"
PRICE_NOW = f"sensor.{PREFIX}_price_now"
SURPLUS = f"sensor.{PREFIX}_flexible_surplus"


def _local(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    """Naive local time, like the entity's clock."""
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def _iso(moment: datetime.datetime) -> str:
    return moment.replace(tzinfo=dt_util.get_default_time_zone()).isoformat(timespec="minutes")


def _utc(moment: datetime.datetime) -> datetime.datetime:
    return dt_util.as_utc(moment.replace(tzinfo=dt_util.get_default_time_zone()))


async def _publish(hass: HomeAssistant, coordinator, key: str, attributes: dict, value=None) -> None:
    coordinator.data[key] = value
    coordinator.attributes[key] = attributes
    async_dispatcher_send(hass, coordinator.signal, key)
    await hass.async_block_till_done()


def _quiet(coordinator, monkeypatch) -> None:
    """No calculation of its own during the test: only what the test publishes."""
    monkeypatch.setattr(coordinator, "async_request_charge", lambda *_args, **_kwargs: None)


async def test_the_settings_and_the_entities_exist_with_their_defaults(hass: HomeAssistant, loaded_entry) -> None:
    number = hass.states.get(f"number.{PREFIX}_price_hours_per_day")
    assert float(number.state) == 3 and (number.attributes["min"], number.attributes["max"]) == (0, 11)
    assert hass.states.get(f"switch.{PREFIX}_surplus_battery_first").state == "on"
    for entity_id in (CHEAP, DEAR, PRICE_NOW, SURPLUS):
        assert hass.states.get(entity_id) is not None, entity_id


async def test_after_the_start_the_cheap_hours_of_today_and_tomorrow_are_published(hass: HomeAssistant, loaded_entry) -> None:
    """The simulated price sensor has real prices for today and tomorrow: 3 hours of each."""
    attributes = hass.states.get(CHEAP).attributes
    assert attributes["reason"] is None and len(attributes["hours"]) == 6
    tomorrow = dt_util.now().date() + datetime.timedelta(days=1)
    assert attributes["known_until"] == _iso(_local(tomorrow + datetime.timedelta(days=1), 0))


async def test_the_price_hours_follow_the_clock_without_a_calculation(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    _quiet(coordinator, monkeypatch)
    day = dt_util.now().date() + datetime.timedelta(days=3)  # in the future: the timers wait for the test to fire them
    clock = [_local(day, 1, 30)]
    monkeypatch.setattr(BattMindPriceHours, "_now", staticmethod(lambda: clock[0]))
    await _publish(hass, coordinator, "cheap_now", {
        "hours": [_iso(_local(day, 1)), _iso(_local(day, 2))], "known_until": _iso(_local(day + datetime.timedelta(days=1), 0)), "reason": None,
    })
    state = hass.states.get(CHEAP)
    assert state.state == "on" and state.attributes["next_change"] == _iso(_local(day, 3))
    clock[0] = _local(day, 3)
    async_fire_time_changed(hass, _utc(_local(day, 3)))
    await hass.async_block_till_done()
    state = hass.states.get(CHEAP)
    assert state.state == "off" and state.attributes["next_change"] is None


async def test_the_price_hours_are_off_after_the_last_known_day(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """No new calculation came (it failed): at known_until the entity goes off by itself, also inside a chosen hour."""
    coordinator = loaded_entry.runtime_data
    _quiet(coordinator, monkeypatch)
    day = dt_util.now().date() + datetime.timedelta(days=3)
    clock = [_local(day, 23, 30)]
    monkeypatch.setattr(BattMindPriceHours, "_now", staticmethod(lambda: clock[0]))
    next_day = day + datetime.timedelta(days=1)
    await _publish(hass, coordinator, "cheap_now", {
        "hours": [_iso(_local(day, 23)), _iso(_local(next_day, 0))], "known_until": _iso(_local(next_day, 0)), "reason": None,
    })
    assert hass.states.get(CHEAP).state == "on"
    clock[0] = _local(next_day, 0, 0)
    async_fire_time_changed(hass, _utc(_local(next_day, 0)))
    await hass.async_block_till_done()
    state = hass.states.get(CHEAP)
    assert state.state == "off" and state.attributes["reason"] == "expired"


async def test_a_live_value_is_unavailable_after_its_valid_until(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    _quiet(coordinator, monkeypatch)
    until = dt_util.utcnow() + datetime.timedelta(days=3)
    clock = [until - datetime.timedelta(minutes=10)]
    monkeypatch.setattr(BattMindLiveSensor, "_utcnow", staticmethod(lambda: clock[0]))
    await _publish(hass, coordinator, "flexible_surplus", {"valid_until": until.isoformat(), "reason": None}, value=1.25)
    state = hass.states.get(SURPLUS)
    assert float(state.state) == 1.25 and state.attributes["unit_of_measurement"] == "kW"
    assert state.attributes["state_class"] == "measurement"
    clock[0] = until + datetime.timedelta(seconds=1)
    async_fire_time_changed(hass, until)
    await hass.async_block_till_done()
    assert hass.states.get(SURPLUS).state == "unavailable"


async def test_a_value_that_could_not_be_calculated_is_unknown_with_the_reason(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    _quiet(coordinator, monkeypatch)
    until = dt_util.utcnow() + datetime.timedelta(minutes=15)
    await _publish(hass, coordinator, "price_now", {"valid_until": until.isoformat(), "reason": "no_sell_price"}, value=None)
    state = hass.states.get(PRICE_NOW)
    assert state.state == "unknown" and state.attributes["reason"] == "no_sell_price"
    # its currency text follows the language: no long-term statistics, whose unit would change with it
    assert "state_class" not in state.attributes


@pytest.mark.parametrize("language", ["da", "de", "en", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
@pytest.mark.parametrize(("heading_key", "count"), [("section_other_consumers", 6), ("section_export_stop", 3), ("section_appliance", 4)])
def test_the_read_more_names_every_entity_of_its_section(language: str, heading_key: str, count: int) -> None:
    """The sections "Power for other consumers" and "Export stop": the Read more explains every entity shown beneath it, by its name."""
    root = Path(__file__).parents[1] / "custom_components" / "battmind"
    names = json.loads((root / "translations" / f"{language}.json").read_text(encoding="utf-8"))["entity"]
    heading = json.loads((root / "texts" / f"{language}.json").read_text(encoding="utf-8"))["dashboard"][heading_key]
    view = yaml.safe_load(rendered(language))["views"][1]
    section = next(node for node in view["sections"] if any(card.get("heading") == heading for card in node.get("cards", ())))
    help_text = next(card["content"] for card in section["cards"] if card.get("type") == "custom:battmind-markdown-card")
    shown = [row["entity"] for card in section["cards"] if card.get("type") == "entities" for row in card["entities"]]
    assert len(shown) == count
    # the export stop has its own section: its entities are not explained under the other consumers
    if heading_key == "section_other_consumers":
        assert not any("export_stop" in entity_id for entity_id in shown)
        assert "BattMind - export stop" not in help_text
    for entity_id in shown:
        platform, object_id = entity_id.split(".")
        name = names[platform][object_id.removeprefix("battmind_")]["name"]
        assert name in help_text, (language, entity_id, name)
