"""What the read-only AI lookup tools answer from: the published results of one battery and the cheapest run in its prices."""
from __future__ import annotations

import bisect
import collections
import datetime
import math
from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.util import dt as dt_util

from ..const import price_decimals
from ..const.base import supported_action, unsupported_actions
from ..utils.flexible import real_time

PLAN_MAX_ROWS = 48  # one row per clock hour: 48 hours reach at least tomorrow evening
SAVINGS_MONTHS = 13  # the analysis publishes at most this many months
REASON_CODES_MAX = 12
MAX_RUN_HOURS = 24.0
MAX_WITHIN_HOURS = 168.0
MIN_RUN_KWH, MAX_RUN_KWH = 0.1, 50.0  # the energy of a run, the limits of the number appliance_energy
_HOUR = datetime.timedelta(hours=1)
_QUARTER = datetime.timedelta(minutes=15)
# the actions the plan lists by an hour or a period start (the names the plan publishes, planner.py)
_LISTED_ACTIONS = (
    ("force_solar_only_charging_timestamps", "force_solar_only_charging"),
    ("blocked_solar_charge_timestamps", "blocked_solar_charge"),
    ("discharge_timestamps", "discharge_allowed"),
    ("force_powerwall_max_hours_old_discharge_timestamps", "discharge_allowed"),
)


# ---------------------------------------------------------------------- #
# Small helpers
# ---------------------------------------------------------------------- #


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _aware(value: Any) -> datetime.datetime | None:
    """An aware ISO time from the published attributes, else None."""
    if not isinstance(value, str):
        return None
    moment = dt_util.parse_datetime(value)
    return moment if moment is not None and moment.tzinfo is not None else None


def _as_naive(value: Any) -> datetime.datetime | None:
    """A naive local time: a datetime as the plan publishes it, or an ISO string (the price chart). Aware values give None."""
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=None) if value.tzinfo is None else None
    if isinstance(value, str):
        try:
            moment = datetime.datetime.fromisoformat(value)
        except ValueError:
            return None
        return moment if moment.tzinfo is None else None
    return None


def _iso(moment: datetime.datetime, tz: datetime.tzinfo) -> str:
    """An aware moment as a local ISO time with its offset."""
    return moment.astimezone(tz).isoformat(timespec="minutes")


def _local_iso(local: datetime.datetime, tz: datetime.tzinfo) -> str:
    """A naive local wall-clock time (first pass of a repeated hour) as a local ISO time with its offset."""
    return _iso(real_time(local, tz), tz)


def _hours(span: datetime.timedelta) -> float:
    return span.total_seconds() / 3600.0


def _round(value: float | None, decimals: int) -> float | None:
    return None if value is None else round(value, decimals)


# ---------------------------------------------------------------------- #
# Price periods and the cheapest run (pure)
# ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Period:
    """One price period of the plan's price chart: naive local times, buy and sell per kWh, forecast marking of the buy price."""

    start: datetime.datetime
    end: datetime.datetime
    buy: float
    sell: float | None
    forecast: bool


@dataclass(frozen=True)
class _Slot:
    """One priced real interval (UTC) with its buy price per kWh and its forecast marking."""

    start: datetime.datetime
    end: datetime.datetime
    price: float
    forecast: bool


def _grid_of(starts: list[datetime.datetime]) -> datetime.timedelta:
    """The grid of the rows: their smallest spacing (gaps never make rows closer). One row alone: an hour at :00, else a quarter."""
    if len(starts) < 2:
        return _HOUR if starts and starts[0].minute == 0 else _QUARTER
    return min(later - earlier for earlier, later in zip(starts, starts[1:]))


