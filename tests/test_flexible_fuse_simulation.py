"""A house in time: random houses, batteries, a car and flexible loads behind one main fuse, with sensors that report at different
times. The real shared calculations run (coordinator/flexible_fuse.py and coordinator/grid_limit.py); the house, the inverters, the
devices and Cable Juice Planner are simulated here. Every random house is the same at every run (its number is the seed).

What must hold: a flexible load starts, and a battery starts or raises, only when everything that was given current, whether the
meter shows it or not, is within the fuse less the margin; and an overload has every load that may be paused off within WORST_SECONDS,
also one that flickers (a dip of less than a minute does not end it) and beside a battery that does not give way (both at once in
every fifth house with overloads). The houses are tried without flexible loads too, with the batteries ahead of the car: there a start
and a raise take at most 2 A of the car's current. In the busy houses more happens: the meter is late as well as slow, the car's plan
asks for another current again and again, and the batteries discharge, charge from the sun, stand by and charge from the grid in
turn. There a battery that is told to charge must also do it within HOLD_SECONDS of clear room: nothing may hold it back for longer
than the sensors need. In the houses with late loads (busy ones too) three or four loads share L1, and most take all of their current
only 15 to 25 minutes after their start, as a heat pump does: that must not be taken for a load started after them, also when Home
Assistant is restarted in the middle (every other house). BATTMIND_SIM_SEEDS sets how many houses are tried."""
from __future__ import annotations

import datetime
import math
import os
import random
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN, SITE_DEFAULTS
from custom_components.battmind.coordinator.flexible_fuse import FlexibleFusePool, LoadFuse
from custom_components.battmind.coordinator.grid_limit import GRID_LIMIT_KEY, GridChargeLimiter, GridPool
from custom_components.battmind.utils import flexible_fuse as rules
from custom_components.battmind.utils.cjp import CJP_SIGNAL_SITE_UPDATE
from custom_components.battmind.utils.grid_limit import BATTERY_PHASES, MAX_RAISE_AMPS, POWER_CONFIRM_SECONDS, RAISE_SECONDS, SETTLE_SECONDS

SEEDS = int(os.environ.get("BATTMIND_SIM_SEEDS", "15"))
# houses in which a battery beside a car or another battery got more than there was (their own sensors and the meter out of step)
KNOWN = {
    "cars_first": (15, 155, 187, 194, 323, 384),
    "battery_first": (64, 79, 155, 187, 340, 602, 669),
    "busy_cars_first": (87, 101, 155, 435, 453),  # 453: what a load took late was taken for one started after it
    "busy_battery_first": (21, 99, 146, 191, 237),
    "late_loads": (45, 47, 106, 147, 157, 159),
}
START = datetime.datetime(2026, 12, 17, 9, 0, tzinfo=datetime.UTC)
V, FUSE, LIMIT = 230.0, 25.0, 24.0
WORLD_SECONDS = 2400
# the longest an overload up to 1.25 times the fuse may last at the meter while a load that may be paused is on (docs/flexible-load.md)
WORST_SECONDS = rules.CARS_SECONDS + 10 + rules.BATTERY_SECONDS + 10
# the longest a battery told to charge may get nothing with clear room: twice the wait after a try without room (a charger's sensor
# that is later than the meter makes one of them fail), then a reading taken SETTLE_SECONDS after the last change (the slowest and
# latest meter here), and the timer. Beside another battery its power sensor may be POWER_CONFIRM_SECONDS late, too, and a load just
# started keeps its room for RESERVE_SECONDS
HOLD_SECONDS = 2 * (RAISE_SECONDS + SETTLE_SECONDS) + 15 + 15 + 10


