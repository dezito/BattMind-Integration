"""Main fuse protection of grid charging: the limit (utils/grid_limit.py), its sensor, the battery's page and the site."""
from __future__ import annotations

import datetime
import math
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN, SIGNAL_SITE_UPDATE, SITE_DEFAULTS
from custom_components.battmind.coordinator.grid_limit import GRID_LIMIT_KEY, POWER_HOLD_SECONDS, GridChargeLimiter, GridPool, _keep, battery_charge_watt
from custom_components.battmind.flow.site import SITE_SELECTORS, site_defaults, site_errors, site_options
from custom_components.battmind.utils import grid_limit
from custom_components.battmind.utils.cjp import CJP_DOMAIN, CJP_SIGNAL_SITE_UPDATE, cjp_battery_share, cjp_cars_draw, cjp_site_options
from custom_components.battmind.utils.site import protected_site
from custom_components.battmind.utils.site import site_options as site_options_of
from custom_components.battmind.utils.grid_limit import (
    MAX_RAISE_AMPS,
    RAISE_SECONDS,
    SETTLE_SECONDS,
    FuseSettings,
    LimitState,
    next_limit,
    phase_amps,
)

from .conftest import BATTERY_FLOW, MOCK_OPTIONS, PREFIX, async_unload_and_join, form_defaults, set_source_states

V = 230.0
THREE = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0, 1, 2), max_power=11000.0, min_power=500.0, discharge_power=5000.0)
L2 = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(1,), max_power=5000.0, min_power=500.0, discharge_power=3000.0)
NO_SHARE = [0.0, 0.0, 0.0]


# --------------------------------------------------------------------------- #
# Readings
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("value", "unit", "amps"),
    [
        ("12.5", "A", 12.5),
        ("12.5", None, 12.5),  # no unit: amps, as in Cable Juice Planner
        ("-7", "A", 7.0),  # an export counts like an import
        ("2500", "mA", 2.5),
        ("2300", "W", 10.0),
        ("2.3", "kW", 10.0),
        ("-2.3", "kW", 10.0),
        ("5", "kWh", None),  # an energy sensor is no measurement
        ("5", "Wh", None),
        ("2.3", "kVA", 10.0),  # an apparent power on the phase voltage is the current itself
        ("-2300", "VA", 10.0),
        ("2300000", "mVA", 10.0),
        ("5", "var", None),  # a reactive power alone gives no current (like Cable Juice Planner)
        ("5", "kvar", None),
        ("5", "V", None),
        ("nan", "A", None),
        ("inf", "A", None),
        ("unavailable", "A", None),
        ("unknown", None, None),
    ],
)
def test_a_phase_reading_follows_cable_juice_planners_rules(value, unit, amps) -> None:
    assert phase_amps(value, unit, V) == amps


def test_the_battery_power_is_read_with_its_sign_and_unit() -> None:
    def state(value, unit="W", age=0.0):
        reported = SimpleNamespace(timestamp=lambda: 1000.0 - age)
        return SimpleNamespace(state=value, attributes={"unit_of_measurement": unit}, last_reported=reported, last_updated=reported)

    assert battery_charge_watt(state("1.5", "kW"), True, 1000.0) == 1500.0
    assert battery_charge_watt(state("1500"), False, 1000.0) == -1500.0  # positive is discharging
    assert battery_charge_watt(state("1500", "kWh"), True, 1000.0) is None
    assert battery_charge_watt(state("x"), True, 1000.0) is None
    assert battery_charge_watt(state("1500", age=grid_limit.STALE_SECONDS + 1), True, 1000.0) is None
    assert battery_charge_watt(None, True, 1000.0) is None


# --------------------------------------------------------------------------- #
# The limit outside grid charging (what the automation starts with)
# --------------------------------------------------------------------------- #


def test_the_room_is_the_smallest_slack_of_the_battery_phases() -> None:
    _state, result = next_limit(THREE, LimitState(), [10.0, 12.0, 8.0], NO_SHARE, 0.0, False, 0.0)
    # L2: 25 - 1 - 12 = 12 A on each phase = 8280 W, under the 11 kW
    assert result == {"power": 8280, "reason": "limited", "slack": 12.0}


def test_a_single_phase_battery_only_looks_at_its_own_phase() -> None:
    _state, result = next_limit(L2, LimitState(), [24.9, 5.0, None], NO_SHARE, 0.0, False, 0.0)
    assert result["power"] == 4370  # (25 - 1 - 5) A x 230 V; L1 nearly full and L3 unknown don't matter
    _state, result = next_limit(L2, LimitState(), [0.0, None, 0.0], NO_SHARE, 0.0, False, 0.0)
    assert result == {"power": 0, "reason": "no_measurement", "slack": None}


def test_never_more_than_the_charge_power() -> None:
    _state, result = next_limit(THREE, LimitState(), [0.0, 0.0, 0.0], NO_SHARE, 0.0, False, 0.0)
    assert result["power"] == 11000 and result["reason"] == "full"


def test_a_missing_phase_reading_gives_no_grid_charging() -> None:
    _state, result = next_limit(THREE, LimitState(), [1.0, None, 1.0], NO_SHARE, 0.0, False, 0.0)
    assert result["power"] == 0 and result["reason"] == "no_measurement"


def test_a_discharge_hides_load_and_an_unknown_battery_counts_its_discharge_power() -> None:
    # 3450 W out of the battery: 5 A per phase the house uses now and will draw from the grid once the battery charges
    _state, result = next_limit(THREE, LimitState(), [4.0, 4.0, 4.0], NO_SHARE, -3450.0, False, 0.0)
    assert result["power"] == round((20.0 - 5.0) * 3 * V)
    # unknown: the configured 5000 W discharge (7.25 A per phase) is taken off
    _state, result = next_limit(THREE, LimitState(), [4.0, 4.0, 4.0], NO_SHARE, None, False, 0.0)
    assert result["power"] == 13800 - 5000
    # charging from the sun is not taken off
    _state, result = next_limit(THREE, LimitState(), [4.0, 4.0, 4.0], NO_SHARE, 2000.0, False, 0.0)
    assert result["power"] == 11000


def test_below_the_minimum_the_limit_is_zero() -> None:
    _state, result = next_limit(L2, LimitState(), [0.0, 22.5, 0.0], NO_SHARE, 0.0, False, 0.0)
    assert result == {"power": 0, "reason": "below_minimum", "slack": 1.5}  # 345 W is under the 500 W


def test_cars_hand_their_current_to_the_battery_or_keep_what_they_want() -> None:
    # a car behind the battery draws 10 A per phase: the battery may take it (Cable Juice Planner then limits the car), but
    # only MAX_RAISE_AMPS of it at the start: 4 A free + 2 A
    state, result = next_limit(THREE, LimitState(), [20.0, 20.0, 20.0], [10.0, 10.0, 10.0], 0.0, True, 0.0)
    assert result["power"] == 6 * 3 * 230 and state.amps == pytest.approx(6.0)
    # then 2 A a minute while the battery takes what it got, up to all of the car's current (the car is limited meanwhile)
    readings = [22.0, 22.0, 22.0]  # the battery's 2 A more on the meter, the car not limited yet
    state, result = next_limit(THREE, state, readings, [10.0, 10.0, 10.0], 6 * 690.0, True, RAISE_SECONDS)
    assert state.amps == pytest.approx(8.0)
    # the car went down by 8 A: the battery's room stays the same, the raises go on
    state, result = next_limit(THREE, state, [16.0, 16.0, 16.0], [2.0, 2.0, 2.0], 8 * 690.0, True, 2 * RAISE_SECONDS)
    assert state.amps == pytest.approx(10.0)
    # never more of the cars' current than 2 A, also when the least charging power is more (1000 W on one phase: 4.3 A):
    # the battery waits for room
    single = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0,), max_power=5000.0, min_power=1000.0, discharge_power=3000.0)
    _state, result = next_limit(single, LimitState(), [24.0, 0.0, 0.0], [10.0, 0.0, 0.0], 0.0, True, 0.0)
    assert result["power"] == 0 and result["reason"] == "below_minimum"
    # a phase already over the fuse without the car: no start, whatever the car hands over
    _state, result = next_limit(THREE, LimitState(), [27.0, 20.0, 20.0], [10.0, 10.0, 10.0], 0.0, True, 0.0)
    assert result["power"] == 0
    # a car ahead of the battery wants 6 A more than it draws: the battery leaves it
    _state, result = next_limit(THREE, LimitState(), [10.0, 10.0, 10.0], [-6.0, -6.0, -6.0], 0.0, False, 0.0)
    assert result["power"] == 8 * 3 * 230


# --------------------------------------------------------------------------- #
# While charging from the grid
# --------------------------------------------------------------------------- #


def _charging(settings: FuseSettings, amps: float, changed_at: float = 0.0) -> LimitState:
    return LimitState(amps=amps, changed_at=changed_at, charging=True)


def test_an_overload_lowers_the_limit_at_once_and_once_per_change() -> None:
    state = _charging(THREE, 10.0)
    # the oven: 4 A over the share on L1
    state, result = next_limit(THREE, state, [28.0, 20.0, 20.0], NO_SHARE, 6900.0, True, 100.0)
    assert state.amps == pytest.approx(6.0) and result["reason"] == "limited"
    # the meter does not show it yet: no second cut for the same overload
    state, _result = next_limit(THREE, state, [28.0, 20.0, 20.0], NO_SHARE, 6900.0, True, 105.0)
    assert state.amps == pytest.approx(6.0)
    # more load comes on top within the settle time: cut by what is new
    state, _result = next_limit(THREE, state, [30.0, 20.0, 20.0], NO_SHARE, 6900.0, True, 110.0)
    assert state.amps == pytest.approx(4.0)
    # after the settle time the meter counts as it is
    state, _result = next_limit(THREE, state, [25.0, 20.0, 20.0], NO_SHARE, 2760.0, True, 110.0 + SETTLE_SECONDS)
    assert state.amps == pytest.approx(3.0)


def test_a_cut_the_battery_already_follows_is_forgotten() -> None:
    """A fast meter shows the cut at once: new load within the settle time is a new overload, not the old one."""
    state = _charging(THREE, 10.0)
    state, _result = next_limit(THREE, state, [28.0, 20.0, 20.0], NO_SHARE, 10 * 690.0, True, 100.0)
    assert state.amps == pytest.approx(6.0) and state.pending == pytest.approx(4.0)
    # the battery charges with its 6 A, and the kettle adds 2 A on L1: cut again by those 2 A
    state, _result = next_limit(THREE, state, [26.0, 16.0, 16.0], NO_SHARE, 6 * 690.0, True, 105.0)
    assert state.amps == pytest.approx(4.0)


def test_a_raise_waits_is_small_and_needs_a_battery_that_takes_what_it_got() -> None:
    state = _charging(THREE, 5.0, changed_at=0.0)
    readings = [10.0, 10.0, 10.0]  # 14 A slack
    taking = 5.0 * 690.0
    state, _result = next_limit(THREE, state, readings, NO_SHARE, taking, True, RAISE_SECONDS - 1)
    assert state.amps == 5.0  # too soon
    state, _result = next_limit(THREE, state, readings, NO_SHARE, 1000.0, True, RAISE_SECONDS)
    assert state.amps == 5.0  # the battery takes less than it got (the sun, full, a taper): no creeping up
    state, _result = next_limit(THREE, state, readings, NO_SHARE, None, True, RAISE_SECONDS)
    assert state.amps == 5.0  # unknown battery power: no raise either
    state, _result = next_limit(THREE, state, readings, NO_SHARE, taking * 0.95, True, RAISE_SECONDS)
    assert state.amps == 5.0 + MAX_RAISE_AMPS  # a DC sensor shows a little less than the AC side
    state, _result = next_limit(THREE, state, readings, NO_SHARE, 7.0 * 690.0, True, RAISE_SECONDS + 1)
    assert state.amps == 5.0 + MAX_RAISE_AMPS  # the next raise waits again


def test_a_small_slack_moves_nothing() -> None:
    state = _charging(THREE, 5.0)
    state, _result = next_limit(THREE, state, [23.8, 23.8, 23.8], NO_SHARE, 3450.0, True, 1000.0)
    assert state.amps == 5.0


def test_grid_charging_below_the_minimum_waits_before_it_starts_again() -> None:
    state = _charging(L2, 10.0)
    state, result = next_limit(L2, state, [0.0, 33.0, 0.0], NO_SHARE, 2300.0, True, 100.0)
    assert result["power"] == 0 and result["reason"] == "below_minimum"  # 1 A left
    # the battery stopped, the room is back: not before RAISE_SECONDS
    state, result = next_limit(L2, state, [0.0, 12.0, 0.0], NO_SHARE, 0.0, True, 130.0)
    assert result["power"] == 0
    state, result = next_limit(L2, state, [0.0, 12.0, 0.0], NO_SHARE, 0.0, True, 100.0 + RAISE_SECONDS)
    assert result["power"] == 12 * 230 and result["reason"] == "limited"


def test_the_battery_and_the_house_stay_within_the_fuse() -> None:
    """A battery that follows the limit, a house whose load jumps: after each settle no phase is over the fuse - margin."""
    settings = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0, 1, 2), max_power=11000.0, min_power=500.0, discharge_power=5000.0)
    state = LimitState()
    battery_amps = 0.0
    house = [6.0, 6.0, 6.0]
    worst_after_settle = 0.0
    last_change = 0.0
    for second in range(0, 1800, 5):
        if second == 600:
            house = [18.0, 9.0, 6.0]  # the oven on L1
            last_change = second
        if second == 1200:
            house = [6.0, 6.0, 6.0]
            last_change = second
        readings = [h + battery_amps for h in house]
        if second - last_change > SETTLE_SECONDS + 10:
            worst_after_settle = max(worst_after_settle, max(readings))
        state, result = next_limit(settings, state, readings, NO_SHARE, battery_amps * 690.0, True, float(second))
        battery_amps = result["power"] / 690.0  # the inverter follows within the next 5 s
    assert worst_after_settle <= 24.0 + 0.01
    assert result["power"] == 11000  # back at the full power once the oven is off


