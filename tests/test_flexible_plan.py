"""Planning of a flexible load (utils/flexible/): pure functions, no Home Assistant fixtures."""
from __future__ import annotations

import datetime
import math
import random
import time
from zoneinfo import ZoneInfo

import pytest

from custom_components.battmind.const import FLEXIBLE_HOURS_RANGE, FLEXIBLE_MAX_STARTS_MAX, FLEXIBLE_MIN_RUN_MAX
from custom_components.battmind.utils import flexible
from custom_components.battmind.utils.flexible import (
    FlexibleSettings,
    PriceSlot,
    RunState,
    _cheapest,
    _Segment,
    current_window,
    plan_flexible,
    settings_errors,
)
from custom_components.battmind.utils.flexible import solver as flexible_solver
from custom_components.battmind.utils.flexible.solver import _solve

DAY = datetime.date(2026, 12, 17)
CPH = ZoneInfo("Europe/Copenhagen")
IDLE = RunState(0.0, None, 0)


def at(hour: int, minute: int = 0, day: datetime.date = DAY) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def hourly(start: datetime.datetime, prices) -> list[PriceSlot]:
    """Consecutive hourly slots from start (no DST: only for days without a change)."""
    return [PriceSlot(start + datetime.timedelta(hours=i), start + datetime.timedelta(hours=i + 1), price)
            for i, price in enumerate(prices)]


def local_hours(start: datetime.datetime, end: datetime.datetime, tz) -> list[datetime.datetime]:
    """The clock hours between two naive local times, each once (like engine/live_values.day_hours)."""
    moment = start.replace(tzinfo=tz).astimezone(datetime.timezone.utc)
    stop = end.replace(tzinfo=tz).astimezone(datetime.timezone.utc)
    hours: list[datetime.datetime] = []
    while moment < stop:
        local = moment.astimezone(tz).replace(tzinfo=None)
        if local not in hours:
            hours.append(local)
        moment += datetime.timedelta(hours=1)
    return hours


def dst_slots(start: datetime.datetime, end: datetime.datetime, tz, price_of) -> list[PriceSlot]:
    """One slot per price key (clock hour), each [hour, hour + 1 h) in naive local time, as the common grid gives them."""
    return [PriceSlot(hour, hour + datetime.timedelta(hours=1), price_of(hour)) for hour in local_hours(start, end, tz)]


def settings(hours, start=(8, 0), end=(16, 0), **kwargs) -> FlexibleSettings:
    return FlexibleSettings(hours, datetime.time(*start), datetime.time(*end), **kwargs)


# eight hours from 08:00 to 16:00
PRICES = [5, 1, 4, 2, 3, 9, 0.5, 7]


# ---------------------------------------------------------------------- #
# The window
# ---------------------------------------------------------------------- #


def test_current_window_same_day():
    start, end = datetime.time(8), datetime.time(16)
    assert current_window(at(10), start, end) == (at(8), at(16))
    assert current_window(at(8), start, end) == (at(8), at(16))
    assert current_window(at(7), start, end) == (at(8), at(16))
    # now == window_end is outside: the next instance
    nxt = DAY + datetime.timedelta(days=1)
    assert current_window(at(16), start, end) == (at(8, day=nxt), at(16, day=nxt))


def test_current_window_crosses_midnight():
    start, end = datetime.time(22), datetime.time(7)
    nxt = DAY + datetime.timedelta(days=1)
    prev = DAY - datetime.timedelta(days=1)
    assert current_window(at(23), start, end) == (at(22), at(7, day=nxt))
    assert current_window(at(3), start, end) == (at(22, day=prev), at(7))
    assert current_window(at(12), start, end) == (at(22), at(7, day=nxt))
    assert current_window(at(7), start, end) == (at(22), at(7, day=nxt))


def test_current_window_whole_day_from_start_time():
    start = datetime.time(6)
    nxt = DAY + datetime.timedelta(days=1)
    prev = DAY - datetime.timedelta(days=1)
    assert current_window(at(5), start, start) == (at(6, day=prev), at(6))
    assert current_window(at(6), start, start) == (at(6), at(6, day=nxt))


def test_current_window_on_dst_days_uses_calendar_days():
    midnight = datetime.time(0)
    autumn = datetime.date(2026, 10, 25)
    spring = datetime.date(2027, 3, 28)
    assert current_window(at(12, day=autumn), midnight, midnight) == (at(0, day=autumn), at(0, day=autumn + datetime.timedelta(days=1)))
    assert current_window(at(12, day=spring), midnight, midnight) == (at(0, day=spring), at(0, day=spring + datetime.timedelta(days=1)))


UTC = datetime.timezone.utc


def test_window_edges_in_real_time():
    # a time of the repeated autumn hour is its first moment, one of the missing spring hour the jump (not 03:30)
    assert flexible.real_time(at(2, 30, day=datetime.date(2026, 10, 25)), CPH) == datetime.datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert flexible.real_time(at(2, 30, day=datetime.date(2027, 3, 28)), CPH) == datetime.datetime(2027, 3, 28, 1, 0, tzinfo=UTC)
    assert flexible.real_time(at(2, 0, day=datetime.date(2027, 3, 28)), CPH) == datetime.datetime(2027, 3, 28, 1, 0, tzinfo=UTC)
    assert flexible.real_time(at(8), CPH) == datetime.datetime(2026, 12, 17, 7, 0, tzinfo=UTC)


@pytest.mark.parametrize("day", [datetime.date(2026, 10, 25), datetime.date(2027, 3, 28)])
@pytest.mark.parametrize("bounds", [((22, 0), (2, 30)), ((2, 30), (6, 0)), ((2, 30), (2, 30)), ((2, 0), (2, 30)), ((0, 0), (0, 0))])
def test_window_instances_follow_real_time(day, bounds):
    """Every 5 minutes over the change: the instance contains now or is the next; it never goes back; a new one begins only
    when the last has really ended; a whole-day window has no gap between its instances."""
    window_start, window_end = datetime.time(*bounds[0]), datetime.time(*bounds[1])
    moment = datetime.datetime.combine(day - datetime.timedelta(days=2), datetime.time(), tzinfo=CPH).astimezone(UTC)
    stop = moment + datetime.timedelta(days=4)
    previous = None
    while moment < stop:
        start, end = flexible.window_instance(moment, window_start, window_end, CPH)
        real_start, real_end = flexible.real_time(start, CPH), flexible.real_time(end, CPH)
        assert real_start < real_end and moment < real_end
        if previous is not None and start != previous[0]:
            assert start > previous[0] and moment >= flexible.real_time(previous[1], CPH)
            if window_start == window_end:
                assert real_start == flexible.real_time(previous[1], CPH)  # no gap
        previous = (start, end)
        moment += datetime.timedelta(minutes=5)


def test_the_second_pass_of_the_repeated_hour_is_inside_a_window_that_began_in_the_first():
    day = datetime.date(2026, 10, 25)
    # one price per wall-clock quarter (the repeated hour has one key per quarter)
    slots = [PriceSlot(at(2, 0, day=day) + datetime.timedelta(minutes=15 * i), at(2, 15, day=day) + datetime.timedelta(minutes=15 * i),
                       0.1 if i < 6 else 3.0) for i in range(16)]
    cfg = settings(1, start=(2, 30), end=(6, 0), min_run_minutes=60, contiguous=True)
    now = datetime.datetime(2026, 10, 25, 1, 10, tzinfo=UTC)  # 02:10 CET, the second pass; the block began at 02:30 CEST
    state = RunState(40 * 60, datetime.datetime(2026, 10, 25, 0, 30, tzinfo=UTC), 1)
    plan = plan_flexible(now, slots, cfg, state, tz=CPH, window=(at(2, 30, day=day), at(6, day=day)))
    # inside (real time), the same block: its lock goes on 20 real minutes, to 02:30 CET, and covers the need
    assert plan.status == "planned" and plan.need_seconds == 20 * 60
    assert plan.runs == ((at(2, 10, day=day), at(2, 30, day=day)),)
    # the wall clock alone (no window given) would take it for the time before the window: the block and its lock lost
    naive = plan_flexible(now, slots, cfg, state, tz=CPH)
    assert naive.need_seconds == 3600 and naive.runs[0][0] >= at(2, 30, day=day)


# ---------------------------------------------------------------------- #
# The optimizer
# ---------------------------------------------------------------------- #


def test_cheapest_hours_without_constraints():
    plan = plan_flexible(at(8), hourly(at(8), PRICES), settings(3), IDLE)
    assert plan.status == "planned"
    assert plan.reason is None
    assert plan.runs == ((at(9), at(10)), (at(11), at(12)), (at(14), at(15)))
    assert plan.planned_seconds == 3 * 3600
    assert plan.remaining_seconds == 0
    assert plan.cost_index == pytest.approx(3.5)
    assert plan.known_until == at(16)
    assert plan.mandatory_only is False


def test_contiguous_picks_cheapest_block_earliest_on_tie():
    # 09-11 and 11-13 both cost 5: the earlier wins
    plan = plan_flexible(at(8), hourly(at(8), PRICES), settings(2, contiguous=True), IDLE)
    assert plan.status == "planned"
    assert plan.runs == ((at(9), at(11)),)
    assert plan.cost_index == pytest.approx(5)


