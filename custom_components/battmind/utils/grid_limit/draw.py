"""What the batteries and the cars draw, and what of it the meter need not show yet (per phase, A)."""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from .models import DEADBAND_AMPS, POWER_CONFIRM_SECONDS, SETTLE_SECONDS, USED_SHARE, Battery, LimitState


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
    return given if draw is None else max(given - max(draw, 0.0), min(_idle(battery, state, now), given), 0.0)


def _idle(battery: Battery, state: LimitState, now: float) -> float:
    """What the battery left unused before its last cut (A per phase), while its power number may be from before its inverter
    followed the cut (for at most POWER_CONFIRM_SECONDS, as for a start): a cut never makes it take more of what it has."""
    old = now - state.changed_at < POWER_CONFIRM_SECONDS and _power_taken(battery, now) < state.changed_at + SETTLE_SECONDS
    return state.idle if old else 0.0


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


def _since(history: Sequence[tuple[float, Any]], since: float) -> list[Any]:
    """What a history (when each value came, the oldest first) says was so at a time, and every value after it."""
    first = max((index for index, (at, _value) in enumerate(history) if at <= since), default=0)
    return [value for _at, value in history[first:]]


def _risen(battery: Battery, reported: float | None, now: float, charges: bool) -> float:
    """How much more the battery takes by its own sensor than when a phase reading was taken (A per phase; reported, monotonic
    seconds, None: now), and the meter need not show yet: it no longer discharges, or (charges: it charges from the grid) charges
    with more. The charging of a battery that does not charge from the grid is the sun's: the meter never shows it as load."""
    if battery.battery_w is None or not battery.powers:
        return 0.0
    most = math.inf if charges else 0.0
    before = min(_since(battery.powers, (now if reported is None else reported) - SETTLE_SECONDS))
    return max(battery.settings.amps(min(battery.battery_w, most) - min(before, most)), 0.0)


def cars_unshown(draws: list[tuple[float, dict[str, list[float]] | None]], ages: list[float | None], now: float) -> list[float]:
    """What the cars began to draw that a phase reading may not show yet, per grid phase (A), by the chargers' own power sensors.
    Counted until a reading taken SETTLE_SECONDS later, as a battery's start. Each car by itself: the sensor of one that stopped
    may be later than the meter, and must not hide another one that begins.

    draws: when each came (monotonic seconds) and what every car drew then per grid phase (None: not told), the oldest first, the
    last one is now. A car that is not in one, and every car before the first, counts as not drawing then: one whose draw is known again
    counts with all of it. One that is not in the last is not counted here (:func:`share_unshown`, each_car)."""
    total = [0.0, 0.0, 0.0]
    for phase, age in enumerate(ages):
        since = now - (age or 0.0) - SETTLE_SECONDS
        before = [then or {} for then in _since(draws, since)] + ([{}] if draws and draws[0][0] > since else [])
        for car, amps in ((draws[-1][1] if draws else None) or {}).items():
            total[phase] += max(amps[phase] - min(then[car][phase] if car in then else 0.0 for then in before), 0.0)
    return total


def share_unshown(
    shares: list[tuple[float, list[float] | None]], ages: list[float | None], now: float, each_car: bool = False
) -> list[float]:
    """:func:`cars_unshown` by Cable Juice Planner's share for the batteries, which follows the chargers' own power sensors: a car
    ahead of the batteries keeps less free once it draws, a car behind them hands more over.

    shares: when each share came (monotonic seconds) and the share (None: there was none), the oldest first, the last one is the
    share now. inf while a share from before the reading is not known (a restart). each_car: what each car draws is known too (then
    the larger of the two counts). The share still tells of a car that was stopped and given its current again before its sensor
    showed it: what it rose up to now. Without it (an older Cable Juice Planner, or a car whose draw is no longer known) it is all
    there is: the largest rise counts, also when it fell again (another part of the share can hide a car that still draws)."""
    total = [0.0, 0.0, 0.0]
    if not shares or shares[-1][1] is None:
        return total
    for phase, age in enumerate(ages):
        since = now - (age or 0.0) - SETTLE_SECONDS
        seen = _since(shares, since)
        if shares[0][0] > since or None in seen:
            total[phase] = math.inf
            continue
        # the share that was in force when the reading was taken and every one after it. The largest rise since, also when the
        # share fell again: a car behind the batteries hands nothing over while another part of its current is kept free
        kept = given = 0.0
        least_kept = least_given = math.inf
        for share in seen:
            least_kept, least_given = min(least_kept, min(share[phase], 0.0)), min(least_given, max(share[phase], 0.0))
            rise_kept, rise_given = min(share[phase], 0.0) - least_kept, max(share[phase], 0.0) - least_given
            kept, given = (rise_kept, rise_given) if each_car else (max(kept, rise_kept), max(given, rise_given))
        # both at once is the same current: what was kept free for a car is handed over once it draws it
        total[phase] = max(kept, given)
    return total


def _beyond(battery: Battery, state: LimitState, reported: float | None, now: float) -> float:
    """What a battery may take that a phase reading does not show, for the starts and raises next to it (A per phase; reported:
    when the reading was taken, monotonic seconds, None: not known)."""
    risen = _risen(battery, reported, now, _charging(battery, state))
    return max(_unused(battery, state, now) + risen, _unshown(state, reported, now)) + _hidden(battery)


def _strict(battery: Battery) -> Battery:
    """The battery for starts and raises: a power number held a moment is unknown."""
    return replace(battery, battery_w=None) if battery.power_held else battery


def batteries_unseen(batteries: list[Battery], ages: list[float | None], now: float) -> list[float]:
    """What the batteries may take from the grid that the meter does not show, per grid phase (A): what a battery's start or
    raise leaves out for another battery in :func:`allocate` (:func:`_beyond`). For the flexible loads behind the same fuse
    (utils/flexible_fuse.py)."""
    total = [0.0, 0.0, 0.0]
    for battery in map(_strict, batteries):
        for phase in battery.settings.phases:
            age = ages[phase]
            total[phase] += _beyond(battery, battery.state, None if age is None else now - age, now)
    return total


def batteries_draw(batteries: list[Battery]) -> list[float | None]:
    """What the batteries take from the grid now per grid phase (A, + charging, - discharging); None where one's power is not known.
    The charging of a battery that does not charge from the grid is the sun's: the meter does not show it."""
    total: list[float | None] = [0.0, 0.0, 0.0]
    for battery in map(_strict, batteries):
        draw = _draw(battery)
        if draw is not None and not _charging(battery):
            draw = min(draw, 0.0)
        for phase in battery.settings.phases:
            before = total[phase]
            total[phase] = None if before is None or draw is None else before + draw
    return total


def batteries_unsure(batteries: list[Battery], ages: list[float | None], now: float) -> list[float]:
    """How much of what the meter shows may be the batteries' without their own sensors telling it, per grid phase (A). inf
    where a battery can't be told apart from other load now: no power number (or one held, or taken more than SETTLE_SECONDS
    ago), a start or raise that its sensor or the meter need not show yet, far less taken than it was given, or just told to
    charge from the grid (POWER_CONFIRM_SECONDS) while its sensor still shows a discharge (what ends on the meter first looks
    like a load that starts; not its standby use, and not for as long as a battery without room goes on discharging)."""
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
                or (
                    battery.grid_charging and _hidden(battery) > DEADBAND_AMPS
                    and (battery.told_at is None or now - battery.told_at < POWER_CONFIRM_SECONDS)
                )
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
