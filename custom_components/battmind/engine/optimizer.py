"""Whole horizon optimisation - dynamic programming over the battery level.

Instead of rules run one after another, every hour of the plan (days_to_predict) gets one
of the actions charge_if_needed() can execute, chosen so the total cost of the horizon is
as low as possible. One action per hour means the battery never charges and discharges in
the same hour. It controls the battery (switch optimizer_control) or is shown next to the
rules; the rule based plan is simulated with the same model, so the totals can be compared.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Container
from dataclasses import dataclass, field, replace

from ..const import PRICE_TIE_MARGIN
from ..utils.efficiency import EfficiencyCurve, efficiency_at_power
from ..utils.discharge_taper import discharge_energy_kwh
from ..utils.grid_hours import FOR_STORM, FOR_TARGET
from ..utils.month_bill import SALE_NOISE_KWH
from ..utils.taper import charge_energy_kwh, level_before_charge
from .storm import STORM_RULE, STORM_SHORTFALL_PENALTY

HOLD = "force_solar_only_charging"  # the house buys from the grid while the battery keeps its energy
ACTIONS =("discharge_allowed", "force_solar_only_charging", "grid_charging", "force_discharge", "blocked_solar_charge")
# charge_if_needed() replans every cron interval from the new battery level, so a charge hour
# stops when its planned kWh are in the battery, and force discharge runs per sell period
# (15 min): grid charging and selling can be a part of the hour
FRACTIONS = (0.25, 0.5, 0.75, 1.0)
# Blocking solar charging bets on the later sun filling the battery anyway. Only block when the
# battery is still filled with this part of the later solar forecast, so a forecast that is a bit
# too high doesn't stop and start the blocking every few minutes.
SOLAR_BLOCK_MARGIN = 0.8
# Rounds of optimize_with_rules(): each forbids the actions of rules that are switched off and optimises again. A long
# stretch of similar hours needs one round per hour (25 were seen); 40 leaves room, a plan that still isn't settled
# isn't used (the rules control the battery).
MAX_ROUNDS = 40
# Negative prices: a grid kWh must earn at least this much after the charging loss and the wear, even if it is never
# used (charge_kwh_profit(price, 0) >= 0.01 in the rule)
NEGATIVE_PRICE_MARGIN = -0.01
# kWh: a planned grid charge under this is not run (a few Wh is not worth a charge hour, apply_optimizer_plan())
MIN_GRID_CHARGE_KWH = 0.1
# OptimizerHour.grid
GRID_FORCED = "forced"
GRID_CLOSED = "closed"
GRID_RELEASED = "released"


@dataclass
class OptimizerHour:
    timestamp: object
    buy: float  # currency/kWh
    sell: float  # currency/kWh
    consumption: float  # kWh used by the house (0 when the solar surplus covers it)
    solar: float  # kWh solar surplus after the house consumption
    can_sell: bool = True  # False in the excluded sell hours
    fraction: float = 1.0  # part of the hour left (the current hour); scales the charge/discharge rate
    forbidden: set = field(default_factory=set)  # actions not allowed (their rule switch is off)
    block_allowed: bool = True  # False: solar charging may not be blocked (it was released earlier in the hour)
    old_above: float | None = None  # % level above which the energy is older than max_age_hours (set between the rounds)
    # % level to have at the end of the hour for a storm warning (None: no level to keep). Below it nothing is sold, and
    # the DP pays STORM_SHORTFALL_PENALTY per kWh it is short (steering only, never in a cost or a total)
    floor: float | None = None
    # The highest storm level (%) of this and the later hours (None: none ahead). The storm level goes before the max. age of the
    # energy: old energy may be held when using the battery in this hour would end under it
    floor_ahead: float | None = None
    # Battery level target (engine/level_target.py): the % to have at a time inside this hour or at its end (None: no target).
    # target_share is the part of the hour (of what is left of it) that comes before the time. Like the storm level it is a
    # steering penalty per kWh short, so a level that can't be reached gives the plan that comes nearest
    target: float | None = None
    target_share: float = 1.0
    # % to have at the end of the hour for a target of a later day (optimize_per_day() only: each day is optimised on its own)
    target_end: float | None = None
    # the lowest level (%) at the end of the hour the targets still ahead can be reached from (None: any level)
    target_need: float | None = None
    # the rule that would charge more in the hour is switched off: it charges what the target needs and no more
    target_only: bool = False
    # What the user has decided about grid charging in the hour (engine/grid_hours.py), "" = nothing: the plan is then exactly the one
    # without these fields. GRID_FORCED: it charges at the full rate as long as there is room in the battery, and holds then.
    # GRID_CLOSED: no charge from the grid. GRID_RELEASED: a closed hour that charges only what grid_for ("storm", "target") needs
    grid: str = ""
    grid_for: tuple = ()
    # The hour before chosen hours: the level (%) it may end at without grid charging having filled the room they need, and the steering
    # per kWh (battery side) above it, never in a cost or a total (optimize_chosen()). None: no chosen hour is next
    ceiling: float | None = None
    ceiling_cost: float = 0.0
    # False: the hour has no price, and buy is only the average of the others (an hour the user has chosen to charge in is planned all
    # the same, and what it costs is not known)
    priced: bool = True


@dataclass
class OptimizerConfig:
    battery_size: float  # kWh
    level_min: float  # %
    level_max: float  # %
    max_charge: float  # kWh per hour (AC)
    max_discharge: float  # kWh per hour (AC)
    efficiency: float  # one way, round trip = efficiency²
    wear: float  # currency per kWh out of the battery
    charge_efficiency_curve: EfficiencyCurve = ()
    discharge_efficiency_curve: EfficiencyCurve = ()
    curve_fallback_efficiency: float | None = None
    min_profit_per_kwh: float = 0.0  # steers the choice only: a kWh out of the battery has to earn this much
    min_sell_kwh: float = 0.0
    min_total_profit: float = 0.0  # steers the choice only: a sale hour (to the grid) has to earn this much
    price_scale: float = 1.0  # NEGATIVE_PRICE_MARGIN and the tie tolerance are for kroner (const/base.py price_scale)
    usage_reserve: float = 0.0  # % kept for the house; force discharge may not export below it
    step: float = 0.5  # % resolution of the battery level
    unsupported: frozenset = frozenset()  # actions the inverter can't run (never planned)
    solar_charging: bool = True  # False: the solar surplus never charges the battery (all of it is sold)
    # Energy older than this is not held back (powerwall_max_hours_old, None = no limit). The battery
    # empties first in, first out: what is in it at the start of an hour is the latest charges, so the
    # old energy is the usable level minus the % charged within the max age (and minus the part of
    # unknown age, which is never old).
    max_age_hours: float | None = None
    charged_before: tuple = ()  # ((hour, % level added), ...) charged before the first hour (the charging history)
    unaged: float = 0.0  # % level of unknown age
    # ((band start %, cap kW), ...): the battery takes less than max_charge in these battery level bands (utils/taper.py), () = no taper.
    # An hour charges at the lowest cap of the bands it can reach; every charge in the optimiser goes through step_hour()
    charge_taper: tuple = ()
    # ((band start %, cap kW), ...): the battery gives less than max_discharge in these low battery level bands (utils/discharge_taper.py),
    # () = none. An hour that uses the battery is walked down through the bands in step_hour()
    discharge_taper: tuple = ()
    # kWh (battery side) the battery system takes from the battery every hour for its own standby use (switch
    # standby_drain_in_plan, utils/standby.py); at the minimum level it is bought. 0.0: none, and every plan is exactly the
    # one without it. Never in the what-if replay, which counts the standby on its own
    standby_drain: float = 0.0
    # The measured efficiency curve of that direction is in use and already holds the standby use while the battery charges
    # (discharges) with it: no drain in that part of the hour (standby_curve_share(), engine/battery.py standby_curve_skips())
    standby_skip_charge: bool = False
    standby_skip_discharge: bool = False
    # Full charge (number full_charge_recommended): the battery has to reach full_level % at some hour up to and
    # including the hour that starts at full_deadline (naive local, like the hours). None: no requirement (the plan is
    # exactly the one without it). It is never a hard constraint: when it can't be met it is dropped (full_dropped).
    full_deadline: datetime.datetime | None = None
    full_level: float | None = None


@dataclass
class OptimizerResult:
    actions: list[str] = field(default_factory=list)
    grid_kwh: list[float] = field(default_factory=list)  # kWh bought for the battery per hour
    sold_kwh: list[float] = field(default_factory=list)  # kWh sold from the battery per hour
    levels: list[float] = field(default_factory=list)  # % at the end of each hour
    costs: list[float] = field(default_factory=list)  # currency per hour (negative = earned)
    total: float = 0.0  # currency incl. the value of the energy left at the end
    end_value: float = 0.0
    charged: list = field(default_factory=list)  # ((hour, % level added), ...) the plan's own charges
    old: list[float] = field(default_factory=list)  # % level older than max_age_hours at the start of each hour
    held_old: int = 0  # hours where holding old energy was replaced by using it
    unaged_end: float | None = None  # % level of unknown age left at the end (None: not tracked)
    # False: optimize_with_rules() used up its rounds and the plan still has an action whose rule is switched off
    converged: bool = True
    # full charge (cfg.full_deadline): the hour the plan first reaches cfg.full_level, and why the requirement was
    # dropped ("unreachable": no plan reaches it by the deadline; the plan is then the one without the requirement)
    full_reached: int | None = None
    full_dropped: str | None = None
    # the full charge plan whose forward pass used held old energy and so missed full (the result is then the plan without
    # the requirement): optimize_with_rules() learns the max. age limits from it, so the next round can reach full
    full_missed: OptimizerResult | None = field(default=None, repr=False)
    # the limit (kWh) each action was chosen with (grid_kwh and sold_kwh are rounded), and what the plan can be followed with again from
    # another level without calculating its tables again (engine/plan_value.py): one entry, or one per day of optimize_per_day()
    limits: list = field(default_factory=list, repr=False)
    reruns: list[Rerun] = field(default_factory=list, repr=False, compare=False)
    solved: Solved | None = field(default=None, repr=False, compare=False)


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


# Battery level target: the rule a charge or a hold belongs to that the plan needs to have the level in time. No switch of a rule
# forbids it (the switch level_target turns the target itself on and off)
LEVEL_TARGET_RULE = "level_target"
# % a plan may be under the target and still count as having it (rounding of the kWh, not of the plan: the DP aims at the level itself)
LEVEL_TARGET_MARGIN = 0.05


def has_level_target(hours: list[OptimizerHour]) -> bool:
    return any(hour.target is not None or hour.target_end is not None for hour in hours)


def _before_target(hour: OptimizerHour) -> OptimizerHour:
    """The part of the hour before the time of its target. A planned charge or sale of the hour runs in this part first."""
    share = hour.target_share
    if share >= 1.0 - 1e-9:
        return hour
    return replace(hour, fraction=hour.fraction * share, consumption=hour.consumption * share, solar=hour.solar * share)


def _sun_replaced(hour: OptimizerHour, level: float, cfg: OptimizerConfig, limit: float | None, grid_kwh: float) -> tuple[float, float]:
    """(kWh from the grid, cost) that a charge before the time of a target inside the hour has on top of what step_hour() counts.

    step_hour() gives the sun of the whole hour the battery first, so a battery the sun fills by the end of the hour buys nothing.
    The target needs the charge before the sun has come: it is bought, and the sun it takes the place of is sold."""
    if hour.target is None or hour.target_share >= 1.0 - 1e-9 or hour.solar <= 0.0:
        return 0.0, 0.0
    more = max(step_hour(_before_target(hour), level, "grid_charging", cfg, limit)[3] - grid_kwh, 0.0)
    return more, more * (hour.buy - hour.sell)


def _step_in_plan(
    hour: OptimizerHour, level: float, action: str, cfg: OptimizerConfig, limit: float | None = None, details: dict | None = None
) -> tuple[float, float, float, float]:
    """step_hour() of an hour of a given plan, with _sun_replaced() counted: what every total of a plan is made from."""
    new_level, cost, delivered, grid_kwh = step_hour(hour, level, action, cfg, limit, details)
    if action == "grid_charging" and hour.target is not None:
        more, more_cost = _sun_replaced(hour, level, cfg, limit, grid_kwh)
        if details is not None:
            details["grid"] += more
            details["solar_in"] -= more
        return new_level, cost + more_cost, delivered, grid_kwh + more
    return new_level, cost, delivered, grid_kwh


def level_at_target(
    hour: OptimizerHour, level: float, action: str, cfg: OptimizerConfig, limit: float | None, end_level: float,
    part: OptimizerHour | None = None,
) -> float:
    """The battery level at the time of the hour's target. end_level: at the end of the hour (the same when the target is there)."""
    if hour.target_share >= 1.0 - 1e-9:
        return end_level
    return step_hour(part or _before_target(hour), level, action, cfg, limit)[0]


