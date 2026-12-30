"""Read the prices again when a price entity changes, and plan when the prices the plan uses have changed.

The scheduled price read is at minute 2 of every hour (coordinator/events.py), so tomorrow's prices can wait about an hour. This
trigger listens to the price entities the configured providers read. When one changes, a check runs: under the job lock, the
prices are worked out from one snapshot of the entities (on a copy of the provider, the trial) and judged. The snapshot is stored
only when it changes the prices and loses no hour that is still to come, neither against the stored prices nor against the prices
of the last plan. Then the plan is requested, when the stored prices differ from the ones it used. The same snapshot is stored, so
nothing is judged twice and nothing is stored that was not judged.

At most one check runs at a time, and at most one per PRICE_CHECK_MIN_INTERVAL_SECONDS: the first change after a quiet time runs
after the debounce, a change during a check or inside the interval runs when the interval is over (the last change is never lost).
No check runs while a price sensor that gave prices at the last stored read is unavailable, or a selected tariff sensor is unknown (a
sensor that gave no prices then does not count), and a check that gives the same entity snapshot as the last one judged is not
repeated. A read of Energi Data Service that lacks tariffs is not refused here: it is completed with the last known tariffs, or its
hours are left out, in the read itself (prices/energidataservice.py), and judge() stores it only when no hour is lost.

Accepted: at midnight the forecast adder moves by one day, so the prices change and one extra plan can follow. The cron plans
every few minutes anyway (the cron interval setting, 1 to 30 minutes), so this costs one extra run a day.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

_LOGGER = logging.getLogger(__name__)

# a burst of state changes (several entities, one publication) is checked once, this many seconds after the first of them
PRICE_CHECK_DEBOUNCE_SECONDS = 30
# at most one check (a trial, and a read and a plan when it changed the prices) per this many seconds
PRICE_CHECK_MIN_INTERVAL_SECONDS = 300


def _relevant(maps: Any, hour: Any) -> Any:
    """The maps from the current hour on: ended hours do not count as a change."""
    if maps is None:
        return None
    return tuple({ts: price for ts, price in prices.items() if ts >= hour} for prices in maps)


def _loses_an_hour(new: Any, old: Any, hour: Any) -> bool:
    """True when a price hour from the current hour on that old has is missing in new (partial data, an empty trial)."""
    if old is None or new is None:
        return False
    return any(ts >= hour and ts not in new_prices for old_prices, new_prices in zip(old, new) for ts in old_prices)


class PriceChangeTrigger:
    """State machine. Home Assistant is reached only through the callables it is given (timers, background tasks, the clock,
    the check, the plan request), so it can be tested with fakes.

    check() runs the locked check and returns (outcome, stored maps after it): "same" (the entities are as last judged),
    "unchanged", "store" (the prices were stored), "worse" (partial data: nothing stored), "failed" (no trial)."""

    def __init__(
        self,
        *,
        schedule_later: Callable[[float, Callable[[], None]], Callable[[], None]],
        start_task: Callable[[Awaitable[None]], None],
        clock: Callable[[], float],
        usable: Callable[[], bool],
        check: Callable[[], Awaitable[tuple[str, Any]]],
        plan: Callable[[], None],
        current_hour: Callable[[], Any],
    ) -> None:
        self._schedule_later = schedule_later
        self._start_task = start_task
        self._clock = clock
        self._usable = usable
        self._check = check
        self._plan = plan
        self._current_hour = current_hour
        # the price maps the last successful plan used (None until the first one): a change is measured against them
        self._planned: Any = None
        self._pending = False
        self._running = False
        self._last_end: float | None = None
        self._timer_cancel: Callable[[], None] | None = None
        self._closed = False
        self._failure_logged = False

    def note_plan(self, maps: Any) -> None:
        """Called by the coordinator once a plan has finished without an error: these are the prices it used (captured under the
        lock before it ran). A failed or cancelled plan is not noted, so the next change is still planned."""
        self._planned = maps

    def judge(self, trial: Any, stored: Any) -> str:
        """The outcome of a trial against the stored prices and the planned ones (called under the job lock, by the check)."""
        hour = self._current_hour()
        if _loses_an_hour(trial, stored, hour) or _loses_an_hour(trial, self._planned, hour):
            return "worse"
        if _relevant(trial, hour) == _relevant(stored, hour):
            return "unchanged"
        return "store"

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def planned(self) -> Any:
        """The price maps the last successful plan used (None until one did)."""
        return self._planned

    def event(self) -> None:
        """A price entity changed in a way that can change its prices (the caller filters out a state tick)."""
        if self._closed:
            return
        self._pending = True
        if self._running or self._timer_cancel is not None:
            return  # a check is running or waiting: it reads the entities when it runs, and a change during it is checked after it
        self._arm()

    def _arm(self) -> None:
        delay = float(PRICE_CHECK_DEBOUNCE_SECONDS)
        if self._last_end is not None:
            wait = PRICE_CHECK_MIN_INTERVAL_SECONDS - (self._clock() - self._last_end)
            delay = max(delay, wait)
        self._timer_cancel = self._schedule_later(delay, self._fire)

    def _fire(self) -> None:
        self._timer_cancel = None
        if self._closed:
            return
        self._pending = False
        if not self._usable():
            return  # an entity is unavailable or a tariff is missing: no check; the scheduled read does what it did
        self._running = True
        self._start_task(self._run())

    async def _run(self) -> None:
        outcome, stored = "failed", None
        try:
            outcome, stored = await self._check()
        except Exception as err:  # noqa: BLE001 - a failed check is no change; the scheduled read still works
            if not self._failure_logged:
                self._failure_logged = True
                _LOGGER.warning("The price change check failed (%s); the scheduled price read still runs", err)
            else:
                _LOGGER.debug("The price change check failed again: %s", err)
        finally:
            self._running = False
            self._last_end = self._clock()
        if self._closed:
            return
        if outcome == "store" and _relevant(stored, self._current_hour()) != _relevant(self._planned, self._current_hour()):
            self._plan()  # the stored prices are not the ones the last plan used
        if self._pending and self._timer_cancel is None:
            self._arm()  # a change came during the check: it is checked when the interval is over

    def close(self) -> None:
        """Unload: no timer is left behind, and nothing is read or planned afterwards (a check that is running stops at its next step)."""
        self._closed = True
        self._pending = False
        cancel, self._timer_cancel = self._timer_cancel, None
        if cancel is not None:
            cancel()
