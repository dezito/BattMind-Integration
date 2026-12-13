"""BattMind's site entry (the main fuse) read from its config entry, not from its runtime object (coordinator/site.py, which only
observes): its options count also before it has loaded and in any order of the entries' setup. Also what the site's sensors
show, as pure functions (site_values)."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from ..const import DOMAIN, SITE_DEFAULTS, is_site_entry


def site_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """The site entry, also a disabled one (None without one)."""
    return next((entry for entry in hass.config_entries.async_entries(DOMAIN) if is_site_entry(entry)), None)


def site_options(hass: HomeAssistant) -> dict[str, Any] | None:
    """The options of the enabled site entry with its defaults; None without one or when the user disabled it."""
    entry = site_entry(hass)
    if entry is None or entry.disabled_by:
        return None
    return {**SITE_DEFAULTS, **{key: entry.options[key] for key in SITE_DEFAULTS if key in entry.options}}


def protected_site(hass: HomeAssistant) -> dict[str, Any] | None:
    """The site's options when it protects the main fuse (enabled, the switch on); else None: no limit, the batteries
    charge with their charge power."""
    options = site_options(hass)
    return options if options is not None and options.get("fuse_protection") else None


# --------------------------------------------------------------------------- #
# The values of the site's entities (coordinator/site.py): pure, no Home Assistant objects
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SiteBattery:
    """A battery behind the main fuse as the site shows it: its prefix, the limit it published (W, None: none yet), the
    reason of that limit and whether its action is grid charging now. draw: what it takes from the main meter's phases now (A
    per phase, + charging, - discharging; None: its power is not known)."""

    prefix: str
    limit: int | None
    reason: str | None
    grid_charging: bool
    draw: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class SiteValues:
    """What the site's entities show. Frozen and rounded as shown, so two equal values mean nothing new to write.

    grid/available: per grid phase, None for a phase with no chosen sensor or no measurement (the entity is then
    unavailable: never 0, never the fuse). load: % of the fuse on the busiest phase, None unless every chosen phase is
    measured. allocated: W the batteries that charge from the grid may take now (the sum of their limits), None (unavailable)
    while one of them has no limit yet. house: the house's own current per phase (the meter less the batteries and the cars), None
    unless the cars' part (Cable Juice Planner's site) and every battery's power are known. cars_allocated: W Cable Juice
    Planner's cars are given now, None without its site."""

    status: str
    protection: bool
    fuse: tuple[float, float, float]
    margin: float
    grid: tuple[float | None, float | None, float | None]
    available: tuple[float | None, float | None, float | None]
    load: float | None
    members: int
    allocated: int | None
    batteries: tuple[SiteBattery, ...]
    house: tuple[float | None, float | None, float | None] = (None, None, None)
    cars_allocated: int | None = None
    islanded: bool = False
    island_limit: float = 0.0


def _island_limit(options: dict[str, Any]) -> float:
    """The current per phase the system can give without the grid (A), 0 when none is set or it is not a number."""
    try:
        value = float(options.get("offgrid_limit") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def _house(meter_less_cars: list[float] | None, batteries: tuple[SiteBattery, ...]) -> tuple[float | None, float | None, float | None]:
    """The house's own current per phase: what the phase sensors show less the cars (meter_less_cars: Cable Juice Planner's
    house current, None without it) less what the batteries take. A battery with no known power, or no cars' part, gives
    nothing: never a guess. Not below 0 (a meter and a power sensor never agree to the ampere)."""
    if meter_less_cars is None:
        return (None, None, None)
    taken = [0.0, 0.0, 0.0]
    for battery in batteries:
        if battery.draw is None:
            return (None, None, None)
        taken = [a + b for a, b in zip(taken, battery.draw)]
    return tuple(round(max(house - draw, 0.0), 1) for house, draw in zip(meter_less_cars, taken))  # type: ignore[return-value]


def site_values(
    options: dict[str, Any],
    readings: list[float | None],
    batteries: tuple[SiteBattery, ...] = (),
    meter_less_cars: list[float] | None = None,
    cars_allocated: int | None = None,
    grid_off: bool = False,
) -> SiteValues:
    """The site's values from its options, the current per phase sensor (A, None: no measurement), the batteries and what
    Cable Juice Planner's site says of its cars (the meter less the cars per phase, A; the power they are given, W).

    A phase without a chosen sensor shows nothing (its entities are unavailable) and does not count for the status. A chosen
    phase without a number gives status ``no_measurement`` and no load: the busiest phase can't be told. ``overloaded``: a
    phase carries more than its fuse (the margin is for the protection, not for the verdict). ``off``: the protection switch
    is off, the numbers are still shown. ``islanded``: the protection is on, the grid-available sensor said off (grid_off) and an island
    limit is set: the phase sensors are on the grid side then, so nothing is read from them (their values are unavailable)."""
    fuse = tuple(float(options[f"fuse_l{i}"] or 0.0) for i in (1, 2, 3))
    margin = float(options["margin"] or 0.0)
    protection = bool(options.get("fuse_protection"))
    island_limit = _island_limit(options)
    islanded = grid_off and protection and island_limit > 0
    if islanded:
        readings, meter_less_cars = [None, None, None], None
    chosen = [bool(str(options[f"phase_l{i}_entity_id"] or "").strip()) for i in (1, 2, 3)]
    measured = [reading if is_chosen else None for reading, is_chosen in zip(readings, chosen)]
    grid = tuple(None if reading is None else round(reading, 1) for reading in measured)
    available = tuple(
        None if reading is None else round(max(limit - margin - reading, 0.0), 1) for reading, limit in zip(measured, fuse)
    )
    missing = any(is_chosen and reading is None for reading, is_chosen in zip(measured, chosen))
    over = any(reading is not None and limit > 0 and reading > limit for reading, limit in zip(measured, fuse))
    if islanded:
        status = "islanded"
    elif not protection:
        status = "off"
    elif not any(chosen):
        status = "no_sensors"
    elif missing:
        status = "no_measurement"
    elif over:
        status = "overloaded"
    else:
        status = "active"
    load = None
    if any(chosen) and not missing and all(limit > 0 for limit, is_chosen in zip(fuse, chosen) if is_chosen):
        load = round(max(reading / limit * 100 for reading, limit in zip(measured, fuse) if reading is not None), 1)
    charging = [battery for battery in batteries if battery.grid_charging]
    # a grid charging battery with no limit yet makes the total unknown: a partial sum is no total
    allocated = None if any(battery.limit is None for battery in charging) else sum(battery.limit for battery in charging)
    return SiteValues(
        status=status,
        protection=protection,
        fuse=fuse,  # type: ignore[arg-type]
        margin=margin,
        grid=grid,  # type: ignore[arg-type]
        available=available,  # type: ignore[arg-type]
        load=load,
        members=len(batteries),
        allocated=allocated,
        batteries=batteries,
        house=_house(meter_less_cars, batteries),
        cars_allocated=cars_allocated,
        islanded=islanded,
        island_limit=island_limit,
    )
