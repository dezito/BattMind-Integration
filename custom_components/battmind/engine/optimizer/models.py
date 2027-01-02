"""What the optimiser works on: the hours, the configuration, the result and the tables of a plan."""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field, replace

from ...utils.efficiency import EfficiencyCurve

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


@dataclass
class _Tables:
    """The tables of optimize() from hour `first` on: the cost from the start of that hour and the action per hour and grid level."""

    value: list[float]
    choice: list[list[tuple[str, float | None]]]
    full_value: list[float] | None  # of the plans that have not been full yet (only with a full charge that is due)
    full_choice: list[list[tuple[str, float | None]]]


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


@dataclass
class _TargetTables:
    """The tables of _optimize_targets(): the cost from the start of each hour up to the last target, and _tables() after it."""

    value: list[list[float]]
    missing: dict[int, list[float]]  # of the plans that have not been full yet
    after: _Tables

    @property
    def full_value(self) -> dict | None:
        return self.missing or None
