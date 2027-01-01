"""Event loop side of the main fuse protection of grid charging (the calculation is utils/grid_limit.py).

The fuse, the margin, the voltage and the phase sensors are BattMind's site entry's (utils/site.py), shared by every
battery entry. One calculation (GridPool, utils/grid_limit.py allocate) gives every battery its limit, so that together
they fit the fuse; each battery's GridChargeLimiter only asks for it (its sensors, its action, the timer) and publishes its
own sensor ``grid_charge_limit`` (W) with what it was based on. Only light work on the event loop, no I/O. It never
changes the action and never sends anything to the inverter: the automation reads the sensor (the blueprint's
``grid_charge_power``) and charges with it, or, when it is 0, runs "Solar charging only" instead of charging from the grid.

Without a site that protects the fuse (none, disabled by the user, or its switch off) the sensor shows the configured
charge power, so an automation that uses it charges as before. The settings are not part of the plan: the limit never
changes what BattMind plans, only how much the battery may take now.
"""
from __future__ import annotations

import datetime
import logging
import math
import time
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, SIGNAL_SITE_REFRESH, SIGNAL_SITE_UPDATE
from ..engine.analysis.plan_check import hour_key
from ..utils.cjp import CJP_SIGNAL_SITE_UPDATE, cjp_battery_share, cjp_cars_allocated, cjp_cars_draw, cjp_loading
from ..utils.grid_limit import (
    BATTERY_PHASES,
    SETTLE_SECONDS,
    STALE_SECONDS,
    Battery,
    FuseSettings,
    LimitState,
    allocate,
    cars_unshown,
    fresh,
    phase_amps,
    share_unshown,
)
from ..utils.power import power_unit_known, unit_factor_to_w
from ..utils.site import protected_site

if TYPE_CHECKING:
    from .coordinator import BattMindCoordinator

_LOGGER = logging.getLogger(__name__)

GRID_LIMIT_KEY = "grid_charge_limit"
# a sensor that stops reporting sends no event: the limit is also calculated on this timer (stale data, the waits)
CHECK_INTERVAL = datetime.timedelta(seconds=10)
# outside grid charging a rise of the power is written only from this much (it follows the house's consumption)
PUBLISH_STEP_W = 200
# the hours of held grid charging kept for the plan check (the hour end reads the hour that ends now)
HELD_KEEP_HOURS = 3
# hass.data[DOMAIN]: the shared calculation of the batteries behind the main fuse
POOL_KEY = "grid_pool"
# hass.data[DOMAIN]: the flexible loads behind the same fuse (coordinator/flexible_fuse.py), there only while one opted in
LOADS_KEY = "flexible_fuse"
SOURCE_SITE = "site"
# with several batteries, how long a battery's power sensor without a number counts with its last number (see battery())
POWER_HOLD_SECONDS = 60
# how long starts and raises wait for a Cable Juice Planner that is loaded (or tried again, or never comes): as long as Home
# Assistant's own start waits for an integration. After it the meter is all there is, as without Cable Juice Planner
CARS_LOADING_SECONDS = 300


def battery_charge_watt(state: State | None, positive_is_charging: bool, now_ts: float) -> float | None:
    """The battery power now in W, + charging and - discharging; None without a fresh number in a power unit (or no unit)."""
    if state is None or not fresh(_reported(state), now_ts):
        return None
    unit = state.attributes.get("unit_of_measurement")
    if not power_unit_known(unit) or (isinstance(unit, str) and unit.endswith("h")):
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    watt = value * unit_factor_to_w(unit)
    return watt if positive_is_charging else -watt


def sign_doubted(coordinator: Any) -> bool:
    """The health check found that the battery power has the other sign than the setting, or none: its number may say the opposite of
    what the battery does, so nothing here may use it (unknown never counts as room)."""
    check = getattr(coordinator, "battery_sign_doubted", None)
    return check is not None and check()


def _reported(state: State) -> float:
    return (getattr(state, "last_reported", None) or state.last_updated).timestamp()


def _keep(history: list[tuple[float, Any]], at: float, value: Any, now: float) -> None:
    """Add a value that changed to a history, and drop what is older than any phase reading that still counts."""
    if not history or history[-1][1] != value:
        history.append((at, value))
    while len(history) > 1 and history[1][0] < now - STALE_SECONDS - SETTLE_SECONDS:
        del history[0]