# --------------------------------------------------------------------------- #
# Several batteries behind one main fuse (allocate)
# --------------------------------------------------------------------------- #

SMALL = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0, 1, 2), max_power=5000.0, min_power=500.0, discharge_power=3000.0)
L1 = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0,), max_power=5000.0, min_power=500.0, discharge_power=3000.0)


@pytest.mark.parametrize(
    ("settings", "state", "readings", "share", "battery_w", "grid_charging", "now"),
    [
        (THREE, LimitState(), [10.0, 12.0, 8.0], NO_SHARE, 0.0, False, 0.0),
        (THREE, LimitState(), [20.0, 20.0, 20.0], [10.0, 10.0, 10.0], 0.0, True, 0.0),
        (THREE, LimitState(), [4.0, 4.0, 4.0], NO_SHARE, None, True, 0.0),
        (THREE, LimitState(amps=10.0, changed_at=0.0, charging=True), [28.0, 20.0, 20.0], NO_SHARE, 6900.0, True, 100.0),
        (THREE, LimitState(amps=10.0, changed_at=0.0, charging=True), [14.0, 14.0, 14.0], [2.0, 2.0, 2.0], 6900.0, True, RAISE_SECONDS),
        (L2, LimitState(), [24.9, 5.0, None], NO_SHARE, 0.0, False, 0.0),
        (L2, LimitState(), [24.9, 5.0, None], NO_SHARE, 0.0, True, 0.0),  # a start with no reading on a phase it is not on
        (L2, LimitState(), [0.0, 22.5, 0.0], NO_SHARE, 0.0, True, 0.0),
    ],
)
def test_one_battery_is_next_limit_itself(settings, state, readings, share, battery_w, grid_charging, now) -> None:
    alone = grid_limit.allocate([grid_limit.Battery(settings, state, battery_w, grid_charging)], readings, share, now)
    assert alone == [next_limit(settings, state, readings, share, battery_w, grid_charging, now)]


def test_a_cut_below_the_least_power_keeps_what_may_not_show_yet() -> None:
    # cut from 10 A to 1 A 5 s ago (9 A may not show yet), now below its least power: it waits, the 9 A still count
    cut = LimitState(amps=1.0, changed_at=95.0, pending=9.0, charging=True)
    state, _result = next_limit(L2, cut, [24.0, 20.0, 5.0], NO_SHARE, 0.0, True, 100.0)
    assert state.amps <= 1.0 and state.changed_at == 95.0 and state.pending == pytest.approx(9.0)
    # after SETTLE_SECONDS it is forgotten
    state, _result = next_limit(L2, cut, [24.0, 20.0, 5.0], NO_SHARE, 0.0, True, 95.0 + grid_limit.SETTLE_SECONDS)
    assert state.pending == 0.0


@pytest.mark.parametrize(
    ("pending", "power_age", "start"),
    [
        (9.0, 10.0, 3.0),  # its power number is from before the cut: the 9 A may still come, the start gets less
        (0.0, 10.0, 6.0),  # nothing taken off: the room on L2 (24 - 12) is split
        (9.0, 1.0, 6.0),  # a power number after the cut shows it follows: the 9 A are forgotten
    ],
)
def test_a_waiting_cut_keeps_another_battery_from_starting_into_it(pending, power_age, start) -> None:
    # the first battery was cut from 10 A to 1 A 5 s ago and waits below its least power; the second starts on its phase
    waiting = LimitState(amps=1.0, changed_at=95.0, pending=pending, charging=True)
    results = grid_limit.allocate(
        [grid_limit.Battery(L2, waiting, 0.0, True, power_age=power_age), grid_limit.Battery(L2, LimitState(), 0.0, True)],
        [3.0, 12.0, 3.0], NO_SHARE, 100.0,
    )
    first, second = results
    assert first[0].amps == pytest.approx(1.0) and first[0].pending == pytest.approx(pending)
    assert second[0].amps == pytest.approx(start)


def test_a_start_beside_a_battery_above_its_part_needs_readings_only_on_its_own_phases() -> None:
    # the first battery on L2 holds 20 A and takes them (the house 5 A): it is cut to its part of 19 A, the second waits
    # until the meter shows the cut. No reading on L3 changes nothing.
    held = LimitState(amps=20.0, changed_at=0.0, charging=True)
    batteries = [grid_limit.Battery(L2, held, 20.0 * V, True), grid_limit.Battery(L2, LimitState(), 0.0, True)]
    without_l3 = grid_limit.allocate(batteries, [3.0, 25.0, None], NO_SHARE, 100.0)
    assert without_l3 == grid_limit.allocate(batteries, [3.0, 25.0, 3.0], NO_SHARE, 100.0)
    (first, _first_result), (second, second_result) = without_l3
    assert first.amps == pytest.approx(9.5) and first.pending == pytest.approx(10.5)
    assert second.amps == 0.0 and second_result["reason"] == "below_minimum"


def test_a_start_needs_readings_only_on_its_own_phases() -> None:
    # L3 has no reading: the battery on L2 starts with its room there, the one on L1 keeps its limit (and may raise it)
    charging = LimitState(amps=10.0, changed_at=0.0, charging=True)
    results = grid_limit.allocate(
        [grid_limit.Battery(L1, charging, 10.0 * V, True), grid_limit.Battery(L2, LimitState(), 0.0, True)],
        [14.0, 5.0, None], NO_SHARE, 60.0,
    )
    first, second = _amps(results)
    # L1 raises 2 A after RAISE_SECONDS; L2 gets 25 - 1 - 5 = 19 A
    assert first == pytest.approx(12.0)
    assert second == pytest.approx(19.0)


def _amps(results) -> list[float]:
    return [state.amps for state, _result in results]


def test_two_batteries_that_start_together_share_the_room_by_their_charge_power() -> None:
    batteries = [grid_limit.Battery(THREE, LimitState(), 0.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)]
    results = grid_limit.allocate(batteries, [4.0, 4.0, 4.0], NO_SHARE, 0.0)
    big, small = _amps(results)
    # 20 A free per phase, split 11 kW : 5 kW
    assert big + small == pytest.approx(20.0)
    assert big / small == pytest.approx(11000.0 / 5000.0)
    assert [result["reason"] for _state, result in results] == ["limited", "limited"]


def test_a_battery_that_starts_while_another_charges_gets_its_part() -> None:
    charging = LimitState(amps=10.0, changed_at=0.0, charging=True)
    # the first one takes its 10 A (on the meter): together they have 25 - 1 - 14 + 10 = 20 A, split 11 kW : 5 kW
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, charging, 6900.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)], [14.0, 14.0, 14.0], NO_SHARE, 10.0
    )
    assert _amps(results) == pytest.approx([10.0, 20.0 * 5000.0 / 16000.0])
    # it was given 10 A and takes nothing yet: those 10 A are its, not the second battery's
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, charging, 0.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)], [4.0, 4.0, 4.0], NO_SHARE, 10.0
    )
    # its 10 A count as taken (they may show any moment): the second gets the 10 A left
    assert _amps(results) == pytest.approx([10.0, 5000.0 / 690.0])
    # its power is unknown: the meter may hide its whole discharge (5000 W, 7.25 A): together they get at most what is
    # left then, 25 - 1 - (14 + 7.25): the first is cut to its part of it. Until its power shows it follows the cut it may
    # still take its 10 A: the second starts with nothing yet (it does not wait: the room shows later)
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, charging, None, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)], [14.0, 14.0, 14.0], NO_SHARE, 10.0
    )
    left = 25.0 - 1.0 - 14.0 - 5000.0 / 690.0
    assert _amps(results) == pytest.approx([left * 11000.0 / 16000.0, 0.0])
    assert results[1][0].charging is False  # no wait of a battery that fell below its least power


def _simulate(batteries, other_load, ticks, *, follows=None, share=NO_SHARE, tick_seconds=RAISE_SECONDS, ages=None, sensor_lag=0):
    """Ticks tick_seconds apart (RAISE_SECONDS); each battery takes its last limit (or ``follows[i](limit)``), the meter shows the house's
    other load plus what the batteries take, less the cars' share (ages: how old its reading is, as allocate gets them; a
    meter that shows a change the next tick is a fast one). The batteries' power sensors show what they took sensor_lag
    ticks ago (0 W before). Returns the limits per tick and the highest meter."""
    follows = follows or [lambda amps: amps] * len(batteries)
    history, highest, taken = [], 0.0, []
    for tick in range(ticks):
        draws = [follows[index](float(battery.state.amps or 0.0)) for index, battery in enumerate(batteries)]
        taken.append(draws)
        shown = taken[-1 - sensor_lag] if len(taken) > sensor_lag else [0.0] * len(batteries)
        meter = other_load + sum(draws) - share[0]
        highest = max(highest, meter)
        now = tick * tick_seconds
        batteries = [
            grid_limit.Battery(
                battery.settings, battery.state, shown[index] * battery.settings.watts_per_amp(), True,
                power_age=(sensor_lag * tick_seconds if sensor_lag else None),
            )
            for index, battery in enumerate(batteries)
        ]
        results = grid_limit.allocate(batteries, [meter, meter, meter], share, now, ages)
        batteries = [grid_limit.Battery(battery.settings, state, battery.battery_w, True) for battery, (state, _result) in zip(batteries, results)]
        history.append(_amps(results))
    return history, highest


def test_a_battery_that_started_first_gives_the_later_one_its_part() -> None:
    first = LimitState(amps=11000.0 / 690.0, changed_at=0.0, charging=True)
    history, highest = _simulate(
        [grid_limit.Battery(THREE, first, 11000.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)], 4.0, 8
    )
    # 20 A for the two: the first is cut to its part at once, the second rises in steps to its part (less the deadband)
    assert history[0][0] == pytest.approx(20.0 * 11000.0 / 16000.0)
    assert history[-1][0] == pytest.approx(20.0 * 11000.0 / 16000.0)
    assert history[-1][1] == pytest.approx(20.0 * 5000.0 / 16000.0 - grid_limit.DEADBAND_AMPS)
    assert highest <= 24.0 + 1e-9


def test_a_battery_that_does_not_use_its_limit_gives_the_room_back() -> None:
    # the big battery is nearly full and takes 3 A of its 13.75 A; the small one wants its 7.25 A
    big = LimitState(amps=13.75, changed_at=0.0, charging=True)
    small = LimitState(amps=6.25, changed_at=0.0, charging=True)
    history, highest = _simulate(
        [grid_limit.Battery(THREE, big, 3.0 * 690.0, True), grid_limit.Battery(SMALL, small, 6.25 * 690.0, True)],
        4.0,
        6,
        follows=[lambda amps: min(amps, 3.0), lambda amps: amps],
    )
    # the first tick is RAISE_SECONDS after its last change: it gives back all but a little over what it takes
    assert history[0][0] == pytest.approx(13.75)
    assert history[1][0] == pytest.approx(3.0 / grid_limit.USED_SHARE + 2 * grid_limit.DEADBAND_AMPS)
    assert history[-1][1] == pytest.approx(5000.0 / 690.0)
    assert highest <= 24.0 + 1e-9


def test_an_unknown_power_holds_the_room_of_the_other_batteries() -> None:
    # the second battery's power is unknown: all it was given and its discharge power count, the first can't raise into it
    charging = LimitState(amps=10.0, changed_at=0.0, charging=True)
    unknown = LimitState(amps=5.0, changed_at=0.0, charging=True)
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, charging, 6900.0, True), grid_limit.Battery(SMALL, unknown, None, True)],
        [16.0, 16.0, 16.0],
        NO_SHARE,
        RAISE_SECONDS,
    )
    # the meter's 16 A hold the first one's 10 A: with the second's 5 A (given, not shown) and 3000 W / 690 (it may
    # discharge) the first is cut so that all of it fits the 24 A, not raised
    assert results[0][0].amps == pytest.approx(10.0 + 24.0 - 16.0 - 5.0 - 3000.0 / 690.0)


def test_another_batterys_discharge_is_load_the_meter_hides() -> None:
    # the small battery puts 3 A per phase into the house: once it stops, the meter shows them
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, LimitState(), 0.0, True), grid_limit.Battery(SMALL, LimitState(), -3 * 690.0, False)], [8.0, 8.0, 8.0], NO_SHARE, 0.0
    )
    assert results[0][1]["power"] == 13 * 690  # 25 - 1 - 8 - 3
    alone = grid_limit.allocate([grid_limit.Battery(THREE, LimitState(), 0.0, True)], [8.0, 8.0, 8.0], NO_SHARE, 0.0)
    assert alone[0][1]["power"] == 11000


def test_a_single_phase_and_a_three_phase_battery_share_their_common_phase() -> None:
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, LimitState(), 0.0, True), grid_limit.Battery(L1, LimitState(), 0.0, True)], [4.0, 4.0, 4.0], NO_SHARE, 0.0
    )
    three, single = _amps(results)
    weights = (11000.0 / 690.0, 5000.0 / 230.0)
    assert single == pytest.approx(20.0 * weights[1] / sum(weights))
    assert three == pytest.approx(20.0 * weights[0] / sum(weights))  # L1 limits it, L2 and L3 would give 20 A
    assert three + single == pytest.approx(20.0)


