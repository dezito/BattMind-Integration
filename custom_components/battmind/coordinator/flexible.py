"""Event loop side of a flexible load entry (``entry.runtime_data``): when the load should run, published as a binary sensor that
the user's own automation follows. BattMind never switches the load.

The plan itself is pure (``utils/flexible.py``, ``plan_flexible()``) and CPU heavy on a fine price grid, so it always runs in the
executor, one calculation at a time (a request while one runs gives exactly one more afterwards). Everything else here is light
work on the event loop:

* Prices: only the REAL buy prices of the battery entry named in the options (``CombinedPriceProvider.get_buy_real_prices()``,
  already on the common price interval; never a forecast or a price from the price history), with the refund taken off like
  ``Pricing.buy_value()``. The battery entry is looked up on every calculation (a reload makes a new coordinator); a battery
  that is missing, not loaded or without a price provider gives no plan, with a reason: never a favourable default. The price
  dicts are replaced, never changed, by the battery's worker thread, so each is read once and only that object is used.
* Window: the instance is kept in real time (``utils.flexible.window_instance()``/``real_time()``: an edge in the repeated
  autumn hour is its first moment, one in the missing spring hour the jump) and passed to the planner; a new one begins only
  when the current one has really ended, so the wall clock going back never returns to an instance that is over.
* Run time: in real time through UTC, only inside the window, never backwards. 'Running' is the chosen entity being on, else the
  entry's own binary sensor being on. The counters belong to one window instance and start again when the window changes; they
  are kept in the store ``battmind.<entry_id>.flexible`` (written at once at a start, a stop and a new window, at least every
  SAVE_DELAY while a block runs, and when Home Assistant stops). After a restart the counters come back only for the same window
  instance, and a block that was running only when the gap is at most RESTORE_MAX_GAP (the gap itself is not counted as run
  time); the binary sensor's own state is never restored. The counters are restored before the entities are added, so their
  first state is the restored one; a restored block is held (its time not counted) until it is seen running.
* No plan for a while (the battery missing, not loaded yet or reloading, no price provider, a failed calculation): the planner is
  still asked, with no price at all and the run state, so a running block keeps its min run lock and nothing else runs (never a
  guess). The binary sensor is off then, but for that lock; `reason` says why there is no plan. A running block is held, not
  ended: it is not counted as a stop and its start is not used again, until a plan is made again or HOLD_MAX_GAP has passed
  since the last plan (after a restart: RESTORE_MAX_GAP after the counters were saved, and never past a hold that was going on
  then). While held and off (the lock over) its time is not run time, and the load really stopped: when it runs again it is
  still the same block (no new start) but gets a new min run lock from then. An OFF of the running entity is a real stop, never
  held. A running entity that is unknown or unavailable keeps the block for at most HOLD_MAX_GAP (its time not counted, its
  lock kept); after that it counts as stopped at the time it was last known.
* Recalculation: after every job of the battery (its update signal), when the battery entry changes state, at a run edge or the
  end of the window, when the running entity changes, when the UTC offset changes (daylight saving: nothing is followed until
  the plan is made again), and every REFRESH_INTERVAL. A plan made for a run state that changed while it was made is made
  again. Timers follow real time: a wall-clock edge of the repeated autumn hour is the first of its two UTC times still to come.
* Main fuse (only with the option ``fuse_limit``, `fuse` is None without it): a run that is due is on only while the pool of the
  loads behind the main fuse allows it (coordinator/flexible_fuse.py). The plan does not know it: `is_on_at()` is what is
  planned, `is_on()` what the binary sensor shows. A block that the fuse pauses is held like one without a plan (PAUSE_OFF): its
  time does not count, it is not ended and no new start is used; when it goes on it gets a new min run lock. With a running
  entity the same holds for an OFF while the fuse keeps the load off and for HOLD_MAX_GAP after it (the user's automation
  turned it off because the binary sensor went off, and needs a moment to turn it on again).
"""
from __future__ import annotations

import asyncio
import datetime
import functools
import logging
import math
from typing import Any

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_OFF, STATE_ON
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_ENTITY_PREFIX, DOMAIN, FLEXIBLE_DEFAULTS, SIGNAL_FLEXIBLE_OVERVIEW, SIGNAL_FLEXIBLE_UPDATE, SIGNAL_UPDATE, is_battery_entry,
)
from ..prices.currency import price_currency_of
from ..prices.intervals import naive_timestamp, price_grid_minutes
from ..utils.flexible import (
    STATUS_INSUFFICIENT,
    STATUS_INVALID,
    STATUS_NO_PRICES,
    STATUS_PAUSED,
    STATUS_PRICES_PENDING,
    STATUS_WAITING,
    FlexiblePlan,
    PriceSlot,
    RunState,
    offset_change,
    plan_flexible,
    real_time,
    window_instance,
)
from ..utils.flexible_fuse import plan_held, slots_from_now
from ..utils.flexible_options import flexible_fuse, flexible_power, flexible_settings
from ..utils.flexible_power import planned_figures
from .flexible_fuse import HELD_SHOWN_SECONDS, OFF_SHOWN_SECONDS, FlexibleFusePool, LoadFuse

_LOGGER = logging.getLogger(__name__)
_UTC = datetime.timezone.utc

STORE_VERSION = 1
# the plan is made again at least this often (a battery that stopped publishing, a price that became known)
REFRESH_INTERVAL = datetime.timedelta(minutes=5)
# a block that was running when Home Assistant stopped goes on after a restart only when it was saved at most this long ago
RESTORE_MAX_GAP = datetime.timedelta(minutes=10)
# a running block is held (not ended, not started again) at most this long while there is no plan, or while the running entity
# is unknown or unavailable (a short Wi-Fi drop, or a restart before its integration is loaded)
HOLD_MAX_GAP = datetime.timedelta(minutes=10)
# while a block runs its counters are written at least this often, in seconds (a start, a stop and a new window at once)
SAVE_DELAY = 60
# why a running block is held (stored)
PAUSE_OFF = "off"  # no plan, and the binary sensor off (the lock over): the load really stopped, a run after it gets a new lock
PAUSE_UNKNOWN = "unknown"  # the running entity unknown or unavailable: it may have run on
PAUSE_RESTORED = "restored"  # restored after a restart, not seen running yet
# every job of a battery publishes this key last of all (coordinator._async_publish): one recalculation per job
BATTERY_JOB_KEY = "current_charging_rule"


