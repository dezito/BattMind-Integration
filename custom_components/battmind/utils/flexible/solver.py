"""The cheapest choice of segments, and the plan made from it (:func:`plan_flexible`)."""
from __future__ import annotations

import datetime
import math
from collections import Counter
from typing import Sequence

from .models import (
    STATUS_DONE, STATUS_INSUFFICIENT, STATUS_INVALID, STATUS_NO_PRICES, STATUS_PLANNED, STATUS_PRICES_PENDING, STATUS_WAITING,
    _UTC, FlexiblePlan, FlexibleSettings, PriceSlot, RunState, _Segment,
)
from .timeline import (
    _add_real, _clean_slots, _local, _number, _real_seconds, _timeline, current_window, offset_change, real_time, settings_errors,
)

# a need below one second is covered (done_seconds is measured real time and accumulates float noise)
NEED_TOLERANCE_SECONDS = 1.0
# the work budget of one plan: an upper bound of the optimizer's states (_state_bound()). A finer price grid, a long need, a
# long min run time and many starts can multiply into tens of millions of states (minutes of CPU and gigabytes in Home
# Assistant's shared executor); over the budget neighbouring slots are merged into longer ones (_within_budget()), so the plan
# gets coarser but stays valid and deterministic. Counted, never timed
STATE_BUDGET = 250_000


# ---------------------------------------------------------------------- #
# Optimizer
# ---------------------------------------------------------------------- #