class Load:
    """A flexible load as the pool sees it, and its device: it draws `draws` of its current, `slow` seconds after it was told to."""

    def __init__(self, world: World, index: int, rng: random.Random) -> None:
        phases = rng.choice(["l1", "l1", "l1", "l2", "three"])
        if world.hard and index == 0:
            phases = "l1"
        self.world = world
        self.entry = SimpleNamespace(entry_id=f"load{index}")
        self.amps = rng.uniform(3.0, 11.0)
        self.on_phases = BATTERY_PHASES[phases]
        self.fuse = LoadFuse({
            "power_kw": self.amps * V * len(self.on_phases) / 1000, "fuse_phases": phases, "fuse_pause": rng.random() < 0.85 or (world.hard and index == 0),
        })
        self.starts_at = 600 if rng.random() < 0.6 else rng.randint(300, 1500)
        self.ends_at = self.starts_at + rng.randint(600, 2400)
        if world.hard and index == 0:
            self.amps, self.starts_at = self.amps / 2, 90  # small enough for its room beside the battery
            self.fuse.power_kw = self.amps * V / 1000
        self.draws = 0.0 if world.overloads and rng.random() < 0.3 else 1.0  # a warm water heater takes nothing
        self.slow_on, self.slow_off = rng.choice([1, 5, 30, 90]), rng.randint(1, 4)
        if not self.fuse.pausable and world.extra.random() < 0.5:  # a washing machine that takes its power long after its start
            self.slow_on = world.extra.randint(900, 1500)
        self.part, self.ramp = 1.0, 0  # it takes this part of its current until so long after its start
        if world.late is not None:
            self.amps, self.on_phases = world.late.uniform(3.0, 8.0), BATTERY_PHASES["l1"]
            self.fuse.power_kw, self.fuse.phases = self.amps * V / 1000, self.on_phases
            if world.late.random() < 0.7:
                self.part, self.ramp = world.late.choice([0.0, 0.0, 0.3, 0.6]), world.late.randint(850, 1500)
            self.ends_at = self.starts_at + world.late.randint(1200, 2400)
        self.on = False  # what the binary sensor says
        self.told_at = -999.0
        self.now_amps = self.shown_amps = 0.0

    def fuse_due(self, _now) -> bool:
        return self.starts_at <= self.world.t < self.ends_at

    def spare_seconds(self, _now) -> float:
        return 7200.0 - self.world.t

    def fuse_count(self, _now) -> None:
        pass

    def fuse_changed(self) -> None:
        pass

    def running_entity_on(self) -> bool | None:
        return self.on if self.world.restart_at else None

    def on_is_proof(self) -> bool:
        return True

    def on_since(self) -> datetime.datetime:
        return START + datetime.timedelta(seconds=self.told_at)

    def restored_lock(self, _now) -> bool:
        return self.world.restart_at is not None

    def not_seen_off(self, _now=None) -> bool:
        return False

    def device(self) -> None:
        wanted = self.amps * self.draws * (1.0 if self.world.t - self.told_at >= self.ramp else self.part) if self.on else 0.0
        if self.world.t - self.told_at >= (self.slow_on if self.on else self.slow_off):
            self.now_amps = wanted

    def counts(self) -> float:
        """What was given to it: all of it for the time its room is kept (as long as it runs when it may not be paused), then what
        it takes."""
        if self.on and (not self.fuse.pausable or self.world.t - self.told_at < rules.RESERVE_SECONDS):
            return max(self.amps, self.now_amps)
        return min(self.now_amps, self.shown_amps) if self.on else self.now_amps  # (nobody knows of what it takes late before the meter)