def test_min_run_skips_a_short_cheap_hour():
    prices = [9, 1, 9, 2, 2, 9, 9, 9]
    free = plan_flexible(at(8), hourly(at(8), prices), settings(2), IDLE)
    assert free.runs == ((at(9), at(10)), (at(11), at(12)))
    plan = plan_flexible(at(8), hourly(at(8), prices), settings(2, min_run_minutes=120), IDLE)
    assert plan.runs == ((at(11), at(13)),)
    assert plan.cost_index == pytest.approx(4)


def test_max_starts_limits_blocks():
    prices = [1, 9, 1, 9, 1, 9, 1, 9]
    free = plan_flexible(at(8), hourly(at(8), prices), settings(3), IDLE)
    assert len(free.runs) == 3
    plan = plan_flexible(at(8), hourly(at(8), prices), settings(3, max_starts=2), IDLE)
    assert len(plan.runs) <= 2
    assert plan.cost_index == pytest.approx(11)
    assert plan.runs == ((at(8), at(11)),)  # the earliest of the plans that cost 11


def test_window_over_midnight():
    nxt = DAY + datetime.timedelta(days=1)
    slots = hourly(at(22), [3, 3, 2, 1, 1, 2, 3, 3])
    cfg = settings(2, start=(22, 0), end=(6, 0))
    plan = plan_flexible(at(21), slots, cfg, IDLE)
    assert (plan.window_start, plan.window_end) == (at(22), at(6, day=nxt))
    assert plan.runs == ((at(1, day=nxt), at(3, day=nxt)),)
    assert plan.status == "planned"
    inside = plan_flexible(at(0, 30, day=nxt), slots, cfg, IDLE)
    assert inside.window_start == at(22)
    assert inside.runs == ((at(1, day=nxt), at(3, day=nxt)),)


def test_whole_day_window():
    prices = [5.0] * 24
    prices[13] = 1.0
    cfg = settings(1, start=(0, 0), end=(0, 0))
    plan = plan_flexible(at(10), hourly(at(0), prices), cfg, IDLE)
    assert (plan.window_start, plan.window_end) == (at(0), at(0, day=DAY + datetime.timedelta(days=1)))
    assert plan.runs == ((at(13), at(14)),)


def test_done_seconds_reduce_need():
    plan = plan_flexible(at(8), hourly(at(8), PRICES), settings(3), RunState(2 * 3600, None, 2))
    assert plan.need_seconds == 3600
    assert plan.runs == ((at(14), at(15)),)


def test_need_covered_is_done():
    plan = plan_flexible(at(10), hourly(at(8), PRICES), settings(3), RunState(3 * 3600 - 0.4, None, 3))
    assert plan.status == "done"
    assert plan.reason == "need_covered"
    assert plan.runs == ()
    assert plan.cost_index is None
    assert plan.remaining_seconds == 0


def test_state_of_an_ended_instance_is_ignored_outside_the_window():
    plan = plan_flexible(at(17), hourly(at(8, day=DAY + datetime.timedelta(days=1)), PRICES), settings(3),
                         RunState(3 * 3600, at(15), 4))
    assert plan.window_start == at(8, day=DAY + datetime.timedelta(days=1))
    assert plan.need_seconds == 3 * 3600
    assert plan.status == "planned"
    assert len(plan.runs) == 3


def test_negative_prices_are_cheap_and_add_no_extra_run():
    plan = plan_flexible(at(8), hourly(at(8), [1, -2, -1, -3, 0, 5, 5, 5]), settings(2), IDLE)
    assert plan.runs == ((at(9), at(10)), (at(11), at(12)))
    assert plan.planned_seconds == 2 * 3600  # the -1 hour between them is not added
    assert plan.cost_index == pytest.approx(-5)


def test_equal_prices_give_the_earliest_plan_whatever_the_input_order():
    slots = hourly(at(8), [1.0] * 8)
    shuffled = slots[:]
    random.Random(3).shuffle(shuffled)
    for cfg in (settings(2), settings(2, contiguous=True), settings(2, min_run_minutes=60, max_starts=2)):
        plan = plan_flexible(at(8), shuffled, cfg, IDLE)
        assert plan.runs == ((at(8), at(10)),)
        assert plan == plan_flexible(at(8), slots, cfg, IDLE)


def test_mixed_15_and_60_minute_slots():
    slots = [PriceSlot(at(8), at(9), 2.0)] + [
        PriceSlot(at(9, 15 * i), at(9, 15 * i) + datetime.timedelta(minutes=15), price) for i, price in enumerate([3, 1, 1, 3])
    ]
    cfg = settings(0.5, end=(10, 0))
    plan = plan_flexible(at(8), slots, cfg, IDLE)
    assert plan.runs == ((at(9, 15), at(9, 45)),)
    assert plan.cost_index == pytest.approx(0.5)
    longer = plan_flexible(at(8), slots, settings(1.25, end=(10, 0)), IDLE)
    assert longer.runs == ((at(8), at(9)), (at(9, 15), at(9, 30)))
    assert longer.cost_index == pytest.approx(2.25)


def test_overshoot_at_most_one_slot_and_min_run_may_force_more():
    plan = plan_flexible(at(8), hourly(at(8), PRICES), settings(70 / 60), IDLE)
    assert plan.planned_seconds == 2 * 3600  # 70 minutes in hourly slots
    assert plan.runs == ((at(9), at(10)), (at(14), at(15)))
    short = plan_flexible(at(8), hourly(at(8), PRICES), settings(0.25, min_run_minutes=120), IDLE)
    assert short.planned_seconds == 2 * 3600  # min run beats the overshoot rule
    assert short.runs == ((at(9), at(11)),)


def test_running_slot_counts_only_from_now():
    slots = hourly(at(8), [1, 2, 3, 4, 5, 6, 7, 8])
    plan = plan_flexible(at(8, 30), slots, settings(0.5), IDLE)
    assert plan.runs == ((at(8, 30), at(9)),)
    assert plan.planned_seconds == 1800
    assert plan.cost_index == pytest.approx(0.5)
    # one whole hour at 2 beats the half hour left of 08:00 plus an hour (overshoot)
    hour = plan_flexible(at(8, 30), slots, settings(1), IDLE)
    assert hour.runs == ((at(9), at(10)),)


# ---------------------------------------------------------------------- #
# Running block: the min run lock
# ---------------------------------------------------------------------- #


def test_running_block_below_min_run_continues_even_when_dear():
    prices = [1, 9, 9, 9, 1, 1, 1, 1]
    state = RunState(1800, at(8, 30), 1)
    plan = plan_flexible(at(9), hourly(at(8), prices), settings(3, min_run_minutes=60), state)
    assert plan.runs[0] == (at(8, 30), at(10))
    assert plan.runs == ((at(8, 30), at(10)), (at(12), at(14)))
    assert plan.status == "planned"


def test_running_block_past_min_run_may_stop():
    prices = [1, 9, 9, 9, 1, 1, 1, 1]
    state = RunState(3600, at(8), 1)
    plan = plan_flexible(at(9), hourly(at(8), prices), settings(3, min_run_minutes=60), state)
    assert plan.runs == ((at(12), at(14)),)


def test_min_run_lock_wins_over_done():
    state = RunState(3 * 3600, at(8, 45), 3)
    plan = plan_flexible(at(9), hourly(at(8), PRICES), settings(3, min_run_minutes=60), state)
    assert plan.status == "done"
    assert plan.reason == "min_run_lock"
    assert plan.runs == ((at(8, 45), at(10)),)
    assert plan.remaining_seconds == 0


def test_running_block_is_not_a_new_start():
    # contiguous, already started: restarting at the cheap hours would be a second block
    state = RunState(3600, at(8), 1)
    plan = plan_flexible(at(9), hourly(at(8), [1, 1, 9, 9, 0, 0, 0, 0]), settings(3, contiguous=True), state)
    assert plan.runs == ((at(8), at(11)),)
    assert plan.status == "planned"


def test_lock_through_unpriced_slot_has_no_cost_index():
    prices = [1, None, 2, 2, 2, 2, 2, 2]
    state = RunState(900, at(8, 45), 1)
    plan = plan_flexible(at(9), hourly(at(8), prices), settings(1, min_run_minutes=60), state)
    assert plan.runs == ((at(8, 45), at(9, 45)),)  # through the unpriced hour only until the lock ends
    assert plan.cost_index is None
    assert plan.status == "prices_pending"


@pytest.mark.parametrize(("done", "status"), [(1200, "prices_pending"), (3 * 3600, "done")])
def test_lock_takes_only_its_part_of_a_long_unpriced_stretch(done, status):
    # prices only until 10:00; the lock ends 10:30 and must not hold the load on until the window ends at 16:00
    state = RunState(done, at(9, 30), 1)
    plan = plan_flexible(at(9, 50), hourly(at(8), [1, 1]), settings(3, min_run_minutes=60), state)
    assert plan.status == status
    assert plan.runs == ((at(9, 30), at(10, 30)),)
    assert plan.planned_seconds == 2400
    assert plan.cost_index is None


# ---------------------------------------------------------------------- #
# Missing prices
# ---------------------------------------------------------------------- #


def test_no_prices_inside_and_waiting_outside():
    slots = hourly(at(8), [None] * 8)
    inside = plan_flexible(at(9), slots, settings(2), IDLE)
    assert (inside.status, inside.reason, inside.runs) == ("no_prices", "no_real_prices", ())
    assert inside.known_until is None
    outside = plan_flexible(at(7), [], settings(2), IDLE)
    assert (outside.status, outside.reason, outside.runs) == ("waiting", "window_not_priced", ())


