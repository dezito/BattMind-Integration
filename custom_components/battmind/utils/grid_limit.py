"""Main fuse protection of grid charging: the most power the battery may take from the grid now.

Pure functions, no Home Assistant objects: ``coordinator/grid_limit.py`` reads the sensors and the settings, calls
:func:`next_limit` and publishes the result (sensor ``grid_charge_limit``). BattMind never sends it to the inverter; the
automation does (the blueprint's variable ``grid_charge_power``).

The limit is the current the battery may take per phase it is connected to. It follows the slack on those phases:
fuse - margin - what the phase sensor measures (+ what Cable Juice Planner's cars hand to the battery). The measurement
holds what the battery draws itself, so while it charges from the grid the next limit is the last one plus the slack.
The protection is reactive: it cuts when the meter shows a phase over its share, it does not foresee a load.

* the limit goes down at once when a phase is over its share, also several times while the inverter still follows a
  lower limit (``pending``: what was taken off within ``SETTLE_SECONDS`` and may not show in the meter yet; forgotten
  as soon as the battery's power shows the cut);
* it goes up only after ``RAISE_SECONDS`` since the last change, by at most ``MAX_RAISE_AMPS`` per phase, and only while
  the battery takes about what it was given (a battery that draws less or a full one would let the limit creep up to the
  configured power and overload the fuse when it suddenly took it all). Known gap: a battery that is partly charged by
  the sun (a hybrid inverter's DC sensor) passes that check while it takes less from the grid, so the limit can climb, and
  a cloud then overloads the phase until the next cut;
* outside grid charging (and while the limit is below the minimum, when the automation does not charge from the grid)
  it is the slack without the cars' current (of that only ``MAX_RAISE_AMPS``, the rest comes with the raises), minus what
  the battery discharges now (that hides load the meter will see once it charges). This start relies on the battery
  power's sign: a wrong sign setting makes the first limit too high by the discharge, until the first cut.

A phase sensor without a number, in an energy unit, in a unit that is no current, power or apparent power, or silent for
``STALE_SECONDS`` gives no measurement: the limit is 0, so the automation does not charge from the grid (missing data is
never room on the fuse).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

# a phase sensor that has not reported for this long is not trusted (the same as Cable Juice Planner's load balancing)
STALE_SECONDS = 300
# after a change the automation, the inverter and the meter need this long before the meter shows it
SETTLE_SECONDS = 20
# between two raises: slower than Cable Juice Planner's load balancing (15-20 s), so the two never chase each other
RAISE_SECONDS = 60
# slack below this is no reason to raise (a meter that moves a little must not move the limit)
DEADBAND_AMPS = 0.5
# the most a raise adds per phase: a car behind the battery is limited by Cable Juice Planner within its 20 s, so a
# raise that takes the car's current overloads the fuse by at most this, for that long
MAX_RAISE_AMPS = 2.0
# the battery takes what it was given when it takes at least this share of it (losses: a DC battery sensor shows less)
USED_SHARE = 0.9
# the published power is rounded down to this many W
POWER_STEP_W = 10
# several batteries: how long a battery's power sensor may lag its start or raise (a sensor polled every 30-60 s)
POWER_CONFIRM_SECONDS = 2 * RAISE_SECONDS

# how the battery is connected: the grid phases it charges on (one phase each, or all three with the same current)
BATTERY_PHASES: dict[str, tuple[int, ...]] = {
    "three": (0, 1, 2),
    "l1": (0,),
    "l2": (1,),
    "l3": (2,),
}
_POWER_FACTORS_TO_W = {"mW": 0.001, "W": 1.0, "kW": 1000.0, "MW": 1000000.0, "GW": 1000000000.0}
# apparent power (Home Assistant's UnitOfApparentPower): VA on the phase voltage is the phase's current exactly
_APPARENT_FACTORS_TO_VA = {"mVA": 0.001, "VA": 1.0, "kVA": 1000.0}


def _energy_unit(unit: Any) -> bool:
    """A unit Home Assistant keeps statistics in as energy (Wh, kWh, GJ ...): never read as a power or a current."""
    from homeassistant.util.unit_conversion import EnergyConverter  # noqa: PLC0415

    return isinstance(unit, str) and unit in EnergyConverter.VALID_UNITS


def phase_amps(value: Any, unit: Any, voltage: float) -> float | None:
    """The current of a phase sensor's state, by Cable Juice Planner's rule (site.py ``_amps``), but stricter.

    The value without its sign (an export counts like an import: the fuse carries both). mA is a thousandth; a power
    unit is W on the phase voltage; an apparent power (mVA, VA, kVA) is VA on the phase voltage, which is the current
    itself; A and no unit are amps. No number, nan/inf, an energy unit and any other unit are no measurement (None):
    a reactive power (var, kvar) alone gives no current (CJP reads it as no measurement too, but any other unit as
    amps)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or _energy_unit(unit):
        return None
    if unit == "mA":
        return abs(number) / 1000
    if isinstance(unit, str) and unit in _POWER_FACTORS_TO_W:
        return abs(number) * _POWER_FACTORS_TO_W[unit] / voltage if voltage > 0 else None
    if isinstance(unit, str) and unit in _APPARENT_FACTORS_TO_VA:
        return abs(number) * _APPARENT_FACTORS_TO_VA[unit] / voltage if voltage > 0 else None
    if unit in (None, "", "A"):
        return abs(number)
    return None


