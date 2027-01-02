"""The calculation of the plan of a flexible load, and the timer of its next edge."""
from __future__ import annotations

import asyncio
import datetime
import functools
import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_point_in_utc_time

from ...const import DOMAIN, SIGNAL_FLEXIBLE_OVERVIEW, is_battery_entry
from ...prices.intervals import naive_timestamp, price_grid_minutes
from ...utils.flexible import (
    STATUS_PAUSED,
    FlexiblePlan,
    PriceSlot,
    plan_flexible,
)
from ...utils.flexible_fuse import plan_held, slots_from_now
from .common import HOLD_MAX_GAP, _finite, _utcnow

_LOGGER = logging.getLogger(__name__)


class FlexibleLoadPlanning:
    """Makes the plan of a flexible load in the executor and shows it."""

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
