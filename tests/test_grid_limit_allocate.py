"""Main fuse protection of grid charging: several batteries that share one main fuse (utils/grid_limit/allocate.py)."""
from __future__ import annotations

import pytest

from custom_components.battmind.utils import grid_limit
from custom_components.battmind.utils.grid_limit import MAX_RAISE_AMPS, RAISE_SECONDS, SETTLE_SECONDS, FuseSettings, LimitState, next_limit

from .grid_limit_helpers import L1, L2, NO_SHARE, SMALL, THREE, V


# --------------------------------------------------------------------------- #
# Several batteries behind one main fuse (allocate)
# --------------------------------------------------------------------------- #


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
