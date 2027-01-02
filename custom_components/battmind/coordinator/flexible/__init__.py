"""Event loop side of a flexible load entry (``entry.runtime_data``): when the load should run, published as a binary sensor that
the user's own automation follows. BattMind never switches the load.

The plan itself is pure (``utils/flexible/``, ``plan_flexible()``) and CPU heavy on a fine price grid, so it always runs in the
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
from .storage import async_remove_flexible_store
from .load import BattMindFlexibleLoad

__all__ = [
    "BattMindFlexibleLoad", "async_remove_flexible_store",
]
