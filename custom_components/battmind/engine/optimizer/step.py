"""One hour of the battery: what an action does to the level and the cost, and whether it may be used."""
from __future__ import annotations

from dataclasses import dataclass

from ...utils.efficiency import EfficiencyCurve, efficiency_at_power
from ...utils.discharge_taper import discharge_energy_kwh
from ...utils.taper import charge_energy_kwh
from .models import GRID_FORCED, GRID_RELEASED, HOLD, MIN_GRID_CHARGE_KWH, SOLAR_BLOCK_MARGIN, OptimizerConfig, OptimizerHour


def standby_curve_share(
    curve: EfficiencyCurve, spread_kwh: float, spread_wanted_kwh: float, timed_kwh: float, rate_kwh: float, hours: float,
) -> float:
    """The share of an hour's standby use a measured efficiency curve already holds (OptimizerConfig.standby_skip_*): the share
    of the hour the battery charges or discharges at a power from the curve's lowest point up.

    spread_kwh of spread_wanted_kwh: energy that runs at the power of spread_wanted_kwh over the hour (the house, the sun),
    less when the battery gets empty or full in the hour: that time. timed_kwh: energy at rate_kwh for a part of the hour
    (a grid charge, a sale): that part. hours: the part of the hour that is left. A power under the lowest point, or a
    rounding rest, holds nothing: a power the curve was not measured at never takes the standby use away."""
    if not curve or hours <= 0.0:
        return 0.0
    lowest = curve[0][0] - 1e-9
    share = 0.0
    if spread_kwh > 1e-6 and spread_wanted_kwh > 0.0 and spread_wanted_kwh / hours * 1000.0 >= lowest:
        share = min(spread_kwh / spread_wanted_kwh, 1.0)
    if timed_kwh > 1e-6 and rate_kwh > 0.0 and rate_kwh / hours * 1000.0 >= lowest:
        share = max(share, min(timed_kwh / rate_kwh, 1.0))
    return share


