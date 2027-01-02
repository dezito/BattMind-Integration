"""What a plan is made of: the settings, the price slots, the run state, the plan and its status codes."""
from __future__ import annotations

import datetime
from dataclasses import dataclass

STATUS_PLANNED = "planned"
STATUS_DONE = "done"
STATUS_WAITING = "waiting"
STATUS_PRICES_PENDING = "prices_pending"
STATUS_NO_PRICES = "no_prices"
STATUS_INSUFFICIENT = "insufficient_window"
STATUS_INVALID = "invalid_settings"
# the planning switch is off: nothing is planned or run (coordinator/flexible/)
STATUS_PAUSED = "paused"

_UTC = datetime.timezone.utc


@dataclass(frozen=True)
class PriceSlot:
    """One price interval on the common price grid, naive LOCAL wall-clock times like the rest of BattMind.

    price is None when there is no REAL price for the slot (never guess one)."""

    start: datetime.datetime
    end: datetime.datetime
    price: float | None


@dataclass(frozen=True)
class FlexibleSettings:
    """What the user asked for.

    hours: run time needed per window instance (0 < hours <= 24).
    window_start / window_end: local times; end <= start crosses midnight (the window belongs to the day it starts),
        equal means the whole day (a window of one calendar day starting at window_start).
    min_run_minutes: a run block lasts at least this long (0 = no minimum).
    contiguous: exactly one block per window instance.
    max_starts: at most this many blocks per window instance (0 = unlimited); contiguous implies 1.
    """

    hours: float
    window_start: datetime.time
    window_end: datetime.time
    min_run_minutes: int = 0
    contiguous: bool = False
    max_starts: int = 0


@dataclass(frozen=True)
class RunState:
    """What the runtime knows about the current window instance (restored over restarts).

    done_seconds: run time already used in this window instance (real time), the running block's time included.
    running_since: naive local start of the block running now, None if not running.
    starts_used: blocks already started in this window instance (the running one included).
    """

    done_seconds: float
    running_since: datetime.datetime | None
    starts_used: int


@dataclass(frozen=True)
class FlexiblePlan:
    """The plan of one window instance.

    window_start / window_end: the window instance planned (the current one, else the next one).
    runs: planned run intervals, merged and sorted, naive local; never before `now` except the running block, whose run
        starts at running_since (clipped to the window start).
    status: planned | done | waiting | prices_pending | no_prices | insufficient_window | invalid_settings.
    reason: a short code (see the module docstring), None when the plan is simply planned.
    need_seconds: run time still needed at `now` (hours less done_seconds, at least 0).
    planned_seconds: planned run time from `now` on (the running block's past is in done_seconds, not here).
    remaining_seconds: need_seconds - planned_seconds, at least 0.
    mandatory_only: only the part that certainly has to run in the slots with a known price was planned.
    cost_index: sum(price x hours) over the planned time from `now` on, i.e. the cost for 1 kW of load; None when nothing
        is planned or when part of the plan has no price (a running block held through an unpriced slot by min_run).
    known_until: end of the last slot with a real price inside the window.
    resolution_minutes: None when every slot of the price grid could be chosen on its own; else the length in minutes of the
        groups of neighbouring slots the plan was made on (the work budget, see STATE_BUDGET): runs start and end only on a
        group's edges, so a run can be up to a group longer than the need.
    """

    window_start: datetime.datetime
    window_end: datetime.datetime
    runs: tuple[tuple[datetime.datetime, datetime.datetime], ...]
    status: str
    reason: str | None
    need_seconds: float
    planned_seconds: float
    remaining_seconds: float
    mandatory_only: bool
    cost_index: float | None
    known_until: datetime.datetime | None
    resolution_minutes: int | None = None


@dataclass(frozen=True)
class _Segment:
    """A piece of the timeline from max(now, window start) to the window end: a priced slot (clipped to the window and to
    now) or a stretch without a price. Consecutive segments always touch (the timeline has no holes)."""

    start: datetime.datetime
    end: datetime.datetime
    seconds: int
    price: float | None
    cost: int | None  # price x seconds as the integer cost key, None without a price
