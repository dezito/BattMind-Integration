"""The flexible loads under the main fuse: when a load that is due may start, and when a running one is paused.

Pure: no Home Assistant objects. ``coordinator/flexible_fuse.py`` reads the sensors and the settings, calls
:meth:`FuseRules.step` and applies what it decides to each load's binary sensor. Only the loads that opted in are here. The
plan is never changed: a load is due when its plan says so.

* Start: a due load starts when every phase it is on has room for its current plus ``START_EXTRA`` (its start current, and what
  keeps it from starting where it would be paused again): the fuse less the margin, what the phase sensor shows, what a load
  just started may still take (``reserve``) and what the batteries and the cars were given and the sensor does not show yet
  (``Supply.unseen``). The readings must be at most START_AGE_SECONDS old. A load that had to wait, or was paused, starts only
  once the room has lasted STABLE_SECONDS; with Cable Juice Planner there every load does (its cars ask for their current a
  moment after the hour the load starts in too). One load starts at a time (START_GAP_SECONDS); the one with the least time to
  spare goes first, a smaller one may pass one that does not fit.
* Reserve: the loads started and not seen on the meter yet are one group. What the phases show when the group begins, with and
  without the batteries and the cars, is its base; the smaller rise above it is what the meter shows of the group, the rest is
  kept free. While a battery or a car can't be told apart from the group (``Supply.use`` None) no base is taken and nothing is
  shown. The group is over once the rise has been there for SHOWN_SECONDS; a load leaves it RESERVE_SECONDS after its start, one
  that may not be paused only when it is off: nothing would stop it when it draws at last.
* Overload (the sensor above the fuse less the margin): first the batteries' grid charging gives way (for at most
  BATTERY_SECONDS), then the cars (for at most CARS_SECONDS), the loads last: a load is paused at once for what those two
  can't cover, for all of it once their time is over. What a load takes now is not known (a water heater may be warm), so when
  the phase is still over SETTLE_SECONDS after a pause, every load on it is paused; so it is at once above EXTREME times the
  fuse. The overload is forgotten only once the phase has been within its limit for OVER_GONE_SECONDS without a break: one that
  flickers is one overload. The batteries' and the cars' time is what it was over the limit in all, the dips left out.
* No reading on one of its phases, or no grid: no start, and a running load is paused at once (as the battery's limit is 0
  then). Cable Juice Planner can't tell its cars (``Supply.cars_unknown``): no start either; what runs is on the meter and goes on.
* A load that was on when the protection took it over (its running entity says so) goes on; once that entity says off, it starts
  like any other (``Demand.off``).
* A load the user chose not to pause is never paused here, whatever the phase carries.
* A paused load stays paused MIN_PAUSE_SECONDS. For CLAIM_SECONDS its current is kept back from the batteries' starts and
  raises, so they do not take the room it is to get back (they would then have to give it up again).

Times are monotonic seconds, currents A per grid phase.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Callable
from dataclasses import dataclass, field

from .flexible import FlexiblePlan, FlexibleSettings, PriceSlot, RunState
from .grid_limit import SETTLE_SECONDS

# what a start needs besides the load's own current: a fifth of it, within these (A)
START_EXTRA_SHARE = 0.2
START_EXTRA = (1.0, 3.0)
# between two starts of any loads, and how long the room must have lasted for one that waited
START_GAP_SECONDS = SETTLE_SECONDS
STABLE_SECONDS = 60
MIN_PAUSE_SECONDS = 600
CLAIM_SECONDS = MIN_PAUSE_SECONDS + 300
# how long an overload may wait for the batteries, and for the cars (Cable Juice Planner limits a car at most every 20 s, the
# battery's cut shows within SETTLE_SECONDS)
BATTERY_SECONDS = SETTLE_SECONDS
CARS_SECONDS = 2 * SETTLE_SECONDS
# an overload is over when its phase has been within the limit for this long without a break. Shorter than a battery waits before it
# raises (grid_limit.RAISE_SECONDS), so one that gives way every time is a new overload every time. Worst: 40 s at EXTREME and 45 s
# at the fuse less 1 A is as warm as 1.11 times the fuse all the time, below the 1.13 a circuit breaker carries
OVER_GONE_SECONDS = 45
# above this many times the fuse nothing is waited for. A gG fuse of 16-63 A carries 1.25 times its current for at least an hour;
# a circuit breaker only 1.13 times, and up to 1.45 times it trips within the hour: minutes, not the seconds waited here
EXTREME = 1.25
# a start needs a reading at most this old on each of its phases (a running load keeps grid_limit.STALE_SECONDS)
START_AGE_SECONDS = 60
# the meter shows a group of started loads when it rose by this share of their current, for this long
SHOWN_SHARE = 0.8
SHOWN_SECONDS = 30
RESERVE_SECONDS = 900

STATUS_READY = "ready"  # not due now
STATUS_WAITING = "waiting"  # due, kept off
STATUS_RUNNING = "running"  # due, on
STATUS_PAUSED = "paused"  # due, was on, kept off for the minimum pause
STATUS_INACTIVE = "inactive"  # the fuse is not protected: the load follows its plan alone
FUSE_STATUSES = (STATUS_INACTIVE, STATUS_READY, STATUS_WAITING, STATUS_RUNNING, STATUS_PAUSED)

REASON_NO_ROOM = "no_room"
REASON_CAR = "kept_for_car"  # there would be room without what a car asks for and does not draw
REASON_NO_MEASUREMENT = "no_measurement"
REASON_ISLANDED = "islanded"
REASON_TOO_BIG = "too_big"
REASON_ONE_AT_A_TIME = "one_at_a_time"
REASON_OVERLOAD = "overload"
REASON_ERROR = "error"
REASON_NO_MAIN_FUSE = "no_main_fuse"
REASON_PROTECTION_OFF = "protection_off"
REASON_NOT_SET_UP = "not_set_up"
FUSE_REASONS = (
    REASON_NO_ROOM, REASON_CAR, REASON_NO_MEASUREMENT, REASON_ISLANDED, REASON_TOO_BIG, REASON_ONE_AT_A_TIME, REASON_OVERLOAD,
    REASON_ERROR, REASON_NO_MAIN_FUSE, REASON_PROTECTION_OFF, REASON_NOT_SET_UP,
)


def load_amps(power_kw: float, phases: tuple[int, ...], voltage: float) -> float:
    """The current per phase of a load that takes the same on each of its phases."""
    return power_kw * 1000.0 / (voltage * len(phases))


def start_amps(amps: float) -> float:
    """The room a start needs on each of its phases (START_EXTRA_SHARE)."""
    return amps + min(max(amps * START_EXTRA_SHARE, START_EXTRA[0]), START_EXTRA[1])


def fits_ever(needed: float, phases: tuple[int, ...], fuses: tuple[float, float, float], margin: float) -> bool:
    """The load could start with nothing else on its phases."""
    return all(needed <= fuses[phase] - margin + 1e-9 for phase in phases)


def slots_from_now(slots: list[PriceSlot], now: datetime.datetime, need_seconds: float) -> list[PriceSlot]:
    """The price slots of a load that was kept off, with one more edge: where a run from `now` without a break would end.

    The planner takes whole slots and counts all of their cost. A run that is due at 10:00 for 2 hours and can't start before
    10:03 needs 3 minutes of a third slot: with that whole slot in the sum, giving up the hour that is going on looks cheaper, and
    the load would be moved to dearer hours for a wait of a minute (or stopped again once it runs). The prices stay as they
    are."""
    if not any(slot.start <= now < slot.end for slot in slots):
        return slots
    # whole seconds, as the planner counts the slot going on and the need
    first = next(slot for slot in slots if slot.start <= now < slot.end)
    left = int((first.end - now).total_seconds())
    edge = first.end + datetime.timedelta(seconds=math.ceil(need_seconds) - left)
    result = []
    for slot in slots:
        if slot.start < edge < slot.end:
            result += [PriceSlot(slot.start, edge, slot.price), PriceSlot(edge, slot.end, slot.price)]
        else:
            result.append(slot)
    return result


def plan_held(
    planner: Callable[..., FlexiblePlan], whole: list[PriceSlot], now: datetime.datetime, slots: list[PriceSlot], settings: FlexibleSettings, state: RunState
) -> FlexiblePlan:
    """The plan on `slots` (slots_from_now()), or on the `whole` price slots when the extra edge makes the calculation so large that
    the planner had to group the prices (short prices with a minimum run time and several starts): the coarser prices would cost
    more than the minutes the edge is there for."""
    plan = planner(now, slots, settings, state)
    if plan.resolution_minutes is None:
        return plan
    plain = planner(now, whole, settings, state)
    return plain if plain.resolution_minutes is None or plain.resolution_minutes < plan.resolution_minutes else plan


@dataclass(frozen=True)
class Demand:
    """One load: its phases, its current and what a start needs (A per phase), whether it may be paused, whether its plan says
    run now, the time it has to spare in its window (seconds), and whether its running entity says it is off."""

    key: str
    phases: tuple[int, ...]
    amps: float
    needed: float
    pausable: bool
    due: bool
    spare: float = math.inf
    off: bool = False


@dataclass(frozen=True)
class Supply:
    """The main fuse now. readings: the current per phase (None: no measurement) and ages, how old they are (seconds). use: the
    readings less what the batteries and the cars draw (None: they can't be told apart now; with_cars: whether the cars are
    taken off); unsure: how much of it may still be theirs. unseen: what the batteries and the cars may take that the readings
    do not show, cars_unseen: the cars' part of it. cars_run: cars may be given current at any time; cars_unknown: nobody
    can tell what they draw and want now (that is not nothing). batteries/cars: what
    their charging takes now and gives up when told to."""

    fuses: tuple[float, float, float]
    margin: float
    readings: list[float | None]
    use: list[float | None]
    with_cars: bool = False
    ages: list[float | None] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    unsure: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    cars_run: bool = False
    cars_unknown: bool = False
    cars_unseen: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    unseen: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    batteries: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    cars: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    islanded: bool = False

    def limit(self, phase: int) -> float:
        return self.fuses[phase] - self.margin

    def blind(self, phases: tuple[int, ...]) -> str | None:
        """Why the phases can't be judged now, None when they can."""
        if self.islanded:
            return REASON_ISLANDED
        return REASON_NO_MEASUREMENT if any(self.readings[phase] is None for phase in phases) else None

    def old(self, phases: tuple[int, ...]) -> bool:
        """A reading of the phases is too old to start on."""
        return any(age is None or age > START_AGE_SECONDS for age in (self.ages[phase] for phase in phases))