def target_shortfall(
    hour: OptimizerHour, level: float, action: str, cfg: OptimizerConfig, limit: float | None, end_level: float,
    part: OptimizerHour | None = None,
) -> float:
    """% the hour is under its battery level target (0: it has the level, or there is no target)."""
    short = 0.0
    if hour.target is not None:
        short = max(hour.target - level_at_target(hour, level, action, cfg, limit, end_level, part), 0.0)
    if hour.target_end is not None:
        short += max(hour.target_end - end_level, 0.0)
    return short


def target_levels(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None],
    before: dict[int, float] | None = None,
) -> dict[int, float]:
    """{index: the battery level (%) a given plan has at the time of the hour's target} of every hour with a target.

    before: {index: kWh} of the hours where it is known how much of their charge comes before the time (else it runs first)."""
    level, levels = start_level, {}
    for index, hour in enumerate(hours):
        end_level = step_hour(hour, level, actions[index], cfg, limits[index])[0]
        if hour.target is not None:
            levels[index] = level_at_target(hour, level, actions[index], cfg, (before or {}).get(index, limits[index]), end_level)
        level = end_level
    return levels


def charge_before_target(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> dict[int, float]:
    """{index: kWh} of the grid charge hours of a given plan with a target inside the hour that the battery would not have in time
    without the charge (the level at the start of the hour and the sun until then are not enough): how much of the hour's charge
    has to be in the battery at the time (at most what the time before it gives)."""
    level, needed = start_level, {}
    for index, hour in enumerate(hours):
        limit = limits[index]
        if hour.target is not None and hour.target_share < 1.0 - 1e-9 and actions[index] == "grid_charging":
            part = _before_target(hour)
            idle = step_hour(part, level, HOLD, cfg)[0]
            if idle < hour.target - LEVEL_TARGET_MARGIN:
                exact = _charge_to(part, level, hour.target, cfg, float("inf"))
                if exact is None:
                    # a charge hour buys the standby use too: without that the smallest charge covers it. Else nothing more fits
                    # before the time (the sun takes all the battery can)
                    covered = step_hour(part, level, "grid_charging", cfg, 0.0)[0] >= hour.target - LEVEL_TARGET_MARGIN
                    exact = MIN_GRID_CHARGE_KWH if covered else 0.0
                room = cfg.max_charge * part.fraction
                kwh = min(exact, room, room if limit is None else limit)
                if kwh > 0.01:
                    needed[index] = kwh
        level = step_hour(hour, level, actions[index], cfg, limit)[0]
    return needed


def _grid_open(hour: OptimizerHour, need: str) -> bool:
    """Whether the hour may charge from the grid for a storm level or a battery level target (FOR_STORM, FOR_TARGET)."""
    return hour.grid in ("", GRID_FORCED) or (hour.grid == GRID_RELEASED and need in hour.grid_for)


def _lowest_start(hour: OptimizerHour, required: float, cfg: OptimizerConfig) -> float:
    """The lowest level (%) the hour can start at and still end at `required` with all the charge the battery can get in it."""
    to_percent = 100.0 / cfg.battery_size
    efficiency = efficiency_at_power(cfg.charge_efficiency_curve, cfg.max_charge * 1000.0, cfg.curve_fallback_efficiency or cfg.efficiency)
    if "grid_charging" in cfg.unsupported or not _grid_open(hour, FOR_TARGET):
        # only the sun the plan expects
        solar = min(hour.solar, cfg.max_charge * hour.fraction) if cfg.solar_charging else 0.0
        return max(cfg.level_min, required - solar * efficiency * to_percent)
    if cfg.charge_taper:
        return max(cfg.level_min, level_before_charge(
            cfg.charge_taper, required, hour.fraction, cfg.max_charge, cfg.battery_size / 100.0, min(efficiency, cfg.efficiency),
        ))
    return max(cfg.level_min, required - cfg.max_charge * hour.fraction * efficiency * to_percent)


def target_needs(hours: list[OptimizerHour], cfg: OptimizerConfig) -> list[float | None]:
    """The lowest level (%) at the end of every hour the targets of the later hours can still be reached from (None: any)."""
    needs: list[float | None] = [None] * len(hours)
    if cfg.battery_size <= 0.0:
        return needs
    need = None
    for index in reversed(range(len(hours))):
        hour = hours[index]
        needs[index] = need
        starts = [] if need is None else [_lowest_start(hour, need, cfg)]
        if hour.target is not None:
            starts.append(_lowest_start(_before_target(hour), hour.target, cfg))
        need = max(starts, default=None)
        if need is not None and need <= cfg.level_min + 1e-6:
            need = None
    return needs


def set_target_needs(hours: list[OptimizerHour], cfg: OptimizerConfig) -> None:
    """Give the hours target_need: what the targets still ahead need at the end of the hour, and the hour's own target."""
    for hour, need in zip(hours, target_needs(hours, cfg)):
        hour.target_need = need if hour.target is None else max(need or 0.0, hour.target)


def _charge_to(hour: OptimizerHour, level: float, aim: float, cfg: OptimizerConfig, whole: float | None = None) -> float | None:
    """The kWh from the grid that make the hour end at `aim` % and no higher (rounded up to 0.01, at least a charge the plan runs).
    None when the hour gets there without, or needs the full rate (which the optimiser has among its actions already).
    whole: what the whole hour takes, when `hour` is only the part of it before the time of a target. A target that needs all of
    that part gets it, and no charge after the time."""
    top = cfg.max_charge * hour.fraction
    whole = top if whole is None else whole
    low = step_hour(hour, level, "grid_charging", cfg, 0.0)[0]
    if aim - low <= 1e-6 or cfg.battery_size <= 0.0:
        return None
    kwh = min((aim - low) * cfg.battery_size / 100.0 / max(cfg.efficiency, 1e-6), top)
    for _ in range(4):  # the efficiency can follow the power
        gained = step_hour(hour, level, "grid_charging", cfg, kwh)[0] - low
        if gained <= 1e-9:
            return None
        if abs(gained - (aim - low)) < 1e-4:
            break
        kwh = min(kwh * (aim - low) / gained, top)
    kwh = max(math.ceil(kwh * 100.0 - 1e-3) / 100.0, MIN_GRID_CHARGE_KWH)
    return kwh if kwh < whole - 1e-6 else None


def _target_aims(hours: list[OptimizerHour], cfg: OptimizerConfig) -> list[tuple[OptimizerHour, float] | None]:
    """What a grid charge of each hour can aim at: (the part of the hour before the time, %) of the next target, with the standby
    use until then. None after the last target."""
    to_kwh = cfg.battery_size / 100.0
    aims: list[tuple[OptimizerHour, float] | None] = [None] * len(hours)
    ahead = None
    for position in reversed(range(len(hours))):
        hour = hours[position]
        if hour.target is not None:
            aims[position], ahead = (_before_target(hour), hour.target), hour.target
        elif hour.target_end is not None:
            aims[position], ahead = (hour, hour.target_end), hour.target_end
        elif ahead is not None:
            aims[position] = (hour, min(ahead, cfg.level_max))
        if ahead is not None and to_kwh > 0.0:
            ahead += cfg.standby_drain * hour.fraction / to_kwh
    return aims


def _beyond_target(aim: tuple[OptimizerHour, float], hour: OptimizerHour, level: float, kwh: float | None, cfg: OptimizerConfig) -> bool:
    """True when a grid charge from `level` gives more than the target it aims at needs: it ends over it, or goes on after its time."""
    part, percent = aim
    whole = cfg.max_charge * hour.fraction
    kwh = whole if kwh is None else kwh
    exact = _charge_to(part, level, percent, cfg, whole)
    if exact is not None and kwh <= exact + 1e-6:
        return False
    if part is not hour and kwh > cfg.max_charge * part.fraction + 0.01:
        return True
    return step_hour(part, level, "grid_charging", cfg, kwh)[0] > max(percent, level) + 1e-6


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


def _fresh(timestamp, cfg: OptimizerConfig, charges, unaged: float) -> float:
    """% level that is not older than cfg.max_age_hours at timestamp: the energy of unknown age and what was charged since.

    The history also counts a charge of the hour itself (it is just in); the plan's own charge of an hour is
    in the battery from the next hour.
    """
    since = timestamp - datetime.timedelta(hours=cfg.max_age_hours)
    return (
        unaged
        + sum(pct for charged_at, pct in cfg.charged_before if since < charged_at <= timestamp)
        + sum(pct for charged_at, pct in charges if since < charged_at < timestamp)
    )


def _unaged_left(unaged: float, level: float, cfg: OptimizerConfig) -> float:
    """The energy of unknown age is never old, so it counts as fresh and is used up last: the energy above it (the
    old kWh of the history) leaves first. It is capped by the usable energy in the battery."""
    return min(unaged, max(level - cfg.level_min, 0.0))


def old_energy(hour: OptimizerHour, level: float, cfg: OptimizerConfig, charges, unaged: float = 0.0) -> float:
    """% level older than the max age at the start of the hour (0 when there is none or at most one step).

    unaged: the % of energy of unknown age still in the battery (cfg.unaged, less what has left since).
    """
    if cfg.max_age_hours is None:
        return 0.0
    old = level - cfg.level_min - _fresh(hour.timestamp, cfg, charges, unaged)
    return old if old > cfg.step else 0.0


def old_energy_limits(hours: list[OptimizerHour], cfg: OptimizerConfig, charges, start_level: float, levels: list[float]) -> list[float | None]:
    """OptimizerHour.old_above of every hour for a plan with these charges and levels (None: the energy can't be old)."""
    limits: list[float | None] = []
    unaged = cfg.unaged
    for index, hour in enumerate(hours):
        unaged = _unaged_left(unaged, levels[index - 1] if index else start_level, cfg)
        above = cfg.level_min + _fresh(hour.timestamp, cfg, charges, unaged)
        limits.append(None if above + cfg.step >= cfg.level_max else round(above, 3))
    return limits


def enforce_max_age(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> tuple[list[str], list[float | None], list[float]]:
    """A given plan (e.g. the rules') without holding back energy older than cfg.max_age_hours.

    Walks the plan hour by hour; an hour that holds (house consumption, the battery keeps its energy)
    while old energy is in the battery uses the battery instead. Returns the actions, the kWh limits
    and the % level that was older than the max age at the start of each hour.
    """
    actions, limits = list(actions), list(limits)
    old_levels: list[float] = []
    charges: list = []
    level, unaged = start_level, cfg.unaged
    for index, hour in enumerate(hours):
        unaged = _unaged_left(unaged, level, cfg)
        old = old_energy(hour, level, cfg, charges, unaged)
        if old > 0.0 and actions[index] == HOLD and hour.consumption > 0.0 and hour.grid != GRID_FORCED and not storm_holds(hour, level, cfg):
            actions[index], limits[index] = "discharge_allowed", None
        previous = level
        level = step_hour(hour, level, actions[index], cfg, limits[index])[0]
        unaged = _unaged_left(unaged, level, cfg)
        if level > previous + 1e-6:
            charges.append((hour.timestamp, level - previous))
        old_levels.append(round(old, 2))
    return actions, limits, old_levels


def _level_from(
    hours: list[OptimizerHour], level: float, cfg: OptimizerConfig, actions: list[str], limits: list, first: int, stop: int
) -> float:
    """The battery level at the end of hours[stop] with these actions, from `level` at the start of hours[first]."""
    for index in range(first, stop + 1):
        level = step_hour(hours[index], level, actions[index], cfg, limits[index])[0]
    return level


def enforce_storm_floor(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> tuple[list[str], list[float | None], dict[int, tuple[str, str]]]:
    """A given plan (the rules') that keeps the storm level of every hour (OptimizerHour.floor).

    Walks the plan. A sale that the level caps (step_hour exports only down to it) is cut to what may be sold, or dropped:
    the plan lists exactly what the battery may do. At the first hour that ends under its level, the cheapest earlier (or
    same) hour is changed: a sale is cancelled, house use becomes a hold (the house buys from the grid), or grid charging is
    planned with as small a part of the charge rate as reaches the level (the full rate when no part does, and the next
    round goes on). The price of a sale is what it earns, the price of a hold or a charge what the grid kWh cost. Stops when
    no change raises the level at that hour (the level can't be reached).
    Returns the actions, the limits and {index: (what it was, what it is now)} of the hours that were changed.
    """
    actions, limits = list(actions), list(limits)
    changed: dict[int, tuple[str, str]] = {}
    hold = "discharge_allowed" if HOLD in cfg.unsupported else HOLD

    def record(index: int, action: str) -> None:
        changed[index] = (changed.get(index, (actions[index],))[0], action)
        actions[index] = action

    for _ in range(8 * len(hours) + 1):
        level, violation, capped = start_level, None, None
        levels_before: list[float] = []
        for index, hour in enumerate(hours):
            levels_before.append(level)
            details: dict = {}
            level = step_hour(hour, level, actions[index], cfg, limits[index], details)[0]
            if hour.floor is not None and actions[index] == "force_discharge":
                free: dict = {}
                step_hour(replace(hour, floor=None), levels_before[index], actions[index], cfg, limits[index], free)
                if free["sold"] > details["sold"] + 0.01:
                    capped = (index, details["sold"])
                    break
            if hour.floor is not None and level < hour.floor - 1e-6:
                violation = index
                break
        if capped is not None:
            index, sold = capped
            if sold < max(cfg.min_sell_kwh, 0.01):
                record(index, hold)
                limits[index] = None
            else:
                record(index, "force_discharge")
                limits[index] = math.floor(sold * 100.0) / 100.0
            continue
        if violation is None:
            break
        floor = hours[violation].floor
        current = level
        best = None  # (price, index, action, limit)
        for index in range(violation + 1):
            hour = hours[index]
            if hour.grid == GRID_FORCED:
                continue  # it charges all it can already
            before = levels_before[index]
            candidates: list[tuple[float, str, float | None]] = []
            if actions[index] == "force_discharge" and hold not in hour.forbidden:
                candidates.append((hour.sell, hold, None))
            if actions[index] == "discharge_allowed" and hold != "discharge_allowed" and hour.consumption > 0.0 and hold not in hour.forbidden:
                candidates.append((hour.buy, hold, None))
            if (
                "grid_charging" not in cfg.unsupported
                and _grid_open(hour, FOR_STORM)
                and before < cfg.level_max - 0.01
                and not (actions[index] == "grid_charging" and limits[index] is None)
            ):
                for fraction in FRACTIONS:
                    candidates.append((hour.buy, "grid_charging", None if fraction == 1.0 else cfg.max_charge * hour.fraction * fraction))
            for price, action, limit in candidates:
                if action == "grid_charging" and limits[index] is not None and actions[index] == "grid_charging" and limit is not None and limit <= limits[index]:
                    continue  # not more than the plan charges already
                trial_actions, trial_limits = list(actions), list(limits)
                trial_actions[index], trial_limits[index] = action, limit
                raised = _level_from(hours, before, cfg, trial_actions, trial_limits, index, violation)
                if raised <= current + 1e-6:
                    continue
                if action == "grid_charging" and raised < floor - 1e-6 and limit is not None:
                    continue  # a smaller part that doesn't reach the level: the full rate is tried
                if best is None or price < best[0] - 1e-9:
                    best = (price, index, action, limit)
                break  # the smallest part that works (or the cancelled sale, or the hold) of this hour
        if best is None:
            break
        _, index, action, limit = best
        record(index, action)
        limits[index] = limit
    return actions, limits, changed


def storm_holds_not_needed(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None], changed
) -> set[int]:
    """The hours enforce_storm_floor() made a hold where using the battery would not take it further under a storm level (a sale so
    small that it was dropped, or a hold that the later ones made needless): energy older than the max. age may still be used there."""

    def shortfall(plan_actions: list[str], plan_limits: list) -> float:
        level, total = start_level, 0.0
        for index, hour in enumerate(hours):
            level = step_hour(hour, level, plan_actions[index], cfg, plan_limits[index])[0]
            total += max((hour.floor or 0.0) - level, 0.0)
        return total

    held = sorted(index for index in changed if actions[index] == HOLD)
    if not held:
        return set()
    free, base = set(), shortfall(actions, limits)
    actions, limits = list(actions), list(limits)
    for index in held:
        trial, trial_limits = list(actions), list(limits)
        trial[index], trial_limits[index] = "discharge_allowed", None
        if shortfall(trial, trial_limits) <= base + 1e-6:
            free.add(index)
            actions, limits = trial, trial_limits  # together they must not take it under the level either
    return free


def enforce_level_target(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> tuple[list[str], list[float | None], dict[int, tuple[str, str]]]:
    """A given plan (the rules') that has the level of every battery level target (OptimizerHour.target) in time.

    The targets are taken in the order of time. For each, the hour up to it that gives a kWh in the battery cheapest is changed, one
    at a time, until the level is there: a sale is dropped (the battery still supplies the house in the hour), the sun is stored
    instead of sold, the hour is held (no sale, and the house buys from the grid), or the grid charges what is missing. The price of
    a change is all that the plan costs more with it until the target (the lost sale, the house's own purchase, the charge, less the
    wear and what the energy is used for on the way) per kWh the target gets of it, so the losses count too. An hour can be
    changed again. Stops when no change raises the level (it can't be reached).
    Returns the actions, the limits and {index: (what it was, what it is now)} of the hours that were changed.
    """
    actions, limits = list(actions), list(limits)
    changed: dict[int, tuple[str, str]] = {}
    hold = "discharge_allowed" if HOLD in cfg.unsupported else HOLD

    def at_target(first: int, level: float, plan_actions: list[str], plan_limits: list, index_target: int) -> tuple[float, float]:
        """(the level at the time of the target, what the hours from `first` to it cost)."""
        total = 0.0
        for index in range(first, index_target):
            level, cost = _step_in_plan(hours[index], level, plan_actions[index], cfg, plan_limits[index])[:2]
            total += cost
        end_level, cost = _step_in_plan(hours[index_target], level, plan_actions[index_target], cfg, plan_limits[index_target])[:2]
        return level_at_target(hours[index_target], level, plan_actions[index_target], cfg, plan_limits[index_target], end_level), total + cost

    for target_index in [index for index, hour in enumerate(hours) if hour.target is not None]:
        aim = hours[target_index].target
        for _ in range(6 * (target_index + 1) + 1):
            before, level = [], start_level
            for index in range(target_index + 1):
                before.append(level)
                level = step_hour(hours[index], level, actions[index], cfg, limits[index])[0]
            current = at_target(target_index, before[target_index], actions, limits, target_index)[0]
            if current >= aim - LEVEL_TARGET_MARGIN / 2:
                break
            best = None  # (price per kWh in the battery, index, action, limit)
            for index in range(target_index + 1):
                hour = hours[index]
                if hour.grid == GRID_FORCED:
                    continue  # it charges all it can already

                def reached(action: str, limit: float | None, index: int = index) -> tuple[float, float]:
                    trial_actions, trial_limits = list(actions), list(limits)
                    trial_actions[index], trial_limits[index] = action, limit
                    return at_target(index, before[index], trial_actions, trial_limits, target_index)

                now = at_target(index, before[index], actions, limits, target_index)[1]

                def price_of(level: float, cost: float, now: float = now) -> float:
                    """What the plan costs more up to the target, per kWh in the battery the target gets of it (no more than it lacks)."""
                    return (cost - now) / ((min(level, aim) - current) * cfg.battery_size / 100.0)

                candidates = []
                if actions[index] == "force_discharge":
                    candidates.append("discharge_allowed")
                if hold not in hour.forbidden and (
                    (actions[index] == "blocked_solar_charge" and hour.solar > 0.0 and cfg.solar_charging)
                    or (actions[index] in ("force_discharge", "discharge_allowed") and hold != actions[index] and hour.consumption > 0.0)
                ):
                    candidates.append(hold)
                enough = False
                for action in candidates:
                    level, cost = reached(action, None)
                    if level <= current + 1e-6:
                        continue
                    enough = enough or level >= aim
                    price = price_of(level, cost)
                    if best is None or price < best[0] - 1e-9:
                        best = (price, index, action, None)
                full = cfg.max_charge * hour.fraction
                planned = actions[index] == "grid_charging"
                if enough or "grid_charging" in cfg.unsupported or not _grid_open(hour, FOR_TARGET) or (planned and (limits[index] is None or limits[index] >= full - 1e-6)):
                    continue
                highest = reached("grid_charging", full)[0]
                if highest <= current + 1e-6:
                    continue
                limit = full
                if highest > aim:
                    # as little as reaches the level (rounded up, at least a charge that is run)
                    low, high = (limits[index] or 0.0) if planned else 0.0, full
                    for _step in range(20):
                        middle = (low + high) / 2.0
                        if reached("grid_charging", middle)[0] >= aim:
                            high = middle
                        else:
                            low = middle
                    limit = min(max(math.ceil(high * 100.0 - 1e-3) / 100.0, MIN_GRID_CHARGE_KWH), full)
                level, cost = reached("grid_charging", limit)
                if level <= current + 1e-6:
                    continue
                price = price_of(level, cost)
                if best is None or price < best[0] - 1e-9:
                    best = (price, index, "grid_charging", limit)
            if best is None:
                break
            _, index, action, limit = best
            changed[index] = (changed.get(index, (actions[index],))[0], action)
            actions[index], limits[index] = action, limit
    return actions, limits, changed


def taper_cuts(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None], result: OptimizerResult
) -> dict[int, float]:
    """{index: kWh} of the grid charge hours of a given plan (the rules') that ask more than the battery takes.

    result is simulate() of the plan with cfg (the battery tapers there); the same hour without the taper is what the plan was
    made for. Only the taper counts: an hour that asks more than its part of an hour allows is not a taper's doing."""
    plain = replace(cfg, charge_taper=())
    cuts: dict[int, float] = {}
    for index, hour in enumerate(hours):
        if actions[index] != "grid_charging":
            continue
        before = result.levels[index - 1] if index else start_level
        full = step_hour(hour, before, "grid_charging", plain, limits[index])[3]
        if result.grid_kwh[index] < full - 0.03:
            cuts[index] = result.grid_kwh[index]
    return cuts


def discharge_taper_cuts(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None], result: OptimizerResult
) -> dict[int, tuple[float, float, float]]:
    """{index: (kWh, share, capacity)} of the sale hours of a given plan (the rules') where the battery gives less than the
    plan was made for at its level: the kWh of the sale it gives, the share of the sale it gives (tapered / without the
    taper, from the same level in the same step, so the part of the current hour that has passed is in both and cancels),
    and the most it gives in the hour at its pace (the discharge rate walked down through the bands, for the cap of a sell
    period: a sale in some of the hour's periods can fit in the hour and still be more than its periods give).

    Like taper_cuts() for discharging: result is simulate() of the plan with cfg (the battery gives less when it is nearly
    empty there); the same hour from the same level without the discharge taper is what the plan was made for."""
    plain = replace(cfg, discharge_taper=())
    cuts: dict[int, tuple[float, float, float]] = {}
    for index, hour in enumerate(hours):
        if actions[index] != "force_discharge":
            continue
        before = result.levels[index - 1] if index else start_level
        tapered: dict = {}
        full: dict = {}
        step_hour(hour, before, "force_discharge", cfg, limits[index], tapered)
        step_hour(hour, before, "force_discharge", plain, limits[index], full)
        # the rate itself (walked down through the bands), as the rules size their sell periods: not the energy left, and
        # not the efficiency, which differs between the two powers
        capacity = discharge_energy_kwh(cfg.discharge_taper, before, hour.fraction, cfg.max_discharge, cfg.battery_size / 100.0, cfg.efficiency)
        if tapered["sold"] < full["sold"] - 0.03 or capacity < cfg.max_discharge * hour.fraction - 0.03:
            share = max(tapered["sold"], 0.0) / full["sold"] if full["sold"] > 0 else 1.0
            cuts[index] = (max(tapered["sold"], 0.0), min(share, 1.0), max(capacity, 0.0))
    return cuts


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


def _left_out(
    hour: OptimizerHour, level: float, action: str, limit: float | None, cfg: OptimizerConfig, aim: tuple[OptimizerHour, float] | None = None,
    exact: float | None = None, top_up: bool = False,
) -> bool:
    """True when what the user has decided for the hour (OptimizerHour.grid) leaves this option out. At least one is always left.

    aim, exact: the battery level target ahead and the charge that ends exactly at it (_optimize_targets()), None without one."""
    if hour.grid == GRID_FORCED:
        if _allowed(hour, level, "grid_charging", cfg, 0.0, top_up=top_up):
            return action != "grid_charging" or limit != cfg.max_charge
        # full: it holds. Used in the same hour, the battery would charge and discharge in turns until the hour is over
        return action != HOLD and HOLD not in cfg.unsupported
    if action != "grid_charging":
        return False
    if hour.grid == GRID_CLOSED:
        return True
    if FOR_STORM in hour.grid_for and hour.floor_ahead is not None:
        # up to the storm level: the smallest part of the charge rate that reaches it
        less = max((cfg.max_charge if limit is None else limit) - cfg.max_charge * FRACTIONS[0], 0.0)
        if step_hour(hour, level, action, cfg, less)[0] < hour.floor_ahead - 1e-6:
            return False
    if FOR_TARGET in hour.grid_for and aim is not None:
        return limit != exact and _beyond_target(aim, hour, level, limit, cfg)
    return True


# Full charge: what a plan that is not full by the deadline pays in the DP (steering only, never in a cost). Large and finite,
# so the DP can't become infeasible: when no plan reaches full, every plan of the layer pays it, which is how it is detected.
FULL_CHARGE_PENALTY = 1e9
FULL_CHARGE_RULE = "full_charge_planner"
# the charge (or, in a full battery, the hold) of an hour the user has chosen to charge in (engine/grid_hours.py): never forbidden
CHOSEN_HOUR_RULE = "chosen_hour"


def _penalty_scale(cfg: OptimizerConfig) -> float:
    """The steering penalties (storm shortfall, full charge) are per kWh in a currency worth about a krone: in a currency
    worth much less (VND, IDR: prices in the thousands) a price difference could be larger than the penalty, so they follow
    the scale up. Never down: kroner and euro plans are unchanged."""
    return max(cfg.price_scale, 1.0)


def _full_charge_deadline(hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig) -> int | None:
    """Index of the last hour of the full charge requirement (cfg.full_deadline), None without one.

    None too when the battery is full already at the start, or when no hour of these hours is before the deadline."""
    if cfg.full_deadline is None or cfg.full_level is None or start_level >= cfg.full_level - 1e-6:
        return None
    return next((i for i in range(len(hours) - 1, -1, -1) if hours[i].timestamp <= cfg.full_deadline), None)


def _full_charge_layer(
    hour: OptimizerHour, levels: list[float], index, options, full: list[float], not_full: list[float] | None,
    cfg: OptimizerConfig, later: _Later, to_kwh: float,
) -> tuple[list[float], list[tuple[str, float | None]]]:
    """One hour of the DP for the plans that have not been full yet (full charge requirement).

    full: the value of the next hour for plans that have been full (the plain DP), not_full: of those that have not
    (None in the deadline hour: not full at its end pays FULL_CHARGE_PENALTY). Solar charging can't be blocked before
    the battery has been full. The steering terms are those of optimize().

    The table works on the 0.5 % grid, the plan follows the exact level (up to step / 2 lower): full in the table is
    step / 2 above full_level, so a plan that is full here is full at its exact level too (at most level_max, which a
    charge reaches exactly)."""
    reached = min(cfg.full_level + cfg.step / 2, cfg.level_max) - 1e-6
    new_value, new_choice = [], []
    for level in levels:
        best_cost, best_option = None, options[0]
        for option in options:
            action, limit = option
            if action == "blocked_solar_charge" or (hour.grid and _left_out(hour, level, action, limit, cfg, top_up=True)):
                continue
            new_level, cost, delivered, _ = step_hour(hour, level, action, cfg, limit)
            if not _allowed(hour, level, action, cfg, delivered, later, top_up=True):
                continue
            if new_level >= reached:
                after = full[index(new_level)]
            elif not_full is None:
                after = full[index(new_level)] + FULL_CHARGE_PENALTY * _penalty_scale(cfg)
            else:
                after = not_full[index(new_level)]
            total = cost + delivered * cfg.min_profit_per_kwh + after
            if hour.ceiling is not None:
                total += max(new_level - hour.ceiling, 0.0) * to_kwh * hour.ceiling_cost
            if hour.floor is not None:  # the storm warning's level, as in optimize()
                total += max(hour.floor - new_level, 0.0) * to_kwh * STORM_SHORTFALL_PENALTY * _penalty_scale(cfg)
            if action == "force_discharge":
                total += cfg.min_total_profit
            if best_cost is None or total < best_cost - 1e-9:
                best_cost, best_option = total, option  # the same object: the tables of every round are kept (Solved)
        new_value.append(FULL_CHARGE_PENALTY * _penalty_scale(cfg) * 2 if best_cost is None else best_cost)
        new_choice.append(best_option)
    return new_value, new_choice


def _grid_index(cfg: OptimizerConfig):
    """level (%) -> the index of the nearest grid level of the tables."""
    steps = int(round((cfg.level_max - cfg.level_min) / cfg.step))

    def index(level: float) -> int:
        return min(max(int(round((level - cfg.level_min) / cfg.step)), 0), steps)

    return index


@dataclass
class _Tables:
    """The tables of optimize() from hour `first` on: the cost from the start of that hour and the action per hour and grid level."""

    value: list[float]
    choice: list[list[tuple[str, float | None]]]
    full_value: list[float] | None  # of the plans that have not been full yet (only with a full charge that is due)
    full_choice: list[list[tuple[str, float | None]]]


def _tables(
    hours: list[OptimizerHour], cfg: OptimizerConfig, end_value_per_kwh: float, later: list[_Later], deadline: int | None, first: int = 0
) -> _Tables:
    """The dynamic programming of optimize(), backward from the end to hour `first`."""
    steps = int(round((cfg.level_max - cfg.level_min) / cfg.step))
    levels = [cfg.level_min + i * cfg.step for i in range(steps + 1)]
    to_kwh = cfg.battery_size / 100.0
    index = _grid_index(cfg)

    def worth(table: list[float], level: float) -> float:
        """The table's cost from a level. A standby drain moves a level less than the grid's step in an hour, so with one the
        table is read between its two grid levels; without one it is the nearest grid level, as always."""
        if cfg.standby_drain <= 0.0:
            return table[index(level)]
        position = min(max((level - cfg.level_min) / cfg.step, 0.0), float(steps))
        low = min(int(position), steps)
        high = min(low + 1, steps)
        return table[low] + (table[high] - table[low]) * (position - low)

    # value[i] = lowest cost from this hour to the end starting at levels[i]
    value = [-(level - cfg.level_min) * to_kwh * end_value_per_kwh for level in levels]
    options = [(action, None) for action in ACTIONS if action not in ("grid_charging", "force_discharge")]
    options += [("grid_charging", cfg.max_charge * fraction) for fraction in FRACTIONS]
    options += [("force_discharge", cfg.max_discharge * fraction) for fraction in FRACTIONS]  # capped per hour by its rate
    choice: list[list[tuple[str, float | None]]] = []
    # full charge: a second layer for the plans that have not been full yet, only up to the deadline and only with a requirement
    full_value: list[float] | None = None
    full_choice: list[list[tuple[str, float | None]]] = []
    for position in reversed(range(first, len(hours))):
        hour = hours[position]
        new_value, new_choice = [], []
        for level in levels:
            best_cost, best_option = None, options[0]
            for option in options:
                action, limit = option
                if hour.grid and _left_out(hour, level, action, limit, cfg):
                    continue
                new_level, cost, delivered, _ = step_hour(hour, level, action, cfg, limit)
                if not _allowed(hour, level, action, cfg, delivered, later[position]):
                    continue
                # min_profit_per_kwh / min_total_profit only steer the choice, the reported costs are real money
                total = cost + delivered * cfg.min_profit_per_kwh + worth(value, new_level)
                if hour.ceiling is not None:
                    total += max(new_level - hour.ceiling, 0.0) * to_kwh * hour.ceiling_cost
                if hour.floor is not None:
                    total += max(hour.floor - new_level, 0.0) * to_kwh * STORM_SHORTFALL_PENALTY * _penalty_scale(cfg)
                if action == "force_discharge":
                    total += cfg.min_total_profit
                if best_cost is None or total < best_cost - 1e-9:
                    best_cost, best_option = total, option  # the same object: the tables of every round are kept (Solved)
            new_value.append(best_cost)
            new_choice.append(best_option)
        if deadline is not None and position <= deadline:
            full_value, layer = _full_charge_layer(
                hour, levels, index, options, value, full_value if position < deadline else None, cfg, later[position], to_kwh
            )
            full_choice = [layer, *full_choice]
        value, choice = new_value, [new_choice, *choice]
    return _Tables(value, choice, full_value, full_choice)


@dataclass
class Rerun:
    """What optimize() made a plan of, with its tables: optimize(rerun=...) follows the same tables from another level, which is the
    plan it would make there (the tables hold every level), without the work of making them."""

    hours: list[OptimizerHour]
    cfg: OptimizerConfig
    end_value: float
    tables: _Tables | _TargetTables


class TooMuchWork(Exception):
    """Solved.hours_left is used up."""


@dataclass
class Solved:
    """The tables of every round of a plan. They hold every start level, so the same plan from another level (engine/plan_value.py)
    only makes the tables of the rounds that go another way: a rule that is off and the age of the energy depend on the level."""

    hours: list[OptimizerHour]
    cfg: OptimizerConfig
    end_value: float
    per_day: bool = False
    tables: dict = field(default_factory=dict)
    hours_left: int | None = None  # of the tables that may still be made (None: no limit)

    def get(self, hours: list[OptimizerHour], cfg: OptimizerConfig, end_value: float, deadline: int | None, make):
        """The tables of these hours as they are now; make() makes them. (Nothing of the age of the energy but the hours' old_above is in
        the tables.)"""
        state = tuple(tuple(frozenset(value) if name == "forbidden" else value for name, value in vars(hour).items()) for hour in hours)
        key = (state, repr(replace(cfg, charged_before=(), unaged=0.0)), end_value, deadline)
        if key not in self.tables:
            if self.hours_left is not None:
                self.hours_left -= len(hours)
                if self.hours_left < 0:
                    raise TooMuchWork
            self.tables[key] = make()
        return self.tables[key]


def optimize(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value_per_kwh: float, rerun: Rerun | None = None,
    forced: list[tuple[str, float | None]] | None = None, solved: Solved | None = None,
) -> OptimizerResult:
    """Cheapest action per hour for the whole horizon (backward dynamic programming).

    end_value_per_kwh values the energy left in the battery (battery side) at the end of the
    horizon, else the cheapest plan would always empty the battery in the last hours.
    rerun: the tables of a plan of the same hours (Rerun). forced: what the first hours do instead of what the tables choose
    ((action, limit) of each), to see what it would cost. Neither is used for the plan itself. solved: where the tables are kept.
    """
    if has_level_target(hours):
        return _optimize_targets(hours, start_level, cfg, end_value_per_kwh, rerun, forced, solved)
    to_kwh = cfg.battery_size / 100.0
    index = _grid_index(cfg)
    deadline = _full_charge_deadline(hours, start_level, cfg)
    if rerun is None:
        def make() -> _Tables:
            return _tables(hours, cfg, end_value_per_kwh, _later(hours, cfg), deadline)

        tables = make() if solved is None else solved.get(hours, cfg, end_value_per_kwh, deadline, make)
    else:
        tables = rerun.tables
        if tables.full_value is None:
            deadline = None  # the plan had no full charge to reach: nor does the same plan from another level
    choice, full_value, full_choice = tables.choice, tables.full_value, tables.full_choice

    result = OptimizerResult(reruns=[Rerun(hours, cfg, end_value_per_kwh, tables)])
    # the deadline hour for the "reached full" check, also when the table can't promise full (the plan may still reach it
    # between the table's grid and full_level: then it is reached, not dropped)
    last = deadline
    # no plan reaches full by the deadline: the requirement is dropped and the plan is the one without it
    if deadline is not None and full_value[index(start_level)] >= FULL_CHARGE_PENALTY * _penalty_scale(cfg) / 2:
        result.full_dropped, deadline = "unreachable", None
    level, unaged = start_level, cfg.unaged
    for position, (hour, hour_choice) in enumerate(zip(hours, choice)):
        action, limit = hour_choice[index(level)]
        if deadline is not None and position <= deadline and result.full_reached is None:
            action, limit = full_choice[position][index(level)]
        if forced is not None and position < len(forced):
            action, limit = forced[position]
        # the age of the energy follows from this plan's own charges, so it is checked on the way: old
        # energy is never held back (the table above only knows the limits of the previous round)
        unaged = _unaged_left(unaged, level, cfg)
        old = old_energy(hour, level, cfg, result.charged, unaged)
        if old > 0.0 and action == HOLD and hour.consumption > 0.0 and hour.grid != GRID_FORCED and not storm_holds(hour, level, cfg):
            action, limit = "discharge_allowed", None
            result.held_old += 1
        previous = level
        level, cost, delivered, grid_kwh = step_hour(hour, level, action, cfg, limit)
        unaged = _unaged_left(unaged, level, cfg)
        result.unaged_end = unaged
        if level > previous + 1e-6:
            result.charged.append((hour.timestamp, level - previous))
        result.old.append(round(old, 2))
        result.actions.append(action)
        result.limits.append(limit)
        result.grid_kwh.append(round(grid_kwh, 2))
        result.sold_kwh.append(round(delivered - min(delivered, hour.consumption), 2) if action == "force_discharge" else 0.0)
        result.levels.append(round(level, 1))
        result.costs.append(round(cost, 3))
        if last is not None and position <= last and result.full_reached is None and level >= cfg.full_level - 1e-6:
            result.full_reached = position  # the exact level, not the 0.5 % grid of the DP
    if result.full_reached is not None:
        result.full_dropped = None
    elif deadline is not None and rerun is None:
        # the forward pass left the table's plan (old energy is used instead of held) and doesn't reach full: the holds and
        # charges made for the full charge are not kept, the plan is the one without the requirement. It is dropped unless
        # that plan reaches full by itself (its levels are rounded to 0.1 %). The failed plan is kept for its max. age limits.
        plain = optimize(hours, start_level, replace(cfg, full_deadline=None, full_level=None), end_value_per_kwh, solved=solved)
        plain.full_reached = next((j for j, value in enumerate(plain.levels[: last + 1]) if value >= cfg.full_level - 1e-6), None)
        plain.full_dropped = None if plain.full_reached is not None else "unreachable"
        plain.full_missed = result
        return plain
    result.end_value = (level - cfg.level_min) * to_kwh * end_value_per_kwh
    result.total = sum(result.costs) - result.end_value
    return result


@dataclass
class _TargetTables:
    """The tables of _optimize_targets(): the cost from the start of each hour up to the last target, and _tables() after it."""

    value: list[list[float]]
    missing: dict[int, list[float]]  # of the plans that have not been full yet
    after: _Tables

    @property
    def full_value(self) -> dict | None:
        return self.missing or None


def _optimize_targets(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value_per_kwh: float, rerun: Rerun | None = None,
    forced: list[tuple[str, float | None]] | None = None, solved: Solved | None = None,
) -> OptimizerResult:
    """optimize() for hours with a battery level target (OptimizerHour.target). Without a target optimize() never comes here.

    The same dynamic programming, the same steering terms and the same second layer for a full charge that is due: the target and
    the full charge are two conditions of their own. What is different:
    - a plan pays STORM_SHORTFALL_PENALTY per kWh it is under the target at the time of the target, which can be inside an hour
      (level_at_target());
    - an hour before a target can also charge exactly up to it, so the target never buys a quarter of an hour's charge too much;
    - the tables are read between the grid levels, and the way forward chooses each action from the exact level instead of the
      nearest grid level: half a step under the target is a missed target.

    Only up to the last target. The hours after it have the tables and the choices of optimize() itself (_tables()), so the
    target changes them only through the level it leaves in the battery. Before it the plan can still be a few hundredths cheaper
    than optimize() would make it (it reads its tables finer), so the difference of the two can be a little under 0.
    """
    steps = int(round((cfg.level_max - cfg.level_min) / cfg.step))
    levels = [cfg.level_min + i * cfg.step for i in range(steps + 1)]
    to_kwh = cfg.battery_size / 100.0
    short_cost = to_kwh * STORM_SHORTFALL_PENALTY * _penalty_scale(cfg)
    full_penalty = FULL_CHARGE_PENALTY * _penalty_scale(cfg)

    def worth(table: list[float], level: float) -> float:
        position = min(max((level - cfg.level_min) / cfg.step, 0.0), float(steps))
        low = min(int(position + 1e-9), steps)
        high = min(low + 1, steps)
        if position - low <= 1e-9:
            return table[low]
        if max(table[low], table[high]) >= full_penalty / 2:
            return max(table[low], table[high])  # full can't be reached from one of the two: never counted on in between
        return table[low] + (table[high] - table[low]) * (position - low)

    options = [(action, None) for action in ACTIONS if action not in ("grid_charging", "force_discharge")]
    options += [("grid_charging", cfg.max_charge * fraction) for fraction in FRACTIONS]
    options += [("force_discharge", cfg.max_discharge * fraction) for fraction in FRACTIONS]
    later = _later(hours, cfg)
    deadline = _full_charge_deadline(hours, start_level, cfg)
    if rerun is not None and rerun.tables.full_value is None:
        deadline = None  # as in optimize()
    parts = [_before_target(hour) if hour.target is not None else None for hour in hours]
    aims = _target_aims(hours, cfg)
    # the first hour after the last target: from there on it is optimize()
    tail = 1 + max(position for position, hour in enumerate(hours) if hour.target is not None or hour.target_end is not None)
    made = rerun.tables if rerun is not None else None
    if solved is not None and made is None:
        # (filled in below, when it is new)
        made = solved.get(hours, cfg, end_value_per_kwh, deadline, lambda: _TargetTables([], {}, None))
    fresh = made is None or not made.value
    after = _tables(hours, cfg, end_value_per_kwh, later, deadline, tail) if fresh else made.after
    index = _grid_index(cfg)

    # the cost from the start of each hour: of the plans that have been full (or need not be), and of those that have not
    tables: list[list[float]] = [[]] * tail + [after.value]
    missing_tables: dict[int, list[float]] = {} if after.full_value is None else {tail: after.full_value}
    if not fresh:
        tables, missing_tables = made.value, made.missing

    def best(position: int, level: float, missing: bool, full_from: float) -> tuple[float, tuple[str, float | None]]:
        """The cheapest action of the hour from a level. missing: the battery has not been full yet and has to be."""
        hour, part, aim = hours[position], parts[position], aims[position]
        after_full = tables[position + 1]
        after_missing = missing_tables.get(position + 1) if missing and position < deadline else None
        exact = (
            _charge_to(aim[0], level, aim[1], cfg, cfg.max_charge * hour.fraction)
            if aim is not None and level < aim[1] and "grid_charging" not in cfg.unsupported else None
        )
        best_cost, best_option = None, options[0]
        for option in options if exact is None else (*options, ("grid_charging", exact)):
            action, limit = option
            if missing and action == "blocked_solar_charge":
                continue
            if hour.grid and _left_out(hour, level, action, limit, cfg, aim, exact, missing):
                continue
            new_level, cost, delivered, bought = step_hour(hour, level, action, cfg, limit)
            if not _allowed(hour, level, action, cfg, delivered, later[position], top_up=missing):
                continue
            if part is not None and action == "grid_charging":
                cost += _sun_replaced(hour, level, cfg, limit, bought)[1]
            if (
                hour.target_only and action == "grid_charging" and limit != exact and not missing and hour.floor_ahead is None
                and hour.grid != GRID_FORCED
            ):
                # a charge that gives more than the target needs would be the charge of a rule that is switched off
                if aim is None or _beyond_target(aim, hour, level, limit, cfg):
                    continue
            if not missing or new_level >= full_from:
                rest = worth(after_full, new_level)
            elif after_missing is None:
                rest = worth(after_full, new_level) + full_penalty
            else:
                rest = worth(after_missing, new_level)
            # min_profit_per_kwh / min_total_profit only steer the choice, as in optimize()
            total = cost + delivered * cfg.min_profit_per_kwh + rest
            if hour.ceiling is not None:
                total += max(new_level - hour.ceiling, 0.0) * to_kwh * hour.ceiling_cost
            if hour.floor is not None:
                total += max(hour.floor - new_level, 0.0) * short_cost
            if part is not None or hour.target_end is not None:
                total += target_shortfall(hour, level, action, cfg, limit, new_level, part) * short_cost
            if action == "force_discharge":
                total += cfg.min_total_profit
            if best_cost is None or total < best_cost - 1e-9:
                best_cost, best_option = total, option  # the same object: the tables of every round are kept (Solved)
        return full_penalty * 2 if best_cost is None else best_cost, best_option

    reached = min(cfg.full_level + cfg.step / 2, cfg.level_max) - 1e-6 if deadline is not None else 0.0
    for position in reversed(range(tail)) if fresh else ():
        tables[position] = [best(position, level, False, 0.0)[0] for level in levels]
        if deadline is not None and position <= deadline:
            missing_tables[position] = [best(position, level, True, reached)[0] for level in levels]

    if made is None:
        made = _TargetTables(tables, missing_tables, after)
    made.value, made.missing, made.after = tables, missing_tables, after
    result = OptimizerResult(reruns=[Rerun(hours, cfg, end_value_per_kwh, made)])
    last = deadline
    if deadline is not None and best(0, start_level, True, cfg.full_level - 1e-6)[0] >= full_penalty / 2:
        result.full_dropped, deadline = "unreachable", None
    level, unaged = start_level, cfg.unaged
    for position, hour in enumerate(hours):
        missing = deadline is not None and position <= deadline and result.full_reached is None
        if forced is not None and position < len(forced):
            action, limit = forced[position]
        elif position < tail:
            action, limit = best(position, level, missing, cfg.full_level - 1e-6 if missing else 0.0)[1]
        else:
            action, limit = (after.full_choice if missing else after.choice)[position - tail][index(level)]
        unaged = _unaged_left(unaged, level, cfg)
        old = old_energy(hour, level, cfg, result.charged, unaged)
        if old > 0.0 and action == HOLD and hour.consumption > 0.0 and hour.grid != GRID_FORCED and not storm_holds(hour, level, cfg):
            action, limit = "discharge_allowed", None
            result.held_old += 1
        previous = level
        level, cost, delivered, grid_kwh = _step_in_plan(hour, level, action, cfg, limit)
        unaged = _unaged_left(unaged, level, cfg)
        result.unaged_end = unaged
        if level > previous + 1e-6:
            result.charged.append((hour.timestamp, level - previous))
        result.old.append(round(old, 2))
        result.actions.append(action)
        result.limits.append(limit)
        result.grid_kwh.append(round(grid_kwh, 2))
        result.sold_kwh.append(round(delivered - min(delivered, hour.consumption), 2) if action == "force_discharge" else 0.0)
        result.levels.append(round(level, 1))
        result.costs.append(round(cost, 3))
        if last is not None and position <= last and result.full_reached is None and level >= cfg.full_level - 1e-6:
            result.full_reached = position
    if result.full_reached is not None:
        result.full_dropped = None
    elif deadline is not None and rerun is None:
        # as in optimize(): the full charge is dropped, never the target
        plain = _optimize_targets(hours, start_level, replace(cfg, full_deadline=None, full_level=None), end_value_per_kwh, solved=solved)
        plain.full_reached = next((j for j, value in enumerate(plain.levels[: last + 1]) if value >= cfg.full_level - 1e-6), None)
        plain.full_dropped = None if plain.full_reached is not None else "unreachable"
        plain.full_missed = result
        return plain
    result.end_value = (level - cfg.level_min) * to_kwh * end_value_per_kwh
    result.total = sum(result.costs) - result.end_value
    return result


def simulate(
    hours: list[OptimizerHour],
    start_level: float,
    cfg: OptimizerConfig,
    actions: list[str],
    end_value_per_kwh: float,
    limits: list[float | None] | None = None,
) -> OptimizerResult:
    """Cost of a given action per hour (e.g. the rule based plan) with the same model.

    limits: planned kWh per grid charging / force discharge hour (None = the full rate).
    """
    result = OptimizerResult(actions=list(actions))
    level = start_level
    for index_, (hour, action) in enumerate(zip(hours, actions)):
        limit = limits[index_] if limits else None
        level, cost, _, grid_kwh = _step_in_plan(hour, level, action, cfg, limit)
        result.grid_kwh.append(round(grid_kwh, 2))
        result.levels.append(round(level, 1))
        result.costs.append(round(cost, 3))
    result.end_value = (level - cfg.level_min) * cfg.battery_size / 100.0 * end_value_per_kwh
    result.total = sum(result.costs) - result.end_value
    return result


def requirement_cost(
    hours: list[OptimizerHour],
    start_level: float,
    cfg: OptimizerConfig,
    actions: list[str],
    limits: list[float | None] | None = None,
) -> float:
    """What the profit requirements add to a plan in the optimisation's own figure (not money).

    optimize() adds min_profit_per_kwh for every kWh out of the battery and min_total_profit for every hour
    with a sale to the grid to the cost of an action, so that it only chooses actions that earn that much.
    The reported totals are real money without it. The same formula for any plan makes them comparable.
    """
    level, total = start_level, 0.0
    for index, (hour, action) in enumerate(zip(hours, actions)):
        details: dict = {}
        level, _, _, _ = step_hour(hour, level, action, cfg, limits[index] if limits else None, details)
        total += details["delivered"] * cfg.min_profit_per_kwh
        if details["sold"] > 0.01:
            total += cfg.min_total_profit
    return round(total, 2)


def sale_use_prices(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None]
) -> dict[int, float]:
    """What a kWh sold in each sale hour would be worth used in the house instead (currency per kWh), by hour index.

    For the plan's sale rows: worth used instead and the gain compared with using the energy. A sold kWh could instead
    cover the house in a later hour where the plan buys from the grid, until the battery is refilled (a grid charge, or
    the sun fills it with the kept energy in it): the discharge period of the rule most_profit. The sales are paired from
    the lowest sell price up, each with the most expensive house kWh left in its window, so two sales never count the same
    hour and the cheapest sale meets the best use. Not the plan simulated again without the sale: the kept energy would
    then go to the next hours in time, often cheap ones before an expensive evening, and the sale would look better than
    it is. kWh are AC side on both sides (to the grid or to the house); the wear is the same either way and
    min_profit_per_kwh is a steering figure, so neither is counted. A sale whose kWh don't all find a house hour in its
    window gets no price (left out): what is left has no use there, and it is not valued at 0 or at the end value.
    A sun hour ends the window when the energy still kept there fills the battery: the kWh sold minus all the house can
    use before it, at the level per kWh the sale hour lost. The kept energy of another sale is not added there and the
    discharge taper doesn't cap the use: both can make the use worth a bit more, never the sale look better.
    """
    to_kwh = cfg.battery_size / 100.0
    if to_kwh <= 0.0:
        return {}
    # (level % at the end, kWh sold, house kWh the battery could still cover, grid charge, solar charge, % per kWh delivered)
    flows = []
    level = start_level
    for hour, action, limit in zip(hours, actions, limits):
        details: dict = {}
        previous = level
        level, _, _, _ = step_hour(hour, level, action, cfg, limit, details)
        usable = 0.0
        if action != "grid_charging":  # the battery never charges and discharges in the same hour
            usable = max(min(hour.consumption - details["house"], cfg.max_discharge * hour.fraction - details["delivered"]), 0.0)
        # a sale hour charges nothing: the level it lost per kWh delivered (not the standby use) is the model's own
        # efficiency at that power
        lost = previous - level - details.get("standby_battery", 0.0) / (cfg.battery_size / 100.0)
        per_kwh = lost / details["delivered"] if details["delivered"] > 0.0 else 0.0
        flows.append((level, details["sold"], usable, details["grid"] > 0.01, details["solar_in"] > 0.0, per_kwh))
    usable = [flow[2] for flow in flows]
    prices = {}
    sales = [index for index, (action, flow) in enumerate(zip(actions, flows)) if action == "force_discharge" and flow[1] > 0.01]
    for index in sorted(sales, key=lambda i: (hours[i].sell, i)):
        sold, per_kwh = flows[index][1], flows[index][5]
        window, use_before = [], 0.0
        for later in range(index + 1, len(hours)):
            later_level, _, _, grid, solar, _ = flows[later]
            # the kWh still kept here: at most what the hours before could not use (the least kept, the longest window)
            if grid or (solar and later_level + max(sold - use_before, 0.0) * per_kwh >= cfg.level_max - 1e-6):
                break  # refilled: a kWh kept until here only makes the charge smaller or pushes the sun out
            window.append(later)
            use_before += usable[later]
        left, worth, taken = sold, 0.0, []
        for later in sorted(window, key=lambda j: (-hours[j].buy, j)):
            take = min(left, usable[later])
            if take > 0.0:
                taken.append((later, take))
                worth += take * hours[later].buy
                left -= take
            if left <= 1e-9:
                break
        if left > 0.01:
            continue
        for later, take in taken:
            usable[later] -= take
        prices[index] = worth / (sold - max(left, 0.0))
    return prices