def periods_from_rows(rows: Any) -> list[_Period]:
    """The price periods of the plan's price chart (attribute price_chart of powerwall_action, prices/chart_rows.py).

    Each row lasts one slot of the grid: the smallest spacing between the rows (a quarter grid or an hourly grid). A row is never
    stretched over a gap: 11:00 with 11:15-11:45 missing lasts a quarter. The exception is an hour filled from the price history: a
    :00 row that is forecast and alone in its clock hour lasts the hour. No row lasts past the next row. Rows without a usable time
    or buy price are left out, and so are repeated starts (the first counts)."""
    parsed: list[tuple[datetime.datetime, float, float | None, bool]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        start, buy = _as_naive(row.get("time")), _finite(row.get("buy"))
        if start is None or buy is None:
            continue
        parsed.append((start, buy, _finite(row.get("sell")), row.get("forecast") is True))
    parsed.sort(key=lambda item: item[0])
    unique = [item for index, item in enumerate(parsed) if index == 0 or parsed[index - 1][0] != item[0]]
    grid = _grid_of([item[0] for item in unique])
    in_hour = collections.Counter(item[0].replace(minute=0, second=0, microsecond=0) for item in unique)
    periods: list[_Period] = []
    for index, (start, buy, sell, forecast) in enumerate(unique):
        following = unique[index + 1][0] if index + 1 < len(unique) else None
        hour_filled = forecast and start.minute == 0 and in_hour[start.replace(minute=0, second=0, microsecond=0)] == 1
        end = start + (_HOUR if hour_filled else grid)
        if following is not None:
            end = min(end, following)
        periods.append(_Period(start, end, buy, sell, forecast))
    return periods


def slots_from_periods(periods: list[_Period], tz: datetime.tzinfo) -> list[_Slot]:
    """The periods as real UTC intervals (first pass of a repeated hour), sorted by start. A period lasts its own length of real
    time: the last period before the second pass of a repeated hour ends in the first pass, not at the end of the repeated hour
    (the live chart has no prices for the second pass)."""
    slots = []
    for period in periods:
        start = real_time(period.start, tz)
        end = min(real_time(period.end, tz), start + (period.end - period.start))
        if end > start:
            slots.append(_Slot(start, end, period.buy, period.forecast))
    return sorted(slots, key=lambda slot: slot.start)


class _Stretch:
    """Slots that follow each other without a gap, so a run can lie inside it. cum[i] is the cost of its first i slots."""

    def __init__(self, slots: list[_Slot]) -> None:
        self.slots = slots
        self.start = slots[0].start
        self.end = slots[-1].end
        self.starts = [slot.start for slot in slots]
        self.ends = [slot.end for slot in slots]
        self.cum = [0.0]
        for slot in slots:
            self.cum.append(self.cum[-1] + slot.price * _hours(slot.end - slot.start))

    def integral(self, moment: datetime.datetime) -> float:
        """Cost (price x hours) of the stretch from its start to `moment`, which lies inside the stretch."""
        if moment >= self.end:
            return self.cum[-1]
        index = bisect.bisect_right(self.starts, moment) - 1
        slot = self.slots[index]
        return self.cum[index] + slot.price * _hours(moment - slot.start)

    def cost(self, start: datetime.datetime, length: datetime.timedelta) -> float:
        return self.integral(start + length) - self.integral(start)

    def candidates(self, low: datetime.datetime, high: datetime.datetime, length: datetime.timedelta) -> set[datetime.datetime]:
        """The starts where the cost can change its slope: the window's edges, each slot start, and each start that ends the run
        on a slot end. The cost is linear between them, so the cheapest start is one of them. At most 2 per slot."""
        points = {low, high}
        points.update(start for start in self.starts if low <= start <= high)
        points.update(end - length for end in self.ends if low <= end - length <= high)
        return points


def _stretches(slots: list[_Slot]) -> list[_Stretch]:
    groups: list[list[_Slot]] = []
    for slot in slots:
        if groups and groups[-1][-1].end == slot.start:
            groups[-1].append(slot)
        else:
            groups.append([slot])
    return [_Stretch(group) for group in groups]


def cheapest_run(
    now: datetime.datetime,
    slots: list[_Slot],
    run_hours: float,
    limit: datetime.datetime | None,
    tz: datetime.tzinfo,
) -> dict[str, Any]:
    """The cheapest unbroken run of run_hours starting at or after now and ending by limit (aware datetimes).

    Exact in real time: a run lies inside one stretch of priced time (no gap), its cost is the buy price integrated over it, and
    the cheapest start is one of the candidates of _Stretch.candidates(). The work is about n log n for n slots, on the event
    loop, for a plan of a few days. Ties go to the earlier start. Starting now is costed the same way, so the saving against now
    is never negative. Without a limit the run must end within the known prices."""
    now = now.astimezone(datetime.timezone.utc)
    second_pass = now.astimezone(tz).fold == 1  # the second pass of a repeated hour has no prices in live data
    if not slots:
        return {"available": False, "reason": "no_prices"}
    length = datetime.timedelta(hours=run_hours)
    known_end = max(slot.end for slot in slots)
    hard = known_end if limit is None else min(limit.astimezone(datetime.timezone.utc), known_end)
    if hard - now < length:
        reason = "window_too_short" if limit is not None and limit < known_end else "prices_not_known_far_enough"
        return {"available": False, "reason": reason, "known_until": _iso(known_end, tz)}
    stretches = _stretches(slots)
    best: tuple[float, datetime.datetime] | None = None
    for stretch in stretches:
        low = max(now, stretch.start)
        high = min(hard, stretch.end) - length
        if high < low:
            continue
        for start in sorted(stretch.candidates(low, high, length)):
            cost = stretch.cost(start, length)
            if best is None or cost < best[0] - 1e-9:
                best = (cost, start)
    if best is None:
        return {"available": False, "reason": "no_unbroken_priced_run", "known_until": _iso(known_end, tz)}
    cost, start = best
    finish = start + length
    in_run = [slot for slot in slots if slot.start < finish and slot.end > start]
    now_cost: float | None = None
    for stretch in stretches:
        if stretch.start <= now < stretch.end and now + length <= min(hard, stretch.end):
            now_cost = stretch.cost(now, length)
    result: dict[str, Any] = {
        "available": True,
        "start": _iso(start, tz),
        "finish": _iso(finish, tz),
        "cost_for_1_kw": round(cost, 4),
        "uses_forecast_prices": any(slot.forecast for slot in in_run),
        "known_until": _iso(known_end, tz),
    }
    if second_pass:
        result["started_now"] = {"available": False, "reason": "second_pass_of_repeated_hour"}
        result["saving_for_1_kw_vs_now"] = None
    elif now_cost is None:
        result["started_now"] = {"available": False, "reason": "not_priced_unbroken_from_now"}
        result["saving_for_1_kw_vs_now"] = None
    else:
        result["started_now"] = {"available": True, "cost_for_1_kw": round(now_cost, 4)}
        result["saving_for_1_kw_vs_now"] = round(max(now_cost - cost, 0.0), 4)
    return result


# ---------------------------------------------------------------------- #
# The plan's published figures (pure)
# ---------------------------------------------------------------------- #


def expected_levels(flow: Any) -> dict[datetime.datetime, int]:
    """Clock hour (naive local) -> battery level in percent at the end of that hour, from powerwall_action's attribute
    battery_level_flow (one entry per plan hour: the level the plan expects at the end of it, planner.py). Entries that are not a
    percentage are left out."""
    levels: dict[datetime.datetime, int] = {}
    for item in flow if isinstance(flow, list) else []:
        if not isinstance(item, dict):
            continue
        hour, value = _as_naive(item.get("hour")), _finite(item.get("battery_level"))
        if hour is None or value is None:
            continue
        levels[hour.replace(minute=0, second=0, microsecond=0)] = int(round(value))
    return levels


def _action_lookup(attributes: dict[str, Any], flow_hours: set[datetime.datetime],
                   unsupported: frozenset[str]) -> Callable[[_Period], str | None]:
    """The action the plan lists for a price period: the charge and sale periods by their own times (each session with its end),
    else the listed hours and periods. In an hour of the plan's battery level flow that lists nothing, the engine's default
    (solar only); any other hour gets no action. Every action is what the battery runs (supported_action, the configured
    unsupported actions); None when the plan lists no action for it."""

    def periods_of(name: str) -> list[tuple[datetime.datetime, datetime.datetime]]:
        found = []
        for item in attributes.get(name) or []:
            if isinstance(item, dict):
                start, end = _as_naive(item.get("start")), _as_naive(item.get("end"))
                if start is not None and end is not None:
                    found.append((start, end))
        return found

    charge = periods_of("charge_periods")
    sale = periods_of("force_discharge_periods")
    listed = []
    for name, action in _LISTED_ACTIONS:
        moments = {moment for moment in (_as_naive(value) for value in attributes.get(name) or []) if moment is not None}
        listed.append((moments, action))

    def action_of(period: _Period) -> str | None:
        if any(start <= period.start < end for start, end in charge):
            return supported_action("grid_charging", unsupported)
        if any(start <= period.start < end for start, end in sale):
            return supported_action("force_discharge", unsupported)
        hour = period.start.replace(minute=0, second=0, microsecond=0)
        for moments, action in listed:
            if period.start in moments or hour in moments:
                return supported_action(action, unsupported)
        # the engine's default (planning.py, the last branch) for the hours the plan covers: a charge covers only its own price
        # period, so the rest is not charged. An hour the plan does not cover gets no action.
        if hour in flow_hours:
            return supported_action("force_solar_only_charging", unsupported)
        return None

    return action_of


# ---------------------------------------------------------------------- #
# Reading the published results of one battery
# ---------------------------------------------------------------------- #


def _plan_state(coordinator: Any, now: datetime.datetime, tz: datetime.tzinfo) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the state of the published plan for the answer, the action's attributes).

    plan_calculated is the time of the plan's own calculation (published with the measured level, planner.py). last_checked is
    `updated`: the time a calculation last got all the way through and renewed the action (planning.py stamp_action). A calculation
    that failed (calculation_ok False) gives no figures, whatever the plan said before. Nothing here reads the end of a job."""
    attributes = coordinator.attributes.get("powerwall_action") or {}
    calculated = _aware(attributes.get("plan_calculated"))
    checked = _aware(attributes.get("updated"))
    valid_until = _aware(attributes.get("valid_until"))
    state: dict[str, Any] = {
        "plan_calculated": _iso(calculated, tz) if calculated is not None else None,
        "plan_valid_until": _iso(valid_until, tz) if valid_until is not None else None,
        "last_checked": _iso(checked, tz) if checked is not None else None,
    }
    if calculated is None or "charge_periods" not in attributes:
        return {**state, "available": False, "reason": "not_calculated_yet"}, attributes
    if attributes.get("calculation_ok") is False:
        return {**state, "available": False, "reason": "calculation_failed"}, attributes
    if valid_until is None or now >= valid_until:
        return {**state, "available": False, "reason": "plan_stale"}, attributes
    return {**state, "available": True}, attributes


def _battery_level(coordinator: Any, tz: datetime.tzinfo) -> dict[str, Any]:
    """The battery level as the sensor read it at the last calculation. Not measured: no percentage, never the fail-safe."""
    measured = (coordinator.attributes.get("powerwall_action") or {}).get("battery_level_measured")
    if not isinstance(measured, dict) or _finite(measured.get("percent")) is None:
        return {"percent": None, "reason": "not_measured"}
    when = _aware(measured.get("read_at"))
    return {"percent": round(_finite(measured.get("percent")) or 0.0, 1), "read_at": _iso(when, tz) if when else None}


def _next_charge_period(attributes: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo) -> dict[str, str] | None:
    """The grid charge period that is running now or comes next (the plan's charge_periods, sorted by start)."""
    now_local = now.astimezone(tz).replace(tzinfo=None)
    for item in attributes.get("charge_periods") or []:
        if not isinstance(item, dict):
            continue
        start, end = _as_naive(item.get("start")), _as_naive(item.get("end"))
        if start is not None and end is not None and end > now_local:
            return {"start": _local_iso(start, tz), "end": _local_iso(end, tz)}
    return None


def _rules(coordinator: Any, attributes: dict[str, Any]) -> list[dict[str, str]]:
    """The rules behind the action, as codes with their texts (charging_type.<code>.description): no emoji, no markdown."""
    codes = attributes.get("rules_now")
    texts = getattr(coordinator, "texts", None) or {}
    rules = []
    for code in [code for code in codes or [] if isinstance(code, str)][:REASON_CODES_MAX]:
        rules.append({"code": code, "description": texts.get(f"charging_type.{code}.description", code)})
    return rules


def _recent_changes(coordinator: Any) -> list[dict[str, Any]]:
    """The last changes made through the changing API (coordinator/control_state.py): read only, shown here."""
    log = getattr(getattr(coordinator, "control_state", None), "log", None)
    return [dict(item) for item in log[-10:]] if isinstance(log, list) else []


def _level_target(attributes: dict[str, Any], tz: datetime.tzinfo, decimals: int) -> dict[str, Any] | None:
    """The battery level target of the plan (engine/level_target.py level_target_summary()), None while it is off. An extra cost
    that is not known is null, never 0."""
    target = attributes.get("level_target")
    if not isinstance(target, dict):
        return None

    def local(value: Any) -> str | None:
        naive = _as_naive(value)
        return _local_iso(naive, tz) if naive is not None else None

    return {
        "level_percent": target.get("level"),
        "ready_by": target.get("time"),
        "changes_nothing_because": target.get("no_effect"),
        "days": [
            {"ready_by": local(item.get("at")), "expected_percent": item.get("expected_percent"), "reached": item.get("reached")}
            for item in target.get("targets") or [] if isinstance(item, dict)
        ],
        "waiting_for_prices_from": local(target.get("waiting_for_prices")),
        "extra_cost": _round(target.get("extra_cost"), decimals),
        "extra_cost_until": local(target.get("until")),
        "reached_without_target": target.get("met_without"),
    }


def _status(coordinator: Any, now: datetime.datetime, tz: datetime.tzinfo, currency: str | None) -> dict[str, Any]:
    state, attributes = _plan_state(coordinator, now, tz)
    result: dict[str, Any] = {**state, "currency": currency, "recent_changes": _recent_changes(coordinator)}
    if not state["available"]:
        return result
    decimals = price_decimals(coordinator.config)
    held_until = _aware(attributes.get("held_until"))
    second_pass = now.astimezone(tz).fold == 1
    now_local = now.astimezone(tz).replace(tzinfo=None)
    periods = periods_from_rows(attributes.get("price_chart"))
    current = None if second_pass else next((period for period in periods if period.start <= now_local < period.end), None)
    if second_pass:
        price_now: dict[str, Any] = {"available": False, "reason": "second_pass_of_repeated_hour"}
    elif current is None:
        price_now = {"available": False, "reason": "no_price_period"}
    else:
        price_now = {
            "buy": _round(current.buy, decimals),
            "sell": _round(current.sell, decimals),
            "buy_forecast": current.forecast,
            "period_start": _local_iso(current.start, tz),
            "period_end": _local_iso(current.end, tz),
        }
    reason_code = attributes.get("reason_code")
    result.update(
        {
            "action_now": coordinator.data.get("powerwall_action"),
            "automation_test": attributes.get("automation_test") is True,
            "reason_code": reason_code if isinstance(reason_code, str) else None,
            "rules": _rules(coordinator, attributes),
            "held": held_until is not None and now < held_until,
            "held_until": _iso(held_until, tz) if held_until is not None else None,
            "next_charge_period": _next_charge_period(attributes, now, tz),
            "battery_level": _battery_level(coordinator, tz),
            "level_target": _level_target(attributes, tz, decimals),
            "price_now": price_now,
            "sell_forecast_marked": False,  # the price chart marks only the buy price as a forecast
        }
    )
    return result


def _spans_of_actions(group: list[_Period], action_of: Callable[[_Period], str | None], tz: datetime.tzinfo) -> list[dict[str, str]]:
    """The actions of an hour's periods, each run of periods with the same action as one entry with its own start and end."""
    spans: list[list[Any]] = []
    for period in group:
        action = action_of(period)
        if action is None:
            continue
        if spans and spans[-1][0] == action and spans[-1][2] == period.start:
            spans[-1][2] = period.end
        else:
            spans.append([action, period.start, period.end])
    return [{"action": action, "start": _local_iso(start, tz), "end": _local_iso(end, tz)} for action, start, end in spans]


def _hour_rows(periods: list[_Period], action_of: Callable[[_Period], str | None], levels: dict[datetime.datetime, int],
               measured: bool, tz: datetime.tzinfo, decimals: int) -> list[dict[str, Any]]:
    """One row per clock hour (at most PLAN_MAX_ROWS). buy_average and sell are the means of the hour's periods weighted by their
    length; buy_min and buy_max are the lowest and highest buy price. actions lists what the plan does in the hour, by period."""
    hours: dict[datetime.datetime, list[_Period]] = {}
    for period in periods:
        hours.setdefault(period.start.replace(minute=0, second=0, microsecond=0), []).append(period)
    rows = []
    for hour in sorted(hours)[:PLAN_MAX_ROWS]:
        group = hours[hour]
        weights = [_hours(period.end - period.start) for period in group]
        total = sum(weights) or 1.0
        buys = [period.buy for period in group]
        sells = [period.sell for period in group]
        level = levels.get(hour) if measured else None
        rows.append(
            {
                "start": _local_iso(group[0].start, tz),
                "end": _local_iso(hour + _HOUR, tz),
                "buy_average": _round(sum(buy * weight for buy, weight in zip(buys, weights)) / total, decimals),
                "buy_min": _round(min(buys), decimals),
                "buy_max": _round(max(buys), decimals),
                "sell": _round(sum(sell * weight for sell, weight in zip(sells, weights)) / total, decimals)
                if all(sell is not None for sell in sells) else None,
                "buy_forecast": any(period.forecast for period in group),
                "actions": _spans_of_actions(group, action_of, tz),
                "expected_level_percent": level,
                "expected_level_reason": None if level is not None else ("not_measured" if not measured else "not_predicted"),
            }
        )
    return rows


def _plan(coordinator: Any, now: datetime.datetime, tz: datetime.tzinfo, currency: str | None) -> dict[str, Any]:
    state, attributes = _plan_state(coordinator, now, tz)
    result: dict[str, Any] = {**state, "currency": currency}
    if not state["available"]:
        return result
    decimals = price_decimals(coordinator.config)
    periods = periods_from_rows(attributes.get("price_chart"))
    now_local = now.astimezone(tz).replace(tzinfo=None)
    upcoming = [period for period in periods if period.end > now_local]
    level = _battery_level(coordinator, tz)
    levels = expected_levels(attributes.get("battery_level_flow"))
    rows = _hour_rows(upcoming, _action_lookup(attributes, set(levels), unsupported_actions(coordinator.config)), levels,
                      level["percent"] is not None, tz, decimals)
    hours_left = len({period.start.replace(minute=0, second=0, microsecond=0) for period in upcoming})
    result.update(
        {
            "battery_level": level,
            "hours": rows,
            "hours_truncated": hours_left > PLAN_MAX_ROWS,
            "known_until": _local_iso(max(period.end for period in periods), tz) if periods else None,
            "sell_forecast_marked": False,  # the price chart marks only the buy price as a forecast
        }
    )
    return result


def _cheapest(coordinator: Any, now: datetime.datetime, tz: datetime.tzinfo, run_hours: float,
              limit: datetime.datetime | None, currency: str | None) -> dict[str, Any]:
    state, attributes = _plan_state(coordinator, now, tz)
    if not state["available"]:
        return {**state, "currency": currency}
    slots = slots_from_periods(periods_from_rows(attributes.get("price_chart")), tz)
    return {**state, **cheapest_run(now, slots, run_hours, limit, tz), "currency": currency,
            "run_hours": run_hours, "price_basis": "buy price of the plan"}


def _savings(coordinator: Any, now: datetime.datetime, currency: str | None) -> dict[str, Any]:
    analysis = coordinator.attributes.get("analysis") or {}
    months = [row for row in analysis.get("months") or [] if isinstance(row, dict) and isinstance(row.get("month"), str)]
    months = months[-SAVINGS_MONTHS:]
    if not months:
        return {"available": False, "reason": "no_months_published", "currency": currency}

    def count(value: Any) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def figure(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "month": row["month"],
            "savings_after_wear": _round(_finite(row.get("savings")), 2),
            # saved_* are estimated for a month without priced hours: the flag belongs to them, not to savings
            "saved_battery": _round(_finite(row.get("saved_battery")), 2),
            "saved_solar": _round(_finite(row.get("saved_solar")), 2),
            "saved_total": _round(_finite(row.get("saved_total")), 2),
            "saved_estimated": row.get("savings_estimated") is True,
            # part of the month is unrecorded or has no real prices (publishing.py): its saved figures cover that part only
            "saved_partial": row.get("savings_partial") if isinstance(row.get("savings_partial"), bool) else None,
            # against the inverter's own control (plain self-use), always an estimate: the days that could be compared, and the others
            "estimated_saved_vs_self_use": _round(_finite(row.get("saved_self_use")), 2),
            "vs_self_use_days": count(row.get("self_use_days")),
            "vs_self_use_days_left_out": count(row.get("self_use_missing")),
        }

    rows = [figure(row) for row in months]

    def total_count(key: str) -> int | None:
        known = [row[key] for row in rows if row[key] is not None]
        return sum(known) if known else None

    this_key = now.strftime("%Y-%m")
    values = [row["savings_after_wear"] for row in rows if row["savings_after_wear"] is not None]
    self_use = [row["estimated_saved_vs_self_use"] for row in rows if row["estimated_saved_vs_self_use"] is not None]
    return {
        "available": True,
        "currency": currency,
        "period": {"from": rows[0]["month"], "to": rows[-1]["month"], "months": len(rows)},
        "total_savings_after_wear": round(sum(values), 2) if values else None,
        "total_estimated_saved_vs_self_use": round(sum(self_use), 2) if self_use else None,
        "total_vs_self_use_days": total_count("vs_self_use_days"),
        "total_vs_self_use_days_left_out": total_count("vs_self_use_days_left_out"),
        # the months whose figures cover only part of the month: the total includes them as they are
        "partial_months": [row["month"] for row in rows if row["saved_partial"] is True],
        "this_month": next((row for row in rows if row["month"] == this_key), {"month": this_key, "reason": "not_published"}),
        "months": rows,
    }
