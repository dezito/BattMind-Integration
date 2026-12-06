"""The bundled relay-by-price blueprint: closed in expensive hours with its limits, pulses in cheap hours, and SG Ready
with two relays that are never closed together. Times count from last_triggered, also over a restart."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import shutil
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import Event, HomeAssistant, ServiceCall, State, callback
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from pytest_homeassistant.common import async_mock_service, mock_restore_cache

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.blueprint_install import SOURCE

from .test_blueprint_automation import _settle, _stop, _wait

EXPENSIVE = "binary_sensor.battmind_expensive_now"
CHEAP = "binary_sensor.battmind_cheap_now"
BLOCK = "input_boolean.block"
BOOST = "input_boolean.boost"
ALLOWED = "input_boolean.allowed"
OUTDOOR = "sensor.outdoor"
AUTOMATION = "automation.relay"


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / DOMAIN
    target.mkdir(parents=True)
    shutil.copy(SOURCE / "relay_by_price.yaml", target / "relay_by_price.yaml")


@pytest.fixture(autouse=True)
async def stop_automations(hass: HomeAssistant):
    """The 5 minute check is a timer: turn the automation off after the test, so none lingers."""
    yield
    if hass.states.get(AUTOMATION) is not None:
        await _stop(hass)


def _at(hour: int, minute: int = 0, second: int = 30, days: int = 0) -> datetime:
    return datetime(2026, 10, 23, hour, minute, second, tzinfo=dt_util.get_default_time_zone()) + timedelta(days=days)


async def _setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory, moment: datetime | None = None, block_on: bool = False,
                 restored: datetime | None = None, **inputs: Any) -> None:
    # the relays are made two hours before: they have been open (or closed) a while, as in a running home
    freezer.move_to((moment or _at(12, 1)) - timedelta(hours=2))
    if restored is not None:
        mock_restore_cache(hass, [State(AUTOMATION, "on", {"last_triggered": restored.isoformat()})])
    assert await async_setup_component(hass, "homeassistant", {})  # homeassistant.turn_on/turn_off, always loaded in HA
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {
        "block": {"initial": block_on}, "boost": {"initial": False}, "allowed": {"initial": True}}})
    freezer.move_to(moment or _at(12, 1))
    hass.states.async_set(EXPENSIVE, "off")
    hass.states.async_set(CHEAP, "off")
    inputs.setdefault("relay", BLOCK)
    assert await async_setup_component(hass, "automation", {"automation": {
        "id": "relay", "alias": "relay",
        "use_blueprint": {"path": f"{DOMAIN}/relay_by_price.yaml", "input": inputs},
    }})
    await hass.async_block_till_done()


async def _set(hass: HomeAssistant, entity_id: str, state: str, attributes: dict | None = None) -> None:
    """Let the automation run until it waits (async_block_till_done would wait out a pulse or the SG Ready wait)."""
    hass.states.async_set(entity_id, state, attributes or {})
    await _settle()
    await _settle()


async def _expensive(hass: HomeAssistant, until: datetime | None, state: str = "on") -> None:
    await _set(hass, EXPENSIVE, state, {"next_change": until.isoformat() if until is not None else None})


def _on(hass: HomeAssistant, entity_id: str = BLOCK) -> bool:
    return hass.states.get(entity_id).state == "on"


def _ids(calls: list[ServiceCall]) -> list[str]:
    return [entity for call in calls for entity in ([call.data["entity_id"]] if isinstance(call.data["entity_id"], str) else call.data["entity_id"])]


# ---------------------------------------------------------------------- #
# Closed when expensive
# ---------------------------------------------------------------------- #


async def test_closed_in_the_expensive_hours_and_open_after_them(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, min_rest=0)
    await _set(hass, CHEAP, "on")  # nothing to switch: no run
    assert hass.states.get(AUTOMATION).attributes["last_triggered"] is None
    await _expensive(hass, _at(15))
    assert _on(hass)
    await _expensive(hass, _at(18), "off")
    assert not _on(hass)


@pytest.mark.parametrize("until", ["30 min", "missing", "garbage"])
async def test_not_closed_without_the_shortest_closing_ahead(hass: HomeAssistant, freezer: FrozenDateTimeFactory, until: str) -> None:
    """next_change missing or not readable counts as too short, never as unlimited."""
    await _setup(hass, freezer, min_rest=0, min_block=45)
    if until == "30 min":
        await _expensive(hass, _at(12, 31, 30))
    else:
        await _set(hass, EXPENSIVE, "on", {} if until == "missing" else {"next_change": "soon"})
    await _wait(hass, freezer, 600, step=60)
    assert not _on(hass)


async def test_opened_after_the_longest_closing_and_rests_before_closing_again(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, max_block=60, min_rest=30)
    await _expensive(hass, _at(18))
    assert _on(hass)
    await _wait(hass, freezer, 3600 + 300, step=60)
    assert not _on(hass)  # opened by the check after 60 minutes, still expensive
    await _wait(hass, freezer, 20 * 60, step=60)
    assert not _on(hass)  # resting
    await _wait(hass, freezer, 15 * 60, step=60)
    assert _on(hass)


async def test_a_relay_that_came_back_open_rests_before_it_is_closed_again(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A reboot of the relay (or a hand) opens it in the middle of a closing: the rest counts from then, not from the
    automation's closing, so it is not closed again at once for another full closing."""
    await _setup(hass, freezer, max_block=180, min_rest=60)
    await _expensive(hass, _at(20))
    assert _on(hass)  # 12:01
    freezer.move_to(_at(14, 0))
    await hass.services.async_call("input_boolean", "turn_off", {"entity_id": BLOCK}, blocking=True)
    await _wait(hass, freezer, 3000, step=60)
    assert not _on(hass)  # 14:50: resting since 14:00
    await _wait(hass, freezer, 900, step=60)
    assert _on(hass)  # 15:05