def _site_values(site: dict[str, Any]) -> tuple[tuple[float, float, float], float, float, tuple[str, str, str]]:
    """The site's fuse per phase (A), margin (A), phase voltage (V) and phase sensors."""
    fuses = tuple(float(site[f"fuse_l{i}"] or 0.0) for i in (1, 2, 3))
    margin = float(site["margin"] or 0.0)
    voltage = float(site["voltage"] or 0.0)
    entities = tuple(str(site[f"phase_l{i}_entity_id"] or "").strip() for i in (1, 2, 3))
    return fuses, margin, voltage if voltage > 0 else 230.0, entities  # type: ignore[return-value]


def read_phases(
    hass: HomeAssistant, entities: tuple[str, str, str], voltage: float, now_ts: float
) -> tuple[list[float | None], list[float | None]]:
    """The current per phase sensor (A) and how old each reading is (seconds). A sensor that is missing or has not reported
    within STALE_SECONDS gives None for both; one with no number or a unit that is no current gives no reading (None) with its
    age: no measurement, never 0. The pool and the site's entities (coordinator/site.py) read the sensors with this one rule."""
    readings: list[float | None] = []
    ages: list[float | None] = []  # how old each reading is: a start or a raise counts until the meter shows it
    for entity_id in entities:
        state = hass.states.get(entity_id) if entity_id else None
        if state is None or not fresh(_reported(state), now_ts):
            readings.append(None)
            ages.append(None)
        else:
            reading = phase_amps(state.state, state.attributes.get("unit_of_measurement"), voltage)
            readings.append(reading)
            ages.append(max(now_ts - _reported(state), 0.0))
    return readings, ages