def test_nan_and_inf_prices_count_as_missing():
    slots = hourly(at(8), [float("nan"), float("inf"), float("-inf"), 5, 5, 5, 5, 5])
    plan = plan_flexible(at(8), slots, settings(6), IDLE)
    # 08-11 are not priced: mandatory 3 h, all in the known (dear) hours, nothing before 11:00
    assert plan.status == "prices_pending"
    assert plan.runs == ((at(11), at(14)),)


def test_partial_prices_plan_only_the_mandatory_part():
    slots = hourly(at(8), [4, 1, 3, 2])  # 12-16 not priced yet
    plan = plan_flexible(at(8), slots, settings(6), IDLE)
    assert plan.status == "prices_pending"
    assert plan.mandatory_only is True
    assert plan.runs == ((at(9), at(10)), (at(11), at(12)))
    assert plan.remaining_seconds == 4 * 3600
    assert plan.known_until == at(12)


def test_partial_prices_with_nothing_mandatory_plan_nothing():
    plan = plan_flexible(at(8), hourly(at(8), [4, 1, 3, 2]), settings(3), IDLE)
    assert (plan.status, plan.runs, plan.mandatory_only) == ("prices_pending", (), True)
    outside = plan_flexible(at(7), hourly(at(8), [4, 1, 3, 2]), settings(3), IDLE)
    assert (outside.status, outside.reason) == ("waiting", "waiting_for_prices")


def test_partial_prices_contiguous_is_conservative():
    plan = plan_flexible(at(8), hourly(at(8), [4, 1, 3, 2]), settings(6, contiguous=True), IDLE)
    assert (plan.status, plan.reason, plan.runs) == ("prices_pending", "waiting_for_prices_constraints", ())
    one = plan_flexible(at(8), hourly(at(8), [4, 1, 3, 2]), settings(6, max_starts=1), IDLE)
    assert one.runs == ()


def test_partial_prices_min_run_blocks_stay_valid_in_known_slots():
    plan = plan_flexible(at(8), hourly(at(8), [4, 1, 3, 2]), settings(6, min_run_minutes=120), IDLE)
    assert plan.status == "prices_pending"
    assert plan.runs == ((at(9), at(11)),)


def test_partial_prices_max_starts_keeps_a_start_for_the_rest():
    # mandatory 2 h with one start (the other is kept): one block, not the two cheapest single hours
    plan = plan_flexible(at(8), hourly(at(8), [4, 1, 3, 2]), settings(6, max_starts=2), IDLE)
    assert plan.runs == ((at(9), at(11)),)


def test_partial_prices_running_block_without_starts_continues():
    state = RunState(3600, at(8), 1)
    plan = plan_flexible(at(9), hourly(at(8), [4, 1, 3, 2]), settings(6, contiguous=True), state)
    assert (plan.status, plan.reason) == ("prices_pending", "continue_running_block")
    assert plan.runs == ((at(8), at(12)),)


# ---------------------------------------------------------------------- #
# Window too short
# ---------------------------------------------------------------------- #


def test_insufficient_window_plans_all_that_fits():
    plan = plan_flexible(at(13), hourly(at(8), PRICES), settings(4), IDLE)
    assert (plan.status, plan.reason) == ("insufficient_window", "window_too_short")
    assert plan.runs == ((at(13), at(16)),)
    assert plan.remaining_seconds == 3600


def test_insufficient_window_with_partial_prices_plans_known_slots():
    plan = plan_flexible(at(13), hourly(at(8), PRICES[:7]), settings(4), IDLE)  # 15-16 not priced
    assert plan.status == "insufficient_window"
    assert plan.runs == ((at(13), at(15)),)


def test_no_starts_left_is_insufficient():
    plan = plan_flexible(at(10), hourly(at(8), PRICES), settings(3, max_starts=1), RunState(3600, None, 1))
    assert (plan.status, plan.reason, plan.runs) == ("insufficient_window", "no_starts_left", ())


# ---------------------------------------------------------------------- #
# Daylight saving time
# ---------------------------------------------------------------------- #


def test_autumn_2026_repeated_hour_is_one_slot():
    day = datetime.date(2026, 10, 25)
    start = at(22, day=day - datetime.timedelta(days=1))
    slots = dst_slots(start, at(7, day=day), CPH, lambda hour: 1.0 if hour.hour == 2 else 5.0)
    assert len(slots) == 9
    cfg = settings(1, start=(22, 0), end=(7, 0))
    plan = plan_flexible(at(21, day=day - datetime.timedelta(days=1)), slots, cfg, IDLE, tz=CPH)
    # accepted deviation: the 02:00 key lasts two real hours, it is planned as one slot of 60 minutes
    assert plan.runs == ((at(2, day=day), at(3, day=day)),)
    assert plan.planned_seconds == 3600
    full = plan_flexible(start, slots, settings(9, start=(22, 0), end=(7, 0)), IDLE, tz=CPH)
    assert full.status == "planned"
    assert full.runs == ((start, at(7, day=day)),)


def test_spring_2027_missing_hour_is_no_unpriced_time_with_tz():
    day = datetime.date(2027, 3, 28)
    start = at(22, day=day - datetime.timedelta(days=1))
    slots = dst_slots(start, at(7, day=day), CPH, lambda hour: 1.0 if hour.hour in (1, 3) else 5.0)
    assert [slot.start.hour for slot in slots] == [22, 23, 0, 1, 3, 4, 5, 6]
    cfg = settings(2, start=(22, 0), end=(7, 0), contiguous=True)
    plan = plan_flexible(start, slots, cfg, IDLE, tz=CPH)
    assert plan.status == "planned"
    assert plan.runs == ((at(1, day=day), at(4, day=day)),)  # one block: 02:00 does not exist
    assert plan.planned_seconds == 7200
    # without the zone the naive 02:00-03:00 gap counts as time without a price (documented)
    naive = plan_flexible(start, slots, cfg, IDLE)
    assert naive.status == "prices_pending"


def test_autumn_2027_whole_day_window():
    day = datetime.date(2027, 10, 31)
    slots = dst_slots(at(0, day=day), at(0, day=day + datetime.timedelta(days=1)), CPH, lambda hour: 1.0)
    assert len(slots) == 24
    plan = plan_flexible(at(0, day=day), slots, settings(24, start=(0, 0), end=(0, 0)), IDLE, tz=CPH)
    assert plan.status == "planned"
    assert plan.planned_seconds == 24 * 3600


def test_running_lock_counts_real_time_with_tz():
    # started 01:50 CEST on the autumn night; at the second 02:10 (CET) 80 real minutes have passed, naive only 20
    day = datetime.date(2026, 10, 25)
    slots = dst_slots(at(0, day=day), at(6, day=day), CPH, lambda hour: 9.0 if hour.hour == 2 else 1.0)
    state = RunState(80 * 60, at(1, 50, day=day), 1)
    now = datetime.datetime(2026, 10, 25, 2, 10, tzinfo=CPH, fold=1)
    cfg = settings(3, start=(0, 0), end=(6, 0), min_run_minutes=60)
    plan = plan_flexible(now, slots, cfg, state, tz=CPH)
    assert all(not (start <= at(2, 10, day=day) < end) for start, end in plan.runs)  # lock over, the dear hour is left
    naive = plan_flexible(now, slots, cfg, state)
    assert naive.runs[0][0] == at(1, 50, day=day)  # 20 naive minutes: still locked


def half_hours(start: datetime.datetime, end: datetime.datetime, tz, price: float = 1.0) -> list[PriceSlot]:
    """Half-hour slots over the real time between two naive local times, one key per wall-clock half hour (as the grid gives)."""
    moment = start.replace(tzinfo=tz).astimezone(datetime.timezone.utc)
    stop = end.replace(tzinfo=tz).astimezone(datetime.timezone.utc)
    keys: list[datetime.datetime] = []
    while moment < stop:
        local = moment.astimezone(tz).replace(tzinfo=None)
        if local not in keys:
            keys.append(local)
        moment += datetime.timedelta(minutes=30)
    return [PriceSlot(key, key + datetime.timedelta(minutes=30), price) for key in keys]


def test_autumn_lock_started_at_the_change_holds_to_its_real_end():
    # started 02:00 CEST at the autumn change, 90 minute lock: it ends at 01:30 UTC (02:30 CET). The wall clock goes back at
    # 01:00 UTC, so the naive end lies in the second pass: the lock is kept to the end of the first pass (the runtime plans again
    # at the change)
    day = datetime.date(2026, 10, 25)
    slots = half_hours(at(0, day=day), at(6, day=day), CPH)
    cfg = settings(0.5, start=(0, 0), end=(6, 0), min_run_minutes=90)
    now = datetime.datetime(2026, 10, 25, 2, 0, tzinfo=CPH, fold=0)
    plan = plan_flexible(now, slots, cfg, RunState(0.0, at(2, 0, day=day), 1), tz=CPH)
    assert plan.runs == ((at(2, day=day), at(3, day=day)),)


