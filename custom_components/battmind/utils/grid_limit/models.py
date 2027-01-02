"""The constants, the settings of the fuse and the state of a limit, and what a phase sensor measures."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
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
    # what it did not take of its limit before the last cut (A). Until a power number taken SETTLE_SECONDS after the cut
    # (changed_at) shows what it takes now, the other batteries count at least this as unused: the meter shows the cut at
    # once, and next to it a number from before the cut would tell of more than the battery takes
    idle: float = 0.0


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
    powers: its power numbers of the last minutes, the last one is battery_w: when each came (monotonic seconds) and the
    number (W), the oldest first (empty: not known).
    told_at: since when BattMind's action for it is grid charging (monotonic seconds; None: not known, then just now).
    """

    settings: FuseSettings
    state: LimitState
    battery_w: float | None
    grid_charging: bool
    power_held: bool = False
    power_age: float | None = None
    powers: tuple[tuple[float, float], ...] = ()
    told_at: float | None = None