# The rule an optimised action corresponds to -> the switches that allow it. An action whose
# rule is switched off is forbidden in that hour and the period is optimised again.
_USE = ("cheapest_hour_fill_planner", "most_expensive_planner", "needed_before_max_level_planner")
_SELL = ("most_profit", "sell_excess_kwh_available", "force_powerwall_max_hours_old_discharge")
RULE_SWITCHES = {
    "cheapest_hour_fill_planner": _USE,
    "most_expensive_planner": _USE,
    "needed_before_max_level_planner": _USE,
    "negative_price_planner": ("negative_price_planner", *_USE),
    "grid_charge_to_sell": ("grid_charge_to_sell",),
    "most_profit": _SELL,
    "discharge_before_solar": ("discharge_before_solar", *_SELL),
    # held back for a later, more expensive hour / held back without one (using it now doesn't pay):
    # each switch on its own, so switching one off always changes what the optimisation may do
    "prioritize_discharge_hours_by_energy_cost": ("prioritize_discharge_hours_by_energy_cost",),
    "only_discharge_on_profit": ("only_discharge_on_profit",),
    "optimize_solar_charging": ("optimize_solar_charging",),
    # a sale while old energy leaves the battery first (only planned with max_age_hours, i.e. with this switch on)
    "force_powerwall_max_hours_old_discharge": ("force_powerwall_max_hours_old_discharge",),
}