class GridPool:
    """Every battery behind the main fuse, calculated together (allocate): a battery that calculated alone could take the
    room another one was just given. Made by the first limiter, dropped with the last one."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.limiters: list[GridChargeLimiter] = []
        # monotonic seconds; the tests give their own clock
        self.clock: Callable[[], float] = time.monotonic
        self._unsubs: list[CALLBACK_TYPE] = []
        # Cable Juice Planner's cars lately: when it changed (the clock) and what each drew (cars_unshown), and the share for the
        # batteries (share_unshown); None: it gave none
        self._draws: list[tuple[float, dict[str, list[float]] | None]] = []
        self._shares: list[tuple[float, list[float] | None]] = []
        # the cars whose draw was known and what all cars were given (W) when the last share came
        self._shared_by: tuple[set[str], int | None] | None = None
        self._shared_at = -math.inf  # when it came (the clock)
        self._loading: dict[str, float] = {}  # since when each entry of Cable Juice Planner is still to come (the clock)

    @staticmethod
    def of(hass: HomeAssistant) -> GridPool:
        data = hass.data.setdefault(DOMAIN, {})
        if (pool := data.get(POOL_KEY)) is None:
            pool = data[POOL_KEY] = GridPool(hass)
        return pool

    def add(self, limiter: GridChargeLimiter) -> None:
        if limiter not in self.limiters:
            self.limiters.append(limiter)
        if not self._unsubs:
            # the site's options changed, or it was added, removed or disabled: at once, not at the next timer
            self._unsubs.append(async_dispatcher_connect(self.hass, SIGNAL_SITE_UPDATE, self.evaluate))
            self._unsubs.append(async_dispatcher_connect(self.hass, CJP_SIGNAL_SITE_UPDATE, self._cars_changed))

    def remove(self, limiter: GridChargeLimiter) -> None:
        if limiter in self.limiters:
            self.limiters.remove(limiter)
        if not self.limiters:
            for unsub in self._unsubs:
                unsub()
            self._unsubs.clear()
            if self.hass.data.get(DOMAIN, {}).get(POOL_KEY) is self:
                del self.hass.data[DOMAIN][POOL_KEY]
            async_dispatcher_send(self.hass, SIGNAL_SITE_REFRESH)  # no battery is behind the fuse now
        else:
            self.evaluate()  # what it was given is free again

    def for_loads(
        self, fuses: tuple[float, float, float], margin: float, voltage: float, entities: tuple[str, str, str], now_ts: float
    ) -> tuple[list[Battery], float]:
        """The batteries as they are now, for the flexible loads behind the fuse (coordinator/flexible_fuse.py), and the clock
        their times are on."""
        shared = len(self.limiters) > 1
        return [limiter.battery(fuses, margin, voltage, entities, now_ts, shared) for limiter in self.limiters], self.clock()

    @callback
    def _cars_changed(self) -> None:
        """Cable Juice Planner has new numbers of its cars. Only noted: between two calculations a car may both ask for more and
        begin to draw it, and the share is then the same as before. A limit is not cut for it, so nothing is calculated."""
        try:
            if (site := protected_site(self.hass)) is not None:
                self._note_cars(site, self.clock())
        except Exception:  # noqa: BLE001 - it is called in Cable Juice Planner's own update, and the next calculation notes it too
            _LOGGER.debug("Cable Juice Planner's cars could not be noted", exc_info=True)

    def _note_cars(self, site: dict[str, Any], now: float) -> tuple[list[float] | None, dict[str, list[float]] | None]:
        """Read the cars' share and what each draws, and keep them in the histories. Without a share for a moment (any phase sensor
        that drops out) the last one stays in the history while what each car draws tells the rest: the same cars, given the same
        current. Else the gap is kept, and nothing starts or rises until a reading from after it (share_unshown): a car that was
        stopped and given its current again meanwhile may draw it before its own sensor shows that it stopped."""
        share, draws = cjp_battery_share(self.hass, site["home_battery_priority"]), cjp_cars_draw(self.hass)
        told = None if draws is None or (given := cjp_cars_allocated(self.hass)) is None else (set(draws), given)
        if share is not None:
            self._shared_by, self._shared_at = told, now
        elif told is None or told != self._shared_by:
            self._shared_by = None
        if share is not None or self._shared_by is None:
            _keep(self._shares, now, share, now)
        _keep(self._draws, now, draws, now)
        if share is None and self._shared_by is not None and self._shares and now - self._shared_at <= STALE_SECONDS:
            # what the cars ahead of the batteries waited for is still kept free; what they handed over is not given on
            share = [min(value, 0.0) for value in self._shares[-1][1] or (0.0, 0.0, 0.0)]
        return share, draws

    def _cars_loading(self, now: float) -> bool:
        """Cable Juice Planner is loaded now, so what its cars draw is not known: for at most CARS_LOADING_SECONDS from when it began,
        also when it is tried again and again."""
        self._loading = {entry_id: self._loading.get(entry_id, now) for entry_id in cjp_loading(self.hass)}
        return any(now - since < CARS_LOADING_SECONDS for since in self._loading.values())

    def _cars_unshown(self, draws: dict[str, list[float]] | None, fuses: tuple[float, float, float], ages: list[float | None], now: float) -> list[float]:
        """What the cars began to draw that the phase readings may not show yet: at most the fuse (what they drew before is not known).
        A car that was in the cars' table and is not now draws something nobody knows, never nothing: the share alone tells of it."""
        if self._cars_loading(now):
            return list(fuses)
        each_car = draws is not None and all(car in draws for _at, then in self._draws for car in then or ())
        rises = share_unshown(self._shares, ages, now, each_car)
        if draws is not None:
            rises = [max(rise, drawn) for rise, drawn in zip(rises, cars_unshown(self._draws, ages, now))]
        return [min(rise, fuse) for rise, fuse in zip(rises, fuses)]

    @callback
    def evaluate(self) -> None:
        """Calculate every battery's limit now (see _calculate), then tell the site's entities (coordinator/site.py) that
        there are new numbers to read. They only observe: nothing they do reaches the calculation."""
        self._calculate()
        async_dispatcher_send(self.hass, SIGNAL_SITE_REFRESH)

    def _calculate(self) -> None:
        """Calculate every battery's limit now. Without a site that protects the fuse each shows its charge power. An error
        gives every battery 0 (reason ``error``): a limit that can't be calculated must not stay at its last, maybe higher
        value, and one battery left out would leave its room to the others."""
        limiters = list(self.limiters)
        if not limiters:
            return
        site = protected_site(self.hass)
        if site is None:
            self._draws.clear()  # not followed meanwhile: what the cars drew then is not known
            self._shares.clear()
            self._shared_by = None
            self._loading.clear()
            for limiter in limiters:
                limiter.publish_off()
            return
        try:
            fuses, margin, voltage, entities = _site_values(site)
            now_ts = dt_util.utcnow().timestamp()
            readings, ages = read_phases(self.hass, entities, voltage, now_ts)
            now = self.clock()
            noted, draws = self._note_cars(site, now)
            share = noted or [0.0, 0.0, 0.0]
            shared = len(limiters) > 1
            batteries = [limiter.battery(fuses, margin, voltage, entities, now_ts, shared) for limiter in limiters]
            # what the flexible loads behind the fuse were just given (None: there are none)
            reserved = getattr(self.hass.data.get(DOMAIN, {}).get(LOADS_KEY), "reserved", None)
            results = allocate(batteries, readings, share, now, ages, reserved, self._cars_unshown(draws, fuses, ages, now))
        except Exception:  # noqa: BLE001
            for limiter in limiters:
                limiter.publish_error()
            return
        for limiter, battery, (state, result) in zip(limiters, batteries, results):
            limiter.apply(battery, state, result, share, len(limiters))