def fresh(reported_ts: float | None, now_ts: float) -> bool:
    """A sensor that reported (also an unchanged value) within STALE_SECONDS."""
    return reported_ts is not None and now_ts - reported_ts <= STALE_SECONDS


@dataclass(frozen=True)
class FuseSettings:
    """The fuse per grid phase (A), the margin kept free (A), the phase voltage, the battery's phases, the configured
    charge power (the most it may get, W), the least power worth charging with (W, below it the limit is 0) and the
    configured discharge power (W, what a discharge may hide when the battery power is unknown)."""

    fuses: tuple[float, float, float]
    margin: float
    voltage: float
    phases: tuple[int, ...]
    max_power: float
    min_power: float
    discharge_power: float

    def watts_per_amp(self) -> float:
        return self.voltage * len(self.phases)

    def max_amps(self) -> float:
        return max(self.max_power, 0.0) / self.watts_per_amp()

    def amps(self, watts: float) -> float:
        return watts / self.watts_per_amp()

    def power(self, amps: float) -> int:
        """The power of a current per phase, rounded down, never above the configured charge power."""
        watts = min(max(amps, 0.0) * self.watts_per_amp(), max(self.max_power, 0.0))
        return int(math.floor(watts / POWER_STEP_W + 1e-9) * POWER_STEP_W)


@dataclass
class LimitState:
    """What the limit was (A per battery phase; None before the first one), when it last changed (monotonic seconds) and
    what was taken off since then that the meter may not show yet (A)."""

    amps: float | None = None
    changed_at: float = -math.inf
    pending: float = 0.0
    charging: bool = field(default=False)  # the last limit was given while the automation charges from the grid
    # behind a shared main fuse (allocate): what of the battery the meter may not show yet (A: a start or a raise, and
    # while one was not shown what it still takes above a cut, also a cut to 0), what the meter showed of it before
    # (seen, A) and when that start or raise was (since, monotonic seconds; a later cut does not move it). The other
    # batteries count ``raised`` as taken (it keeps their starts and raises back, it does not cut a limit they hold) until
    # a reading taken SETTLE_SECONDS after ``since``, even when its own power sensor shows it
    raised: float = 0.0
    seen: float = 0.0
    since: float = -math.inf


def _result(settings: FuseSettings, amps: float, reason: str, slack: float | None) -> dict[str, Any]:
    power = settings.power(amps)
    if reason == "ok":
        if power < settings.min_power:
            power, reason = 0, "below_minimum"
        elif power < settings.power(settings.max_amps()):
            reason = "limited"
        else:
            reason = "full"
    return {"power": power, "reason": reason, "slack": None if slack is None else round(slack, 1)}


