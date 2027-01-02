"""Plan when a flexible load (a pool pump, a water heater, a washing machine) runs inside its daily window.

Pure planning logic: no Home Assistant imports, no I/O, no globals. A runtime entry calls plan_flexible() with the common
price grid and what it knows about the load, and publishes the result (a binary sensor the user's own automation follows).
BattMind never switches the load itself.

Time model (the same as the rest of BattMind, see engine/live_values.py and binary_sensor.BattMindPriceHours):
 * every time is a naive LOCAL wall-clock time. Window bounds are built with datetime.combine(date, time) and date
   arithmetic, never by adding 24 hours;
 * a slot lasts slot.end - slot.start (one slot of the common price grid; the grid may mix 15, 30 and 60 minute slots);
 * the repeated hour of the autumn change is ONE price key, so it is one slot of 60 minutes. It is planned as a normal slot
   (accepted deviation: it can physically last two real hours);
 * the missing hour of the spring change simply has no slot. Pass `tz` so that the hole it leaves between 01:00 and 03:00
   is known to be no time at all; without `tz` a naive gap counts as time without a price.

Missing data is never favourable: a slot without a real price (None, NaN, inf, not a number) is never chosen and never
counts as free or cheap. Time in the window without a price is only taken into account as time where the load might still
run once its prices are known (the mandatory rule in plan_flexible()).

Work: the optimizer is a dynamic programme whose size is bounded by STATE_BUDGET; over it the plan is made on groups of
neighbouring slots and FlexiblePlan.resolution_minutes says how long they are (plan_flexible() rule 10).

Reasons (FlexiblePlan.reason, short codes for the runtime to translate):
 need_covered, min_run_lock, no_real_prices, window_not_priced, waiting_for_prices, waiting_for_prices_constraints,
 continue_running_block, window_too_short, no_starts_left, work_budget (plan_flexible() rule 10), and for invalid settings
 invalid_hours, invalid_window, invalid_min_run, invalid_max_starts.
"""
from .models import (
    STATUS_DONE, STATUS_INSUFFICIENT, STATUS_INVALID, STATUS_NO_PRICES, STATUS_PAUSED, STATUS_PLANNED, STATUS_PRICES_PENDING,
    STATUS_WAITING, FlexiblePlan, FlexibleSettings, PriceSlot, RunState, _Segment,
)
from .timeline import (
    COST_SCALE, _clean_slots, _timeline, current_window, offset_change, real_time, settings_errors, window_instance,
)
from .solver import _cheapest, _state_estimate, plan_flexible

__all__ = [
    "COST_SCALE", "STATUS_DONE", "STATUS_INSUFFICIENT", "STATUS_INVALID", "STATUS_NO_PRICES", "STATUS_PAUSED", "STATUS_PLANNED",
    "STATUS_PRICES_PENDING", "STATUS_WAITING", "FlexiblePlan", "FlexibleSettings", "PriceSlot", "RunState", "_Segment",
    "_cheapest", "_clean_slots", "_state_estimate", "_timeline", "current_window", "offset_change", "plan_flexible", "real_time",
    "settings_errors", "window_instance",
]