class Inverter:
    """A battery: before its grid charging it may discharge; then it follows its limit after a while, or takes only a part of it."""

    def __init__(self, world: World, index: int, rng: random.Random) -> None:
        self.world, self.sensor = world, f"sensor.battery{index}"
        phases = rng.choice(["l1", "l1", "three"])
        if world.hard:
            phases = "l1"
        self.on_phases = BATTERY_PHASES[phases]
        self.starts_at = 600 if rng.random() < 0.5 else rng.randint(100, 1500)
        self.before = -rng.choice([0.0, 0.0, 3.0])
        self.part, self.slow, self.period = rng.choice([1.0, 1.0, 0.96, 0.6]), rng.randint(1, 10), rng.choice([1, 10, 30, 60])
        self.offset = rng.randint(0, 59)
        self.now_amps, self.wanted, self.changed_at = self.before, self.before, -999.0
        self.stubborn = world.overloads and world.extra.random() < 0.5  # it does not follow a lower limit
        if world.hard:
            self.starts_at, self.part, self.stubborn = 100, 1.0, True
        self.grid_amps = self.now_amps  # what the meter shows of it: not what it takes from the sun
        # a busy house: what it does from when on (A by its own sensor; None: told to charge from the grid)
        self.does: list[tuple[int, float | None]] = []
        self.clear_for = 0
        at = 0
        while world.busy and (at := at + world.more.randint(60, 500)) < WORLD_SECONDS:
            self.does.append((at, world.more.choice([None, None, 0.0, -0.1, -world.more.uniform(2.0, 8.0), world.more.uniform(1.0, 8.0)])))
        self.data = {"powerwall_action": "idle"}
        self.limiter = GridChargeLimiter(world.hass, SimpleNamespace(  # type: ignore[arg-type]
            config={
                "home": {"entity_ids": {"powerwall_watt_flow_entity_id": self.sensor}, "invert_powerwall_watt_flow_entity_id": True},
                "solar": {"powerwall_charging_power_limit": rng.choice([3000.0, 5000.0, 10000.0]), "powerwall_discharging_power": 3 * V * len(self.on_phases)},
                "grid": {"battery_phases": phases, "min_power": 500.0},
            },
            data=self.data, attributes={}, signal=f"battery{index}", prefix=f"bm{index}", _local_now=lambda: START.replace(tzinfo=None),
        ))

    @property
    def max_amps(self) -> float:
        return self.limiter.coordinator.config["solar"]["powerwall_charging_power_limit"] / V / len(self.on_phases)

    def limit(self) -> float:
        """What it was given (A per phase)."""
        if self.data["powerwall_action"] != "grid_charging":
            return 0.0
        return float(self.data.get(GRID_LIMIT_KEY) or 0.0) / V / len(self.on_phases)

    def tell(self, charge: bool) -> None:
        self.data["powerwall_action"] = "grid_charging" if charge else "idle"
        self.limiter.evaluate()

    def device(self) -> None:
        if self.world.busy:
            for _at, does in (item for item in self.does if item[0] == self.world.t):
                self.before = self.before if does is None else does  # (without room it goes on with what it did)
                self.tell(does is None)
            limit = self.limit()
            wanted = limit * self.part if limit > 0 else self.before
        elif self.world.t == self.starts_at:
            self.tell(True)
        if not self.world.busy:
            wanted = self.limit() * self.part if self.data["powerwall_action"] == "grid_charging" else self.before
        if self.stubborn and self.data["powerwall_action"] == "grid_charging":
            wanted = max(wanted, self.wanted)
        if wanted != self.wanted:
            self.wanted, self.changed_at = wanted, self.world.t
        if self.world.t - self.changed_at >= self.slow or self.wanted < self.now_amps:
            # a discharge that begins is reported at once: until then nobody can tell it from a house that takes less (docs/main-fuse.md)
            begins = self.wanted < min(self.now_amps, -0.5)
            self.now_amps = self.wanted
            self.grid_amps = min(self.now_amps, 0.0) if self.world.busy and self.limit() <= 0 else self.now_amps
            if begins and self.world.busy:
                self.report(True)

    def held(self) -> None:
        """It is told to charge and gets nothing: for how long has there been clear room for its part of it?"""
        world, room = self.world, math.inf
        for phase in self.on_phases:
            told = [b for b in world.batteries if phase in b.on_phases and b.data["powerwall_action"] == "grid_charging"]
            car = max(world.car.wish, world.car.request, world.car.now_amps) if world.car and phase == 0 else 0.0
            if world.car and not world.car.known():
                car *= 2  # (Cable Juice Planner keeps all it asks for free, beside what the meter shows)
            loads = sum(max(load.fuse.needed or 0.0, load.counts()) for load in world.loads if phase in load.on_phases and load.on)
            free = LIMIT - max(world.house[phase], world.house_shown[phase]) - car - loads
            room = min(room, free * self.max_amps / sum(b.max_amps for b in told) if self in told else 0.0)
        least = 500.0 / V / len(self.on_phases)
        self.clear_for = self.clear_for + 1 if room > least + 0.6 and self.limit() <= 0 else 0
        world.longest_hold = max(world.longest_hold, self.clear_for)
        longest = HOLD_SECONDS + (POWER_CONFIRM_SECONDS if len(world.batteries) > 1 else 0) + (rules.RESERVE_SECONDS if world.loads else 0)
        if self.clear_for == longest:
            world.wrong.append(f"house {world.seed}, {world.t} s: {self.sensor} was held for {self.clear_for} s with {room:.1f} A of room")

    def report(self, now: bool = False) -> None:
        if now or (self.world.t + self.offset) % self.period == 0:
            self.world.set(self.sensor, self.now_amps * V * len(self.on_phases), "W")