# the switches of the rules that charge from the grid: with all of them off a battery level target is all that may
GRID_CHARGE_SWITCHES = tuple(dict.fromkeys((*RULE_SWITCHES["negative_price_planner"], *RULE_SWITCHES["grid_charge_to_sell"])))


def _full_charge_charges(result: OptimizerResult, cfg: OptimizerConfig, start_level: float | None = None) -> set[int]:
    """The grid charges that bring the plan to full for the full charge requirement (result.full_reached).

    Only the grid charges of the run of hours whose level rises into the first full hour (grid or sun): an earlier charge
    that is used before that (e.g. a cheap night charge for an expensive morning) is its own rule's, so a switch can forbid
    it. start_level: the level before the first hour (None: the first hour counts as rising)."""
    reached = result.full_reached
    if reached is None:
        return set()
    levels = result.levels

    def rises(j: int) -> bool:
        before = levels[j - 1] if j else start_level
        return before is None or levels[j] > before + 1e-6

    first = reached
    while first > 0 and rises(first - 1):
        first -= 1
    return {j for j in range(first, reached + 1) if result.actions[j] == "grid_charging" and result.grid_kwh[j] > 0.01}


def _level_target_hours(
    hours: list[OptimizerHour], result: OptimizerResult, cfg: OptimizerConfig, start_level: float | None, limits: list[float | None], hold: str
) -> set[int]:
    """The charges and holds of the plan that its battery level target needs.

    The charges: the dearest ones are left out one after another as long as the level is still there in time, so what stays is
    the cheapest set the target needs. Only those: a charge beyond it is its own rule's, so a switch can forbid it (looked at one
    by one, no charge of a plan that charges more than the target would be needed, and with the rules off all were forbidden).
    A hold: with the battery used in that hour the plan would be further under the target."""
    targets = [index for index, hour in enumerate(hours) if hour.target is not None or hour.target_end is not None]
    if not targets or start_level is None:
        return set()
    last = targets[-1]

    def shortfall(actions: list[str]) -> float:
        level, total = start_level, 0.0
        for index in range(last + 1):
            end_level = step_hour(hours[index], level, actions[index], cfg, limits[index])[0]
            total += target_shortfall(hours[index], level, actions[index], cfg, limits[index], end_level)
            level = end_level
        return total

    margin = LEVEL_TARGET_MARGIN / 2
    base = shortfall(result.actions)
    needed = set()
    left = list(result.actions)
    # (an hour the user has chosen charges anyway: it is none of the target's, and the others only have to give what it does not)
    charges = [j for j in range(last + 1) if left[j] == "grid_charging" and result.grid_kwh[j] > 0.01 and hours[j].grid != GRID_FORCED]
    for index in sorted(charges, key=lambda j: (-hours[j].buy, j)):
        trial = list(left)
        trial[index] = hold
        if shortfall(trial) > base + margin:
            needed.add(index)
        else:
            left = trial
    if hold == HOLD:
        for index in range(last + 1):
            if result.actions[index] != HOLD or hours[index].consumption <= 0.0:
                continue
            trial = list(result.actions)
            trial[index] = "discharge_allowed"
            if shortfall(trial) > base + margin:
                needed.add(index)
    return needed