def next_limit(
    settings: FuseSettings,
    state: LimitState,
    readings: list[float | None],
    share: list[float],
    battery_w: float | None,
    grid_charging: bool,
    now: float,
    step: float = MAX_RAISE_AMPS,
) -> tuple[LimitState, dict[str, Any]]:
    """The next limit.

    readings: the current per grid phase (A, None: no measurement); share: what Cable Juice Planner's cars hand to the
    battery per grid phase (A, 0 without Cable Juice Planner; negative: what cars ahead of the battery still want);
    battery_w: the battery power now (W, + charging, - discharging; None: unknown); grid_charging: BattMind's action is
    grid charging; now: monotonic seconds; step: the most a raise adds, and the most of the cars' current a start takes
    (MAX_RAISE_AMPS; with several batteries their part of it, see allocate). Returns the new state and {"power" (W),
    "reason", "slack" (A)}.
    """
    if any(readings[phase] is None for phase in settings.phases):
        return LimitState(amps=0.0, changed_at=now), _result(settings, 0.0, "no_measurement", None)
    slack = min(
        settings.fuses[phase] - settings.margin - float(readings[phase]) + float(share[phase]) for phase in settings.phases
    )
    # the room without what the cars hand over: their current is taken only by the raise steps, so the phase goes at most
    # MAX_RAISE_AMPS above the fuse until Cable Juice Planner has limited the car (never all of a car's draw at once)
    free = min(
        settings.fuses[phase] - settings.margin - float(readings[phase]) + min(float(share[phase]), 0.0) for phase in settings.phases
    )
    max_amps = settings.max_amps()
    battery = None if battery_w is None else settings.amps(battery_w)
    charging = (
        grid_charging
        and state.amps is not None
        and state.charging
        and settings.power(state.amps) >= settings.min_power
    )
    if not charging:
        # the battery does not take power from the grid now (or the automation does not charge with a limit below the
        # minimum): the slack is the room, less what a discharge hides (unknown: the configured discharge power)
        hidden = max(-battery, 0.0) if battery is not None else settings.amps(settings.discharge_power)
        # of the cars' current at most MAX_RAISE_AMPS, also when that is below the least charging power (then the battery
        # waits until the house or the cars leave room: never more than MAX_RAISE_AMPS over the fuse, never on a phase over it)
        start = min(slack, free + step)
        amps = min(max(start - hidden, 0.0), max_amps)
        if grid_charging and state.charging and state.amps is not None and now - state.changed_at < RAISE_SECONDS:
            # grid charging that fell below the minimum (the automation runs solar charging only): it starts again only
            # RAISE_SECONDS after the last change, so a room that hovers around the minimum does not switch it on and off
            # a cut that may not show yet still counts for the other batteries (_unused)
            pending = state.pending if now - state.changed_at < SETTLE_SECONDS else 0.0
            kept = LimitState(amps=min(state.amps, amps), changed_at=state.changed_at, pending=pending, charging=True)
            return kept, _result(settings, kept.amps, "ok", slack)
        new = LimitState(amps=amps, changed_at=now, charging=grid_charging)
        return new, _result(settings, amps, "ok", slack)
    pending = state.pending if now - state.changed_at < SETTLE_SECONDS else 0.0
    if battery is not None and battery <= state.amps + DEADBAND_AMPS:
        # the battery already follows the last cut: the meter shows it too, and new load is a new overload
        pending = 0.0
    effective = slack + pending
    if effective < 0:
        amps = max(state.amps + effective, 0.0)
        new = LimitState(amps=amps, changed_at=now, pending=pending + (state.amps - amps), charging=True)
        return new, _result(settings, amps, "ok", slack)
    used = battery is not None and battery >= state.amps * USED_SHARE - DEADBAND_AMPS
    if (
        slack > DEADBAND_AMPS
        and step > 0
        and state.amps < max_amps
        and now - state.changed_at >= RAISE_SECONDS
        and used
    ):
        amps = min(state.amps + min(slack - DEADBAND_AMPS, step), max_amps)
        return LimitState(amps=amps, changed_at=now, charging=True), _result(settings, amps, "ok", slack)
    kept = LimitState(amps=state.amps, changed_at=state.changed_at, pending=pending, charging=True)
    return kept, _result(settings, state.amps, "ok", slack)


# --------------------------------------------------------------------------- #
# Several batteries behind one main fuse
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Battery:
    """One battery in the shared calculation: its settings (the fuse of BattMind's site, its own phases and powers), its
    last limit, its power now (W, + charging; None: unknown) and whether BattMind's action for it is grid charging.
    power_held: battery_w is its last number held a moment while the sensor has none (the coordinator's
    POWER_HOLD_SECONDS): it counts for the split and for the limits the others hold; for starts and raises (its own
    next_limit and the others') the power is unknown. power_age: how old the power number is (seconds; None: taken now).
    """

    settings: FuseSettings
    state: LimitState
    battery_w: float | None
    grid_charging: bool
    power_held: bool = False
    power_age: float | None = None