def _utcnow() -> datetime.datetime:
    """The clock (tests replace it)."""
    return dt_util.utcnow()


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.flexible"


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, STORE_VERSION, store_key(entry_id), private=True, atomic_writes=True)


async def async_remove_flexible_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the store of a flexible load entry that was removed."""
    await _store(hass, entry_id).async_remove()


def _parse_utc(value: Any) -> datetime.datetime | None:
    moment = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if moment is None or moment.tzinfo is None:
        return None
    return moment.astimezone(_UTC)


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


class BattMindFlexibleLoad:
    """The runtime object of a flexible load entry. Made when the entry is set up, stopped when it unloads."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.prefix: str = entry.data.get(CONF_ENTITY_PREFIX, "")
        self.options: dict[str, Any] = {**FLEXIBLE_DEFAULTS, **entry.options}
        self.settings = flexible_settings(self.options)
        # the power in kW of the load, None without a valid one (then no planned cost or energy is shown)
        self.power_kw: float | None = flexible_power(self.options)
        # the price slots the shown plan was made from (the cost of its runs is counted on these, see planned_remaining())
        self._plan_slots: list[PriceSlot] = []
        self._figures_plan: FlexiblePlan | None = None  # the plan that the cached figures belong to
        self._figures_minute: datetime.datetime | None = None  # the minute of the cached figures
        self._figures: tuple[float | None, float | None] = (None, None)
        self.battery_entry_id = str(self.options.get("battery_entry_id") or "")
        self.running_entity_id = str(self.options.get("running_entity_id") or "")
        self.tz = dt_util.get_default_time_zone()
        # the plan of the window instance, or None with the reason there is none
        self.plan: FlexiblePlan | None = None
        self.reason: str | None = "starting"
        # the planning switch (FLEXIBLE_PLANNING_KEY): off pauses the load; kept in the store, on when the store has none
        self.planning = True
        # counts every change of the planning switch: a calculation made before a change is never used (_calculate())
        self._generation = 0
        # the run state of the window instance [window_start, window_end) (naive local); the times of a block are UTC
        self.window_start: datetime.datetime | None = None
        self.window_end: datetime.datetime | None = None
        # the same instance in real time (UTC, utils.flexible.real_time()): it is kept and changed by these, never by the wall
        # clock (which goes back in the autumn)
        self._real_start: datetime.datetime | None = None
        self._real_end: datetime.datetime | None = None
        self.done_seconds = 0.0
        self.starts_used = 0
        self.running = False
        self.running_since: datetime.datetime | None = None
        # a running block that is held (see the module): its time is not counted while this is True; _pause_kind says why
        # (PAUSE_OFF: seen off, the load really stopped; PAUSE_UNKNOWN: the running entity unknown; PAUSE_RESTORED: restored,
        # not seen running yet)
        self.paused = False
        self._pause_kind: str | None = None
        self._hold_until: datetime.datetime | None = None  # UTC; the no plan hold ends then
        self._unknown_since: datetime.datetime | None = None  # UTC; the running entity unknown since then
        # the main fuse's part, only for a load that opted in; until when a paused block may wait for its running entity to turn on
        self.fuse: LoadFuse | None = LoadFuse(self.options) if flexible_fuse(self.options) else None
        self._fuse_pool: FlexibleFusePool | None = None
        self._resume_until: datetime.datetime | None = None
        # when Run now last went off (None: not since the run began, over a restart too), and when the running entity's state came
        # back after it was gone or Home Assistant started: what it says then may be old (on_is_proof())
        self._run_now = False
        self._off_since: datetime.datetime | None = None
        self._entity_back: datetime.datetime | None = None
        self._real_plan = False  # the plan shown is the planner's on real prices (not the one without prices)
        self._plan_offset: datetime.timedelta | None = None  # the UTC offset when the plan shown was made
        self._block_counted = False
        self._last: datetime.datetime | None = None
        self._store = _store(hass, entry.entry_id)
        self._unsubs: list[CALLBACK_TYPE] = []
        self._ha_stop_unsub: CALLBACK_TYPE | None = None
        self._save_unsub: CALLBACK_TYPE | None = None
        self._edge_unsub: CALLBACK_TYPE | None = None
        self._task: asyncio.Task | None = None
        self._dirty = False
        self._stopped = False
        self._chain = 0
        self.calculations = 0

    @property
    def signal(self) -> str:
        return SIGNAL_FLEXIBLE_UPDATE.format(entry_id=self.entry.entry_id)

    # ------------------------------------------------------------------ #
    # Time
    # ------------------------------------------------------------------ #

    def _local(self, moment: datetime.datetime) -> datetime.datetime:
        return moment.astimezone(self.tz).replace(tzinfo=None, fold=0)  # a wall-clock time (the pass is not kept)

    def _utc(self, local: datetime.datetime) -> datetime.datetime:
        """A naive local time (a window edge) as UTC: the first of a repeated autumn time, the jump for a missing spring time
        (utils.flexible.real_time())."""
        return real_time(local, self.tz)

    def _utc_after(self, local: datetime.datetime, now: datetime.datetime) -> datetime.datetime:
        """A naive local edge as UTC for a timer: a wall-clock time of the repeated autumn hour has two UTC times, and the first
        that is still after `now` is taken (so a timer set in the second pass is not in the past). Any other time is _utc()."""
        first = self._utc(local)
        second = local.replace(tzinfo=self.tz, fold=1).astimezone(_UTC)
        if second == first or self._local(second) != local or self._local(first) != local:
            return first  # not repeated (the missing spring hour has two different UTC times too, but neither is this wall time)
        return first if first > now else second

    def _end_after(self, start: datetime.datetime, end: datetime.datetime, now: datetime.datetime) -> datetime.datetime:
        """The real moment of the end of a run [start, end) (naive local times) after `now`. An autumn change of the wall clock going
        back ends the run at once when the run is on just before the change and the wall-clock time right after it lies outside the
        run: the first pass ends there, and the plan is made again at the change (_tick). Otherwise _utc_after()."""
        real = self._utc_after(end, now)
        change = self._offset_change(now, real)
        if change is None or change.astimezone(self.tz).utcoffset() > now.astimezone(self.tz).utcoffset():
            return real  # no change, or the wall clock goes forward (spring: the wall-clock time after the jump is right)
        before = self._local(change - datetime.timedelta(microseconds=1))
        after = self._local(change)
        if start <= before < end and not start <= after < end:
            return change
        return real

    def _edge_for(self, local: datetime.datetime, now: datetime.datetime) -> datetime.datetime:
        """A next edge of the plan as UTC: the end of a run goes by _end_after(), every other edge (a start) by _utc_after()."""
        for start, end in (self.plan.runs if self.plan is not None else ()):
            if end == local:
                return self._end_after(start, end, now)
        return self._utc_after(local, now)

    def _offset_change(self, now: datetime.datetime, until: datetime.datetime) -> datetime.datetime | None:
        """The first change of the UTC offset after `now`, up to `until` (a daylight saving change), else None. In the autumn the
        wall clock goes back an hour then: a run of the repeated hour can end there without a wall-clock edge."""
        return offset_change(now, until, self.tz)

    def now_local(self) -> datetime.datetime:
        return self._local(_utcnow())

    def iso(self, local: datetime.datetime | None) -> str | None:
        """A window edge or another wall-clock time with its real offset (_utc())."""
        return None if local is None else self._utc(local).astimezone(self.tz).isoformat(timespec="minutes")

    def runs_real(self) -> list[tuple[datetime.datetime, datetime.datetime]]:
        """The planned runs as aware local times with the offset of the pass they really lie in: the running block starts when
        it started (clipped to the window), every later edge is the first moment of its wall-clock time from now on and after
        the edge before it (in the repeated autumn hour that picks the pass still to come)."""
        plan = self.plan
        if plan is None:
            return []
        now = _utcnow()
        local = self._local(now)
        floor = now
        result = []
        for index, (start, end) in enumerate(plan.runs):
            pair = []
            for position, edge in enumerate((start, end)):
                if index == position == 0 and edge <= local and self.running and self.running_since is not None:
                    real = min(max(self.running_since, self._real_start or self.running_since), now)
                else:
                    if position:
                        real = self._end_after(start, edge, floor - datetime.timedelta(microseconds=1))
                    else:
                        real = self._utc_after(edge, floor - datetime.timedelta(microseconds=1))
                    floor = max(floor, real)
                pair.append(real.astimezone(self.tz))
            result.append((pair[0], pair[1]))
        return result

    def runs_iso(self) -> list[list[str]]:
        return [[start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes")] for start, end in self.runs_real()]

    def upcoming(self, local: datetime.datetime | None) -> datetime.datetime | None:
        """A wall-clock time still to come (a next start or change) as an aware local time: the repeated autumn hour gets the
        offset of the pass that is still to come."""
        return None if local is None else self._edge_for(local, _utcnow()).astimezone(self.tz)

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def async_restore(self) -> None:
        """Restore the counters, before the entities are added (their first state is then the restored one): a restored running
        block shows its min run lock at once, before the battery has prices."""
        now = _utcnow()
        await self._restore(now)
        if self.running:
            self.plan = self._placeholder(now)
            self._plan_offset = now.astimezone(self.tz).utcoffset()
        if self.fuse is not None:  # judged before the entities are added: their first state never ignores the fuse
            if not self._run_now:  # it was off when it was stored, or nobody knows
                self._off_since = now
            if self.hass.state is not CoreState.running and self.running_entity_on() is not None:
                self._entity_back = self._entity_reported()
            self._fuse_pool = FlexibleFusePool.of(self.hass)
            self._fuse_pool.add(self)
            self.entry.async_on_unload(self._leave_fuse)  # also when the setup fails later on
            self._fuse_pool.evaluate(self)
            self._note_run_now(now)

    async def async_start(self) -> None:
        """Follow the battery, the running entity and the clock, and make the first plan (after async_restore())."""
        self._unsubs.append(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE.format(entry_id=self.battery_entry_id), self._battery_published)
        )
        self._unsubs.append(async_dispatcher_connect(self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._entry_changed))
        self._unsubs.append(async_track_time_interval(self.hass, self._interval, REFRESH_INTERVAL))
        if self.running_entity_id:
            self._unsubs.append(async_track_state_change_event(self.hass, [self.running_entity_id], self._running_changed))
        # Home Assistant stopping does not unload the entries: the counters are written then (a restart is judged by saved_at)
        self._ha_stop_unsub = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_ha_stop)
        self.request()

    async def async_stop(self) -> None:
        """Stop the timers and the calculation, and write the counters."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._ha_stop_unsub is not None:
            self._ha_stop_unsub()
            self._ha_stop_unsub = None
        self._cancel_save_timer()
        self._cancel_edge()
        self._leave_fuse()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        await self._async_save_now()
        async_dispatcher_send(self.hass, SIGNAL_FLEXIBLE_OVERVIEW.format(entry_id=self.battery_entry_id))

    async def _on_ha_stop(self, _event: Event) -> None:
        self._ha_stop_unsub = None  # fired: a listener once is gone by itself
        await self._async_save_now()

    # ------------------------------------------------------------------ #
    # Store
    # ------------------------------------------------------------------ #

    @callback
    def _data(self) -> dict[str, Any]:
        """What is stored (UTC times); the run time is counted up to now first."""
        now = _utcnow()
        self._account(now)
        running = self.running and self.running_since is not None
        return {
            **({} if self.fuse is None else {"fuse": {**self.fuse.data(), "on": self.is_on(now)}}),
            "window_start": None if self._real_start is None else self._real_start.isoformat(),
            "done_seconds": round(self.done_seconds, 1),
            "starts_used": self.starts_used,
            "planning": self.planning,
            "running_since": self.running_since.isoformat() if running else None,
            "block_counted": self._block_counted if running else None,
            # a held block (see the module): why, and until when the hold lasts (a restart never makes it longer)
            "paused": self._pause_kind if running and self.paused else None,
            "hold_until": None if not running or self._hold_until is None else self._hold_until.isoformat(),
            "saved_at": now.isoformat(),
        }

    @callback
    def _save(self, at_once: bool) -> None:
        """Write a start, a stop or a new window at once; while a block runs, at most SAVE_DELAY later in any case (so a
        restart finds saved_at at most about that old: a delayed write that every event pushed back would not be)."""
        if at_once:
            self.entry.async_create_task(self.hass, self._async_save_now(), f"battmind_{self.prefix}_flexible_save")
        if self.running and self._save_unsub is None and not self._stopped:
            self._save_unsub = async_call_later(self.hass, SAVE_DELAY, self._save_due)

    @callback
    def _save_due(self, _now: datetime.datetime) -> None:
        self._save_unsub = None
        if self._stopped:
            return
        self.entry.async_create_task(self.hass, self._async_save_now(), f"battmind_{self.prefix}_flexible_save")
        self._save(False)  # again in SAVE_DELAY while the block runs

    @callback
    def _cancel_save_timer(self) -> None:
        if self._save_unsub is not None:
            self._save_unsub()
            self._save_unsub = None

    async def _async_save_now(self) -> None:
        try:
            if self.settings is None:
                # invalid settings: nothing is planned and no run state is written (the stored counters are kept for when they are
                # fixed), but the planning switch is written: it must survive a restart
                stored = await self._store.async_load()
                data = dict(stored) if isinstance(stored, dict) else {}
                data["planning"] = self.planning
                await self._store.async_save(data)
                return
            await self._store.async_save(self._data())
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not store the run time of %s", self.entry.entry_id)

    async def _restore(self, now: datetime.datetime) -> None:
        """The counters of the window instance going on now; a running block only after a short gap (see the module)."""
        self._last = now
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not read the stored run time of %s", self.entry.entry_id)
            data = None
        if not isinstance(data, dict):
            return
        self.planning = data.get("planning") is not False  # a store from before the switch: on
        if self.settings is None:
            return
        start, end = window_instance(now, self.settings.window_start, self.settings.window_end, self.tz)
        if self.fuse is not None:
            self.fuse.restore(data.get("fuse"), _parse_utc(data.get("window_start")) == self._utc(start), now)
        if _parse_utc(data.get("window_start")) != self._utc(start):
            return  # another window instance: its run time does not count for this one
        self._set_window(start, end)
        self.done_seconds = max(_finite(data.get("done_seconds")) or 0.0, 0.0)
        starts = data.get("starts_used")
        self.starts_used = starts if isinstance(starts, int) and not isinstance(starts, bool) and starts > 0 else 0
        since, saved_at = _parse_utc(data.get("running_since")), _parse_utc(data.get("saved_at"))
        # a block is restored only while planning is on: a paused load never runs (run_now stays off, status paused)
        if self.planning and since is not None and saved_at is not None and since <= saved_at and datetime.timedelta(0) <= now - saved_at <= RESTORE_MAX_GAP:
            # the block goes on (the min run time still holds); the gap is not counted as run time. It is held, its time not
            # counted, until it is seen running (the first plan, or the running entity once it is known again), and until a
            # plan is made (the battery may still be loading) at most for what is left of the restore gap or of a hold that
            # was going on when it was saved
            self.running = True
            self.running_since = since
            stored_fuse = data.get("fuse")
            self._run_now = isinstance(stored_fuse, dict) and stored_fuse.get("on") is True
            counted = data.get("block_counted")
            self._block_counted = counted if isinstance(counted, bool) else False  # unknown: counted again (never a start too few)
            self.paused = True
            self._pause_kind = PAUSE_OFF if data.get("paused") == PAUSE_OFF else PAUSE_RESTORED
            hold_until = saved_at + RESTORE_MAX_GAP
            stored_hold = _parse_utc(data.get("hold_until"))
            self._hold_until = hold_until if stored_hold is None else min(hold_until, stored_hold)
        elif not self.planning and since is not None:
            # a paused load runs nothing: the block stored when it was saved is over (its time is in done_seconds), so it is written off
            await self._async_save_now()
        # else: a block that was running ended when it was saved (its time up to then is in done_seconds)

    # ------------------------------------------------------------------ #
    # Run time
    # ------------------------------------------------------------------ #

    @callback
    def _account(self, now: datetime.datetime) -> None:
        """Add the time since the last count to the run time, only inside the window and never backwards."""
        last = self._last if self._last is not None else now
        if self.running and not self.paused and self._real_start is not None and self._real_end is not None:
            begin = max(last, self._real_start)
            end = min(now, self._real_end)
            if end > begin:
                self.done_seconds += (end - begin).total_seconds()
                self._count_block(begin)
        if self.fuse is not None and self.fuse.holding and now > last:
            self.fuse.held_seconds += (now - last).total_seconds()
        self._last = max(last, now)

    @callback
    def _count_block(self, now: datetime.datetime) -> bool:
        """The running block is one start of the window instance once it runs inside the window (a held block once it runs again)."""
        if not self.running or self.paused or self._block_counted or self._real_start is None or self._real_end is None:
            return False
        if not self._real_start <= now < self._real_end:
            return False
        self.starts_used += 1
        self._block_counted = True
        return True

    def _set_window(self, start: datetime.datetime, end: datetime.datetime) -> None:
        self.window_start, self.window_end = start, end
        self._real_start, self._real_end = self._utc(start), self._utc(end)

    @callback
    def _advance(self, now: datetime.datetime) -> bool:
        """Count up to now and start the counters again when the window instance changed. True when that is to be written at once."""
        self._account(now)
        if self.settings is None:
            return False
        changed = False
        # the instance follows real time: a new one only once the current one has really ended, so the second pass of the
        # repeated autumn hour never goes back to an instance that is over (nor resets its counters again)
        if self._real_end is None or now >= self._real_end:
            start, end = window_instance(now, self.settings.window_start, self.settings.window_end, self.tz)
            if self.window_start is not None and start <= self.window_start:
                return self._count_block(now)
            if self.fuse is not None and self.window_start is not None:
                self.fuse.window_ended(self.need_seconds())  # what the last window lacks because of the fuse
            self._set_window(start, end)
            self.done_seconds = 0.0
            self.starts_used = 0
            self._block_counted = False
            self.plan = None  # the plan of the old instance is over
            changed = True
        return self._count_block(now) or changed

    def _observed_running(self, now: datetime.datetime) -> bool | None:
        """Whether the load runs now: the running entity on or off (None while it is unknown, unavailable or not there yet),
        else the entry's own binary sensor."""
        if self.running_entity_id:
            state = self.hass.states.get(self.running_entity_id)
            if state is None or state.state not in (STATE_ON, STATE_OFF):
                return None
            return state.state == STATE_ON
        return self.is_on(now)

    @callback
    def _sync_running(self, now: datetime.datetime) -> bool:
        """Follow what runs now: a start or a stop. True when it changed (holding a block or letting it go on is neither).

        Called after the run time is counted up to now (_advance), so a pause starts and ends at `now`."""
        if not self.planning:  # paused: a run that is on stops now and none starts (the load is not controlled)
            if not self.running:
                return False
            self._account(now)
            self.running, self.running_since = False, None
            self.paused, self._pause_kind, self._hold_until, self._resume_until = False, None, None, None
            self._block_counted = False
            return True
        observed = self._observed_running(now)
        if observed is None:  # the running entity can't be told: the block stays as it is, its time not counted
            if self._unknown_since is None:
                self._unknown_since = now
            if now - self._unknown_since < HOLD_MAX_GAP:
                if self.running and not self.paused:
                    self.paused, self._pause_kind = True, PAUSE_UNKNOWN
                return False
            observed = False  # unknown too long: stopped (its time counted only up to when it was last known)
        else:
            self._unknown_since = None
        if observed and self.running:
            if not self.paused:
                return False
            # a held block runs again: the same block, not a new start. If the load had really stopped (seen off: the lock was
            # over), this is a new physical run, which gets its own min run lock from now
            renewed = self._pause_kind == PAUSE_OFF
            if renewed:
                self.running_since = now
            self.paused, self._pause_kind, self._resume_until = False, None, None
            self._count_block(now)
            return renewed  # a new lock: planned again with it
        if not observed and self.running and self._fuse_holds_block(now):
            self.paused, self._pause_kind = True, PAUSE_OFF
            return False
        if (not observed and self.running and not self.running_entity_id and self._hold_until is not None
                and now < self._hold_until):
            # no plan for a while and the binary sensor off (the lock is over): held, not ended. An OFF of a running entity is
            # never held: the load did stop
            self.paused, self._pause_kind = True, PAUSE_OFF
            return False
        if observed == self.running:
            return False
        self._account(now)
        self.running = observed
        self.paused, self._pause_kind = False, None
        self._hold_until = self._resume_until = None
        self._block_counted = False
        self.running_since = now if observed else None
        self._count_block(now)
        return True

    def run_state(self) -> RunState:
        """The run state for the planner; running_since aware (UTC), so the lock is counted in real time."""
        since = self.running_since if self.running else None
        return RunState(done_seconds=self.done_seconds, running_since=since, starts_used=self.starts_used)

    # ------------------------------------------------------------------ #
    # The main fuse (coordinator/flexible_fuse.py; nothing here happens without the option)
    # ------------------------------------------------------------------ #

    @callback
    def _leave_fuse(self) -> None:
        if self._fuse_pool is not None:
            pool, self._fuse_pool = self._fuse_pool, None
            pool.remove(self)

    def fuse_due(self, now: datetime.datetime) -> bool:
        """The plan says run now. While the UTC offset has changed and the plan is not made again yet its wall-clock runs mean
        something else: what it said before counts."""
        if self.fuse is None:
            return False
        if self._plan_offset is None or now.astimezone(self.tz).utcoffset() == self._plan_offset:
            self.fuse.due = self.planning and self.is_on_at(self._local(now))
        return self.fuse.due

    def spare_seconds(self, now: datetime.datetime) -> float:
        """The time the load has to spare: what is left of the window less the run time still needed."""
        need = self.need_seconds()
        if need is None or self._real_end is None:
            return math.inf
        return (self._real_end - now).total_seconds() - need

    def running_entity_on(self) -> bool | None:
        """What the running entity says now; None without one, or while it can't be told."""
        state = self.hass.states.get(self.running_entity_id) if self.running_entity_id else None
        return state.state == STATE_ON if state is not None and state.state in (STATE_ON, STATE_OFF) else None

    def _entity_reported(self) -> datetime.datetime | None:
        """When the running entity last reported (also the same state again), UTC."""
        state = self.hass.states.get(self.running_entity_id) if self.running_entity_id else None
        return None if state is None else state.last_reported

    def on_is_proof(self) -> bool:
        """The running entity's state is from after Run now went off, with time for the automation and the device to follow. One that
        is polled still says on for a while, and what it says first after a start (of Home Assistant or its integration) may be
        a restored state."""
        if self._off_since is None:
            return True
        reported = self._entity_reported()
        if reported is None or reported < self._off_since + datetime.timedelta(seconds=OFF_SHOWN_SECONDS):
            return False
        return self._entity_back is None or reported > self._entity_back

    def _note_run_now(self, now: datetime.datetime) -> None:
        """Remember when Run now went off."""
        on = self.is_on(now)
        if self._run_now and not on:
            self._off_since = now
        self._run_now = on

    def restored_lock(self, now: datetime.datetime) -> bool:
        """A run from before a restart inside its min run time that has not been seen off since."""
        if not self.running or self._pause_kind != PAUSE_RESTORED or self.running_since is None or self.settings is None:
            return False
        return now < self.running_since + datetime.timedelta(minutes=self.settings.min_run_minutes)

    def not_seen_off(self) -> bool:
        """The load runs, or did when its running entity was last known."""
        return self.running and self._pause_kind in (None, PAUSE_UNKNOWN)

    def on_since(self) -> datetime.datetime | None:
        """Since when the load runs, None when that is not known without a break (a held block, or none)."""
        return self.running_since if self.running and not self.paused else None

    @callback
    def fuse_count(self, now: datetime.datetime) -> None:
        """Count up to now, before what the fuse allows changes."""
        self._account(now)

    @callback
    def fuse_changed(self) -> None:
        """The main fuse lets the load run, or no longer: follow it now."""
        self._tick(recalculate_on_change=True)

    @callback
    def _follow_fuse(self) -> bool:
        """Let the pool judge what is planned now. True when what it allows changed (to be written and planned at once)."""
        if self.fuse is None:
            return False
        if self._fuse_pool is not None:
            self._fuse_pool.evaluate(self)
        changed, self.fuse.changed = self.fuse.changed, False
        return changed

    def _fuse_holds_block(self, now: datetime.datetime) -> bool:
        """The running block is off because of the main fuse (see the module): held, not ended. Not when the running entity went off
        by itself while Run now was on (a load taken over that is done, or was off after all): that run is over."""
        if self.fuse is None:
            return False
        ended, self.fuse.ended = self.fuse.ended, False
        if ended:
            return False
        if self.fuse.holding:
            self._resume_until = now + HOLD_MAX_GAP if self.running_entity_id else None
            return True
        return self.paused and self._resume_until is not None and now < self._resume_until and self.is_on(now)

    def fuse_late(self, now: datetime.datetime) -> bool | None:
        """The load was kept off in this window and can't get its run time before the window ends."""
        if self.fuse is None:
            return None
        if self.fuse.held_seconds < HELD_SHOWN_SECONDS or not self.need_seconds():
            return False
        return self.spare_seconds(now) < 0 or (self.plan is not None and self.plan.status == STATUS_INSUFFICIENT)

    # ------------------------------------------------------------------ #
    # What the entities show
    # ------------------------------------------------------------------ #

    def is_on(self, now: datetime.datetime | None = None) -> bool:
        """The binary sensor: inside a planned run, and the main fuse has room for it (when the load waits for that)."""
        if self.fuse is not None and not self.fuse.allows:
            return False
        return self.is_on_at(self._local(_utcnow() if now is None else now))

    def is_on_at(self, moment: datetime.datetime) -> bool:
        """Inside a planned run (naive local). The runs are bounded by the window and, but for the min run lock of a running
        block, by the last real price."""
        plan = self.plan
        if plan is None or moment >= plan.window_end:  # paused: the plan is None (_show), so nothing runs
            return False
        return any(start <= moment < end for start, end in plan.runs)

    def next_run(self, now: datetime.datetime | None = None) -> tuple[datetime.datetime, datetime.datetime] | None:
        """The next run in real time: the run whose real start (runs_real()) is the first at or after `now` (aware UTC, the clock by
        default), as its start and its end in aware local times. The choice is made on real times, so a run of the repeated
        autumn hour that is still to come in the second pass is found while the wall clock is still in the first pass. None
        without a run."""
        if self.plan is None:
            return None
        moment = _utcnow() if now is None else now
        runs = self.runs_real()
        if self.running and runs and runs[0][0] <= moment:
            runs = runs[1:]  # the block that runs now is the first run and has started: it is not the next one
        upcoming = [run for run in runs if run[0] >= moment]
        return min(upcoming, key=lambda run: run[0], default=None)

    def next_change(self, moment: datetime.datetime) -> datetime.datetime | None:
        plan = self.plan
        if plan is None or (self.fuse is not None and self.fuse.holding):
            return None  # (nobody knows when the fuse has room)
        state = self.is_on_at(moment)
        edges = sorted({edge for run in plan.runs for edge in run if edge > moment} | ({plan.window_end} if plan.window_end > moment else set()))
        return next((edge for edge in edges if self.is_on_at(edge) != state), None)

    def need_seconds(self) -> float | None:
        """The run time still needed in this window instance (counted up to the last event)."""
        if self.settings is None:
            return None
        return max(self.settings.hours * 3600 - self.done_seconds, 0.0)

    # ------------------------------------------------------------------ #
    # Events
    # ------------------------------------------------------------------ #

    def planned_remaining(self, now: datetime.datetime) -> tuple[float | None, float | None]:
        """The planned cost (in the currency of the battery's prices) and energy (kWh) of the remaining planned runs with the
        load's power, in real time (utils/flexible_power.py). A run in progress counts from now. (None, None), never 0, without a
        power or a plan, while a price is missing or pending, when the window still holds unpriced time after a plan that did not
        cover the need (insufficient_window before the last known price), and when a planned run is cut by an autumn change: the
        plan is made again at that change, so the figures wait for it."""
        if self._figures_unknown(now):
            return None, None
        return planned_figures(self.runs_real(), self._plan_slots, self.power_kw, self.tz, now)

    def _figures_unknown(self, now: datetime.datetime) -> bool:
        """True when the planned cost and energy are unknown at `now`: the guards of planned_remaining(), which the planned cost of
        the next run shares (next_run_and_cost())."""
        plan = self.plan
        if self.power_kw is None or plan is None or plan.mandatory_only or plan.status in (
            STATUS_NO_PRICES,
            STATUS_INVALID,
            STATUS_WAITING,
            STATUS_PRICES_PENDING,
        ):
            return True
        if self._plan_offset is not None and now.astimezone(self.tz).utcoffset() != self._plan_offset:
            return True  # the UTC offset changed and the plan is not made again yet: its wall-clock runs mean other times now
        if plan.status == STATUS_INSUFFICIENT and self._unpriced_left(plan, now):
            return True
        return self._run_cut_at_change(now)

    def next_run_and_cost(self, now: datetime.datetime | None = None) -> tuple[tuple[datetime.datetime, datetime.datetime] | None, float | None]:
        """The next run (next_run()) and its planned cost in the currency of the prices, both from the same `now` (the clock by
        default): the cost of that one run, with the guards of planned_remaining(). (run, None) when the cost is unknown, rounded
        to 2 decimals as the planned cost sensor writes it."""
        moment = _utcnow() if now is None else now
        run = self.next_run(moment)
        if run is None or self._figures_unknown(moment):
            return run, None
        cost = planned_figures([run], self._plan_slots, self.power_kw, self.tz, moment)[0]
        return run, None if cost is None else round(cost, 2) + 0.0  # + 0.0: no -0.0 in the state

    def _unpriced_left(self, plan: FlexiblePlan, now: datetime.datetime) -> bool:
        """True when some real time from now to the real end of the window has no price, a missing hour included (the planned
        figures of a one-kilowatt run over it are None). The check is in real time: the spring gap is no time at all."""
        end = self._utc(plan.window_end)
        start = max(now, self._utc(plan.window_start))
        if end <= start:
            return False
        return planned_figures([(start, end)], self._plan_slots, 1.0, self.tz, now)[0] is None

    def _run_cut_at_change(self, now: datetime.datetime) -> bool:
        """True when a planned run ends at an autumn change that cuts it short (see _end_after): its real end is then not known
        until the plan is made again at the change."""
        plan = self.plan
        if plan is None:
            return False
        return any(self._end_after(start, end, now) != self._utc_after(end, now) for start, end in plan.runs)

    def planned_figures_now(self) -> tuple[float | None, float | None]:
        """planned_remaining() for the current minute. Both sensors read it, so it is worked out once a minute per plan."""
        plan = self.plan
        now = _utcnow()
        minute = now.replace(second=0, microsecond=0)
        if plan is not self._figures_plan or minute != self._figures_minute:
            self._figures = self.planned_remaining(now)
            self._figures_plan, self._figures_minute = plan, minute
        return self._figures

    def price_currency(self) -> str | None:
        """The currency of the battery's prices, from the unit of its price sensors (None when it can't be told)."""
        battery = self.hass.config_entries.async_get_entry(self.battery_entry_id)
        return None if battery is None else price_currency_of(battery.options, self.hass.states.get, self.hass.config.currency)

    def cost_unit(self) -> str:
        """The unit of the planned cost: the currency of the battery's price sensors, Home Assistant's currency only when no unit tells it."""
        return self.price_currency() or self.hass.config.currency

    @callback
    def _battery_published(self, key: Any) -> None:
        if key == BATTERY_JOB_KEY:
            self.request()

    @callback
    def _entry_changed(self, _change: Any, entry: ConfigEntry) -> None:
        if entry.entry_id == self.battery_entry_id:
            self.request()

    @callback
    def _interval(self, _now: datetime.datetime) -> None:
        self.request()

    @callback
    def _running_changed(self, event: Event) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if new is not None and (old is None or old.state not in (STATE_ON, STATE_OFF)):
            self._entity_back = new.last_reported
        self._tick(recalculate_on_change=True)

    @callback
    def _edge(self, _now: datetime.datetime) -> None:
        self._edge_unsub = None
        self._tick(recalculate_on_change=True)

    @callback
    def _tick(self, recalculate_on_change: bool) -> None:
        """The clock passed an edge or the running entity changed: count, follow, show; a start, stop or new window is planned
        again."""
        if self._stopped:
            return
        now = _utcnow()
        at_once = self._advance(now)
        if self._plan_offset is not None and now.astimezone(self.tz).utcoffset() != self._plan_offset:
            # the wall clock jumped (daylight saving) since the plan was made: its wall-clock runs mean something else now (in
            # the autumn a block of the first pass would look over), so nothing is followed until it is made again (_show())
            self._save(at_once)
            self.request()
            return
        at_once = self._follow_fuse() or at_once
        at_once = self._sync_running(now) or at_once
        self._note_run_now(now)
        self._save(at_once)
        self._schedule_edge(now)
        async_dispatcher_send(self.hass, self.signal)
        async_dispatcher_send(self.hass, SIGNAL_FLEXIBLE_OVERVIEW.format(entry_id=self.battery_entry_id))
        if at_once and recalculate_on_change:
            self.request()

    # ------------------------------------------------------------------ #
    # Calculation
    # ------------------------------------------------------------------ #

    @callback
    def set_planning(self, enabled: bool) -> None:
        """The planning switch. On: planned again at once, with the clock now (not at the next edge). Off: paused, nothing is
        planned and a run that is on stops now; the run time counted so far stays. The state is stored at once."""
        if self._stopped or enabled == self.planning:
            return
        self.planning = enabled
        self._generation += 1
        if enabled:
            # until the plan is made again the state is neutral ("starting"), never "paused" while the switch is on
            self.reason = "starting"
            self.request()
        else:
            self._show(None, STATUS_PAUSED, at_once=True)
        self._save(True)  # after the state is final: what is stored is never a pause with a run going on
        async_dispatcher_send(self.hass, self.signal)

    def request(self) -> None:
        """Plan again: at once when no calculation runs, else once after it."""
        if self._stopped:
            return
        self._dirty = True
        if self._task is None or self._task.done():
            self._task = self.entry.async_create_task(self.hass, self._run(), f"battmind_{self.prefix}_flexible_plan")

    async def _run(self) -> None:
        while self._dirty and not self._stopped:
            self._dirty = False
            try:
                await self._calculate()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Could not plan %s", self.entry.entry_id)
                self._show(None, "error")

    def _battery(self) -> tuple[Any, str | None]:
        """(price provider, None) of the battery entry, else (None, why there is none). Looked up every time, never cached."""
        entry = self.hass.config_entries.async_get_entry(self.battery_entry_id) if self.battery_entry_id else None
        if entry is None or entry.domain != DOMAIN or not is_battery_entry(entry):
            return None, "no_battery"
        if entry.state is not ConfigEntryState.LOADED:
            return None, "battery_not_loaded"
        provider = getattr(getattr(entry, "runtime_data", None), "price_provider", None)
        if provider is None:
            return None, "no_price_provider"
        return provider, None

    def price_slots(self, provider: Any) -> list[PriceSlot]:
        """The real buy prices with the refund, one slot per interval of the common grid, in the window instance (naive local).
        Time without a real price has no slot: the planner never counts it as cheap."""
        real = provider.get_buy_real_prices() or {}  # read once: the worker replaces the dict, it never changes it
        every = provider.get_buy_prices() or {}
        refund = _finite(getattr(provider, "refund", 0.0)) or 0.0
        # the grid of the real prices; with the combined prices' as well, a slot is never longer than the provider's interval
        minutes = math.gcd(price_grid_minutes(real), price_grid_minutes(every))
        length = datetime.timedelta(minutes=minutes)
        start, end = self.window_start, self.window_end
        now = _utcnow()
        if start is not None and self._real_start is not None and self._real_start <= now:
            # inside the window in real time: in the second pass of the repeated autumn hour the wall clock is before its
            # wall-clock start, and the planner plans from now
            start = min(start, self._local(now))
        slots = []
        for timestamp, price in real.items():
            if not isinstance(timestamp, datetime.datetime):
                continue
            begin = naive_timestamp(timestamp)
            value = _finite(price)
            if value is None or start is None or end is None or not (begin < end and begin + length > start):
                continue
            slots.append(PriceSlot(begin, begin + length, round(value - refund, 4) if refund else value))
        return sorted(slots, key=lambda slot: slot.start)

    async def _calculate(self) -> None:
        now = _utcnow()
        at_once = self._advance(now)
        if not self.planning:  # paused: no price is read and nothing is planned
            self._show(None, STATUS_PAUSED, at_once)
            return
        if self.settings is None:
            self._show(None, "invalid_settings", at_once)
            return
        provider, reason = self._battery()
        if provider is None:
            self._show(None, reason, at_once)
            return
        slots = self.price_slots(provider)
        planner = functools.partial(plan_flexible, tz=self.tz, window=(self.window_start, self.window_end))
        if self.fuse is not None and (self.fuse.holding or self.fuse.held_seconds > 0):
            # kept off by the main fuse in this window: the minutes that are lost are planned as minutes (slots_from_now())
            whole, slots = slots, slots_from_now(slots, self._local(now), self.need_seconds() or 0.0)
            planner = functools.partial(plan_held, planner, whole)
        before, generation = self._snapshot(), self._generation
        plan = await self.hass.async_add_executor_job(
            planner, now.astimezone(self.tz), slots, self.settings, self.run_state(),
        )
        if self._stopped:
            return
        self.calculations += 1
        if self._snapshot() != before or self._generation != generation:
            # the window, a start or a stop (the running entity, a timer at the end of a hold), or the planning switch (even one
            # switched off and on again while the plan was made) changed: it was made for a state that is gone, so it is never
            # shown and is made again (the window is passed: this can not repeat by itself)
            self._dirty = True
            return
        self._plan_slots = slots
        self._show(plan, None, at_once, made=now)

    def _snapshot(self) -> tuple:
        """What a plan is made for, but the run time (which grows all the time)."""
        return (self.window_start, self.running, self.running_since, self.starts_used, self.paused, self.planning)

    def _placeholder(self, now: datetime.datetime) -> FlexiblePlan | None:
        """What is shown without a plan: the planner with no price at all and the run state, so a running block keeps its min
        run lock (through the time without a price only until the lock ends) and nothing else runs. Without slots the timeline
        has at most two segments: light enough for the event loop. None when the settings can't be planned or it fails."""
        if self.settings is None:
            return None
        try:
            window = (self.window_start, self.window_end) if self.window_start is not None else None
            return plan_flexible(now.astimezone(self.tz), [], self.settings, self.run_state(), tz=self.tz, window=window)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not hold the running block of %s", self.entry.entry_id)
            return None

    @callback
    def _show(self, plan: FlexiblePlan | None, reason: str | None, at_once: bool = False, made: datetime.datetime | None = None) -> None:
        """Take the new plan (or none, with the reason: then the plan without prices, see the module), follow it and tell the
        entities."""
        if self._stopped:
            return
        now = _utcnow()
        real = plan is not None and reason is None
        self.plan = plan if real else None
        self.reason = reason
        at_once = self._advance(now) or at_once
        if real and self.plan is None:  # the window changed just now: that plan was the old window's
            real = False
            self._dirty = True
        if real:
            self._real_plan = True
            self._hold_until = None
        else:
            if self._real_plan and self.running and reason != STATUS_PAUSED:  # a plan was shown until now: the block is held from here
                self._hold_until = now + HOLD_MAX_GAP
            self._real_plan = False
            self._plan_slots = []  # the placeholder has no prices: nothing is counted on the slots of a plan that is gone
            self.plan = None if reason == STATUS_PAUSED else self._placeholder(now)
        # the offset the plan was made with (its own moment, not the time it is shown: a change during the calculation counts)
        self._plan_offset = (now if made is None else made).astimezone(self.tz).utcoffset()
        at_once = self._follow_fuse() or at_once
        changed = self._sync_running(now)
        self._note_run_now(now)
        self._save(at_once or changed)
        self._schedule_edge(now)
        async_dispatcher_send(self.hass, self.signal)
        async_dispatcher_send(self.hass, SIGNAL_FLEXIBLE_OVERVIEW.format(entry_id=self.battery_entry_id))
        # a start or a stop: the plan is made again with the block (min run time, starts). Never more than twice in a row, so
        # plans that disagree with and without the block can't keep the calculation busy
        self._chain = self._chain + 1 if changed and real else 0
        if changed and self._chain <= 2:
            self.request()

    @callback
    def _cancel_edge(self) -> None:
        if self._edge_unsub is not None:
            self._edge_unsub()
            self._edge_unsub = None

    @callback
    def _schedule_edge(self, now: datetime.datetime) -> None:
        """A timer at the next run start or end, the end of the window, or the end of a hold: the state follows the clock without
        a calculation."""
        self._cancel_edge()
        if self._stopped:
            return
        local = self._local(now)
        edges = {edge for run in (self.plan.runs if self.plan else ()) for edge in run}
        times = [self._utc_after(edge, now) for edge in edges if edge > local]
        if self._real_end is not None:
            times.append(self._real_end)  # the end of the instance in real time (not a wall-clock edge, see _advance)
        if self.running and self._hold_until is not None:
            times.append(self._hold_until)
        if self.running and self._unknown_since is not None:
            times.append(self._unknown_since + HOLD_MAX_GAP)
        if self.running and self.paused and self._resume_until is not None:
            times.append(self._resume_until)
        times = [moment for moment in times if moment > now]
        if not times:
            return
        when = min(times)
        when = self._offset_change(now, when) or when  # the autumn wall clock going back can end a run as well
        when = max(when, now + datetime.timedelta(seconds=1))
        self._edge_unsub = async_track_point_in_utc_time(self.hass, self._edge, when)