def _charges_beyond_target(
    hours: list[OptimizerHour], result: OptimizerResult, cfg: OptimizerConfig, start_level: float, limits: list[float | None], needed: set[int]
) -> set[int]:
    """The charges of _level_target_hours() that give more than the target needs."""
    aims, level, beyond = _target_aims(hours, cfg), start_level, set()
    for index, hour in enumerate(hours):
        if aims[index] is None:
            break
        # (the kWh of the plan are rounded to 0.01, so are those of the check)
        if index in needed and result.actions[index] == "grid_charging" and _beyond_target(aims[index], hour, level, limits[index] - 0.02, cfg):
            beyond.add(index)
        level = step_hour(hour, level, result.actions[index], cfg, limits[index])[0]
    return beyond


def explain(hours: list[OptimizerHour], result: OptimizerResult, cfg: OptimizerConfig, start_level: float | None = None) -> list[dict | None]:
    """Which rule each optimised action corresponds to, and the hour it is for (index into hours).

    {"rule": key of RULE_SWITCHES, "target": index or None, "forbid": (index, action) to forbid when
    the rule is switched off, "kind": detail}, None for plain self consumption. A charge or a hold that the plan
    needs to keep the level of a storm warning is {"rule": STORM_RULE, ...}: it belongs to no switch. start_level
    (the level before the first hour) is what tells that; without it nothing is labelled for a storm in hour 0.
    """
    count = len(hours)
    full = cfg.level_max - 0.5
    empty = cfg.level_min + 0.5
    actions, levels = result.actions, result.levels

    def charging(index: int) -> bool:
        return actions[index] == "grid_charging" and result.grid_kwh[index] > 0.01

    def selling(index: int) -> bool:
        return actions[index] == "force_discharge" and result.sold_kwh[index] > 0.01

    floored = [j for j, hour in enumerate(hours) if hour.floor is not None]
    limits = [
        grid if action == "grid_charging" else sold if action == "force_discharge" else None
        for action, grid, sold in zip(actions, result.grid_kwh, result.sold_kwh)
    ]
    hold = "discharge_allowed" if HOLD in cfg.unsupported else HOLD
    base_shortfall: dict[int, float] = {}  # per hour: how far the plan itself is under the storm level from there on

    def shortfall(plan_actions: list[str], first: int) -> float:
        """% the plan is under the storm level in the hours from `first` on (the levels before it are the result's)."""
        level = (levels[first - 1] if first else start_level)
        total = 0.0
        for j in range(first, floored[-1] + 1):
            level = step_hour(hours[j], level, plan_actions[j], cfg, limits[j])[0]
            if hours[j].floor is not None:
                total += max(hours[j].floor - level, 0.0)
        return total

    def storm_needs(index: int, instead: str) -> bool:
        """The plan is further under the storm level in a later hour when this hour does `instead` of what it does."""
        if not floored or index > floored[-1] or (index == 0 and start_level is None):
            return False
        changed = list(actions)
        changed[index] = instead
        if index not in base_shortfall:
            base_shortfall[index] = shortfall(actions, index)
        return shortfall(changed, index) > base_shortfall[index] + 1e-6

    full_charges = _full_charge_charges(result, cfg, start_level)
    target_hours = _level_target_hours(hours, result, cfg, start_level, limits, hold) if has_level_target(hours) else ()
    beyond = _charges_beyond_target(hours, result, cfg, start_level, limits, target_hours) if target_hours else ()
    explanations: list[dict | None] = []
    for i, hour in enumerate(hours):
        explanation = None
        if hour.grid == GRID_FORCED and actions[i] in ("grid_charging", HOLD):
            explanation = {"rule": CHOSEN_HOUR_RULE, "target": None}  # the user's choice: it belongs to no switch
        elif charging(i):
            # until the next charge block the charged kWh are sold, used before the sun fills the battery, or used
            block_end = next((j for j in range(i + 1, count) if not charging(j)), count)
            end = next((j for j in range(block_end, count) if charging(j)), count)
            # the charged kWh are gone once the battery is empty or the sun has filled it (as for a
            # sale's source below): later sales or uses are not this charge's
            gone = next((j for j in range(block_end, end) if levels[j] <= empty or (hours[j].solar > 0.0 and levels[j] >= full)), None)
            window = range(block_end, end if gone is None else gone + 1)
            sales = [j for j in window if selling(j)]
            uses = [j for j in window if actions[j] in ("discharge_allowed", "force_discharge") and hours[j].consumption > 0.0]
            solar_full = next((j for j in window if hours[j].solar > 0.0 and levels[j] >= full), None)
            # the plan would be under the level a storm warning wants without this charge
            if storm_needs(i, hold):
                explanation = {"rule": STORM_RULE, "target": next((j for j in floored if j >= i), None)}
            elif i in full_charges:
                # full charge: a grid charge on the way to the plan's first full hour (no switch, never forbidden), also in
                # a negative price hour or when it is sold later (the sale itself is explained, and forbidden, on its own)
                explanation = {"rule": FULL_CHARGE_RULE, "target": result.full_reached}
            elif i in target_hours and i not in beyond:
                # the battery level target: also a charge that is used or sold after the time of the target
                explanation = {"rule": LEVEL_TARGET_RULE, "target": next((j for j in range(i, count) if hours[j].target is not None), None)}
            elif sales:
                target = max(sales, key=lambda j: (hours[j].sell, -j))
                # buying to sell switched off: the sale goes, the charge may still be used for the house
                explanation = {"rule": "grid_charge_to_sell", "target": target, "forbid": (target, "force_discharge")}
            elif hour.buy / cfg.efficiency**2 + cfg.wear <= NEGATIVE_PRICE_MARGIN * cfg.price_scale:
                # as the rule: a kWh pays even if it is never used (price incl. the charging loss, plus wear, below -0.01)
                explanation = {"rule": "negative_price_planner", "target": None}
            elif solar_full is not None:
                before = [j for j in uses if j < solar_full]
                explanation = {"rule": "needed_before_max_level_planner", "target": max(before, key=lambda j: (hours[j].buy, -j)) if before else None}
            else:
                same_day = sorted(h.buy for h in hours if h.timestamp.date() == hour.timestamp.date())
                cheapest = hour.buy <= same_day[min(2, len(same_day) - 1)] + PRICE_TIE_MARGIN * cfg.price_scale
                explanation = {
                    "rule": "cheapest_hour_fill_planner" if cheapest else "most_expensive_planner",
                    "target": max(uses, key=lambda j: (hours[j].buy, -j)) if uses else None,
                }
            if i in beyond and explanation["rule"] not in (STORM_RULE, FULL_CHARGE_RULE):
                # the target needs a part of the charge, what is more belongs to its own rule: with that rule off the hour
                # charges what the target needs (optimize_with_rules())
                explanation = {
                    "rule": LEVEL_TARGET_RULE, "target": next((j for j in range(i, count) if hours[j].target is not None), None),
                    "beyond": explanation["rule"],
                }
        elif selling(i):
            source = None
            for j in range(i - 1, -1, -1):
                if charging(j):
                    source = j
                    break
                if levels[j] <= empty or (levels[j] >= full and hours[j].solar > 0.0):
                    break
            refill = recharge = None
            for j in range(i + 1, min(count, i + 24)):
                if charging(j):
                    recharge = j
                    break
                if levels[j] <= empty and hours[j].solar <= 0.0:
                    break
                if hours[j].solar > 0.0 and levels[j] >= full:
                    refill = j
                    break
            if source is not None:
                explanation = {"rule": "grid_charge_to_sell", "target": source, "kind": "bought"}
            elif recharge is not None:
                explanation = {"rule": "grid_charge_to_sell", "target": recharge, "kind": "recharged"}
            elif refill is not None:
                explanation = {"rule": "discharge_before_solar", "target": refill}
            elif i < len(result.old) and result.old[i] > 0.0:
                explanation = {"rule": "force_powerwall_max_hours_old_discharge", "target": None}
            else:
                explanation = {"rule": "most_profit", "target": None}
        elif actions[i] == "force_solar_only_charging" and hour.consumption > 0.0 and (levels[i - 1] if i else levels[i]) > empty:
            target = next(
                (j for j in range(i + 1, count) if actions[j] in ("discharge_allowed", "force_discharge") and hours[j].buy > hour.buy and hours[j].consumption > 0.0),
                None,
            )
            # no later, more expensive use: the energy is held because using it now doesn't pay
            rule = "prioritize_discharge_hours_by_energy_cost" if target is not None else "only_discharge_on_profit"
            explanation = {"rule": rule, "target": target}
            # held for the storm: the battery is at the level a storm warning wants in this or a later hour
            if storm_needs(i, "discharge_allowed"):
                explanation = {"rule": STORM_RULE, "target": next((j for j in floored if j >= i), None)}
            elif i in target_hours:
                explanation = {"rule": LEVEL_TARGET_RULE, "target": next((j for j in range(i, count) if hours[j].target is not None), None)}
        elif actions[i] == "blocked_solar_charge":
            target = next((j for j in range(i + 1, count) if hours[j].solar > 0.0 and actions[j] != "blocked_solar_charge"), None)
            explanation = {"rule": "optimize_solar_charging", "target": target}
        explanations.append(explanation)
    return explanations