def test_the_cars_current_is_split_and_taken_by_at_most_one_step_together() -> None:
    # cars behind the batteries draw 10 A per phase; 4 A are free: together the batteries take the 4 A and 2 A of the cars
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, LimitState(), 0.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)], [20.0, 20.0, 20.0], [10.0, 10.0, 10.0], 0.0
    )
    assert 4.0 < sum(_amps(results)) <= 4.0 + MAX_RAISE_AMPS + 1e-9
    # the first takes the free 4 A and its part of the step; once Cable Juice Planner has limited the cars (the meter at
    # 24 A again, SETTLE_SECONDS later), the step is the starting battery's alone: it starts with 2 A of the cars' current,
    # the first does not raise meanwhile
    first = results[0][0]
    again = grid_limit.allocate(
        [grid_limit.Battery(THREE, first, first.amps * 690.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        [24.0, 24.0, 24.0],
        [10.0 - (first.amps - 4.0)] * 3,
        SETTLE_SECONDS,
    )
    assert _amps(again) == pytest.approx([first.amps, MAX_RAISE_AMPS])
    assert again[1][1]["power"] == int(MAX_RAISE_AMPS * 690 // 10 * 10)


def test_raises_of_several_batteries_add_one_step_together() -> None:
    def charging(settings, amps):
        return grid_limit.Battery(settings, LimitState(amps=amps, changed_at=0.0, charging=True), amps * 690.0, True)

    results = grid_limit.allocate([charging(THREE, 5.0), charging(SMALL, 5.0)], [14.0, 14.0, 14.0], NO_SHARE, RAISE_SECONDS)
    assert sum(_amps(results)) - 10.0 == pytest.approx(MAX_RAISE_AMPS)


def test_a_share_below_the_least_power_lets_the_smaller_battery_wait() -> None:
    # 1.5 A free per phase (1035 W): split, the small battery would get 324 W, under its 500 W
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, LimitState(), 0.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)], [22.5, 22.5, 22.5], NO_SHARE, 0.0
    )
    assert results[0][1]["power"] == 1030  # all of the 1.5 A, rounded down to 10 W
    assert results[1][1]["power"] == 0 and results[1][1]["reason"] == "below_minimum"


def test_an_overload_cuts_every_battery_on_the_phase() -> None:
    # safe rather than exact: each cuts by all of the overload, the raises bring the rest back
    def charging(settings, amps):
        return grid_limit.Battery(settings, LimitState(amps=amps, changed_at=0.0, charging=True), amps * 690.0, True)

    results = grid_limit.allocate([charging(THREE, 10.0), charging(SMALL, 5.0)], [27.0, 19.0, 19.0], NO_SHARE, 100.0)
    assert _amps(results) == pytest.approx([7.0, 2.0])


