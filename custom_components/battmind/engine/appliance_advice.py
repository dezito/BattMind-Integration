"""Start now or wait: what a run of an appliance the user starts by hand (a washing machine, a dishwasher) really costs the house.

The cost of a run is the plan followed with the extra use, less the same plan followed without it: the optimiser's own model of an hour
(optimizer.py step_hour()), its own prices and the value it gives the energy left at the end. So the sun the run takes costs what it
would have been sold for or what it would have been worth in the battery, a kWh from the battery costs what it has to be replaced with
or is not used for later (with losses and wear), and the rest is bought. Nothing is ever free because it comes from the battery.

The plan does not know the appliance, so until the run is over the battery does what the plan says (only from there on it can answer
the level the run has left it at): with the optimal plan in control the optimiser's tables give the rest from any level (Rerun), with
the rules in control their actions stay as they are. No table is made again, so a whole day of start times takes a fraction of a second.

It only advises and never changes the plan. AppliancePlan is a snapshot nobody writes to: the action and the AI tool ask it in another
thread. What is missing (a price, a forecast of the sun, a sell price for the sun the run takes) gives no advice and a reason, or
leaves the start time out and says that not every start could be compared; it never makes a start look good. Nor is there an advice while
the battery does something else than the plan (_appliance_blocked()), or for a run that takes what the battery is kept for (a storm
warning, a battery level target, a full charge).

Times: the plan has naive local hours. Everything here is compared in UTC, so a run over a clock change lasts as long as it does. The
second pass of the repeated hour in autumn is in no plan: no run is placed in it. The hour the clock skips in spring can be in the plan
(a price made from the history has one): it stays there, as the plan is numbered by its hours, but it takes no time and no run is in it.
"""
from __future__ import annotations

import datetime
import logging
import math
from bisect import bisect_right
from collections.abc import Container
from dataclasses import dataclass, field, replace

from ..const import (
    APPLIANCE_ADVICE_KEY, APPLIANCE_HOURS_KEY, APPLIANCE_KWH_KEY, APPLIANCE_WITHIN_KEY, ENTITY_UNAVAILABLE_STATES, price_decimals, scaled,
)
from ..utils.flexible import real_time
from ..utils.helpers import reset_time_to_hour
from .battery_hold import hold_effect
from .level_target import _exists
from .optimizer import (
    LEVEL_TARGET_MARGIN, RULE_SWITCHES, OptimizerConfig, OptimizerHour, Rerun, _Tables, _TargetTables, _unaged_left,
    level_at_target, optimize,
)
from .plan_value import Path, PlanRun, _switched_off

_LOGGER = logging.getLogger(__name__)

UTC = datetime.timezone.utc
HOUR = datetime.timedelta(hours=1)
# kroner (scaled to the currency of the prices, const scaled()): a smaller saving is not worth waiting for
MIN_SAVING = 0.25
# kroner (scaled): start times this close to the cheapest are equally good, and the first of them is advised
SAME_COST = 0.05
# kWh: less is rounding
NOISE_KWH = 0.05
# part of the run's energy one source has to cover for the sentence to name it alone
MOST = 0.9
# the start times that are looked at: every one of the two days the setting can have (15-minute prices), and a longer question (the action,
# the AI tool) has all of the first half of them and the later ones spread evenly to the end of its time (start_times())
MAX_STARTS = 400
# the end of a price's source that is no forecast. Corrected: the real spot price, with the tariffs of the last complete read
KNOWN_SOURCES = (":real", ":corrected")
START, WAIT, NO_ADVICE = "start_now", "wait", "no_advice"
# every attribute of the sensor (the coordinator merges attributes, so a value without them sets them to None)
ADVICE_ATTRIBUTES = (
    "best_start", "best_finish", "finish_if_started_now", "cost_now", "cost_then", "saving", "currency", "solar_kwh", "battery_kwh",
    "grid_kwh", "battery_charges_from_grid", "uses_forecast_prices", "all_starts_compared", "compared_until", "run_hours", "energy_kwh",
    "within_hours", "reason",
    "text", "valid_until",
)


@dataclass(frozen=True)
class PriceSlot:
    """A price period in real time."""

    start: datetime.datetime  # UTC
    end: datetime.datetime
    price: float
    forecast: bool = False


@dataclass
class Spot:
    """What a run costs when it starts at a time."""

    start: datetime.datetime  # UTC
    end: datetime.datetime
    cost: float = 0.0
    solar: float = 0.0  # kWh of the run from the sun that was left over
    battery: float = 0.0  # kWh from the battery
    grid: float = 0.0  # kWh bought
    forecast: bool = False  # a forecast price is part of the cost
    charging: bool = False  # the plan charges the battery from the grid in an hour of the run: both are on the main fuse
    reason: str | None = None  # why the cost is not known