def step_hour(
    hour: OptimizerHour, level: float, action: str, cfg: OptimizerConfig, limit: float | None = None, details: dict | None = None
) -> tuple[float, float, float, float]:
    """(new level %, cost, kWh out of the battery, kWh bought for the battery) of one hour with one action.

    limit: max kWh from the grid when grid charging / max kWh sold when force discharging
    (None = the full rate). details (optional) gets the kWh flows of the hour.
    """
    if cfg.battery_size == 0:
        if details is not None:
            details.update(solar_in=0.0, house=0.0, sold=0.0, grid=0.0, delivered=0.0)
        return 0.0, hour.consumption * hour.buy - hour.solar * hour.sell, 0.0, 0.0
    to_kwh = cfg.battery_size / 100.0
    room = max(cfg.level_max - level, 0.0) * to_kwh  # kWh battery side
    available = max(level - cfg.level_min, 0.0) * to_kwh
    curve_fallback = cfg.curve_fallback_efficiency or cfg.efficiency
    # the kWh below are those of the part of the hour that is left: the curves take the power (W) over that part
    watts_per_kwh = 1000.0 / hour.fraction
    max_charge = cfg.max_charge * hour.fraction
    if cfg.charge_taper and (action == "grid_charging" or (cfg.solar_charging and hour.solar > 0.0 and action in ("discharge_allowed", "force_solar_only_charging"))):
        # the battery charges at the cap of the band its level is in: the hour is walked through the bands (only a charging action needs it)
        max_charge = charge_energy_kwh(cfg.charge_taper, level, hour.fraction, cfg.max_charge, to_kwh, cfg.efficiency)
    max_discharge = cfg.max_discharge * hour.fraction
    if cfg.discharge_taper and (action == "force_discharge" or (action == "discharge_allowed" and hour.solar <= 0.0)):
        # the battery gives the cap of the band its level is in: the hour is walked down through the bands
        max_discharge = discharge_energy_kwh(cfg.discharge_taper, level, hour.fraction, cfg.max_discharge, to_kwh, cfg.efficiency)
    bought = hour.consumption
    exported = hour.solar
    stored = 0.0  # kWh into the battery (battery side)
    delivered = 0.0  # kWh out of the battery (AC side)
    battery_used = 0.0  # kWh removed from the battery (battery side)

    solar_in = house = grid_in = 0.0
    if cfg.solar_charging and action in ("discharge_allowed", "force_solar_only_charging", "grid_charging") and hour.solar > 0.0:
        wanted = min(hour.solar, max_charge)
        charge_efficiency = efficiency_at_power(cfg.charge_efficiency_curve, wanted * watts_per_kwh, curve_fallback)
        solar_in = min(wanted, room / charge_efficiency)
        stored += solar_in * charge_efficiency
        exported -= solar_in
    if action == "grid_charging":
        wanted = max(min(max_charge - solar_in, max_charge if limit is None else limit), 0.0)
        charge_efficiency = efficiency_at_power(cfg.charge_efficiency_curve, wanted * watts_per_kwh, curve_fallback)
        grid_in = min(wanted, max((room - stored) / charge_efficiency, 0.0))
        stored += grid_in * charge_efficiency
        bought += grid_in
    elif action == "discharge_allowed" and hour.solar <= 0.0:
        wanted = min(hour.consumption, max_discharge)
        discharge_efficiency = efficiency_at_power(cfg.discharge_efficiency_curve, wanted * watts_per_kwh, curve_fallback)
        delivered = house = min(wanted, available * discharge_efficiency)
        battery_used = delivered / discharge_efficiency
        bought -= delivered
    elif action == "force_discharge":
        # the house first, then the planned kWh to the grid
        wanted = min(max_discharge, max_discharge if limit is None else hour.consumption + limit)
        discharge_efficiency = efficiency_at_power(cfg.discharge_efficiency_curve, wanted * watts_per_kwh, curve_fallback)
        house = min(hour.consumption, max_discharge, available * discharge_efficiency)
        usage_floor = max(cfg.level_min, cfg.usage_reserve, hour.floor or 0.0)
        export_available = max(level - usage_floor, 0.0) * to_kwh * discharge_efficiency - house
        if cfg.standby_drain > 0.0:
            # the standby use of the hour is taken from the battery too: a sale leaves it room above the floor (the part the
            # sun does not cover: the battery takes no sun while it sells). Also where a measured curve may hold a part of
            # it: that part depends on the sale itself, and a little room left is the careful side
            export_available -= max(cfg.standby_drain * hour.fraction - hour.solar, 0.0) * discharge_efficiency
        export_wanted = max_discharge if limit is None else limit
        exported_from_battery = min(max(export_available, 0.0), export_wanted, max_discharge - house)
        delivered = house + exported_from_battery
        battery_used = delivered / discharge_efficiency
        bought -= house
        exported += exported_from_battery

    cost = bought * hour.buy - exported * hour.sell + delivered * cfg.wear
    new_level = min(max(level + (stored - battery_used) / to_kwh, cfg.level_min), cfg.level_max)
    grid_kwh = bought - hour.consumption if action == "grid_charging" else 0.0
    standby_sun = standby_grid = 0.0
    if cfg.standby_drain > 0.0:
        # the battery system's own use: the sun the battery did not take covers it first (a sale less), a grid charge hour
        # buys it with the charge (a full battery stays full), else it comes from the battery above the minimum and the
        # rest is bought. Never in grid_kwh: it is not bought for the battery
        drain = cfg.standby_drain * hour.fraction
        # the part of the hour a measured curve of its direction holds already
        held = 0.0
        if cfg.standby_skip_charge:
            held = standby_curve_share(cfg.charge_efficiency_curve, solar_in, min(hour.solar, max_charge), grid_in, max_charge, hour.fraction)
        if cfg.standby_skip_discharge:
            held = max(held, standby_curve_share(
                cfg.discharge_efficiency_curve, house, min(hour.consumption, max_discharge), delivered - house, max_discharge, hour.fraction,
            ))
        drain *= 1.0 - held
        standby_sun = min(drain, max(hour.solar - solar_in, 0.0))
        rest = drain - standby_sun
        from_battery = 0.0 if action == "grid_charging" else min(rest, max(new_level - cfg.level_min, 0.0) * to_kwh)
        new_level -= from_battery / to_kwh
        standby_grid = rest - from_battery
        cost += standby_sun * hour.sell + standby_grid * hour.buy
    if details is not None:
        details.update(solar_in=solar_in, house=house, sold=delivered - house, grid=grid_kwh, delivered=delivered)
        if cfg.standby_drain > 0.0:
            details.update(standby_sun=standby_sun, standby_grid=standby_grid, standby_battery=from_battery)
    return new_level, cost, delivered, grid_kwh