def test_autumn_lock_started_before_the_change_holds_to_its_real_end():
    # started 01:30 CEST (23:30 UTC), 120 minute lock: it ends at 01:30 UTC (02:30 CET), across the wall clock going back
    day = datetime.date(2026, 10, 25)
    slots = half_hours(at(0, day=day), at(6, day=day), CPH)
    cfg = settings(0.5, start=(0, 0), end=(6, 0), min_run_minutes=120)
    now = datetime.datetime(2026, 10, 25, 1, 30, tzinfo=CPH, fold=0)
    plan = plan_flexible(now, slots, cfg, RunState(0.0, at(1, 30, day=day), 1), tz=CPH)
    assert plan.runs == ((at(1, 30, day=day), at(3, day=day)),)


def test_spring_window_ending_in_the_missing_hour_has_no_time_there():
    # 22:00-02:30 on the spring change day: 02:00-02:30 does not exist, so the window holds 4 real hours, all priced
    day = datetime.date(2027, 3, 28)
    start = at(22, day=day - datetime.timedelta(days=1))
    slots = dst_slots(start, at(7, day=day), CPH, lambda hour: 1.0)
    cfg = settings(1, start=(22, 0), end=(2, 30))
    plan = plan_flexible(start, slots, cfg, IDLE, tz=CPH)
    assert plan.status == "planned"
    assert plan.planned_seconds == 3600


def test_price_gap_from_now_in_the_second_pass_counts_real_time():
    # 02:10 CET (the second pass, 01:10 UTC): up to the priced 04:00 hour are 50 real minutes to 03:00 and 60 more, not 110 + 60
    day = datetime.date(2026, 10, 25)
    slots = [PriceSlot(at(4, day=day), at(6, day=day), 1.0)]
    cfg = settings(2, start=(0, 0), end=(6, 0))
    now = datetime.datetime(2026, 10, 25, 2, 10, tzinfo=CPH, fold=1)
    plan = plan_flexible(now, slots, cfg, IDLE, tz=CPH)
    assert plan.status == "prices_pending" and plan.reason == "waiting_for_prices" and plan.mandatory_only
    assert plan.planned_seconds >= 600  # 120 minutes less 110 minutes without a price: 10 minutes must be in the priced hours
    assert plan.runs and plan.runs[0][0] >= at(4, day=day)


def test_an_aware_running_since_needs_a_zone():
    # a UTC running_since read as the wall clock of a naive now would count the lock in the wrong hours: without a zone it is refused
    since = datetime.datetime(2026, 12, 17, 9, 30, tzinfo=datetime.timezone.utc)
    with pytest.raises(ValueError):
        plan_flexible(at(10), hourly(at(8), PRICES), settings(2, min_run_minutes=60), RunState(0.0, since, 1))


def utc_now_local(hour: int, minute: int) -> datetime.datetime:
    """A real moment on 25 October 2026 (UTC) as an aware Copenhagen time: 01:00 UTC is 02:00 CET, the second pass."""
    return datetime.datetime(2026, 10, 25, hour, minute, tzinfo=datetime.timezone.utc).astimezone(CPH)


def test_a_placeholder_lock_over_the_autumn_change_is_kept_in_real_time():
    # no prices (a held block): running since 00:00 UTC (02:00 CEST), 90 minute lock, now 01:00 UTC (02:00 CET). The lock ends at
    # 01:30 UTC = 02:30 CET: the forced run is 02:00-02:30 naive, the 30 real minutes after the change are not lost
    day = datetime.date(2026, 10, 25)
    cfg = settings(2, start=(0, 0), end=(6, 0), min_run_minutes=90)
    since = datetime.datetime(2026, 10, 25, 0, 0, tzinfo=datetime.timezone.utc)
    plan = plan_flexible(utc_now_local(1, 0), [], cfg, RunState(0.0, since, 1), tz=CPH)
    assert plan.runs == ((at(2, day=day), at(2, 30, day=day)),)
    assert plan.planned_seconds == 1800
    # the stretches themselves: 02:00-02:30 CEST is 30 real minutes, 02:30 to 06:00 (the second pass included) is 3.5 hours
    segments = flexible._timeline(at(2, day=day), at(6, day=day), [], CPH, split=at(2, 30, day=day),
                                  begin_real=datetime.datetime(2026, 10, 25, 1, 0, tzinfo=datetime.timezone.utc))
    assert [segment.seconds for segment in segments] == [1800, 12600]


def test_a_priced_slot_in_the_second_pass_is_followed_by_real_time():
    # 01:00 UTC = 02:00 CET: the priced 02:00-02:15 is 15 real minutes, the unpriced rest up to 03:00 CET (02:00 UTC) is 45 minutes
    # (not 105): 60 minutes need, so 15 minutes must lie in the priced quarter
    day = datetime.date(2026, 10, 25)
    slots = [PriceSlot(at(2, day=day), at(2, 15, day=day), 1.0)]
    cfg = settings(1, start=(0, 0), end=(3, 0))
    plan = plan_flexible(utc_now_local(1, 0), slots, cfg, IDLE, tz=CPH)
    assert plan.status == "prices_pending" and plan.mandatory_only
    assert plan.planned_seconds == 900


def test_a_forced_unpriced_stretch_in_the_first_pass_ends_at_the_change():
    # 00:20 UTC = 02:20 CEST, running since 00:00 UTC, 90 minute lock (to 01:30 UTC). The wall clock goes back at 01:00 UTC: the
    # forced stretch without a price is 02:20 CEST to the change, 40 minutes, not 100
    day = datetime.date(2026, 10, 25)
    cfg = settings(2, start=(0, 0), end=(6, 0), min_run_minutes=90)
    since = datetime.datetime(2026, 10, 25, 0, 0, tzinfo=datetime.timezone.utc)
    plan = plan_flexible(utc_now_local(0, 20), [], cfg, RunState(0.0, since, 1), tz=CPH)
    assert plan.runs == ((at(2, day=day), at(3, day=day)),)  # the running block began at 02:00 CEST
    assert plan.planned_seconds == 2400


def test_a_lock_that_ends_after_the_first_pass_keeps_its_real_end():
    # started 01:00 CEST (23:00 UTC) with a 240 minute lock: it ends at 03:00 UTC = 04:00 CET. The end of the first pass (03:00
    # naive) is before that, so the naive end of the lock is kept
    day = datetime.date(2026, 10, 25)
    slots = half_hours(at(0, day=day), at(6, day=day), CPH)
    cfg = settings(0.5, start=(0, 0), end=(6, 0), min_run_minutes=240)
    now = datetime.datetime(2026, 10, 25, 1, 0, tzinfo=CPH, fold=0)
    plan = plan_flexible(now, slots, cfg, RunState(0.0, at(1, day=day), 1), tz=CPH)
    assert plan.runs == ((at(1, day=day), at(4, day=day)),)


def _dst_without(start: datetime.datetime, end: datetime.datetime, drop: set[int], price: float = 1.0) -> list[PriceSlot]:
    """Hourly slots over the real time between two naive local times, one per clock hour, without the clock hours in `drop`."""
    return [slot for slot in dst_slots(start, end, CPH, lambda hour: price) if slot.start.hour not in drop]


def test_an_unpriced_hour_before_the_wall_clock_goes_back_counts_its_real_length():
    # 2026-10-25, 00:00-06:00, now 00:00 CEST. The 02:00 clock hour has no price: 02:00 CEST to 03:00 CET is two real hours (the
    # repeated hour), so 7200 s are unpriced, not 3600. The known 03:00 hour starts at 02:00 UTC, not 01:00 UTC.
    day = datetime.date(2026, 10, 25)
    slots = _dst_without(at(0, day=day), at(6, day=day), {2})
    segments = flexible._timeline(at(0, day=day), at(6, day=day), flexible._clean_slots(slots, CPH), CPH)
    assert sum(segment.seconds for segment in segments if segment.cost is None) == 7200
    cfg = settings(6.5, start=(0, 0), end=(6, 0))
    plan = plan_flexible(datetime.datetime(2026, 10, 25, 0, 0, tzinfo=CPH, fold=0), slots, cfg, IDLE, tz=CPH)
    assert plan.status == "prices_pending" and plan.mandatory_only  # 6.5 h less 2 h unpriced leaves 4.5 h; the known hours hold 5 real hours and the plan holds at most those
    assert plan.reason == "waiting_for_prices"
    assert plan.planned_seconds == 18000  # 5 priced real hours (00, 01, 03, 04, 05 CEST) are all that can be planned


def test_a_known_hour_after_the_wall_clock_went_back_is_not_counted_twice():
    # 2026-10-25, 00:00-06:00, now 00:00 CEST. Only 00:00-03:00 CEST (the repeated hour included) has a price: 03:00-06:00 is three
    # real hours without one, not four
    day = datetime.date(2026, 10, 25)
    # 01:00 is the cheapest known hour: the planned hour must be there, not in the first known hour
    slots = [PriceSlot(slot.start, slot.end, 0.2 if slot.start.hour == 1 else 1.0)
             for slot in _dst_without(at(0, day=day), at(6, day=day), {3, 4, 5})]
    segments = flexible._timeline(at(0, day=day), at(6, day=day), flexible._clean_slots(slots, CPH), CPH)
    assert sum(segment.seconds for segment in segments if segment.cost is None) == 10800
    cfg = settings(4, start=(0, 0), end=(6, 0))
    plan = plan_flexible(datetime.datetime(2026, 10, 25, 0, 0, tzinfo=CPH, fold=0), slots, cfg, IDLE, tz=CPH)
    assert plan.status == "prices_pending" and plan.mandatory_only
    assert plan.planned_seconds == 3600  # 4 h less 3 unpriced hours: one hour in the cheapest known hour, not none
    assert plan.runs == ((at(1, day=day), at(2, day=day)),)