def optimize_with_rules(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value_per_kwh: float, enabled, rounds: int = MAX_ROUNDS,
    *, solved: Solved | None = None,
) -> tuple[OptimizerResult, list[dict | None]]:
    """optimize(), but actions whose rule is switched off (enabled(switch) is False) are forbidden in that hour.

    With cfg.max_age_hours energy older than that is not held back. optimize() already makes sure of it
    for the plan it returns; when it had to change the plan, the plan is made again with the age limits
    of the charges in this plan, so the table knows where the old energy is.

    Forbidding an hour usually moves the action to the next best hour, which is forbidden in the next round,
    so a long stretch of similar hours needs many rounds (up to 25 were seen). The result is only a plan that
    follows the switches when a round found nothing more to forbid: result.converged says so. Without it
    (rounds used up) the caller must not use the plan to control the battery. solved: the tables of an earlier plan of the same hours.
    """
    solved = solved or Solved(hours, cfg, end_value_per_kwh)
    for hour in hours:
        hour.forbidden = set()
        hour.old_above = None
    if has_level_target(hours):
        only = not any(enabled(switch) for switch in GRID_CHARGE_SWITCHES)
        last = max(index for index, hour in enumerate(hours) if hour.target is not None or hour.target_end is not None)
        for index, hour in enumerate(hours):
            hour.target_only = only
            if only and index > last and hour.grid != GRID_FORCED and hour.floor is None and hour.floor_ahead is None and cfg.full_deadline is None:
                # nothing may charge after the last target: said at once instead of one hour per round
                hour.forbidden.add("grid_charging")
    result, explanations = None, []
    converged = False
    seen_limits = {tuple(hour.old_above for hour in hours)}
    for _ in range(rounds):
        result = optimize(hours, start_level, cfg, end_value_per_kwh, solved=solved)
        explanations = explain(hours, result, cfg, start_level)
        changed = False
        for index, (action, explanation) in enumerate(zip(result.actions, explanations)):
            # a charge for a storm warning belongs to no rule switch: it is never forbidden
            if explanation and explanation["rule"] in (FULL_CHARGE_RULE, LEVEL_TARGET_RULE, CHOSEN_HOUR_RULE):
                # the full charge has no switch (only its number), the battery level target only its own: never forbidden. A charge
                # that gives more than the target needs for a rule that is off is cut to what the target needs
                rule = explanation.get("beyond")
                if rule is not None and not hours[index].target_only and not any(enabled(switch) for switch in RULE_SWITCHES[rule]):
                    hours[index].target_only = changed = True
                continue
            if explanation and explanation["rule"] != STORM_RULE and not any(enabled(switch) for switch in RULE_SWITCHES[explanation["rule"]]):
                forbid_index, forbid_action = explanation.get("forbid", (index, action))
                if forbid_action not in hours[forbid_index].forbidden:
                    hours[forbid_index].forbidden.add(forbid_action)
                    changed = True
        # the limits follow the charges of the latest plan: also drop limits this plan has no old energy for
        # (a full charge that missed full because of held old energy: the limits of that plan, so the next round reaches it)
        aged = result.full_missed if result.full_missed is not None and result.full_missed.held_old else result
        if cfg.max_age_hours is not None and (aged.held_old or any(hour.old_above is not None for hour in hours)):
            limits = old_energy_limits(hours, cfg, aged.charged, start_level, aged.levels)
            if limits != [hour.old_above for hour in hours]:
                # The limits can flip between two plans for ever (the charges of one plan give the limits of the other).
                # A limit set seen before is a cycle: stop there. Every plan keeps the max. age exactly (optimize()
                # enforces it in its forward pass), the limits only tell the table where the old energy is.
                if tuple(limits) not in seen_limits:
                    seen_limits.add(tuple(limits))
                    for hour, limit in zip(hours, limits):
                        hour.old_above = limit
                    changed = True
        if not changed:
            converged = True
            break
    result.converged, result.solved = converged, solved
    return result, explanations


