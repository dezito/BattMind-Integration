"""Main fuse protection of grid charging: the limit of one battery (utils/grid_limit/), from the readings to a cut, a raise and a stop."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.battmind.coordinator.grid_limit import battery_charge_watt
from custom_components.battmind.utils import grid_limit
from custom_components.battmind.utils.grid_limit import (
    MAX_RAISE_AMPS,
    RAISE_SECONDS,
    SETTLE_SECONDS,
    FuseSettings,
    LimitState,
    next_limit,
    phase_amps,
)

from .grid_limit_helpers import L2, NO_SHARE, THREE, V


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
