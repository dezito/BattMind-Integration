"""The bundled solar surplus blueprint switches a consumer on BattMind's surplus, with hysteresis, minimum times counted
from last_triggered (also over a restart), a time window and the cheap hours."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import shutil
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import HomeAssistant, State
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from pytest_homeassistant.common import async_mock_service, mock_restore_cache

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.blueprint_install import SOURCE

from .test_blueprint_automation import _settle, _stop, _wait

SURPLUS = "sensor.battmind_flexible_surplus"
CHEAP = "binary_sensor.battmind_cheap_now"
HEATER = "input_boolean.heater"
ALLOWED = "input_boolean.allowed"
AUTOMATION = "automation.surplus"


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / DOMAIN
    target.mkdir(parents=True)
    shutil.copy(SOURCE / "solar_surplus_switch.yaml", target / "solar_surplus_switch.yaml")


@pytest.fixture(autouse=True)
async def stop_automations(hass: HomeAssistant):
    """The 5 minute check is a timer: turn the automation off after the test, so none lingers."""
    yield
    if hass.states.get(AUTOMATION) is not None:
        await _stop(hass)


def _at(hour: int, minute: int = 0, second: int = 30) -> datetime:
    return datetime(2026, 10, 23, hour, minute, second, tzinfo=dt_util.get_default_time_zone())


async def _setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory, moment: datetime | None = None, surplus: str = "0.0",
                 heater_on: bool = False, restored: datetime | None = None, **inputs: Any) -> None:
    freezer.move_to(moment or _at(12, 1))
    if restored is not None:
        mock_restore_cache(hass, [State(AUTOMATION, "on", {"last_triggered": restored.isoformat()})])
    assert await async_setup_component(hass, "homeassistant", {})  # homeassistant.turn_on/turn_off, always loaded in HA
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"heater": {"initial": heater_on}, "allowed": {"initial": True}}})
    hass.states.async_set(SURPLUS, surplus, {"unit_of_measurement": "kW"})
    inputs.setdefault("consumer", HEATER)
    assert await async_setup_component(hass, "automation", {"automation": {
        "id": "surplus", "alias": "surplus",
        "use_blueprint": {"path": f"{DOMAIN}/solar_surplus_switch.yaml", "input": inputs},
    }})
    await hass.async_block_till_done()


async def _surplus(hass: HomeAssistant, value: str, unit: str = "kW") -> None:
    hass.states.async_set(SURPLUS, value, {"unit_of_measurement": unit})
    await _settle()
    await hass.async_block_till_done()


def _ids(calls: list) -> list[str]:
    return [entity for call in calls for entity in ([call.data["entity_id"]] if isinstance(call.data["entity_id"], str) else call.data["entity_id"])]


def _on(hass: HomeAssistant) -> bool:
    return hass.states.get(HEATER).state == "on"


async def test_on_at_the_on_threshold_and_off_at_the_off_threshold(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, on_above=1.0, off_below=0.0, min_on=0, min_off=0)
    await _surplus(hass, "0.9")
    assert not _on(hass)
    await _surplus(hass, "1.0")
    assert _on(hass)
    # on, the heater's own power is out of the surplus: what is left only has to stay above the off threshold
    await _surplus(hass, "0.1")
    assert _on(hass)
    await _surplus(hass, "0.0")
    assert not _on(hass)


async def test_a_surplus_in_watt_is_converted(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, on_above=1.0, min_on=0, min_off=0)
    await _surplus(hass, "900", "W")
    assert not _on(hass)
    await _surplus(hass, "1500", "W")
    assert _on(hass)


async def test_the_minimum_times_hold_and_a_check_after_them_switches(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, on_above=1.0, min_on=10, min_off=5)
    await _surplus(hass, "2.0")
    assert _on(hass)
    await _wait(hass, freezer, 120, step=30)
    await _surplus(hass, "-1.0")
    assert _on(hass)  # 2 minutes on: not yet 10
    await _wait(hass, freezer, 420, step=30)
    assert _on(hass)  # the check at 12:10 is 8.5 minutes after it was turned on
    await _wait(hass, freezer, 300, step=30)
    assert not _on(hass)  # the check at 12:15 turns it off
    await _surplus(hass, "2.0")
    assert not _on(hass)  # just off: not yet 5 minutes


async def test_the_minimum_time_on_holds_over_a_restart(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """last_triggered is restored with the automation: a restart is no way round the minimum time."""
    await _setup(hass, freezer, heater_on=True, restored=_at(11, 58), surplus="-1.0", min_on=10)
    await _surplus(hass, "-1.5")
    assert _on(hass)
    await _wait(hass, freezer, 600, step=30)
    assert not _on(hass)


async def test_a_check_without_a_change_leaves_last_triggered_alone(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, on_above=1.0, min_on=0, min_off=0)
    await _surplus(hass, "2.0")
    switched = hass.states.get(AUTOMATION).attributes["last_triggered"]
    await _wait(hass, freezer, 900, step=30)
    await _surplus(hass, "2.5")
    assert _on(hass)
    assert hass.states.get(AUTOMATION).attributes["last_triggered"] == switched


async def test_a_window_over_midnight_turns_on_inside_and_off_at_its_end(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """At the end of the window the heater is turned off, also before its minimum time."""
    await _setup(hass, freezer, moment=_at(21, 58, 0), on_above=1.0, min_on=240, min_off=0, window_start="22:00:00", window_end="01:00:00")
    await _surplus(hass, "2.0")
    assert not _on(hass)
    # nothing to switch outside the window: no run, so the minimum times still count from the last real switch
    assert hass.states.get(AUTOMATION).attributes["last_triggered"] is None
    await _wait(hass, freezer, 150, step=30)
    assert _on(hass)  # 22:00
    freezer.move_to(_at(0, 59, 0) + timedelta(days=1))
    await _surplus(hass, "2.5")
    assert _on(hass)
    await _wait(hass, freezer, 90, step=30)
    assert not _on(hass)  # 01:00, 3 of its 4 hours on


async def test_cheap_hours_turn_it_on_without_a_surplus(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    hass.states.async_set(CHEAP, "off")
    await _setup(hass, freezer, cheap_hours=CHEAP, min_on=0, min_off=0)
    hass.states.async_set(CHEAP, "on")
    await _settle()
    await hass.async_block_till_done()
    assert _on(hass)
    hass.states.async_set(CHEAP, "off")
    await _settle()
    await hass.async_block_till_done()
    assert not _on(hass)


@pytest.mark.parametrize("value", ["unavailable", "unknown"])
async def test_without_a_surplus_number_it_is_never_turned_on(hass: HomeAssistant, freezer: FrozenDateTimeFactory, value: str) -> None:
    await _setup(hass, freezer, min_on=0, min_off=0)
    await _surplus(hass, value)
    await _wait(hass, freezer, 600, step=60)
    assert not _on(hass)


async def test_without_a_surplus_number_it_is_turned_off_after_its_minimum_time(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """It must not keep running on bought power for lack of a reading."""
    await _setup(hass, freezer, on_above=1.0, min_on=10, min_off=0)
    await _surplus(hass, "2.0")
    assert _on(hass)
    await _surplus(hass, "unavailable")
    assert _on(hass)
    await _wait(hass, freezer, 900, step=60)
    assert not _on(hass)


async def test_without_solar_the_cheap_hours_turn_it_on_and_off(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """No solar panels: the surplus is always unknown. After the cheap hours the heater is turned off again."""
    hass.states.async_set(CHEAP, "off")
    await _setup(hass, freezer, surplus="unknown", cheap_hours=CHEAP, min_on=0, min_off=0)
    hass.states.async_set(CHEAP, "on")
    await _settle()
    await hass.async_block_till_done()
    assert _on(hass)
    hass.states.async_set(CHEAP, "off")
    await _settle()
    await hass.async_block_till_done()
    assert not _on(hass)


async def test_without_allowed_the_consumer_is_left_alone(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, allowed=ALLOWED, min_on=0, min_off=0)
    await hass.services.async_call("input_boolean", "turn_off", {"entity_id": ALLOWED}, blocking=True)
    await _surplus(hass, "3.0")
    await _wait(hass, freezer, 600, step=60)
    assert not _on(hass)
    await hass.services.async_call("input_boolean", "turn_on", {"entity_id": ALLOWED}, blocking=True)
    await _settle()
    await hass.async_block_till_done()
    assert _on(hass)


async def test_an_unavailable_allowed_entity_does_not_stop_the_automation(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, allowed=ALLOWED, min_on=0, min_off=0)
    hass.states.async_set(ALLOWED, "unavailable")
    await _surplus(hass, "3.0")
    assert _on(hass)


async def test_a_climate_entity_is_on_in_any_mode_but_off(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    on_calls = async_mock_service(hass, "climate", "turn_on")
    off_calls = async_mock_service(hass, "climate", "turn_off")
    hass.states.async_set("climate.heat_pump", "heat")
    await _setup(hass, freezer, consumer="climate.heat_pump", surplus="2.0", min_on=0, min_off=0)
    await _surplus(hass, "-0.5")
    assert _ids(off_calls) == ["climate.heat_pump"]
    hass.states.async_set("climate.heat_pump", "off")
    await _surplus(hass, "2.0")
    assert _ids(on_calls) == ["climate.heat_pump"]


async def test_an_unavailable_consumer_is_not_switched(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    calls = async_mock_service(hass, "switch", "turn_on")
    hass.states.async_set("switch.pool_pump", "unavailable")
    await _setup(hass, freezer, consumer="switch.pool_pump", min_on=0, min_off=0)
    await _surplus(hass, "3.0")
    await _wait(hass, freezer, 600, step=60)
    assert calls == []
