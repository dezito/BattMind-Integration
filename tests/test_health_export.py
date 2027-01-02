"""The health check of the export stop automations: power still exported while the stop is on."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
import datetime
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from .health_helpers import (  # noqa: F401 - with the fixtures
    EXPORT_AUTOMATION,
    METER,
    STOP,
    _meter,
    _register_stop,
    _stop_watchers,
    _sun,
    config_dir,
    entry,
    hourly_check,
    issue,
    start_watcher,
    write_automations,
)


# --- export_stop_not_working (management/export_watch.py, management/automation_inputs.py) ----------------------------------


@pytest.fixture
def export_clock() -> Iterator[dict[str, datetime.datetime]]:
    """The time the export judgement reads (it is the clock of the states, so a test can age them)."""
    clock = {"now": dt_util.utcnow()}
    with patch("custom_components.battmind.management.health_checks.common.dt_util", SimpleNamespace(utcnow=lambda: clock["now"])):
        yield clock


def _export_repair(hass: HomeAssistant, entry: MockConfigEntry):
    return issue(hass, entry, "export_stop_not_working")


async def test_an_export_above_the_limit_while_the_stop_is_on_is_a_repair_after_the_grace(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, export_clock: dict
) -> None:
    write_automations(config_dir, EXPORT_AUTOMATION)
    _register_stop(hass, entry)
    hass.states.async_set(STOP, "on")
    _meter(hass, "500")
    await start_watcher(hass, entry)
    assert _export_repair(hass, entry) is None  # the time has only just begun
    export_clock["now"] += datetime.timedelta(minutes=14)
    _meter(hass, "480")
    await hass.async_block_till_done()
    assert _export_repair(hass, entry) is None
    export_clock["now"] += datetime.timedelta(minutes=2)
    _meter(hass, "470")
    await hass.async_block_till_done()
    found = _export_repair(hass, entry)
    assert found is not None
    assert found.translation_placeholders["power"] == METER
    assert found.translation_placeholders["limit"] == "50"
    # the stop works: the export is at the limit, and the repair goes only after the grace with the stop on
    _meter(hass, "50")
    await hass.async_block_till_done()
    assert _export_repair(hass, entry) is not None
    export_clock["now"] += datetime.timedelta(minutes=16)
    _meter(hass, "49")
    await hass.async_block_till_done()
    assert _export_repair(hass, entry) is None


@pytest.mark.parametrize("night", ["0", "30", "unavailable"])
async def test_the_repair_stays_until_the_sun_could_have_exported_more(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, export_clock: dict, night: str
) -> None:
    async def later(minutes: int, meter: str) -> None:
        export_clock["now"] += datetime.timedelta(minutes=minutes)
        _meter(hass, meter)
        await hass.async_block_till_done()

    write_automations(config_dir, EXPORT_AUTOMATION)
    _register_stop(hass, entry)
    hass.states.async_set(STOP, "on")
    _meter(hass, "500")
    await start_watcher(hass, entry)
    await later(16, "470")
    assert _export_repair(hass, entry) is not None
    _sun(hass, night)
    await later(1, "0")
    await later(20, "1")
    await later(20, "0")
    assert _export_repair(hass, entry) is not None  # no export without sun: the stop is not proven
    _sun(hass, "-2000")  # the sign of a solar sensor is never used
    await later(1, "1")
    await later(16, "0")
    assert _export_repair(hass, entry) is None


async def test_the_repair_comes_when_the_grace_has_passed_even_if_the_meter_does_not_change(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, export_clock: dict
) -> None:
    write_automations(config_dir, EXPORT_AUTOMATION)
    _register_stop(hass, entry)
    hass.states.async_set(STOP, "on")
    _meter(hass, "500")
    await start_watcher(hass, entry)
    export_clock["now"] += datetime.timedelta(minutes=16)
    async_fire_time_changed(hass, export_clock["now"])  # the timer that judges again after the grace
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _export_repair(hass, entry) is not None


async def test_a_stop_that_is_off_an_unknown_meter_or_no_automation_never_raises_the_repair(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, export_clock: dict
) -> None:
    write_automations(config_dir, EXPORT_AUTOMATION)
    _register_stop(hass, entry)
    hass.states.async_set(STOP, "off")
    _meter(hass, "500")
    await start_watcher(hass, entry)
    export_clock["now"] += datetime.timedelta(minutes=30)
    _meter(hass, "510")
    await hass.async_block_till_done()
    assert _export_repair(hass, entry) is None  # the stop is off: nothing to check
    hass.states.async_set(STOP, "on")
    _meter(hass, "unavailable")
    await hass.async_block_till_done()
    export_clock["now"] += datetime.timedelta(minutes=30)
    _meter(hass, "unavailable")
    await hass.async_block_till_done()
    assert _export_repair(hass, entry) is None  # an unknown meter is not an export
    # no automation in the file: nothing is measured, and a repair that was there is deleted
    _meter(hass, "500")
    write_automations(config_dir, "[]\n")
    await hourly_check(hass)
    assert _export_repair(hass, entry) is None


async def test_a_kilowatt_meter_is_read_in_watts(hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, export_clock: dict) -> None:
    write_automations(config_dir, EXPORT_AUTOMATION)
    _register_stop(hass, entry)
    hass.states.async_set(STOP, "on")
    _meter(hass, "0.5", "kW")  # 500 W
    await start_watcher(hass, entry)
    export_clock["now"] += datetime.timedelta(minutes=16)
    _meter(hass, "0.6", "kW")  # a new state: the listener judges again
    await hass.async_block_till_done()
    assert _export_repair(hass, entry) is not None


async def test_one_automation_that_does_not_stop_the_export_is_the_repair_even_when_another_stops_it(
    hass: HomeAssistant, entry: MockConfigEntry, config_dir: Path, export_clock: dict
) -> None:
    """Two export stop automations on the same stop: the one that works does not hide the one that does not."""
    other = "sensor.second_meter"
    write_automations(config_dir, EXPORT_AUTOMATION + f"""- id: exp2
  alias: second export stop
  use_blueprint:
    path: battmind/export_stop.yaml
    input:
      export_stop: {STOP}
      export_power: {other}
      export_limit: 50
      export_sign: positive
""")
    _register_stop(hass, entry)
    hass.states.async_set(STOP, "on")
    _meter(hass, "40")  # the working one: at the limit
    hass.states.async_set(other, "500", {"unit_of_measurement": "W"})  # the one that does not stop the export
    await start_watcher(hass, entry)
    # a state is only sent when it changes: the value of the second sensor changes at each step
    for minutes, value in ((14, "500"), (2, "501")):
        export_clock["now"] += datetime.timedelta(minutes=minutes)
        _meter(hass, "40")
        hass.states.async_set(other, value, {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
    found = _export_repair(hass, entry)
    assert found is not None
    assert found.translation_placeholders["power"] == other
