"""The bundled battery control blueprint runs the right actions on the right triggers."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import shutil
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from pytest_homeassistant.common import async_fire_time_changed

from custom_components.battmind.management.blueprint_install import SOURCE
from custom_components.battmind.const import DOMAIN

ACTION_SENSOR = "sensor.battmind_powerwall_action"
ACTIONS = ["battery_stopped", "grid_charging", "force_discharge", "discharge_allowed", "force_solar_only_charging", "blocked_solar_charge"]


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / DOMAIN
    target.mkdir(parents=True)
    shutil.copy(SOURCE / "battery_control.yaml", target / "battery_control.yaml")


@pytest.fixture
def ran(hass: HomeAssistant) -> list[str]:
    events: list[str] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data["action"])

    hass.bus.async_listen("battmind_test", _record)
    return events


async def _setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory, default_repeat: bool = False, **inputs: Any) -> None:
    if not default_repeat:
        # the tests choose the repeat themselves (the blueprint repeats every 5 minutes by default)
        inputs.setdefault("repeat_interval", {"hours": 0, "minutes": 0, "seconds": 0})
    freezer.move_to(datetime(2026, 10, 23, 10, 13, 30, tzinfo=dt_util.get_default_time_zone()))
    hass.states.async_set(ACTION_SENSOR, "discharge_allowed")
    actions = {
        name: [{"event": "battmind_test", "event_data": {"action": name}}] for name in ACTIONS
    }
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "use_blueprint": {
                    "path": f"{DOMAIN}/battery_control.yaml",
                    "input": {"battmind_action": ACTION_SENSOR, **actions, **inputs},
                }
            }
        },
    )
    await hass.async_block_till_done()


async def _settle() -> None:
    """Let the automation run until it waits. async_block_till_done would wait for the repeat loop."""
    for _ in range(20):
        await asyncio.sleep(0)


async def _wait(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int, step: int = 1) -> None:
    """Let the time pass in small steps, so every delay finishes on time."""
    for _ in range(seconds // step):
        freezer.tick(step)
        async_fire_time_changed(hass)
        await _settle()


async def _stop(hass: HomeAssistant) -> None:
    """End a running repeat loop, so it does not linger after the test."""
    await hass.services.async_call("automation", "turn_off", {"entity_id": "all"}, blocking=True)
    await hass.async_block_till_done()


async def test_action_change_runs_action(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer)
    hass.states.async_set(ACTION_SENSOR, "grid_charging")
    await _settle()
    assert ran == ["grid_charging"]


async def test_temperature_stop_runs_stop_action(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer)
    hass.states.async_set(ACTION_SENSOR, "battery_stopped")
    await _settle()
    assert ran == ["battery_stopped"]


async def test_repeat_off(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer)
    hass.states.async_set(ACTION_SENSOR, "grid_charging")
    await _settle()
    await _wait(hass, freezer, 3600, step=60)
    assert ran == ["grid_charging"]


async def test_repeat_every_5_minutes_by_default(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    """A lost command or an inverter that changed its mode is put right within 5 minutes."""
    await _setup(hass, freezer, default_repeat=True)
    hass.states.async_set(ACTION_SENSOR, "grid_charging")
    await _settle()
    await _wait(hass, freezer, 900, step=30)
    assert ran == ["grid_charging"] * 4

    await _stop(hass)


async def test_runs_on_reload_by_default(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, default_repeat=True)
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    assert ran == ["discharge_allowed"]

    await _stop(hass)


async def test_repeat_interval_seconds(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"hours": 0, "minutes": 0, "seconds": 10})
    hass.states.async_set(ACTION_SENSOR, "force_discharge")
    await _settle()
    await _wait(hass, freezer, 35)
    # at once and after 10, 20 and 30 seconds
    assert ran == ["force_discharge"] * 4
    await _stop(hass)


async def test_repeat_interval_minutes_and_hours(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"hours": 1, "minutes": 30, "seconds": 0})
    hass.states.async_set(ACTION_SENSOR, "force_discharge")
    await _settle()
    await _wait(hass, freezer, 3 * 3600 + 60, step=60)
    # at once and after 1:30 and 3:00
    assert ran == ["force_discharge"] * 3
    await _stop(hass)


async def test_new_action_restarts_the_repeat(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"seconds": 10})
    hass.states.async_set(ACTION_SENSOR, "force_discharge")
    await _settle()
    await _wait(hass, freezer, 5)
    hass.states.async_set(ACTION_SENSOR, "grid_charging")
    await _settle()
    await _wait(hass, freezer, 12)
    assert ran == ["force_discharge", "grid_charging", "grid_charging"]
    await _stop(hass)


async def test_repeat_stops_when_sensor_unavailable(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"seconds": 10})
    hass.states.async_set(ACTION_SENSOR, "force_discharge")
    await _settle()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    await _wait(hass, freezer, 60)
    assert ran == ["force_discharge"]


async def test_repeat_starts_on_reload(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"seconds": 10})
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    await _wait(hass, freezer, 15)
    assert ran == ["discharge_allowed"] * 2
    await _stop(hass)


async def test_no_run_on_reload_without_repeat(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer)
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    assert ran == []


async def test_custom_trigger(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, extra_triggers=[{"trigger": "event", "event_type": "modbus_tick"}])
    hass.bus.async_fire("modbus_tick")
    await _settle()
    assert ran == ["discharge_allowed"]


EV_POWER = "sensor.ev_charger_power"
EV_ALLOWED = "switch.cjp_tesla_powerwall_discharge_above_needed"
EV_MIN_LEVEL = "number.cjp_tesla_ev_charge_after_powerwall_battery_level"
HOME_BATTERY = "sensor.powerwall_battery_level"
EV_INPUTS = {"ev_chargers": [EV_POWER], "ev_charging": [{"event": "battmind_test", "event_data": {"action": "ev_charging"}}]}


async def _car_charging(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    hass.states.async_set(EV_POWER, "7000")
    await _wait(hass, freezer, 31)


async def test_car_charging_blocks_discharge(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    hass.states.async_set(EV_POWER, "0")
    await _setup(hass, freezer, **EV_INPUTS)
    await _car_charging(hass, freezer)
    assert ran == ["ev_charging"]


async def test_discharge_into_car_allowed_by_entity(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    hass.states.async_set(EV_POWER, "0")
    hass.states.async_set(EV_ALLOWED, "on")
    await _setup(hass, freezer, **EV_INPUTS, ev_discharge_allowed=EV_ALLOWED)
    await _car_charging(hass, freezer)
    assert ran == ["discharge_allowed"]
    # turned off while the car charges: back to the car action
    hass.states.async_set(EV_ALLOWED, "off")
    await _settle()
    assert ran == ["discharge_allowed", "ev_charging"]


KW = {"unit_of_measurement": "kW", "device_class": "power"}


async def test_car_charging_in_kw_blocks_discharge(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    """A charger power sensor in kW (e.g. Easee) is compared with the threshold in W."""
    hass.states.async_set(EV_POWER, "0.0", KW)
    await _setup(hass, freezer, **EV_INPUTS)
    hass.states.async_set(EV_POWER, "10.0", KW)
    await _wait(hass, freezer, 31)
    assert ran == ["ev_charging"]
    # the car stops: back to BattMind's action
    hass.states.async_set(EV_POWER, "0.0", KW)
    await _wait(hass, freezer, 31)
    assert ran == ["ev_charging", "discharge_allowed"]


async def test_car_charging_in_kw_below_threshold(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    """0.5 kW is 500 W: under the default 1000 W the car does not count as charging."""
    hass.states.async_set(EV_POWER, "0.0", KW)
    await _setup(hass, freezer, **EV_INPUTS)
    hass.states.async_set(EV_POWER, "0.5", KW)
    await _wait(hass, freezer, 31)
    hass.states.async_set(ACTION_SENSOR, "blocked_solar_charge")
    await _settle()
    assert ran == ["blocked_solar_charge"]


async def test_discharge_into_car_switch_with_kw_charger(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    hass.states.async_set(EV_POWER, "0.0", KW)
    hass.states.async_set(EV_ALLOWED, "on")
    await _setup(hass, freezer, **EV_INPUTS, ev_discharge_allowed=EV_ALLOWED)
    hass.states.async_set(EV_POWER, "7.4", KW)
    await _wait(hass, freezer, 31)
    assert ran == ["discharge_allowed"]
    hass.states.async_set(EV_ALLOWED, "off")
    await _settle()
    assert ran == ["discharge_allowed", "ev_charging"]


async def _ramp(hass: HomeAssistant, freezer: FrozenDateTimeFactory, values: list[str], attributes: dict[str, str] | None = None, seconds: int = 7) -> None:
    """A charger that ramps up through several values, each one shorter than 30 seconds."""
    for value in values:
        hass.states.async_set(EV_POWER, value, attributes)
        await _wait(hass, freezer, seconds)


@pytest.mark.parametrize(
    ("values", "attributes"),
    [
        (["0.45", "9.87", "10.07", "10.17"], KW),
        (["450", "9866", "10068", "10173"], None),
    ],
    ids=["kW", "W"],
)
async def test_car_charging_detected_when_power_ramps_up(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], values: list[str], attributes: dict[str, str] | None
) -> None:
    """Seen with an Easee charger: the power steps up within 30 seconds, then holds above the threshold."""
    hass.states.async_set(EV_POWER, "0", attributes)
    await _setup(hass, freezer, **EV_INPUTS)
    await _ramp(hass, freezer, values, attributes)
    await _wait(hass, freezer, 31)
    assert ran == ["ev_charging"]


async def test_power_wobble_while_charging_runs_nothing_new(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    hass.states.async_set(EV_POWER, "0.0", KW)
    await _setup(hass, freezer, **EV_INPUTS)
    hass.states.async_set(EV_POWER, "10.0", KW)
    await _wait(hass, freezer, 31)
    assert ran == ["ev_charging"]
    # the reading moves a little, sometimes held longer than 30 seconds: still charging
    await _ramp(hass, freezer, ["10.07", "9.95", "10.05", "9.96"], KW, seconds=40)
    assert ran == ["ev_charging"]


async def test_single_charger_entity_as_string(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    """An automation that holds one entity instead of a list (as an older editor or YAML may write it)."""
    hass.states.async_set(EV_POWER, "0.0", KW)
    await _setup(hass, freezer, ev_chargers=EV_POWER, ev_charging=EV_INPUTS["ev_charging"])
    hass.states.async_set(EV_POWER, "10.0", KW)
    await _wait(hass, freezer, 31)
    assert ran == ["ev_charging"]


async def test_discharge_into_car_only_above_level(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    hass.states.async_set(EV_POWER, "0")
    hass.states.async_set(EV_ALLOWED, "on")
    hass.states.async_set(EV_MIN_LEVEL, "40")
    hass.states.async_set(HOME_BATTERY, "35")
    await _setup(hass, freezer, **EV_INPUTS, ev_discharge_allowed=EV_ALLOWED, ev_discharge_min_level=EV_MIN_LEVEL, home_battery_level=HOME_BATTERY)
    await _car_charging(hass, freezer)
    assert ran == ["ev_charging"]
    hass.states.async_set(HOME_BATTERY, "60")
    await _settle()
    assert ran == ["ev_charging", "discharge_allowed"]
    # changes while the car is not charging do not run anything
    hass.states.async_set(EV_POWER, "0")
    await _wait(hass, freezer, 31)
    hass.states.async_set(HOME_BATTERY, "20")
    await _settle()
    assert ran == ["ev_charging", "discharge_allowed", "discharge_allowed"]


# --- fail-safe: BattMind has stopped or hangs ---------------------------------------------------------------------

FORCED = ["grid_charging", "force_discharge", "force_solar_only_charging", "blocked_solar_charge"]
REPEAT_1_MIN = {"minutes": 1}


def _publish(hass: HomeAssistant, action: str, valid_minutes: float = 15) -> None:
    """The action sensor as BattMind publishes it: valid_until is renewed by every calculation."""
    valid_until = (dt_util.now() + timedelta(minutes=valid_minutes)).isoformat(timespec="seconds")
    hass.states.async_set(ACTION_SENSOR, action, {"valid_until": valid_until})


@pytest.mark.parametrize("action", FORCED)
async def test_an_action_that_is_no_longer_renewed_becomes_normal_operation(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], action: str
) -> None:
    """BattMind is there but calculates nothing: a forced mode is not renewed for ever."""
    await _setup(hass, freezer, repeat_interval=REPEAT_1_MIN)
    _publish(hass, action)
    await _settle()
    await _wait(hass, freezer, 14 * 60, step=30)
    assert set(ran) == {action}
    ran.clear()
    await _wait(hass, freezer, 5 * 60, step=30)
    first = ran.index("discharge_allowed")
    assert first <= 1  # at most the repeat that falls on the last valid minute
    assert set(ran[first:]) == {"discharge_allowed"}
    await _stop(hass)


async def test_a_long_repeat_does_not_delay_the_fail_safe(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    """The wait looks at the time every minute: the repeat interval does not decide how soon an old action is noticed."""
    await _setup(hass, freezer, repeat_interval={"hours": 1})
    _publish(hass, "force_discharge")
    await _settle()
    await _wait(hass, freezer, 17 * 60, step=30)
    assert ran == ["force_discharge", "discharge_allowed"]
    await _stop(hass)


async def test_a_car_that_starts_while_the_action_is_gone_is_kept_out_of_the_battery(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    """No trigger restarts the waiting run then: the car is looked at again when the fail-safe runs."""
    hass.states.async_set(EV_POWER, "0")
    await _setup(hass, freezer, **EV_INPUTS)
    _publish(hass, "grid_charging", 60)
    await _settle()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    ran.clear()
    hass.states.async_set(EV_POWER, "7000")
    await _wait(hass, freezer, 18 * 60, step=30)
    assert ran == ["ev_charging"]
    await _stop(hass)


async def test_the_real_action_is_back_when_battmind_calculates_again(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval=REPEAT_1_MIN)
    _publish(hass, "force_discharge")
    await _settle()
    await _wait(hass, freezer, 18 * 60, step=30)
    assert ran[-1] == "discharge_allowed"
    ran.clear()
    _publish(hass, "force_discharge")  # only the attribute changes: no new trigger
    await _wait(hass, freezer, 3 * 60, step=30)
    assert ran and set(ran) == {"force_discharge"}
    await _stop(hass)


async def test_a_renewed_action_never_runs_the_fail_safe(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"minutes": 5})
    _publish(hass, "grid_charging")
    await _settle()
    for _ in range(8):  # a calculation every 5 minutes for 40 minutes
        await _wait(hass, freezer, 5 * 60, step=30)
        _publish(hass, "grid_charging")
        await _settle()
    assert set(ran) == {"grid_charging"}
    await _stop(hass)


async def test_without_valid_until_nothing_is_ever_too_old(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"minutes": 5})
    hass.states.async_set(ACTION_SENSOR, "force_discharge")
    await _settle()
    await _wait(hass, freezer, 3600, step=60)
    assert set(ran) == {"force_discharge"}
    await _stop(hass)


async def test_a_temperature_stop_is_never_lifted_by_the_fail_safe(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"minutes": 5})
    _publish(hass, "battery_stopped")
    await _settle()
    await _wait(hass, freezer, 3600, step=60)
    assert set(ran) == {"battery_stopped"}
    ran.clear()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    await _wait(hass, freezer, 3600, step=60)
    assert ran == []
    await _stop(hass)


async def test_fail_safe_off_keeps_the_old_action(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"minutes": 5}, fail_safe=False)
    _publish(hass, "force_discharge")
    await _settle()
    await _wait(hass, freezer, 3600, step=60)
    assert set(ran) == {"force_discharge"}
    ran.clear()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    await _wait(hass, freezer, 3600, step=60)
    assert ran == []
    await _stop(hass)


async def test_without_a_repeat_the_fail_safe_still_works_once_each_way(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer)  # repeat off
    _publish(hass, "grid_charging")
    await _settle()
    await _wait(hass, freezer, 14 * 60, step=30)
    assert ran == ["grid_charging"]
    await _wait(hass, freezer, 30 * 60, step=30)
    assert ran == ["grid_charging", "discharge_allowed"]
    _publish(hass, "grid_charging")
    await _wait(hass, freezer, 3 * 60, step=30)
    assert ran == ["grid_charging", "discharge_allowed", "grid_charging"]
    await _stop(hass)


async def test_without_a_repeat_a_renewed_action_is_sent_only_once(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer)
    _publish(hass, "force_discharge")
    await _settle()
    for _ in range(8):
        await _wait(hass, freezer, 5 * 60, step=30)
        _publish(hass, "force_discharge")
        await _settle()
    assert ran == ["force_discharge"]
    await _stop(hass)


@pytest.mark.parametrize("repeat", [{"seconds": 0}, {"minutes": 5}], ids=["no repeat", "repeat"])
@pytest.mark.parametrize("lost", [["unavailable"], ["unknown"], ["unavailable", "unknown"]], ids=["unavailable", "unknown", "reload"])
async def test_a_lost_action_sensor_ends_a_forced_mode_after_the_wait(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], repeat: dict, lost: list[str]
) -> None:
    await _setup(hass, freezer, repeat_interval=repeat)
    _publish(hass, "force_discharge", 60)
    await _settle()
    ran.clear()
    for state in lost:
        hass.states.async_set(ACTION_SENSOR, state)
        await _settle()
        await _wait(hass, freezer, 4 * 60, step=30)
    assert ran == []  # not before the 15 minutes (a restart or a reload is over by then)
    await _wait(hass, freezer, 14 * 60, step=30)
    assert ran == ["discharge_allowed"]
    await _wait(hass, freezer, 30 * 60, step=30)
    assert ran == ["discharge_allowed"]
    await _stop(hass)


async def test_a_sensor_that_comes_back_in_time_keeps_the_plan(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, fail_safe_minutes=10)
    _publish(hass, "grid_charging", 60)
    await _settle()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    await _wait(hass, freezer, 5 * 60, step=30)
    _publish(hass, "grid_charging", 60)
    await _settle()
    await _wait(hass, freezer, 20 * 60, step=30)
    assert ran == ["grid_charging", "grid_charging"]
    await _stop(hass)


async def test_normal_operation_needs_no_fail_safe_when_the_sensor_is_lost(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer)
    _publish(hass, "grid_charging")
    await _settle()
    _publish(hass, "discharge_allowed")
    await _settle()
    ran.clear()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    await _wait(hass, freezer, 3600, step=60)
    assert ran == []
    await _stop(hass)


async def test_a_start_with_an_old_action_sends_normal_operation(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    await _setup(hass, freezer, repeat_interval={"minutes": 5})
    _publish(hass, "force_discharge", -1)
    await _settle()
    assert ran == ["discharge_allowed"]
    await _stop(hass)


async def test_the_fail_safe_keeps_the_car_out_of_the_battery(hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]) -> None:
    """Normal operation in the fail-safe is the same normal operation: while the car charges, the EV action runs."""
    hass.states.async_set(EV_POWER, "7000")
    await _setup(hass, freezer, **EV_INPUTS)
    _publish(hass, "grid_charging", -1)
    await _settle()
    assert ran == ["ev_charging"]
    await _stop(hass)


# --- fail-safe: BattMind is not loaded after Home Assistant has started -------------------------------------------


async def _start_without_battmind(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, state: str | None = "unavailable", **inputs: Any
) -> None:
    """Home Assistant starts while the action sensor is unavailable (None: it does not exist at all)."""
    hass.set_state(CoreState.not_running)
    await _setup(hass, freezer, **inputs)
    if state is None:
        hass.states.async_remove(ACTION_SENSOR)
    else:
        hass.states.async_set(ACTION_SENSOR, state, {"restored": True})
    await hass.async_start()
    await _settle()


@pytest.mark.parametrize("state", ["unavailable", None], ids=["unavailable", "no entity"])
@pytest.mark.parametrize("default_repeat", [False, True], ids=["no repeat", "repeat"])
async def test_a_battmind_that_is_not_loaded_ends_in_normal_operation(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], default_repeat: bool, state: str | None
) -> None:
    await _start_without_battmind(hass, freezer, state, default_repeat=default_repeat)
    await _wait(hass, freezer, 14 * 60, step=30)
    assert ran == []  # not before the wait: a slow start is over by then
    await _wait(hass, freezer, 2 * 60, step=30)
    assert ran == ["discharge_allowed"]
    await _wait(hass, freezer, 30 * 60, step=60)
    assert ran == ["discharge_allowed"]  # once
    await _stop(hass)


async def test_a_loaded_battmind_without_an_action_is_left_to_itself(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    """unknown: BattMind runs and ends a forced mode itself, and it knows when the battery must stay stopped."""
    await _start_without_battmind(hass, freezer, "unknown", default_repeat=True)
    await _wait(hass, freezer, 30 * 60, step=60)
    assert ran == []
    await _stop(hass)


async def test_a_battmind_that_loads_during_the_wait_takes_over(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    await _start_without_battmind(hass, freezer)
    await _wait(hass, freezer, 5 * 60, step=30)
    hass.states.async_set(ACTION_SENSOR, "unknown")  # loaded, not calculated yet
    await _wait(hass, freezer, 30 * 60, step=60)
    assert ran == []
    await _stop(hass)


async def test_an_action_that_comes_during_the_wait_is_run_instead(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    await _start_without_battmind(hass, freezer)
    await _wait(hass, freezer, 5 * 60, step=30)
    _publish(hass, "battery_stopped", 60)
    await _wait(hass, freezer, 30 * 60, step=60)
    assert ran == ["battery_stopped"]
    await _stop(hass)


async def test_other_triggers_and_reloads_do_not_end_or_restart_the_wait(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    await _start_without_battmind(hass, freezer, extra_triggers=[{"trigger": "event", "event_type": "modbus_tick"}])
    await _wait(hass, freezer, 10 * 60, step=30)
    hass.bus.async_fire("modbus_tick")
    hass.bus.async_fire("automation_reloaded")  # saving any automation
    await _settle()
    assert ran == []
    await _wait(hass, freezer, 6 * 60, step=30)
    assert ran == ["discharge_allowed"]
    await _stop(hass)


async def test_a_battmind_that_is_not_loaded_keeps_the_car_out_of_the_battery(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    hass.states.async_set(EV_POWER, "7000")
    await _start_without_battmind(hass, freezer, **EV_INPUTS)
    await _wait(hass, freezer, 16 * 60, step=30)
    assert ran == ["ev_charging"]
    await _stop(hass)


async def test_fail_safe_off_does_nothing_without_battmind(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    await _start_without_battmind(hass, freezer, default_repeat=True, fail_safe=False)
    await _wait(hass, freezer, 30 * 60, step=60)
    assert ran == []
    await _stop(hass)


@pytest.mark.parametrize("default_repeat", [False, True], ids=["no repeat", "repeat"])
async def test_a_reload_without_battmind_never_lifts_a_temperature_stop(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], default_repeat: bool
) -> None:
    """User decision: only a Home Assistant start counts. After a reload (saving any automation) nothing is run."""
    await _setup(hass, freezer, default_repeat=default_repeat)
    _publish(hass, "battery_stopped", 60)
    await _settle()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    ran.clear()
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    await _wait(hass, freezer, 30 * 60, step=60)
    assert ran == []
    await _stop(hass)


@pytest.mark.parametrize("comes_back", ["unavailable", "unknown"], ids=["stays gone", "loaded without an action"])
async def test_a_reload_does_not_restart_the_wait_of_a_run_that_sent_a_forced_mode(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], comes_back: str
) -> None:
    """Saving any automation reloads: a running fail-safe wait must go on, not start over (and not be dropped)."""
    await _setup(hass, freezer)
    _publish(hass, "grid_charging", 60)
    await _settle()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    ran.clear()
    await _wait(hass, freezer, 10 * 60, step=30)
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    hass.states.async_set(ACTION_SENSOR, comes_back)
    await _settle()
    await _wait(hass, freezer, 6 * 60, step=30)
    assert ran == ["discharge_allowed"]
    await _stop(hass)


# --- after the fail-safe: the car is still followed ---------------------------------------------------------------


async def _fail_safe_run(hass: HomeAssistant, freezer: FrozenDateTimeFactory, path: str, **inputs: Any) -> None:
    """Bring the automation past one of the two fail-safes that give up on BattMind."""
    if path == "start":
        await _start_without_battmind(hass, freezer, **inputs)
    else:
        await _setup(hass, freezer, **inputs)
        _publish(hass, "grid_charging", 60)
        await _settle()
        hass.states.async_set(ACTION_SENSOR, "unavailable")
        await _settle()
    await _wait(hass, freezer, 16 * 60, step=30)


async def _car(hass: HomeAssistant, freezer: FrozenDateTimeFactory, watt: str) -> None:
    hass.states.async_set(EV_POWER, watt)
    await _settle()
    await _wait(hass, freezer, 40, step=1)


@pytest.mark.parametrize("path", ["start", "lost sensor"])
async def test_the_car_is_followed_while_battmind_stays_away(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], path: str
) -> None:
    hass.states.async_set(EV_POWER, "0")
    await _fail_safe_run(hass, freezer, path, **EV_INPUTS)
    assert ran[-1] == "discharge_allowed"
    ran.clear()
    await _car(hass, freezer, "7000")
    assert ran == ["ev_charging"]
    await _wait(hass, freezer, 30 * 60, step=60)
    assert ran == ["ev_charging"]  # sent on a change only
    await _car(hass, freezer, "0")
    await _car(hass, freezer, "7000")
    assert ran == ["ev_charging", "discharge_allowed", "ev_charging"]
    # BattMind is back: its action again, and the car is handled as always
    ran.clear()
    _publish(hass, "grid_charging", 60)
    await _settle()
    await _car(hass, freezer, "0")
    assert ran == ["grid_charging", "grid_charging"]
    await _stop(hass)


async def test_the_car_that_stops_after_the_fail_safe_gets_the_battery_back(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    hass.states.async_set(EV_POWER, "7000")
    await _fail_safe_run(hass, freezer, "start", **EV_INPUTS)
    await _car(hass, freezer, "0")
    assert ran == ["ev_charging", "discharge_allowed"]
    await _stop(hass)


async def test_discharging_into_the_car_is_followed_after_the_fail_safe(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    hass.states.async_set(EV_POWER, "7000")
    hass.states.async_set(EV_ALLOWED, "off")
    await _fail_safe_run(hass, freezer, "start", **EV_INPUTS, ev_discharge_allowed=EV_ALLOWED)
    hass.states.async_set(EV_ALLOWED, "on")
    await _settle()
    await _wait(hass, freezer, 40, step=1)
    assert ran == ["ev_charging", "discharge_allowed"]
    await _stop(hass)


async def test_a_car_does_not_end_the_wait_or_lift_a_stop_on_a_running_home_assistant(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    hass.states.async_set(EV_POWER, "0")
    await _setup(hass, freezer, **EV_INPUTS)
    _publish(hass, "battery_stopped", 60)
    await _settle()
    hass.states.async_set(ACTION_SENSOR, "unavailable")
    await _settle()
    ran.clear()
    await _car(hass, freezer, "7000")
    await _car(hass, freezer, "0")
    assert ran == []
    await _stop(hass)


@pytest.mark.parametrize(("starts_at", "then"), [("0", "7000"), ("7000", "0")], ids=["starts", "stops"])
async def test_a_car_that_changes_while_the_commands_are_sent_is_not_missed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], starts_at: str, then: str
) -> None:
    """The steps of an action can take a while (the blueprint advises delays between them)."""
    slow = {name: [{"event": "battmind_test", "event_data": {"action": name}}, {"delay": 60}]
            for name in ("discharge_allowed", "ev_charging")}
    hass.states.async_set(EV_POWER, starts_at)
    await _start_without_battmind(hass, freezer, ev_chargers=[EV_POWER], **slow)
    await _wait(hass, freezer, 14 * 60, step=30)
    for _ in range(120):
        if ran:
            break
        await _wait(hass, freezer, 1)
    first = ran[0]
    hass.states.async_set(EV_POWER, then)  # while the first action is still running
    await _settle()
    await _wait(hass, freezer, 150, step=1)
    assert ran == [first, "ev_charging" if first == "discharge_allowed" else "discharge_allowed"]
    await _stop(hass)


async def test_a_change_of_the_car_must_hold_for_30_seconds(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    hass.states.async_set(EV_POWER, "0")
    await _fail_safe_run(hass, freezer, "start", **EV_INPUTS)
    ran.clear()
    for _ in range(3):  # 20 seconds each time: nothing is sent
        hass.states.async_set(EV_POWER, "7000")
        await _settle()
        await _wait(hass, freezer, 20)
        hass.states.async_set(EV_POWER, "0")
        await _settle()
        await _wait(hass, freezer, 5)
    assert ran == []
    await _car(hass, freezer, "7000")
    assert ran == ["ev_charging"]
    await _stop(hass)


async def _reload_the_automation(hass: HomeAssistant, ran: list[str]) -> None:
    """As saving any automation does: the running run ends, and automation_reloaded comes."""
    await _stop(hass)
    await hass.services.async_call("automation", "turn_on", {"entity_id": "all"}, blocking=True)
    ran.clear()
    hass.bus.async_fire("automation_reloaded")
    await _settle()


async def test_a_reload_without_a_repeat_watches_a_forced_mode_again_without_sending_it(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    await _setup(hass, freezer)  # repeat off
    _publish(hass, "grid_charging")
    await _settle()
    await _reload_the_automation(hass, ran)
    assert ran == []
    await _wait(hass, freezer, 20 * 60, step=30)  # BattMind calculates nothing: the plan gets too old
    assert ran == ["discharge_allowed"]
    _publish(hass, "grid_charging")
    await _wait(hass, freezer, 3 * 60, step=30)
    assert ran == ["discharge_allowed", "grid_charging"]
    await _stop(hass)


@pytest.mark.parametrize("action", ["battery_stopped", "discharge_allowed"])
async def test_a_reload_without_a_repeat_sends_nothing_for_a_stop_or_normal_operation(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], action: str
) -> None:
    await _setup(hass, freezer)  # repeat off
    _publish(hass, action)
    await _settle()
    await _reload_the_automation(hass, ran)
    await _wait(hass, freezer, 40 * 60, step=30)
    assert ran == []
    await _stop(hass)


async def test_a_reload_without_a_repeat_leaves_a_run_that_still_sends_alone(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    """Saving another automation reloads only that one, but its automation_reloaded reaches this one too: the commands that
    are still being sent must not be cut off."""
    slow = [{"delay": {"seconds": 20}}, {"event": "battmind_test", "event_data": {"action": "grid_charging"}}]
    await _setup(hass, freezer, grid_charging=slow)
    _publish(hass, "grid_charging")
    await _settle()
    await _wait(hass, freezer, 5)
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    await _wait(hass, freezer, 30)
    assert ran == ["grid_charging"]
    await _stop(hass)


# --------------------------------------------------------------------------- #
# Main fuse: the grid charge limit
# --------------------------------------------------------------------------- #

LIMIT_SENSOR = "sensor.battmind_grid_charge_limit"
# "Charge from grid" sends the limit it was given
CHARGE_WITH_LIMIT = [{"event": "battmind_test", "event_data": {"action": "grid_charging", "power": "{{ grid_charge_power }}"}}]


@pytest.fixture
def powers(hass: HomeAssistant) -> list[Any]:
    sent: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        if "power" in event.data:
            sent.append(event.data["power"])

    hass.bus.async_listen("battmind_test", _record)
    return sent


@pytest.mark.parametrize("repeat", [0, 300])
async def test_grid_charging_sends_the_limit_and_again_when_it_changes(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], powers: list[Any], repeat: int
) -> None:
    hass.states.async_set(LIMIT_SENSOR, "3000", {"unit_of_measurement": "W"})
    await _setup(hass, freezer, grid_charge_limit=LIMIT_SENSOR, grid_charging=CHARGE_WITH_LIMIT, repeat_interval={"seconds": repeat})
    _publish(hass, "grid_charging")
    await _settle()
    assert ran == ["grid_charging"] and powers == [3000]
    hass.states.async_set(LIMIT_SENSOR, "2000", {"unit_of_measurement": "W"})
    await _settle()
    assert ran == ["grid_charging"] * 2 and powers == [3000, 2000]
    # no room: no grid charging, solar charging only until the limit is back
    hass.states.async_set(LIMIT_SENSOR, "0", {"unit_of_measurement": "W"})
    await _settle()
    assert ran[-1] == "force_solar_only_charging"
    hass.states.async_set(LIMIT_SENSOR, "unavailable")
    await _settle()
    assert ran[-1] == "force_solar_only_charging" and ran.count("grid_charging") == 2
    hass.states.async_set(LIMIT_SENSOR, "1500", {"unit_of_measurement": "W"})
    await _settle()
    assert ran[-1] == "grid_charging" and powers[-1] == 1500
    await _stop(hass)


async def test_without_solar_only_steps_no_room_runs_normal_operation(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    hass.states.async_set(LIMIT_SENSOR, "0", {"unit_of_measurement": "W"})
    await _setup(hass, freezer, grid_charge_limit=LIMIT_SENSOR, force_solar_only_charging=[])
    _publish(hass, "grid_charging")
    await _settle()
    assert ran == ["discharge_allowed"]
    await _stop(hass)


async def test_the_limit_is_only_followed_while_charging_from_the_grid(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], powers: list[Any]
) -> None:
    hass.states.async_set(LIMIT_SENSOR, "3000", {"unit_of_measurement": "W"})
    await _setup(hass, freezer, grid_charge_limit=LIMIT_SENSOR, grid_charging=CHARGE_WITH_LIMIT)
    _publish(hass, "force_discharge")
    await _settle()
    hass.states.async_set(LIMIT_SENSOR, "0", {"unit_of_measurement": "W"})
    await _settle()
    await _wait(hass, freezer, 60, step=10)
    assert ran == ["force_discharge"] and powers == []
    await _stop(hass)


async def test_without_the_limit_sensor_grid_charging_is_as_before(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], powers: list[Any]
) -> None:
    await _setup(hass, freezer, grid_charging=CHARGE_WITH_LIMIT)
    _publish(hass, "grid_charging")
    await _settle()
    hass.states.async_set(LIMIT_SENSOR, "0", {"unit_of_measurement": "W"})
    await _settle()
    assert ran == ["grid_charging"] and powers == [None]
    await _stop(hass)


@pytest.mark.parametrize("fail_safe", [True, False])
async def test_a_reload_without_a_repeat_follows_the_limit_again_at_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], powers: list[Any], fail_safe: bool
) -> None:
    """Saving any automation ends the run that followed the limit: the new run sends the action with the limit of now, and
    follows it again (also without a repeat and without the fail-safe)."""
    hass.states.async_set(LIMIT_SENSOR, "3000", {"unit_of_measurement": "W"})
    await _setup(hass, freezer, grid_charge_limit=LIMIT_SENSOR, grid_charging=CHARGE_WITH_LIMIT, fail_safe=fail_safe)
    _publish(hass, "grid_charging")
    await _settle()
    hass.states.async_set(LIMIT_SENSOR, "2000", {"unit_of_measurement": "W"})
    await _settle()
    await _stop(hass)
    hass.states.async_set(LIMIT_SENSOR, "1000", {"unit_of_measurement": "W"})  # changed while no run was there
    await hass.services.async_call("automation", "turn_on", {"entity_id": "all"}, blocking=True)
    ran.clear()
    powers.clear()
    hass.bus.async_fire("automation_reloaded")
    await _settle()
    assert ran == ["grid_charging"] and powers == [1000]
    hass.states.async_set(LIMIT_SENSOR, "1500", {"unit_of_measurement": "W"})
    await _settle()
    assert powers == [1000, 1500]
    await _stop(hass)


async def _home_assistant_stops(hass: HomeAssistant) -> None:
    """Stage 1 of Home Assistant's stop: the shutdown jobs run and are awaited (they get about 20 seconds)."""
    tasks = [hass.async_run_hass_job(job.job, *job.args) for job in list(hass._shutdown_jobs)]
    await asyncio.gather(*[task for task in tasks if task])