def test_a_start_counts_as_taken_until_the_meter_shows_it() -> None:
    """The battery's own power sensor may report its start before the main meter does: the room it took is not given again."""
    # the house takes 16 A per phase; the first starts with the 8 A left
    started = grid_limit.allocate(
        [grid_limit.Battery(THREE, LimitState(), 0.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, False)], [16.0, 16.0, 16.0], NO_SHARE, 0.0
    )
    first = started[0][0]
    assert first.amps == pytest.approx(8.0) and first.raised == pytest.approx(8.0)
    # 6 s later its power sensor shows the 8 A, the meter (read 6 s ago) does not. The second starts: no room is left for
    # it, it waits (the first keeps its 8 A, they are not given twice)
    later = grid_limit.allocate(
        [grid_limit.Battery(THREE, first, 8.0 * 690.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        [16.0, 16.0, 16.0],
        NO_SHARE,
        6.0,
        ages=[6.0, 6.0, 6.0],
    )
    assert later[0][0].amps == pytest.approx(8.0) and later[1][1]["power"] == 0
    # a reading taken SETTLE_SECONDS after the start shows it: the meter's room is the room
    shown = grid_limit.allocate(
        [grid_limit.Battery(THREE, first, 8.0 * 690.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        [16.0, 16.0, 16.0],
        NO_SHARE,
        30.0,
        ages=[5.0, 5.0, 5.0],
    )
    assert shown[0][0].raised == 0.0
    # 8 A free on the meter, 16 A for the two: the second starts with its part (16 × 5/16), the first may rise to its own
    assert _amps(shown) == pytest.approx([8.0, 5.0])
    # without the times of the readings: SETTLE_SECONDS after the start
    assert grid_limit.allocate(
        [grid_limit.Battery(THREE, first, 8.0 * 690.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)], [16.0, 16.0, 16.0], NO_SHARE, 6.0
    )[1][1]["power"] == 0


def test_raises_a_slow_meter_has_not_shown_do_not_stack() -> None:
    # both take their 5 A; the first raised by 1 A 10 s ago (its sensor shows it, the meter read before that does not)
    first = LimitState(amps=6.0, changed_at=50.0, charging=True, raised=1.0, seen=5.0, since=50.0)
    second = LimitState(amps=5.0, changed_at=0.0, charging=True)
    results = grid_limit.allocate(
        [grid_limit.Battery(SMALL, second, 5.0 * 690.0, True), grid_limit.Battery(SMALL, first, 6.0 * 690.0, True)],
        [22.5, 22.5, 22.5],
        NO_SHARE,
        RAISE_SECONDS,
        ages=[15.0, 15.0, 15.0],
    )
    # 1.5 A free on the meter, 1 A of it the first one's raise: the second raises by at most the 0.5 A left (less the deadband)
    assert sum(_amps(results)) <= 5.0 + 6.0 + 0.5 + 1e-9


def test_a_fast_meter_that_shows_a_joint_start_keeps_the_limits() -> None:
    # the meter shows the batteries' draws 8 s after a change (read 2 s ago, ticks every 10 s): what it shows is not
    # counted again
    history, highest = _simulate(
        [grid_limit.Battery(THREE, LimitState(), 0.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        4.0,
        30,
        tick_seconds=10.0,
        ages=[2.0, 2.0, 2.0],
    )
    parts = [20.0 * 11000.0 / 16000.0, 20.0 * 5000.0 / 16000.0]
    assert all(limits == pytest.approx(parts) for limits in history)
    assert highest <= 24.0 + 1e-9


def test_a_fast_meter_that_shows_a_start_beside_a_charging_battery_keeps_its_part() -> None:
    # the small one charges alone with all it can (7.25 A, the house 8.75 A); the big one starts
    small = LimitState(amps=5000.0 / 690.0, changed_at=-600.0, charging=True)
    history, highest = _simulate(
        [grid_limit.Battery(SMALL, small, 5000.0, True), grid_limit.Battery(THREE, LimitState(), 0.0, True)],
        8.75,
        40,
        tick_seconds=10.0,
        ages=[2.0, 2.0, 2.0],
    )
    room = 24.0 - 8.75
    parts = [room * 5000.0 / 16000.0, room * 11000.0 / 16000.0]
    # the small one is cut to its part once and keeps it, the big one rises to its part
    assert all(limits[0] >= parts[0] - grid_limit.DEADBAND_AMPS - 1e-9 for limits in history)
    assert history[-1][0] == pytest.approx(parts[0], abs=grid_limit.DEADBAND_AMPS)
    assert history[-1][1] == pytest.approx(parts[1], abs=grid_limit.DEADBAND_AMPS)
    assert highest <= 24.0 + 1e-9


@pytest.mark.parametrize("sensor_lag", [2, 3, 6])
def test_a_fast_meter_and_slow_power_sensors_keep_the_limits_of_a_joint_start(sensor_lag) -> None:
    # the meter shows the start at the next tick, the batteries' power sensors 20, 30 or 60 s later
    history, highest = _simulate(
        [grid_limit.Battery(THREE, LimitState(), 0.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        4.0,
        30,
        tick_seconds=10.0,
        ages=[2.0, 2.0, 2.0],
        sensor_lag=sensor_lag,
    )
    parts = [20.0 * 11000.0 / 16000.0, 20.0 * 5000.0 / 16000.0]
    assert all(limits == pytest.approx(parts) for limits in history)
    assert highest <= 24.0 + 1e-9


def test_a_three_phase_battery_that_starts_beside_a_single_phase_one_at_the_fuse_gets_its_part() -> None:
    # the single-phase battery takes 18 A on L1, where the meter is at the fuse; L2 and L3 are nearly free
    single = LimitState(amps=18.0, changed_at=0.0, charging=True)
    first = grid_limit.allocate(
        [grid_limit.Battery(L1, single, 18.0 * 230.0, True), grid_limit.Battery(THREE, LimitState(), 0.0, True)],
        [24.0, 3.0, 3.0], NO_SHARE, RAISE_SECONDS,
    )
    weights = (5000.0 / 230.0, 11000.0 / 690.0)
    parts = [18.0 * weights[0] / sum(weights), 18.0 * weights[1] / sum(weights)]
    assert first[0][0].amps == pytest.approx(parts[0])  # it gives way
    # the next reading shows the room: the three-phase one starts with its part
    shown = 24.0 - (18.0 - parts[0])
    later = grid_limit.allocate(
        [grid_limit.Battery(L1, first[0][0], parts[0] * 230.0, True), grid_limit.Battery(THREE, first[1][0], 0.0, True)],
        [shown, 3.0, 3.0], NO_SHARE, RAISE_SECONDS + 10.0,
    )
    assert _amps(later) == pytest.approx(parts)


def test_a_cut_frees_the_room_only_when_a_power_number_after_it_shows_it_follows() -> None:
    # cut from 13.75 A to 7.67 A at 10 s while it took 6 A: until a power number taken after the cut, it may take 13.75 A
    cut = LimitState(amps=7.67, changed_at=10.0, pending=13.75 - 7.67, charging=True)
    before = grid_limit.Battery(THREE, cut, 6.0 * 690.0, True, power_age=2.0)
    assert grid_limit._unused(before, cut, 10.0) == pytest.approx(13.75 - 6.0)
    after = grid_limit.Battery(THREE, cut, 6.0 * 690.0, True, power_age=0.5)
    assert grid_limit._unused(after, cut, 11.0) == pytest.approx(7.67 - 6.0)


def test_a_battery_that_starts_beside_one_at_the_fuse_gets_its_part() -> None:
    # the big one charges with 10 A, the meter is at the fuse (24 A); the small one starts: the big one gives way to its
    # part, the small one starts once the meter shows the room
    big = LimitState(amps=10.0, changed_at=-RAISE_SECONDS, charging=True)
    history, highest = _simulate(
        [grid_limit.Battery(THREE, big, 6900.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        14.0,
        6,
        tick_seconds=10.0,
        ages=[2.0, 2.0, 2.0],
    )
    parts = [10.0 * 11000.0 / 16000.0, 10.0 * 5000.0 / 16000.0]
    assert history[0][0] == pytest.approx(parts[0])
    assert history[1] == pytest.approx(parts)
    assert history[-1] == pytest.approx(parts)
    assert highest <= 24.0 + 1e-9


def test_a_start_the_meter_does_not_show_counts_also_when_the_power_sensor_shows_none_of_it() -> None:
    # the big one started with 8 A (a slow meter shows the house's 16 A), its power sensor still shows 0 W; it is cut to 0
    big = LimitState(amps=8.0, changed_at=0.0, charging=True, raised=8.0, since=0.0)
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, big, 0.0, False), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        [16.0, 16.0, 16.0], NO_SHARE, 5.0, ages=[5.0, 5.0, 5.0],
    )
    assert results[0][0].raised == pytest.approx(8.0) and results[1][1]["power"] == 0


def test_a_start_the_meter_does_not_show_counts_after_the_battery_stops_until_it_shows() -> None:
    # the big one started with the 5 A left 6 s ago (a slow meter still shows the house's 19 A); its action ends: it is
    # given no grid charging, but takes its 5 A until its inverter follows
    big = LimitState(amps=5.0, changed_at=0.0, charging=True, raised=5.0, since=0.0)
    stopped = grid_limit.allocate(
        [grid_limit.Battery(THREE, big, 5.0 * 690.0, False), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        [19.0, 19.0, 19.0], NO_SHARE, 6.0, ages=[6.0, 6.0, 6.0],
    )
    assert stopped[1][1]["power"] == 0
    assert (stopped[0][0].raised, stopped[0][0].since) == (pytest.approx(5.0), 0.0)
    # the next reading, still without it: a battery that starts now gets none of it yet
    later = grid_limit.allocate(
        [grid_limit.Battery(THREE, stopped[0][0], 5.0 * 690.0, False), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        [19.0, 19.0, 19.0], NO_SHARE, 12.0, ages=[12.0, 12.0, 12.0],
    )
    assert later[1][1]["power"] == 0
    # a reading taken SETTLE_SECONDS after its start shows what it takes (it stopped): the room is free again
    shown = grid_limit.allocate(
        [grid_limit.Battery(THREE, later[0][0], 0.0, False), grid_limit.Battery(SMALL, LimitState(), 0.0, True)],
        [19.0, 19.0, 19.0], NO_SHARE, SETTLE_SECONDS + 1.0, ages=[0.5, 0.5, 0.5],
    )
    assert shown[1][0].amps == pytest.approx(5.0)


def test_a_full_single_phase_battery_keeps_its_least_power_and_does_not_flap() -> None:
    # the single-phase battery is full (takes nothing) next to the big one: it keeps its least power (500 W, 2.17 A) of
    # the room, the big one gets the rest; nothing switches on and off
    history, highest = _simulate(
        [
            grid_limit.Battery(L1, LimitState(amps=5000.0 / 230.0, changed_at=-RAISE_SECONDS, charging=True), 0.0, True),
            grid_limit.Battery(THREE, LimitState(amps=10.0, changed_at=-RAISE_SECONDS, charging=True), 6900.0, True),
        ],
        4.0,
        40,
        follows=[lambda amps: 0.0, lambda amps: amps],
        tick_seconds=10.0,
    )
    least = 500.0 / 230.0
    assert all(limits[0] >= least - 1e-9 for limits in history)
    assert history[-1][0] == pytest.approx(least)
    assert history[-1][1] == pytest.approx(THREE.max_amps(), abs=grid_limit.DEADBAND_AMPS)  # all it can take
    assert highest <= 24.0 + 1e-9


def test_a_battery_that_cannot_reach_its_least_power_does_not_stop_the_others_raises() -> None:
    # the big one charges with its part, 8 A; the cars behind the batteries hand over 10 A per phase, the meter is at 24 A.
    # The single-phase battery would start with the step of the cars' current, 2 A (460 W), below its 500 W, and nothing
    # is given back to it: it waits, and the big one takes the step
    charging = LimitState(amps=8.0, changed_at=0.0, charging=True)
    results = grid_limit.allocate(
        [grid_limit.Battery(THREE, charging, 8.0 * 690.0, True), grid_limit.Battery(L1, LimitState(), 0.0, True)],
        [24.0, 24.0, 24.0], [10.0, 10.0, 10.0], RAISE_SECONDS,
    )
    assert results[1][1]["power"] == 0
    assert results[0][0].amps == pytest.approx(8.0 + MAX_RAISE_AMPS)


def test_a_battery_that_starts_beside_one_above_its_part_starts_once_the_room_shows() -> None:
    # the big one charges with 10 A, above its part with the single-phase one (8.46 A of 20 A on L1): it is cut to it, and
    # the single-phase one starts at the next reading with the room it gave back and the step
    charging = LimitState(amps=10.0, changed_at=0.0, charging=True)
    first = grid_limit.allocate(
        [grid_limit.Battery(THREE, charging, 6900.0, True), grid_limit.Battery(L1, LimitState(), 0.0, True)],
        [24.0, 24.0, 24.0], [10.0, 10.0, 10.0], RAISE_SECONDS,
    )
    part = 20.0 * (11000.0 / 690.0) / (11000.0 / 690.0 + 5000.0 / 230.0)
    assert first[0][0].amps == pytest.approx(part) and first[1][1]["power"] == 0
    shown = 24.0 - (10.0 - part)
    later = grid_limit.allocate(
        [grid_limit.Battery(THREE, first[0][0], part * 690.0, True), grid_limit.Battery(L1, first[1][0], 0.0, True)],
        [shown, shown, shown], [10.0, 10.0, 10.0], RAISE_SECONDS + 10.0,
    )
    assert later[1][0].amps == pytest.approx(10.0 - part + MAX_RAISE_AMPS)
    assert later[1][1]["power"] >= 500


def test_a_battery_that_tapers_above_4_a_gives_its_room_back_without_flapping() -> None:
    # the big battery takes 6 A of what it is given (nearly full); ticks every 10 s, as the pool runs
    big = LimitState(amps=13.75, changed_at=-RAISE_SECONDS, charging=True)
    small = LimitState(amps=6.25, changed_at=-RAISE_SECONDS, charging=True)
    history, highest = _simulate(
        [grid_limit.Battery(THREE, big, 6.0 * 690.0, True), grid_limit.Battery(SMALL, small, 6.25 * 690.0, True)],
        4.0,
        40,
        follows=[lambda amps: min(amps, 6.0), lambda amps: amps],
        tick_seconds=10.0,
    )
    reduced = 6.0 / grid_limit.USED_SHARE + 2 * grid_limit.DEADBAND_AMPS
    assert history[0][0] == pytest.approx(reduced)
    assert all(limits[0] == pytest.approx(reduced) for limits in history)  # never back up
    assert history[-1][1] == pytest.approx(5000.0 / 690.0)  # the small one gets all it can take
    assert all(later[1] >= earlier[1] for earlier, later in zip(history, history[1:]))  # and never down again
    assert highest <= 24.0 + 1e-9


def test_a_limit_at_its_part_does_not_follow_every_small_change_of_the_house() -> None:
    def charging(settings, amps):
        return grid_limit.Battery(settings, LimitState(amps=amps, changed_at=0.0, charging=True), amps * 690.0, True)

    # 0.1 A more in the house moves the big one's part 0.07 A under its limit: within the deadband, it keeps it
    results = grid_limit.allocate([charging(THREE, 13.9), charging(SMALL, 6.3)], [24.0, 24.0, 24.0], NO_SHARE, RAISE_SECONDS)
    assert _amps(results) == pytest.approx([13.9, 6.3])


def test_the_battery_that_needs_the_most_current_for_its_least_power_waits() -> None:
    # 1.5 A free: the big one needs 3000 W (4.35 A) to charge at all, the small one 500 W: the big one waits
    big = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0, 1, 2), max_power=11000.0, min_power=3000.0, discharge_power=5000.0)
    results = grid_limit.allocate(
        [grid_limit.Battery(big, LimitState(), 0.0, True), grid_limit.Battery(SMALL, LimitState(), 0.0, True)], [22.5, 22.5, 22.5], NO_SHARE, 0.0
    )
    assert results[0][1]["power"] == 0 and results[1][1]["power"] == 1030


# --------------------------------------------------------------------------- #
# The battery's page and the site (the main fuse)
# --------------------------------------------------------------------------- #

SITE_PHASES = {f"phase_l{i}_entity_id": f"sensor.site_l{i}" for i in (1, 2, 3)}


def test_the_site_needs_a_sensor_on_every_phase_and_a_fuse_above_the_margin() -> None:
    options = site_options({**SITE_DEFAULTS, "phase_l2_entity_id": "sensor.l2", "fuse_l3": 1.0})
    assert site_errors(options) == {
        "phase_l1_entity_id": "phase_sensor_required",
        "phase_l3_entity_id": "phase_sensor_required",
        "fuse_l3": "fuse_below_margin",
    }
    assert site_errors({**options, "fuse_protection": False}) == {}  # nothing is limited: nothing to check
    assert site_errors(site_options({**SITE_DEFAULTS, **SITE_PHASES})) == {}


def test_the_site_has_the_fields_and_ranges_of_cable_juice_planners_grid_connection() -> None:
    config = SITE_SELECTORS["margin"].config
    assert (config["min"], config["max"], config["step"], config["unit_of_measurement"]) == (0, 20, 0.5, "A")
    assert SITE_SELECTORS["fuse_l1"].config["min"] == 6 and SITE_SELECTORS["voltage"].config["max"] == 480
    assert set(SITE_DEFAULTS) == {
        "fuse_protection", "fuse_l1", "fuse_l2", "fuse_l3", "margin", "voltage",
        "phase_l1_entity_id", "phase_l2_entity_id", "phase_l3_entity_id", "home_battery_priority",
        "grid_available_entity_id", "offgrid_limit",
    }


async def test_the_island_fields_of_cable_juice_planners_grid_connection_fill_a_new_site(hass: HomeAssistant) -> None:
    _cjp_site(hass, grid_available_entity_id="binary_sensor.cjp_grid", offgrid_limit=12.0)
    values = form_defaults(await _start_site(hass))
    assert values["offgrid_limit"] == 12.0
    assert site_defaults(hass)["grid_available_entity_id"] == "binary_sensor.cjp_grid"


async def test_a_grid_connection_without_island_fields_gives_none(hass: HomeAssistant) -> None:
    _cjp_site(hass)
    values = site_defaults(hass)
    assert values["grid_available_entity_id"] == "" and values["offgrid_limit"] == 0.0


async def test_a_main_fuse_saved_before_the_island_fields_still_loads(hass: HomeAssistant) -> None:
    old = {key: value for key, value in {**SITE_DEFAULTS, **SITE_PHASES}.items() if key not in ("grid_available_entity_id", "offgrid_limit")}
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options=old)
    entry.add_to_hass(hass)
    options = site_options_of(hass)
    assert options["grid_available_entity_id"] == "" and options["offgrid_limit"] == 0.0 and options["fuse_protection"] is True
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site" and form_defaults(result)["offgrid_limit"] == 0.0
    saved = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "offgrid_limit": 9})
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["offgrid_limit"] == 9.0 and entry.options["grid_available_entity_id"] == ""  # cleared sensor: saved as ""


async def test_the_page_of_an_older_main_fuse_starts_from_cable_juice_planners_island_settings(hass: HomeAssistant) -> None:
    """Saving the page for the first time must not clear island settings made on Cable Juice Planner's page."""
    _cjp_site(hass, grid_available_entity_id="binary_sensor.cjp_grid", offgrid_limit=12.0)
    old = {key: value for key, value in {**SITE_DEFAULTS, **SITE_PHASES}.items() if key not in ("grid_available_entity_id", "offgrid_limit")}
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options=old)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert form_defaults(result)["offgrid_limit"] == 12.0 and _suggested(result, "grid_available_entity_id") == "binary_sensor.cjp_grid"
    saved = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["offgrid_limit"] == 12.0 and entry.options["grid_available_entity_id"] == "binary_sensor.cjp_grid"
    # one that has the fields keeps its own, whatever Cable Juice Planner has
    hass.config_entries.async_update_entry(entry, options={**entry.options, "offgrid_limit": 3.0})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert form_defaults(result)["offgrid_limit"] == 3.0


def test_the_island_fields_are_stored_and_do_not_need_a_value() -> None:
    """Read only by Cable Juice Planner (BattMind acts on neither): a sensor and a limit per phase, 0 and none by default, and
    neither one changes what the page accepts."""
    assert SITE_DEFAULTS["grid_available_entity_id"] == "" and SITE_DEFAULTS["offgrid_limit"] == 0.0
    assert SITE_SELECTORS["offgrid_limit"].config["min"] == 0 and SITE_SELECTORS["offgrid_limit"].config["max"] == 400
    stored = site_options({**SITE_DEFAULTS, **SITE_PHASES, "grid_available_entity_id": " binary_sensor.grid ", "offgrid_limit": 12})
    assert stored["grid_available_entity_id"] == "binary_sensor.grid" and stored["offgrid_limit"] == 12.0
    assert site_errors(stored) == {}
    cleared = site_options({**SITE_DEFAULTS, **SITE_PHASES})
    assert cleared["grid_available_entity_id"] == "" and cleared["offgrid_limit"] == 0.0 and site_errors(cleared) == {}


async def _fuse_page(hass: HomeAssistant, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU and "menu_grid_fuse" in result["menu_options"]
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "menu_grid_fuse"})


async def test_the_batterys_page_stores_its_phases_and_least_power(hass: HomeAssistant, loaded_entry) -> None:
    result = await _fuse_page(hass, loaded_entry)
    assert result["step_id"] == "grid_fuse"
    assert set(form_defaults(result)) == {"grid_battery_phases", "grid_min_power"}  # the fuse is the site's
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"grid_battery_phases": "l1", "grid_min_power": 800})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    grid = loaded_entry.runtime_data.config["grid"]
    assert grid == {"battery_phases": "l1", "min_power": 800.0}


def _cjp_site(hass: HomeAssistant, **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=CJP_DOMAIN,
        data={"site": True},
        options={"phase_l1_entity_id": "sensor.cjp_l1", "phase_l2_entity_id": "sensor.cjp_l2", "phase_l3_entity_id": "sensor.cjp_l3", **options},
    )
    entry.add_to_hass(hass)
    return entry


def _site(hass: HomeAssistant, **options) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options={**SITE_DEFAULTS, **SITE_PHASES, **options})
    entry.add_to_hass(hass)
    return entry


async def _start_site(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["battery", "site"]
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "site"})


async def test_a_new_site_is_pre_filled_from_cable_juice_planners_grid_connection(hass: HomeAssistant) -> None:
    _cjp_site(hass, fuse_l1=35, fuse_l2=35, fuse_l3=35, margin=2.0)
    result = await _start_site(hass)
    assert result["step_id"] == "site"
    values = form_defaults(result)
    assert values["fuse_l1"] == 35 and values["margin"] == 2.0 and values["fuse_protection"] is True
    assert {key: _suggested(result, key) for key in SITE_PHASES} == {f"phase_l{i}_entity_id": f"sensor.cjp_l{i}" for i in (1, 2, 3)}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**values, **{f"phase_l{i}_entity_id": f"sensor.cjp_l{i}" for i in (1, 2, 3)}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["data"] == {"site": True}
    assert result["options"]["fuse_l1"] == 35.0 and result["options"]["phase_l1_entity_id"] == "sensor.cjp_l1"
    await hass.async_block_till_done()
    # one site: adding BattMind again goes to a battery
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "battery"


async def test_the_site_without_sensors_is_refused_while_it_protects(hass: HomeAssistant) -> None:
    result = await _start_site(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form_defaults(result))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {f"phase_l{i}_entity_id": "phase_sensor_required" for i in (1, 2, 3)}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**form_defaults(result), "fuse_protection": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["options"]["fuse_protection"] is False