@dataclass
class _Piece:
    """A part of a plan hour with one buy price and one sell price, in or out of the run."""

    hour: OptimizerHour
    action: str
    limit: float | None
    cfg: OptimizerConfig
    load: float = 0.0  # kWh of the run in it
    forecast: bool = False
    keep: float = 0.0  # % the battery is kept at, at the end of the part (_kept())


@dataclass
class AppliancePlan:
    """What the plan was made of, for the questions about a run. Never written to after it is made."""

    hours: list[OptimizerHour]
    start_level: float
    reruns: list[Rerun]  # one, or one per day (use_midnight_battery_level)
    actions: list[str]
    limits: list[float | None]
    controls: bool  # the optimal plan is in control: after the run it answers with its tables
    tz: datetime.tzinfo | None
    buy: list[PriceSlot]
    sell: list[PriceSlot]
    enabled: frozenset = frozenset()  # the rule switches that are on
    charged: list = field(default_factory=list)  # ((hour, % level added), ...) of the plan
    full_reached: int | None = None
    full_dropped: str | None = None
    no_sell_price: Container = frozenset()  # the hours without a sell price of their own (naive local)
    unknown_sun: Container = frozenset()  # the hours of daylight nobody has a forecast of the surplus for (naive local)
    sun_reason: str = "no_solar_forecast"
    # the export is stopped while the sell price is under this (engine/export_stop.py), None: never
    export_stop: float | None = None
    decimals: int = 2
    min_saving: float = MIN_SAVING
    same_cost: float = SAME_COST

    def __post_init__(self) -> None:
        self.starts = [self.utc(hour.timestamp) for hour in self.hours]
        # the hour the clock skips in spring: it starts when the next one does and takes no time
        self.skipped = [not _exists(hour.timestamp, self.tz) for hour in self.hours]
        self.offsets, offset = [], 0
        for rerun in self.reruns:
            self.offsets.append(offset)
            offset += len(rerun.hours)
        # the plan itself: the level each hour starts at
        self.levels, level = [self.start_level], self.start_level
        for index, hour in enumerate(self.hours):
            path = Path()
            level = path.append([hour], level, self.cfg_of(index), [self.actions[index]], [self.limits[index]])
            self.levels.append(level)

    def cfg_of(self, index: int) -> OptimizerConfig:
        return self.reruns[bisect_right(self.offsets, index) - 1].cfg

    def utc(self, local: datetime.datetime) -> datetime.datetime:
        return real_time(local, self.tz) if self.tz is not None else local.replace(tzinfo=UTC)

    def local(self, moment: datetime.datetime) -> datetime.datetime:
        return moment.astimezone(self.tz) if self.tz is not None else moment

    def index_at(self, moment: datetime.datetime) -> int | None:
        """The plan hour a moment is in, None in an hour the plan does not have."""
        index = bisect_right(self.starts, moment) - 1  # (of a skipped hour and the next one, which start together: the next one)
        return index if index >= 0 and moment < self.starts[index] + HOUR and not self.skipped[index] else None


def _slot_at(slots: list[PriceSlot], moment: datetime.datetime) -> PriceSlot | None:
    index = bisect_right(slots, moment, key=lambda slot: slot.start) - 1
    return slots[index] if index >= 0 and moment < slots[index].end else None


def _slots_in(slots: list[PriceSlot], start: datetime.datetime, end: datetime.datetime) -> list[PriceSlot]:
    """The price periods that have a part of the time between start and end."""
    found = []
    for slot in slots[max(bisect_right(slots, start, key=lambda slot: slot.start) - 1, 0):]:
        if slot.start >= end:
            break
        if slot.end > start:
            found.append(slot)
    return found


def _edges(slots: list[PriceSlot], start: datetime.datetime, end: datetime.datetime) -> set[datetime.datetime]:
    """The times between start and end where a price period begins or ends."""
    return {moment for slot in _slots_in(slots, start, end) for moment in (slot.start, slot.end) if start < moment < end}


def _kept(hour: OptimizerHour) -> float:
    """The % the battery is kept at, at the end of the hour: for a storm warning or a battery level target (0: nothing)."""
    target = hour.target if hour.target is not None and hour.target_share >= 1.0 - 1e-9 else None
    return max(hour.floor or 0.0, hour.target_end or 0.0, target or 0.0)


def _under(keep: float, level: float, without: float) -> bool:
    """The battery is under the level it is kept at, and it is the run that brings it there."""
    return level < min(keep, without) - LEVEL_TARGET_MARGIN