@pytest.mark.parametrize("action", ["grid_charging", "force_discharge", "force_solar_only_charging", "blocked_solar_charge"])
async def test_a_shutdown_puts_a_forced_mode_back_to_normal_operation(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], action: str
) -> None:
    await _setup(hass, freezer, default_repeat=True)
    hass.states.async_set(ACTION_SENSOR, action)
    await _settle()
    assert ran == [action]
    await _home_assistant_stops(hass)
    assert ran == [action, "discharge_allowed"]
    await _wait(hass, freezer, 15 * 60, step=30)  # the repeat is over: nothing is sent again
    assert ran == [action, "discharge_allowed"]


@pytest.mark.parametrize(("action", "sent"), [("battery_stopped", ["battery_stopped"]), ("discharge_allowed", [])])
async def test_a_shutdown_never_lifts_a_stop_and_starts_nothing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], action: str, sent: list[str]
) -> None:
    await _setup(hass, freezer)
    hass.states.async_set(ACTION_SENSOR, action)
    await _settle()
    assert ran == sent
    await _home_assistant_stops(hass)
    assert ran == sent  # the stop is kept, and nothing new is sent


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
async def test_a_shutdown_without_a_known_action_does_nothing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str], state: str
) -> None:
    await _setup(hass, freezer)
    hass.states.async_set(ACTION_SENSOR, state)
    await _settle()
    await _home_assistant_stops(hass)
    assert ran == []


async def test_a_shutdown_with_the_fail_safe_off_changes_nothing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    await _setup(hass, freezer, fail_safe=False)
    hass.states.async_set(ACTION_SENSOR, "grid_charging")
    await _settle()
    await _home_assistant_stops(hass)
    assert ran == ["grid_charging"]


async def test_a_shutdown_puts_the_car_action_back_while_the_car_charges(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ran: list[str]
) -> None:
    hass.states.async_set(EV_POWER, "7000")
    await _setup(hass, freezer, **EV_INPUTS)
    hass.states.async_set(ACTION_SENSOR, "force_discharge")
    await _settle()
    await _home_assistant_stops(hass)
    assert ran == ["force_discharge", "ev_charging"]