class Cjp:
    """Cable Juice Planner's grid connection with one car on L1, ahead of the battery or (the priority) behind it: the three methods BattMind
    calls. As its site.py: the share is by the charger's own power sensor, the car's request by the meter less that sensor. In every
    second house it also tells what each car draws (``cars_draw``), as a newer one: without a car whose draw is not known."""

    def __init__(self, world: World, rng: random.Random) -> None:
        self.world = world
        self.asks_at, self.amps = 600 + rng.choice([0, 1, 7, 20, 300]), float(rng.choice([6, 10, 16]))
        self.wish = self.request = self.now_amps = self.shown = 0.0
        self.raised_at = -999.0
        self.changed_at, self.slow, self.period = -999.0, rng.choice([3, 10, 25]), rng.choice([2, 10, 30])
        # what its plan asks for from when on: once, in a busy house again and again
        self.asks = {self.asks_at: self.amps}
        at = 0
        while world.busy and (at := at + world.more.randint(40, 400)) < WORLD_SECONDS:
            self.asks[at] = float(world.more.choice([0, 6, 8, 10, 13, 16]))
        # a busy house: when its charger's own power sensor has no number (the car then draws on, and nobody knows what)
        silent = random.Random(f"{world.seed} silent")
        self.silent = [(at, at + silent.randint(5, 400)) for at in silent.sample(range(WORLD_SECONDS), 4)] if world.busy else []
        if world.seed % 2:
            self.cars_draw = lambda: {"car": [self.shown, 0.0, 0.0]} if self.known() else {}

    def known(self) -> bool:
        return not any(begins <= self.world.t < ends for begins, ends in self.silent)

    def device(self) -> None:
        t, meter = self.world.t, self.world.shown[0]
        before = (self.wish, self.request)
        self.wish = self.asks.get(t, self.wish)
        if t % 20 == 3 and meter is not None:
            request = min(self.wish, LIMIT - (meter - self.shown))
            request = request if request >= 6 else 0.0
            if request != self.request:
                self.raised_at = t if request > self.request else self.raised_at
                self.request, self.changed_at = request, t
        if t - self.changed_at >= self.slow or self.request < self.now_amps:
            self.now_amps = self.request
        if t % self.period == 0:
            self.shown = self.now_amps
        if before != (self.wish, self.request):
            async_dispatcher_send(self.world.hass, CJP_SIGNAL_SITE_UPDATE)

    def home_battery_share(self, priority: str) -> list[float]:
        shown = self.shown if self.known() else 0.0
        if priority == "cars_first":
            return [-max(self.wish - shown, 0.0), 0.0, 0.0]
        kept = max(self.request - shown, 0.0) if self.world.t - self.raised_at < 120 else 0.0  # (its RAMP_UP)
        return [-kept if kept > 0.5 else min(shown, self.request) - kept, 0.0, 0.0]

    def house_current(self) -> list[float] | None:
        shown = self.world.shown
        return None if None in shown else [max(shown[0] - self.shown, 0.0), shown[1], shown[2]]