def _cheapest(segments: list[_Segment], target: int) -> tuple[list[int], int]:
    """Fast path without constraints for priced segments of one length: the cheapest ones, earlier first on equal prices.
    The same result as _solve() (a test compares them)."""
    priced = [index for index, segment in enumerate(segments) if segment.cost is not None]
    if target <= 0 or not priced:
        return [], max(target, 0)
    length = segments[priced[0]].seconds
    count = -(-target // length)
    chosen = sorted(sorted(priced, key=lambda index: (segments[index].cost, index))[:count])
    return chosen, max(0, target - length * len(chosen))


class _Space:
    """The states of _solve(): (run time capped at the target, open block length capped at min_run, new starts used) in units
    of the greatest common divisor of the segment lengths, each packed into one int, and the moves between them."""

    def __init__(self, segments: list[_Segment], target: int, min_run: int, limit: int | None, forced: int,
                 use_unpriced: bool) -> None:
        unit = 0
        for segment in segments:
            unit = math.gcd(unit, segment.seconds)
        self.unit = unit = unit or 1
        self.segments = segments
        self.lengths = [segment.seconds // unit for segment in segments]
        self.goal = -(-max(target, 0) // unit)  # the target in units, rounded up
        self.need_block = -(-min_run // unit) if min_run > 0 else 0
        self.cap = max(self.need_block, 1)
        # never more blocks than segments: the same plans, fewer states
        self.limit = None if limit is None else min(limit, len(segments))
        self.starts_range = 1 if self.limit is None else self.limit + 1
        self.stride = (self.cap + 1) * self.starts_range
        self.forced = forced
        self.use_unpriced = use_unpriced

    def start(self, running: bool) -> int:
        return (self.cap if running else 0) * self.starts_range

    def moves(self, state: int, index: int) -> list[tuple[bool, int]]:
        """(run, the state after) of every move allowed from `state` at segment `index`: idle first, then run."""
        stride, starts_range, need_block, cap, limit = self.stride, self.starts_range, self.need_block, self.cap, self.limit
        done, rest = divmod(state, stride)
        block, used = divmod(rest, starts_range)
        length = self.lengths[index]
        must = index < self.forced
        result = []
        if not must and (block == 0 or block >= need_block):
            result.append((False, done * stride + used))
        if (must or self.segments[index].cost is not None or self.use_unpriced) and (must or done < self.goal or 0 < block < need_block):
            reached = min(self.goal, done + length) * stride
            if block:
                result.append((True, reached + min(cap, block + length) * starts_range + used))
            elif limit is None:
                result.append((True, reached + min(cap, length) * starts_range + used))
            elif used < limit:
                result.append((True, reached + min(cap, length) * starts_range + used + 1))
        return result

    def can_run(self, index: int) -> bool:
        return index < self.forced or self.segments[index].cost is not None or self.use_unpriced

    def layers(self, start: int, max_states: int | None = None) -> list[set[int]] | None:
        """The reachable states of every layer; None as soon as there are more than `max_states` in all. The same moves as
        moves(), written out: this loop is most of the work."""
        stride, starts_range, need_block, cap, limit, goal = self.stride, self.starts_range, self.need_block, self.cap, self.limit, self.goal
        layers: list[set[int]] = [{start}]
        total = 1
        for index, length in enumerate(self.lengths):
            must = index < self.forced
            can_run = self.can_run(index)
            first = min(cap, length) * starts_range
            reach: set[int] = set()
            add = reach.add
            for state in layers[-1]:
                done, rest = divmod(state, stride)
                block, used = divmod(rest, starts_range)
                if not must and (block == 0 or block >= need_block):
                    add(done * stride + used)
                if can_run and (must or done < goal or 0 < block < need_block):
                    reached = min(goal, done + length) * stride
                    if block:
                        add(reached + min(cap, block + length) * starts_range + used)
                    elif limit is None:
                        add(reached + first + used)
                    elif used < limit:
                        add(reached + first + used + 1)
            layers.append(reach)
            total += len(reach)
            if max_states is not None and total > max_states:
                return None
        return layers


def _solve(segments: list[_Segment], target: int, min_run: int, limit: int | None, running: bool, forced: int,
           use_unpriced: bool = False, stats: dict | None = None) -> tuple[list[int], int]:
    """Choose whole segments: least shortfall below `target` first, then the least cost, then the least run time, then the
    earliest plan. Returns (chosen indices, shortfall in seconds).

    Rules: every block lasts at least `min_run` seconds (a block that ends at an unpriced segment or the window end must
    have reached it); at most `limit` new blocks (None = unlimited); a running block continues without a new start and
    counts as having reached min_run, while its first `forced` segments must be chosen (the min run lock, priced or not);
    a segment is only chosen while the run time is below `target` or the open block is below min_run, so the overshoot is
    at most one segment except where min_run forces more. Unpriced segments are only chosen when forced, or with
    `use_unpriced` (the capacity check: as if every time got a price).

    Dynamic programming over (run time capped at target, open block length capped at min_run, new starts used), counted in
    units of the greatest common divisor of the segment lengths (exact: a sum of segments reaches target or min_run exactly
    when its units reach them rounded up). The states of a layer are packed into one int each, every layer's reachable
    states are kept until the backward pass has used them, and of the decisions only the states that run are kept. The best
    value of every reachable state is found backwards, and the plan is read forwards preferring 'run' on a tie, so of equal
    plans the one that runs earlier wins. `stats`, when given, gets the number of states visited ("states")."""
    count = len(segments)
    target = max(target, 0)
    space = _Space(segments, target, min_run, limit, forced, use_unpriced)
    goal, stride, starts_range, need_block, cap, unit = space.goal, space.stride, space.starts_range, space.need_block, space.cap, space.unit
    limit = space.limit
    start = space.start(running)
    layers = space.layers(start)
    if stats is not None:
        stats["states"] = sum(len(layer) for layer in layers)

    best: dict[int, tuple[int, int, int]] = {
        state: (goal - state // stride, 0, 0) for state in layers.pop() if not 0 < (state % stride) // starts_range < need_block
    }
    runs: list[set[int]] = [set() for _ in range(count)]
    for index in range(count - 1, -1, -1):
        # the moves of _Space.moves(), written out (idle first; 'run' wins a tie)
        cost = segments[index].cost or 0
        length = space.lengths[index]
        must = index < forced
        can_run = space.can_run(index)
        first = min(cap, length) * starts_range
        here: dict[int, tuple[int, int, int]] = {}
        running_here = runs[index]
        get = best.get
        for state in layers.pop():  # this layer is not needed again
            done, rest = divmod(state, stride)
            block, used = divmod(rest, starts_range)
            value = get(done * stride + used) if not must and (block == 0 or block >= need_block) else None
            run_it = False
            if can_run and (must or done < goal or 0 < block < need_block):
                reached = min(goal, done + length) * stride
                if block:
                    following = get(reached + min(cap, block + length) * starts_range + used)
                elif limit is None:
                    following = get(reached + first + used)
                elif used < limit:
                    following = get(reached + first + used + 1)
                else:
                    following = None
                if following is not None:
                    following = (following[0], following[1] + cost, following[2] + length)
                    if value is None or following <= value:
                        value, run_it = following, True
            if value is not None:
                here[state] = value
                if run_it:
                    running_here.add(state)
        best = here

    if start not in best:  # cannot happen: not running is always valid, a running block may always stop after the lock
        return [], target
    chosen: list[int] = []
    state = start
    for index in range(count):  # every state on the best path has a valid move: read the decisions forwards
        run_it = state in runs[index]
        state = next(after for run, after in space.moves(state, index) if run == run_it)
        if run_it:
            chosen.append(index)
    final_short = best[start][0]
    return chosen, 0 if final_short <= 0 else target - (goal - final_short) * unit


def _state_bound(segments: list[_Segment], target: int, min_run: int, limit: int | None) -> int:
    """A quick upper bound of the states _solve() visits over all its layers: (segments + 1) x the distinct run times (sums
    of segments capped at target) x the distinct open block lengths (capped at min_run) x the start counts. Every segment is
    counted (the capacity check may take unpriced ones). Counting stops once the bound is over STATE_BUDGET (STATE_BUDGET + 1
    is returned then), so it stays cheap however fine the grid is."""
    count = len(segments)
    starts = 1 if limit is None else min(limit, count) + 1
    cap = max(min_run, 1)
    target = max(target, 0)
    done: set[int] = {0}
    block: set[int] = {0, cap}
    for segment in segments:
        done |= {min(target, value + segment.seconds) for value in done}
        block |= {min(cap, value + segment.seconds) for value in block}
        if (count + 1) * len(done) * len(block) * starts > STATE_BUDGET:
            return STATE_BUDGET + 1
    return (count + 1) * len(done) * len(block) * starts


def _state_estimate(segments: list[_Segment], target: int, min_run: int, limit: int | None, running: bool,
                    lock_end: datetime.datetime | None) -> int:
    """The states the largest optimizer run of a plan (the capacity check, which may also take time without a price) visits:
    the quick bound when it is within STATE_BUDGET, else the reachable states counted, stopping at STATE_BUDGET + 1. Every
    other run of the same plan has at most as many (a lower target or fewer starts merge or drop states)."""
    bound = _state_bound(segments, target, min_run, limit)
    if bound <= STATE_BUDGET:
        return bound
    forced = 0 if lock_end is None else sum(1 for segment in segments if segment.start < lock_end)
    space = _Space(segments, target, min_run, limit, forced, True)
    layers = space.layers(space.start(running), STATE_BUDGET)
    return STATE_BUDGET + 1 if layers is None else sum(len(layer) for layer in layers)


def _merge(group: list[_Segment]) -> _Segment:
    """Neighbouring segments as one: the time-weighted mean price (the cost keys are summed, so the cost stays exact), or no
    price when any part has none."""
    if len(group) == 1:
        return group[0]
    seconds = sum(segment.seconds for segment in group)
    if any(segment.cost is None for segment in group):
        return _Segment(group[0].start, group[-1].end, seconds, None, None)
    price = sum(segment.price * segment.seconds for segment in group) / seconds
    return _Segment(group[0].start, group[-1].end, seconds, price, sum(segment.cost for segment in group))


def _coarsen(segments: list[_Segment], span: int, origin: datetime.datetime, lock_end: datetime.datetime | None,
             mixed: bool) -> list[_Segment]:
    """The segments in groups of `span` seconds of wall-clock time counted from `origin` (the window start, so a group does
    not move from one plan to the next), on the original slot edges. A group never crosses the end of the min run lock or
    the window. Only priced segments are merged, or with `mixed` (the last resort) also time without a price with a priced
    neighbour, which then counts as without a price (never as cheap)."""
    groups: list[list[_Segment]] = []
    keys: list[tuple[int, bool]] = []
    for segment in segments:
        key = (int((segment.start - origin).total_seconds()) // span, lock_end is not None and segment.start < lock_end)
        if groups and keys[-1] == key and (mixed or (segment.cost is not None and groups[-1][-1].cost is not None)):
            groups[-1].append(segment)
        else:
            groups.append([segment])
            keys.append(key)
    return [_merge(group) for group in groups]


def _grid(segments: list[_Segment]) -> int:
    """The price grid in seconds: the most common length of a priced segment (the shorter on a tie), in whole minutes."""
    lengths = Counter(segment.seconds for segment in segments if segment.cost is not None)
    grid = max(lengths, key=lambda length: (lengths[length], -length)) if lengths else 60
    return max(grid - grid % 60, 60)


def _span(segments: list[_Segment], target: int, min_run: int, limit: int | None, running: bool, grid: int,
          window_start: datetime.datetime, window_end: datetime.datetime, lock_end: datetime.datetime | None,
          start: tuple[int, bool] | None = None) -> tuple[int | None, bool]:
    """The group length in seconds and whether time without a price is merged too (None, False: every segment on its own) for
    which _state_estimate() is within STATE_BUDGET.

    Over the budget, neighbouring priced slots are merged into groups of 2, 4, 8, 16 ... grid slots (powers of two, counted
    from the window start: a coarser grouping is always made of whole finer groups, so when the length changes the edges of
    the plan stay edges); only when merging priced slots alone can't get there (time without a price between nearly every
    slot) is time without a price merged with them, as time without a price (the last resort). `start`, when given, is the
    least grouping to try (never finer). A group as long as the window always fits, so this ends. Deterministic.

    Work: every try that fails costs one count of up to STATE_BUDGET states; the quick bound (_state_bound()) settles most
    tries without counting, and a grouping that leaves the same segments as the try before is not counted again."""
    span, mixed = start if start is not None else (None, False)
    if span is None and _state_estimate(segments, target, min_run, limit, running, lock_end) <= STATE_BUDGET:
        return None, False
    window = int((window_end - window_start).total_seconds())
    tried = segments
    for merge_unpriced in (False, True):
        if mixed and not merge_unpriced:
            continue
        if span is None:
            factor = 1
        elif merge_unpriced == mixed:
            factor = span // grid  # this grouping was over the budget: coarser from here
        else:
            factor = max(1, span // grid // 2)  # time without a price merged too, from the same length
        while True:
            factor *= 2
            coarse = _coarsen(segments, grid * factor, window_start, lock_end, merge_unpriced)
            if coarse != tried and _state_estimate(coarse, target, min_run, limit, running, lock_end) <= STATE_BUDGET:
                return grid * factor, merge_unpriced
            tried = coarse  # the same segments as the last try are not counted again
            if grid * factor > window:
                break  # one group per side of the lock end: nothing more to merge this way
    return grid * factor, True  # not reached: a group as long as the window leaves at most four segments


def _within_budget(segments: list[_Segment], target: int, min_run: int, limit: int | None, running: bool,
                   window_start: datetime.datetime, window_end: datetime.datetime, lock_end: datetime.datetime | None,
                   whole: tuple[list[_Segment], int, int | None] | None = None) -> tuple[list[_Segment], int | None, bool]:
    """The segments the optimizer can plan within STATE_BUDGET, the group length in minutes (None: not coarsened) and whether
    time without a price was merged (the last resort, see _span()).

    The grouping is chosen for the whole window instance (`whole`: its segments from the window start, the full need and all
    its starts), so it depends on the prices and the settings only, not on how far the window has gone: plans made a few
    minutes apart are made on the same groups. Only when the plan from now is still over the budget (a running block's lock,
    which splits a group) is it made coarser still, never finer."""
    if whole is None:
        span, mixed = _span(segments, target, min_run, limit, running, _grid(segments), window_start, window_end, lock_end)
    else:
        whole_segments, whole_target, whole_limit = whole
        grid = _grid(whole_segments)
        span, mixed = _span(whole_segments, whole_target, min_run, whole_limit, False, grid, window_start, window_end, None)
        coarse = segments if span is None else _coarsen(segments, span, window_start, lock_end, mixed)
        if _state_estimate(coarse, target, min_run, limit, running, lock_end) > STATE_BUDGET:
            span, mixed = _span(segments, target, min_run, limit, running, grid, window_start, window_end, lock_end, (span, mixed))
    if span is None:
        return segments, None, False
    return _coarsen(segments, span, window_start, lock_end, mixed), span // 60, mixed


def _plan(segments: list[_Segment], target: int, min_run: int, limit: int | None, running: bool, forced: int) -> tuple[list[int], int]:
    """The fast path when nothing constrains the choice, else the dynamic programme."""
    lengths = {segment.seconds for segment in segments if segment.cost is not None}
    if min_run == 0 and limit is None and forced == 0 and len(lengths) <= 1:
        return _cheapest(segments, target)
    return _solve(segments, target, min_run, limit, running, forced)


# ---------------------------------------------------------------------- #
# The plan
# ---------------------------------------------------------------------- #


def plan_flexible(now: datetime.datetime, slots: Sequence[PriceSlot], settings: FlexibleSettings, state: RunState | None,
                  *, tz: datetime.tzinfo | None = None,
                  window: tuple[datetime.datetime, datetime.datetime] | None = None) -> FlexiblePlan:
    """Plan the runs of the current window instance (or the next one when `now` is outside the window).

    `now` and the slots are naive local times (aware ones are converted to `tz` when given). `tz`, optional, is the
    Home Assistant time zone: it makes the spring DST hole count as no time and the running block's elapsed time real time.
    `window`, optional, is the window instance to plan (naive local bounds, see window_instance()): the runtime keeps its
    instance in real time and passes it, with an aware `now`, so the wall clock going back in the autumn can't pick another
    one; whether `now` is inside it is then decided in real time (real_time()). RunState.running_since may be aware too.
    Bad data never raises: empty, unordered, overlapping or unpriced slots and NaN/inf prices give a valid plan; invalid
    settings give status invalid_settings (see settings_errors()). Only a `now` that is no datetime, and an aware running_since without `tz`, raise ValueError.

    Rules:
     1. Window: the given `window`, else current_window(). When `now` is outside the window the state belongs to an instance that has ended and is
        ignored (need = hours, nothing running); the runtime resets its RunState when plan.window_start changes.
     2. need = hours x 3600 - done_seconds (NaN or negative done_seconds counts as 0: plan more, never less). A need below
        NEED_TOLERANCE_SECONDS is done: status done, no runs (except the min run lock, rule 6).
     3. Candidates: the slots with a real price in [max(now, window start), window end), clipped to it.
     4. Unpriced time (a hole, or after the last known slot): with none at all, no_prices (waiting outside the window).
        Otherwise mandatory = max(0, need - unpriced time): the run time that has to lie in known slots in every
        possible plan (the unpriced time is an upper bound of what it could hold, also under min_run and max_starts,
        since a block can join an unpriced stretch with known slots). Only mandatory is planned, in the cheapest known
        slots, with mandatory_only=True and status prices_pending; mandatory 0 gives no runs.
        Conservative under constraints: blocks in known slots must reach min_run themselves (a block may not lean on
        unknown time to reach it), and one start is kept for the unpriced rest. When no start can be spared (contiguous
        not started, or the last allowed start) or mandatory does not fit in known slots under the rules, nothing is
        planned (waiting_for_prices_constraints): no runs rather than a wrong plan. A running block with no start left
        must carry the whole rest, so it continues through the known slots after it (continue_running_block).
     5. Optimizer: least cost sum(price x duration) of whole slots with run time >= need; overshoot at most one slot
        (more only where min_run forces a longer block, e.g. need 20 min with min_run 60); on equal cost the shorter run
        time, then the earlier plan. Negative and zero prices are real prices; no slot is added beyond need (no extra run
        for a negative price).
     6. Min run lock: a running block that has run less than min_run (real time from running_since) continues until
        min_run is reached (to the end of the priced slot it ends in; through time without a price only until the lock
        ends; also when the need is covered: the lock protects the device from flapping), within the window. Past min_run the plan may stop it. Continuing it is not a
        new start (starts_used already counts it).
     7. When the window cannot hold the need even with every unpriced time priced (min_run, max_starts, the time left),
        everything that fits in known slots is planned, status insufficient_window (window_too_short or no_starts_left).
     8. remaining_seconds = need - planned_seconds (>= 0).
     9. DST: see the module docstring.
    10. Work budget: when the optimizer's states could exceed STATE_BUDGET (a fine grid with a long need, min run time and
        many starts), neighbouring slots are planned as groups (_within_budget(); time-weighted mean price, on the original
        slot edges, never across time without a price, the end of the lock or the window), and resolution_minutes is the
        group length: 2, 4, 8 ... grid slots counted from the window start, chosen for the whole window instance (its
        prices and the settings), so plans made as the window goes on use the same groups. The rules above hold for the
        groups; only the choice is coarser. Grouping only priced slots never makes a window insufficient that could hold the
        need slot by slot (a valid plan stays valid on the groups that contain it). Only when that can't get within the
        budget (time without a price between nearly every slot) is time without a price merged too, which can leave priced
        time unused: then a plan that waits (prices_pending, no_prices, waiting) has the reason work_budget.
    """
    given = now
    now = _local(now, tz)
    if now is None:
        raise ValueError("now must be a datetime")
    errors = settings_errors(settings)
    if errors:
        return FlexiblePlan(now, now, (), STATUS_INVALID, errors[0], 0.0, 0.0, 0.0, False, None, None)

    since_raw = getattr(state, "running_since", None)
    if tz is None and isinstance(since_raw, datetime.datetime) and since_raw.tzinfo is not None:
        # an aware start has no wall-clock time without a zone: read as one, it would count the lock in the wrong hours
        raise ValueError("an aware running_since needs tz")
    # the real moment of now (an aware `now` keeps which pass of the repeated autumn hour it is in)
    now_real = None if tz is None else (given.astimezone(_UTC) if given.tzinfo is not None else real_time(now, tz))
    bounds = tuple(window) if isinstance(window, (tuple, list)) and len(window) == 2 else ()
    if len(bounds) == 2 and all(isinstance(bound, datetime.datetime) and bound.tzinfo is None for bound in bounds) and bounds[0] < bounds[1]:
        window_start, window_end = bounds
        if now_real is not None:
            inside = real_time(window_start, tz) <= now_real < real_time(window_end, tz)
        else:
            inside = window_start <= now < window_end
    else:
        window_start, window_end = current_window(now, settings.window_start, settings.window_end)
        inside = window_start <= now < window_end
    done = _number(getattr(state, "done_seconds", None)) if inside else None
    done = max(done or 0.0, 0.0)
    starts = getattr(state, "starts_used", 0) if inside else 0
    starts = starts if isinstance(starts, int) and not isinstance(starts, bool) and starts > 0 else 0
    since_given = getattr(state, "running_since", None) if inside else None
    running_since = _local(since_given, tz)
    running = running_since is not None

    need = max(0.0, float(settings.hours) * 3600 - done)
    if need < NEED_TOLERANCE_SECONDS:
        need = 0.0
    target = int(math.ceil(need))
    min_run = int(round(float(settings.min_run_minutes) * 60))
    total = 1 if settings.contiguous else (settings.max_starts or None)
    limit = None if total is None else max(0, total - starts)

    slots_clean = _clean_slots(slots, tz)
    known_ends = [min(end, window_end) for start, end, price in slots_clean
                  if price is not None and start < window_end and end > window_start]
    known_until = max(known_ends) if known_ends else None
    lock_end = None
    if running and min_run > 0:
        if now_real is not None:
            since_real = since_given.astimezone(_UTC) if since_given.tzinfo is not None else real_time(running_since, tz)
            elapsed = max(0.0, (now_real - since_real).total_seconds())
        else:
            elapsed = max(0.0, _real_seconds(running_since, now, tz))
        if elapsed < min_run:
            if now_real is None:
                lock_end = _add_real(now, min_run - elapsed, tz)
            else:
                end_real = now_real + datetime.timedelta(seconds=min_run - elapsed)
                lock_end = end_real.astimezone(tz).replace(tzinfo=None)
                change = offset_change(now_real, end_real, tz)
                if change is not None and change.astimezone(tz).utcoffset() < now_real.astimezone(tz).utcoffset():
                    # the lock goes on over the wall clock going back (autumn): in this plan to the end of the first pass, also when
                    # the naive end of the lock is still before now's wall clock time (the runtime plans again at the change, with
                    # the lock that is left)
                    first_end = (change - datetime.timedelta(microseconds=1)).astimezone(tz).replace(tzinfo=None)
                    lock_end = max(lock_end, first_end.replace(microsecond=0) + datetime.timedelta(seconds=1))
    # inside the window the timeline starts now: in the second pass of the repeated autumn hour the wall clock can be before
    # the wall-clock start of a window that really began in the first pass
    segments = _timeline(now if inside else window_start, window_end, slots_clean, tz, lock_end,
                         begin_real=now_real if inside else None)
    whole = (_timeline(window_start, window_end, slots_clean, tz), int(math.ceil(float(settings.hours) * 3600)), total)
    segments, resolution, merged_unpriced = _within_budget(segments, target, min_run, limit, running, window_start, window_end,
                                                           lock_end, whole)
    forced = 0 if lock_end is None else sum(1 for segment in segments if segment.start < lock_end)

    def result(chosen: list[int], status: str, reason: str | None, mandatory_only: bool = False) -> FlexiblePlan:
        if not inside and not chosen and status in (STATUS_NO_PRICES, STATUS_PRICES_PENDING):
            status = STATUS_WAITING
            reason = "window_not_priced" if reason == "no_real_prices" else reason
        if merged_unpriced and status in (STATUS_NO_PRICES, STATUS_PRICES_PENDING, STATUS_WAITING):
            reason = "work_budget"  # priced time was merged with time without a price (rule 10), not prices still to come
        runs: list[list[datetime.datetime]] = []
        previous = None
        for index in chosen:
            if previous is not None and index == previous + 1:
                runs[-1][1] = segments[index].end
            else:
                begin = segments[index].start
                if index == 0 and running:  # never after now (the second pass of the repeated autumn hour)
                    begin = min(max(running_since, window_start), begin)
                runs.append([begin, segments[index].end])
            previous = index
        planned = float(sum(segments[index].seconds for index in chosen))
        prices = [segments[index].price for index in chosen]
        cost = None
        if chosen and all(price is not None for price in prices):
            cost = sum(segments[index].price * segments[index].seconds / 3600 for index in chosen)
        return FlexiblePlan(window_start, window_end, tuple((begin, end) for begin, end in runs), status, reason,
                            need, planned, max(0.0, need - planned), mandatory_only, cost, known_until, resolution)

    def lock_only() -> list[int]:
        return _solve(segments, 0, min_run, limit, running, forced)[0] if forced else []

    if target == 0:
        return result(lock_only(), STATUS_DONE, "min_run_lock" if forced else "need_covered")

    priced = [segment for segment in segments if segment.cost is not None]
    if not priced:
        return result(lock_only(), STATUS_NO_PRICES, "no_real_prices")

    unpriced = sum(segment.seconds for segment in segments if segment.cost is None)
    short_reason = "no_starts_left" if limit == 0 and not running else "window_too_short"
    if unpriced == 0:
        chosen, shortfall = _plan(segments, target, min_run, limit, running, forced)
        if shortfall > 0:
            return result(chosen, STATUS_INSUFFICIENT, short_reason)
        return result(chosen, STATUS_PLANNED, None)

    # part of the window has no price yet: first, could the window hold the need at all if every time got a price?
    if min_run == 0 and limit is None:
        shortfall = max(0, target - sum(segment.seconds for segment in segments))
    else:
        shortfall = _solve(segments, target, min_run, limit, running, forced, use_unpriced=True)[1]
    if shortfall > 0:
        chosen, _short = _plan(segments, target, min_run, limit, running, forced)
        return result(chosen, STATUS_INSUFFICIENT, short_reason)

    mandatory = max(0, target - unpriced)
    if mandatory == 0:
        return result(lock_only(), STATUS_PRICES_PENDING, "waiting_for_prices", True)
    if limit == 0:
        # running (else the capacity check failed) with no start left: the block must carry the whole rest, so it goes on
        # through the known slots after it
        chosen, _short = _solve(segments, target, min_run, 0, running, forced)
        return result(chosen, STATUS_PRICES_PENDING, "continue_running_block", True)
    keep = None if limit is None else limit - 1  # one start kept for the time without a price
    chosen, shortfall = _plan(segments, mandatory, min_run, keep, running, forced)
    if shortfall > 0:
        return result(lock_only(), STATUS_PRICES_PENDING, "waiting_for_prices_constraints", True)
    return result(chosen, STATUS_PRICES_PENDING, "waiting_for_prices", True)
