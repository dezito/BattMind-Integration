"""The flexible loads under the main fuse, the pure rules (utils/flexible_fuse.py) and the batteries' side of them
(utils/grid_limit.py): when a due load may start, what a load just started keeps free, and who gives way in an overload."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.utils import flexible_fuse as rules
from custom_components.battmind.utils import grid_limit
from custom_components.battmind.utils.flexible import FlexibleSettings, PriceSlot, RunState, plan_flexible
from custom_components.battmind.utils.flexible_fuse import Demand, FuseRules, Supply
from custom_components.battmind.utils.grid_limit import Battery, FuseSettings, LimitState, allocate

V = 230.0
FUSES = (25.0, 25.0, 25.0)
ALL = (0, 1, 2)


def _load(key: str = "pool", phases: tuple[int, ...] = (0,), amps: float = 10.0, pausable: bool = True, due: bool = True, spare: float = 0.0) -> Demand:
    return Demand(key, phases, amps, rules.start_amps(amps), pausable, due, spare)


def _supply(readings, *, draw=(0.0, 0.0, 0.0), fuses=FUSES, **more) -> Supply:
    """draw: what batteries and cars take of the readings (so `use` is the house and the loads)."""
    use = [None if reading is None or taken is None else reading - taken for reading, taken in zip(readings, draw)]
    return Supply(fuses=fuses, margin=1.0, readings=list(readings), use=use, **more)


def _status(fuse: FuseRules, key: str = "pool") -> tuple[str, str | None]:
    return fuse.states[key].status, fuse.states[key].reason


def _running(load: Demand, reading: float = 5.0) -> FuseRules:
    """The rules with a load that runs and is on the meter."""
    fuse = FuseRules()
    fuse.adopt(load.key)
    fuse.step([load], _supply([reading] * 3), 0.0)
    assert _status(fuse, load.key) == ("running", None)
    return fuse


# --------------------------------------------------------------------------- #
# The current of a load
# --------------------------------------------------------------------------- #


def test_the_current_per_phase_and_what_a_start_needs() -> None:
    assert rules.load_amps(2.3, (0,), V) == pytest.approx(10.0)
    assert rules.load_amps(6.9, ALL, V) == pytest.approx(10.0)
    assert rules.start_amps(10.0) == pytest.approx(12.0)  # a fifth more
    assert rules.start_amps(1.0) == pytest.approx(2.0)  # at least 1 A
    assert rules.start_amps(40.0) == pytest.approx(43.0)  # at most 3 A
    assert rules.fits_ever(24.0, (0,), FUSES, 1.0) and not rules.fits_ever(24.1, (0,), FUSES, 1.0)
    assert not rules.fits_ever(16.0, ALL, (25.0, 16.0, 25.0), 1.0)  # the smallest fuse of its phases


def test_a_late_run_gets_an_edge_where_it_ends_and_no_other_price() -> None:
    day = datetime.datetime(2026, 12, 17)
    hour = datetime.timedelta(hours=1)
    slots = [PriceSlot(day + index * hour, day + (index + 1) * hour, float(index)) for index in range(6)]
    now = day + datetime.timedelta(hours=1, minutes=3)
    cut = rules.slots_from_now(slots, now, 7200.0)
    edge = day + datetime.timedelta(hours=3, minutes=3)
    assert cut == [*slots[:3], PriceSlot(slots[3].start, edge, 3.0), PriceSlot(edge, slots[3].end, 3.0), *slots[4:]]
    assert rules.slots_from_now(slots, now, 600.0)[1].end == now + datetime.timedelta(minutes=10)  # inside the slot going on
    assert rules.slots_from_now(slots, now, 3600.0 * 9) == slots  # past the prices
    assert rules.slots_from_now(slots, day - hour, 7200.0) == slots  # no price now
    assert rules.slots_from_now([], now, 7200.0) == []


# --------------------------------------------------------------------------- #
# The start
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("readings", "phases", "status"),
    [
        ((12.0, 24.0, 24.0), (0,), ("running", None)),  # 25 - 1 - 12 = 12 A: exactly what it needs
        ((12.1, 0.0, 0.0), (0,), ("waiting", "no_room")),
        ((23.0, 0.0, 0.0), (0,), ("waiting", "no_room")),  # the free phases do not help a load on L1
        ((23.0, 5.0, 23.0), (1,), ("running", None)),
        ((5.0, 5.0, 13.0), ALL, ("waiting", "no_room")),  # three phases: every one must have the room
        ((None, 5.0, 5.0), (1,), ("running", None)),  # only its own phases have to be measured
        ((5.0, None, 5.0), (1,), ("waiting", "no_measurement")),
        ((5.0, 5.0, None), ALL, ("waiting", "no_measurement")),
    ],
)
def test_a_due_load_starts_only_with_room_on_its_own_phases(readings, phases, status) -> None:
    fuse = FuseRules()
    fuse.step([_load(phases=phases)], _supply(readings), 0.0)
    assert _status(fuse) == status


def test_a_smaller_fuse_on_one_phase_counts_for_that_phase() -> None:
    fuse = FuseRules()
    fuse.step([_load(phases=(1,))], _supply((5.0, 5.0, 5.0), fuses=(25.0, 16.0, 25.0)), 0.0)
    assert _status(fuse) == ("waiting", "no_room")  # 16 - 1 - 5 = 10 A
    fuse.step([_load(phases=(1,), amps=20.0)], _supply((0.0, 0.0, 0.0), fuses=(25.0, 16.0, 25.0)), 10.0)
    assert _status(fuse) == ("waiting", "too_big")


def test_what_the_batteries_and_cars_were_given_is_no_room() -> None:
    fuse = FuseRules()
    fuse.step([_load()], _supply((5.0, 5.0, 5.0), unseen=[8.0, 0.0, 0.0]), 0.0)
    assert _status(fuse) == ("waiting", "no_room")


def test_a_load_that_waited_needs_the_room_for_a_minute() -> None:
    fuse, load = FuseRules(), _load()
    fuse.step([load], _supply((20.0, 0.0, 0.0)), 0.0)
    for now in (10.0, 40.0, 69.0):
        fuse.step([load], _supply((5.0, 0.0, 0.0)), now)
        assert _status(fuse) == ("waiting", "no_room")
    fuse.step([load], _supply((14.0, 0.0, 0.0)), 69.5)  # the kettle: the minute starts again
    fuse.step([load], _supply((5.0, 0.0, 0.0)), 80.0)
    fuse.step([load], _supply((5.0, 0.0, 0.0)), 139.0)
    assert _status(fuse) == ("waiting", "no_room")
    fuse.step([load], _supply((5.0, 0.0, 0.0)), 140.0)
    assert _status(fuse) == ("running", None)


def test_two_loads_with_room_for_one_and_the_one_with_the_least_time_goes_first() -> None:
    first, second = _load("pool", spare=7200.0), _load("heater", spare=600.0)
    fuse = FuseRules()
    fuse.step([first, second], _supply((8.0, 0.0, 0.0)), 0.0)  # 16 A free, each needs 12 A
    assert _status(fuse, "heater") == ("running", None) and _status(fuse, "pool")[0] == "waiting"
    # not on the meter yet: its room is not free, however long it takes
    for now in (30.0, 90.0, 300.0):
        fuse.step([first, second], _supply((8.0, 0.0, 0.0)), now)
        assert _status(fuse, "pool") == ("waiting", "no_room")
    # on the meter: counted once, and still no room
    for now in (310.0, 345.0, 420.0):
        fuse.step([first, second], _supply((18.0, 0.0, 0.0)), now)
        assert _status(fuse, "pool") == ("waiting", "no_room")


def test_two_loads_with_room_for_both_start_one_after_the_other() -> None:
    loads = [_load("pool", amps=5.0), _load("heater", amps=5.0, spare=100.0)]
    fuse = FuseRules()
    fuse.step(loads, _supply((5.0, 0.0, 0.0)), 0.0)
    assert _status(fuse, "pool") == ("running", None) and _status(fuse, "heater") == ("waiting", "one_at_a_time")
    fuse.step(loads, _supply((5.0, 0.0, 0.0)), 20.0)
    assert _status(fuse, "heater") == ("running", None)


def test_a_smaller_load_passes_one_that_does_not_fit() -> None:
    fuse = FuseRules()
    fuse.step([_load("big", amps=20.0), _load("small", amps=2.0, spare=9000.0)], _supply((10.0, 0.0, 0.0)), 0.0)
    assert _status(fuse, "big") == ("waiting", "no_room") and _status(fuse, "small") == ("running", None)


def test_a_load_just_started_is_reserved_until_the_meter_shows_it_and_then_counted_once() -> None:
    fuse, load = FuseRules(), _load()
    fuse.step([load], _supply((5.0, 5.0, 5.0)), 0.0)
    assert fuse.reserve(_supply((5.0, 5.0, 5.0))) == [12.0, 0.0, 0.0]
    # half of it on the meter: the other half is kept
    assert fuse.reserve(_supply((11.0, 5.0, 5.0)))[0] == pytest.approx(6.0)
    # a battery that takes more meanwhile is not the load
    assert fuse.reserve(_supply((11.0, 5.0, 5.0), draw=(6.0, 0.0, 0.0)))[0] == pytest.approx(12.0)
    # a battery with an unknown power: nothing can be told, all of it is kept
    assert fuse.reserve(_supply((20.0, 5.0, 5.0), draw=(None, 0.0, 0.0)))[0] == pytest.approx(12.0)
    for now in (10.0, 39.0):
        fuse.step([load], _supply((15.0, 5.0, 5.0)), now)
        assert fuse.reserve(_supply((15.0, 5.0, 5.0)))[0] == pytest.approx(2.0)
    fuse.step([load], _supply((15.0, 5.0, 5.0)), 40.0)
    assert fuse.reserve(_supply((15.0, 5.0, 5.0))) == [0.0, 0.0, 0.0]


def test_a_load_that_never_draws_keeps_its_room_for_a_quarter_of_an_hour() -> None:
    fuse, load, quiet = FuseRules(), _load(), _supply((5.0, 5.0, 5.0))
    fuse.step([load], quiet, 0.0)
    fuse.step([load], quiet, rules.RESERVE_SECONDS - 1.0)
    assert fuse.reserve(quiet)[0] == 12.0
    fuse.step([load], quiet, float(rules.RESERVE_SECONDS))
    assert fuse.reserve(quiet)[0] == 0.0


def test_a_load_that_may_not_be_paused_keeps_its_room_until_the_meter_shows_it_or_it_is_off() -> None:
    """A washing machine that fills and soaks for 20 minutes: nothing stops it when it takes its 10 A at last."""
    quiet = _supply((5.0, 0.0, 0.0))
    wash, pool = _load("wash", pausable=False), _load("pool", spare=1.0)
    fuse = FuseRules()
    fuse.step([wash, _load("pool", due=False)], quiet, 0.0)
    fuse.step([wash, pool], quiet, 1200.0)
    assert _status(fuse) == ("waiting", "no_room") and fuse.reserve(quiet)[0] == 12.0  # 5 + 10 + 12 A is above 24 A
    # the meter shows it: counted once, and the pool has to wait for real room
    for now in (1300.0, 1300.0 + rules.SHOWN_SECONDS):
        fuse.step([wash, pool], _supply((15.0, 0.0, 0.0)), now)
    assert fuse.reserve(_supply((15.0, 0.0, 0.0)))[0] == 0.0
    # and one that was never shown leaves its room when it is off
    fuse = FuseRules()
    fuse.step([wash], quiet, 0.0)
    fuse.step([wash], quiet, 5000.0)
    assert fuse.reserve(quiet)[0] == 12.0
    fuse.step([_load("wash", pausable=False, due=False)], quiet, 5010.0)
    assert fuse.reserve(quiet)[0] == 0.0


def test_a_load_that_may_not_be_paused_and_was_taken_over_long_after_its_start_keeps_its_room_too() -> None:
    quiet = _supply((5.0, 0.0, 0.0))
    for pausable, kept in ((False, 12.0), (True, 0.0)):
        fuse, load = FuseRules(), _load(pausable=pausable)
        fuse.adopt(load.key, 0.0)
        fuse.step([load], quiet, 2000.0)
        assert _status(fuse) == ("running", None) and fuse.reserve(quiet)[0] == kept


def test_a_load_that_leaves_right_after_its_start_does_not_eat_the_others_reserve() -> None:
    fuse = FuseRules()
    first, second = _load("a", amps=5.0), _load("b", amps=5.0, spare=1.0)
    fuse.step([first, second], _supply((5.0, 0.0, 0.0)), 0.0)
    fuse.step([first, second], _supply((9.0, 0.0, 0.0)), 20.0)  # a shows 4 A, b starts
    assert _status(fuse, "b") == ("running", None)
    gone = _load("a", amps=5.0, due=False)
    fuse.step([gone, second], _supply((9.0, 0.0, 0.0)), 25.0)  # a is off, still on the meter: b's 6 A are all kept
    assert fuse.reserve(_supply((9.0, 0.0, 0.0)))[0] == pytest.approx(6.0)
    fuse.step([gone, second], _supply((5.0, 0.0, 0.0)), 30.0)  # gone from the meter
    assert fuse.reserve(_supply((10.0, 0.0, 0.0)))[0] == pytest.approx(1.0)  # b's own 5 A


# --------------------------------------------------------------------------- #
# The overload: the batteries, then the cars, then the loads
# --------------------------------------------------------------------------- #


def test_without_a_battery_or_a_car_the_load_is_paused_at_once() -> None:
    load = _load()
    fuse = _running(load)
    fuse.step([load], _supply((24.0, 0.0, 0.0)), 10.0)
    assert _status(fuse) == ("running", None)  # at the limit, not above it
    fuse.step([load], _supply((24.1, 0.0, 0.0)), 20.0)
    assert _status(fuse) == ("paused", "overload")


def test_an_overload_on_another_phase_does_not_pause_the_load() -> None:
    load = _load(phases=(1,))
    fuse = _running(load)
    fuse.step([load], _supply((40.0, 20.0, 40.0)), 10.0)
    assert _status(fuse) == ("running", None)


def test_the_battery_gives_way_first_then_the_cars_and_the_load_last() -> None:
    load = _load()
    over = {"batteries": [5.0, 0.0, 0.0], "cars": [6.0, 0.0, 0.0]}
    fuse = _running(load)
    for now in (100.0, 119.0, 139.0):  # 4 A over: the battery's 5 A cover it, after 20 s the cars' 6 A do
        fuse.step([load], _supply((28.0, 0.0, 0.0), **over), now)
        assert _status(fuse) == ("running", None), now
    fuse.step([load], _supply((28.0, 0.0, 0.0), **over), 140.0)
    assert _status(fuse) == ("paused", "overload")


def test_only_a_battery_is_waited_for_a_shorter_time() -> None:
    load = _load()
    fuse = _running(load)
    fuse.step([load], _supply((28.0, 0.0, 0.0), batteries=[5.0, 0.0, 0.0]), 100.0)
    fuse.step([load], _supply((28.0, 0.0, 0.0), batteries=[5.0, 0.0, 0.0]), 119.0)
    assert _status(fuse) == ("running", None)
    fuse.step([load], _supply((28.0, 0.0, 0.0), batteries=[5.0, 0.0, 0.0]), 120.0)
    assert _status(fuse) == ("paused", "overload")


def test_an_overload_the_battery_solved_starts_its_time_again_after_45_seconds() -> None:
    load = _load()
    battery = {"batteries": [5.0, 0.0, 0.0]}
    for gone, status in ((45, "running"), (40, "paused")):  # how long the phase is within its limit
        fuse = _running(load)
        fuse.step([load], _supply((28.0, 0.0, 0.0), **battery), 100.0)
        for now in range(115, 115 + gone + 1, 5):
            fuse.step([load], _supply((23.0, 0.0, 0.0)), float(now))
        fuse.step([load], _supply((26.0, 0.0, 0.0), **battery), 180.0)
        fuse.step([load], _supply((26.0, 0.0, 0.0), **battery), 199.0)
        assert _status(fuse)[0] == status


@pytest.mark.parametrize("dip", [23.0, 24.0, None])
def test_an_overload_that_flickers_is_one_overload(dip) -> None:
    """A car that says it gives way and does not: 28 A for 35 s, one reading at or below the limit (or none), and again."""
    load = _load(pausable=True)
    other = _load("wash", amps=2.0, pausable=False)
    fuse = _running(load)
    fuse.adopt("wash")
    first = None
    for now in range(100, 1000, 5):
        reading = dip if (now - 100) % 40 == 35 else 28.0
        if reading is None:  # (no reading would pause the load at once: it is taken over again after it, so the count alone is seen)
            fuse.step([other], _supply((None, 0.0, 0.0)), float(now))
            fuse.adopt(load.key)
            continue
        fuse.step([load, other], _supply((reading, 0.0, 0.0), cars=[6.0, 0.0, 0.0]), float(now))
        if _status(fuse)[0] == "paused":
            first = now
            break
    assert first is not None and first - 100 == rules.CARS_SECONDS + 5  # the dip is not counted, and ends nothing


def test_an_overload_that_flickers_after_a_pause_pauses_every_load() -> None:
    """The first pause was of a load that took nothing (a warm water heater)."""
    loads = [_load("heater", amps=5.0), _load("pump", amps=9.0), _load("boiler", amps=8.0)]
    fuse = FuseRules()
    for load in loads:
        fuse.adopt(load.key)
    for now, reading in ((100.0, 27.0), (110.0, 23.0), (121.0, 27.0)):
        fuse.step(loads, _supply((reading, 0.0, 0.0)), now)
    assert [_status(fuse, load.key)[0] for load in loads] == ["paused", "paused", "paused"]


def test_what_the_battery_and_the_cars_cannot_cover_pauses_the_load_at_once() -> None:
    load = _load()
    fuse = _running(load)
    fuse.step([load], _supply((30.0, 0.0, 0.0), batteries=[2.0, 0.0, 0.0], cars=[1.0, 0.0, 0.0]), 100.0)  # 6 A over
    assert _status(fuse) == ("paused", "overload")


def test_far_above_the_fuse_nothing_is_waited_for() -> None:
    loads = [_load("pool", amps=5.0), _load("heater", amps=5.0), _load("wash", amps=5.0, pausable=False), _load("other", phases=(1,))]
    fuse = FuseRules()
    for load in loads:
        fuse.adopt(load.key)
    fuse.step(loads, _supply((31.3, 0.0, 0.0), batteries=[20.0, 0.0, 0.0]), 0.0)  # 1.25 x 25 A = 31.25 A
    assert [_status(fuse, load.key)[0] for load in loads] == ["paused", "paused", "running", "running"]
    assert _status(fuse, "wash") == ("running", "overload")  # told, never stopped


def test_only_as_many_loads_as_needed_are_paused() -> None:
    loads = [_load("a", amps=3.0), _load("b", amps=6.0), _load("c", amps=9.0)]
    fuse = FuseRules()
    for load in loads:
        fuse.adopt(load.key)
    fuse.step(loads, _supply((29.0, 0.0, 0.0)), 0.0)  # 5 A over: b alone covers it
    assert [_status(fuse, key)[0] for key in "abc"] == ["running", "paused", "running"]
    # what b took is still on the meter for a moment: nobody else is paused for it
    fuse.step(loads, _supply((29.0, 0.0, 0.0)), 10.0)
    assert [_status(fuse, key)[0] for key in "abc"] == ["running", "paused", "running"]
    # it did not help (b took nothing just then): nobody knows what the others take, so all of them go
    fuse.step(loads, _supply((29.0, 0.0, 0.0)), 20.0)
    assert [_status(fuse, key)[0] for key in "abc"] == ["paused", "paused", "paused"]


def test_a_load_just_started_is_paused_with_the_one_that_covers_the_overload() -> None:
    old, new = _load("old", amps=8.0), _load("new", amps=5.0)
    fuse = FuseRules()
    fuse.adopt("old")
    fuse.step([old, new], _supply((10.0, 0.0, 0.0)), 0.0)
    assert _status(fuse, "new") == ("running", None)
    fuse.step([old, new], _supply((26.0, 0.0, 0.0), draw=(16.0, 0.0, 0.0)), 5.0)  # 2 A over, nothing of it is the new one's
    assert _status(fuse, "new")[0] == "paused" and _status(fuse, "old")[0] == "paused"


def test_a_load_that_may_not_be_paused_goes_on_without_readings_too() -> None:
    load = _load(pausable=False)
    fuse = _running(load)
    fuse.step([load], _supply((None, 0.0, 0.0)), 10.0)
    assert _status(fuse) == ("running", "no_measurement")
    fuse.step([load], _supply((5.0, 0.0, 0.0)), 20.0)
    assert _status(fuse) == ("running", None)


def test_missing_readings_and_a_lost_grid_pause_a_running_load_at_once() -> None:
    for supply, reason in (
        (_supply((None, 0.0, 0.0)), "no_measurement"),
        (_supply((0.0, 0.0, 0.0), islanded=True), "islanded"),
    ):
        load = _load()
        fuse = _running(load)
        fuse.step([load], supply, 10.0)
        assert _status(fuse) == ("paused", reason)
        # back: not before the pause is over and the room has lasted a minute
        fuse.step([load], _supply((5.0, 0.0, 0.0)), 609.0)
        assert _status(fuse) == ("paused", reason)
        fuse.step([load], _supply((5.0, 0.0, 0.0)), 610.0)
        assert _status(fuse) == ("waiting", "no_room")
        fuse.step([load], _supply((5.0, 0.0, 0.0)), 670.0)
        assert _status(fuse) == ("running", None)


def test_a_house_near_the_limit_does_not_switch_the_load_on_and_off() -> None:
    """An hour with a house load that comes and goes every 90 s: the load is on at most once per pause and minute."""
    load, fuse = _load(), FuseRules()
    starts, was = 0, False
    for second in range(0, 3600, 5):
        house = 15.0 if (second // 90) % 2 else 11.0
        fuse.step([load], _supply((house + (10.0 if was else 0.0), 0.0, 0.0)), float(second))
        on = _status(fuse)[0] == "running"
        starts += on and not was
        was = on
    assert 1 <= starts <= 6


def test_a_pause_lasts_its_minimum_also_when_the_plan_stops_and_starts_meanwhile() -> None:
    load = _load()
    fuse = _running(load)
    fuse.step([load], _supply((26.0, 0.0, 0.0)), 10.0)
    fuse.step([_load(due=False)], _supply((5.0, 0.0, 0.0)), 20.0)
    assert _status(fuse) == ("ready", None)
    fuse.step([load], _supply((5.0, 0.0, 0.0)), 30.0)
    assert _status(fuse) == ("paused", "overload")


def test_a_failed_check_starts_nothing_and_pauses_what_may_be_paused() -> None:
    loads = [_load("pool"), _load("wash", pausable=False), _load("heater")]
    fuse = FuseRules()
    fuse.adopt("pool")
    fuse.adopt("wash")
    fuse.fail(loads, 0.0)
    assert [_status(fuse, load.key) for load in loads] == [("paused", "error"), ("running", "error"), ("waiting", "error")]


def test_the_longest_overload_is_what_the_docs_say() -> None:
    """A battery and a car that say they give way and don't, warm water heaters that take nothing but count with all of their
    current, and a pump. Judged every 10 s, at every moment the overload can begin: the pump is off within 80 s."""
    longest = 0.0
    for begins in range(1, 11):
        loads = [_load("heater", amps=5.0), _load("boiler", amps=6.0), _load("pump", amps=9.0)]
        fuse = FuseRules()
        for load in loads:
            fuse.adopt(load.key)
        supply = _supply((30.0, 0.0, 0.0), batteries=[7.0, 0.0, 0.0], cars=[8.0, 0.0, 0.0])
        fuse.step(loads, supply, float(begins))  # the report that shows it
        first = None
        for now in range(10, 200, 10):
            fuse.step(loads, supply, float(now) + 0.5)
            paused = [load.key for load in loads if _status(fuse, load.key)[0] == "paused"]
            if paused and first is None:
                first = now + 0.5 - begins
                assert len(paused) == 1 and 40 <= first <= 50
            if len(paused) == 3:
                longest = max(longest, now + 0.5 - begins)
                break
        else:
            raise AssertionError("never all paused")
    assert 60 < longest <= 80  # (a timer that is a little late takes the second wait to the next turn too)


def test_a_load_taken_over_counts_as_one_just_started_until_a_quarter_of_an_hour_after_its_start() -> None:
    load, quiet = _load(), _supply((15.0, 0.0, 0.0))
    fuse = FuseRules()
    fuse.adopt(load.key, 100.0)
    fuse.step([load], quiet, 400.0)
    assert _status(fuse) == ("running", None) and fuse.reserve(quiet)[0] == 12.0
    fuse.step([load], quiet, 100.0 + rules.RESERVE_SECONDS)
    assert fuse.reserve(quiet)[0] == 0.0


def test_a_load_taken_over_because_its_sensor_said_on_starts_like_any_other_when_it_says_off() -> None:
    from dataclasses import replace

    wash = _load("wash", pausable=False)
    fuse = FuseRules()
    fuse.adopt("wash")
    fuse.step([wash], _supply((23.0, 0.0, 0.0)), 0.0)
    assert _status(fuse, "wash") == ("running", None)
    fuse.step([replace(wash, off=True)], _supply((23.0, 0.0, 0.0)), 10.0)
    assert _status(fuse, "wash") == ("waiting", "no_room") and fuse.reserve(_supply((23.0, 0.0, 0.0)))[0] == 0.0
    fuse.step([replace(wash, off=True)], _supply((5.0, 0.0, 0.0)), 20.0)
    fuse.step([replace(wash, off=True)], _supply((5.0, 0.0, 0.0)), 80.0)
    assert _status(fuse, "wash") == ("running", None)  # started: its sensor says on a moment later, and off is no news until then
    fuse.step([replace(wash, off=True)], _supply((15.0, 0.0, 0.0)), 90.0)
    assert _status(fuse, "wash") == ("running", None)


def test_nothing_starts_while_the_cars_are_not_known_and_what_runs_goes_on() -> None:
    fuse = _running(_load())
    fuse.step([_load(), _load("heater", phases=(1,))], _supply((5.0, 5.0, 5.0), cars_run=True, cars_unknown=True), 100.0)
    assert _status(fuse) == ("running", None) and _status(fuse, "heater") == ("waiting", "no_measurement")


def test_the_reserve_of_a_load_ends_also_when_others_start_after_it() -> None:
    first, second, quiet = _load("a", amps=4.0), _load("b", amps=4.0, due=False), _supply((5.0, 0.0, 0.0))
    fuse = FuseRules()
    fuse.step([first, second], quiet, 0.0)
    second = _load("b", amps=4.0)
    fuse.step([first, second], quiet, 800.0)
    assert fuse.reserve(quiet)[0] == pytest.approx(10.0)
    fuse.step([first, second], quiet, float(rules.RESERVE_SECONDS))
    assert fuse.reserve(quiet)[0] == pytest.approx(5.0)


def test_nothing_is_shown_while_a_battery_or_a_car_cannot_be_told_apart() -> None:
    load = _load()
    unknown = Supply(fuses=FUSES, margin=1.0, readings=[15.0, 5.0, 5.0], use=[None, 5.0, 5.0])
    fuse = FuseRules()
    fuse.step([load], _supply((5.0, 5.0, 5.0)), 0.0)
    for now in range(10, 200, 10):
        fuse.step([load], unknown, float(now))
        assert fuse.reserve(unknown)[0] == 12.0
    fuse.step([load], _supply((15.0, 5.0, 5.0)), 200.0)
    fuse.step([load], unknown, 215.0)  # unknown for a moment: what was shown before counts on
    fuse.step([load], _supply((15.0, 5.0, 5.0)), 230.0)
    assert fuse.reserve(_supply((15.0, 5.0, 5.0)))[0] == 0.0


def test_the_sun_that_a_battery_took_is_not_taken_for_the_load() -> None:
    """A cloud: the battery takes 10 A less, the meter stands still, and the house without the battery "rises" by 10 A."""
    load, fuse = _load(), FuseRules()
    fuse.step([load], _supply((5.0, 0.0, 0.0), draw=(10.0, 0.0, 0.0)), 0.0)
    for now in (10.0, 60.0):
        fuse.step([load], _supply((5.0, 0.0, 0.0)), now)
    assert fuse.reserve(_supply((5.0, 0.0, 0.0)))[0] == 12.0


def test_the_room_a_car_keeps_has_its_own_reason() -> None:
    fuse = FuseRules()
    fuse.step([_load()], _supply((5.0, 5.0, 5.0), unseen=[16.0, 0.0, 0.0], cars_unseen=[16.0, 0.0, 0.0]), 0.0)
    assert _status(fuse) == ("waiting", "kept_for_car")
    fuse.step([_load()], _supply((13.0, 5.0, 5.0), unseen=[16.0, 0.0, 0.0], cars_unseen=[16.0, 0.0, 0.0]), 10.0)
    assert _status(fuse) == ("waiting", "no_room")  # there would be none without the car either


def test_a_start_needs_fresh_readings_on_its_own_phases() -> None:
    fuse = FuseRules()
    fuse.step([_load()], _supply((5.0, 5.0, 5.0), ages=[61.0, 0.0, 0.0]), 0.0)
    assert _status(fuse) == ("waiting", "no_measurement")
    fuse.step([_load("heater", phases=(1,))], _supply((5.0, 5.0, 5.0), ages=[299.0, 60.0, 299.0]), 0.0)
    assert _status(fuse, "heater") == ("running", None)


def test_a_load_kept_off_is_not_planned_on_coarser_prices() -> None:
    """5 minute prices, 3 hours in runs of 45 minutes and at most 4 starts: with the extra edge the calculation is too large, and the
    prices would be grouped."""
    import random

    chance = random.Random(1)
    chance.choice([5, 15])
    minute, day = datetime.timedelta(minutes=1), datetime.datetime(2026, 12, 17)
    slots = [PriceSlot(day + 5 * i * minute, day + 5 * (i + 1) * minute, round(chance.uniform(0.1, 3), 4)) for i in range(288)]
    settings = FlexibleSettings(hours=3, window_start=datetime.time(0), window_end=datetime.time(0), min_run_minutes=45, max_starts=4)
    now, state = day + datetime.timedelta(hours=2, minutes=3, seconds=20), RunState(0.0, None, 0)
    cut = rules.slots_from_now(slots, now, 3 * 3600.0)
    assert plan_flexible(now, slots, settings, state).resolution_minutes is None
    assert plan_flexible(now, cut, settings, state).resolution_minutes is not None
    plan = rules.plan_held(plan_flexible, slots, now, cut, settings, state)
    assert plan.resolution_minutes is None and plan.remaining_seconds == 0
    # with room in the calculation the edge is used
    quarter = [PriceSlot(day + 15 * i * minute, day + 15 * (i + 1) * minute, 0.1 if 8 <= i < 16 else 3.0) for i in range(96)]
    settings = FlexibleSettings(hours=2, window_start=datetime.time(0), window_end=datetime.time(0))
    plan = rules.plan_held(plan_flexible, quarter, now, rules.slots_from_now(quarter, now, 7200.0), settings, state)
    assert plan.runs[0][0] <= now and plan.runs[-1][1] == now + datetime.timedelta(hours=2)


# --------------------------------------------------------------------------- #
# The batteries' side
# --------------------------------------------------------------------------- #

L1 = FuseSettings(fuses=FUSES, margin=1.0, voltage=V, phases=(0,), max_power=5000.0, min_power=500.0, discharge_power=3000.0)
NO_SHARE = [0.0, 0.0, 0.0]


def test_a_battery_leaves_the_room_a_load_was_just_given_but_is_not_cut_for_it() -> None:
    start = allocate([Battery(L1, LimitState(), 0.0, True)], [5.0, 5.0, 5.0], NO_SHARE, 0.0, None, [12.0, 0.0, 0.0])
    assert start[0][0].amps == pytest.approx(7.0)  # 25 - 1 - 5 - 12
    held = LimitState(amps=10.0, changed_at=0.0, charging=True)
    for reserved, amps in (([14.0, 0.0, 0.0], 10.0), (None, 12.0), ([0.0, 14.0, 0.0], 12.0)):  # no raise; a raise; another phase
        (state, _result), = allocate([Battery(L1, held, 2300.0, True)], [12.0, 5.0, 5.0], NO_SHARE, 100.0, None, reserved)
        assert state.amps == pytest.approx(amps), reserved
    (state, _result), = allocate([Battery(L1, held, 2300.0, True)], [27.0, 5.0, 5.0], NO_SHARE, 100.0, None, [12.0, 0.0, 0.0])
    assert state.amps == pytest.approx(7.0)  # a real overload cuts by what the meter shows, not by the reserve too


def test_one_battery_with_nothing_reserved_keeps_its_limit() -> None:
    for state, reading in ((LimitState(), 5.0), (LimitState(amps=10.0, changed_at=0.0, charging=True), 26.0)):
        alone = allocate([Battery(L1, state, 2300.0, True)], [reading, 5.0, 5.0], NO_SHARE, 100.0)[0]
        beside = allocate([Battery(L1, state, 2300.0, True)], [reading, 5.0, 5.0], NO_SHARE, 100.0, None, [0.0, 0.0, 0.0])[0]
        assert alone[1] == beside[1] and alone[0].amps == beside[0].amps


def test_what_a_battery_may_take_without_the_meter_showing_it() -> None:
    fresh = [1.0, 1.0, 1.0]
    given = LimitState(amps=15.0, changed_at=90.0, charging=True)
    assert grid_limit.batteries_unseen([Battery(L1, given, 1150.0, True)], fresh, 100.0) == [pytest.approx(10.0), 0.0, 0.0]
    # a discharge hides 4 A; an unknown power is its whole discharge (and all it was given)
    assert grid_limit.batteries_unseen([Battery(L1, LimitState(), -920.0, False)], fresh, 100.0)[0] == pytest.approx(4.0)
    assert grid_limit.batteries_unseen([Battery(L1, given, None, True)], fresh, 100.0)[0] == pytest.approx(15.0 + 3000.0 / V)
    # its own power sensor shows the start before the meter does
    started = LimitState(amps=15.0, changed_at=90.0, charging=True, raised=15.0, since=90.0)
    assert grid_limit.batteries_unseen([Battery(L1, started, 3450.0, True)], fresh, 100.0)[0] == pytest.approx(15.0)
    assert grid_limit.batteries_draw([Battery(L1, given, 1150.0, True), Battery(L1, given, -460.0, False)]) == [pytest.approx(3.0), 0.0, 0.0]
    assert grid_limit.batteries_draw([Battery(L1, given, None, True)]) == [None, 0.0, 0.0]
    # only a battery that charges from the grid gives way; the sun's charge does not
    assert grid_limit.batteries_giving([Battery(L1, given, 1150.0, True), Battery(L1, given, 1150.0, False)]) == [pytest.approx(5.0), 0.0, 0.0]
    assert grid_limit.batteries_giving([Battery(L1, given, None, True)]) == [0.0, 0.0, 0.0]


def test_the_battery_does_not_take_a_paused_loads_room_back_until_it_lapses() -> None:
    load = _load()
    fuse = _running(load)
    fuse.step([load], _supply((26.0, 0.0, 0.0)), 10.0)
    free = _supply((5.0, 0.0, 0.0))
    assert fuse.reserved([load], free, 10.0) == [12.0, 0.0, 0.0]
    fuse.step([load], free, 300.0)
    assert fuse.reserved([load], free, 300.0) == [12.0, 0.0, 0.0]
    assert fuse.reserved([_load(due=False)], free, 300.0) == [0.0, 0.0, 0.0]  # not due any more: nothing is kept
    assert fuse.reserved([load], free, 10.0 + rules.CLAIM_SECONDS) == [0.0, 0.0, 0.0]


def test_a_battery_and_a_load_do_not_push_each_other_out() -> None:
    """A battery that follows its limit, a load of 10 A and an oven for two minutes: over the fuse only while the battery gives
    way, the load is paused at most once, and it gets its room back before the battery does."""
    load, fuse = _load(), FuseRules()
    battery, amps, was, switches, highest = LimitState(), 0.0, False, 0, 0.0
    log = []
    for second in range(0, 3600, 5):
        now = float(second)
        house = 14.0 if 600 <= second < 720 else 4.0
        meter = house + amps + (10.0 if was else 0.0)
        highest = max(highest, meter)
        readings = [meter, 0.0, 0.0]
        unit = Battery(L1, battery, amps * V, True, power_age=0.0)
        ages = [0.0, 0.0, 0.0]
        supply = _supply(
            readings, draw=(amps, 0.0, 0.0), unseen=grid_limit.batteries_unseen([unit], ages, now), batteries=grid_limit.batteries_giving([unit])
        )
        fuse.step([load], supply, now)
        (battery, result), = allocate([unit], readings, NO_SHARE, now, ages, fuse.reserved([load], supply, now))
        amps = result["power"] / V
        on = _status(fuse)[0] == "running"
        switches += on != was
        was = on
        log.append((second, on, round(amps, 1), meter))
    assert switches <= 3  # on, and at most one pause
    assert was and highest <= 35.0
    assert all(meter <= 24.01 for second, _on, _amps, meter in log if not 600 <= second < 660)