def _power_taken(battery: Battery, now: float) -> float:
    """When the battery's power number was taken (monotonic seconds)."""
    return now if battery.power_age is None else now - battery.power_age


def _unconfirmed(battery: Battery, state: LimitState, now: float) -> bool:
    """Its power sensor may not show its last start or raise yet: no power number taken SETTLE_SECONDS after it, for at
    most POWER_CONFIRM_SECONDS (a sensor polled every 30-60 s). Meanwhile what it was given counts as taken for the split,
    and as shown for the limits the others hold; starts and raises do not count on it."""
    return now - state.since < POWER_CONFIRM_SECONDS and _power_taken(battery, now) < state.since + SETTLE_SECONDS


def _charging(battery: Battery, state: LimitState | None = None) -> bool:
    """The battery charges from the grid with a limit at or above its least power (next_limit's own test)."""
    state = battery.state if state is None else state
    return (
        battery.grid_charging
        and state.amps is not None
        and state.charging
        and battery.settings.power(state.amps) >= battery.settings.min_power
    )


def _draw(battery: Battery) -> float | None:
    """What the battery takes now (A per phase, + charging); None without a known power."""
    return None if battery.battery_w is None else battery.settings.amps(battery.battery_w)


def _uses_allowance(battery: Battery, state: LimitState) -> bool:
    """The battery takes about what it was given (next_limit's test before a raise: losses of a DC sensor allowed)."""
    draw = _draw(battery)
    return draw is not None and state.amps is not None and draw >= state.amps * USED_SHARE - DEADBAND_AMPS


def _unused(battery: Battery, state: LimitState, now: float) -> float:
    """What a battery that charges from the grid was given and its power sensor does not show it takes yet (A per phase): it
    may take it any moment, so for the other batteries it is load. Without a known power all of it. A cut within
    SETTLE_SECONDS counts too (``pending``) until a power number taken after the cut shows it follows: until its inverter
    has the cut it may still take up to the old limit, also when it was cut to 0."""
    draw = _draw(battery)
    amps = float(state.amps or 0.0) if _charging(battery, state) else 0.0
    recent = state.pending if now - state.changed_at < SETTLE_SECONDS else 0.0
    if draw is not None and draw <= float(state.amps or 0.0) + DEADBAND_AMPS and _power_taken(battery, now) > state.changed_at:
        recent = 0.0  # it follows the cut
    given = amps + max(recent, 0.0)
    if given <= 0:
        return 0.0
    return given if draw is None else max(given - max(draw, 0.0), 0.0)


def _unshown(state: LimitState, reported: float | None, now: float) -> float:
    """What of a battery the meter on a phase may not show yet (A): ``raised``, until a reading of the phase taken
    SETTLE_SECONDS after its start or raise (``since``; reported: when the reading was taken, monotonic seconds; None: not
    known, then SETTLE_SECONDS after it). The battery's own power sensor may show it before the meter."""
    if state.raised <= 0:
        return 0.0
    shown = (now if reported is None else reported) >= state.since + SETTLE_SECONDS
    return 0.0 if shown else state.raised


def _hidden(battery: Battery) -> float:
    """What a battery's discharge hides from the meter (A per phase): load the meter shows once the battery stops. Without
    a known power its configured discharge power, also while it is to charge from the grid (it may still discharge until
    its inverter follows): missing data is never room."""
    draw = _draw(battery)
    if draw is None:
        return battery.settings.amps(battery.settings.discharge_power)
    return max(-draw, 0.0)


def _fair(demand: list[float], weight: list[float], phases: list[tuple[int, ...]], budget: list[float]) -> list[float]:
    """The budget per phase split by weight, each battery at most its demand (weighted max-min: what one battery can't use,
    because of its demand or another phase, goes to the others)."""
    count = len(demand)
    target = [0.0] * count
    remaining = [max(value, 0.0) for value in budget]
    frozen = [demand[index] <= 0 or weight[index] <= 0 for index in range(count)]
    while not all(frozen):
        active = [index for index in range(count) if not frozen[index]]
        levels = [(demand[index] - target[index]) / weight[index] for index in active]
        loads = {phase: sum(weight[index] for index in active if phase in phases[index]) for phase in range(3)}
        levels += [remaining[phase] / loads[phase] for phase in range(3) if loads[phase] > 0]
        level = max(min(levels), 0.0)
        for index in active:
            target[index] += level * weight[index]
        for phase in range(3):
            remaining[phase] -= level * loads[phase]
        full = {phase for phase in range(3) if loads[phase] > 0 and remaining[phase] <= 1e-9}
        for index in active:
            if target[index] >= demand[index] - 1e-9 or full & set(phases[index]):
                frozen[index] = True
    return target


