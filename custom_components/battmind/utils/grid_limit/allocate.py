"""The limit of one battery (:func:`next_limit`) and of several behind one main fuse (:func:`allocate`)."""
from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

from .models import DEADBAND_AMPS, MAX_RAISE_AMPS, RAISE_SECONDS, SETTLE_SECONDS, USED_SHARE, Battery, FuseSettings, LimitState
from .draw import _beyond, _charging, _draw, _hidden, _idle, _risen, _strict, _unconfirmed, _unshown, _unused, _uses_allowance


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
    read_at: float | None = None,
) -> tuple[LimitState, dict[str, Any]]:
    """The next limit.

    readings: the current per grid phase (A, None: no measurement); share: what Cable Juice Planner's cars hand to the
    battery per grid phase (A, 0 without Cable Juice Planner; negative: what cars ahead of the battery still want);
    battery_w: the battery power now (W, + charging, - discharging; None: unknown); grid_charging: BattMind's action is
    grid charging; now: monotonic seconds; step: the most a raise adds, and the most of the cars' current a start takes
    (MAX_RAISE_AMPS; with several batteries their part of it, see allocate); read_at: when the oldest reading of its phases was
    taken (monotonic seconds, None: now). Returns the new state and {"power" (W), "reason", "slack" (A)}.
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
        and (read_at is None or read_at >= state.changed_at + SETTLE_SECONDS)
        and used
    ):
        amps = min(state.amps + min(slack - DEADBAND_AMPS, step), max_amps)
        return LimitState(amps=amps, changed_at=now, charging=True), _result(settings, amps, "ok", slack)
    kept = LimitState(amps=state.amps, changed_at=state.changed_at, pending=pending, charging=True)
    return kept, _result(settings, state.amps, "ok", slack)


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


def allocate(
    batteries: list[Battery],
    readings: list[float | None],
    share: list[float],
    now: float,
    ages: list[float | None] | None = None,
    reserved: list[float] | None = None,
    cars: list[float] | None = None,
) -> list[tuple[LimitState, dict[str, Any]]]:
    """The next limit of every battery behind the main fuse, so that on every phase their limits together fit the room,
    and the room is split by their charge power while they want more than there is.

    ages: how old each phase reading is (seconds; None: not known), so a start or a raise counts as taken until the meter
    shows it (``_unshown``).

    Safety: each battery's limit is :func:`next_limit` on the readings plus what the meter does not show of the other
    batteries: what they were given and do not take yet (``_unused``), what they started or raised since the meter's last
    reading (``_unshown``: their own power sensor may show it before the meter; also what one still takes above a cut while
    that was not shown), what they take more from the grid than when the reading was taken (``_risen``) and what their discharge hides
    (``_hidden``). Batteries that charge from the grid go first, then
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
    No raise takes more of the cars' current while a phase is above the fuse less the margin (``over``).
    A cut is not shared: every battery on an overloaded phase cuts by all of the overload (safe, the raises bring the rest
    back). With one battery this is next_limit itself, but for a start on what its own discharge that just ended still hides.

    reserved: what the flexible loads behind the fuse were given and the meter does not show yet, per phase (A; None: no
    flexible load is behind it, everything as without them). It keeps the starts and raises back like another battery's start,
    and never cuts a limit that is held; one battery is then followed like several (``raised``), as the loads count it.

    cars: what the cars began to draw and the meter may not show yet, per phase (A, :func:`cars_unshown`, :func:`share_unshown`).
    It keeps the starts and raises back in the same way."""
    count = len(batteries)
    cars = cars if cars is not None and any(value > 0 for value in cars) else None
    shared = count > 1 or reserved is not None or cars is not None
    states = [battery.state for battery in batteries]
    # what the meter does not show of each battery: with a power number held a moment (known: for the split and for a
    # limit held) and with it unknown (strict: for starts and raises, no new room on an old number)
    strict = [_strict(battery) for battery in batteries]
    unused = [_unused(battery, battery.state, now) for battery in batteries]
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

    def reported(phase: int) -> float | None:
        """When the phase's reading was taken (monotonic seconds)."""
        age = None if ages is None else ages[phase]
        return None if age is None else now - age

    def unshown(index: int, phase: int, state: LimitState | None = None) -> float:
        """What of the battery the meter on the phase does not show yet (``raised`` until a reading after the change)."""
        return _unshown(states[index] if state is None else state, reported(phase), now)

    def ended(index: int, phase: int) -> float:
        """What the battery discharges less than when the phase's reading was taken (``_risen``, of the discharge only)."""
        return _risen(strict[index], reported(phase), now, False)

    def adjusted(index: int, with_unshown: bool = True) -> list[float | None]:
        """The readings with what the meter does not show of the other batteries. with_unshown (starts and raises): also
        their starts and raises it does not show yet, a held power number unknown. Without (a limit held): what they were
        given and do not take is left out while their start or raise may not show yet (their power sensor may be slower
        than the meter, which shows it already)."""
        def other_load(other: int, phase: int) -> float:
            if with_unshown:
                return _beyond(strict[other], states[other], reported(phase), now)
            if unconfirmed[other]:
                return hidden[other]  # its power sensor does not show its start or raise yet: not unused
            return max(unused[other] - unshown(other, phase), 0.0) + hidden[other]

        def own(phase: int) -> float:
            # its own discharge that ended: its sensor may show it before the meter (what it charges with takes nothing from
            # its own room). Also for one battery alone
            return ended(index, phase) if with_unshown and index not in charging else 0.0

        loads = [sum(kept[phase] for kept in (reserved, cars) if with_unshown and kept is not None) for phase in range(3)]
        return [
            None if readings[phase] is None
            else float(readings[phase]) + loads[phase]  # type: ignore[arg-type]
            + sum(own(phase) if other == index else other_load(other, phase) for other in on(phase))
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

    def over(index: int) -> bool:
        """One of its phases is above the fuse less the margin, by the meter with what the cars and the other batteries just began to
        take, or stopped discharging: the cars have not given way yet for the last start or raise (or for the house), so no raise takes
        more of their current now. The discharge of a battery that is not told to charge from the grid is not in it: it may go on for
        hours, and the meter shows what the cars have to answer. Its end counts once the battery's sensor or the meter shows it."""
        def began(other: int, phase: int) -> float:
            # one that is told to charge is about to stop it, and one without a power number may discharge with all it can
            ends = strict[other].battery_w is None or strict[other].grid_charging
            risen = _risen(strict[other], reported(phase), now, _charging(strict[other], states[other]))
            return max(risen, unshown(other, phase)) + (hidden_strict[other] if ends else 0.0)

        return any(
            float(readings[phase] or 0.0) + (cars[phase] if cars is not None else 0.0) + sum(began(other, phase) for other in on(phase) if other != index)
            > batteries[index].settings.fuses[phase] - batteries[index].settings.margin + DEADBAND_AMPS
            for phase in phases[index]
        )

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

    def left_idle(index: int, before: LimitState, state: LimitState) -> float:
        """What the battery left unused of its limit before its last cut (LimitState.idle)."""
        if state.changed_at == before.changed_at:
            return before.idle
        if not _charging(batteries[index], before) or float(state.amps or 0.0) >= float(before.amps or 0.0):
            return 0.0
        draw = _draw(strict[index])
        # a number that need not show its start or raise yet tells nothing of what it leaves
        left = 0.0 if draw is None or _unconfirmed(strict[index], before, now) else float(before.amps or 0.0) - max(draw, 0.0)
        return max(left, _idle(strict[index], before, now), 0.0)

    def run(index: int) -> None:
        battery = batteries[index]
        before = states[index]
        read_at = min((taken for phase in phases[index] if (taken := reported(phase)) is not None), default=None)

        def limit(with_unshown: bool) -> tuple[LimitState, dict[str, Any]]:
            return next_limit(
                battery.settings, before, adjusted(index, with_unshown), [float(value) for value in share], own_w(index),
                battery.grid_charging, now, 0.0 if index in charging and over(index) else own_step(index), read_at,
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
        unshown_only = cars is not None or any(ended(index, phase) > 0 for phase in phases[index])
        if (
            (count > 1 or (unshown_only and limit(False)[1]["power"] > 0)) and index in starting and state.amps is not None
            and battery.settings.power(state.amps) < battery.settings.min_power
        ):
            # a start held back below its least power (no room yet, or it waits; one battery: only what the cars just began to
            # draw, or its own discharge that just ended, is in the way): as before, so a battery that never charged may start at
            # the next calculation (the room shows once the others follow their cuts, or the meter shows the car or the end of
            # the discharge), and one that fell below its least power keeps its wait (next_limit)
            state = LimitState(amps=state.amps, changed_at=before.changed_at, pending=before.pending, charging=before.charging)
        if shared:
            raised_amps, seen, since = raised(index, before, state)
            state = replace(state, raised=raised_amps, seen=seen, since=since, idle=left_idle(index, before, state))
        states[index] = state
        results[index] = (state, result)
        unused[index] = _unused(battery, state, now)

    for index in (*charging, *starting, *idle):
        run(index)
    if any(result is None for result in results):
        raise RuntimeError("a battery got no limit")
    return results  # type: ignore[return-value]