def test_a_window_ending_at_three_in_the_first_pass_counts_the_second_pass_too():
    # the window ends at 03:00 (the wall clock's first pass end is 03:00 CEST): the unpriced 02:00 hour is two real hours
    day = datetime.date(2026, 10, 25)
    slots = _dst_without(at(0, day=day), at(3, day=day), {2})
    segments = flexible._timeline(at(0, day=day), at(3, day=day), flexible._clean_slots(slots, CPH), CPH)
    assert sum(segment.seconds for segment in segments if segment.cost is None) == 7200
    cfg = settings(3, start=(0, 0), end=(3, 0))
    plan = plan_flexible(datetime.datetime(2026, 10, 25, 0, 0, tzinfo=CPH, fold=0), slots, cfg, IDLE, tz=CPH)
    assert plan.status == "prices_pending" and plan.mandatory_only
    assert plan.planned_seconds == 3600


PATTERN_KEEP = {
    "02 missing": lambda key: key.hour != 2,
    "03 missing": lambda key: key.hour != 3,
    "02:30-03:00 missing": lambda key: not (key.hour == 2 and key.minute == 30),
    "all priced": lambda key: True,
    "all unpriced": lambda key: False,
}
# Known differences of the timeline from the minute count for a start before the change, in seconds (timeline = oracle + difference),
# see docs/flexible-load.md. KNOWN LIMITATION (kept on purpose): the planner counts a priced repeated hour once (one price key, two
# real hours); the oracle charges both passes. The planner's priced time therefore lacks the second pass of a priced key (the
# exact seconds are in KNOWN_PRICED_DIFFERENCE). The correct value would be the oracle's: no difference.
# Priced 02:00-02:30 with 02:30-03:00 missing: the second pass of the priced key is counted as unpriced (+1800). A stretch that ends
# at the first-pass end (split 03:00) is read as ending at the change, so the second pass of the missing hour is lost (-1800 or -3600).
AUTUMN = datetime.date(2026, 10, 25)
KNOWN_TIMELINE_DIFFERENCE: dict[tuple[datetime.date, str, str | None], int] = {
    (AUTUMN, "02 missing", "03:00"): -3600,
    (AUTUMN, "02:30-03:00 missing", None): 1800,
    (AUTUMN, "02:30-03:00 missing", "02:40"): 1800,
    (AUTUMN, "02:30-03:00 missing", "03:00"): -1800,
    (AUTUMN, "02:30-03:00 missing", "03:30"): 1800,
}
# Priced time difference (planner minus oracle, seconds) for a start before the change: the second pass of a priced repeated hour
# that the planner counts once. Exact per pattern: 02:00-03:00 priced in both passes -3600; 02:00-02:30 priced -1800; none -0.
KNOWN_PRICED_DIFFERENCE: dict[tuple[datetime.date, str], int] = {
    (AUTUMN, "all priced"): -3600,
    (AUTUMN, "03 missing"): -3600,
    (AUTUMN, "02:30-03:00 missing"): -1800,
}


def _half_hour_keys(day: datetime.date) -> list[datetime.datetime]:
    """Every wall-clock half hour of the evening before and the day to 08:00, one key each (the repeated hour has one key per half hour)."""
    moment = datetime.datetime.combine(day - datetime.timedelta(days=1), datetime.time(22), tzinfo=datetime.timezone.utc)
    stop = datetime.datetime.combine(day, datetime.time(8), tzinfo=CPH).astimezone(datetime.timezone.utc)
    keys: list[datetime.datetime] = []
    while moment < stop:
        local = moment.astimezone(CPH).replace(tzinfo=None)
        if local not in keys:
            keys.append(local)
        moment += datetime.timedelta(minutes=30)
    return keys


def _minute_oracle(slots: list[PriceSlot], begin: datetime.datetime, end: datetime.datetime,
                   begin_real: datetime.datetime) -> tuple[int, int]:
    """Independent count, one real minute at a time in UTC: (unpriced seconds, priced seconds). A real minute is priced when its
    wall-clock minute lies in a priced slot, so both passes of a priced repeated hour are priced, each real minute at that key's
    price (the real time a price is paid for)."""
    priced: set[datetime.datetime] = set()
    for slot in slots:
        minute = slot.start
        while minute < slot.end:
            priced.add(minute)
            minute += datetime.timedelta(minutes=1)
    unpriced = 0
    priced_seconds = 0
    moment = begin_real
    end_real = flexible.real_time(end, CPH)
    while moment < end_real:
        if moment.astimezone(CPH).replace(tzinfo=None) in priced:
            priced_seconds += 60
        else:
            unpriced += 60
        moment += datetime.timedelta(minutes=1)
    return unpriced, priced_seconds


@pytest.mark.parametrize("day", [datetime.date(2026, 10, 25), datetime.date(2027, 3, 28)])
@pytest.mark.parametrize("split", [None, "02:40", "03:00", "03:30"])
@pytest.mark.parametrize("pattern", list(PATTERN_KEEP))
def test_the_timeline_matches_a_minute_by_minute_count(day: datetime.date, split: str | None, pattern: str) -> None:
    # every start from 22:00 UTC the evening before, every 30 minutes, so starts in both passes of the repeated hour are covered
    keep = PATTERN_KEEP[pattern]
    slots = [PriceSlot(key, key + datetime.timedelta(minutes=30), 1.0) for key in _half_hour_keys(day) if keep(key)]
    end = at(6, day=day)
    end_real = flexible.real_time(end, CPH)
    split_at = None if split is None else at(int(split[:2]), int(split[3:]), day=day)
    moment = datetime.datetime.combine(day - datetime.timedelta(days=1), datetime.time(22), tzinfo=datetime.timezone.utc)
    checked = 0
    while moment < end_real:
        begin = moment.astimezone(CPH).replace(tzinfo=None)
        if begin < end and (split_at is None or begin < split_at):
            segments = flexible._timeline(begin, end, flexible._clean_slots(slots, CPH), CPH, split=split_at, begin_real=moment)
            unpriced, priced = _minute_oracle(slots, begin, end, moment)
            # the known priced difference (planner counts a priced repeated hour once) belongs to a start before the change
            first_pass = day == AUTUMN and moment < datetime.datetime(2026, 10, 25, 1, tzinfo=datetime.timezone.utc)
            known_priced = KNOWN_PRICED_DIFFERENCE.get((day, pattern), 0) if first_pass else 0
            assert sum(segment.seconds for segment in segments if segment.cost is not None) == priced + known_priced, (begin, moment)
            unpriced_segments = [segment.seconds for segment in segments if segment.cost is None]
            # the known unpriced differences belong to a start before the change; a start in the second pass matches the minute count
            known = KNOWN_TIMELINE_DIFFERENCE.get((day, pattern, split), 0) if first_pass else 0
            expected = unpriced + known
            assert sum(unpriced_segments) == expected, (begin, moment, unpriced_segments, unpriced)
            checked += 1
        moment += datetime.timedelta(minutes=30)
    assert checked >= 6


@pytest.mark.parametrize(("min_run", "end"), [(90, (2, 30)), (120, (3, 0))])
def test_m2_lock_from_one_am_cest_holds_to_its_real_end(min_run: int, end: tuple[int, int]) -> None:
    # started 01:00 CEST (23:00 UTC): 90 minutes end at 00:30 UTC (02:30 CEST, before the change); 120 minutes end at 01:00 UTC, the
    # change itself (03:00 CEST = 02:00 CET; the plan shows it as the naive 03:00, the end of the first pass)
    day = datetime.date(2026, 10, 25)
    slots = half_hours(at(0, day=day), at(6, day=day), CPH)
    cfg = settings(0.5, start=(0, 0), end=(6, 0), min_run_minutes=min_run)
    now = datetime.datetime(2026, 10, 25, 1, 0, tzinfo=CPH, fold=0)
    plan = plan_flexible(now, slots, cfg, RunState(0.0, at(1, day=day), 1), tz=CPH)
    assert plan.runs == ((at(1, day=day), at(*end, day=day)),)


def test_a_lock_through_the_first_pass_end_counts_its_real_forced_stretch() -> None:
    # 00:20 UTC = 02:20 CEST, running since 00:00 UTC, 150 minute lock: it ends at 02:30 UTC = 03:30 CET. The forced unpriced stretch
    # from 02:20 CEST to 03:30 naive is 7800 real seconds (the change, then the second pass), not the naive 4200
    day = datetime.date(2026, 10, 25)
    cfg = settings(2, start=(0, 0), end=(6, 0), min_run_minutes=150)
    since = datetime.datetime(2026, 10, 25, 0, 0, tzinfo=datetime.timezone.utc)
    plan = plan_flexible(utc_now_local(0, 20), [], cfg, RunState(0.0, since, 1), tz=CPH)
    assert plan.planned_seconds == 7800
    assert plan.runs == ((at(2, day=day), at(3, 30, day=day)),)