def _strict(battery: Battery) -> Battery:
    """The battery for starts and raises: a power number held a moment is unknown."""
    return replace(battery, battery_w=None) if battery.power_held else battery


def batteries_unseen(batteries: list[Battery], ages: list[float | None], now: float) -> list[float]:
    """What the batteries may take from the grid that the meter does not show, per grid phase (A): what a battery's start or
    raise leaves out for another battery in :func:`allocate` (unused, not shown yet, hidden by a discharge). For the flexible
    loads behind the same fuse (utils/flexible_fuse.py)."""
    total = [0.0, 0.0, 0.0]
    for battery in map(_strict, batteries):
        unused, hidden = _unused(battery, battery.state, now), _hidden(battery)
        for phase in battery.settings.phases:
            age = ages[phase]
            total[phase] += max(unused, _unshown(battery.state, None if age is None else now - age, now)) + hidden
    return total


def batteries_draw(batteries: list[Battery]) -> list[float | None]:
    """What the batteries take now per grid phase (A, + charging, - discharging); None where one's power is not known."""
    total: list[float | None] = [0.0, 0.0, 0.0]
    for battery in map(_strict, batteries):
        draw = _draw(battery)
        for phase in battery.settings.phases:
            before = total[phase]
            total[phase] = None if before is None or draw is None else before + draw
    return total


def batteries_unsure(batteries: list[Battery], ages: list[float | None], now: float) -> list[float]:
    """How much of what the meter shows may be the batteries' without their own sensors telling it, per grid phase (A). inf
    where a battery can't be told apart from other load now: no power number (or one held, or taken more than SETTLE_SECONDS
    ago), a start or raise that its sensor or the meter need not show yet, or far less taken than it was given."""
    total = [0.0, 0.0, 0.0]
    for battery in map(_strict, batteries):
        for phase in battery.settings.phases:
            age = ages[phase]
            if (
                battery.battery_w is None
                or (battery.power_age or 0.0) > SETTLE_SECONDS
                or _unconfirmed(battery, battery.state, now)
                or _unshown(battery.state, None if age is None else now - age, now) > 0
                or (_charging(battery) and not _uses_allowance(battery, battery.state))
            ):
                total[phase] = math.inf
            else:
                total[phase] += _unused(battery, battery.state, now)
    return total


def batteries_giving(batteries: list[Battery]) -> list[float]:
    """What the batteries that charge from the grid take now and give up when their limit is cut, per grid phase (A). A battery
    with an unknown power gives nothing that can be counted on."""
    total = [0.0, 0.0, 0.0]
    for battery in batteries:
        draw = _draw(battery)
        if battery.grid_charging and battery.state.charging and draw is not None:
            for phase in battery.settings.phases:
                total[phase] += max(draw, 0.0)
    return total


