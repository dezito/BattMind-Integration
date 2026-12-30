"""Event loop side of the flexible loads under the main fuse (the decisions are utils/flexible_fuse.py).

Only for the loads whose option ``fuse_limit`` is on. The first of them makes the pool (hass.data, LOADS_KEY), the last one
drops it: without any, nothing here runs and the batteries' calculation is as before. The pool reads the main fuse entry
(utils/site.py) and its phase sensors with the batteries' own rule (``read_phases``), what the batteries take and were given
(``GridPool.for_loads``) and Cable Juice Planner's cars through its site's existing methods (utils/cjp.py, None with an older
one or none). It decides at every report of a phase sensor, at every change of a load, and every CHECK_INTERVAL.

What is decided only switches the load's binary sensor (``LoadFuse.allows``). The plan is not touched. While the main fuse is
not protected (no entry, disabled, its switch off) or a load lacks its power or its phases, the load follows its plan alone
(status ``inactive``, with the reason). ``reserved`` is what the batteries' starts and raises leave free (GridPool).
"""
from __future__ import annotations

import datetime
import logging
import math
import time
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, SIGNAL_SITE_UPDATE
from ..utils import flexible_fuse as rules
from ..utils.cjp import cjp_battery_share, cjp_cars_unknown, cjp_house_current, cjp_site_runs
from ..utils.flexible_fuse import Demand, FuseRules, Supply
from ..utils.flexible_options import flexible_fuse_phases, flexible_power
from ..utils.grid_limit import DEADBAND_AMPS, SETTLE_SECONDS, batteries_draw, batteries_giving, batteries_unseen, batteries_unsure
from ..utils.site import protected_site, site_options
from .grid_limit import CHECK_INTERVAL, LOADS_KEY, POOL_KEY, _site_values, read_phases

if TYPE_CHECKING:
    from .flexible import BattMindFlexibleLoad

_LOGGER = logging.getLogger(__name__)

# held back for less than this in a window is not told as a delay (a start may wait STABLE_SECONDS, a reading and another load)
HELD_SHOWN_SECONDS = 2 * rules.STABLE_SECONDS
# the automation and the device follow Run now, and a running entity shows it, within this time
OFF_SHOWN_SECONDS = SETTLE_SECONDS


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


class LoadFuse:
    """A load's part: its options, what was decided for it, and how long it was kept off in this window."""

    def __init__(self, options: dict[str, Any]) -> None:
        self.power_kw = flexible_power(options)
        self.phases = flexible_fuse_phases(options)
        self.pausable = options.get("fuse_pause") is not False
        self.status = rules.STATUS_INACTIVE
        self.reason: str | None = None
        self.since: datetime.datetime | None = None  # UTC, when the status began
        self.paused_at: datetime.datetime | None = None  # UTC
        self.needed: float | None = None  # A per phase a start needs
        self.held_seconds = 0.0
        self.missed_hours: float | None = None
        self.due = False
        self.new = True  # not judged yet: a load that already ran before the protection counts as running, a new one does not
        self.ended = False  # its running entity said off while it was let run: the run is over, not held (taken by the load)
        self.changed = False  # the status changed and the load has not taken it over yet

    @property
    def allows(self) -> bool:
        """The binary sensor may be on."""
        return self.status in (rules.STATUS_INACTIVE, rules.STATUS_RUNNING)

    @property
    def holding(self) -> bool:
        """The plan says run, the fuse says not now."""
        return self.status in (rules.STATUS_WAITING, rules.STATUS_PAUSED)

    def retry_at(self) -> datetime.datetime | None:
        """When the minimum pause ends."""
        if self.status != rules.STATUS_PAUSED or self.paused_at is None:
            return None
        return self.paused_at + datetime.timedelta(seconds=rules.MIN_PAUSE_SECONDS)

    def window_ended(self, need_seconds: float | None) -> None:
        """A new window: what the last one lacks because the load was kept off, and the count starts again."""
        held = self.held_seconds
        missed = min(held, need_seconds or 0.0)
        self.missed_hours = round(missed / 3600, 2) if held >= HELD_SHOWN_SECONDS and missed >= HELD_SHOWN_SECONDS else None
        self.held_seconds = 0.0

    def data(self) -> dict[str, Any]:
        """What the load stores."""
        return {
            "paused_at": None if self.paused_at is None else self.paused_at.isoformat(),
            "paused": self.status == rules.STATUS_PAUSED,
            "reason": self.reason,
            "held_seconds": round(self.held_seconds, 1),
            "missed_hours": self.missed_hours,
        }

    def restore(self, data: Any, same_window: bool, now: datetime.datetime) -> None:
        """What was stored. A pause goes on for the rest of its minimum; anything unreadable is left out."""
        if not isinstance(data, dict):
            return
        missed, held = _finite(data.get("missed_hours")), _finite(data.get("held_seconds"))
        if same_window:
            self.missed_hours = missed if missed is not None and missed > 0 else None
            self.held_seconds = max(held or 0.0, 0.0)
        paused_at = dt_util.parse_datetime(data["paused_at"]) if isinstance(data.get("paused_at"), str) else None
        if data.get("paused") is True and paused_at is not None and paused_at.tzinfo is not None:
            if 0 <= (now - paused_at).total_seconds() < rules.MIN_PAUSE_SECONDS:
                self.paused_at = dt_util.as_utc(paused_at)
                self.reason = data["reason"] if data.get("reason") in rules.FUSE_REASONS else rules.REASON_OVERLOAD