class World:
    def __init__(self, hass: HomeAssistant, seed: int, overloads: bool, priority: str = "cars_first", busy: bool = False, late: bool = False) -> None:
        rng = self.rng = random.Random(seed)
        self.busy, self.more = busy, random.Random(f"{seed} busy")
        self.lag = self.more.choice([0, 0, 2, 5, 10, 15]) if busy else 0  # how old what the meter reports is (s)
        self.past: list[tuple[list[float], list[float], list[float]]] = []  # what it measured the last seconds: the phases, the house and the loads
        self.longest_hold = 0
        self.hass, self.t, self.overloads, self.seed = hass, 0, overloads, seed
        self.now = START
        self.extra = random.Random(f"{seed} extra")  # (its own numbers: the houses stay the same)
        self.hard = overloads and seed % 5 == 0  # a flickering overload beside a battery that does not give way
        # something in the house that goes on and off all the time from 700 s: to how much it brings the phase, how long it is on and
        # off, and the phase
        self.flicker = (
            (self.extra.uniform(24.5, 31.0), self.extra.randint(10, 55), self.extra.randint(1, 45), self.extra.choice([0, 0, 1]))
            if overloads and self.extra.random() < 0.6 else None
        )
        if self.hard:
            self.flicker = (self.extra.uniform(26.0, 28.0), self.extra.randint(8, 17), self.extra.randint(5, 45), 0)
        self.flicker_amps = 0.0
        self.house = [rng.uniform(1.0, 6.0) for _ in range(3)]
        self.house_shown = list(self.house)
        self.shown: list[float | None] = [None, None, None]
        self.period, self.offset = rng.choice([1, 5, 10, 15]), rng.randint(0, 9)
        self.pool, self.batteries_pool = FlexibleFusePool.of(hass), GridPool.of(hass)
        self.pool.clock = self.batteries_pool.clock = lambda: float(self.t)
        self.late = random.Random(f"{seed} late") if late else None
        self.loads = [Load(self, index, rng) for index in range(rng.randint(3, 4) if late else rng.randint(1, 4))]
        # Home Assistant is restarted then: nothing is known of the loads but since when they are on
        self.restart_at = random.Random(f"{seed} restart").randint(900, WORLD_SECONDS) if late and seed % 2 else None
        self.seen_late = 0  # the seconds there was a load that may draw late
        self.batteries = [Inverter(self, index, rng) for index in range(max(rng.choice([0, 1, 1, 2]), int(self.hard)))]
        self.car = Cjp(self, rng) if rng.random() < 0.5 else None
        self.car_behind = priority == "battery_first"
        if self.car_behind or (busy and seed % 3 and not late):
            self.loads = []
        self.over = [0, 0, 0]  # the seconds a phase was over its limit at the meter with a load on, in this overload
        self.under: list[int | None] = [None, None, None]
        self.starts = self.raises = self.overloaded = self.longest = 0
        self.wrong: list[str] = []
        self.limits: list[float] = []

    def set(self, entity_id: str, value: float, unit: str) -> None:
        self.hass.states.async_set(entity_id, str(round(value, 2)), {"unit_of_measurement": unit}, timestamp=self.now.timestamp())
        self.look()

    def house_now(self, phase: int) -> float:
        return self.house[phase] + (self.flicker_amps if self.flicker and phase == self.flicker[3] else 0.0)

    def waited_for(self) -> bool:
        """The meter has not shown a load yet that room is kept for."""
        return any(group.loads for group in self.pool.rules._waiting())

    def flick(self) -> None:
        if self.flicker is None or self.t < 700:
            return
        to, up, down, phase = self.flicker
        if (at := (self.t - 700) % (up + down)) in (0, up):
            self.flicker_amps = 0.0
            if at == 0:
                self.flicker_amps = max(to - self.draw(phase), 0.0)

    def draw(self, phase: int) -> float:
        others = [*self.loads, *self.batteries]
        return self.house_now(phase) + sum(getattr(o, "grid_amps", o.now_amps) for o in others if phase in o.on_phases) + (self.car.now_amps if self.car and phase == 0 else 0.0)

    def given(self, phase: int) -> float:
        """All that was given current on the phase, with the house as the meter last showed it."""
        batteries = sum(max(b.limit(), b.grid_amps, 0.0) for b in self.batteries if phase in b.on_phases)
        car = max(self.car.request, self.car.now_amps) if self.car and phase == 0 else 0.0
        return self.house_shown[phase] + batteries + car + sum(load.counts() for load in self.loads if phase in load.on_phases)

    def parts(self, phase: int) -> str:
        """Who that is, for a failure."""
        parts = [f"house {self.house_shown[phase]:.1f}"]
        parts += [f"{b.sensor} {b.limit():.1f}, draws {b.now_amps:.1f}" for b in self.batteries if phase in b.on_phases]
        parts += [f"{load.entry.entry_id} {load.counts():.1f}, draws {load.now_amps:.1f}" for load in self.loads if phase in load.on_phases]
        parts += [f"car asks {self.car.wish:.0f}, has {self.car.request:.1f}, draws {self.car.now_amps:.1f}"] if self.car and phase == 0 else []
        return "; ".join([*parts, f"meter {self.shown[phase]}", f"reserved {self.pool.reserved}"])

    def look(self) -> None:
        """What was just decided."""
        limits = [battery.limit() for battery in self.batteries]
        rose = [(b, old) for b, new, old in zip(self.batteries, limits, self.limits or limits) if new > old + 0.05]
        self.limits = limits
        for load in self.loads:
            if load.on != (load.fuse.allows and load.fuse_due(None)):
                load.on, load.told_at = not load.on, float(self.t)
                if load.on:
                    self.starts += 1
                    self.check(load.on_phases, f"{load.entry.entry_id} ({load.amps:.1f} A) starts")
        for battery, before in rose:
            self.raises += 1
            # a battery that takes 90 % of its limit counts as taking it (grid_limit.USED_SHARE, also when it is alone)
            extra = 0.1 * battery.limit() + 0.5
            what = f"{battery.sensor} gets {battery.limit():.1f} A"
            for phase in battery.on_phases:
                if self.car is None or not self.car_behind or phase != 0:
                    self.check((phase,), what, extra)
                elif before <= 0:
                    self.check((phase,), what, extra + MAX_RAISE_AMPS)
                else:
                    # the car gives way for a raise: all that was given is within what it can give, and what is drawn now goes at
                    # most one raise above the limit (what another battery was given and leaves unused is not taken from the car, and
                    # what one discharges is not on the meter the car answers to: it comes on top for a moment when that stops)
                    self.check((phase,), what, extra + max(self.car.request, self.car.now_amps))
                    others = [b for b in self.batteries if b is not battery and phase in b.on_phases]
                    unused = sum(max(b.limit() - max(b.grid_amps, 0.0), 0.0) for b in others)
                    covered = sum(max(-b.now_amps, 0.0) for b in others if b.data["powerwall_action"] != "grid_charging")
                    self.check((phase,), what, extra + MAX_RAISE_AMPS + unused + covered)

    def check(self, phases: tuple[int, ...], what: str, extra: float = 0.1) -> None:
        for phase in phases:
            if (given := self.given(phase)) > LIMIT + extra + 1e-9:
                self.wrong.append(f"house {self.seed}, {self.t} s: {what}, L{phase + 1} is given {given:.1f} A ({self.parts(phase)})")

    def step(self) -> None:
        self.now = START + datetime.timedelta(seconds=self.t)
        reports = (self.t + self.offset) % self.period == 0
        self.seen_late += self.pool.rules._late is not None
        if self.t == self.restart_at:
            self.pool.rules = rules.FuseRules()
            for load in self.loads:
                load.fuse.new = True
        # a house load that comes in the same moment as a flexible load can't be told from it (docs): the house changes only at a
        # report, and rises only while no load is waited for; the overloads are the other test's
        if (self.overloads or reports) and not self.hard and self.rng.random() < 0.01:
            phase = self.rng.choice([0, 0, 1, 2])
            new = self.rng.uniform(1.0, 20.0 if self.overloads else 12.0)
            if self.overloads or new < self.house[phase] or (not self.waited_for() and not (self.lag and self.loads)):
                self.house[phase] = new
        self.flick()
        for device in (*self.batteries, *self.loads, *([self.car] if self.car else ())):
            device.device()
            self.look()
        for battery in self.batteries:
            battery.report()
        self.past = [*self.past[-self.lag:], ([self.draw(phase) for phase in range(3)], [self.house_now(phase) for phase in range(3)], [load.now_amps for load in self.loads])][-self.lag - 1:]
        if reports:
            self.shown[:], self.house_shown = list(self.past[0][0]), list(self.past[0][1])
            for load, amps in zip(self.loads, self.past[0][2]):
                load.shown_amps = amps
            for phase in range(3):
                self.set(f"sensor.site_l{phase + 1}", self.shown[phase], "A")
        if self.t % 10 == 4:
            for battery in self.batteries[:1]:
                battery.limiter.evaluate()
            self.pool.evaluate()
            self.look()
        self.watch_overload()
        for battery in self.batteries if self.busy else ():
            battery.held()
        self.t += 1

    def watch_overload(self) -> None:
        for phase in range(3):
            shown = self.shown[phase]
            on = [load for load in self.loads if load.on and load.fuse.pausable and phase in load.on_phases]
            if shown is None or shown <= LIMIT + 0.01:
                if (under := self.under[phase]) is None:
                    under = self.under[phase] = self.t
                if self.t - under >= rules.OVER_GONE_SECONDS:
                    self.over[phase] = 0
                continue
            self.under[phase] = None
            if not on:
                continue
            self.overloaded += self.over[phase] == 0
            self.over[phase] += 1
            self.longest = max(self.longest, self.over[phase])
            if self.over[phase] > WORST_SECONDS:
                self.wrong.append(f"house {self.seed}, {self.t} s: L{phase + 1} at {shown:.1f} A for {self.over[phase]} s with {len(on)} loads on")


