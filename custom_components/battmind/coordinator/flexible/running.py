"""The run time of a flexible load, and its part of the main fuse."""
from __future__ import annotations

import datetime
import math

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import callback

from ...utils.flexible import STATUS_INSUFFICIENT, RunState, window_instance
from ..flexible_fuse import HELD_SHOWN_SECONDS, OFF_SHOWN_SECONDS
from .common import HOLD_MAX_GAP, PAUSE_OFF, PAUSE_RESTORED, PAUSE_UNKNOWN


class FlexibleLoadRunning:
    """Counts the run time of a flexible load and follows what the main fuse allows it."""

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