class GridChargeLimiter:
    """The limit of one BattMind entry; started by the coordinator, stopped when the entry unloads. Its limit is calculated
    with every other battery's (GridPool)."""

    def __init__(self, hass: HomeAssistant, coordinator: BattMindCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.state = LimitState()
        self._unsubs: list[CALLBACK_TYPE] = []
        self._tracked: tuple[str, ...] = ()
        self._track_unsub: CALLBACK_TYPE | None = None
        self._published: tuple[Any, ...] | None = None
        self._pool: GridPool | None = None
        # the battery's last power number (W), when it was last seen and when it was taken (wall-clock seconds)
        self._last_power: tuple[float, float, float] | None = None
        # its power numbers of the last minutes: when each came (the clock) and the number (W)
        self._powers: list[tuple[float, float]] = []
        self._told_at: float | None = None  # since when the action is grid charging (the clock; None: it is not)
        # the plan check (engine/analysis/plan_check.py): seconds per hour (hour_key, local time) in which BattMind's action was
        # grid charging and the limit was 0 for lack of room (not for a missing measurement or an error), and since when it is so now (local time, None: not now). Only on the event loop;
        # the engine gets a copy in its snapshot (held_seconds)
        self._held: dict[str, float] = {}
        self._held_since: datetime.datetime | None = None

    @property
    def enabled(self) -> bool:
        """A site protects the main fuse (read live: the site can be added, changed or disabled at any time)."""
        return protected_site(self.hass) is not None

    @property
    def clock(self) -> Callable[[], float]:
        """The shared calculation's clock (monotonic seconds; the tests give their own)."""
        return self._pool.clock if self._pool is not None else time.monotonic

    @clock.setter
    def clock(self, value: Callable[[], float]) -> None:
        if self._pool is not None:
            self._pool.clock = value

    @callback
    def start(self) -> CALLBACK_TYPE:
        """Join the batteries behind the fuse, publish the first value and follow the sensors; returns the stop. The timer
        runs also while no site protects the fuse: a site added later counts within CHECK_INTERVAL."""
        self._pool = GridPool.of(self.hass)
        self._pool.add(self)
        self._unsubs.append(async_track_time_interval(self.hass, self._interval, CHECK_INTERVAL))
        self._unsubs.append(async_dispatcher_connect(self.hass, self.coordinator.signal, self._coordinator_update))
        self.evaluate()
        return self.stop

    @callback
    def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._track_unsub is not None:
            self._track_unsub()
            self._track_unsub = None
        self._tracked = ()
        if self._pool is not None:
            pool, self._pool = self._pool, None
            pool.remove(self)

    @callback
    def _interval(self, _now: datetime.datetime) -> None:
        self.evaluate()

    @callback
    def _coordinator_update(self, key: Any) -> None:
        if key == "powerwall_action":
            self.evaluate()

    @callback
    def _sensor_changed(self, _event: Event) -> None:
        self.evaluate()

    def settings(self, fuses: tuple[float, float, float], margin: float, voltage: float) -> FuseSettings:
        """The site's fuse with this battery's phases and powers."""
        config = self.coordinator.config
        grid = config["grid"]
        return FuseSettings(
            fuses=fuses,
            margin=margin,
            voltage=voltage,
            phases=BATTERY_PHASES.get(str(grid["battery_phases"]), BATTERY_PHASES["three"]),
            max_power=float(config["solar"]["powerwall_charging_power_limit"]),
            min_power=float(grid["min_power"] or 0.0),
            discharge_power=float(config["solar"]["powerwall_discharging_power"]),
        )

    def battery(
        self,
        fuses: tuple[float, float, float],
        margin: float,
        voltage: float,
        entities: tuple[str, str, str],
        now_ts: float,
        shared: bool = False,
    ) -> Battery:
        """This battery in the shared calculation; follows the site's phase sensors and its own power from now on. shared:
        other batteries are behind the fuse too; then the power sensor of a battery that charges from the grid with a limit
        of at least its least power (not one that starts or waits at 0) and has no number now (unknown, unavailable or too
        old) counts with its last number of at least 0 W for POWER_HOLD_SECONDS, for the split and for the limits the
        others hold: unknown, they would count all it was given and its discharge on top of a meter that shows what it
        takes, and stop. For starts and raises (its own and the others') the power stays unknown: no new room on an old
        number. Its limit still bounds what it takes. A battery that does not charge from the grid may discharge any moment:
        unknown stays unknown."""
        config = self.coordinator.config
        self._track(entities)
        battery_id = config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"]
        power_state = self.hass.states.get(battery_id) if battery_id else None
        battery_w = battery_charge_watt(power_state, bool(config["home"]["invert_powerwall_watt_flow_entity_id"]), now_ts)
        if sign_doubted(self.coordinator):
            # a discharge would count as a charge: unknown, and so is every number from before it was found
            battery_w, self._last_power = None, None
            self._powers.clear()
        grid_charging = self.coordinator.data.get("powerwall_action") == "grid_charging"
        if not grid_charging:
            self._told_at = None
        elif self._told_at is None:
            self._told_at = self.clock()
        settings = self.settings(fuses, margin, voltage)
        held = False
        if battery_w is not None and power_state is not None:
            # the number, when it was last seen (the hold runs from there) and when it was taken (its age)
            self._last_power = (battery_w, now_ts, _reported(power_state))
            _keep(self._powers, self.clock() - max(now_ts - _reported(power_state), 0.0), battery_w, self.clock())
        elif (
            shared
            and grid_charging
            and self.state.charging
            and (self.state.amps or 0.0) > 0
            and settings.power(self.state.amps or 0.0) >= settings.min_power
            and self._last_power is not None
            and self._last_power[0] >= 0
            and 0 <= now_ts - self._last_power[1] <= POWER_HOLD_SECONDS
        ):
            battery_w, held = self._last_power[0], True
        # how old the number is: a start or a raise counts as taken until the power sensor can show it (allocate)
        age = max(now_ts - self._last_power[2], 0.0) if battery_w is not None and self._last_power is not None else None
        return Battery(
            settings, self.state, battery_w, grid_charging, power_held=held, power_age=age, powers=tuple(self._powers), told_at=self._told_at,
        )

    def _track(self, entities: tuple[str, ...]) -> None:
        """Follow the phase sensors and the battery power (again when the site changed them)."""
        battery = self.coordinator.config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"]
        wanted = tuple(sorted({*entities, battery} - {""}))
        if wanted == self._tracked:
            return
        if self._track_unsub is not None:
            self._track_unsub()
            self._track_unsub = None
        self._tracked = wanted
        if wanted:
            self._track_unsub = async_track_state_change_event(self.hass, list(wanted), self._sensor_changed)

    @callback
    def evaluate(self) -> None:
        """Calculate the limits of every battery behind the fuse now (each publishes its own when it changed)."""
        if self._pool is not None:
            self._pool.evaluate()
        else:  # not started, or stopped: alone
            pool = GridPool(self.hass)
            pool.limiters.append(self)
            pool.evaluate()

    @callback
    def publish_off(self) -> None:
        """No site protects the fuse: the configured charge power."""
        max_power = float(self.coordinator.config["solar"]["powerwall_charging_power_limit"])
        self.state = LimitState()
        self._publish(int(max(max_power, 0.0)), {"reason": "off", "max_power": max_power})
        self._after_publish()

    @callback
    def publish_error(self) -> None:
        if self._published is None or self._published[1] != "error":
            _LOGGER.exception("Grid charge limit could not be calculated, 0 W until it can")
        self.state = LimitState()
        self._publish(0, {"reason": "error"})
        self._after_publish()

    @callback
    def apply(self, battery: Battery, state: LimitState, result: dict[str, Any], share: list[float], batteries: int) -> None:
        """Publish this battery's part of the shared calculation."""
        self.state = state
        settings = battery.settings
        self._publish(result["power"], grid_charging=battery.grid_charging, attributes={
            "reason": result["reason"],
            "source": SOURCE_SITE,
            "phases": [f"L{phase + 1}" for phase in settings.phases],
            "slack": result["slack"],
            "cars_share": [round(value, 1) for value in share],
            "batteries": batteries,
            "max_power": settings.max_power,
            "min_power": settings.min_power,
        })
        self._after_publish()

    def _after_publish(self) -> None:
        try:
            # only a fuse without room (below_minimum, or limited to 0 with a least charging power of 0): a missing measurement
            # or an error is a fault the plan check must still show as not followed
            held = (
                self.enabled
                and self.coordinator.data.get("powerwall_action") == "grid_charging"
                and self.coordinator.data.get(GRID_LIMIT_KEY) == 0
                and (self.coordinator.attributes.get(GRID_LIMIT_KEY) or {}).get("reason") in ("below_minimum", "limited")
            )
            self._note_held(held, self.coordinator._local_now())
        except Exception:  # noqa: BLE001 - only the plan check's information, never holds the limit up
            _LOGGER.exception("Grid charge limit: the held time could not be counted")

    def _note_held(self, held: bool, now: datetime.datetime) -> None:
        """Count the time grid charging was held at 0 (until now) and remember whether it is held from now on."""
        if self._held_since is not None:
            self._credit_held(self._held_since, now)
        self._held_since = now if held else None
        oldest = hour_key(now - datetime.timedelta(hours=HELD_KEEP_HOURS))
        for key in [key for key in self._held if key < oldest]:
            del self._held[key]

    def _credit_held(self, since: datetime.datetime, until: datetime.datetime, into: dict[str, float] | None = None) -> None:
        """Add the time from since to until to its hours (nothing when the clock went back: the end of summer time)."""
        target = self._held if into is None else into
        cursor = since
        while cursor < until:
            start = cursor.replace(minute=0, second=0, microsecond=0)
            end = min(until, start + datetime.timedelta(hours=1))
            target[hour_key(start)] = target.get(hour_key(start), 0.0) + (end - cursor).total_seconds()
            cursor = end

    @property
    def holds_now(self) -> bool:
        """Grid charging is held at 0 by the fuse right now (the action is grid charging, and there is no room for it)."""
        return self._held_since is not None

    def held_seconds(self, now: datetime.datetime) -> dict[str, float]:
        """A copy for the engine's snapshot: the held seconds per hour, a hold that lasts now counted to the end of this
        hour (the hour end runs at minute 59, like the plan check's own count of the actions)."""
        held = dict(self._held)
        if self._held_since is not None:
            hour_end = now.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
            self._credit_held(self._held_since, hour_end, held)
        return held

    @callback
    def _publish(self, power: int, attributes: dict[str, Any], grid_charging: bool = True) -> None:
        """The sensor is written when the power, the reason or the source changed. Outside grid charging the power follows
        the house's consumption: there a rise is written only when it is PUBLISH_STEP_W or more (nothing follows it then).
        A fall is always written: the sensor never shows more room than there is."""
        key = (power, attributes.get("reason"), attributes.get("source"), tuple(attributes.get("phases") or ()))
        if (
            not grid_charging
            and self._published is not None
            and key[1:] == self._published[1:]
            and self._published[0] < power < self._published[0] + PUBLISH_STEP_W
        ):
            return
        self.coordinator.data[GRID_LIMIT_KEY] = power
        self.coordinator.attributes[GRID_LIMIT_KEY] = attributes
        if key == self._published:
            return
        if self._published is not None and key[1:] != self._published[1:]:
            _LOGGER.debug("Grid charge limit: %s W (%s)", power, attributes.get("reason"))
        self._published = key
        async_dispatcher_send(self.hass, self.coordinator.signal, GRID_LIMIT_KEY)