async def test_the_sites_options_are_changed_on_its_own_page(hass: HomeAssistant) -> None:
    entry = _site(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form_defaults(result), **SITE_PHASES, "fuse_l2": 20, "home_battery_priority": "cars_first"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["fuse_l2"] == 20.0 and entry.options["home_battery_priority"] == "cars_first"
    assert site_options_of(hass)["fuse_l2"] == 20.0
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fuse_protection": False})
    assert protected_site(hass) is None and site_options_of(hass) is not None


def _suggested(result, key: str):
    for marker in result["data_schema"].schema:
        if str(marker) == key:
            return (marker.description or {}).get("suggested_value")
    raise AssertionError(f"{key} is not on the form")


def test_cable_juice_planners_fuse_is_read_to_pre_fill_the_site(hass: HomeAssistant) -> None:
    assert cjp_site_options(hass) is None
    _cjp_site(hass, fuse_l1=16, phase_l3_entity_id="")
    options = cjp_site_options(hass)
    assert options["fuse_l1"] == 16 and options["fuse_l2"] == 25.0 and options["margin"] == 1.0 and options["voltage"] == 230.0
    assert options["phase_l3_entity_id"] == ""


async def test_a_disabled_cable_juice_planner_site_pre_fills_nothing(hass: HomeAssistant) -> None:
    entry = _cjp_site(hass, fuse_l1=16)
    await hass.config_entries.async_set_disabled_by(entry.entry_id, config_entries.ConfigEntryDisabler.USER)
    assert cjp_site_options(hass) is None


def test_the_share_of_cable_juice_planner_is_used_only_when_it_is_three_numbers(hass: HomeAssistant) -> None:
    assert cjp_battery_share(hass, "battery_first") is None  # no CJP
    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace()}
    assert cjp_battery_share(hass, "battery_first") is None  # an older CJP
    asked = []
    for given, expected in (
        ([1, 2, 3], [1.0, 2.0, 3.0]),
        ([1, 2], None),
        ([1, "x", 3], None),
        ([1, float("nan"), 3], None),
    ):
        hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(home_battery_share=lambda priority, given=given: asked.append(priority) or given)}
        assert cjp_battery_share(hass, "cars_first") == expected
    assert set(asked) == {"cars_first"}  # the site's priority goes to CJP

    def broken(priority):
        raise RuntimeError("boom")

    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(home_battery_share=broken)}
    assert cjp_battery_share(hass, "battery_first") is None
    # a CJP whose method takes no priority (not released): no share, not an error
    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(home_battery_share=lambda: [1, 2, 3])}
    assert cjp_battery_share(hass, "battery_first") is None


# --------------------------------------------------------------------------- #
# The sensor
# --------------------------------------------------------------------------- #

SENSOR = f"sensor.{PREFIX}_{GRID_LIMIT_KEY}"


async def test_without_a_site_that_protects_the_sensor_shows_the_charge_power(hass: HomeAssistant, loaded_entry) -> None:
    state = hass.states.get(SENSOR)
    assert state.state == "5000" and state.attributes["reason"] == "off"
    assert state.attributes["unit_of_measurement"] == "W"
    # a site that does not protect, or one the user disabled: the same
    site = _site(hass, fuse_protection=False)
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).attributes["reason"] == "off"
    hass.config_entries.async_update_entry(site, options={**site.options, "fuse_protection": True})
    _phases(hass, "site", (4.0, 4.0, 4.0))
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).attributes["reason"] == "full"
    await hass.config_entries.async_set_disabled_by(site.entry_id, config_entries.ConfigEntryDisabler.USER)
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).attributes["reason"] == "off"


async def _load(hass: HomeAssistant, site: dict | None = None, prefix: str = PREFIX, **options) -> MockConfigEntry:
    """A loaded battery behind a site that protects the fuse (the site's sensors sensor.site_l1..3), its limit calculated
    again with the battery not charging from the grid (the first calculation may have planned grid charging in this hour)."""
    set_source_states(hass)
    if not any(entry.data.get("site") for entry in hass.config_entries.async_entries(DOMAIN)):
        _site(hass, **(site or {}))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"BattMind ({prefix})",
        data={"entity_prefix": prefix, "legacy_prefix": None, "initial_settings": {}},
        options={**MOCK_OPTIONS, "powerwall_charging_power_limit": 11000.0, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    coordinator.data["powerwall_action"] = "discharge_allowed"
    coordinator.grid_limiter.state = LimitState()
    coordinator.grid_limiter.evaluate()
    await hass.async_block_till_done()
    return entry


def _phases(hass: HomeAssistant, prefix: str, amps: tuple[float, float, float]) -> None:
    for i, value in enumerate(amps, start=1):
        hass.states.async_set(f"sensor.{prefix}_l{i}", str(value), {"unit_of_measurement": "A"})


async def test_the_sensor_follows_the_phase_sensors_and_gives_nothing_without_them(hass: HomeAssistant, monkeypatch) -> None:
    _phases(hass, "site", (10.0, 12.0, 8.0))
    entry = await _load(hass)
    try:
        state = hass.states.get(SENSOR)
        assert state.state == "8280" and state.attributes["reason"] == "limited" and state.attributes["source"] == "site"
        assert state.attributes["batteries"] == 1
        _phases(hass, "site", (10.0, 20.0, 8.0))
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == str(4 * 690)
        # a phase sensor gone quiet: no grid charging
        monkeypatch.setattr(grid_limit, "STALE_SECONDS", -1)
        entry.runtime_data.grid_limiter.evaluate()
        await hass.async_block_till_done()
        state = hass.states.get(SENSOR)
        assert state.state == "0" and state.attributes["reason"] == "no_measurement"
    finally:
        await async_unload_and_join(hass, entry)


async def test_the_sites_fuse_and_cable_juice_planners_share_are_used(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 10.0, 10.0))
    _phases(hass, "cjp", (0.0, 0.0, 0.0))
    _cjp_site(hass)  # its own fuse is not BattMind's: the site's counts
    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(home_battery_share=lambda priority: [2.0, 2.0, 2.0])}
    entry = await _load(hass, site={"fuse_l1": 16, "fuse_l2": 16, "fuse_l3": 16, "margin": 0})
    try:
        # what the cars drew before the start is not known: nothing until a reading taken SETTLE_SECONDS after it
        assert hass.states.get(SENSOR).state == "0"
        entry.runtime_data.grid_limiter.clock = lambda: time.monotonic() + grid_limit.SETTLE_SECONDS + 1
        entry.runtime_data.grid_limiter.evaluate()
        await hass.async_block_till_done()
        state = hass.states.get(SENSOR)
        # 16 - 0 - 10 + 2 = 8 A per phase
        assert state.state == str(8 * 690) and state.attributes["source"] == "site"
        assert state.attributes["cars_share"] == [2.0, 2.0, 2.0]
    finally:
        await async_unload_and_join(hass, entry)
        hass.data.pop(CJP_DOMAIN, None)


async def test_two_batteries_share_the_room_and_a_removed_one_frees_it(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 10.0, 10.0))  # 14 A free per phase
    hass.states.async_set("sensor.second_flow", "0", {"unit_of_measurement": "W", "device_class": "power"})
    first = await _load(hass)
    second = await _load(hass, prefix="second", powerwall_watt_flow_entity_id="sensor.second_flow", powerwall_charging_power_limit=5000.0)
    try:
        for entry in (first, second):
            entry.runtime_data.data["powerwall_action"] = "grid_charging"
            entry.runtime_data.grid_limiter.state = LimitState()
        first.runtime_data.grid_limiter.evaluate()
        await hass.async_block_till_done()
        big = float(hass.states.get(SENSOR).state)
        small = float(hass.states.get(f"sensor.second_{GRID_LIMIT_KEY}").state)
        # 14 A split 11 kW : 5 kW, rounded down to 10 W
        assert big + small <= 14 * 690 and big + small >= 14 * 690 - 20
        assert big == pytest.approx(14 * 690 * 11 / 16, abs=10) and hass.states.get(SENSOR).attributes["batteries"] == 2
    finally:
        await async_unload_and_join(hass, second)
    # alone again: the first one is not grid charging yet in the pool's view, so it gets all the room at its next start
    first.runtime_data.grid_limiter.state = LimitState()
    first.runtime_data.grid_limiter.evaluate()
    await hass.async_block_till_done()
    try:
        assert hass.states.get(SENSOR).state == str(14 * 690) and hass.states.get(SENSOR).attributes["batteries"] == 1
    finally:
        await async_unload_and_join(hass, first)


