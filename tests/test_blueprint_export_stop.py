"""The bundled export stop blueprint: the stop actions when the sensor turns on (and at every repeat while the export still runs),
the restore actions when it leaves on, also when it becomes unavailable, and at a reload. BattMind never controls the inverter:
the actions are the user's own."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import shutil
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from pytest_homeassistant.common import async_mock_service

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.blueprint_install import SOURCE

from .test_blueprint_automation import _settle, _stop, _wait

SENSOR = "binary_sensor.battmind_export_stop"
POWER = "sensor.export_power"
AUTOMATION = "automation.export_stop"


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / DOMAIN
    target.mkdir(parents=True)
    shutil.copy(SOURCE / "export_stop.yaml", target / "export_stop.yaml")


@pytest.fixture(autouse=True)
async def stop_automations(hass: HomeAssistant):
    """The minute check is a timer: turn the automation off after the test, so none lingers."""
    yield
    if hass.states.get(AUTOMATION) is not None:
        await _stop(hass)


@pytest.fixture
def stops(hass: HomeAssistant) -> list[ServiceCall]:
    return async_mock_service(hass, "test", "stop")


@pytest.fixture
def restores(hass: HomeAssistant) -> list[ServiceCall]:
    return async_mock_service(hass, "test", "restore")


def _at(hour: int, minute: int = 0, second: int = 30) -> datetime:
    return datetime(
        2026, 10, 23, hour, minute, second, tzinfo=dt_util.get_default_time_zone()
    )


async def _setup(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    state: str = "off",
    **inputs: Any,
) -> None:
    freezer.move_to(_at(12, 0))
    assert await async_setup_component(hass, "homeassistant", {})
    hass.states.async_set(SENSOR, state, {"reason": "price_ok"})
    inputs.setdefault("stop_actions", [{"action": "test.stop"}])
    inputs.setdefault("restore_actions", [{"action": "test.restore"}])
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "id": "export_stop",
                "alias": "export stop",
                "use_blueprint": {
                    "path": f"{DOMAIN}/export_stop.yaml",
                    "input": inputs,
                },
            }
        },
    )
    await hass.async_block_till_done()


async def _set(
    hass: HomeAssistant, entity_id: str, state: str, attributes: dict | None = None
) -> None:
    hass.states.async_set(entity_id, state, attributes or {})
    await _settle()
    await _settle()


async def test_nothing_runs_while_the_sensor_is_off(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, stops, restores
) -> None:
    await _setup(hass, freezer)
    await _wait(hass, freezer, 600, step=60)
    assert not stops and not restores
    assert hass.states.get(AUTOMATION).attributes["last_triggered"] is None


async def test_the_stop_actions_run_when_the_sensor_turns_on_and_the_restore_actions_when_it_turns_off(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, stops, restores
) -> None:
    await _setup(hass, freezer, repeat_minutes=60)
    await _set(hass, SENSOR, "on", {"reason": "stopping", "sell_price": -0.4})
    assert len(stops) == 1 and not restores
    await _set(
        hass,
        SENSOR,
        "on",
        {"reason": "stopping", "sell_price": -0.4, "valid_until": "x"},
    )  # an attribute change only
    assert len(stops) == 1 and not restores
    await _set(hass, SENSOR, "off", {"reason": "price_ok"})
    assert not restores  # it must stay off for the restore delay first
    await _wait(hass, freezer, 130, step=10)
    assert len(stops) == 1 and len(restores) == 1


async def test_a_sensor_that_is_off_for_seconds_at_a_change_of_period_is_no_end_of_the_stop(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, stops, restores
) -> None:
    """The sensor is off from the end of a price period until BattMind has judged the next one: a stop of several periods in a
    row must not restore at every change (the stop actions run again: they set a state)."""
    await _setup(hass, freezer, repeat_minutes=60)
    await _set(hass, SENSOR, "on")
    for _ in range(3):
        await _set(hass, SENSOR, "off", {"reason": "expired"})
        await _wait(hass, freezer, 20, step=10)
        await _set(hass, SENSOR, "on")
        await _wait(hass, freezer, 130, step=10)
    assert (
        not restores
    )  # no restore at a change of period; the stop actions run again (they set a state)
    assert len(stops) == 4
    await _set(hass, SENSOR, "off")
    await _wait(hass, freezer, 130, step=10)
    assert len(stops) == 4 and len(restores) == 1


async def test_a_stop_that_comes_back_after_the_restore_delay_runs_the_stop_actions_again(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, stops, restores
) -> None:
    await _setup(hass, freezer, repeat_minutes=60)
    await _set(hass, SENSOR, "on")
    await _set(hass, SENSOR, "off")
    await _wait(hass, freezer, 130, step=10)
    assert len(restores) == 1
    await _set(hass, SENSOR, "on")
    assert len(stops) == 2


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
async def test_the_restore_actions_run_when_the_sensor_is_unavailable_or_unknown_(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, stops, restores, state: str
) -> None:
    """The fail-safe: BattMind that does not calculate (or is not running) never leaves the export stopped."""
    await _setup(hass, freezer)
    await _set(hass, SENSOR, "on")
    await _set(hass, SENSOR, state)
    assert len(stops) == 1 and len(restores) == 1
    await _set(hass, SENSOR, "off")  # back, and nothing to restore again
    await _wait(hass, freezer, 130, step=10)
    assert len(restores) == 1


async def test_the_stop_actions_are_repeated_at_the_repeat_while_the_sensor_is_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, stops, restores
) -> None:
    await _setup(hass, freezer, repeat_minutes=5)
    await _set(hass, SENSOR, "on")
    assert len(stops) == 1
    await _wait(hass, freezer, 4 * 60, step=60)
    assert len(stops) == 1
    await _wait(hass, freezer, 2 * 60, step=60)
    assert len(stops) == 2
    await _wait(hass, freezer, 10 * 60, step=60)
    assert len(stops) == 4 and not restores


@pytest.mark.parametrize(
    ("sign", "unit", "value", "repeated"),
    [
        ("positive", "W", "30", False),  # up to the limit (50 W) counts as stopped
        ("positive", "W", "800", True),
        ("positive", "kW", "0.03", False),
        ("positive", "kW", "1.2", True),
        ("negative", "W", "-800", True),
        ("negative", "W", "-30", False),
        ("negative", "W", "600", False),  # importing: not an export
        ("positive", "W", "unavailable", True),  # no number: not known to be stopped
    ],
)
async def test_the_export_power_decides_whether_the_stop_is_repeated(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    stops,
    restores,
    sign: str,
    unit: str,
    value: str,
    repeated: bool,
) -> None:
    hass.states.async_set(
        POWER, value, {"unit_of_measurement": unit, "device_class": "power"}
    )
    await _setup(
        hass,
        freezer,
        repeat_minutes=5,
        export_power=POWER,
        export_sign=sign,
        export_limit=50,
    )
    await _set(hass, SENSOR, "on")
    assert len(stops) == 1
    await _wait(hass, freezer, 6 * 60, step=60)
    assert len(stops) == (2 if repeated else 1)


async def test_a_reload_runs_the_actions_of_the_state_the_sensor_has(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, stops, restores
) -> None:
    await _setup(hass, freezer, repeat_minutes=60)
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    assert (
        not stops and len(restores) == 1
    )  # off: restored, in case a stop was left standing
    await _set(hass, SENSOR, "on")
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    assert len(stops) == 2 and len(restores) == 1
