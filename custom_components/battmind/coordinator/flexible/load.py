"""The flexible load itself: its state, its times, its lifecycle, what its entities show and the events it follows."""
from __future__ import annotations

import asyncio
import datetime
from typing import Any

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_OFF, STATE_ON
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from ...const import CONF_ENTITY_PREFIX, FLEXIBLE_DEFAULTS, SIGNAL_FLEXIBLE_OVERVIEW, SIGNAL_FLEXIBLE_UPDATE, SIGNAL_UPDATE
from ...prices.currency import price_currency_of
from ...utils.flexible import (
    STATUS_INSUFFICIENT,
    STATUS_INVALID,
    STATUS_NO_PRICES,
    STATUS_PRICES_PENDING,
    STATUS_WAITING,
    FlexiblePlan,
    PriceSlot,
    offset_change,
    real_time,
)
from ...utils.flexible_options import flexible_fuse, flexible_power, flexible_settings
from ...utils.flexible_power import planned_figures
from ..flexible_fuse import FlexibleFusePool, LoadFuse
from .common import _UTC, _utcnow
from .storage import FlexibleLoadStorage, _store
from .running import FlexibleLoadRunning
from .planning import FlexibleLoadPlanning

# the plan is made again at least this often (a battery that stopped publishing, a price that became known)
REFRESH_INTERVAL = datetime.timedelta(minutes=5)
# every job of a battery publishes this key last of all (coordinator._async_publish): one recalculation per job
BATTERY_JOB_KEY = "current_charging_rule"


class BattMindFlexibleLoad(FlexibleLoadStorage, FlexibleLoadRunning, FlexibleLoadPlanning):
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