class FlexibleFusePool:
    """Every flexible load that opted in, decided together."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.loads: list[BattMindFlexibleLoad] = []
        self.rules = FuseRules()
        # what the batteries' starts and raises leave free per phase (A); None: the fuse is not protected or no load counts
        self.reserved: list[float] | None = None
        # monotonic seconds (looked up at every call; tests give their own)
        self.clock: Callable[[], float] = lambda: time.monotonic()
        self._unsubs: list[CALLBACK_TYPE] = []
        self._track_unsub: CALLBACK_TYPE | None = None
        self._tracked: tuple[str, ...] = ()
        self._busy = False
        self._failed = False
        # the grid-available sensor's last explicit state, as the main fuse's own sensors read it (coordinator/site.py)
        self._grid_off = False
        self._grid_entity = ""
        # what the batteries and the cars draw per phase by their own sensors (A), and since when it stands still (clock)
        self._others: list[float | None] = [None, None, None]
        self._moved: list[float] = [-math.inf, -math.inf, -math.inf]

    @staticmethod
    def of(hass: HomeAssistant) -> FlexibleFusePool:
        data = hass.data.setdefault(DOMAIN, {})
        if (pool := data.get(LOADS_KEY)) is None:
            pool = data[LOADS_KEY] = FlexibleFusePool(hass)
        return pool

    # ------------------------------------------------------------------ #
    # The loads
    # ------------------------------------------------------------------ #

    @callback
    def add(self, load: BattMindFlexibleLoad) -> None:
        if load not in self.loads:
            self.loads.append(load)
        if not self._unsubs:
            self._unsubs.append(async_track_time_interval(self.hass, self._interval, CHECK_INTERVAL))
            self._unsubs.append(async_dispatcher_connect(self.hass, SIGNAL_SITE_UPDATE, self._site_changed))

    @callback
    def remove(self, load: BattMindFlexibleLoad) -> None:
        if load not in self.loads:
            return
        self.loads.remove(load)
        self.rules.forget(load.entry.entry_id)
        if self.loads:
            self.evaluate()
            return
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._track(())
        self.reserved = None
        if self.hass.data.get(DOMAIN, {}).get(LOADS_KEY) is self:
            del self.hass.data[DOMAIN][LOADS_KEY]
        self._tell_batteries()

    # ------------------------------------------------------------------ #
    # Events
    # ------------------------------------------------------------------ #

    @callback
    def _interval(self, _now: datetime.datetime) -> None:
        self.evaluate()

    @callback
    def _site_changed(self) -> None:
        self.evaluate()

    @callback
    def _sensor_changed(self, _event: Event) -> None:
        self.evaluate()

    def _track(self, entities: tuple[str, ...]) -> None:
        wanted = tuple(sorted({entity for entity in entities if entity}))
        if wanted == self._tracked:
            return
        if self._track_unsub is not None:
            self._track_unsub()
            self._track_unsub = None
        self._tracked = wanted
        if wanted:
            self._track_unsub = async_track_state_change_event(self.hass, list(wanted), self._sensor_changed)

    def _tell_batteries(self) -> None:
        if (batteries := self.hass.data.get(DOMAIN, {}).get(POOL_KEY)) is not None:
            batteries.evaluate()

    # ------------------------------------------------------------------ #
    # The decision
    # ------------------------------------------------------------------ #

    @callback
    def evaluate(self, source: BattMindFlexibleLoad | None = None) -> None:
        """Decide for every load now. The loads that changed follow it at once; `source` is the load that asks while it follows
        its own plan, and takes its change itself."""
        if self._busy:
            return
        self._busy = True
        try:
            before = self.reserved
            changed = self._decide()
            if self.reserved != before:
                self._tell_batteries()
            for load in changed:
                if load is not source:
                    load.fuse_changed()
        finally:
            self._busy = False

    def _decide(self) -> list[BattMindFlexibleLoad]:
        utc = dt_util.utcnow()
        now = self.clock()
        site = protected_site(self.hass)
        if site is None:
            self._track(())
            self.rules = FuseRules()
            self.reserved = None
            reason = rules.REASON_NO_MAIN_FUSE if site_options(self.hass) is None else rules.REASON_PROTECTION_OFF
            return [load for load in list(self.loads) if self._set(load, rules.STATUS_INACTIVE, reason, utc)]
        changed = []
        active = []
        for load in list(self.loads):
            fuse = load.fuse
            if fuse.power_kw is None or fuse.phases is None:
                if self._set(load, rules.STATUS_INACTIVE, rules.REASON_NOT_SET_UP, utc):
                    changed.append(load)
                continue
            active.append(load)
        demands: list[Demand] = []
        supply = None
        try:
            fuses, margin, voltage, entities = _site_values(site)
            supply = self._supply(site, fuses, margin, voltage, entities, utc.timestamp(), now)
            demands = [self._demand(load, supply, voltage, utc, now) for load in active]
            self.rules.step(demands, supply, now)
            self._failed = False
        except Exception:  # noqa: BLE001 - nothing starts on numbers that can't be read, and what may be paused is paused
            if not self._failed:
                _LOGGER.exception("The flexible loads could not be checked against the main fuse: they wait until they can")
            self._failed = True
            demands = [
                Demand(load.entry.entry_id, load.fuse.phases or (), 0.0, load.fuse.needed or 0.0, load.fuse.pausable, load.fuse_due(utc))
                for load in active
            ]
            self.rules.fail(demands, now)
        self.reserved = self.rules.reserved(demands, supply, now) if active else None
        for load in active:
            state = self.rules.states[load.entry.entry_id]
            if state.ended:
                state.ended, load.fuse.ended = False, True
            if self._set(load, state.status, state.reason, utc):
                changed.append(load)
        return changed

    @staticmethod
    def _already_on(load: BattMindFlexibleLoad, known: rules.LoadState | None, supply: Supply, utc: datetime.datetime) -> bool:
        """The load, due now, is on already: it goes on without needing room. Only when its running entity says so, and not from before
        Run now went off. Any other load
        may be off by now (a power cut, a restart, a battery without a plan) and starts like the rest: its automation would turn it
        on, and one that may not be paused is never stopped again."""
        if known is not None and known.status == rules.STATUS_RUNNING:
            return False  # (nothing to take over)
        fuse = load.fuse
        if load.running_entity_on() is not True or not load.on_is_proof():
            return False
        if known is None and not fuse.new:  # it followed its plan alone until now
            return load.not_seen_off()
        if not fuse.pausable:
            return True
        # one that may be paused goes on over a restart only when its phases are measured and not too full
        return (
            fuse.new and load.restored_lock(utc) and supply.blind(fuse.phases) is None and not supply.old(fuse.phases)
            and all((supply.readings[phase] or 0.0) <= supply.limit(phase) for phase in fuse.phases)
        )

    def _demand(self, load: BattMindFlexibleLoad, supply: Supply, voltage: float, utc: datetime.datetime, now: float) -> Demand:
        """The load now; one that is not known to the rules yet takes its place in them."""
        fuse = load.fuse
        key = load.entry.entry_id
        amps = rules.load_amps(fuse.power_kw, fuse.phases, voltage)  # type: ignore[arg-type]
        fuse.needed = rules.start_amps(amps)
        due = load.fuse_due(utc)
        known = self.rules.states.get(key)
        if known is None and fuse.new and fuse.paused_at is not None:
            self.rules.restore_pause(key, now - (utc - fuse.paused_at).total_seconds(), fuse.reason)
        elif due and self._already_on(load, known, supply, utc):
            since = load.on_since()
            self.rules.adopt(key, now if since is None else now - max((utc - since).total_seconds(), 0.0))
        fuse.new = False
        off = load.running_entity_on() is False
        return Demand(key, fuse.phases, amps, fuse.needed, fuse.pausable, due, load.spare_seconds(utc), off)  # type: ignore[arg-type]

    def _supply(
        self, site: dict[str, Any], fuses: tuple[float, float, float], margin: float, voltage: float, entities: tuple[str, str, str],
        now_ts: float, now: float,
    ) -> Supply:
        grid_entity = str(site["grid_available_entity_id"] or "").strip()
        self._track((*entities, grid_entity))
        self._read_grid(grid_entity)
        readings, ages = read_phases(self.hass, entities, voltage, now_ts)
        pool = self.hass.data.get(DOMAIN, {}).get(POOL_KEY)
        batteries, their_now = pool.for_loads(fuses, margin, voltage, entities, now_ts) if pool is not None else ([], now)
        draw = batteries_draw(batteries)
        unsure = batteries_unsure(batteries, ages, their_now)
        # what the cars still want to take (every car ahead of the loads), and what they draw now
        cars_run = cjp_site_runs(self.hass)
        ahead = [max(-value, 0.0) for value in cjp_battery_share(self.hass, "cars_first") or [0.0, 0.0, 0.0]]
        house = cjp_house_current(self.hass)
        if house is not None:
            cars = [0.0 if reading is None else max(reading - own, 0.0) for reading, own in zip(readings, house)]
        else:
            cars = [max(value, 0.0) for value in cjp_battery_share(self.hass, "battery_first") or [0.0, 0.0, 0.0]]
        use: list[float | None] = []
        for phase in range(3):
            reading, battery, age = readings[phase], draw[phase], ages[phase]
            others = None if battery is None or (cars_run and house is None) else battery + (cars[phase] if cars_run else 0.0)
            still = self._stand_still(phase, others, age, now) if batteries or cars_run else True
            told_apart = still and unsure[phase] < math.inf and ahead[phase] <= DEADBAND_AMPS
            use.append(reading - others if told_apart and reading is not None and others is not None else None)
        return Supply(
            fuses=fuses,
            margin=margin,
            readings=readings,
            ages=self._start_ages(entities, readings, ages),
            use=use,
            unsure=[battery + car for battery, car in zip(unsure, ahead)],
            with_cars=cars_run,
            cars_run=cars_run,
            cars_unknown=cjp_cars_unknown(self.hass),
            cars_unseen=ahead,
            unseen=[battery + car for battery, car in zip(batteries_unseen(batteries, ages, their_now), ahead)],
            batteries=batteries_giving(batteries),
            cars=cars,
            islanded=self._grid_off,
        )

    def _stand_still(self, phase: int, others: float | None, age: float | None, now: float) -> bool:
        """What the batteries and the cars draw by their own sensors has not moved until SETTLE_SECONDS before the phase's reading
        was taken: the two then tell of the same moment. In between, the difference of them is not the house's use."""
        before = self._others[phase]
        if others is None or before is None or abs(others - before) > DEADBAND_AMPS:
            self._others[phase], self._moved[phase] = others, now
        return others is not None and age is not None and now - age >= self._moved[phase] + SETTLE_SECONDS

    def _start_ages(
        self, entities: tuple[str, str, str], readings: list[float | None], reported: list[float | None]
    ) -> list[float | None]:
        """How old each reading is for a start. Some integrations report a value only when it changes, so a phase that stands
        still looks old: while another of the chosen phase sensors of the same device reports a number, the meter is alive. One
        that just became unavailable reported too, but that is no sign of life."""
        ages = [None if reading is None else age for reading, age in zip(readings, reported)]
        if all(age is None or age <= rules.START_AGE_SECONDS for age in ages):
            return ages
        registry = er.async_get(self.hass)
        entries = [registry.async_get(entity_id) if entity_id else None for entity_id in entities]
        devices = [None if entry is None else entry.device_id for entry in entries]
        return [
            age if age is None or device is None else min(other for other, its in zip(ages, devices) if other is not None and its == device)
            for age, device in zip(ages, devices)
        ]

    def _read_grid(self, entity_id: str) -> None:
        """Only an explicit on or off counts (an inverter integration often goes unavailable during the very outage)."""
        if entity_id != self._grid_entity:
            self._grid_entity = entity_id
            self._grid_off = False
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is not None and state.state in ("on", "off"):
            self._grid_off = state.state == "off"

    @staticmethod
    def _set(load: BattMindFlexibleLoad, status: str, reason: str | None, utc: datetime.datetime) -> bool:
        """Take the decision over; True when it is another one. The run time is counted up to now first."""
        fuse = load.fuse
        fuse.new = False
        if (fuse.status, fuse.reason) == (status, reason) and fuse.since is not None:
            return False
        load.fuse_count(utc)
        if status != fuse.status or fuse.since is None:
            fuse.since = utc
            fuse.changed = True
            if status == rules.STATUS_PAUSED and fuse.paused_at is None:
                fuse.paused_at = utc
            elif status not in (rules.STATUS_PAUSED, rules.STATUS_READY):
                fuse.paused_at = None
        fuse.status, fuse.reason = status, reason
        return True