def test_the_whole_day_window_from_two_thirty_in_spring_starts_at_the_jump() -> None:
    # 2027-03-28: 02:30 does not exist, so a window from 02:30 begins at the jump (03:00 CEST) and runs to 02:30 the next day
    day = datetime.date(2027, 3, 28)
    slots = half_hours(at(0, day=day), at(6, day=day) + datetime.timedelta(days=1), CPH)
    cfg = settings(1, start=(2, 30), end=(2, 30))
    plan = plan_flexible(datetime.datetime(2027, 3, 28, 3, 0, tzinfo=CPH, fold=0), slots, cfg, IDLE, tz=CPH)
    assert plan.window_start == at(2, 30, day=day)
    assert plan.window_end == at(2, 30, day=day + datetime.timedelta(days=1))
    assert plan.status == "planned" and plan.planned_seconds == 3600
    assert all(start >= at(3, day=day) for start, _end in plan.runs)


def test_KNOWN_LIMITATION_a_lock_into_the_second_pass_is_cut_at_the_first_pass_end() -> None:
    # KNOWN LIMITATION (kept on purpose, conservative): window 00:00-03:00, now 00:20 UTC (02:20 CEST), running since 00:00 UTC with a
    # 90 minute lock (to 01:30 UTC). The lock is kept to 03:00 naive, the end of the first pass, and the planner does not count the
    # second pass 01:00-02:00 UTC (02:00-03:00 CET) before the replan at the change. A priced 02:20-02:30 and 0.9 h needed therefore
    # look short: 2400 s planned against 6000 real seconds, so the status is insufficient_window until the plan is made at the change.
    day = datetime.date(2026, 10, 25)
    slots = [PriceSlot(at(2, 20, day=day), at(2, 30, day=day), 1.0)]
    cfg = settings(0.9, start=(0, 0), end=(3, 0), min_run_minutes=90)
    since = datetime.datetime(2026, 10, 25, 0, 0, tzinfo=datetime.timezone.utc)
    plan = plan_flexible(utc_now_local(0, 20), slots, cfg, RunState(0.0, since, 1), tz=CPH)
    assert plan.status == "insufficient_window" and plan.reason == "window_too_short"
    assert plan.planned_seconds == 2400
    segments = flexible._timeline(at(2, 20, day=day), at(3, day=day), flexible._clean_slots(slots, CPH), CPH, split=at(3, day=day),
                                  begin_real=utc_now_local(0, 20).astimezone(datetime.timezone.utc))
    assert [segment.seconds for segment in segments] == [600, 1800]


def test_a_spring_lock_ends_at_its_real_end_across_the_missing_hour():
    # 2027-03-28: started 01:30 CET (00:30 UTC) with a 60 minute lock: it ends at 01:30 UTC = 03:30 CEST. The missing 02:00-03:00
    # hour is no time, so the lock is 3600 s, in the 01:30 and 03:00 hours
    day = datetime.date(2027, 3, 28)
    slots = half_hours(at(0, day=day), at(6, day=day), CPH)
    cfg = settings(0.5, start=(0, 0), end=(6, 0), min_run_minutes=60)
    now = datetime.datetime(2027, 3, 28, 1, 30, tzinfo=CPH, fold=0)
    plan = plan_flexible(now, slots, cfg, RunState(0.0, at(1, 30, day=day), 1), tz=CPH)
    assert plan.planned_seconds == 3600
    assert plan.runs[-1][1] == at(3, 30, day=day)


# ---------------------------------------------------------------------- #
# Bad input and performance
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("cfg", "reason"),
    [
        (settings(0), "invalid_hours"),
        (settings(-1), "invalid_hours"),
        (settings(25), "invalid_hours"),
        (settings(float("nan")), "invalid_hours"),
        (settings(2, min_run_minutes=-1), "invalid_min_run"),
        (settings(2, max_starts=-1), "invalid_max_starts"),
        (FlexibleSettings(2, "08:00", datetime.time(16)), "invalid_window"),
    ],
)
def test_invalid_settings_do_not_raise(cfg, reason):
    assert reason in settings_errors(cfg)
    plan = plan_flexible(at(9), hourly(at(8), PRICES), cfg, IDLE)
    assert (plan.status, plan.reason, plan.runs) == ("invalid_settings", reason, ())


def test_bad_slots_and_state_do_not_raise():
    slots = [
        PriceSlot(at(10), at(11), 3.0),
        PriceSlot(at(9), at(10), None),  # first of two duplicates: wins, the hour stays unpriced
        PriceSlot(at(9), at(10), 0.0),
        PriceSlot(at(8), at(9), 4.0),
        PriceSlot(at(10, 30), at(11, 30), 0.0),  # overlap: the earlier 10:00 slot wins, 11:00-11:30 is left
        PriceSlot(at(12), at(12), 1.0),  # empty
        PriceSlot(at(13), at(12), 1.0),  # reversed
        None,
        "slot",
        PriceSlot(at(11), at(16), "2"),  # not a number
    ]
    plan = plan_flexible(at(8), slots, settings(1), RunState(float("nan"), "yesterday", -3))
    assert plan.status == "prices_pending"
    assert plan.runs == ()
    assert plan.need_seconds == 3600
    assert plan.known_until == at(11, 30)
    # unpriced: 09-10 (the first duplicate) and 11:30-16, 5.5 h; with a 0.0 price at 09 it would be 4.5 h
    more = plan_flexible(at(8), slots, settings(6), IDLE)
    assert more.planned_seconds == 1800
    assert more.runs == ((at(11), at(11, 30)),)
    none_state = plan_flexible(at(8), hourly(at(8), PRICES), settings(1), None)
    assert none_state.runs == ((at(14), at(15)),)
    assert plan_flexible(at(8), [], settings(1), IDLE).status == "no_prices"
    assert plan_flexible(at(8), None, settings(1), IDLE).status == "no_prices"


def test_aware_times_are_converted_with_tz():
    aware = [PriceSlot(slot.start.replace(tzinfo=CPH).astimezone(datetime.timezone.utc),
                       slot.end.replace(tzinfo=CPH).astimezone(datetime.timezone.utc), slot.price)
             for slot in hourly(at(8), PRICES)]
    plan = plan_flexible(at(8), aware, settings(3), IDLE, tz=CPH)
    assert plan.runs == ((at(9), at(10)), (at(11), at(12)), (at(14), at(15)))


def test_now_must_be_a_datetime():
    with pytest.raises(ValueError):
        plan_flexible("now", [], settings(1), IDLE)


def test_fast_path_matches_the_dynamic_programme():
    rng = random.Random(7)
    base = at(0)
    for _ in range(40):
        count = rng.randint(1, 30)
        segments = []
        for i in range(count):
            price = None if rng.random() < 0.15 else rng.choice([-1.0, 0.0, 0.5, 1.0, 1.5, 2.0, 3.0])
            start = base + datetime.timedelta(minutes=15 * i)
            cost = None if price is None else int(round(price * 900 * 1_000_000_000 / 3600))
            segments.append(_Segment(start, start + datetime.timedelta(minutes=15), 900, price, cost))
        target = rng.randint(1, count + 2) * 900 - rng.choice([0, 300])
        assert _cheapest(segments, target) == _solve(segments, target, 0, None, False, 0)


def test_worst_case_is_fast():
    rng = random.Random(11)
    slots = [PriceSlot(at(0, 0) + datetime.timedelta(minutes=15 * i), at(0, 0) + datetime.timedelta(minutes=15 * (i + 1)),
                       round(rng.uniform(-0.5, 4.0), 3)) for i in range(96)]
    cfg = settings(12, start=(0, 0), end=(0, 0), min_run_minutes=60, max_starts=4)
    began = time.perf_counter()
    plan = plan_flexible(at(0), slots, cfg, IDLE)
    full = time.perf_counter() - began
    assert plan.status == "planned"
    assert len(plan.runs) <= 4
    assert all((end - start) >= datetime.timedelta(minutes=60) for start, end in plan.runs)
    assert plan.planned_seconds >= 12 * 3600
    # the same with the second half not priced (capacity check plus the mandatory plan)
    began = time.perf_counter()
    partial = plan_flexible(at(0), slots[:60], cfg, IDLE)
    half = time.perf_counter() - began
    assert partial.status == "prices_pending"
    assert full < 2.0 and half < 2.0
    assert math.isfinite(plan.cost_index)
    assert plan.resolution_minutes is None and partial.resolution_minutes is None  # well within the budget: every slot


# ---------------------------------------------------------------------- #
# The work budget
# ---------------------------------------------------------------------- #


def grid(minutes: int, prices, start: datetime.datetime | None = None) -> list[PriceSlot]:
    start = start or at(0)
    return [PriceSlot(start + datetime.timedelta(minutes=minutes * i), start + datetime.timedelta(minutes=minutes * (i + 1)), price)
            for i, price in enumerate(prices)]


def random_prices(count: int, seed: int = 11) -> list[float]:
    rng = random.Random(seed)
    return [round(rng.uniform(-0.5, 4.0), 3) for _ in range(count)]


@pytest.fixture
def solver_states(monkeypatch) -> list[int]:
    """The states every optimizer run of a plan visited."""
    seen: list[int] = []
    real = flexible_solver._solve

    def counting(*args, **kwargs):
        stats: dict = {}
        result = real(*args, **kwargs, stats=stats)
        seen.append(stats["states"])
        return result

    monkeypatch.setattr(flexible_solver, "_solve", counting)
    return seen


