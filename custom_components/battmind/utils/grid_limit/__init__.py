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
* it goes up only after ``RAISE_SECONDS`` since the last change, on a reading taken ``SETTLE_SECONDS`` after it (a slower
  meter need not show the last raise yet), by at most ``MAX_RAISE_AMPS`` per phase, and only while the battery takes about what it was given (a battery that draws less or a full one would let the limit creep up to the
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
from .models import (
    BATTERY_PHASES, DEADBAND_AMPS, MAX_RAISE_AMPS, POWER_CONFIRM_SECONDS, RAISE_SECONDS, SETTLE_SECONDS, STALE_SECONDS,
    USED_SHARE, Battery, FuseSettings, LimitState, fresh, phase_amps,
)
from .draw import _unused, batteries_draw, batteries_giving, batteries_unseen, batteries_unsure, cars_unshown, share_unshown
from .allocate import allocate, next_limit

__all__ = [
    "BATTERY_PHASES", "DEADBAND_AMPS", "MAX_RAISE_AMPS", "POWER_CONFIRM_SECONDS", "RAISE_SECONDS", "SETTLE_SECONDS",
    "STALE_SECONDS", "USED_SHARE", "Battery", "FuseSettings", "LimitState", "_unused", "allocate", "batteries_draw",
    "batteries_giving", "batteries_unseen", "batteries_unsure", "cars_unshown", "fresh", "next_limit", "phase_amps",
    "share_unshown",
]