# % the level before chosen hours may be above what it would be without the grid: rounding (the tables' steps), never a reason to sell
CEILING_SLACK = 1.0


def chosen_runs(hours: list[OptimizerHour]) -> list[tuple[int, int]]:
    """[(first, last index)] of the consecutive hours the user has chosen to charge in that an hour before may take the room of."""
    runs: list[tuple[int, int]] = []
    for index, hour in enumerate(hours):
        if hour.grid != GRID_FORCED:
            continue
        if runs and runs[-1][1] == index - 1:
            runs[-1] = (runs[-1][0], index)
        else:
            runs.append((index, index))
    return [(first, last) for first, last in runs if any(hour.grid == "" for hour in hours[:first])]


def optimize_chosen(solve, hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, *args):
    """solve(hours, start_level, cfg, *args) -> (result, explanations), with room left for the hours the user has chosen to charge in.

    Everything is bought and sold at its real price, also in a chosen hour, so emptying the battery before a dear one is planned only
    when it really pays. What the user has decided is that the energy is bought in that hour, so grid charging before it may not fill
    the room it needs: the hour before ends no higher than the level the chosen hours can fill the battery from at the full charge
    rate, or than the level it has when the grid only charges what a storm level, a battery level target or a full charge that is due
    needs before them (the sun and what is in the battery stay where they are). That level is found with a plan of its own, and the
    limit is a steering cost above the dearest chosen hour, so it can always be kept without selling for it.
    Without chosen hours this is solve() itself."""
    for hour in hours:
        hour.ceiling, hour.ceiling_cost = None, 0.0
    runs = chosen_runs(hours) if cfg.battery_size > 0.0 and "grid_charging" not in cfg.unsupported else []
    if not runs:
        return solve(hours, start_level, cfg, *args)
    natural = []
    for index, hour in enumerate(hours):
        hour = replace(hour, forbidden=set(), old_above=None)
        ahead = next((first for first, _ in runs if first > index), None)
        due = (
            cfg.full_deadline is not None and ahead is not None and hour.timestamp <= cfg.full_deadline < hours[ahead].timestamp
            and start_level < cfg.full_level - 1e-6
        )
        if hour.grid == "" and ahead is not None and not due:
            hour.grid, hour.grid_for = GRID_RELEASED, (FOR_STORM, FOR_TARGET)
        natural.append(hour)
    levels = solve(natural, start_level, cfg, *args)[0].levels
    for first, last in runs:
        start = cfg.level_max
        for hour in reversed(hours[first : last + 1]):
            start = _lowest_start(hour, start, cfg)
        before = hours[first - 1]
        before.ceiling = min(max(start, levels[first - 1]) + CEILING_SLACK, cfg.level_max)
        # twice what a kWh bought earlier could save in the chosen hours: the charge of an hour comes in quarters, and one that ends a
        # little over the level is not worth it either
        prices = [hour.buy for hour in hours[first : last + 1]]
        paid = min((hour.buy for hour in hours[:first]), default=0.0)
        before.ceiling_cost = (max(*prices, 0.0) - min(paid, 0.0)) / cfg.efficiency * 2.0 + 0.05 * cfg.price_scale
    return solve(hours, start_level, cfg, *args)


