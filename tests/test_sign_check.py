"""The sign of the battery power after the setup (management/sign_check.py, repair battery_sign_wrong) and the main fuse."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import build_config
from custom_components.battmind.coordinator import grid_limit
from custom_components.battmind.coordinator.grid_limit import GridChargeLimiter
from custom_components.battmind.management.health_checks import HealthWatcher
from custom_components.battmind.management.sign_check import DOUBTED, SIGNED, UNSIGNED, judge_sign

from custom_components.battmind.coordinator.site import BattMindSite
from custom_components.battmind.utils.grid_limit import LimitState

from .conftest import BATTERY_FLOW, BATTERY_LEVEL, MOCK_OPTIONS, PREFIX, set_source_states
from .test_health_checks import CONFIGURED, _da, _stop_watchers, _WATCHERS, entry, hourly_check, issue, stored  # noqa: F401 - fixtures

END = 1_800_000_000.0
CHARGE, REST, DISCHARGE = 1, 0, -1


def sign_verdict(*args) -> bool | None:
    return judge_sign(*args)[0]


def series(hours: list[int], end: float = END, sign: int = 1, watt: float = 3000.0, percent: float = 12.0) -> tuple[list, list]:
    """(power, level) rows every 5 minutes: what the battery did in each clock hour back from end, the oldest first. sign 1: positive power
    is charging."""
    power, level = [], []
    soc, stamp = 50.0, end - len(hours) * 3600
    for hour in hours:
        for _ in range(12):
            power.append((stamp, hour * sign * watt))
            level.append((stamp, soc))
            soc += hour * percent / 12
            stamp += 300
    return power, level


DAY = [CHARGE, CHARGE, REST, DISCHARGE, DISCHARGE, DISCHARGE]


@pytest.mark.parametrize("positive_is_charging", [True, False])
def test_the_sign_is_judged_against_the_setting(positive_is_charging: bool) -> None:
    sign = 1 if positive_is_charging else -1
    assert sign_verdict(*series(DAY, sign=sign), END, 1.0, positive_is_charging) is False
    assert sign_verdict(*series(DAY, sign=-sign), END, 1.0, positive_is_charging) is True


def test_the_unit_is_read() -> None:
    power, level = series(DAY, sign=-1, watt=3.0)
    assert sign_verdict(power, level, END, 1000.0, True) is True
    assert sign_verdict(power, level, END, 1.0, True) is None  # 3 W is an idle battery


def test_wrong_needs_enough_hours_in_both_directions() -> None:
    assert sign_verdict(*series([DISCHARGE] * 6, sign=-1), END, 1.0, True) is None  # a sensor without a sign looks like this
    assert sign_verdict(*series([CHARGE, DISCHARGE], sign=-1), END, 1.0, True) is None
    assert sign_verdict(*series([CHARGE, DISCHARGE, DISCHARGE], sign=-1), END, 1.0, True) is True


def test_a_sensor_without_a_sign_is_never_wrong() -> None:
    power, level = series([DISCHARGE, DISCHARGE, DISCHARGE, CHARGE, DISCHARGE, DISCHARGE, DISCHARGE])
    assert sign_verdict([(stamp, abs(value)) for stamp, value in power], level, END, 1.0, True) is None


def test_the_newest_hours_decide_after_the_sign_turned_round() -> None:
    old = series([CHARGE, CHARGE, DISCHARGE, DISCHARGE], end=END - 4 * 3600)
    new = series([CHARGE, CHARGE, DISCHARGE, DISCHARGE], sign=-1)
    assert sign_verdict(old[0] + new[0], old[1] + new[1], END, 1.0, True) is True
    assert sign_verdict(old[0] + new[0], old[1] + new[1], END - 4 * 3600, 1.0, True) is False


def test_a_level_that_jumps_once_is_no_wrong_sign() -> None:
    power, level = series([CHARGE, CHARGE, DISCHARGE, DISCHARGE])
    jump = END - 1800  # calibrated to a higher level while it discharges
    level = [(stamp, value + 20.0 if stamp >= jump else value) for stamp, value in level]
    assert sign_verdict(power, level, END, 1.0, True) is not True


def test_a_level_calibrated_while_idle_gives_no_direction() -> None:
    """A sensor without a sign discharges three hours; in the oldest the level jumps up while the battery rests."""
    power, level = series([DISCHARGE] * 3, sign=-1)
    rest = END - 3 * 3600 + 1800
    power = [(stamp, 0.0 if rest <= stamp < rest + 1800 else value) for stamp, value in power]
    level = [(stamp, value + 20.0 if stamp >= rest + 900 else value) for stamp, value in level]
    assert sign_verdict(power, level, END, 1.0, True) is None


def unsigned(hours: list[int], sign: int = 1, positive_is_charging: bool = True, shown=abs) -> int | None:
    power, level = series(hours)
    return judge_sign([(stamp, sign * shown(value)) for stamp, value in power], level, END, 1.0, positive_is_charging)[1]


@pytest.mark.parametrize("positive_is_charging", [True, False])
@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("shown", [abs, lambda value: max(value, 0), lambda value: max(-value, 0)], ids=["always positive", "charging only", "discharging only"])
def test_a_sensor_without_a_sign_is_found(positive_is_charging: bool, sign: int, shown) -> None:
    def judged(hours: list[int]) -> int | None:
        return unsigned(hours, sign, positive_is_charging, shown)

    assert judged([DISCHARGE, CHARGE, CHARGE, DISCHARGE]) == UNSIGNED
    assert judged([CHARGE, CHARGE, DISCHARGE, REST, DISCHARGE, CHARGE]) == UNSIGNED
    assert judged([CHARGE, CHARGE, DISCHARGE, DISCHARGE]) == DOUBTED  # also what a sign that was turned round looks like
    assert judged([CHARGE, DISCHARGE, DISCHARGE, DISCHARGE]) is None  # one hour can be a level that was calibrated
    assert judged([DISCHARGE] * 5) is None


@pytest.mark.parametrize("sign", [1, -1])
def test_a_sensor_with_a_sign_is_not_called_unsigned(sign: int) -> None:
    power, level = series(DAY, sign=sign)
    assert judge_sign(power, level, END, 1.0, True)[1] == SIGNED
    jump = [(stamp, value + 20.0 if stamp >= END - 1800 else value) for stamp, value in level]
    assert judge_sign(power, jump, END, 1.0, True)[1] in (SIGNED, None)


def joined(old: list[int], new: list[int], old_shown, new_shown) -> tuple[list, list]:
    first, last = series(old, end=END - len(new) * 3600), series(new)
    return [(s, old_shown(v)) for s, v in first[0]] + [(s, new_shown(v)) for s, v in last[0]], first[1] + last[1]


def test_old_hours_with_a_sign_never_clear_a_sensor_that_lost_it() -> None:
    rows = joined([CHARGE, DISCHARGE], [CHARGE, CHARGE, DISCHARGE], float, abs)
    assert judge_sign(*rows, END, 1.0, True)[1] is None


def test_a_sign_that_was_turned_round_once_is_only_doubted() -> None:
    rows = joined([DISCHARGE, DISCHARGE], [CHARGE, CHARGE], float, lambda value: -value)
    assert judge_sign(*rows, END, 1.0, True)[1] == DOUBTED
    # the next switch-over shows that it has a sign, the wrong one: battery_sign_wrong takes over
    rows = joined([DISCHARGE, DISCHARGE], [CHARGE, CHARGE, DISCHARGE], float, lambda value: -value)
    assert judge_sign(*rows, END, 1.0, True) == (True, SIGNED)


def test_the_hours_do_not_depend_on_the_minute_of_the_check() -> None:
    rows = series([DISCHARGE, CHARGE, CHARGE, DISCHARGE])
    power = [(stamp, abs(value)) for stamp, value in rows[0]]
    for minute in (0, 17, 30, 59):
        assert judge_sign(power, rows[1], END + minute * 60, 1.0, True)[1] == UNSIGNED


def test_a_sensor_that_got_its_sign_back_is_cleared() -> None:
    rows = joined([DISCHARGE, CHARGE, CHARGE, DISCHARGE], [CHARGE, DISCHARGE], abs, float)
    assert judge_sign(*rows, END, 1.0, True)[1] == SIGNED


def test_missing_data_says_nothing() -> None:
    power, level = series(DAY, sign=-1)
    assert sign_verdict([], level, END, 1.0, True) is None
    assert sign_verdict(power, [], END, 1.0, True) is None
    assert sign_verdict([(stamp, None) for stamp, _ in power], level, END, 1.0, True) is None
    assert sign_verdict([(stamp, 0.0) for stamp, _ in power], level, END, 1.0, True) is None


# --- the repair ------------------------------------------------------------------------------------------------------


async def watcher(hass: HomeAssistant, entry: MockConfigEntry, rows: list, options: dict[str, Any] | None = None) -> HealthWatcher:  # noqa: F811
    """A started watcher; rows[0] is what the buffers hold (the test replaces it)."""
    found = HealthWatcher(
        hass, entry, PREFIX, build_config(options or MOCK_OPTIONS), CONFIGURED, lambda: set(), _da, battery_rows=lambda: rows[0]
    )
    await found.async_load()
    found.start()
    _WATCHERS.append(found)
    await hass.async_block_till_done(wait_background_tasks=True)
    return found


def rows_now(sign: int, hours: list[int] = DAY) -> tuple[list, list]:
    """Rows of a battery power whose sign is right (1) or wrong (-1) for the setting."""
    setting = 1 if build_config(MOCK_OPTIONS)["home"]["invert_powerwall_watt_flow_entity_id"] else -1
    return series(hours, end=dt_util.utcnow().timestamp() // 3600 * 3600, sign=sign * setting)


async def test_a_wrong_sign_is_a_repair_until_it_fits_again(hass: HomeAssistant, entry: MockConfigEntry, hass_storage) -> None:  # noqa: F811
    set_source_states(hass)
    rows = [rows_now(-1)]
    found = await watcher(hass, entry, rows)
    repair = issue(hass, entry, "battery_sign_wrong")
    assert found.battery_sign_wrong is True
    assert repair.translation_placeholders == {"prefix": PREFIX, "entity": BATTERY_FLOW}
    assert stored(hass_storage, entry)["battery_sign_wrong"]["entity"] == BATTERY_FLOW

    rows[0] = ([], [])  # can't be judged: nothing changes
    await hourly_check(hass)
    assert found.battery_sign_wrong is True and issue(hass, entry, "battery_sign_wrong") is not None

    rows[0] = rows_now(1)
    await hourly_check(hass)
    assert found.battery_sign_wrong is False and issue(hass, entry, "battery_sign_wrong") is None
    assert "battery_sign_wrong" not in stored(hass_storage, entry)


async def test_a_wrong_sign_is_known_from_the_start_after_a_restart(hass: HomeAssistant, entry: MockConfigEntry) -> None:  # noqa: F811
    set_source_states(hass)
    first = await watcher(hass, entry, [rows_now(-1)])
    first.stop()
    again = HealthWatcher(hass, entry, PREFIX, build_config(MOCK_OPTIONS), CONFIGURED, lambda: set(), _da)
    await again.async_load()
    assert again.battery_sign_wrong is True  # before the first check: the main fuse asks at once


async def test_a_changed_setting_ends_the_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:  # noqa: F811
    set_source_states(hass)
    first = await watcher(hass, entry, [rows_now(-1)])
    first.stop()
    key = "invert_powerwall_watt_flow_entity_id"
    turned = {**MOCK_OPTIONS, key: not build_config(MOCK_OPTIONS)["home"][key]}
    again = await watcher(hass, entry, [([], [])], turned)
    assert again.battery_sign_wrong is False and issue(hass, entry, "battery_sign_wrong") is None


async def test_a_power_without_a_sign_is_a_repair_of_its_own(hass: HomeAssistant, entry: MockConfigEntry, hass_storage) -> None:  # noqa: F811
    set_source_states(hass)
    power, level = rows_now(1, [CHARGE, CHARGE, DISCHARGE, DISCHARGE])
    rows = [([(stamp, abs(value)) for stamp, value in power], level)]
    found = await watcher(hass, entry, rows)
    assert found.battery_sign_doubted is True and issue(hass, entry, "battery_power_unsigned") is None  # the fuse first
    power, level = rows_now(1, [DISCHARGE, CHARGE, CHARGE, DISCHARGE])
    rows[0] = ([(stamp, abs(value)) for stamp, value in power], level)
    await hourly_check(hass)
    assert found.battery_sign_doubted is True and found.battery_sign_wrong is False
    assert issue(hass, entry, "battery_sign_wrong") is None
    assert issue(hass, entry, "battery_power_unsigned").translation_placeholders == {"prefix": PREFIX, "entity": BATTERY_FLOW}
    assert stored(hass_storage, entry)["battery_power_unsigned"] == {"entity": BATTERY_FLOW, "level": UNSIGNED}

    again = HealthWatcher(hass, entry, PREFIX, build_config(MOCK_OPTIONS), CONFIGURED, lambda: set(), _da)
    await again.async_load()
    assert again.battery_sign_doubted is True  # known at once after a restart
    config = build_config(MOCK_OPTIONS)
    config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"] = "sensor.another_battery"
    other = HealthWatcher(hass, entry, PREFIX, config, CONFIGURED, lambda: set(), _da)
    await other.async_load()
    assert other.battery_sign_doubted is False  # another sensor is judged from the start

    rows[0] = ([], [])
    await hourly_check(hass)
    assert found.battery_sign_doubted is True and issue(hass, entry, "battery_power_unsigned") is not None
    rows[0] = rows_now(1)
    await hourly_check(hass)
    assert found.battery_sign_doubted is False and issue(hass, entry, "battery_power_unsigned") is None
    assert "battery_power_unsigned" not in stored(hass_storage, entry)


# --- the main fuse ---------------------------------------------------------------------------------------------------


async def test_the_main_fuse_does_not_use_a_power_with_the_wrong_sign(hass: HomeAssistant) -> None:
    """A battery that discharges 3 kW and shows +3000 W would count as charging. Unknown, the first limit keeps room for the full
    discharging power instead."""
    wrong = [False]
    data = {"powerwall_action": "idle"}
    limiter = GridChargeLimiter(hass, SimpleNamespace(  # type: ignore[arg-type]
        config={
            "home": {"entity_ids": {"powerwall_watt_flow_entity_id": "sensor.b"}, "invert_powerwall_watt_flow_entity_id": True},
            "solar": {"powerwall_charging_power_limit": 11000.0, "powerwall_discharging_power": 5000.0},
            "grid": {"battery_phases": "three", "min_power": 500.0},
        },
        data=data, attributes={}, battery_sign_doubted=lambda: wrong[0],
    ))
    hass.states.async_set("sensor.b", "3000", {"unit_of_measurement": "W"})
    now = dt_util.utcnow().timestamp()

    def battery():
        return limiter.battery((25.0,) * 3, 1.0, 230.0, ("", "", ""), now, True)

    def first_limit() -> int:
        result = grid_limit.allocate([battery()], [10.0] * 3, [0.0] * 3, 1000.0, [0.0] * 3)
        return result[0][1]["power"]

    assert battery().battery_w == 3000.0
    trusted = first_limit()
    wrong[0] = True
    assert battery().battery_w is None and battery().powers == ()
    assert first_limit() <= trusted - 4990  # (rounded down to 10 W)
    data["powerwall_action"] = "grid_charging"
    limiter.state = LimitState(amps=10.0, changed_at=0.0, charging=True)
    wrong[0] = False
    assert battery().battery_w == 3000.0
    wrong[0] = True
    assert battery().battery_w is None  # nor the last number from before it was found


async def test_the_coordinator_gives_the_buffers_and_the_answer(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """The real wiring: the buffers reach the check, and its answer the limiter and the main fuse's own sensors."""
    coordinator = loaded_entry.runtime_data
    coordinator._buffers[BATTERY_FLOW], coordinator._buffers[BATTERY_LEVEL] = rows_now(-1)
    site = SimpleNamespace(hass=hass)
    now = dt_util.utcnow().timestamp()
    assert coordinator.battery_sign_doubted() is False
    assert BattMindSite._draw(site, coordinator.grid_limiter, 230.0, now) is not None  # type: ignore[arg-type]
    await coordinator.health_watcher._check_battery_sign()
    assert coordinator.battery_sign_doubted() is True
    assert BattMindSite._draw(site, coordinator.grid_limiter, 230.0, now) is None  # type: ignore[arg-type]
