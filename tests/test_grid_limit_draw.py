"""Main fuse protection of grid charging: what the batteries' and the cars' own sensors show before the meter does."""
from __future__ import annotations

import datetime
import math
from dataclasses import replace
from types import SimpleNamespace

import pytest

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.coordinator.grid_limit import GRID_LIMIT_KEY, GridChargeLimiter, GridPool, _keep
from custom_components.battmind.utils import grid_limit
from custom_components.battmind.utils.cjp import CJP_DOMAIN, CJP_SIGNAL_SITE_UPDATE, cjp_cars_draw
from custom_components.battmind.utils.grid_limit import MAX_RAISE_AMPS, LimitState

from .grid_limit_helpers import L1, NO_SHARE, SMALL, THREE, V, _site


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