def _tables_from(rerun: Rerun, first: int):
    """The tables of a plan from one of its later hours on."""
    tables = rerun.tables
    if isinstance(tables, _TargetTables):
        tail = len(tables.value) - 1
        if first < tail:
            return _TargetTables(tables.value[first:], {key - first: value for key, value in tables.missing.items() if key >= first}, tables.after)
        tables, first = tables.after, first - tail
    full_choice = tables.full_choice[first:]
    # (the value is only asked whether full can be reached at all: the plan itself has found that out)
    return _Tables([], tables.choice[first:], [0.0] * len(full_choice[0]) if full_choice else None, full_choice)


class _Calculator:
    """The costs of the runs of one question: an energy and a length, at any start from `now` on."""

    def __init__(self, plan: AppliancePlan, energy: float, length: datetime.timedelta, now: datetime.datetime) -> None:
        self.plan, self.energy, self.length, self.now = plan, energy, length, now
        self.fixed = not plan.controls  # the plan's own actions also after the run
        self._after: dict = {}

    # ---- the hours of the run ---- #

    def _pieces(self, start: datetime.datetime, end: datetime.datetime) -> tuple[int, int, list[_Piece]] | str:
        """(the first hour of the run, the hour after it, the parts of these hours), or why the run can't be priced."""
        plan = self.plan
        first = plan.index_at(start)
        if first is None:
            return "clock_change" if plan.starts and plan.starts[0] <= start < plan.starts[-1] else "no_prices"
        pieces: list[_Piece] = []
        index, covered = first, start
        while covered < end:
            if index < len(plan.hours) and plan.skipped[index]:
                # no time of the run is in it: what the plan does in it is the same with and without the run
                pieces.append(_Piece(
                    replace(plan.hours[index], target=None, target_end=None), plan.actions[index], plan.limits[index], plan.cfg_of(index),
                    keep=_kept(plan.hours[index]),
                ))
                index += 1
                continue
            if index >= len(plan.hours) or plan.starts[index] > covered:
                # a gap: an hour without a price, or the second pass of the repeated hour
                gap = index < len(plan.hours) and plan.hours[index].timestamp - plan.hours[index - 1].timestamp == HOUR
                return "clock_change" if gap else "no_prices"
            hour, hour_end = plan.hours[index], plan.starts[index] + HOUR
            if hour.timestamp in plan.unknown_sun:
                return plan.sun_reason
            # only the part of the hour that is left: the plan has the part that was left when it was made
            begin = max(plan.starts[index], self.now)
            left = (hour_end - begin) / HOUR
            part = left / hour.fraction if begin > plan.starts[index] else 1.0
            # the time of a battery level target inside the hour (target_share is of what was left of the hour)
            due = hour_end - HOUR * (hour.fraction * (1.0 - hour.target_share)) if hour.target is not None else hour_end
            keep = _kept(hour)
            if index == plan.full_reached:
                keep = max(keep, plan.cfg_of(index).full_level or 0.0)
            cuts = sorted({begin, hour_end, *(moment for moment in (start, end, due) if begin < moment < hour_end),
                           *_edges(plan.buy, begin, hour_end), *_edges(plan.sell, begin, hour_end)})
            for low, high in zip(cuts, cuts[1:]):
                inside = start <= low and high <= end
                buy, sell = _slot_at(plan.buy, low), _slot_at(plan.sell, low)
                if inside and (buy is None or not hour.priced):
                    return "no_prices"
                share = (high - low) / HOUR / left * part
                limit = plan.limits[index]
                pieces.append(_Piece(
                    replace(
                        hour, buy=buy.price if buy else hour.buy, sell=sell.price if sell else hour.sell, fraction=hour.fraction * share,
                        consumption=hour.consumption * share, solar=hour.solar * share, target=None, target_end=None,
                    ),
                    plan.actions[index], None if limit is None else limit * share, plan.cfg_of(index),
                    self.energy * ((high - low) / self.length) if inside else 0.0,
                    bool((buy and buy.forecast) or (sell and sell.forecast)),
                    max(keep if high == hour_end else 0.0, hour.target or 0.0 if high == due else 0.0),
                ))
            covered = hour_end
            index += 1
        return first, index, pieces

    def _walk(self, first: int, pieces: list[_Piece], loaded: bool) -> tuple[float, Path]:
        """(the level after the hours of the run, their path)."""
        path, level = Path(), self.plan.levels[first]
        for piece in pieces:
            hour = piece.hour
            if loaded and piece.load > 0.0:
                sun = min(piece.load, hour.solar)
                hour = replace(hour, solar=hour.solar - sun, consumption=hour.consumption + piece.load - sun)
            level = path.append([hour], level, piece.cfg, [piece.action], [piece.limit])
        return level, path

    # ---- after the run ---- #

    def _aged(self, cfg: OptimizerConfig, number: int, first: int, pieces: list[_Piece], path: Path) -> OptimizerConfig:
        """The config of the hours after the run, with what is in the battery by then (only for the max. age of the energy)."""
        plan, offset = self.plan, self.plan.offsets[number]
        if cfg.max_age_hours is None:
            return cfg
        begun = plan.hours[offset].timestamp if offset < len(plan.hours) else None
        charges = [(hour, added) for hour, added in plan.charged if begun is not None and begun <= hour < plan.hours[first].timestamp]
        unaged = cfg.unaged
        for level in plan.levels[offset:first + 1]:
            unaged = _unaged_left(unaged, level, cfg)
        previous = plan.levels[first]
        for piece, level in zip(pieces, path.levels):
            if piece.hour.timestamp >= plan.hours[offset].timestamp:
                if level > previous + 1e-6:
                    charges.append((piece.hour.timestamp, level - previous))
                unaged = _unaged_left(unaged, level, cfg)
            previous = level
        return replace(cfg, charged_before=(*cfg.charged_before, *charges), unaged=unaged)

    def _rest(self, after: int, level: float, first: int, pieces: list[_Piece], walked: Path) -> tuple[Path, frozenset, bool]:
        """The plan from hour `after` on, what it does for a rule that is switched off, and whether it has the full charge it is made for."""
        plan = self.plan
        aged = plan.reruns[0].cfg.max_age_hours is not None
        key = (after, round(level, 6), (first, len(pieces), round(walked.levels[-1], 6)) if aged else None)
        if key in self._after:
            return self._after[key]
        path, broken, full = Path(), [], False
        if self.fixed:
            for number, rerun in enumerate(plan.reruns):
                offset, end = plan.offsets[number], plan.offsets[number] + len(rerun.hours)
                low = max(after, offset)
                if low < end:
                    level = path.append(rerun.hours[low - offset:], level, rerun.cfg, plan.actions[low:end], plan.limits[low:end])
        else:
            for number, rerun in enumerate(plan.reruns):
                offset = plan.offsets[number]
                low = max(after - offset, 0)
                if low >= len(rerun.hours):
                    continue
                cfg = rerun.cfg
                if low:
                    cfg = self._aged(cfg, number, first, pieces, walked)
                    rerun = Rerun(rerun.hours[low:], cfg, rerun.end_value, _tables_from(rerun, low))
                if plan.full_dropped or (plan.full_reached is not None and plan.full_reached < after):
                    cfg = replace(cfg, full_deadline=None, full_level=None)
                result = optimize(rerun.hours, level, cfg, rerun.end_value, rerun)
                full = full or (cfg.full_deadline is not None and result.full_reached is not None)
                broken += [(offset + low + index, what) for index, what in _switched_off(replace(rerun, cfg=cfg), result, level, plan.enabled.__contains__)]
                level = path.append(rerun.hours, level, cfg, result.actions, result.limits)
        path.end(level, plan.reruns[-1].cfg, plan.reruns[-1].end_value)
        self._after[key] = path, frozenset(broken), full
        return self._after[key]

    def _not_sold(self, hour: OptimizerHour, sold: float) -> float:
        """What is not saved after all when the run takes sun that would have been sold at a negative price: with the export stop on
        nothing is exported then, so the sun is free but the run earns nothing. sold: the change of the kWh sold."""
        stop = self.plan.export_stop
        return max(sold * hour.sell, 0.0) if stop is not None and hour.sell < min(stop, 0.0) else 0.0

    # ---- a run ---- #

    def spot(self, start: datetime.datetime, broken: list | None = None) -> Spot:
        """What the run costs from `start` on. broken gets what the plan after it would do for a rule that is switched off."""
        plan = self.plan
        end = start + self.length
        found = Spot(start, end)
        parts = self._pieces(start, end)
        if isinstance(parts, str):
            found.reason = parts
            return found
        first, after, pieces = parts
        (level, loaded), (base_level, base) = self._walk(first, pieces, True), self._walk(first, pieces, False)
        for index, piece in enumerate(pieces):
            if _under(piece.keep, loaded.levels[index], base.levels[index]):
                found.reason = "battery_reserved"
                return found
            if piece.load > 0.0:
                found.charging = found.charging or (
                    piece.action == "grid_charging" and plan.cfg_of(first).battery_size > 0.0 and base.flows[index]["grid"] > 1e-6)
                sun = min(piece.load, piece.hour.solar)
                battery = min(max(loaded.flows[index]["house"] - base.flows[index]["house"], 0.0), piece.load - sun)
                found.solar += sun
                found.battery += battery
                found.grid += piece.load - sun - battery
            changed = abs(loaded.bought(index) - base.bought(index)) > 1e-6 or abs(loaded.sold(index) - base.sold(index)) > 1e-6
            if abs(loaded.sold(index) - base.sold(index)) > 1e-6 and piece.hour.timestamp in plan.no_sell_price:
                found.reason = "no_sell_price"
                return found
            found.forecast = found.forecast or (changed and piece.forecast)
            found.cost += self._not_sold(piece.hour, loaded.sold(index) - base.sold(index))
        found.cost += loaded.money - base.money
        if plan.reruns[0].cfg.battery_size > 0.0 and after <= len(plan.hours) and abs(level - base_level) > 1e-9:
            (rest, wrong, full), (base_rest, base_wrong, base_full) = (
                self._rest(after, level, first, pieces, loaded), self._rest(after, base_level, first, pieces, base),
            )
            if broken is not None:
                broken += wrong - base_wrong
            if base_full and not full:
                found.reason = "battery_reserved"  # the run takes what the battery needs to get full in time
                return found
            noise = NOISE_KWH * 100.0 / plan.cfg_of(first).battery_size
            before = base_before = None
            for index, hour in enumerate(rest.hours):
                before, base_before = (level, base_level) if index == 0 else (rest.levels[index - 1], base_rest.levels[index - 1])
                if self._keeps_less(after + index, hour, rest, base_rest, index, before, base_before):
                    found.reason = "battery_reserved"
                    return found
                if hour.timestamp in plan.unknown_sun and max(
                    abs(before - base_before), abs(rest.levels[index] - base_rest.levels[index])
                ) > noise:
                    # the sun nobody knows may give back what the run has taken: its worth is not known
                    found.reason = plan.sun_reason
                    return found
                found.cost += self._not_sold(hour, rest.sold(index) - base_rest.sold(index))
                bought = abs(rest.bought(index) - base_rest.bought(index)) > NOISE_KWH
                sold = abs(rest.sold(index) - base_rest.sold(index)) > NOISE_KWH
                if bought and not hour.priced:
                    found.reason = "no_prices"
                    return found
                if sold and hour.timestamp in plan.no_sell_price:
                    found.reason = "no_sell_price"
                    return found
                if not found.forecast and (bought or sold):
                    begin = plan.starts[after + index]
                    found.forecast = any(
                        slot.forecast for moved, slots in ((bought, plan.buy), (sold, plan.sell)) if moved for slot in _slots_in(slots, begin, begin + HOUR)
                    )
            found.cost += rest.money - base_rest.money
        if not math.isfinite(found.cost):
            found.reason = "error"
        return found

    def _keeps_less(self, number: int, hour: OptimizerHour, rest: Path, base: Path, index: int, before: float, base_before: float) -> bool:
        """After the run the battery misses a level it is kept at (_kept(), or a target inside the hour) because of the run."""
        if _under(_kept(hour), rest.levels[index], base.levels[index]):
            return True
        if hour.target is None or hour.target_share >= 1.0 - 1e-9:
            return False
        cfg = self.plan.cfg_of(number)
        level, without = (
            level_at_target(hour, start, path.actions[index], cfg, path.limits[index], path.levels[index])
            for path, start in ((rest, before), (base, base_before))
        )
        return _under(hour.target, level, without)