@dataclass
class LoadState:
    """What was decided for a load."""

    status: str = STATUS_READY
    reason: str | None = None
    paused_at: float | None = None
    due_since: float | None = None
    room_since: float | None = None
    waited: bool = False  # it had to wait, or was paused: the room must have lasted STABLE_SECONDS
    left: tuple[float, float, float] = (0.0, 0.0, 0.0)  # what the meter showed of it when it was paused
    ended: bool = False  # taken over, and off by itself since (told once)


@dataclass
class _Group:
    """The loads started and not seen on the meter yet (see the module). base and floor: per meter (_meters()) and phase."""

    with_cars: bool
    base: list[list[float | None]]
    floor: list[list[float | None]]
    loads: dict[str, Demand] = field(default_factory=dict)
    started: dict[str, float] = field(default_factory=dict)
    shown_since: float | None = None


def _meters(supply: Supply) -> tuple[list[float | None], list[float | None]]:
    """What the phases show without the batteries and the cars, and with them. A load that starts raises both; a battery or a car
    whose own sensor is late raises only one of them, and so does a battery that gives way or lost its sun."""
    return supply.use, supply.readings


class FuseRules:
    """The decisions for every load behind the main fuse, kept from one step to the next."""

    def __init__(self) -> None:
        self.states: dict[str, LoadState] = {}
        self._group: _Group | None = None
        self._last_start = -math.inf
        self._over_for = [0.0, 0.0, 0.0]  # how long the overload going on was over the limit in all (seconds)
        self._over_at: list[float | None] = [None, None, None]  # the last step, when the phase was over its limit then
        self._over_paused: list[float | None] = [None, None, None]  # the first pause of the overload going on
        self._under_since: list[float | None] = [None, None, None]  # within the limit since then, the overload not forgotten yet
        self._adopted: dict[str, float] = {}  # taken over since the last step, and since when they run
        self._taken_over: set[str] = set()  # the running loads that were taken over

    def adopt(self, key: str, started: float = -math.inf) -> None:
        """A load that already runs when the protection takes it over. `started`: since when it surely does. Until then plus
        RESERVE_SECONDS (one that may not be paused: until it is off) nobody knows whether the meter shows it, so it counts as one
        just started."""
        self.states[key] = LoadState(status=STATUS_RUNNING)
        self._adopted[key] = started
        self._taken_over.add(key)

    def restore_pause(self, key: str, paused_at: float, reason: str | None) -> None:
        """A pause from before a restart: it lasts its minimum from when it began."""
        self.states[key] = LoadState(status=STATUS_PAUSED, reason=reason, paused_at=paused_at, waited=True)

    def forget(self, key: str) -> None:
        """The load is gone."""
        self._leave(key, None)
        self.states.pop(key, None)
        self._adopted.pop(key, None)
        self._taken_over.discard(key)

    # ------------------------------------------------------------------ #
    # What the loads just started may still take
    # ------------------------------------------------------------------ #

    def _rise(self, supply: Supply | None, phase: int) -> float | None:
        """What the meter surely shows of the group; None while that can't be told."""
        group = self._group
        if group is None or supply is None or group.with_cars != supply.with_cars:
            return None
        rises = []
        for shows, base in zip(_meters(supply), group.base):
            value, begin = shows[phase], base[phase]
            if value is None or begin is None:
                return None
            rises.append(value - begin)
        return max(min(rises) - supply.unsure[phase], 0.0)

    def _shown(self, supply: Supply | None, load: Demand, phase: int) -> float:
        """What the meter shows of a running load on a phase: all of it, but for a load just started only the rise."""
        if self._group is None or load.key not in self._group.loads:
            return load.amps
        return min(self._rise(supply, phase) or 0.0, load.amps)

    def reserve(self, supply: Supply | None) -> list[float]:
        """What the loads just started may still take per phase (all of it while that can't be told)."""
        if self._group is None:
            return [0.0, 0.0, 0.0]
        reserved = []
        for phase in range(3):
            needed = sum(load.needed for load in self._group.loads.values() if phase in load.phases)
            reserved.append(max(needed - (self._rise(supply, phase) or 0.0), 0.0))
        return reserved

    def _join(self, load: Demand, supply: Supply, started: float) -> None:
        if self._group is None:
            unknown: list[float | None] = [None, None, None]
            self._group = _Group(supply.with_cars, [list(unknown), list(unknown)], [list(unknown), list(unknown)])
            self._take_base(supply)
        self._group.loads[load.key] = load
        self._group.started[load.key] = started
        self._group.shown_since = None

    def _take_base(self, supply: Supply) -> None:
        """The base of every phase that has none and can be told now. Taken late it may hold some of the group already: then the
        meter shows less of it than there is, and more is kept free."""
        group = self._group
        if group is None:
            return
        for phase in range(3):
            if group.base[0][phase] is None and all(shows[phase] is not None for shows in _meters(supply)):
                for shows, base, floor in zip(_meters(supply), group.base, group.floor):
                    base[phase] = floor[phase] = shows[phase]

    def _leave(self, key: str, supply: Supply | None) -> None:
        """A load of the group is off again: what the meter shows of it belongs to the base until it is gone there too."""
        group = self._group
        if group is None or key not in group.loads:
            return
        load = group.loads[key]
        # while it can't be told all of it (the others' reserve is then the larger one)
        rises = {phase: self._rise(supply, phase) for phase in load.phases}
        shown = {phase: load.amps if rise is None else min(rise, load.amps) for phase, rise in rises.items()}
        del group.loads[key], group.started[key]
        if not group.loads:
            self._group = None
            return
        for phase, amps in shown.items():
            for base in group.base:
                if base[phase] is not None:
                    base[phase] += amps  # type: ignore[operator]

    def _follow_group(self, supply: Supply, now: float) -> None:
        started = dict(self._group.started) if self._group else {}
        for key in [key for key, since in started.items() if now - since >= RESERVE_SECONDS and self._group.loads[key].pausable]:  # type: ignore[union-attr]
            self._leave(key, supply)
        group = self._group
        if group is None:
            return
        if group.with_cars != supply.with_cars:  # the cars are taken off now, or no longer: another meter, another base
            group.with_cars, group.shown_since = supply.with_cars, None
            for values in (*group.base, *group.floor):
                values[:] = [None, None, None]
        self._take_base(supply)
        for shows, base, floor in zip(_meters(supply), group.base, group.floor):
            for phase in range(3):  # what a load that left the group took goes from the meter: the base goes down with it
                value, begin, least = shows[phase], base[phase], floor[phase]
                if value is not None and begin is not None and least is not None and begin > least:
                    base[phase] = max(least, min(begin, value))
        amps = [sum(load.amps for load in group.loads.values() if phase in load.phases) for phase in range(3)]
        rises = [self._rise(supply, phase) if amps[phase] > 0 else math.inf for phase in range(3)]
        if any(rise is not None and rise < SHOWN_SHARE * amps[phase] for phase, rise in enumerate(rises)):
            group.shown_since = None
        elif None not in rises:  # (while it can't be told nothing is shown, and what was shown before is not forgotten)
            if group.shown_since is None:
                group.shown_since = now
            elif now - group.shown_since >= SHOWN_SECONDS:
                self._group = None

    def reserved(self, demands: list[Demand], supply: Supply | None, now: float) -> list[float]:
        """What the batteries' starts and raises must leave free per phase: the reserve, and the room of the loads that are
        paused and still due (CLAIM_SECONDS)."""
        total = self.reserve(supply)
        for load in demands:
            state = self.states.get(load.key)
            if state is None or not load.due or state.status == STATUS_RUNNING or state.paused_at is None:
                continue
            if now - state.paused_at < CLAIM_SECONDS:
                for phase in load.phases:
                    total[phase] += load.needed
        return total

    # ------------------------------------------------------------------ #
    # The decisions
    # ------------------------------------------------------------------ #

    def _pause(self, load: Demand, reason: str, supply: Supply | None, now: float) -> None:
        left = [0.0, 0.0, 0.0]
        for phase in load.phases:
            left[phase] = self._shown(supply, load, phase)
        self._leave(load.key, supply)
        state = self.states[load.key]
        state.status, state.reason, state.paused_at = STATUS_PAUSED, reason, now
        state.room_since, state.waited, state.left = None, True, (left[0], left[1], left[2])

    def fail(self, demands: list[Demand], now: float) -> None:
        """The step could not be made: nothing starts, and what may be paused is paused."""
        for load in demands:
            state = self.states.setdefault(load.key, LoadState())
            if not load.due:
                continue
            if state.status == STATUS_RUNNING and load.pausable:
                self._pause(load, REASON_ERROR, None, now)
            elif state.status in (STATUS_RUNNING, STATUS_PAUSED):
                state.reason = REASON_ERROR
            else:
                self._wait(state, REASON_ERROR)

    @staticmethod
    def _wait(state: LoadState, reason: str) -> None:
        state.status, state.reason, state.room_since, state.waited = STATUS_WAITING, reason, None, True

    def step(self, demands: list[Demand], supply: Supply, now: float) -> None:
        """Decide for every load now (``states``)."""
        for key in [key for key in self.states if key not in {load.key for load in demands}]:
            self.forget(key)
        for load in demands:
            state = self.states.setdefault(load.key, LoadState())
            if not load.due:
                self._leave(load.key, supply)
                state.status, state.reason, state.due_since, state.room_since, state.waited = STATUS_READY, None, None, None, False
            elif state.due_since is None:
                state.due_since = now
            if load.key in self._taken_over and (state.status != STATUS_RUNNING or load.off):
                self._taken_over.discard(load.key)
                if state.status == STATUS_RUNNING:  # it is off after all: it starts like any other
                    self._adopted.pop(load.key, None)
                    self._leave(load.key, supply)
                    state.status, state.room_since, state.waited, state.ended = STATUS_WAITING, None, False, True
        self._follow_group(supply, now)
        for load in demands:
            started = self._adopted.pop(load.key, None)
            if load.due and started is not None and (not load.pausable or now - started < RESERVE_SECONDS):
                self._join(load, supply, started)
        self._hold_running(demands, supply, now)
        self._overload(demands, supply, now)
        self._start(demands, supply, now)

    def _running(self, demands: list[Demand]) -> list[Demand]:
        return [load for load in demands if load.due and self.states[load.key].status == STATUS_RUNNING]

    def _hold_running(self, demands: list[Demand], supply: Supply, now: float) -> None:
        """A running load whose phases can't be judged is paused at once, unless it may not be."""
        for load in self._running(demands):
            blind = supply.blind(load.phases)
            if blind is not None and load.pausable:
                self._pause(load, blind, supply, now)
            else:
                self.states[load.key].reason = blind

    def _overload(self, demands: list[Demand], supply: Supply, now: float) -> None:
        for phase in range(3):
            reading = supply.readings[phase]
            if (before := self._over_at[phase]) is not None:
                self._over_for[phase] += now - before
                self._over_at[phase] = None
            if reading is None or supply.islanded:
                self._under_since[phase] = None  # nobody knows: an overload is not over for that
                continue
            over = reading - supply.limit(phase)
            if over <= 1e-9:
                under = self._under_since[phase]
                if under is None:
                    self._under_since[phase] = now
                elif now - under >= OVER_GONE_SECONDS:
                    self._over_for[phase], self._over_paused[phase] = 0.0, None
                continue
            self._under_since[phase], self._over_at[phase] = None, now
            lasted = self._over_for[phase]
            running = [load for load in self._running(demands) if phase in load.phases]
            for load in running:
                if not load.pausable:
                    self.states[load.key].reason = REASON_OVERLOAD
            pausable = [load for load in running if load.pausable]
            paused = self._over_paused[phase]
            if reading > EXTREME * supply.fuses[phase] or (paused is not None and now - paused >= SETTLE_SECONDS):
                chosen = pausable
            else:
                # what a load paused a moment ago took is still on the meter
                leaving = sum(
                    state.left[phase]
                    for state in self.states.values()
                    if state.status != STATUS_RUNNING and state.paused_at is not None and now - state.paused_at < SETTLE_SECONDS
                )
                batteries = supply.batteries[phase] if lasted < BATTERY_SECONDS else 0.0
                cars = supply.cars[phase] if lasted < CARS_SECONDS else 0.0
                chosen = self._cover(pausable, over - leaving - batteries - cars, supply, phase)
            for load in chosen:
                self._pause(load, REASON_OVERLOAD, supply, now)
                for other in load.phases:
                    if self._over_paused[other] is None:
                        self._over_paused[other] = now

    def _cover(self, loads: list[Demand], need: float, supply: Supply, phase: int) -> list[Demand]:
        """The loads to pause for this much current: every load just started (it may still take more), then the smallest one
        that covers the rest, or the largest ones until it is covered."""
        if need <= 1e-9:
            return []
        new = [load for load in loads if self._group is not None and load.key in self._group.loads]
        need -= sum(self._shown(supply, load, phase) for load in new)
        rest = sorted((load for load in loads if load not in new), key=lambda load: load.amps)
        chosen = list(new)
        while need > 1e-9 and rest:
            load = next((load for load in rest if load.amps >= need), rest[-1])
            rest.remove(load)
            chosen.append(load)
            need -= load.amps
        return chosen

    def _start(self, demands: list[Demand], supply: Supply, now: float) -> None:
        due = [load for load in demands if load.due and self.states[load.key].status != STATUS_RUNNING]
        for load in sorted(due, key=lambda load: (load.spare, self.states[load.key].due_since or now)):
            state = self.states[load.key]
            if state.paused_at is not None and now - state.paused_at < MIN_PAUSE_SECONDS:
                if state.status != STATUS_PAUSED:  # it was not due for a while: the pause still lasts
                    state.status, state.reason = STATUS_PAUSED, state.reason or REASON_OVERLOAD
                state.waited, state.room_since = True, None
                continue
            if not fits_ever(load.needed, load.phases, supply.fuses, supply.margin):
                self._wait(state, REASON_TOO_BIG)
                continue
            blind = supply.blind(load.phases) or (REASON_NO_MEASUREMENT if supply.cars_unknown else None)
            if blind is not None:
                self._wait(state, blind)
                continue
            reserve = self.reserve(supply)
            room = {
                phase: supply.limit(phase) - float(supply.readings[phase] or 0.0) - reserve[phase] - supply.unseen[phase] for phase in load.phases
            }
            if min(room.values()) < load.needed:
                without_cars = min(free + supply.cars_unseen[phase] for phase, free in room.items())
                self._wait(state, REASON_CAR if without_cars >= load.needed else REASON_NO_ROOM)
                continue
            if state.room_since is None:
                state.room_since = now
            if supply.old(load.phases):
                # the room is not forgotten: with a sensor that reports every two minutes the next report may start the load
                state.status, state.reason, state.waited = STATUS_WAITING, REASON_NO_MEASUREMENT, True
                continue
            if (state.waited or supply.cars_run) and now - state.room_since < STABLE_SECONDS:
                # shown as no room: the room comes and goes with every kettle, and the reason must not follow it
                state.status, state.reason = STATUS_WAITING, REASON_NO_ROOM
                continue
            if now - self._last_start < START_GAP_SECONDS:
                state.status, state.reason = STATUS_WAITING, REASON_ONE_AT_A_TIME
                continue
            state.status, state.reason, state.room_since, state.waited = STATUS_RUNNING, None, None, False
            state.paused_at = None
            self._last_start = now
            self._join(load, supply, now)