def assert_valid(plan, slots: list[PriceSlot], cfg: FlexibleSettings, now: datetime.datetime) -> None:
    """A plan that keeps every rule (nothing running): inside the window and after now, on slot edges, every block at least
    min run long (also one that ends at the window end: the optimizer never plans a short last block), max starts, the need."""
    edges = {slot.start for slot in slots} | {slot.end for slot in slots}
    assert plan.runs == tuple(sorted(plan.runs))
    for start, end in plan.runs:
        assert max(now, plan.window_start) <= start < end <= plan.window_end
        assert (start in edges or start == now) and end in edges
        assert (end - start) >= datetime.timedelta(minutes=cfg.min_run_minutes)
    assert len(plan.runs) <= (1 if cfg.contiguous else (cfg.max_starts or len(slots)))
    assert all(earlier[1] < later[0] for earlier, later in zip(plan.runs, plan.runs[1:]))  # merged blocks
    if plan.status == "planned":
        assert plan.planned_seconds >= plan.need_seconds
    prices = {slot.start: slot.price for slot in slots}
    length = slots[0].end - slots[0].start
    cost = 0.0
    for start, end in plan.runs:  # the cost of the plan is the cost of the original slots it runs in, exactly
        moment = start
        while moment < end:
            slot_start = plan.window_start + ((moment - plan.window_start) // length) * length
            stop = min(end, slot_start + length)
            cost += prices[slot_start] * (stop - moment).total_seconds() / 3600
            moment = stop
    if plan.cost_index is not None:
        assert plan.cost_index == pytest.approx(cost, abs=1e-9)


@pytest.mark.parametrize("minutes", [5, 15])
@pytest.mark.parametrize(
    ("hours", "min_run", "starts", "now"),
    [
        (FLEXIBLE_HOURS_RANGE[1], FLEXIBLE_MIN_RUN_MAX, FLEXIBLE_MAX_STARTS_MAX, at(0)),  # every maximum of the page
        (16, 60, FLEXIBLE_MAX_STARTS_MAX, at(0, 0).replace(second=7)),  # the most states of the 5-minute grid before the budget
        (12, 120, FLEXIBLE_MAX_STARTS_MAX, at(0, 0).replace(second=7)),
        (23.75, FLEXIBLE_MIN_RUN_MAX, FLEXIBLE_MAX_STARTS_MAX, at(0, 0).replace(second=7)),
    ],
)
def test_maximum_settings_stay_within_the_work_budget(solver_states, minutes, hours, min_run, starts, now):
    slots = grid(minutes, random_prices(24 * 60 // minutes))
    cfg = settings(hours, start=(0, 0), end=(0, 0), min_run_minutes=min_run, max_starts=starts)
    began = time.perf_counter()
    plan = plan_flexible(now, slots, cfg, IDLE)
    took = time.perf_counter() - began
    assert solver_states and max(solver_states) <= flexible_solver.STATE_BUDGET  # counted, not timed
    assert plan.status in ("planned", "insufficient_window")
    assert_valid(plan, slots, cfg, now)
    if plan.resolution_minutes is not None:
        factor = plan.resolution_minutes // minutes
        assert plan.resolution_minutes % minutes == 0 and factor > 1 and factor & (factor - 1) == 0  # a power of two: nested
        # the groups are counted from the window start: every edge but `now` lies on the group grid
        span = datetime.timedelta(minutes=plan.resolution_minutes)
        for start, end in plan.runs:
            assert all((edge - plan.window_start) % span == datetime.timedelta(0) for edge in (start, end) if edge not in (now, plan.window_end))
    assert took < 20  # a very generous sanity check only (the budget is the real limit)


@pytest.mark.parametrize("seed", [11])
def test_plans_made_as_the_window_goes_on_keep_their_groups_and_runs(seed):
    # a heavy plan on the 5-minute grid, made again every 5 minutes for an hour in which nothing is planned (that hour is dear):
    # the same groups and the same runs every time. A grouping chosen on what is left of the window would change as it shrinks
    prices = random_prices(288, seed)
    prices[72:84] = [9.0] * 12  # 06:00-07:00
    slots = grid(5, prices)
    cfg = settings(16, start=(0, 0), end=(0, 0), min_run_minutes=60, max_starts=10)
    plans = [plan_flexible(at(6, 5 * step).replace(second=7), slots, cfg, IDLE) for step in (0, 1, 2, 7, 11)]
    assert plans[0].resolution_minutes is not None
    assert all(plan.runs[0][0] >= at(7) for plan in plans)
    assert {(plan.resolution_minutes, plan.runs, plan.status) for plan in plans} == {(plans[0].resolution_minutes, plans[0].runs, plans[0].status)}
    # the grouping belongs to the window instance and its prices, also late in the window where far fewer states are left
    assert {plan_flexible(at(hour), slots, cfg, IDLE).resolution_minutes for hour in (12, 22)} == {plans[0].resolution_minutes}


def test_a_coarse_plan_is_never_insufficient_when_the_window_can_hold_the_need(monkeypatch):
    # a tiny budget makes small instances coarse; whenever the need fits slot by slot (the optimizer on every slot finds no
    # shortfall), the plan on groups of priced slots must find a plan too: a block of slots stays valid on the groups holding it
    monkeypatch.setattr(flexible_solver, "STATE_BUDGET", 400)
    rng = random.Random(5)
    coarse = 0
    for _case in range(150):
        minutes = rng.choice((15, 30))
        slots = grid(minutes, [rng.choice((-0.2, 0.1, 0.5, 1.0, 3.0)) for _ in range(8 * 60 // minutes)], at(8))
        cfg = settings(rng.choice((0.5, 1, 2, 3, 4.5, 6)), start=(8, 0), end=(16, 0), min_run_minutes=rng.choice((0, 25, 45, 60, 100)),
                       contiguous=rng.random() < 0.2, max_starts=rng.choice((0, 1, 2, 3)))
        now = at(8) + datetime.timedelta(minutes=rng.choice((0, 7, 40, 95)))
        plan = plan_flexible(now, slots, cfg, IDLE)
        segments = flexible._timeline(now, at(16), flexible._clean_slots(slots, None), None)
        limit = 1 if cfg.contiguous else (cfg.max_starts or None)
        _chosen, shortfall = flexible_solver._solve(segments, int(cfg.hours * 3600), cfg.min_run_minutes * 60, limit, False, 0)
        coarse += plan.resolution_minutes is not None
        if shortfall == 0:
            assert plan.status == "planned", (slots, cfg, now, plan)
        assert_valid(plan, slots, cfg, now)
    assert coarse > 50  # the property was tried on coarse plans


def test_a_fine_grid_with_heavy_settings_is_planned_coarser(solver_states):
    slots = grid(5, random_prices(288))
    cfg = settings(16, start=(0, 0), end=(0, 0), min_run_minutes=60, max_starts=10)
    plan = plan_flexible(at(0), slots, cfg, IDLE)
    assert plan.resolution_minutes is not None and plan.resolution_minutes > 5
    # without the budget it would have visited far more states than it may
    segments = flexible._timeline(at(0), at(0, day=DAY + datetime.timedelta(days=1)), flexible._clean_slots(slots, None), None)
    assert flexible._state_estimate(segments, 16 * 3600, 3600, 10, False, None) > flexible_solver.STATE_BUDGET
    assert max(solver_states) <= flexible_solver.STATE_BUDGET


def test_a_light_plan_with_seconds_in_now_keeps_every_slot():
    # production times have seconds: the first slot is cut, which must not make a light plan coarse
    slots = grid(15, random_prices(96))
    now = at(9, 40).replace(second=7, microsecond=500)
    plan = plan_flexible(now, slots, settings(4, start=(0, 0), end=(0, 0), min_run_minutes=30, max_starts=4), IDLE)
    assert plan.status == "planned" and plan.resolution_minutes is None


def test_a_running_block_keeps_its_lock_on_a_coarse_plan(solver_states):
    prices = random_prices(288)
    prices[105:120] = [10.0] * 15  # 08:45-10:00 is dear: the block stops as soon as its lock lets it
    slots = grid(5, prices)
    cfg = settings(16, start=(0, 0), end=(0, 0), min_run_minutes=60, max_starts=10)
    now = at(8, 3)
    state = RunState(3 * 3600, at(7, 45), 3)
    plan = plan_flexible(now, slots, cfg, state)
    assert plan.resolution_minutes is not None and max(solver_states) <= flexible_solver.STATE_BUDGET
    # the lock ends at 08:45, which is no edge of the groups (counted from midnight): a group never crosses the end of the lock,
    # so the block runs exactly to it, not to the end of the group around it
    assert (8 * 60 + 45) % plan.resolution_minutes != 0
    assert plan.runs[0] == (at(7, 45), at(8, 45))
    assert len(plan.runs) <= 10 - 3 + 1


def test_holes_between_every_slot_still_give_a_plan_within_the_budget(solver_states):
    # a provider that left out every other 5-minute price: priced slots can't be merged with each other alone
    prices = [price if i % 2 == 0 else None for i, price in enumerate(random_prices(288))]
    slots = grid(5, prices)
    cfg = settings(10, start=(0, 0), end=(0, 0), min_run_minutes=30, max_starts=10)
    plan = plan_flexible(at(0), slots, cfg, IDLE)
    assert max(solver_states, default=0) <= flexible_solver.STATE_BUDGET
    # the last resort merges the holes with their priced neighbours as time without a price: a coarse plan that waits, never
    # one that guesses (with a 30 minute block no known 5-minute slot could be run on its own anyway)
    assert plan.status in ("no_prices", "prices_pending", "insufficient_window") and plan.resolution_minutes is not None
    if plan.status != "insufficient_window":
        assert plan.reason == "work_budget"  # not 'no_real_prices': half of the slots have a price
    priced = [(slot.start, slot.end) for slot in slots if slot.price is not None]
    for start, end in plan.runs:  # never a run in time without a price
        moment = start
        while moment < end:
            assert any(begin <= moment < stop for begin, stop in priced)
            moment += datetime.timedelta(minutes=5)


# ---------------------------------------------------------------------- #
# The optimizer against brute force
# ---------------------------------------------------------------------- #


def oracle(segments, target, min_run, limit, running, forced, use_unpriced=False):
    """Every subset of the segments, judged by the rules of _solve() as documented (not by its programme): (chosen, shortfall)
    of the best valid one. Rules: the first `forced` are chosen; a segment without a price only when forced or with
    `use_unpriced`; a segment only while the run time is below the target or the open block below min_run (or forced); every
    block reaches min_run, but for a running block going on at the first segment, which is no new start; at most `limit` new
    blocks. Best: least shortfall, least cost, least run time, then the plan that runs earliest (at the first difference)."""
    count = len(segments)
    best = None
    for mask in range(1 << count):
        chosen = [index for index in range(count) if mask >> index & 1]
        picked = set(chosen)
        if any(index not in picked for index in range(forced)):
            continue
        if any(segments[index].cost is None and index >= forced and not use_unpriced for index in chosen):
            continue
        done = block = starts = 0
        open_running = False
        valid = True
        for index in range(count):
            if index in picked:
                if not (index < forced or done < target or (block and not open_running and block < min_run)):
                    valid = False
                    break
                if block == 0:
                    if index == 0 and running:
                        open_running = True
                    else:
                        starts += 1
                block += segments[index].seconds
                done += segments[index].seconds
            else:
                if block and not open_running and block < min_run:
                    valid = False
                    break
                block, open_running = 0, False
        if not valid or (block and not open_running and block < min_run):
            continue
        if limit is not None and starts > limit:
            continue
        key = (max(0, target - done), sum(segments[index].cost or 0 for index in chosen), done,
               tuple(-(index in picked) for index in range(count)))
        if best is None or key < best[0]:
            best = (key, chosen)
    return best[1], best[0][0]


def random_segments(rng: random.Random, count: int) -> list[_Segment]:
    """Mixed lengths (a 900 s unit, so min_run 3000 is no whole number of units), negative and missing prices."""
    segments = []
    moment = at(0)
    for _ in range(count):
        seconds = rng.choice((900, 900, 1800, 2700))
        price = None if rng.random() < 0.15 else rng.choice((-0.5, 0.0, 0.1, 0.1, 0.3, 1.0, 2.5))
        end = moment + datetime.timedelta(seconds=seconds)
        cost = None if price is None else int(round(price * seconds * flexible.COST_SCALE / 3600))
        segments.append(_Segment(moment, end, seconds, price, cost))
        moment = end
    return segments


@pytest.mark.parametrize("seed", range(6))
def test_the_optimizer_matches_brute_force(seed):
    rng = random.Random(seed)
    for _case in range(60):
        segments = random_segments(rng, rng.randint(1, 10 if _case % 10 else 12))
        total = sum(segment.seconds for segment in segments)
        target = rng.choice((0, 900, rng.randrange(0, total + 1), total, total + 900))
        min_run = rng.choice((0, 1200, 3000, 3000, 3600))
        limit = rng.choice((None, 0, 1, 1, 2, 3))
        running = rng.random() < 0.3
        forced = rng.randint(0, min(2, len(segments))) if running else 0
        use_unpriced = rng.random() < 0.2
        expected = oracle(segments, target, min_run, limit, running, forced, use_unpriced)
        assert _solve(segments, target, min_run, limit, running, forced, use_unpriced) == expected, (
            segments, target, min_run, limit, running, forced, use_unpriced)


@pytest.mark.parametrize("seed", range(4))
def test_a_fully_priced_plan_matches_brute_force(seed):
    # through plan_flexible(): mixed 15/30/45 minute slots, min run times that are no whole number of slots, max starts and
    # contiguous; the runs, the planned time and the cost are those of the best subset of the slots
    rng = random.Random(100 + seed)
    for _case in range(25):
        slots, moment = [], at(8)
        while moment < at(11):
            length = datetime.timedelta(minutes=rng.choice((15, 30, 45)))
            end = min(moment + length, at(11))
            slots.append(PriceSlot(moment, end, rng.choice((-0.2, 0.1, 0.1, 0.4, 1.0, 3.0))))
            moment = end
        cfg = settings(rng.choice((0.25, 0.5, 1, 1.25, 2)), start=(8, 0), end=(11, 0), min_run_minutes=rng.choice((0, 20, 50, 60)),
                       contiguous=rng.random() < 0.25, max_starts=rng.choice((0, 1, 2, 3)))
        plan = plan_flexible(at(8), slots, cfg, IDLE)
        segments = flexible._timeline(at(8), at(11), flexible._clean_slots(slots, None), None)
        limit = 1 if cfg.contiguous else (cfg.max_starts or None)
        chosen, shortfall = oracle(segments, int(cfg.hours * 3600), cfg.min_run_minutes * 60, limit, False, 0)
        runs: list[list[datetime.datetime]] = []
        for index in chosen:
            if runs and runs[-1][1] == segments[index].start:
                runs[-1][1] = segments[index].end
            else:
                runs.append([segments[index].start, segments[index].end])
        assert plan.runs == tuple(tuple(run) for run in runs), (slots, cfg)
        assert plan.status == ("insufficient_window" if shortfall else "planned")
        assert plan.planned_seconds == sum(segments[index].seconds for index in chosen)
        if chosen:
            assert plan.cost_index == pytest.approx(sum(segments[index].price * segments[index].seconds / 3600 for index in chosen))


AUTUMN_DAY = datetime.date(2026, 10, 25)


def test_KNOWN_LIMITATION_a_priced_repeated_hour_is_counted_once_in_the_plan():
    # KNOWN LIMITATION (kept on purpose, see docs/flexible-load.md): 00:00-03:00 is four real hours. 02:00 costs 0.325 in both
    # passes, the other hours 1.0. The planner counts the priced repeated hour once, so a need of four hours looks like three
    # hours (10800 s, insufficient_window, cost 2.325). The correct values would be planned 14400 s and cost 2.65 (what the
    # sensors planned_cost/planned_energy show, in real time).
    day = AUTUMN_DAY
    slots = hourly(at(0, day=day), [1.0, 1.0, 0.325, 1.0, 1.0, 1.0])
    cfg = settings(4, start=(0, 0), end=(3, 0))
    now = datetime.datetime(2026, 10, 25, 0, 0, tzinfo=CPH, fold=0)
    plan = plan_flexible(now, slots, cfg, IDLE, tz=CPH, window=(at(0, day=day), at(3, day=day)))
    assert plan.status == "insufficient_window" and plan.planned_seconds == 10800
    assert plan.cost_index == pytest.approx(2.325)


def test_KNOWN_LIMITATION_the_cheapest_two_hours_are_chosen_once_for_a_repeated_hour():
    # KNOWN LIMITATION (kept on purpose, see docs/flexible-load.md): 00:00-04:00 is five real hours. 02:00 costs 0.1 in both
    # passes, the others 0.5. Both passes of 02:00 (0.2 for two real hours) is the cheapest plan. The planner counts 02:00 once
    # and chooses it with one 0.5 hour instead (cost 0.6). The correct value would be cost 0.2.
    day = AUTUMN_DAY
    slots = hourly(at(0, day=day), [0.5, 0.5, 0.1, 0.5, 0.5])
    cfg = settings(2, start=(0, 0), end=(4, 0))
    now = datetime.datetime(2026, 10, 25, 0, 0, tzinfo=CPH, fold=0)
    plan = plan_flexible(now, slots, cfg, IDLE, tz=CPH, window=(at(0, day=day), at(4, day=day)))
    assert plan.status == "planned" and plan.planned_seconds == 7200
    assert plan.cost_index == pytest.approx(0.6)


def test_the_second_pass_of_a_priced_hour_is_planned_after_the_first_pass_ran():
    # the plan from 01:00 UTC (02:00 CET, the second pass), running since 00:00 UTC (02:00 CEST) for one hour: the rest of the need
    # (one hour) is the second pass of 02:00, priced 0.1, the cheapest; the plan counts it and the run is done after it
    day = AUTUMN_DAY
    slots = hourly(at(0, day=day), [1.0, 1.0, 0.1, 1.0, 1.0])
    cfg = settings(2, start=(0, 0), end=(4, 0))
    since = datetime.datetime(2026, 10, 25, 0, 0, tzinfo=datetime.timezone.utc)
    now = datetime.datetime(2026, 10, 25, 1, 0, tzinfo=datetime.timezone.utc)
    plan = plan_flexible(now, slots, cfg, RunState(3600.0, since, 1), tz=CPH, window=(at(0, day=day), at(4, day=day)))
    assert plan.status == "planned" and plan.planned_seconds == 3600 and plan.remaining_seconds == 0
    assert plan.cost_index == pytest.approx(0.1)
    start, end = plan.runs[0]
    assert flexible.real_time(end, CPH) == datetime.datetime(2026, 10, 25, 2, 0, tzinfo=datetime.timezone.utc)