def allocate(
    batteries: list[Battery],
    readings: list[float | None],
    share: list[float],
    now: float,
    ages: list[float | None] | None = None,
    reserved: list[float] | None = None,
) -> list[tuple[LimitState, dict[str, Any]]]:
    """The next limit of every battery behind the main fuse, so that on every phase their limits together fit the room,
    and the room is split by their charge power while they want more than there is.

    ages: how old each phase reading is (seconds; None: not known), so a start or a raise counts as taken until the meter
    shows it (``_unshown``).

    Safety: each battery's limit is :func:`next_limit` on the readings plus what the meter does not show of the other
    batteries: what they were given and do not take yet (``_unused``), what they started or raised since the meter's last
    reading (``_unshown``: their own power sensor may show it before the meter; also what one still takes above a cut while
    that was not shown) and what their discharge hides (``_hidden``). Batteries that charge from the grid go first, then
    those that start now, one after the other (what one was given is load for the next), then those that do not charge from
    the grid (their limit is the room now, with all the others counted). What the meter does not show yet keeps a start and
    a raise back; a limit held is cut only by what the meter shows (a fast meter shows the others' starts already, counted
    again they would cut it for nothing). Known gap: a house load that rises within SETTLE_SECONDS of another battery's
    start that a slow meter does not show yet is cut by the meter only, as with one battery its own start.

    The split: the room the batteries that charge from the grid (or start now) have together, per phase (the fuse less the
    readings, plus what they take themselves), goes to them by charge power, each at most what it wants (``_fair``: its
    charge power; one that does not take what it was given a little more than it takes, never less than its least power,
    after RAISE_SECONDS of holding its limit). While another battery on a phase gets less than it wants or is below its
    part, a battery's limit is at most its part: a start or a raise stops there, a limit more than DEADBAND_AMPS above it is
    cut at once (a battery that started first gives the later one its part), the later one rises in steps as the room
    shows. When parts are below the batteries' least powers, the battery that needs the most current for its least power
    waits (of those alike the smallest) and the others share again; so does one that starts but cannot reach its least
    power now, with what the others give back by their cuts now (the room is taken, or it is the cars' current of which a
    start takes at most the step). A start held back below its least power keeps its last state (next_limit's wait only
    after a real charge).

    Cable Juice Planner's share counts whole for each battery's room (a cut follows the meter, which shows what all of them
    took from the cars). The step (MAX_RAISE_AMPS per phase at a start or a raise, also the most of the cars' current a start
    takes) goes to the batteries that start now, split by charge power; while none does, to those that charge from the grid.
    A cut is not shared: every battery on an overloaded phase cuts by all of the overload (safe, the raises bring the rest
    back). With one battery this is next_limit itself.

    reserved: what the flexible loads behind the fuse were given and the meter does not show yet, per phase (A; None: no
    flexible load is behind it, everything as without them). It keeps the starts and raises back like another battery's start,
    and never cuts a limit that is held; one battery is then followed like several (``raised``), as the loads count it."""
    count = len(batteries)
    shared = count > 1 or reserved is not None
    states = [battery.state for battery in batteries]
    # what the meter does not show of each battery: with a power number held a moment (known: for the split and for a
    # limit held) and with it unknown (strict: for starts and raises, no new room on an old number)
    strict = [_strict(battery) for battery in batteries]
    unused = [_unused(battery, battery.state, now) for battery in batteries]
    unused_strict = [_unused(battery, battery.state, now) for battery in strict]
    hidden = [_hidden(battery) for battery in batteries]
    hidden_strict = [_hidden(battery) for battery in strict]
    weight = [battery.settings.max_amps() for battery in batteries]
    phases = [battery.settings.phases for battery in batteries]
    results: list[tuple[LimitState, dict[str, Any]] | None] = [None] * count
    charging = [index for index in range(count) if _charging(batteries[index])]
    starting = [index for index in range(count) if batteries[index].grid_charging and index not in charging]
    idle = [index for index in range(count) if not batteries[index].grid_charging]
    wanting = charging + starting

    def on(phase: int) -> list[int]:
        return [index for index in range(count) if phase in phases[index]]

    unconfirmed = [index in charging and _unconfirmed(batteries[index], states[index], now) for index in range(count)]

    def own_w(index: int) -> float | None:
        # a power number held a moment is for the split and the others: for its own limit (next_limit: its raise test, its
        # start) it is unknown
        battery = batteries[index]
        return None if battery.power_held else battery.battery_w

    def unshown(index: int, phase: int, state: LimitState | None = None) -> float:
        """What of the battery the meter on the phase does not show yet (``raised`` until a reading after the change)."""
        age = None if ages is None else ages[phase]
        return _unshown(states[index] if state is None else state, None if age is None else now - age, now)

    def adjusted(index: int, with_unshown: bool = True) -> list[float | None]:
        """The readings with what the meter does not show of the other batteries. with_unshown (starts and raises): also
        their starts and raises it does not show yet, a held power number unknown. Without (a limit held): what they were
        given and do not take is left out while their start or raise may not show yet (their power sensor may be slower
        than the meter, which shows it already)."""
        def other_load(other: int, phase: int) -> float:
            if with_unshown:
                return max(unused_strict[other], unshown(other, phase)) + hidden_strict[other]
            if unconfirmed[other]:
                return hidden[other]  # its power sensor does not show its start or raise yet: not unused
            return max(unused[other] - unshown(other, phase), 0.0) + hidden[other]

        loads = reserved if with_unshown and reserved is not None else (0.0, 0.0, 0.0)
        return [
            None if readings[phase] is None
            else float(readings[phase]) + sum(other_load(other, phase) for other in on(phase) if other != index) + loads[phase]  # type: ignore[arg-type]
            for phase in range(3)
        ]

    # what each battery that charges from the grid wants
    demand = [0.0] * count
    for index in wanting:
        battery, state = batteries[index], batteries[index].state
        demand[index] = weight[index]
        draw = _draw(battery)
        if index in charging and draw is not None and not _uses_allowance(battery, state) and not unconfirmed[index]:
            # it does not take what it was given (nearly full, held back by its inverter): a little more than it takes, so it
            # still passes the test of a raise when it takes more again, and never less than its least power (below it, it
            # would wait and start again with all it wants). Within RAISE_SECONDS of a change it keeps its limit (a start
            # takes a moment to show)
            reduced = max(draw, 0.0) / USED_SHARE + 2 * DEADBAND_AMPS
            held = float(state.amps or 0.0) if now - state.changed_at < RAISE_SECONDS else 0.0
            least = battery.settings.amps(battery.settings.min_power)
            demand[index] = min(weight[index], max(reduced, held, least))
    # the room they have together per phase: the meter's room plus what they take themselves. It only sets the parts:
    # what the meter does not show yet keeps the starts and raises back (next_limit on the adjusted readings)
    settings = batteries[wanting[0]].settings if wanting else None
    budget = [0.0, 0.0, 0.0]
    if settings is not None:
        for phase in range(3):
            if readings[phase] is None:
                continue
            taken = 0.0
            for index in on(phase):
                if index in charging:
                    # a battery that takes about its limit counts its limit (a DC sensor shows a little less), and so does
                    # one whose start or raise the meter or its power sensor may not show yet
                    draw = _draw(batteries[index])
                    whole = _uses_allowance(batteries[index], states[index]) or unshown(index, phase) > 0 or unconfirmed[index]
                    taken += float(states[index].amps or 0.0) if whole else max(draw or 0.0, 0.0)
                taken -= hidden[index]
            budget[phase] = settings.fuses[phase] - settings.margin - float(readings[phase]) + float(share[phase]) + taken  # type: ignore[arg-type]

    def start_reach(index: int, target: list[float]) -> float:
        """What a battery that starts can reach: next_limit's start with the largest step, on each of its phases with what
        the batteries that charge there hold above their parts given back (they are cut to them now; the meter shows the
        room once they follow)."""
        if index not in starting:
            return math.inf
        values = adjusted(index)
        if any(values[phase] is None for phase in phases[index]):
            return 0.0
        fuse = batteries[index].settings
        # only its own phases: a phase it is not on may have no reading
        room = {
            phase: fuse.fuses[phase] - fuse.margin - float(values[phase])  # type: ignore[arg-type]
            + sum(
                float(states[other].amps or 0.0) - target[other]
                for other in on(phase)
                if other in charging and float(states[other].amps or 0.0) > target[other] + DEADBAND_AMPS
            )
            for phase in phases[index]
        }
        slack = min(room[phase] + float(share[phase]) for phase in phases[index])
        free = min(room[phase] + min(float(share[phase]), 0.0) for phase in phases[index])
        return max(min(slack, free + MAX_RAISE_AMPS) - hidden_strict[index], 0.0)

    waiting: set[int] = set()
    while True:
        wants = [0.0 if index in waiting else demand[index] for index in range(count)]
        target = _fair(wants, weight, phases, budget)
        short = [
            index for index in wanting
            if index not in waiting
            and batteries[index].settings.power(min(target[index], start_reach(index, target))) < batteries[index].settings.min_power
        ]
        if not short or len(wanting) - len(waiting) <= 1:
            break
        # the one that needs the most current for its least power waits (the others may reach theirs), of those alike the
        # smallest
        waiting.add(
            max(short, key=lambda index: (batteries[index].settings.amps(batteries[index].settings.min_power), -weight[index], -index))
        )

    def part(index: int, phase: int) -> float:
        """The battery's part by charge power of the step on a phase: of the batteries that start now (the others do not
        raise meanwhile), else of those that charge from the grid, else of all on it; waiting ones get none."""
        here = on(phase)
        group = (
            [other for other in here if other in starting and other not in waiting]
            or [other for other in here if batteries[other].grid_charging and other not in waiting]
            or here
        )
        total = sum(weight[other] for other in group)
        return weight[index] / total if index in group and total > 0 else 0.0

    def own_step(index: int) -> float:
        # the starts and raises of all batteries together add at most MAX_RAISE_AMPS per phase, as one battery's would
        return MAX_RAISE_AMPS * min((part(index, phase) for phase in phases[index]), default=1.0)

    def limited(index: int) -> bool:
        """Another battery that charges from the grid on one of its phases gets less than it wants, waits, or has a limit
        below its part (it starts, or the room it is owed is still held by this one: a battery that does not use what it
        was given gives it back)."""
        return any(
            other != index and set(phases[other]) & set(phases[index])
            and (
                other in waiting
                or target[other] < demand[other] - DEADBAND_AMPS
                or float(states[other].amps or 0.0) < target[other] - DEADBAND_AMPS
            )
            for other in wanting
        )

    def raised(index: int, before: LimitState, state: LimitState) -> tuple[float, float, float]:
        """What of the battery the meter does not show yet after this change, what it showed of it (seen) and since when
        (the start or raise): a start or a raise above what it showed; while an earlier one was not shown, all of it until
        the meter shows it, also after a cut (to 0, an ended action): it may still take it until its inverter follows, and
        its power sensor may be as late as the meter."""
        battery = batteries[index]
        old = max((unshown(index, phase, before) for phase in phases[index]), default=0.0)
        # since: the last start or raise (also once the meter shows it: its power sensor may be later, _unconfirmed)
        since = before.since
        if old > 0:
            seen = before.seen
        else:
            seen = float(before.amps or 0.0) if _charging(battery, before) else 0.0
        reach = float(state.amps or 0.0) if _charging(battery, state) else 0.0
        if old > 0:
            reach = max(reach, seen + old)
        amount = max(reach - seen, 0.0)
        if amount > old + 1e-9:
            since = now  # more than was not shown yet: a new start or raise
        return amount, seen, since

    def run(index: int) -> None:
        battery = batteries[index]
        before = states[index]

        def limit(with_unshown: bool) -> tuple[LimitState, dict[str, Any]]:
            return next_limit(
                battery.settings, before, adjusted(index, with_unshown), [float(value) for value in share], own_w(index),
                battery.grid_charging, now, own_step(index),
            )

        state, result = limit(True)
        if shared and index in charging and before.amps is not None and state.amps is not None and state.amps < before.amps:
            # a limit held is cut only by what the meter shows; what it does not show yet only keeps it from rising
            shown_state, shown_result = limit(False)
            if shown_state.amps is not None and shown_state.amps >= before.amps:
                pending = before.pending if now - before.changed_at < SETTLE_SECONDS else 0.0
                state = LimitState(amps=before.amps, changed_at=before.changed_at, pending=pending, charging=True)
                result = _result(battery.settings, before.amps, "ok", shown_result["slack"])
            else:
                state, result = shown_state, shown_result
        cap = 0.0 if index in waiting else target[index]
        if index in wanting and (index in waiting or limited(index)) and state.amps is not None:
            rising = before.amps is None or state.amps > before.amps
            # a start or a raise stops at the part; a limit held is cut only when it is more than the deadband above it (a
            # house load that comes and goes does not move it)
            if state.amps > (cap if rising else cap + DEADBAND_AMPS):
                if index in charging and before.amps is not None and cap < before.amps:
                    # a cut: what was taken off may not show in the meter yet (next_limit's pending, with its own cut in it)
                    taken_off = min(state.amps, before.amps) - cap
                    state = LimitState(amps=cap, changed_at=now, pending=state.pending + taken_off, charging=True)
                else:
                    state = replace(state, amps=cap)
                result = _result(battery.settings, cap, "ok", result["slack"])
        if (
            count > 1 and index in starting and state.amps is not None
            and battery.settings.power(state.amps) < battery.settings.min_power
        ):
            # a start held back below its least power (no room yet, or it waits): as before, so a battery that never charged
            # may start at the next calculation (the room shows once the others follow their cuts), and one that fell below
            # its least power keeps its wait (next_limit)
            state = LimitState(amps=state.amps, changed_at=before.changed_at, pending=before.pending, charging=before.charging)
        if shared:
            raised_amps, seen, since = raised(index, before, state)
            state = replace(state, raised=raised_amps, seen=seen, since=since)
        states[index] = state
        results[index] = (state, result)
        unused[index] = _unused(battery, state, now)
        unused_strict[index] = _unused(strict[index], state, now)

    for index in (*charging, *starting, *idle):
        run(index)
    if any(result is None for result in results):
        raise RuntimeError("a battery got no limit")
    return results  # type: ignore[return-value]