@pytest.mark.parametrize(
    ("overloads", "priority", "busy", "late"),
    [
        pytest.param(False, "cars_first", False, False, id="cars_first"),
        pytest.param(True, "cars_first", False, False, id="overloads"),
        pytest.param(False, "battery_first", False, False, id="battery_first"),
        pytest.param(False, "cars_first", True, False, id="busy_cars_first"),
        pytest.param(False, "battery_first", True, False, id="busy_battery_first"),
        pytest.param(False, "cars_first", True, True, id="late_loads"),
    ],
)
async def test_random_houses(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, overloads: bool, priority: str, busy: bool, late: bool
) -> None:
    sensors = {f"phase_l{i}_entity_id": f"sensor.site_l{i}" for i in (1, 2, 3)}
    site = MockConfigEntry(domain=DOMAIN, data={"site": True}, options={**SITE_DEFAULTS, **sensors, "home_battery_priority": priority})
    site.add_to_hass(hass)
    wrong, left_out, starts, raises, overloaded, longest, hold, seen_late = [], [], 0, 0, 0, 0, 0, 0
    known = KNOWN["late_loads" if late else f"busy_{priority}" if busy else priority]
    seeds = [*range(SEEDS), *(seed for seed in known if seed >= SEEDS and not overloads)]
    for seed in seeds:
        world = World(hass, seed, overloads, priority, busy, late)
        monkeypatch.setattr(dt_util, "utcnow", lambda world=world: world.now)
        hass.data.pop("cable_juice_planner", None)
        if world.car:
            hass.data["cable_juice_planner"] = {"site": world.car}
        for load in world.loads:
            world.pool.add(load)  # type: ignore[arg-type]
        stops = [battery.limiter.start() for battery in world.batteries]
        for _ in range(WORLD_SECONDS):
            world.step()
        for stop in stops:
            stop()
        for load in list(world.pool.loads):
            world.pool.remove(load)
        for entity_id in hass.states.async_entity_ids("sensor"):
            hass.states.async_remove(entity_id)
        starts, raises, overloaded, longest = starts + world.starts, raises + world.raises, overloaded + world.overloaded, max(longest, world.longest)
        hold, seen_late = max(hold, world.longest_hold), seen_late + world.seen_late
        # starts are not checked in the houses with overloads: there the house changes at any time
        left_out += [line for line in world.wrong if overloads and " for " not in line]
        wrong += [line for line in world.wrong if not overloads or " for " in line]
    print(f"{len(seeds)} houses: {starts} starts, {raises} raises, {overloaded} overloads, the longest {longest} s, held {hold} s at most, {len(wrong)} wrong, {len(left_out)} left out")
    print("\n".join(left_out[:10]))
    assert not wrong, "\n" + "\n".join(wrong[:40])
    assert raises >= SEEDS  # (a calculation that fails gives nothing, and nothing is wrong then)
    if priority == "cars_first" and not busy:
        assert starts >= (SEEDS // 2 if overloads else SEEDS) and (overloaded > 0 if overloads else True)
    if late:
        assert seen_late > 300 * SEEDS