def start_times(
    plan: AppliancePlan, now: datetime.datetime, length: datetime.timedelta, limit: datetime.datetime,
) -> tuple[list[datetime.datetime], bool]:
    """(the start times, whether they are all there are). Now, and every later start where the run begins or ends with a price period:
    between two of them nothing changes but the share of the periods it is in, so the cheapest start is one of them (or so close to one
    that it is the same). More than MAX_STARTS: the first half of them all, and the later ones spread evenly up to the last one."""
    found = {now}
    for slot in (*plan.buy, *plan.sell):
        for moment in (slot.start, slot.end, slot.start - length, slot.end - length):
            if now < moment and moment + length <= limit:
                found.add(moment)
    starts = sorted(found)
    if len(starts) <= MAX_STARTS:
        return starts, True
    near, far = starts[:MAX_STARTS // 2], starts[MAX_STARTS // 2:]
    count = MAX_STARTS - len(near)
    return near + [far[round(number * (len(far) - 1) / (count - 1))] for number in range(count)], False


def advise(plan: AppliancePlan, now: datetime.datetime, run_hours: float, energy: float, limit: datetime.datetime) -> dict:
    """{"state", "reason", "now": Spot, "best": Spot, "complete", "missing", "until"} for a run of this length (hours) and energy (kWh) that
    has to be finished by `limit`. now, limit: aware. missing: a later start could not be priced; complete: nor was one left out for their
    number. No advice has a reason and no figures."""
    def none(reason: str) -> dict:
        return {"state": NO_ADVICE, "reason": reason}

    if not (math.isfinite(run_hours) and math.isfinite(energy)) or run_hours <= 0.0 or energy <= 0.0:
        return none("invalid_run")
    now, limit, length = now.astimezone(UTC), limit.astimezone(UTC), datetime.timedelta(hours=run_hours)
    if now + length > limit:
        return none("window_too_short")
    if not plan.hours:
        return none("no_prices")
    if plan.index_at(now) != 0:
        # the plan is from another hour, or this is the second pass of the repeated hour, which has no prices of its own
        local = plan.local(now).replace(tzinfo=None)
        return none("clock_change" if reset_time_to_hour(local) == plan.hours[0].timestamp else "plan_old")
    slot = _slot_at(plan.buy, now)
    if slot is None:
        return none("no_prices")
    if slot.forecast:
        return none("no_real_prices")  # the price of now is always known, unless the provider has none of today
    starts, every = start_times(plan, now, length, limit)
    calculator = _Calculator(plan, energy, length, now)
    spots: list[Spot] = []
    for _ in range(2):
        spots = [calculator.spot(start) for start in starts]
        known = [spot for spot in spots if spot.reason is None]
        if spots[0].reason is not None:
            return none(spots[0].reason)
        lowest = min(spot.cost for spot in known)
        # the first of the cheapest ones
        best = next(spot for spot in known if spot.cost <= lowest + plan.same_cost)
        broken: list = []
        if not calculator.fixed:
            for spot in (spots[0], best):
                calculator.spot(spot.start, broken)
        if not broken:
            break
        # the tables would answer the run with the action of a rule that is off: then no start gets an answer, the plan stays as it is
        calculator = _Calculator(plan, energy, length, now)
        calculator.fixed = True
    missing = len(known) < len(spots) or plan.buy[-1].end < limit
    if len(known) == 1 and missing:
        return none(next((spot.reason for spot in spots if spot.reason is not None), "no_prices"))  # nothing to compare with
    saving = spots[0].cost - best.cost
    wait = best.start > now and saving >= plan.min_saving
    return {
        "state": WAIT if wait else START, "reason": None, "now": spots[0], "best": best if wait else spots[0],
        "saving": saving if wait else 0.0, "complete": every and not missing, "missing": missing, "until": max(spot.end for spot in known),
    }


def source_code(spot: Spot) -> str:
    """Where the energy of a run comes from, for the sentence: one source, or a mix."""
    total = spot.solar + spot.battery + spot.grid
    for code, kwh in (("solar", spot.solar), ("battery", spot.battery), ("grid", spot.grid)):
        if kwh >= MOST * total:
            return code
    return "own" if spot.solar + spot.battery >= MOST * total else "mixed"


def advice_figures(plan: AppliancePlan, advice: dict) -> dict:
    """The figures of an advice, rounded and in local time (the attributes of the sensor, and the answer of the action and the AI tool)."""
    if advice["state"] == NO_ADVICE:
        return {"reason": advice["reason"]}
    now, best = advice["now"], advice["best"]

    def iso(moment: datetime.datetime) -> str:
        return plan.local(moment).isoformat(timespec="minutes")

    return {
        "best_start": iso(best.start), "best_finish": iso(best.end), "finish_if_started_now": iso(now.end),
        "cost_now": round(now.cost, plan.decimals) + 0.0, "cost_then": round(best.cost, plan.decimals) + 0.0,
        "saving": round(advice["saving"], plan.decimals) + 0.0,
        # of the advised run
        "solar_kwh": round(best.solar, 2), "battery_kwh": round(best.battery, 2), "grid_kwh": round(best.grid, 2),
        "battery_charges_from_grid": best.charging,
        "uses_forecast_prices": now.forecast or best.forecast, "all_starts_compared": advice["complete"], "compared_until": iso(advice["until"]),
        "reason": None,
    }


def real_cost(engine: ApplianceAdvice, now: datetime.datetime, run_hours: float, energy: float, limit: datetime.datetime | None) -> dict:
    """The answer of the action and the AI tool about a run with an energy. limit None: as far as the plan goes. It runs in a thread of
    its own beside the engine's jobs, so it only reads the snapshot."""
    plan, reason = engine.appliance_plan_now()
    if plan is None:
        return {"available": False, "reason": reason}
    advice = advise(plan, now, run_hours, energy, limit or plan.starts[-1] + HOUR)
    figures = advice_figures(plan, advice)
    if advice["state"] == NO_ADVICE:
        return {"available": False, "reason": figures["reason"]}
    return {
        "available": True, "advice": advice["state"], "start": figures["best_start"], "finish": figures["best_finish"],
        "cost": figures["cost_then"], "cost_started_now": figures["cost_now"],
        **{key: figures[key] for key in (
            "saving", "solar_kwh", "battery_kwh", "grid_kwh", "battery_charges_from_grid", "uses_forecast_prices", "all_starts_compared",
            "compared_until",
        )},
    }


class ApplianceAdvice:
    """The engine part: keeps what the plan was made of, and publishes the sensor after every calculation."""

    def appliance_plan_made(self, ctx, run: PlanRun | None, controls: bool, level_known: bool) -> None:
        """Called with a new plan, before the run is thrown away. Nothing of the plan is changed. The snapshot is assigned when it is whole,
        and last: the action and the AI tool read it from another thread, and have the last one until then."""
        plan, reason = None, "error"
        try:
            if run is None:
                reason = "no_prices"
            elif self.is_powerwall_configured() and not level_known:
                reason = "no_level"  # the plan counts on a full battery then
            elif self.grid_price_cache.get("using_offline_prices"):
                reason = "no_real_prices"
            else:
                plan = self._appliance_plan(ctx, run, controls)
        finally:
            self.appliance_reason = reason
            self.appliance_plan = plan

    def _appliance_plan(self, ctx, run: PlanRun, controls: bool) -> AppliancePlan:
        tz = self._snap.tz if self._snap else None
        optimal = run.optimal

        def slots(prices: dict, sources: dict, end_of) -> list[PriceSlot]:
            found = []
            for start in sorted(prices):
                if _exists(start, tz):
                    begin = real_time(start, tz) if tz is not None else start.replace(tzinfo=UTC)
                    found.append(PriceSlot(begin, begin + (end_of(start) - start), prices[start], not str(sources.get(start, "")).endswith(KNOWN_SOURCES)))
            return found

        sells: dict = {}
        sell_ends: dict = {}
        no_sell_price = set()
        for hour in run.hours:
            hour_end = hour.timestamp + HOUR
            prices, _, _ = self.sell_prices_for_window(ctx, hour.timestamp, hour_end)
            if not prices:
                no_sell_price.add(hour.timestamp)
            times = sorted(prices)
            for start, end in zip(times, [*times[1:], hour_end]):
                sells[start], sell_ends[start] = prices[start], end
        # (a fixed solar sell price is settled against the market's price, sell_value(): it is as much a forecast as that one)
        fixed_sell = ctx.config["solar"]["production_price"] != -1.0
        unknown_sun, sun_reason = self._unknown_sun(run.hours)
        return AppliancePlan(
            hours=[replace(hour, forbidden=frozenset(hour.forbidden)) for hour in run.hours], start_level=run.start_level,
            reruns=optimal.reruns if controls else [Rerun(run.hours, run.cfg, optimal.reruns[-1].end_value, None)],
            actions=list(optimal.actions if controls else run.rule_actions), limits=list(optimal.limits if controls else run.rule_limits),
            controls=controls, tz=tz,
            buy=slots(ctx.grid_prices, self.grid_price_cache.get("sources") or {}, self.price_provider.buy_period_end if self.price_provider else lambda start: start + HOUR),
            sell=slots(sells, self.sell_price_cache.get("sources") or {}, sell_ends.__getitem__),
            export_stop=self.number("export_stop_threshold") if self.enabled("export_stop_enabled") and not fixed_sell else None,
            enabled=frozenset(switch for switches in RULE_SWITCHES.values() for switch in switches if self.enabled(switch)),
            charged=list(optimal.charged), full_reached=optimal.full_reached, full_dropped=optimal.full_dropped,
            no_sell_price=frozenset(no_sell_price), unknown_sun=unknown_sun, sun_reason=sun_reason, decimals=price_decimals(self.config),
            min_saving=scaled(self.config, MIN_SAVING), same_cost=scaled(self.config, SAME_COST),
        )

    def _unknown_sun(self, hours: list[OptimizerHour]) -> tuple[frozenset, str]:
        """(the hours of daylight the surplus is not known for, why). An hour the sun is not up in all of it needs no forecast, and
        without solar panels none does. The plan counts an unknown hour as no sun: an advice would be made on a guess."""
        if not self.is_solar_configured():
            return frozenset(), ""
        light = []
        for hour in hours:
            events = self.get_sun_events(hour.timestamp)
            sunrise, sunset = (events[key].replace(tzinfo=None) for key in ("sunrise", "sunset"))
            if sunrise <= hour.timestamp and hour.timestamp + HOUR <= sunset:
                light.append(hour.timestamp)
        if not self.enabled("solar_charging"):
            return frozenset(light), "solar_not_planned"  # the plan has no sun at all
        house_id = self.config["home"]["entity_ids"]["power_consumption_entity_id"]
        if house_id and self.entity_state(house_id) in ENTITY_UNAVAILABLE_STATES:
            # the forecast is an old one (local_energy_prediction() is not made; it has asked inverter_available(), which also warns)
            return frozenset(light), "no_solar_forecast"
        rows = self.get_solar_kwh_forecast()

        def known(timestamp: datetime.datetime) -> bool:
            if timestamp in rows:
                return True
            weather = self.get_forecast(timestamp)
            return weather is not None and self._database_solar(self.forecast_score(weather), timestamp)[2]

        return frozenset(timestamp for timestamp in light if not known(timestamp)), "no_solar_forecast"

    def appliance_plan_now(self) -> tuple[AppliancePlan | None, str | None]:
        """(the plan an advice can be made on now, None), or (None, why there is none). Also called from another thread than the engine's:
        each of them is read once."""
        plan = self.appliance_plan
        reason = "calculation_failed" if self.error_count else self.appliance_stopped or self.appliance_blocked
        if reason is None and plan is None:
            reason = self.appliance_reason or "no_plan"
        return (plan, None) if reason is None else (None, reason)

    def _appliance_blocked(self) -> str | None:
        """Why no run can be priced now whatever the plan is, None: nothing. The plan is made on a use nobody knows yet, or the battery
        does something else than the plan: then the battery covers nothing of the run, or is not charged again as the plan says."""
        snapshot = self._snap
        faults = snapshot.battery_faults if snapshot else frozenset()
        if "grid_off" in faults:
            return "grid_off"  # every kWh of the battery is for the outage
        battery = self.is_powerwall_configured()
        if battery:
            if self.last_powerwall_action == "battery_stopped":
                return "battery_stopped"  # its temperature
            if self._automation_hold is not None:
                return "automation_test"
            if self._published_action != self.last_powerwall_action or self._appliance_held_later():
                return "battery_held"  # battmind.hold_battery
            if faults:
                return "battery_not_following"
        return "learning" if (battery or self.is_solar_configured()) and self.is_learning() else None

    def _appliance_held_later(self) -> bool:
        """A hold of another consumer changes nothing in this hour, and keeps the battery from the house in a later one."""
        plan = self.appliance_plan
        if not self._source_holds or plan is None:
            return False
        now, until, unsupported = self._hold_now(), max(self._source_holds.values()), self.unsupported_actions()
        return any(now < start < until and hold_effect(action, unsupported)[0] != action for start, action in zip(plan.starts, plan.actions))

    def publish_appliance_advice(self) -> None:
        """The sensor, after every calculation (also when the plan is kept) and when a hold of another consumer changes the action. In its
        own try: a failure is no advice."""
        try:
            self.appliance_blocked = self._appliance_blocked()
            figures = self._appliance_figures()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The advice for an appliance could not be calculated")
            figures = {"state": NO_ADVICE, "reason": "error"}
        state = figures.pop("state")
        figures.setdefault("text", self.t(f"ui.appliance_advice.no_advice_{figures.get('reason')}"))
        figures["currency"] = self.t("ui.common.valuta")
        figures["valid_until"] = self._live_valid_until()
        self.set_state(APPLIANCE_ADVICE_KEY, state)
        for attribute in ADVICE_ATTRIBUTES:
            self.set_attr(APPLIANCE_ADVICE_KEY, attribute, figures.get(attribute))

    def _appliance_figures(self) -> dict:
        run_hours, energy, within = (self.number(key) for key in (APPLIANCE_HOURS_KEY, APPLIANCE_KWH_KEY, APPLIANCE_WITHIN_KEY))
        asked = {"run_hours": run_hours, "energy_kwh": energy, "within_hours": within}
        if energy <= 0.0:
            return {"state": NO_ADVICE, "reason": "not_set", **asked}  # off until the user has given the energy: none is guessed
        plan, reason = self.appliance_plan_now()
        if plan is None:
            return {"state": NO_ADVICE, "reason": reason, **asked}
        tz = plan.tz or UTC
        now = self.now().replace(tzinfo=tz).astimezone(UTC)  # (fold is kept: the second pass of the repeated hour is not the first)
        advice = advise(plan, now, run_hours, energy, now + datetime.timedelta(hours=within))
        figures = {"state": advice["state"], **advice_figures(plan, advice), **asked}
        if advice["state"] != NO_ADVICE:
            figures["text"] = self._appliance_text(plan, advice, figures)
        return figures

    def _appliance_text(self, plan: AppliancePlan, advice: dict, figures: dict) -> str:
        """The advice in one sentence, and what it does not know."""
        t, best = self.t, advice["best"]
        source = source_code(best)
        if advice["state"] == WAIT:
            start, today = plan.local(best.start), plan.local(advice["now"].start).date()
            saving = f"{figures['saving']:.{plan.decimals}f} {t('ui.common.valuta')}"
            text = t(
                "ui.appliance_advice.wait" if start.date() == today else "ui.appliance_advice.wait_date",
                date=f"{start:%d/%m}", time=f"{start:%H:%M}", saving=saving, source=t(f"ui.appliance_advice.source_{source}"),
            )
        else:
            text = t("ui.appliance_advice.start_now", source=t(f"ui.appliance_advice.source_{source}"))
        if best.charging:
            text += " " + t("ui.appliance_advice.main_fuse")
        if figures["uses_forecast_prices"]:
            text += " " + t("ui.appliance_advice.forecast_prices")
        if advice["missing"]:
            text += " " + t("ui.appliance_advice.not_all_compared")
        return text