async def test_a_moment_without_a_power_number_does_not_stop_the_other_battery(hass: HomeAssistant) -> None:
    # both charge at their parts of 20 A and take them: the meter shows 4 A of house and 20 A of batteries
    _phases(hass, "site", (24.0, 24.0, 24.0))
    watt = {"unit_of_measurement": "W", "device_class": "power"}
    first = await _load(hass)
    second = await _load(hass, prefix="second", powerwall_watt_flow_entity_id="sensor.second_flow", powerwall_charging_power_limit=5000.0)
    small_sensor = f"sensor.second_{GRID_LIMIT_KEY}"
    # after the loads (they set the source states): positive is discharging
    hass.states.async_set(BATTERY_FLOW, str(-13.75 * 690), watt)
    hass.states.async_set("sensor.second_flow", str(-6.25 * 690), watt)
    await hass.async_block_till_done()
    try:
        for entry, amps in ((first, 13.75), (second, 6.25)):
            entry.runtime_data.data["powerwall_action"] = "grid_charging"
            entry.runtime_data.grid_limiter.state = LimitState(amps=amps, changed_at=0.0, charging=True)
        first.runtime_data.grid_limiter.clock = lambda: 1000.0
        first.runtime_data.grid_limiter.evaluate()
        await hass.async_block_till_done()
        small = hass.states.get(small_sensor).state
        big_amps = first.runtime_data.grid_limiter.state.amps
        assert big_amps == pytest.approx(13.75) and small == str(int(6.25 * 690 // 10 * 10))
        # the first one's power sensor is unavailable for a moment: its last number counts, nothing changes
        hass.states.async_set(BATTERY_FLOW, "unavailable", watt)
        await hass.async_block_till_done()
        assert hass.states.get(small_sensor).state == small
        assert first.runtime_data.grid_limiter.state.amps == pytest.approx(big_amps)
        # the held number is marked (for the others only), only with other batteries and only while it charges with a limit
        limiter = first.runtime_data.grid_limiter
        args = ((25.0, 25.0, 25.0), 1.0, 230.0, tuple(f"sensor.site_l{i}" for i in (1, 2, 3)), limiter._last_power[1])
        held = limiter.battery(*args, shared=True)
        assert held.power_held and held.battery_w == pytest.approx(13.75 * 690)
        assert limiter.battery(*args).battery_w is None
        charging_state = limiter.state
        limiter.state = replace(charging_state, charging=False)
        assert limiter.battery(*args, shared=True).battery_w is None
        limiter.state = replace(charging_state, amps=0.0)  # it waits at 0: it may discharge
        assert limiter.battery(*args, shared=True).battery_w is None
        limiter.state = charging_state
        # a slowly polled sensor: its number was taken 50 s before it went away, the hold runs from when it was last seen
        number, seen, _taken = limiter._last_power
        limiter._last_power = (number, seen, seen - 50)
        later = limiter.battery(*args[:-1], seen + 20, shared=True)
        assert later.power_held and later.battery_w == pytest.approx(number)
        assert later.power_age == pytest.approx(70)
        # longer than POWER_HOLD_SECONDS: unknown, all it was given and its discharge count, the second is cut
        limiter._last_power = (number, seen - POWER_HOLD_SECONDS - 1, seen - POWER_HOLD_SECONDS - 1)
        limiter.evaluate()
        await hass.async_block_till_done()
        assert hass.states.get(small_sensor).state == "0"
    finally:
        await async_unload_and_join(hass, second)
        await async_unload_and_join(hass, first)


async def test_the_limit_follows_the_action_and_stops_with_the_entry(hass: HomeAssistant) -> None:
    _phases(hass, "site", (20.0, 20.0, 20.0))
    entry = await _load(hass)
    coordinator = entry.runtime_data
    limiter = coordinator.grid_limiter
    clock = [1000.0]
    limiter.clock = lambda: clock[0]
    limiter.evaluate()
    assert limiter.state.charging is False
    coordinator.data["powerwall_action"] = "grid_charging"
    async_dispatcher_send(hass, coordinator.signal, "powerwall_action")
    await hass.async_block_till_done()
    assert limiter.state.charging is True
    # the battery draws its 4 A: the meter shows 24 A, nothing changes
    hass.states.async_set(BATTERY_FLOW, str(-4 * 690), {"unit_of_measurement": "W", "device_class": "power"})  # positive is discharging
    _phases(hass, "site", (24.0, 24.0, 24.0))
    clock[0] += 5
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == str(4 * 690)
    # the oven on L1: down at once
    _phases(hass, "site", (27.0, 24.0, 24.0))
    clock[0] += 5
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == str(1 * 690)
    await async_unload_and_join(hass, entry)
    assert limiter._unsubs == [] and limiter._track_unsub is None


async def test_the_time_grid_charging_is_held_at_0_goes_to_the_plan_check(hass: HomeAssistant, monkeypatch) -> None:
    _phases(hass, "site", (25.0, 25.0, 25.0))  # no room: 25 A fuse - 1 A margin
    entry = await _load(hass)
    coordinator = entry.runtime_data
    limiter = coordinator.grid_limiter
    day = datetime.date(2026, 12, 1)
    now = [datetime.datetime.combine(day, datetime.time(1, 40))]
    clock = [1000.0]
    coordinator._local_now = lambda: now[0]
    limiter.clock = lambda: clock[0]
    try:
        limiter.evaluate()  # not grid charging: a limit of 0 holds nothing
        assert limiter.held_seconds(now[0]) == {}
        coordinator.data["powerwall_action"] = "grid_charging"
        limiter.evaluate()
        assert hass.states.get(SENSOR).state == "0"
        # held from 01:40: split at the hour, and a hold that lasts is counted to the end of the hour that ends next
        now[0] = datetime.datetime.combine(day, datetime.time(2, 10))
        clock[0] += 1800
        limiter.evaluate()
        assert limiter.held_seconds(now[0]) == {"2026-12-01T01": 1200.0, "2026-12-01T02": 3600.0}
        snapshot = await coordinator._async_snapshot()
        assert snapshot.fuse_held == {"2026-12-01T01": 1200.0, "2026-12-01T02": 3600.0}
        # room again at 02:20: the hold ends there
        _phases(hass, "site", (10.0, 10.0, 10.0))
        now[0] = datetime.datetime.combine(day, datetime.time(2, 20))
        clock[0] += 600
        limiter.evaluate()
        assert hass.states.get(SENSOR).state != "0"
        assert limiter.held_seconds(now[0]) == {"2026-12-01T01": 1200.0, "2026-12-01T02": 1200.0}
        # old hours are dropped
        now[0] = datetime.datetime.combine(day, datetime.time(6, 0))
        limiter.evaluate()
        assert limiter.held_seconds(now[0]) == {}
        # a 0 for a missing measurement is a fault, not a fuse without room: the plan check still judges that hour
        monkeypatch.setattr(grid_limit, "STALE_SECONDS", -1)
        limiter.evaluate()
        assert hass.states.get(SENSOR).attributes["reason"] == "no_measurement"
        now[0] = datetime.datetime.combine(day, datetime.time(6, 30))
        limiter.evaluate()
        assert limiter.held_seconds(now[0]) == {}
    finally:
        await async_unload_and_join(hass, entry)


async def test_without_a_least_charging_power_a_fuse_without_room_is_held_too(hass: HomeAssistant) -> None:
    _phases(hass, "site", (25.0, 25.0, 25.0))
    entry = await _load(hass, grid_min_power=0.0)
    coordinator = entry.runtime_data
    limiter = coordinator.grid_limiter
    day = datetime.date(2026, 12, 1)
    now = [datetime.datetime.combine(day, datetime.time(1, 0))]
    coordinator._local_now = lambda: now[0]
    try:
        coordinator.data["powerwall_action"] = "grid_charging"
        limiter.evaluate()
        state = hass.states.get(SENSOR)
        assert state.state == "0" and state.attributes["reason"] == "limited"  # 0 is not below a minimum of 0
        now[0] = datetime.datetime.combine(day, datetime.time(1, 20))
        limiter.evaluate()
        assert limiter.held_seconds(now[0])["2026-12-01T01"] == 3600.0
    finally:
        await async_unload_and_join(hass, entry)


async def test_an_error_gives_no_room_and_outside_grid_charging_small_rises_are_not_written(hass: HomeAssistant) -> None:
    _phases(hass, "site", (10.0, 10.0, 10.0))
    entry = await _load(hass)
    coordinator = entry.runtime_data
    limiter = coordinator.grid_limiter
    try:
        assert hass.states.get(SENSOR).state == str(14 * 690)
        # the house uses a little more: a fall is always written
        _phases(hass, "site", (10.2, 10.0, 10.0))
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == "9520"
        # and a little less again: a small rise is not (nothing follows the limit outside grid charging)
        _phases(hass, "site", (10.0, 10.0, 10.0))
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == "9520"
        _phases(hass, "site", (9.0, 9.0, 9.0))
        await hass.async_block_till_done()
        assert hass.states.get(SENSOR).state == str(15 * 690)
        # a calculation that fails: 0 W, never the last value

        def broken():
            raise RuntimeError("boom")

        limiter.settings = broken
        limiter.evaluate()
        await hass.async_block_till_done()
        state = hass.states.get(SENSOR)
        assert state.state == "0" and state.attributes["reason"] == "error"
    finally:
        await async_unload_and_join(hass, entry)


# --------------------------------------------------------------------------- #
# The batteries' and the cars' own sensors out of step with the meter
# --------------------------------------------------------------------------- #


def test_a_cut_the_meter_shows_before_the_power_sensor_frees_no_more_than_there_is() -> None:
    # 8.5 A of house, and a battery that takes 9 A of its 15 A. When the second one starts, the first is cut to a little
    # more than it takes
    charging = LimitState(amps=15.0, changed_at=0.0, charging=True)
    first = grid_limit.Battery(L1, charging, 9.0 * V, True, power_age=5.0)
    results = grid_limit.allocate([first, grid_limit.Battery(SMALL, LimitState(), 0.0, True)], [17.5, 5.0, 5.0], NO_SHARE, 600.0, [0.0] * 3)
    cut = results[0][0]
    assert cut.amps == pytest.approx(9.0 / grid_limit.USED_SHARE + 2 * grid_limit.DEADBAND_AMPS) and results[1][1]["power"] == 0
    # 5 s later the meter shows that it follows the cut (it takes 6.6 A), its own sensor still says 9 A. It may take its 11 A
    # at any time: what is left of the 24 A is 4.5 A, not 24 - 15.1 - (11 - 9) = 6.9 A
    first = replace(first, state=cut, power_age=10.0)
    second = grid_limit.Battery(SMALL, results[1][0], 0.0, True)
    results = grid_limit.allocate([first, second], [15.1, 5.0, 5.0], NO_SHARE, 605.0, [0.0] * 3)
    assert 8.5 + results[0][0].amps + results[1][0].amps <= 24.0 + 1e-9
    # a power number from after the cut tells it exactly
    results = grid_limit.allocate([replace(first, battery_w=6.6 * V, power_age=0.0), second], [15.1, 5.0, 5.0], NO_SHARE, 625.0, [0.0] * 3)
    assert 8.5 + results[0][0].amps + results[1][0].amps == pytest.approx(24.0)


def test_a_battery_told_to_charge_that_still_discharges_cannot_be_told_from_a_load() -> None:
    # its discharge ends on the meter first: that rise is not a flexible load that starts
    waiting = grid_limit.Battery(L1, LimitState(amps=0.0, changed_at=0.0, charging=True), -3.0 * V, True, power_age=1.0)
    assert grid_limit.batteries_unsure([waiting], [0.0] * 3, 100.0) == [math.inf, 0.0, 0.0]
    assert grid_limit.batteries_unsure([replace(waiting, battery_w=0.0)], [0.0] * 3, 100.0) == [0.0, 0.0, 0.0]
    # its standby use is no discharge
    assert grid_limit.batteries_unsure([replace(waiting, battery_w=-20.0)], [0.0] * 3, 100.0) == [0.0, 0.0, 0.0]
    # without room it may go on discharging for hours: only just after it was told to charge
    assert grid_limit.batteries_unsure([replace(waiting, told_at=1.0)], [0.0] * 3, 120.0) == [math.inf, 0.0, 0.0]
    assert grid_limit.batteries_unsure([replace(waiting, told_at=1.0)], [0.0] * 3, 121.0) == [0.0, 0.0, 0.0]


@pytest.mark.parametrize(
    ("shares", "rise"),
    [
        ([(0.0, -16.0)], 0.0),  # nothing changed
        ([(0.0, -16.0), (100.0, 0.0)], 16.0),  # ahead of the battery: it draws what was kept free for it
        ([(0.0, 0.0), (100.0, 16.0)], 16.0),  # behind the battery: it draws, and hands it over
        ([(0.0, -16.0), (100.0, 16.0)], 16.0),  # behind the battery, just given its current: the same 16 A, once
        ([(0.0, 0.0), (99.0, 12.0), (100.0, -1.0)], 12.0),  # given 1 A more a moment later: it still draws its 12 A
        ([(0.0, 16.0), (100.0, 0.0)], 0.0),  # it stopped: the meter shows too much, not too little
        ([(0.0, 0.0), (80.0, 16.0)], 0.0),  # the reading was taken SETTLE_SECONDS after it
        ([(81.0, 0.0)], math.inf),  # what it was when the reading was taken is not known (a restart)
        ([(0.0, None), (81.0, 0.0)], math.inf),
        ([(0.0, 5.0), (81.0, None)], 0.0),  # no share (no Cable Juice Planner, or an older one): nothing is told
    ],
)
def test_what_the_cars_began_to_draw_by_their_share(shares, rise) -> None:
    history = [(at, None if share is None else [share, 0.0, 0.0]) for at, share in shares]
    known = shares[-1][1] is not None
    assert grid_limit.share_unshown(history, [2.0, 2.0, 2.0], 102.0) == [rise, *([rise if rise == math.inf and known else 0.0] * 2)]


@pytest.mark.parametrize(
    ("shares", "rise"),
    [
        ([(0.0, 10.0), (90.0, 0.0), (100.0, 10.0)], 10.0),  # stopped and given its current again: the reading may be from between
        ([(0.0, -10.0), (95.0, 0.0), (100.0, -10.0)], 0.0),  # its draw swings: what it still wants is kept free now
        ([(0.0, 0.0), (99.0, 12.0), (100.0, -1.0)], 0.0),  # (cars_unshown tells of it)
        ([(81.0, 10.0)], math.inf),  # a restart: the draw of a car may not be known, and the table does not say that it is there
        ([(0.0, None), (81.0, 10.0)], math.inf),
    ],
)
def test_what_the_share_still_tells_when_each_car_s_draw_is_known(shares, rise) -> None:
    history = [(at, None if share is None else [share, 0.0, 0.0]) for at, share in shares]
    assert grid_limit.share_unshown(history, [2.0, 2.0, 2.0], 102.0, True) == [rise, *([rise if rise == math.inf else 0.0] * 2)]


@pytest.mark.parametrize(
    ("draws", "rise"),
    [
        ([], 0.0),
        ([(0.0, {"a": 6.0})], 0.0),  # nothing changed
        ([(0.0, {"a": 6.0}), (100.0, {"a": 16.0})], 10.0),
        ([(0.0, {"a": 6.0}), (95.0, {"a": 16.0}), (100.0, {"a": 6.0})], 0.0),  # it swings: what it draws now is what counts
        ([(0.0, {"a": 16.0}), (95.0, {"a": 0.0}), (100.0, {"a": 16.0})], 16.0),  # the reading may be from the dip
        ([(0.0, {"a": 16.0, "b": 0.0}), (100.0, {"a": 0.0, "b": 16.0})], 16.0),  # one that stopped does not hide the other
        ([(0.0, {}), (100.0, {"a": 16.0})], 16.0),  # it came, or its sensor has a number again
        ([(81.0, {"a": 16.0})], 16.0),  # what it drew when the reading was taken is not known (a restart)
        ([(80.0, {"a": 16.0})], 0.0),  # the reading was taken SETTLE_SECONDS after it
        ([(0.0, {"a": 16.0}), (100.0, {})], 0.0),
    ],
)
def test_what_the_cars_began_to_draw_by_their_own_sensors(draws, rise) -> None:
    history = [(at, {car: [amps, 0.0, 0.0] for car, amps in cars.items()}) for at, cars in draws]
    assert grid_limit.cars_unshown(history, [2.0, 2.0, 2.0], 102.0) == [rise, 0.0, 0.0]


def test_one_phase_sensor_later_than_the_others_counts_by_itself() -> None:
    history = [(0.0, {"a": [6.0] * 3}), (70.0, {"a": [16.0] * 3})]
    assert grid_limit.cars_unshown(history, [2.0, 40.0, 2.0], 102.0) == [0.0, 10.0, 0.0]
    # the battery takes the same on all three phases: the late one decides
    battery = grid_limit.Battery(THREE, LimitState(), 0.0, True)
    (state, _result), = grid_limit.allocate([battery], [20.0, 10.0, 20.0], NO_SHARE, 102.0, [2.0, 40.0, 2.0], None, [0.0, 10.0, 0.0])
    assert state.amps == pytest.approx(4.0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"a": [6, 0.0, 0]}, {"a": [6.0, 0.0, 0.0]}), ({}, {}), (None, None), ([6.0, 0.0, 0.0], None), ({"a": 6.0}, None), ({"a": [6.0, 0.0]}, None),
        ({"a": [-1.0, 0.0, 0.0]}, None), ({"a": [math.nan, 0.0, 0.0]}, None), ({"a": [True, 0.0, 0.0]}, None), ({"a": ["6", 0.0, 0.0]}, None),
    ],
)
def test_what_each_car_draws_is_read_only_from_a_table_of_numbers(hass: HomeAssistant, value, expected) -> None:
    assert cjp_cars_draw(hass) is None  # no Cable Juice Planner
    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace()}
    assert cjp_cars_draw(hass) is None  # an older one
    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(cars_draw=lambda: value)}
    assert cjp_cars_draw(hass) == expected
    hass.data.pop(CJP_DOMAIN)


def test_a_battery_that_charges_from_the_sun_hides_nothing_from_the_meter() -> None:
    # clouds pass: its charging rises again and again, and the meter never shows it as load
    sun = grid_limit.Battery(L1, LimitState(amps=5.0, changed_at=0.0), 9.0 * V, False, powers=((0.0, 1.0 * V), (95.0, 9.0 * V)))
    assert grid_limit.batteries_unseen([sun], [2.0] * 3, 100.0) == [0.0, 0.0, 0.0]
    # of a discharge that ended into charging only the discharge
    sun = replace(sun, powers=((0.0, -4.0 * V), (95.0, 9.0 * V)))
    assert grid_limit.batteries_unseen([sun], [2.0] * 3, 100.0) == [pytest.approx(4.0), 0.0, 0.0]
    # charging from the grid all of it: the meter is to show it
    grid = replace(sun, state=LimitState(amps=9.0, changed_at=0.0, charging=True), grid_charging=True)
    assert grid_limit.batteries_unseen([grid], [2.0] * 3, 100.0) == [pytest.approx(13.0), 0.0, 0.0]