def storm_holds(hour: OptimizerHour, level: float, cfg: OptimizerConfig) -> bool:
    """True when the battery may hold energy older than the max. age in this hour: using it for the house would end the hour under
    a storm level that is still to come (this hour's or a later one).

    The storm level goes before the max. age of the energy (decided with the user), but only where the storm needs it: with more
    energy in the battery than the level ahead, old energy is used as before. A battery level target the user has set goes before
    the max. age too, but only where the target could no longer be reached (OptimizerHour.target_need).
    """
    ahead = hour.floor_ahead if hour.target_need is None else max(hour.floor_ahead or 0.0, hour.target_need)
    if ahead is None or hour.consumption <= 0.0:
        return False
    return step_hour(hour, level, "discharge_allowed", cfg)[0] < ahead - 1e-6


def _grid_open(hour: OptimizerHour, need: str) -> bool:
    """Whether the hour may charge from the grid for a storm level or a battery level target (FOR_STORM, FOR_TARGET)."""
    return hour.grid in ("", GRID_FORCED) or (hour.grid == GRID_RELEASED and need in hour.grid_for)


@dataclass
class _Later:
    """What comes after an hour: the solar the battery can take the same day, the highest buy price."""

    solar: float
    buy: float


def _later(hours: list[OptimizerHour], cfg: OptimizerConfig) -> list[_Later]:
    later = [_Later(0.0, 0.0)] * len(hours)
    solar, buy, day = 0.0, 0.0, None
    for index in reversed(range(len(hours))):
        hour = hours[index]
        current = hour.timestamp.date() if hasattr(hour.timestamp, "date") else None
        if current != day:
            solar, day = 0.0, current
        later[index] = _Later(solar, buy)
        # where the battery tapers the sun can't refill it faster than the slowest band: never counted on more than that
        rate = min([cfg.max_charge, *(cap for _, cap in cfg.charge_taper)]) if cfg.charge_taper else cfg.max_charge
        solar += min(max(hour.solar, 0.0), rate * hour.fraction)
        buy = max(buy, hour.buy)
    return later


def _level_from(
    hours: list[OptimizerHour], level: float, cfg: OptimizerConfig, actions: list[str], limits: list, first: int, stop: int
) -> float:
    """The battery level at the end of hours[stop] with these actions, from `level` at the start of hours[first]."""
    for index in range(first, stop + 1):
        level = step_hour(hours[index], level, actions[index], cfg, limits[index])[0]
    return level


def _allowed(
    hour: OptimizerHour, level: float, action: str, cfg: OptimizerConfig, delivered: float, later: _Later | None = None, top_up: bool = False,
) -> bool:
    """top_up: a grid charge into little room is allowed (the full charge requirement: it may need the last Wh to reach full)."""
    if action in hour.forbidden or action in cfg.unsupported:
        return False
    if (
        action == HOLD and hour.consumption > 0.0 and hour.old_above is not None and level > hour.old_above + cfg.step
        and hour.grid != GRID_FORCED and not storm_holds(hour, level, cfg)
    ):
        return False  # old energy is used, not held back (unless the storm level needs it)
    if action == "force_discharge":
        return hour.can_sell and delivered - min(delivered, hour.consumption) >= max(cfg.min_sell_kwh, 0.01)
    if action == "grid_charging":
        if cfg.standby_drain > 0.0 and not top_up:
            # the standby use makes a top-up of a few Wh pay on paper (the hour buys it with the charge), but the plan never
            # runs a charge under 0.1 kWh (apply_optimizer_plan()): no charge into less room than that (the plan's exact
            # level is up to step / 2 above the table's)
            return (cfg.level_max - level - cfg.step / 2) * cfg.battery_size / 100.0 >= MIN_GRID_CHARGE_KWH - 1e-9
        return level < cfg.level_max - 0.01
    if action == "blocked_solar_charge":
        if hour.solar <= 0.0 or not hour.block_allowed:
            return False
        if later is None:
            return True
        # no bet: a stored kWh can never save more than the sold one earns now
        if hour.sell >= later.buy * cfg.efficiency**2:
            return True
        # else the battery must still be filled the same day with SOLAR_BLOCK_MARGIN of the later sun
        room = max(cfg.level_max - level, 0.0) * cfg.battery_size / 100.0
        return later.solar * SOLAR_BLOCK_MARGIN * cfg.efficiency >= room - 0.01
    return True