def breakdown(
    hours: list[OptimizerHour],
    start_level: float,
    cfg: OptimizerConfig,
    actions: list[str],
    end_value_per_kwh: float,
    limits: list[float | None] | None = None,
    start_energy_as_cost: bool = False,
) -> dict:
    """The electricity bill of the period without and with the battery, item by item.

    Costs are positive, income negative; the items of each column add up to its bill. Without a
    battery the house buys all its consumption, all solar surplus is sold and the energy in the
    battery now stays (its value is deducted); with the battery the plan's flows are used and the
    energy left at the end is deducted. The profit is the difference of the bills. An hour without a price
    counts at the average price of the others, and kwh_without_price says how much of the bill is estimated.

    start_energy_as_cost (what-if): the energy in the battery at the start is not free. The without
    column gets no credit for it and the with column carries it as a cost ("start_value", valued like
    the energy left), so the bill with the battery is comparable between batteries and settings
    that start with different amounts of energy. The profit is the same either way.
    """
    keys = ("house_kwh", "house_cost", "battery_kwh", "battery_cost", "solar_kwh", "solar_income", "sold_kwh", "sold_income", "wear")
    without, with_battery = dict.fromkeys(keys, 0.0), dict.fromkeys(keys, 0.0)
    delivered_house = charged_solar = 0.0
    unpriced = 0.0  # kWh bought with the battery in hours without a price: they are counted at the average of the others
    level = start_level
    for index, (hour, action) in enumerate(zip(hours, actions)):
        details: dict = {}
        level, _, _, _ = _step_in_plan(hour, level, action, cfg, limits[index] if limits else None, details)
        without["house_kwh"] += hour.consumption
        without["house_cost"] += hour.consumption * hour.buy
        without["solar_kwh"] += hour.solar
        without["solar_income"] -= hour.solar * hour.sell
        with_battery["house_kwh"] += hour.consumption - details["house"]
        with_battery["house_cost"] += (hour.consumption - details["house"]) * hour.buy
        with_battery["battery_kwh"] += details["grid"]
        with_battery["battery_cost"] += details["grid"] * hour.buy
        with_battery["solar_kwh"] += hour.solar - details["solar_in"] - details.get("standby_sun", 0.0)
        with_battery["solar_income"] -= (hour.solar - details["solar_in"] - details.get("standby_sun", 0.0)) * hour.sell
        if cfg.standby_drain > 0.0:
            # the battery system's standby use bought from the grid (OptimizerConfig.standby_drain)
            with_battery["standby_kwh"] = with_battery.get("standby_kwh", 0.0) + details["standby_grid"]
            with_battery["standby_cost"] = with_battery.get("standby_cost", 0.0) + details["standby_grid"] * hour.buy
        with_battery["sold_kwh"] += details["sold"]
        with_battery["sold_income"] -= details["sold"] * hour.sell
        with_battery["wear"] += details["delivered"] * cfg.wear
        delivered_house += details["house"]
        charged_solar += details["solar_in"]
        if not hour.priced:
            unpriced += hour.consumption - details["house"] + details["grid"] + details.get("standby_grid", 0.0)
    to_kwh = cfg.battery_size / 100.0
    start_value = (start_level - cfg.level_min) * to_kwh * end_value_per_kwh
    without["energy_value"] = 0.0 if start_energy_as_cost else -start_value
    with_battery["energy_value"] = -(level - cfg.level_min) * to_kwh * end_value_per_kwh
    if start_energy_as_cost:
        without["start_value"] = 0.0
        with_battery["start_value"] = start_value
    for column in (without, with_battery):
        column["paid"] = column["house_cost"] + column["battery_cost"] + column.get("standby_cost", 0.0)
        column["earned"] = column["solar_income"] + column["sold_income"]
        column["bill"] = (
            column["paid"] + column["earned"] + column["wear"] + column["energy_value"] + column.get("start_value", 0.0)
        )
    profit = without["bill"] - with_battery["bill"]
    cycled = delivered_house + with_battery["sold_kwh"]

    def rounded(column: dict) -> dict:
        return {key: round(value, 2) for key, value in column.items()}

    return {
        "without": rounded(without),
        "with": rounded(with_battery),
        "profit": round(profit, 2),
        "profit_per_kwh": round(profit / cycled, 2) if cycled > 0.0 else 0.0,
        "delivered_house_kwh": round(delivered_house, 2),
        "charged_grid_kwh": round(with_battery["battery_kwh"], 2),
        "charged_solar_kwh": round(charged_solar, 2),
        "end_level": round(level, 2),
        "start": hours[0].timestamp if hours else None,
        "end": hours[-1].timestamp if hours else None,
        **({"kwh_without_price": round(unpriced, 2)} if unpriced >= 0.005 else {}),  # the bills are then an estimate
    }


def grid_costs(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, actions: list[str], limits: list[float | None] | None = None,
    no_sell_price: Container = (),
) -> dict:
    """{hour timestamp: what the plan pays the grid in the hour less what it sells for}: the paid and earned of breakdown() hour by
    hour, without wear and without the value of the energy left. The hour going on counts as a whole hour at the pace of the part that
    is left; None when less than a quarter of it is left, for an hour without a price, and for one that sells in no_sell_price (the
    timestamps without a sell price: a sale there is not worth 0)."""
    level, costs = start_level, {}
    for index, (hour, action) in enumerate(zip(hours, actions)):
        details: dict = {}
        level, _, _, _ = _step_in_plan(hour, level, action, cfg, limits[index] if limits else None, details)
        bought = hour.consumption - details["house"] + details["grid"] + (details.get("standby_grid", 0.0) if cfg.standby_drain > 0.0 else 0.0)
        sold = hour.solar - details["solar_in"] - details.get("standby_sun", 0.0) + details["sold"]
        known = hour.priced and hour.fraction >= 0.25 and not (hour.timestamp in no_sell_price and sold / hour.fraction > SALE_NOISE_KWH)
        costs[hour.timestamp] = (bought * hour.buy - sold * hour.sell) / hour.fraction if known else None
    return costs


def without_solar_and_battery(hours: list[OptimizerHour], gross_kwh: dict) -> dict | None:
    """The bill of the period with neither solar panels nor battery: all of the house's forecast use is bought at the buy price
    of its hour. gross_kwh: hour timestamp -> the use of the hour before the sun (what the storm warning reads; the part of the
    current hour that is left), the same figures as OptimizerHour.consumption has in an hour without a solar surplus.

    It stays beside breakdown() (never a key of its "without" column: the what-if sums those). An hour with no figure (or one
    that is no number) is never 0: it is estimated at the average use of the hours that have one, and "estimated" counts those
    hours (the overview shows the figures with a ≈). With fewer than half of the hours known it is None: a guess would be most of it.
    Against the column "without battery" it shows what the sun alone saves: the use in the hours with a surplus is then bought
    instead of free, and the surplus is not sold. The plan counts only the solar surplus (see solar_surplus_in_hour()), so an hour
    where the sun covers a part of the house counts as an hour without sun: the saving of the sun is a minimum.
    """

    def known(use) -> bool:
        return not isinstance(use, bool) and isinstance(use, (int, float)) and math.isfinite(use) and use >= 0.0

    uses = [gross_kwh.get(hour.timestamp) for hour in hours]
    figures = [use for use in uses if known(use)]
    if not figures or len(figures) * 2 < len(uses):
        return None
    average = sum(figures) / len(figures)
    kwh = cost = 0.0
    for hour, use in zip(hours, uses):
        use = use if known(use) else average
        kwh += use
        cost += use * hour.buy
    return {
        "house_kwh": round(kwh, 2), "house_cost": round(cost, 2), "paid": round(cost, 2), "bill": round(cost, 2),
        "estimated": len(uses) - len(figures),
    }


def carry_floor(next_hours: list[OptimizerHour], cfg: OptimizerConfig) -> float | None:
    """The level a day has to end with so that the next day can still reach its storm levels (None: no level is needed).

    Walks back from each hour of the next day that has a level to keep, giving every hour up to it its full charge
    rate: what is left is what the day before has to bring. The next day optimises on its own from the level the day
    before ends with, so without this a storm just after midnight could not be charged for in time.
    """
    if cfg.battery_size <= 0.0:
        return None
    to_percent = 100.0 / cfg.battery_size
    carry = None
    for index, hour in enumerate(next_hours):
        if hour.floor is None:
            continue
        required = hour.floor
        for earlier in next_hours[: index + 1][::-1]:
            if not _grid_open(earlier, FOR_STORM):
                continue  # nothing is charged in it: the hour before has to bring all of it
            # the lowest level the hour can start at and still end at `required` (the battery tapers on the way up)
            if cfg.charge_taper:
                required = max(cfg.level_min, level_before_charge(cfg.charge_taper, required, earlier.fraction, cfg.max_charge, cfg.battery_size / 100.0, cfg.efficiency))
            else:
                required = max(cfg.level_min, required - cfg.max_charge * earlier.fraction * cfg.efficiency * to_percent)
        carry = required if carry is None else max(carry, required)
    return carry if carry is not None and carry > cfg.level_min + 1e-6 else None


def optimize_per_day(
    hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value_per_kwh: float, enabled, solved: Solved | None = None,
) -> tuple[OptimizerResult, list[dict | None]]:
    """optimize_with_rules() for each day on its own (max 24 hours, ends at midnight - use_midnight_battery_level).

    A day starts at the battery level the day before ends with; the energy left at midnight is
    valued like at the end of the period.
    """
    solved = solved or Solved(hours, cfg, end_value_per_kwh, per_day=True)
    merged = OptimizerResult(solved=solved)
    explanations: list[dict | None] = []
    level = start_level
    days: dict = {}
    for hour in hours:
        days.setdefault(hour.timestamp.date(), []).append(hour)
    # full charge: only the day with the deadline has the requirement; a day before it that reaches full ends it
    full_pending = cfg.full_deadline is not None and cfg.full_level is not None and start_level < cfg.full_level - 1e-6
    day_list = list(days.values())
    # battery level target: a day has to end high enough for the targets of the days after it
    ends = dict(zip((id(hour) for hour in hours), target_needs(hours, cfg))) if has_level_target(hours) else {}
    for position, day_hours in enumerate(day_list):
        offset = len(merged.actions)
        # a storm level in the first hours of the next day: this day has to end high enough for it to be reachable
        carry = carry_floor(day_list[position + 1], cfg) if position + 1 < len(day_list) else None
        last_floor = day_hours[-1].floor
        if carry is not None:
            day_hours[-1].floor = max(last_floor or 0.0, carry)
        day_hours[-1].target_end = ends.get(id(day_hours[-1])) if position + 1 < len(day_list) else None
        # what the earlier days charged is part of the age of the energy
        day_cfg = cfg
        if cfg.max_age_hours is not None:
            unaged = cfg.unaged if merged.unaged_end is None else merged.unaged_end
            day_cfg = replace(cfg, charged_before=(*cfg.charged_before, *merged.charged), unaged=unaged)
        # the last day that starts before the deadline (its hour itself may be missing from the hours)
        deadline_day = full_pending and day_hours[0].timestamp <= cfg.full_deadline and (
            position + 1 == len(day_list) or day_list[position + 1][0].timestamp > cfg.full_deadline
        )
        if cfg.full_deadline is not None and not deadline_day:
            day_cfg = replace(day_cfg, full_deadline=None, full_level=None)
        result, day_explanations = optimize_with_rules(day_hours, level, day_cfg, end_value_per_kwh, enabled, solved=solved)
        # (copies: what the day has to end with for the next one is taken off its last hour again below)
        merged.reruns.extend(replace(rerun, hours=[replace(hour) for hour in rerun.hours]) for rerun in result.reruns)
        day_hours[-1].floor = last_floor
        day_hours[-1].target_end = None
        if full_pending:
            reached = result.full_reached
            if reached is None and not deadline_day:
                reached = next((j for j, value in enumerate(result.levels) if value >= cfg.full_level - 1e-6), None)
            if reached is not None:
                merged.full_reached, full_pending = offset + reached, False
            elif deadline_day:
                merged.full_dropped, full_pending = result.full_dropped, False
        for name in ("actions", "levels", "costs", "grid_kwh", "sold_kwh", "charged", "old", "limits"):
            getattr(merged, name).extend(getattr(result, name))
        merged.held_old += result.held_old
        merged.unaged_end = result.unaged_end
        merged.converged = merged.converged and result.converged
        for explanation in day_explanations:
            if explanation is not None:
                explanation = dict(explanation)
                if explanation.get("target") is not None:
                    explanation["target"] += offset
                if "forbid" in explanation:
                    explanation["forbid"] = (explanation["forbid"][0] + offset, explanation["forbid"][1])
            explanations.append(explanation)
        level = result.levels[-1] if result.levels else level
    merged.end_value = (level - cfg.level_min) * cfg.battery_size / 100.0 * end_value_per_kwh
    merged.total = sum(merged.costs) - merged.end_value
    return merged, explanations