def test_what_a_battery_takes_from_the_sun_is_not_on_the_meter() -> None:
    # or a cloud, and a battery that then charges from the grid, looks like a flexible load that begins to draw
    sun = grid_limit.Battery(L1, LimitState(amps=5.0, changed_at=0.0), 9.0 * V, False)
    assert grid_limit.batteries_draw([sun]) == [0.0, 0.0, 0.0]
    assert grid_limit.batteries_draw([replace(sun, battery_w=-3.0 * V)]) == [pytest.approx(-3.0), 0.0, 0.0]
    assert grid_limit.batteries_draw([replace(sun, state=LimitState(amps=9.0, changed_at=0.0, charging=True), grid_charging=True)]) == [pytest.approx(9.0), 0.0, 0.0]


def test_no_raise_takes_more_of_the_cars_current_before_the_cars_gave_way() -> None:
    # 6 A of house, a car behind the battery that draws 10 A, and a battery that takes its 8 A: 24 A
    battery = grid_limit.Battery(L1, LimitState(amps=8.0, changed_at=0.0, charging=True), 8.0 * V, True)

    def raised(reading: float, others: tuple = (), cars: list[float] | None = None) -> float:
        return grid_limit.allocate([battery, *others], [reading, 1.0, 1.0], [10.0, 0.0, 0.0], 100.0, [0.0] * 3, None, cars)[0][0].amps

    assert raised(24.0) == pytest.approx(10.0)
    assert raised(26.0) == pytest.approx(8.0)  # the phase is over: the last raise is not answered yet
    assert raised(22.0, cars=[4.0, 0.0, 0.0]) == pytest.approx(8.0)  # the meter does not show all the car draws yet
    small = replace(L1, max_power=460.0, min_power=0.0)
    started = LimitState(amps=2.0, changed_at=95.0, charging=True, raised=2.0, since=95.0)
    assert raised(24.0, (grid_limit.Battery(small, started, 0.0, True),)) == pytest.approx(8.0)  # nor another battery's start
    # another battery that discharges for hours: the meter shows what the car has to answer, and it must not hold this one for as long
    discharges = grid_limit.Battery(small, LimitState(amps=0.0), -4.0 * V, False)
    assert raised(22.0, (discharges,)) == pytest.approx(10.0)
    assert raised(26.0, (discharges,)) == pytest.approx(8.0)
    assert raised(22.0, (replace(discharges, grid_charging=True),)) <= 8.0  # told to charge: its discharge is about to end
    ended = replace(discharges, battery_w=0.0, powers=((0.0, -4.0 * V), (95.0, 0.0)))
    assert raised(22.0, (ended,)) == pytest.approx(8.0)  # it just ended: 26 A, the meter does not show it yet
    assert raised(22.0, (replace(discharges, battery_w=None),)) <= 8.0  # it may discharge with all it can: missing data is no room


def test_a_battery_that_left_current_unused_counts_with_it_for_two_minutes_at_most() -> None:
    cut = LimitState(amps=11.0, changed_at=100.0, charging=True, idle=5.0)
    slow = grid_limit.Battery(L1, cut, 9.0 * V, True, told_at=0.0)
    for now, age, unused in ((130.0, 40.0, 5.0), (130.0, 9.0, 2.0), (219.0, 125.0, 5.0), (220.0, 126.0, 2.0)):
        assert grid_limit.batteries_unseen([replace(slow, power_age=age)], [0.0] * 3, now)[0] == pytest.approx(unused), (now, age)


def test_a_raise_waits_for_a_reading_that_shows_the_last_one() -> None:
    state = LimitState(amps=10.0, changed_at=0.0, charging=True)
    for age, amps in ((0.0, 12.0), (40.0, 12.0), (41.0, 10.0), (55.0, 10.0)):
        battery = grid_limit.Battery(L1, state, 10.0 * V, True)
        (raised, _result), = grid_limit.allocate([battery], [16.0, 1.0, 1.0], NO_SHARE, 60.0, [age, 0.0, 0.0])
        assert raised.amps == pytest.approx(amps), age
    # a cut needs no such reading
    (cut, _result), = grid_limit.allocate([grid_limit.Battery(L1, state, 10.0 * V, True)], [26.0, 1.0, 1.0], NO_SHARE, 60.0, [55.0] * 3)
    assert cut.amps == pytest.approx(8.0)


def test_a_history_keeps_what_was_so_at_the_oldest_reading_that_counts() -> None:
    history: list = []
    for at, value in ((0.0, 1), (10.0, 1), (100.0, 2), (200.0, 3), (400.0, 3)):
        _keep(history, at, value, at)
    assert history == [(0.0, 1), (100.0, 2), (200.0, 3)]  # (a value that did not change is not new)
    oldest = grid_limit.STALE_SECONDS + grid_limit.SETTLE_SECONDS
    _keep(history, 100.0 + oldest, 3, 100.0 + oldest)
    assert history == [(0.0, 1), (100.0, 2), (200.0, 3)]
    _keep(history, 101.0 + oldest, 3, 101.0 + oldest)
    assert history == [(100.0, 2), (200.0, 3)]  # still what was so then
    _keep(history, 9999.0, 3, 9999.0)
    assert history == [(200.0, 3)]


class _Fuse:
    """Batteries behind the main fuse by the real pool, on a clock of its own; positive is charging."""

    def __init__(self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, batteries: int, priority: str = "cars_first") -> None:
        self.hass, self.now, self.allocated = hass, 0.0, 0  # (allocated: what all the cars are given, W)
        self.share: float | None = 0.0
        self.draws: dict[str, float] | None = None  # what each car draws (None: a Cable Juice Planner that does not tell)
        monkeypatch.setattr(dt_util, "utcnow", self.utc)
        _site(hass, home_battery_priority=priority)
        hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(
            home_battery_share=lambda _priority: None if self.share is None else [self.share, 0.0, 0.0],
            allocated_watt=lambda: self.allocated,
            cars_draw=lambda: None if self.draws is None else {car: [amps, 0.0, 0.0] for car, amps in self.draws.items()},
        )}
        self.data: list[dict] = [{"powerwall_action": "idle"} for _ in range(batteries)]
        GridPool.of(hass).clock = lambda: self.now
        self.meter(0.0)
        self.limiters = []
        for index, data in enumerate(self.data):
            self.power(index, 0.0)
            self.limiters.append(GridChargeLimiter(hass, SimpleNamespace(  # type: ignore[arg-type]
                config={
                    "home": {"entity_ids": {"powerwall_watt_flow_entity_id": f"sensor.b{index}"}, "invert_powerwall_watt_flow_entity_id": True},
                    "solar": {"powerwall_charging_power_limit": 10000.0, "powerwall_discharging_power": 5000.0},
                    "grid": {"battery_phases": "l1", "min_power": 500.0},
                },
                data=data, attributes={}, signal=f"b{index}", prefix=f"b{index}", _local_now=lambda: datetime.datetime(2026, 12, 17, 12),
            )))
        self.stops = [limiter.start() for limiter in self.limiters]

    def utc(self) -> datetime.datetime:
        return datetime.datetime(2026, 12, 17, 9, tzinfo=datetime.UTC) + datetime.timedelta(seconds=self.now)

    def _set(self, entity_id: str, value: float, unit: str) -> None:
        self.hass.states.async_set(entity_id, str(value), {"unit_of_measurement": unit}, timestamp=self.utc().timestamp())

    def meter(self, amps: float) -> None:
        for phase in (3, 2, 1):  # (L1 last: the other two are fresh by then)
            self._set(f"sensor.site_l{phase}", amps if phase == 1 else 1.0, "A")

    def power(self, index: int, amps: float) -> None:
        self._set(f"sensor.b{index}", amps * V, "W")

    def limit(self, index: int = 0) -> float:
        """What a battery that charges from the grid is given (A)."""
        self.data[index]["powerwall_action"] = "grid_charging"
        self.limiters[index].evaluate()
        return self.data[index][GRID_LIMIT_KEY] / V

    def cars(self, share: float | None, draws: dict[str, float] | None = None) -> None:
        """Cable Juice Planner's cars changed, and it says so."""
        self.share, self.draws = share, draws
        async_dispatcher_send(self.hass, CJP_SIGNAL_SITE_UPDATE)

    def stop(self) -> None:
        for stop in self.stops:
            stop()
        self.hass.data.pop(CJP_DOMAIN, None)


@pytest.mark.parametrize(("priority", "before", "after"), [("cars_first", -16.0, 0.0), ("battery_first", 0.0, 16.0)])
async def test_a_battery_does_not_start_on_the_current_a_car_just_began_to_draw(hass: HomeAssistant, monkeypatch, priority, before, after) -> None:
    fuse = _Fuse(hass, monkeypatch, 1, priority)
    try:
        fuse.share = before
        for fuse.now in (100.0, 110.0):
            fuse.meter(4.0)  # 4 A of house
        # the charger's own sensor shows the car's 16 A, the meter does not yet. The car's 16 A and the house leave 4 A, and of
        # a car behind the battery a start takes at most 2 A more
        fuse.now, fuse.share = 115.0, after
        assert 4.0 + 16.0 + fuse.limit() <= 24.0 + (MAX_RAISE_AMPS if after > 0 else 0.0) + 1e-9
        # once the meter surely shows it there is no more, and no less
        fuse.now = 135.0
        fuse.meter(20.0)
        assert fuse.limit() == pytest.approx(4.0 + (MAX_RAISE_AMPS if after > 0 else 0.0), abs=0.05)
    finally:
        fuse.stop()