async def test_the_longest_closing_holds_over_a_restart(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Closed at 10:00 before a restart: last_triggered is restored, so it opens at the first check after 13:00 (the
    relay's own last_changed is the restart, the earlier time counts)."""
    await _setup(hass, freezer, block_on=True, restored=_at(10, 0, 0), max_block=180)
    await _expensive(hass, _at(18))
    await _wait(hass, freezer, 300, step=60)
    assert _on(hass)  # 12:05: 2 hours 5 minutes
    freezer.move_to(_at(13, 1))
    await _wait(hass, freezer, 300, step=60)
    assert not _on(hass)  # 13:05


async def test_switching_the_boost_relay_does_not_extend_a_closing(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, control="sg_ready", boost_relay=BOOST, max_block=60, min_rest=30)
    await _expensive(hass, _at(18))
    assert _on(hass, BLOCK)
    freezer.move_to(_at(12, 40))
    await hass.services.async_call("input_boolean", "turn_on", {"entity_id": BOOST}, blocking=True)
    await _wait(hass, freezer, 300, step=60)
    assert not _on(hass, BOOST)  # opened by the check at 12:45, a switch of this automation
    freezer.move_to(_at(13, 1))
    await _wait(hass, freezer, 300, step=60)
    assert not _on(hass, BLOCK)  # the first check after 13:01:30, an hour after relay 1 closed (not after the 12:45 switch)


async def test_an_outdoor_sensor_in_fahrenheit_is_converted(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    hass.states.async_set(OUTDOOR, "0", {"unit_of_measurement": "°F"})  # -17.8 °C
    await _setup(hass, freezer, outdoor_temperature=OUTDOOR, cold_limit=-15, min_rest=0)
    await _expensive(hass, _at(18))
    assert not _on(hass)
    await _set(hass, OUTDOOR, "10", {"unit_of_measurement": "°F"})  # -12.2 °C
    await _wait(hass, freezer, 300, step=60)
    assert _on(hass)


@pytest.mark.parametrize("outdoor", ["-20", "unavailable"])
async def test_opened_in_the_cold_or_without_an_outdoor_number_before_the_longest_closing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, outdoor: str
) -> None:
    hass.states.async_set(OUTDOOR, "5")
    await _setup(hass, freezer, outdoor_temperature=OUTDOOR, cold_limit=-15, min_rest=0, max_block=600)
    await _expensive(hass, _at(18))
    assert _on(hass)
    await _set(hass, OUTDOOR, outdoor)
    await _wait(hass, freezer, 300, step=60)
    assert not _on(hass)


async def test_opened_when_battmind_is_gone(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, min_rest=0)
    await _expensive(hass, _at(18))
    assert _on(hass)
    await _set(hass, EXPENSIVE, "unavailable")
    assert not _on(hass)


async def test_an_unavailable_relay_is_not_switched(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    calls = async_mock_service(hass, "switch", "turn_on")
    hass.states.async_set("switch.relay", "unavailable")
    await _setup(hass, freezer, relay="switch.relay", min_rest=0)
    await _expensive(hass, _at(18))
    await _wait(hass, freezer, 600, step=60)
    assert calls == []


async def test_a_relay_switched_by_hand_is_put_back_unless_not_allowed(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, allowed=ALLOWED, min_rest=0)
    await hass.services.async_call("input_boolean", "turn_on", {"entity_id": BLOCK}, blocking=True)
    await _wait(hass, freezer, 300, step=60)
    assert not _on(hass)
    await hass.services.async_call("input_boolean", "turn_off", {"entity_id": ALLOWED}, blocking=True)
    await hass.services.async_call("input_boolean", "turn_on", {"entity_id": BLOCK}, blocking=True)
    await _wait(hass, freezer, 600, step=60)
    assert _on(hass)


async def test_an_unavailable_allowed_entity_does_not_stop_the_automation(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, allowed=ALLOWED, min_rest=0)
    await _expensive(hass, _at(18))
    assert _on(hass)
    hass.states.async_set(ALLOWED, "unavailable")
    await _expensive(hass, _at(18), "off")
    assert not _on(hass)


async def test_a_check_without_a_change_leaves_last_triggered_alone(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, min_rest=0)
    await _expensive(hass, _at(18))
    switched = hass.states.get(AUTOMATION).attributes["last_triggered"]
    await _wait(hass, freezer, 1800, step=60)
    assert _on(hass)
    assert hass.states.get(AUTOMATION).attributes["last_triggered"] == switched


# ---------------------------------------------------------------------- #
# Pulse when cheap
# ---------------------------------------------------------------------- #


async def test_a_pulse_when_cheap_starts_one_per_part_of_the_day(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    changes: list[str] = []

    @callback
    def _record(event: Event) -> None:
        if event.data["entity_id"] == BLOCK and event.data["old_state"] is not None:
            changes.append(event.data["new_state"].state)

    hass.bus.async_listen("state_changed", _record)
    await _setup(hass, freezer, moment=_at(1, 1), control="pulse_when_cheap", pulse_seconds=2, pulses_per_day=2, pulse_gap=4)
    await _set(hass, CHEAP, "on")
    await _wait(hass, freezer, 5, step=1)
    assert changes == ["on", "off"]
    await _set(hass, CHEAP, "off")
    freezer.move_to(_at(6, 1))
    await _set(hass, CHEAP, "on")  # the same part of the day (before noon)
    await _wait(hass, freezer, 600, step=60)
    assert changes == ["on", "off"]
    await _set(hass, CHEAP, "off")
    freezer.move_to(_at(13, 1))
    await _set(hass, CHEAP, "on")
    await _wait(hass, freezer, 5, step=1)
    assert changes == ["on", "off", "on", "off"]


async def test_no_pulse_closer_than_the_hours_between_pulses(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, moment=_at(11, 1), restored=_at(10, 0), control="pulse_when_cheap", pulses_per_day=2, pulse_gap=4)
    calls = async_mock_service(hass, "input_boolean", "turn_on")
    await _set(hass, CHEAP, "on")  # after noon, but 3 hours after the last pulse at 10:00 when it turns 13:00
    freezer.move_to(_at(13, 1))
    await _wait(hass, freezer, 600, step=60)
    assert calls == []
    freezer.move_to(_at(14, 1))
    await _wait(hass, freezer, 300, step=60)
    assert _ids(calls) == [BLOCK]


# ---------------------------------------------------------------------- #
# SG Ready
# ---------------------------------------------------------------------- #


async def test_sg_ready_blocks_when_expensive_boosts_when_cheap_and_never_closes_both(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    both: list[bool] = []

    @callback
    def _record(event: Event) -> None:
        if event.data["entity_id"] in (BLOCK, BOOST):
            both.append(_on(hass, BLOCK) and _on(hass, BOOST))

    hass.bus.async_listen("state_changed", _record)
    await _setup(hass, freezer, control="sg_ready", boost_relay=BOOST, min_rest=0)
    await _set(hass, CHEAP, "on")
    assert (_on(hass, BLOCK), _on(hass, BOOST)) == (False, True)
    await _set(hass, CHEAP, "off")
    await _expensive(hass, _at(18))
    assert (_on(hass, BLOCK), _on(hass, BOOST)) == (True, False)
    await _set(hass, CHEAP, "on")
    assert (_on(hass, BLOCK), _on(hass, BOOST)) == (True, False)  # expensive and cheap: blocked wins
    # straight from blocked to boost: relay 1 opens and reads off before relay 2 closes
    await _expensive(hass, _at(20), "off")
    assert (_on(hass, BLOCK), _on(hass, BOOST)) == (False, True)
    await _set(hass, CHEAP, "off")
    assert (_on(hass, BLOCK), _on(hass, BOOST)) == (False, False)
    assert both and not any(both)


async def test_sg_ready_checks_allowed_again_after_the_wait(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Relay 1 is slow to open; Allowed is turned off during the wait: relay 2 is not closed when relay 1 reads off."""
    async_mock_service(hass, "switch", "turn_off")  # relay 1 opens only when the test says so
    hass.states.async_set("switch.block", "on")
    await _setup(hass, freezer, control="sg_ready", relay="switch.block", boost_relay=BOOST, allowed=ALLOWED, relay_wait=30)
    await _set(hass, CHEAP, "on")
    await _wait(hass, freezer, 5, step=1)
    await hass.services.async_call("input_boolean", "turn_off", {"entity_id": ALLOWED}, blocking=True)
    await _set(hass, "switch.block", "off")
    await _wait(hass, freezer, 5, step=1)
    assert not _on(hass, BOOST)


async def test_sg_ready_closes_nothing_when_the_other_relay_does_not_open(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Relay 1 (a switch that ignores turn_off) stays closed: after the wait the run stops, relay 2 is never closed."""
    async_mock_service(hass, "switch", "turn_off")  # does not change the state
    on_calls = async_mock_service(hass, "switch", "turn_on")
    hass.states.async_set("switch.block", "on")
    hass.states.async_set("switch.boost", "off")
    await _setup(hass, freezer, control="sg_ready", relay="switch.block", boost_relay="switch.boost", relay_wait=30)
    await _set(hass, CHEAP, "on")
    await _wait(hass, freezer, 60, step=1)
    assert on_calls == []
    assert hass.states.get("switch.block").state == "on"


@pytest.mark.parametrize("lost", ["boost", "block"])
async def test_sg_ready_opens_a_closed_relay_also_when_the_other_is_unavailable(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, lost: str
) -> None:
    """The lost relay is a switch that goes unavailable; the closed one must still open when its hours end."""
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.lost", "off")
    if lost == "boost":
        await _setup(hass, freezer, control="sg_ready", boost_relay="switch.lost", min_rest=0)
        await _expensive(hass, _at(18))
        assert _on(hass, BLOCK)
        hass.states.async_set("switch.lost", "unavailable")
        await _expensive(hass, _at(18), "off")
        assert not _on(hass, BLOCK)
    else:
        await _setup(hass, freezer, control="sg_ready", relay="switch.lost", boost_relay=BOOST, min_rest=0)
        await _set(hass, CHEAP, "on")
        assert _on(hass, BOOST)
        hass.states.async_set("switch.lost", "unavailable")
        await _set(hass, CHEAP, "off")
        assert not _on(hass, BOOST)


async def test_sg_ready_closes_nothing_while_the_other_relay_is_unavailable(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    hass.states.async_set("switch.lost", "unavailable")
    await _setup(hass, freezer, control="sg_ready", boost_relay="switch.lost", min_rest=0)
    await _expensive(hass, _at(18))
    await _wait(hass, freezer, 300, step=60)
    assert not _on(hass, BLOCK)
    assert hass.states.get(AUTOMATION).attributes["last_triggered"] is None


async def test_sg_ready_without_its_second_relay_switches_nothing(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _setup(hass, freezer, control="sg_ready", min_rest=0)
    await _expensive(hass, _at(18))
    await _wait(hass, freezer, 300, step=60)
    assert not _on(hass)