async def test_a_battery_held_back_for_a_car_the_meter_does_not_show_starts_as_soon_as_it_does(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        fuse.share = -16.0
        for fuse.now in (100.0, 110.0):
            fuse.meter(6.0)
        fuse.now, fuse.share = 115.0, 0.0
        assert fuse.limit() == 0.0  # 2 A left: below its least power
        fuse.now = 135.0
        fuse.meter(20.0)  # (the house takes 2 A less) 4 A, and not first RAISE_SECONDS after the try
        assert fuse.limit() == pytest.approx(4.0, abs=0.05)
    finally:
        fuse.stop()


async def test_a_discharge_that_ended_counts_until_the_meter_shows_it(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 2)
    try:
        # 14 A of house, of which the second battery covers 8 A
        fuse.now = 100.0
        fuse.power(1, -8.0)
        fuse.now = 130.0
        fuse.meter(6.0)
        fuse.now = 135.0
        fuse.power(1, 0.0)  # it stopped, the meter does not show it yet
        assert 14.0 + fuse.limit() <= 24.0 + 1e-9
        fuse.now = 160.0
        fuse.power(0, 10.0)
        fuse.meter(24.0)
        assert fuse.limit() == pytest.approx(10.0, abs=0.05)
    finally:
        fuse.stop()


async def test_a_battery_alone_counts_its_own_discharge_that_just_ended(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 14 A of house, of which it covers 8 A
        fuse.now = 100.0
        fuse.power(0, -8.0)
        fuse.now = 130.0
        fuse.meter(6.0)
        fuse.now = 135.0
        fuse.power(0, 0.0)  # it stopped, the meter does not show it yet: 10 A is left, not 18 A
        assert fuse.limit() == pytest.approx(10.0, abs=0.05)
    finally:
        fuse.stop()


async def test_a_battery_alone_held_back_for_its_own_discharge_starts_as_soon_as_the_meter_shows_it(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 23 A of house, of which it covers 8 A
        fuse.now = 100.0
        fuse.power(0, -8.0)
        fuse.now = 130.0
        fuse.meter(15.0)
        fuse.now = 135.0
        fuse.power(0, 0.0)
        assert fuse.limit() == 0.0  # 1 A left: below its least power
        fuse.now = 155.0
        fuse.meter(18.0)  # (the house takes 5 A less) 6 A, and not first RAISE_SECONDS after the try
        assert fuse.limit() == pytest.approx(6.0, abs=0.05)
    finally:
        fuse.stop()


@pytest.mark.parametrize(
    ("before", "now", "age", "amps"),
    [
        (-8.0, 0.0, 2.0, 10.0),  # its discharge ended after the reading
        (-8.0, -3.0, 2.0, 10.0),  # a part of it did: 5 A, and the 3 A it still hides
        (-8.0, 4.0, 2.0, 10.0),  # it charges from the sun now: only the discharge was hidden
        (0.0, 4.0, 2.0, 18.0),  # it did not discharge: its own charging takes nothing from its own room
        (-3.0, -8.0, 2.0, 10.0),  # it discharges more
        (-8.0, 0.0, None, 10.0),  # how old the reading is, is not known: within SETTLE_SECONDS it may be from before
    ],
)
def test_only_the_discharge_that_ended_is_taken_from_a_battery_s_own_room(before, now, age, amps) -> None:
    battery = grid_limit.Battery(L1, LimitState(), now * V, True, powers=((0.0, before * V), (95.0, now * V)))
    (state, _result), = grid_limit.allocate([battery], [6.0, 1.0, 1.0], NO_SHARE, 100.0, [age] * 3)
    assert state.amps == pytest.approx(amps)
    # a reading taken SETTLE_SECONDS after it shows it all
    (state, _result), = grid_limit.allocate([battery], [6.0, 1.0, 1.0], NO_SHARE, 116.0, [0.0] * 3)
    assert state.amps == pytest.approx(18.0 - max(-now, 0.0))


@pytest.mark.parametrize("tells", [True, False], ids=["each_car", "share_only"])
async def test_a_car_that_asks_for_more_and_draws_it_between_two_calculations(hass: HomeAssistant, monkeypatch, tells) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 4 A of house and a car that asks for 6 A and draws them
        fuse.cars(0.0, {"a": 6.0} if tells else None)
        for fuse.now in (100.0, 110.0):
            fuse.meter(10.0)
        # its plan asks for 16 A, and a moment later it draws them: its share is 0 A before and after. The meter shows 10 A
        fuse.now = 113.0
        fuse.cars(-10.0, {"a": 6.0} if tells else None)
        fuse.now, fuse.share, fuse.draws = 115.0, 0.0, {"a": 16.0} if tells else None
        assert 4.0 + 16.0 + fuse.limit() <= 24.0 + 1e-9
        assert fuse.limit() == pytest.approx(4.0, abs=0.05)
    finally:
        fuse.stop()


async def test_a_car_that_stopped_does_not_hide_one_that_begins(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 4 A of house. The first car stopped, the meter shows it and its own sensor does not yet
        fuse.cars(0.0, {"a": 16.0, "b": 0.0})
        for fuse.now in (100.0, 130.0):
            fuse.meter(4.0)
        fuse.now = 135.0
        fuse.cars(0.0, {"a": 0.0, "b": 16.0})
        assert 4.0 + 16.0 + fuse.limit() <= 24.0 + 1e-9
    finally:
        fuse.stop()


async def test_a_car_that_was_stopped_for_a_moment_its_sensor_never_showed(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1, "battery_first")
    try:
        # 10 A of house and a car behind the battery that draws 10 A, stopped from 105 s to 112 s: only the meter shows it
        fuse.cars(10.0, {"a": 10.0})
        fuse.now = 100.0
        fuse.meter(20.0)
        fuse.now = 105.0
        fuse.cars(0.0, {"a": 10.0})
        fuse.now = 108.0
        fuse.meter(10.0)
        fuse.now = 112.0
        fuse.cars(10.0, {"a": 10.0})
        assert 10.0 + 10.0 + fuse.limit() <= 24.0 + MAX_RAISE_AMPS + 1e-9
    finally:
        fuse.stop()


async def test_a_car_whose_draw_swings_is_not_counted_twice(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 4 A of house and a car that asks for 16 A: 4 A is left for the battery whatever the car draws
        fuse.cars(-10.0, {"a": 6.0})
        fuse.now = 100.0
        fuse.meter(10.0)
        fuse.now = 105.0
        fuse.cars(0.0, {"a": 16.0})
        fuse.limiters[0].evaluate()
        fuse.now = 110.0
        fuse.cars(-10.0, {"a": 6.0})
        assert fuse.limit() == pytest.approx(4.0, abs=0.05)
    finally:
        fuse.stop()


async def test_a_car_whose_draw_is_no_longer_known_is_not_one_that_draws_nothing(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1, "battery_first")
    try:
        # 4 A of house and an idle car (it is in the table with zeros), and one that begins to draw 16 A. The meter shows none of it
        fuse.cars(0.0, {"a": 0.0, "b": 0.0})
        fuse.now = 100.0
        fuse.meter(4.0)
        fuse.now = 105.0
        fuse.cars(16.0, {"a": 16.0, "b": 0.0})
        # its sensor is unavailable: Cable Juice Planner leaves it out, and it hands nothing over
        fuse.now = 110.0
        fuse.cars(0.0, {"b": 0.0})
        assert 4.0 + 16.0 + fuse.limit() <= 24.0 + 1e-9
        fuse.now = 126.0
        fuse.meter(20.0)  # the meter shows it: the car that is still not known holds nothing back
        assert fuse.limit() == pytest.approx(4.0, abs=0.05)
    finally:
        fuse.stop()


async def test_a_car_whose_draw_is_known_again_counts_with_all_of_it(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1, "battery_first")
    try:
        fuse.cars(0.0, {})
        fuse.now = 100.0
        fuse.meter(4.0)
        fuse.now = 110.0
        fuse.cars(0.0, {"a": 16.0})  # (given nothing by its plan: it hands nothing over)
        assert 4.0 + 16.0 + fuse.limit() <= 24.0 + 1e-9
    finally:
        fuse.stop()


@pytest.mark.parametrize("draws", [{}, {"a": 0.0}], ids=["no_cars", "idle"])
async def test_cars_that_draw_nothing_hold_nothing_back(hass: HomeAssistant, monkeypatch, draws) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        fuse.cars(0.0, draws)
        fuse.now = 100.0
        fuse.meter(4.0)
        assert fuse.limit() == pytest.approx(20.0, abs=0.05)
    finally:
        fuse.stop()


@pytest.mark.parametrize("draws", [{"a": 16.0}, {}, None], ids=["each_car", "a_car_not_known", "share_only"])
async def test_after_a_restart_a_battery_starts_on_a_reading_from_after_it(hass: HomeAssistant, monkeypatch, draws) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 4 A of house. A car began to draw its 16 A before the restart, the meter does not show it yet
        GridPool.of(hass)._draws.clear()
        GridPool.of(hass)._shares.clear()
        fuse.now = 200.0
        fuse.cars(0.0, draws)
        fuse.now = 205.0
        fuse.meter(4.0)
        assert fuse.limit() == 0.0  # (a car whose draw is not known is not in the table: nothing says that it is there)
        fuse.now = 220.0
        fuse.meter(20.0)
        assert fuse.limit() == pytest.approx(4.0, abs=0.05)
    finally:
        fuse.stop()


def _cjp_entry(hass: HomeAssistant, state: ConfigEntryState, site: bool = False, disabled: bool = False) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=CJP_DOMAIN, data={"site": True} if site else {}, state=state, disabled_by=ConfigEntryDisabler.USER if disabled else None,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize(
    ("state", "running", "disabled", "held"),
    [
        (ConfigEntryState.NOT_LOADED, False, False, True),  # Home Assistant starts: its turn has not come
        (ConfigEntryState.LOADED, False, False, True),  # its cars are only calculated once Home Assistant runs
        (ConfigEntryState.SETUP_IN_PROGRESS, True, False, True),
        (ConfigEntryState.UNLOAD_IN_PROGRESS, True, False, True),
        (ConfigEntryState.SETUP_RETRY, True, False, True),
        (ConfigEntryState.SETUP_ERROR, True, False, False),
        (ConfigEntryState.FAILED_UNLOAD, True, False, False),
        (ConfigEntryState.NOT_LOADED, True, False, False),
        (ConfigEntryState.NOT_LOADED, False, True, False),  # the user disabled it
    ],
)
@pytest.mark.parametrize("which", ["site", "car"])
async def test_no_battery_starts_while_cable_juice_planner_is_loaded(hass: HomeAssistant, monkeypatch, state, running, disabled, held, which) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        _cjp_entry(hass, state, which == "site", disabled)
        if which == "car":
            _cjp_entry(hass, ConfigEntryState.LOADED if running else ConfigEntryState.SETUP_ERROR, True)
        elif state is not ConfigEntryState.LOADED:
            hass.data[CJP_DOMAIN].pop("site")  # (its site is there only while it is loaded)
        if not running:
            hass.set_state(CoreState.starting)
        # 4 A of house, and a car that just began to draw 16 A: only its own sensor shows it
        fuse.now = 100.0
        fuse.meter(4.0)
        assert fuse.limit() == pytest.approx(0.0 if held else 20.0, abs=0.05)
        # it never comes: the meter is all there is then, as without Cable Juice Planner
        for fuse.now in range(110, 400, 10):
            fuse.power(0, 0.0)
            fuse.meter(4.0)
            assert (fuse.limit() == 0.0) is held, fuse.now
        fuse.now = 400.0
        fuse.meter(4.0)
        assert fuse.limit() > 0.0
    finally:
        hass.set_state(CoreState.running)
        fuse.stop()


async def test_cable_juice_planner_that_keeps_retrying_does_not_hold_a_battery_for_ever(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        site = _cjp_entry(hass, ConfigEntryState.SETUP_RETRY, True)
        running = hass.data[CJP_DOMAIN].pop("site")
        limits = {}
        for step in range(60):
            fuse.now = 100.0 + 10 * step
            site.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS if step % 3 else ConfigEntryState.SETUP_RETRY)
            fuse.power(0, 0.0)
            fuse.meter(4.0)
            limits[fuse.now] = fuse.limit()
        assert {at for at, limit in limits.items() if limit <= 0} == {at for at in limits if at < 400}
        # it came at last. The next time it is loaded again counts from the start, and the limit that is held stays
        site.mock_state(hass, ConfigEntryState.LOADED)
        hass.data[CJP_DOMAIN]["site"] = running
        fuse.now += 10.0
        fuse.meter(4.0)
        held = fuse.limit()
        assert held > 0
        site.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
        hass.data[CJP_DOMAIN].pop("site")
        assert fuse.limit() == held
        fuse.data[0]["powerwall_action"] = "idle"
        fuse.limiters[0].evaluate()
        fuse.now += 10.0
        fuse.meter(4.0)
        assert fuse.limit() == 0.0
    finally:
        fuse.stop()


@pytest.mark.parametrize(
    ("tells", "given_again", "starts"),
    [
        (True, False, True),
        (True, True, False),  # what the cars are given changed while the share was gone: it may hide a car that draws it at once
        (False, False, False),  # an older Cable Juice Planner: nothing tells what the cars did meanwhile
    ],
)
async def test_a_share_that_is_gone_for_a_moment_again_and_again(hass: HomeAssistant, monkeypatch, tells, given_again, starts) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 4 A of house and a car that draws 6 A. The sensor of L3 drops out 5 s of every 25 s: Cable Juice Planner then gives no
        # share, and the battery is on L1
        draws = {"a": 6.0} if tells else None
        fuse.allocated = 1380
        fuse.cars(0.0, draws)
        started = []
        for fuse.now in range(5, 605, 5):
            gone = fuse.now % 25 == 0
            fuse.allocated = 0 if gone and given_again else 1380
            fuse.cars(None if gone else 0.0, draws)
            fuse.meter(10.0)
            if fuse.now >= 100 and not gone:
                started.append(fuse.limit() > 0)
        assert all(started) if starts else not any(started)
    finally:
        fuse.stop()


async def test_a_waiting_car_keeps_its_room_while_the_share_is_gone(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 4 A of house, and a car ahead of the battery waits for 16 A. Then the sensor of L3 drops out, and there is no share
        fuse.allocated = 0
        fuse.cars(-16.0, {"a": 0.0})
        fuse.now = 100.0
        fuse.meter(4.0)
        fuse.now = 105.0
        fuse.cars(None, {"a": 0.0})
        assert 0.0 < fuse.limit() <= 24.0 - 4.0 - 16.0 + 1e-9
        # but not for ever: what it waited for is not known any more
        limits = {}
        for fuse.now in range(110, 700, 10):
            fuse.power(0, fuse.limit())
            fuse.meter(4.0 + fuse.limit())
            limits[fuse.now] = fuse.limit()
        assert max(limit for at, limit in limits.items() if at <= 400) <= 4.0 + 1e-9
        assert limits[690] > 4.0
    finally:
        fuse.stop()


async def test_a_car_that_begins_while_the_share_is_gone_counts(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        fuse.allocated = 3680
        fuse.cars(-10.0, {"a": 6.0})
        fuse.now = 100.0
        fuse.meter(10.0)
        fuse.now = 105.0
        fuse.cars(None, {"a": 6.0})
        fuse.now = 108.0
        fuse.cars(None, {"a": 16.0})
        assert 4.0 + 16.0 + fuse.limit() <= 24.0 + 1e-9
        fuse.now = 110.0
        fuse.cars(0.0, {"a": 16.0})
        assert fuse.limit() == pytest.approx(4.0, abs=0.05)
    finally:
        fuse.stop()


async def test_a_limit_already_given_is_not_cut_for_a_car_that_begins(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        fuse.cars(0.0, {"a": 0.0})
        fuse.now = 100.0
        fuse.meter(4.0)
        assert fuse.limit() == pytest.approx(20.0, abs=0.05)
        fuse.now = 130.0
        fuse.power(0, 20.0)
        fuse.meter(24.0)
        fuse.now = 135.0
        fuse.cars(0.0, {"a": 16.0})  # its own sensor shows it, the meter does not
        assert fuse.limit() == pytest.approx(20.0, abs=0.05)
        fuse.now = 137.0
        fuse.meter(40.0)  # now it does
        assert fuse.limit() == pytest.approx(4.0, abs=0.05)
    finally:
        fuse.stop()


async def test_a_discharge_that_ended_while_its_sensor_had_no_number(hass: HomeAssistant, monkeypatch) -> None:
    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        # 14 A of house, of which it covers 8 A
        fuse.now = 100.0
        fuse.power(0, -8.0)
        fuse.now = 130.0
        fuse.meter(6.0)
        fuse.now = 132.0
        hass.states.async_set("sensor.b0", "unavailable", timestamp=fuse.utc().timestamp())
        fuse.now = 135.0
        fuse.power(0, 0.0)
        assert fuse.limit() == pytest.approx(10.0, abs=0.05)
    finally:
        fuse.stop()


@pytest.mark.parametrize("name", ["cars_unshown", "share_unshown", "cjp_cars_draw", "_keep"])
async def test_an_error_in_what_the_cars_draw_gives_no_room(hass: HomeAssistant, monkeypatch, name) -> None:
    def broken(*_args) -> None:
        raise ValueError("broken")

    fuse = _Fuse(hass, monkeypatch, 1)
    try:
        fuse.now = 100.0
        fuse.meter(4.0)
        assert fuse.limit() > 0
        monkeypatch.setattr(f"custom_components.battmind.coordinator.grid_limit.{name}", broken)
        fuse.cars(0.0, {"a": 16.0} if name == "cars_unshown" else None)  # (the signal of Cable Juice Planner is not disturbed)
        assert fuse.limit() == 0.0
    finally:
        fuse.stop()
