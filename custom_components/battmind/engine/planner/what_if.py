"""The what-if calculation of the planner."""
from __future__ import annotations

import datetime
import math
import time
from bisect import bisect_left
from copy import deepcopy

from ...const import (
    NUMBER_SETTINGS,
    SELECT_SETTINGS,
    SWITCH_SETTINGS,
    TEXT_SETTINGS,
    WHAT_IF_NUMBERS,
    WHAT_IF_SWITCHES,
    WHAT_IF_TEXTS,
    price_decimals,
    unsupported_switches,
)
from ..optimizer import OptimizerConfig, OptimizerHour
from ..energy.energy import derive_power_values
from ...prices.base import calculate_sell_price, is_number
from ...utils.efficiency import efficiency_curve_mapping, parse_efficiency_curve
from ...utils.power import unique_entity_ids, unit_factor_to_w
from ...utils.helpers import float_or_none
from .replay import replay_history

# seconds between two progress reports of a running simulation
PROGRESS_INTERVAL = 10.0
# missing hours of the requested period that are reported (and estimated)
MIN_MISSING_HOURS = 24
# the estimate of the requested period needs simulated data for this share of its hours
MIN_ESTIMATE_COVERAGE = 0.5
# a calendar month estimates missing hours with this many simulated hours (or a quarter of a short period)
MIN_REFERENCE_HOURS = 7 * 24
# Annualized module comparisons require a full rolling year and monthly coverage.
ANNUAL_HOURS = 365 * 24
MIN_MODULE_ANNUAL_HOURS = math.ceil(ANNUAL_HOURS * 0.9)

# what-if input -> battery configuration (config["solar"])
_CONFIG_OVERRIDES = {
    "battery_size": "powerwall_battery_size",
    "minimum_level": "powerwall_battery_level_min",
    "maximum_level": "powerwall_battery_level_max",
    "max_charging_power": "powerwall_charging_power_limit",
    "max_discharging_power": "powerwall_discharging_power",
    "wear_cost_per_kwh": "powerwall_wear_cost_per_kwh",
}


# A tariff of another day only stands in for an hour when it is this close (the distribution tariff changes with the
# season and the grid company); further away the hour is left out of the simulation like an hour without tariffs.
MAX_TARIFF_DISTANCE_DAYS = 31


def _same_hour_value(values: dict[float, float], timestamp: float, tz) -> tuple[float, bool] | None:
    """The recorded tariff of the hour, else the one of the same local time of day on the nearest day.

    Tariffs depend on the time of day, so the value of another hour is never used (the live provider takes the
    same time of day from the latest known day too). Within MAX_TARIFF_DISTANCE_DAYS, the earlier day wins a tie.
    Returns (value, exact) or None when there is no value of that hour of the day near enough."""
    if timestamp in values:
        return values[timestamp], True
    local_hour = datetime.datetime.fromtimestamp(timestamp, tz).hour
    for days in range(1, MAX_TARIFF_DISTANCE_DAYS + 1):
        for direction in (-1, 1):
            for shift in (0, -3600, 3600):  # a day is 23 or 25 hours long when the clocks change
                candidate = timestamp + direction * days * 86400 + shift
                value = values.get(candidate)
                if value is not None and datetime.datetime.fromtimestamp(candidate, tz).hour == local_hour:
                    return value, False
    return None


def _nearest_eds_tariffs(
    history: list[tuple[float, dict]], timestamp: float, hour: int,
    max_distance: float = MAX_TARIFF_DISTANCE_DAYS * 86400.0,
) -> tuple[dict[str, float], bool] | None:
    """Read the hourly tariff schedule from the closest recorded EDS state, within max_distance seconds."""
    if not history:
        return None
    index = bisect_left(history, (timestamp,))
    candidates = history[max(0, index - 1):min(len(history), index + 1)]
    nearest_timestamp, schedule = min(
        candidates, key=lambda row: (abs(row[0] - timestamp), row[0] > timestamp)
    )
    if abs(nearest_timestamp - timestamp) > max_distance:
        return None
    additional = schedule.get("additional_tariffs") or {}
    hourly = schedule.get("tariffs") or {}
    try:
        tariffs = {
            "transmissions_nettarif": float(additional["transmissions_nettarif"]),
            "systemtarif": float(additional["systemtarif"]),
            "elafgift": float(additional["elafgift"]),
            "tariffs": float(hourly[str(hour)]),
            "surcharge": 0.0,
        }
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in tariffs.values()):
        return None
    return tariffs, nearest_timestamp == timestamp


def _standby_use(hours: list[OptimizerHour], power: float) -> tuple[float, float, dict[str, float]]:
    """(kWh, cost, cost per "YYYY-MM") of a constant draw of power W in the simulated hours.

    A kWh of solar surplus used is a sale less; the rest is bought. Without a possible (or known) sale all of it is bought,
    so missing sell data never makes it free. It is the same for every setup with a battery.
    """
    per_hour = power / 1000.0
    total = 0.0
    months: dict[str, float] = {}
    for hour in hours:
        surplus = min(hour.solar, per_hour) if hour.can_sell else 0.0
        cost = surplus * hour.sell + (per_hour - surplus) * hour.buy
        total += cost
        key = hour.timestamp.strftime("%Y-%m")
        months[key] = months.get(key, 0.0) + cost
    return per_hour * len(hours), total, months


def _requested_hours_per_month(start: float, end: float, tz) -> dict[str, int]:
    """Hours of the requested period per local calendar month ("YYYY-MM")."""
    months: dict[str, int] = {}
    timestamp = start
    while timestamp < end:
        key = datetime.datetime.fromtimestamp(timestamp, tz).strftime("%Y-%m")
        months[key] = months.get(key, 0) + 1
        timestamp += 3600
    return months


def _reference_months(
    requested: dict[str, int], simulated: dict[str, int], minimum_hours: float
) -> tuple[dict[str, list[int]], list[str]] | None:
    """Calendar months (1-12) that estimate the missing hours of each requested month.

    A month uses its own simulated hours of the same calendar month (any year) when they are
    enough, else the nearest calendar months with enough data (both on a tie). Returns the
    references and the months estimated from other months, or None without any reference.
    """
    pooled: dict[int, int] = {}
    for key, hours in simulated.items():
        pooled[int(key[5:])] = pooled.get(int(key[5:]), 0) + hours
    candidates = [month for month, hours in pooled.items() if hours >= minimum_hours]
    if not candidates:
        return None
    references, from_other_months = {}, []
    for key, hours in requested.items():
        if hours - simulated.get(key, 0) <= 0:
            continue
        month = int(key[5:])
        if month in candidates:
            references[key] = [month]
            continue

        def distance(candidate: int) -> int:
            return min((candidate - month) % 12, (month - candidate) % 12)

        nearest = min(distance(candidate) for candidate in candidates)
        references[key] = sorted(candidate for candidate in candidates if distance(candidate) == nearest)
        from_other_months.append(key)
    return references, from_other_months


def _estimated_bill(
    requested: dict[str, int], simulated: dict[str, int], months: dict[str, dict], references: dict[str, list[int]]
) -> float:
    """Bill with the battery of the missing hours: the average bill per hour of the reference months."""
    pooled: dict[int, list[float]] = {}
    for key, month in months.items():
        total = pooled.setdefault(int(key[5:]), [0.0, 0])
        total[0] += month["bill"]
        total[1] += month["hours"]
    estimated = 0.0
    for key, reference in references.items():
        per_hour = sum(pooled[month][0] / pooled[month][1] for month in reference) / len(reference)
        estimated += (requested[key] - simulated.get(key, 0)) * per_hour
    return estimated


def _module_annualization(
    timestamps: list[float], requested_period: dict | None, tz, missing_sell_price: bool = False,
    missing_sell_cost: bool = False,
) -> dict:
    """Assess unique matched UTC grid hours in each local month of a rolling year."""
    represented_months = sorted({datetime.datetime.fromtimestamp(ts, tz).month for ts in timestamps})
    months: dict[str, dict[str, int]] = {}
    reason = None
    expected: set[float] = set()
    if not requested_period:
        reason = "missing_requested_period"
    else:
        start, end = float(requested_period["start"]), float(requested_period["end"])
        if not math.isfinite(start) or not math.isfinite(end) or end - start != ANNUAL_HOURS * 3600:
            reason = "partial_year"
        else:
            for index in range(ANNUAL_HOURS):
                ts = start + index * 3600
                expected.add(ts)
                key = datetime.datetime.fromtimestamp(ts, tz).strftime("%Y-%m")
                month = months.setdefault(key, {"expected_hours": 0, "matched_hours": 0})
                month["expected_hours"] += 1
            for ts in set(timestamps) & expected:
                key = datetime.datetime.fromtimestamp(ts, tz).strftime("%Y-%m")
                months[key]["matched_hours"] += 1
    matched = len(set(timestamps) & expected)
    if reason is None:
        if len(timestamps) != matched:
            reason = "unexpected_timestamps"
        elif missing_sell_price:
            reason = "missing_sell_price"
        elif missing_sell_cost:
            reason = "missing_sell_cost"
        elif any(month["matched_hours"] * 10 < month["expected_hours"] * 9 for month in months.values()):
            reason = "insufficient_monthly_coverage"
    return {
        "available": reason is None,
        "matched_hours": matched if expected else len(set(timestamps)),
        "minimum_matched_hours": (
            sum((month["expected_hours"] * 9 + 9) // 10 for month in months.values())
            if months else MIN_MODULE_ANNUAL_HOURS
        ),
        "represented_months": represented_months,
        "months": months,
        "reason": reason,
    }


def _module_dst_resets(timestamps: list[float], tz) -> int:
    """Count replay splits at offset changes between consecutive real UTC hours."""
    resets = 0
    for previous, current in zip(timestamps, timestamps[1:]):
        if current - previous != 3600:
            continue
        earlier = datetime.datetime.fromtimestamp(previous, tz)
        later = datetime.datetime.fromtimestamp(current, tz)
        if tz is None:
            earlier, later = earlier.astimezone(), later.astimezone()
        if (
            earlier.utcoffset() != later.utcoffset()
            and later.replace(tzinfo=None) - earlier.replace(tzinfo=None) != datetime.timedelta(hours=1)
        ):
            resets += 1
    return resets


def _annualized_module_gain(incremental_gain: float, matched_hours: int, available: bool) -> float | None:
    """Scale a historical module increment only when annual history coverage is adequate."""
    if not available or matched_hours <= 0:
        return None
    return round(incremental_gain * ANNUAL_HOURS / matched_hours, 2)


def _module_payback(module_price: float, annualized_gain: float | None) -> float | None:
    """Return simple payback only for a positive annualized historical increment."""
    if annualized_gain is None or annualized_gain <= 0:
        return None
    return round(module_price / annualized_gain, 2)


def _current_payback(
    requested_period: dict | None, tz, timestamps: list[float], current: dict, size: float, cost: float,
    missing_sell_price: bool, missing_sell_cost: bool,
) -> dict:
    """The payback of the current battery at the price the user entered: its yearly saving before wear against no
    battery, with the same eligibility and estimate of missing hours as the module comparison."""
    annualization = _module_annualization(
        timestamps, requested_period, tz, missing_sell_price=missing_sell_price, missing_sell_cost=missing_sell_cost,
    )
    annual = _module_annual_estimate(
        requested_period, tz, timestamps, [(0, size, current["months"], current["profit"])], annualization, 0.0,
        missing_sell_price=missing_sell_price, missing_sell_cost=missing_sell_cost,
    )
    row = annual["rows"][0]
    bill, wear = row["annual_bill"], row["annual_wear"]
    gain = None if bill["with"] is None or bill["without"] is None else round(bill["without"] - bill["with"], 2)
    saving = _saving_before_wear(gain, wear, 0.0)
    return {
        "battery_size": size,
        "cost": cost,
        "annual_gain": gain,
        "annual_wear": wear,
        "annual_saving_before_wear": saving,
        "payback_before_wear_years": _module_payback(cost, saving),
        "method": annual["method"],
        "status_reason": annual["status_reason"],
        "estimated_hours": annual["provenance"]["estimated_hours"],
    }


def _matched_and_estimated(
    months: dict[str, dict], key: str, requested: dict[str, int], monthly_hours: dict[str, int],
    references: dict[str, list[int]],
) -> tuple[float, float]:
    """A monthly value of the replayed months, and its estimate for the missing hours from the reference months."""
    by_month: dict[int, list[float]] = {}
    for name, month in months.items():
        entry = by_month.setdefault(int(name[5:]), [0.0, 0])
        entry[0] += float(month[key])
        entry[1] += int(month["hours"])
    matched = sum(float(month[key]) for month in months.values())
    estimated = 0.0
    for name, reference in references.items():
        missing = requested[name] - monthly_hours.get(name, 0)
        if missing > 0:
            estimated += missing * sum(by_month[number][0] / by_month[number][1] for number in reference) / len(reference)
    return matched, estimated


def _saving_before_wear(gain: float | None, wear: float | None, reference_wear: float | None) -> float | None:
    """The gain of a setup over another one with the difference in their wear added back: the purchase price already is
    what the wear stands for, so a payback does not deduct it too. None when a wear is unknown."""
    if gain is None or wear is None or reference_wear is None:
        return None
    return round(gain + wear - reference_wear, 2)


def _module_annual_estimate(
    requested_period: dict | None,
    tz,
    timestamps: list[float],
    cases: list[tuple[int, float, dict, dict]],
    annualization: dict,
    module_price: float,
    missing_sell_price: bool,
    missing_sell_cost: bool,
) -> dict:
    """Provide strict or reference-month-estimated annual module results.

    Each case is (module_count, capacity, replay_months, strict_profit). The replay's
    monthly profit is used only for the incomplete-history estimate; strict annual
    gains continue to use the same scaling helper as the existing annualization.
    """
    start = end = None
    expected: set[float] = set()
    if requested_period:
        start, end = float(requested_period["start"]), float(requested_period["end"])
    if start is not None and end is not None and end - start == ANNUAL_HOURS * 3600:
        expected = {start + hour * 3600 for hour in range(ANNUAL_HOURS)}

    matched_timestamps = set(timestamps) & expected
    matched_hours = len(matched_timestamps)
    missing_hours = ANNUAL_HOURS - matched_hours if expected else 0
    monthly_hours: dict[str, int] = {}
    for timestamp in matched_timestamps:
        month = datetime.datetime.fromtimestamp(timestamp, tz).strftime("%Y-%m")
        monthly_hours[month] = monthly_hours.get(month, 0) + 1
    requested = _requested_hours_per_month(start, end, tz) if expected else {}

    reason = None
    if not requested_period:
        reason = "missing_requested_period"
    elif not expected:
        reason = "partial_year"
    elif len(timestamps) != matched_hours:
        reason = "unexpected_timestamps"
    elif missing_sell_price:
        reason = "missing_sell_price"
    elif missing_sell_cost:
        reason = "missing_sell_cost"

    references: dict[str, list[int]] = {}
    from_other_months: list[str] = []
    estimated_hours = 0
    method = "unavailable"
    if reason is None and matched_hours == ANNUAL_HOURS and annualization["available"]:
        method = "strict"
    elif reason is None:
        if matched_hours * 2 < ANNUAL_HOURS:
            reason = "insufficient_coverage"
        else:
            minimum_reference_hours = min(MIN_REFERENCE_HOURS, sum(requested.values()) / 4)
            selected = _reference_months(requested, monthly_hours, minimum_reference_hours)
            if selected is None:
                reason = "insufficient_reference"
            else:
                references, from_other_months = selected
                method = "estimated"
                estimated_hours = missing_hours

    annual_profits: list[dict[str, float | None]] = []
    annual_totals: list[float | None] = []
    annual_wears: list[float | None] = []
    for _, _, months, strict_profit in cases:
        if method == "strict":
            matched_profit, estimated_profit = float(strict_profit), 0.0
        elif method == "estimated":
            matched_profit, estimated_profit = _matched_and_estimated(months, "profit", requested, monthly_hours, references)
        else:
            annual_profits.append({"matched": None, "estimated": None, "total": None})
            annual_totals.append(None)
            annual_wears.append(None)
            continue
        total_profit = matched_profit + estimated_profit
        annual_totals.append(total_profit)
        annual_profits.append({
            "matched": round(matched_profit, 2),
            "estimated": round(estimated_profit, 2),
            "total": round(total_profit, 2),
        })
        # a missing wear is not 0: the payback then keeps the saving after wear
        annual_wears.append(
            sum(_matched_and_estimated(months, "wear", requested, monthly_hours, references))
            if all("wear" in month for month in months.values()) else None
        )

    annual_without: float | None = None
    if method in ("strict", "estimated") and cases:
        without_months = {
            key: (float(month["bill"] + month["profit"]), int(month["hours"]))
            for key, month in cases[0][2].items()
        }
        annual_without = sum(value for value, _ in without_months.values())
        if method == "estimated":
            by_month: dict[int, list[float]] = {}
            for key, (value, hours_in_month) in without_months.items():
                entry = by_month.setdefault(int(key[5:]), [0.0, 0])
                entry[0] += value
                entry[1] += hours_in_month
            for key, reference in references.items():
                missing = requested[key] - monthly_hours.get(key, 0)
                if missing > 0:
                    annual_without += missing * sum(
                        by_month[month][0] / by_month[month][1] for month in reference
                    ) / len(reference)

    rows = []
    for index, (module_count, _, _, _) in enumerate(cases):
        profit = annual_totals[index]
        baseline_profit = annual_totals[0]
        previous_profit = annual_totals[index - 1] if index else None
        if method == "strict" and profit is not None and baseline_profit is not None:
            cumulative_gain = _annualized_module_gain(
                profit - baseline_profit, matched_hours, annualization["available"]
            )
            marginal_gain = (
                _annualized_module_gain(
                    profit - previous_profit, matched_hours, annualization["available"]
                )
                if previous_profit is not None else None
            )
        elif method == "estimated" and profit is not None and baseline_profit is not None:
            cumulative_gain = round(profit - baseline_profit, 2)
            marginal_gain = round(profit - previous_profit, 2) if previous_profit is not None else None
        else:
            cumulative_gain = marginal_gain = None
        cumulative_cost = round(module_price * module_count, 2)
        wear = annual_wears[index]
        cumulative_saving = _saving_before_wear(cumulative_gain, wear, annual_wears[0])
        marginal_saving = _saving_before_wear(marginal_gain, wear, annual_wears[index - 1]) if index else None
        rows.append({
            "module_count": module_count,
            "annual_profit": annual_profits[index],
            "annual_bill": {
                "without": None if annual_without is None else round(annual_without, 2),
                "with": None if annual_without is None or profit is None else round(annual_without - profit, 2),
            },
            "annual_wear": None if wear is None else round(wear, 2),
            "cumulative_cost": cumulative_cost,
            "cumulative_vs_baseline": {
                "annual_gain": cumulative_gain,
                "payback_years": _module_payback(cumulative_cost, cumulative_gain),
                "annual_saving_before_wear": cumulative_saving,
                "payback_before_wear_years": _module_payback(cumulative_cost, cumulative_saving),
            },
            "marginal_vs_previous": {
                "annual_gain": marginal_gain,
                "payback_years": _module_payback(module_price, marginal_gain),
                "annual_saving_before_wear": marginal_saving,
                "payback_before_wear_years": _module_payback(module_price, marginal_saving),
            },
        })

    return {
        "method": method,
        "status_reason": reason,
        "window": {
            "start": datetime.datetime.fromtimestamp(start, tz).isoformat() if start is not None else None,
            "end": datetime.datetime.fromtimestamp(end, tz).isoformat() if end is not None else None,
            "expected_hours": ANNUAL_HOURS if expected else 0,
        },
        "coverage": {
            "matched_hours": matched_hours,
            "missing_hours": missing_hours,
            "ratio": round(matched_hours / ANNUAL_HOURS, 4) if expected else 0.0,
        },
        "provenance": {
            "reference_months": references,
            "estimated_from_other_months": from_other_months,
            "estimated_hours": estimated_hours,
        },
        "uncertainty": {
            "estimated_share": round(estimated_hours / ANNUAL_HOURS, 4),
        },
        "rows": rows,
    }


class WhatIf:
    """The what-if calculation of the planner."""

    def what_if_live_inputs(self) -> dict:
        """What the what-if needs from the live engine's own databases: the round trip loss and the measured curves.

        Runs as a short job on the live engine's worker. The simulation itself runs on an engine of its own, in a thread
        of its own (see what_if(live=...)), so it never holds up the live worker and never reads the live state.
        """
        return {
            "charging_loss": self.get_charging_loss(),
            "learned_efficiency": {
                direction: self.learned_efficiency_curve(direction) for direction in ("charging", "discharging")
            },
        }

    def what_if(
        self, data: dict, overrides: dict, progress=None, capacity_range: list[float] | None = None,
        cancel_check=None, module_comparison: dict | None = None, live: dict | None = None, standby_power: float = 0.0,
        current_battery_cost: float = 0.0, without_solar: bool = False, solar_comparison: dict | None = None,
    ) -> dict:
        """Compare battery assumptions against historical hourly statistics.

        progress (optional) is called from the thread the simulation runs on after the first plan and then at most
        every PROGRESS_INTERVAL seconds with {"percent", "step", "steps", "hours", "total_hours"}.
        overrides may have solar_production: the scenario's production in % of the measured one (100 = as measured).
        without_solar: also replay every battery size of the range and the modules without solar panels.
        solar_comparison: {"step", "price", "count"}: also replay the scenario with 1 to count steps of step % more solar
        production than measured, each step at this price (0 = not entered).
        live: what_if_live_inputs() of the live engine. Without it the values come from this engine's own databases,
        which is only right on the live engine; an engine that runs the what-if on its own thread must be given it.
        """
        stats = data.get("stats") or {}
        units = self._snap.units if self._snap else {}
        home = self.config["home"]
        ids = home["entity_ids"]

        def series(entity_id: str, power: bool = True) -> dict[float, float]:
            factor = unit_factor_to_w(units.get(entity_id)) if power else 1.0
            return {
                float(ts): float(value) * factor
                for ts, value in stats.get(entity_id) or []
                if isinstance(value, (int, float)) and math.isfinite(value)
            }

        consumption_id = ids["power_consumption_entity_id"]
        flow_id = ids["powerwall_watt_flow_entity_id"]
        solar_id = self.config["solar"]["entity_ids"]["production_entity_id"]
        # a charger BattMind added itself (Cable Juice Planner) with no statistics at all is left out, so the simulation
        # does not fail or shrink to its history; a sensor the user listed is still required
        auto_ids = self.config["home"].get("auto_ignored_entity_ids") or []
        ignored_ids = [entity_id for entity_id in unique_entity_ids(ids["ignore_consumption_from_entity_ids"]) if entity_id not in auto_ids or series(entity_id)]
        consumption = series(consumption_id)
        flow = series(flow_id)
        solar = series(solar_id)
        ignored = [series(entity_id) for entity_id in ignored_ids]
        required_ids = list(dict.fromkeys(
            entity_id
            for entity_id in (
                consumption_id,
                flow_id,
                solar_id,
                *ignored_ids,
            )
            if entity_id
        ))
        required = {entity_id: series(entity_id) for entity_id in required_ids}
        missing_series = [entity_id for entity_id, values in required.items() if not values]
        if missing_series:
            raise ValueError("No hourly long-term statistics for required entities: " + ", ".join(missing_series))

        providers = data.get("price_providers") or [
            {
                "name": "",
                "buy_entity_id": data["buy_entity_id"],
                "sell_entity_id": (
                    data["sell_entity_id"]
                    if data.get("sell_price_history_available", True)
                    else None
                ),
                "sell_fee": 0.0,
            }
        ]
        # Providers are in priority order: each hour uses the first provider with price
        # history for that hour. Buy and sell prices of an hour come from the same provider.
        price_sources = []
        for provider in providers:
            buy_id = provider["buy_entity_id"]
            sell_id = provider.get("sell_entity_id")
            buy_values = series(buy_id, power=False)
            sell_values = series(sell_id, power=False) if sell_id else {}
            price_sources.append({
                "provider": provider,
                "entity_ids": [buy_id, sell_id] if sell_id else [buy_id],
                "timestamps": buy_values.keys() & sell_values.keys() if sell_id else buy_values.keys(),
                "buy": buy_values,
                "sell": sell_values,
                "sell_price_history_available": bool(sell_id),
                "tariff_series": {
                    tariff: series(entity_id, power=False)
                    for tariff, entity_id in provider.get("sell_tariff_entity_ids", {}).items()
                },
                "eds_sell_tariff_history": sorted(
                    provider.get("sell_tariff_history") or [],
                    key=lambda row: row[0],
                ),
                "hours": 0,
            })
        tz = self._snap.tz if self._snap else None

        def hour_tariffs(source: dict, ts: float) -> tuple[dict[str, float], bool] | None:
            """Return the sell tariffs of an hour and whether they are exact, or None if unknown."""
            if source["tariff_series"]:
                tariffs = {}
                exact = True
                for key, tariff_values in source["tariff_series"].items():
                    nearest = _same_hour_value(tariff_values, ts, tz)
                    if nearest is None:
                        return None
                    tariffs[key], key_exact = nearest
                    exact = exact and key_exact
                return tariffs, exact
            provider = source["provider"]
            # A raw Energi Data Service price (tariffs disabled) has no tariff schedule.
            if provider.get("name") == "Energi Data Service" and provider.get("sell_includes_tariffs", True):
                local_hour = datetime.datetime.fromtimestamp(ts, tz).hour
                return _nearest_eds_tariffs(source["eds_sell_tariff_history"], ts, local_hour)
            return {}, True

        tariff_estimated_hours = 0
        tariff_unavailable_hours = 0
        hour_sources = {}
        hour_tariff_values = {}
        for ts in sorted(set.intersection(*(set(values) for values in required.values()))):
            priced = False
            for source in price_sources:
                if ts not in source["timestamps"]:
                    continue
                priced = True
                if source["sell_price_history_available"]:
                    tariffs = hour_tariffs(source, ts)
                    if tariffs is None:
                        continue
                    hour_tariff_values[ts] = tariffs
                hour_sources[ts] = source
                source["hours"] += 1
                break
            else:
                # Without tariffs the sell value is unknown: skip the hour like missing data
                # instead of simulating purchases without the matching sales.
                if priced:
                    tariff_unavailable_hours += 1
        timestamps = list(hour_sources)
        if not timestamps:
            raise ValueError(
                "No complete hourly data is available for the required entities and any configured price provider"
            )
        used_sources = [source for source in price_sources if source["hours"]]
        sell_price_history_available = all(
            source["sell_price_history_available"] for source in used_sources
        )
        # an Energy Price Forecast entry without a sell sensor sells at its retail (buy) price less the fee, like the live
        # prices: higher than a sale pays, so the module payback and the year estimate are not given (missing_sell_price)
        sell_from_buy_sensor = any(
            source["provider"].get("name") == "Energy Price Forecast"
            and source["provider"].get("sell_entity_id") == source["provider"].get("buy_entity_id")
            for source in used_sources
        )
        sample_count = sum(len(required) + len(hour_sources[ts]["entity_ids"]) for ts in timestamps)
        if "long_term_statistics_timestamps" not in data:
            statistical_sample_count = sample_count
        else:
            statistical_timestamps = {
                entity_id: set(entity_timestamps)
                for entity_id, entity_timestamps in data["long_term_statistics_timestamps"].items()
            }
            statistical_sample_count = sum(
                sum(
                    timestamp in statistical_timestamps.get(entity_id, set())
                    for entity_id in (*required, *hour_sources[timestamp]["entity_ids"])
                )
                for timestamp in timestamps
            )
        data_sources = {
            "long_term_statistics_samples": statistical_sample_count,
            "recorder_history_fallback_samples": sample_count - statistical_sample_count,
        }
        positive_is_charging = home["invert_powerwall_watt_flow_entity_id"]
        measured = []  # the hours before the solar production of a case is taken off
        planner_sell = {}  # the sell price per hour the planner sees
        # hours from a price source without sell history: a sale there is valued at the fixed price, but the spot price is unknown
        sell_history_missing_hours = 0
        for ts in timestamps:
            battery = flow.get(ts, 0.0)
            charging = max(battery if positive_is_charging else -battery, 0.0)
            discharging = max(-battery if positive_is_charging else battery, 0.0)
            values = derive_power_values(
                home,
                abs(consumption[ts]),
                sum(abs(item.get(ts, 0.0)) for item in ignored),
                charging,
                discharging,
                abs(solar.get(ts, 0.0)),
            )
            row = self._analysis_row(values)
            net_use = row["use"]
            produced = row["solar"]
            source = hour_sources[ts]
            hour_provider = source["provider"]
            buy_price = source["buy"][ts]
            sell_price = source["sell"].get(ts, buy_price)
            buy_price = self.buy_value(buy_price)  # after the sell price: a sale never gets the refund
            hour_sell_history = source["sell_price_history_available"]
            if hour_sell_history:
                tariffs, tariff_exact = hour_tariff_values[ts]
                if not tariff_exact:
                    tariff_estimated_hours += 1
                sell_price = calculate_sell_price(
                    sell_price,
                    {
                        "transmissions_nettarif": tariffs.get("transmissions_nettarif", 0.0),
                        "systemtarif": tariffs.get("systemtarif", 0.0),
                        "elafgift": tariffs.get("elafgift", 0.0),
                        "tariffs": tariffs.get("tariffs", 0.0),
                        "surcharge": tariffs.get("surcharge", 0.0),
                    },
                    float(hour_provider.get("sell_fee", 0.0)),
                    # a raw sell price has no tariffs: the selling costs come from the buy sensor
                    None if tariffs else hour_provider.get("sell_costs"),
                    price_decimals(self.config),
                )
                sell_value = self.sell_value(sell_price)
            else:
                sell_history_missing_hours += 1
                sell_value = self.sell_value(0.0)
            can_sell = hour_sell_history or self.config["solar"]["production_price"] != -1.0
            timestamp = datetime.datetime.fromtimestamp(ts, tz).replace(tzinfo=None)
            if can_sell:
                planner_sell[timestamp] = sell_price if hour_sell_history else 0.0
            measured.append((timestamp, buy_price, sell_value, net_use, produced, row["ignored"], can_sell))
        if not measured:
            raise ValueError("No matching hourly consumption and price statistics were found")

        def solar_hours(share: float) -> list[OptimizerHour]:
            """The hours with this share of the measured solar production (1 = as measured, 0 = no solar panels)."""
            return [
                OptimizerHour(
                    timestamp,
                    buy_price,
                    sell_value,
                    max(net_use - produced * share, 0.0),
                    max(produced * share - net_use - ignored_use, 0.0),  # the house always takes first, also what the forecast ignores
                    can_sell=can_sell,
                )
                for timestamp, buy_price, sell_value, net_use, produced, ignored_use, can_sell in measured
            ]

        scenario_solar = float(overrides.get("solar_production", 100.0)) / 100.0
        if not math.isfinite(scenario_solar) or scenario_solar < 0:
            raise ValueError("Invalid solar production")
        if scenario_solar != 1.0 and not solar_id:
            raise ValueError("The solar production can only be changed with a solar production sensor")
        solar_steps: list[float] = []  # the production of each row of the solar comparison in %, the first is as measured
        if solar_comparison is not None:
            solar_step, solar_price = float(solar_comparison["step"]), float(solar_comparison["price"])
            solar_count = int(solar_comparison["count"])
            if (
                not math.isfinite(solar_step) or solar_step <= 0 or not math.isfinite(solar_price) or solar_price < 0
                or not 1 <= solar_count <= 12 or 100.0 + solar_count * solar_step > 1000
            ):
                raise ValueError("Invalid solar production comparison")
            if not solar_id:
                raise ValueError("The solar production can only be compared with a solar production sensor")
            solar_steps = [100.0 + index * solar_step for index in range(solar_count + 1)]
        hours = solar_hours(1.0)
        hours_by_solar = {1.0: hours}
        for share in (scenario_solar, *((0.0,) if solar_id else ()), *(production / 100.0 for production in solar_steps)):
            if share not in hours_by_solar:
                hours_by_solar[share] = solar_hours(share)

        standby_power = float(standby_power or 0.0)
        if not math.isfinite(standby_power) or standby_power < 0:
            raise ValueError("Invalid standby power")
        current_battery_cost = float(current_battery_cost or 0.0)
        if not math.isfinite(current_battery_cost) or current_battery_cost < 0:
            raise ValueError("Invalid current battery cost")
        # the part the solar surplus covers depends on the solar production of the case
        standby_by_solar = {share: _standby_use(case_hours, standby_power) for share, case_hours in hours_by_solar.items()}
        standby_kwh, standby_cost, _ = standby_by_solar[1.0]

        current_config, current_settings = self._what_if_setup({}, live)
        scenario_config, scenario_settings = self._what_if_setup(overrides, live)
        requested_start = overrides.get("starting_level")

        def initial_level(config: dict) -> float:
            level_min = config["solar"]["powerwall_battery_level_min"]
            level_max = config["solar"]["powerwall_battery_level_max"]
            if level_min >= level_max:
                raise ValueError("Minimum level must be lower than maximum level")
            start = float(requested_start if requested_start is not None else level_min)
            if not level_min <= start <= level_max:
                raise ValueError("Starting level must be between minimum and maximum level")
            return start

        current_start_level = initial_level(current_config)
        start_level = initial_level(scenario_config)
        if scenario_config["solar"]["powerwall_battery_size"] == 0:
            start_level = 0.0

        cases: list[tuple[dict, dict, float, float]] = []

        def add_case(config: dict, settings: dict, initial: float, solar_share: float) -> int:
            case = (config, settings, initial, solar_share)
            if case in cases:
                return cases.index(case)
            cases.append((deepcopy(config), settings, initial, solar_share))  # (a replay changes its configuration)
            return len(cases) - 1

        current_case = add_case(current_config, current_settings, current_start_level, 1.0)
        scenario_case = add_case(scenario_config, scenario_settings, start_level, scenario_solar)
        # the same battery and settings without solar panels: with and without the battery they give the other two of the
        # four cases (neither, solar only, battery only, both)
        current_alone = add_case(current_config, current_settings, current_start_level, 0.0) if solar_id else None
        scenario_alone = add_case(scenario_config, scenario_settings, start_level, 0.0) if solar_id else None
        sizes_alone = bool(without_solar and solar_id)
        range_cases = []
        for capacity in capacity_range or []:
            range_config, range_settings = self._what_if_setup({**overrides, "battery_size": capacity}, live)
            range_start_level = initial_level(range_config)
            if range_config["solar"]["powerwall_battery_size"] == 0:
                range_start_level = 0.0
            range_cases.append((
                capacity,
                add_case(range_config, range_settings, range_start_level, scenario_solar),
                add_case(range_config, range_settings, range_start_level, 0.0) if sizes_alone else None,
            ))
        module_cases = []
        if module_comparison is not None:
            module_capacity = float(module_comparison["module_capacity"])
            module_price = float(module_comparison["module_price"])
            module_count = int(module_comparison["module_count"])
            if (
                not math.isfinite(module_capacity)
                or module_capacity <= 0
                or not math.isfinite(module_price)
                or module_price < 0
                or not 1 <= module_count <= 12
            ):
                raise ValueError("Invalid battery module comparison")
            base_capacity = float(current_config["solar"]["powerwall_battery_size"])
            for added_modules in range(module_count + 1):
                capacity = base_capacity + added_modules * module_capacity
                if not math.isfinite(capacity) or capacity > 1000:
                    raise ValueError("Battery module comparison exceeds 1000 kWh")
                module_config, module_settings = self._what_if_setup(
                    {**overrides, "battery_size": capacity}, live
                )
                module_start_level = initial_level(module_config)
                if module_config["solar"]["powerwall_battery_size"] == 0:
                    module_start_level = 0.0
                module_cases.append((
                    added_modules,
                    capacity,
                    add_case(module_config, module_settings, module_start_level, scenario_solar),
                    add_case(module_config, module_settings, module_start_level, 0.0) if sizes_alone else None,
                ))
        # the scenario's battery and settings with more solar panels
        solar_cases = [
            (production, add_case(scenario_config, scenario_settings, start_level, production / 100.0))
            for production in solar_steps
        ]
        steps = len(cases)
        # the first plan is reported at once: the history is loaded and the simulation runs
        last_report = [-PROGRESS_INTERVAL]

        def reporter(step: int):
            def report(done: int) -> None:
                now = time.monotonic()
                if progress is None or now - last_report[0] < PROGRESS_INTERVAL:
                    return
                last_report[0] = now
                progress({
                    "percent": int(((step - 1) * len(hours) + done) * 100 / (steps * len(hours))),
                    "step": step,
                    "steps": steps,
                    "hours": done,
                    "total_hours": len(hours),
                })
            return report

        def calculate(config: dict, settings: dict, initial_level: float, solar_share: float, step: int) -> dict:
            if cancel_check is not None:
                cancel_check()
            standby_kwh, standby_cost, standby_months = standby_by_solar[solar_share]
            replay = replay_history(
                type(self), config, f"{self.name}_what_if", self.texts, settings, tz, hours_by_solar[solar_share], planner_sell, initial_level,
                reporter(step), cancel_check,
            )
            summaries = replay["summaries"]

            def total(column: str, key: str) -> float:
                return round(sum(summary[column][key] for summary in summaries), 2)

            without = {key: total("without", key) for key in summaries[0]["without"]}
            with_battery = {key: total("with", key) for key in summaries[0]["with"]}
            # the standby draw of the battery system: only a cost of a setup with a battery, outside the plan
            battery = replay["config"].battery_size > 0
            without.update(standby_kwh=0.0, standby_cost=0.0)
            with_battery["standby_kwh"] = round(standby_kwh, 2) if battery else 0.0
            with_battery["standby_cost"] = round(standby_cost, 2) if battery else 0.0
            with_battery["bill"] = round(with_battery["bill"] + with_battery["standby_cost"], 2)
            if battery:
                for key, month in replay["months"].items():
                    month["profit"] -= standby_months.get(key, 0.0)
                    month["bill"] += standby_months.get(key, 0.0)
            cycled = sum(summary["delivered_house_kwh"] + summary["with"]["sold_kwh"] for summary in summaries)
            profit = round(without["bill"] - with_battery["bill"], 2)
            return {
                "config": replay["config"],
                "without": without,
                "with": with_battery,
                "profit": profit,
                "profit_per_kwh": round(profit / cycled, 2) if cycled > 0 else 0.0,
                "delivered_house_kwh": round(sum(item["delivered_house_kwh"] for item in summaries), 2),
                "charged_grid_kwh": round(sum(item["charged_grid_kwh"] for item in summaries), 2),
                "charged_solar_kwh": round(sum(item["charged_solar_kwh"] for item in summaries), 2),
                "end_level": summaries[-1]["end_level"],
                "start": summaries[0]["start"].isoformat(),
                "end": summaries[-1]["end"].isoformat(),
                "months": {
                    key: {
                        "hours": month["hours"], "profit": round(month["profit"], 2), "bill": round(month["bill"], 2),
                        "wear": round(month["wear"], 2),
                    }
                    for key, month in sorted(replay["months"].items())
                },
            }

        calculated = [
            calculate(config, settings, initial, solar_share, index + 1)
            for index, (config, settings, initial, solar_share) in enumerate(cases)
        ]

        def four_cases(case: int, alone: int) -> dict[str, float]:
            """The net bill of the period without solar panels and battery, with one of them and with both."""
            return {
                "neither": calculated[alone]["without"]["bill"],
                "solar_only": calculated[case]["without"]["bill"],
                "battery_only": calculated[alone]["with"]["bill"],
                "both": calculated[case]["with"]["bill"],
            }

        def saved_against_neither(case: int, alone: int | None) -> dict[str, float]:
            """What a battery size saves against no solar panels and no battery: with the sun, and (when replayed) without it."""
            if scenario_alone is None:
                return {}
            neither = calculated[scenario_alone]["without"]["bill"]
            result = {"saved_total": round(neither - calculated[case]["with"]["bill"], 2)}
            if alone is not None:
                bill = calculated[alone]["with"]["bill"]
                result.update(battery_only_bill=bill, battery_only_saved=round(neither - bill, 2))
            return result

        current = deepcopy(calculated[current_case])
        summary = deepcopy(calculated[scenario_case])
        range_results = [
            {
                "battery_size": capacity,
                "profit": calculated[index]["profit"],
                "bill": calculated[index]["with"]["bill"],
                "difference_profit": round(calculated[index]["profit"] - current["profit"], 2),
                "difference_bill": round(
                    calculated[index]["with"]["bill"] - current["with"]["bill"], 2
                ),
                "months": {key: month["profit"] for key, month in calculated[index]["months"].items()},
                **saved_against_neither(index, alone),
            }
            for capacity, index, alone in range_cases
        ]
        # A raw Energi Data Service sell price has no tariffs: selling costs the net and system tariff of the buy
        # sensor (provider "sell_costs", today's values). Unknown costs leave the sell value too high in every one of
        # these hours, in every result, so they are always counted and reported (not only for the modules).
        raw_current_cost_hours = 0
        raw_unknown_cost_hours = 0
        for ts in timestamps:
            source = hour_sources[ts]
            provider = source["provider"]
            if (
                source["sell_price_history_available"]
                and provider.get("name") == "Energi Data Service"
                and not provider.get("sell_includes_tariffs", True)
                and not hour_tariff_values[ts][0]
            ):
                costs = provider.get("sell_costs")
                if isinstance(costs, dict) and all(
                    is_number(costs.get(key)) for key in ("transmissions_nettarif", "systemtarif")
                ):
                    raw_current_cost_hours += 1
                else:
                    raw_unknown_cost_hours += 1
        module_result = None
        if module_cases:
            annualization = _module_annualization(
                timestamps, data.get("requested_period"), tz,
                missing_sell_price=not sell_price_history_available or sell_from_buy_sensor,
                missing_sell_cost=raw_unknown_cost_hours > 0,
            )
            annual_cases = [
                (
                    added_modules,
                    capacity,
                    calculated[index]["months"],
                    calculated[index]["profit"],
                )
                for added_modules, capacity, index, _ in module_cases
            ]
            annual_estimate = _module_annual_estimate(
                data.get("requested_period"),
                tz,
                timestamps,
                annual_cases,
                annualization,
                module_price,
                missing_sell_price=not sell_price_history_available or sell_from_buy_sensor,
                missing_sell_cost=raw_unknown_cost_hours > 0,
            )
            baseline_profit = calculated[module_cases[0][2]]["profit"]
            rows = []
            previous_profit = None
            for added_modules, capacity, index, alone in module_cases:
                profit = calculated[index]["profit"]
                incremental_gain = (
                    None if previous_profit is None else round(profit - previous_profit, 2)
                )
                annualized_gain = (
                    _annualized_module_gain(
                        incremental_gain, annualization["matched_hours"], annualization["available"]
                    )
                    if incremental_gain is not None
                    else None
                )
                payback_years = _module_payback(module_price, annualized_gain)
                rows.append({
                    "added_modules": added_modules,
                    "battery_size": capacity,
                    "profit": profit,
                    "gain_vs_current_capacity": round(profit - baseline_profit, 2),
                    "incremental_gain": incremental_gain,
                    "annualized_incremental_gain": annualized_gain,
                    "module_price": round(module_price if added_modules else 0.0, 2),
                    "cumulative_module_cost": round(module_price * added_modules, 2),
                    "payback_years": payback_years,
                    "months": {key: month["profit"] for key, month in calculated[index]["months"].items()},
                    **saved_against_neither(index, alone),
                })
                previous_profit = profit
            module_result = {
                "base_capacity": base_capacity,
                "module_capacity": module_capacity,
                "module_price": module_price,
                "module_count": module_count,
                "annualization": annualization,
                "annual": annual_estimate,
                "warnings": {
                    "dst_replay_resets": _module_dst_resets(timestamps, tz),
                    "tariff_estimated_hours": tariff_estimated_hours,
                    "raw_current_sell_cost_hours": raw_current_cost_hours,
                    "raw_unknown_sell_cost_hours": raw_unknown_cost_hours,
                },
                "rows": rows,
            }
            # what the user paid for the current battery: only used by the payback of the view
            if module_comparison.get("current_battery_cost") is not None:
                module_result["current_battery_cost"] = float(module_comparison["current_battery_cost"])
        solar_result = None
        if solar_cases:
            measured_case = calculated[solar_cases[0][1]]
            missing_price = not sell_price_history_available or sell_from_buy_sensor
            solar_rows, annual_cases = [], []
            for index, (production, case) in enumerate(solar_cases):
                bill = calculated[case]["with"]["bill"]
                saved = round(measured_case["with"]["bill"] - bill, 2)
                # The "profit" of a step is what its net bill is lower than with the measured production, in total and per
                # month. No wear here: it is a real cost of the battery that the price of solar panels does not cover, so
                # it stays in the bill (unlike the payback of a battery).
                months = {
                    key: {
                        "hours": month["hours"],
                        "profit": round(measured_case["months"][key]["bill"] - month["bill"], 2),
                        "bill": month["bill"],
                    }
                    for key, month in calculated[case]["months"].items()
                }
                annual_cases.append((index, production, months, saved))
                solar_rows.append({
                    "steps": index,
                    "solar_production": round(production, 2),
                    "bill": bill,
                    "saved": saved,
                    "months": {key: month["profit"] for key, month in months.items()},
                })
            solar_annualization = _module_annualization(
                timestamps, data.get("requested_period"), tz, missing_sell_price=missing_price,
                missing_sell_cost=raw_unknown_cost_hours > 0,
            )
            solar_annual = _module_annual_estimate(
                data.get("requested_period"), tz, timestamps, annual_cases, solar_annualization, solar_price,
                missing_sell_price=missing_price, missing_sell_cost=raw_unknown_cost_hours > 0,
            )
            if solar_price == 0:  # not entered (unlike a module price of 0): no cost and never a payback of 0 years
                for row in solar_annual["rows"]:
                    row["cumulative_cost"] = None
                    for key in ("cumulative_vs_baseline", "marginal_vs_previous"):
                        row[key].update(payback_years=None, payback_before_wear_years=None)
            solar_result = {
                "battery_size": calculated[solar_cases[0][1]]["config"].battery_size,
                "step": solar_step,
                "price": solar_price,
                "count": solar_count,
                "annual": solar_annual,
                "warnings": {
                    "dst_replay_resets": _module_dst_resets(timestamps, tz),
                    "tariff_estimated_hours": tariff_estimated_hours,
                    "raw_current_sell_cost_hours": raw_current_cost_hours,
                    "raw_unknown_sell_cost_hours": raw_unknown_cost_hours,
                },
                "rows": solar_rows,
            }
        # the payback of the current battery on its own: with the module comparison its table has it
        payback_result = None
        current_size = calculated[current_case]["config"].battery_size
        if module_comparison is None and current_battery_cost > 0 and current_size > 0:
            payback_result = _current_payback(
                data.get("requested_period"), tz, timestamps, calculated[current_case], current_size, current_battery_cost,
                missing_sell_price=not sell_price_history_available or sell_from_buy_sensor,
                missing_sell_cost=raw_unknown_cost_hours > 0,
            )
            payback_result["warnings"] = {
                "dst_replay_resets": _module_dst_resets(timestamps, tz),
                "tariff_estimated_hours": tariff_estimated_hours,
                "raw_current_sell_cost_hours": raw_current_cost_hours,
                "raw_unknown_sell_cost_hours": raw_unknown_cost_hours,
            }
        current_cfg, cfg = current.pop("config"), summary.pop("config")
        coverage, estimate = self._what_if_coverage(
            data.get("requested_period"), tz, timestamps, hours, required, price_sources, current, summary
        )
        result = {
            "price_provider": ", ".join(
                source["provider"]["name"] for source in used_sources if source["provider"].get("name")
            ) or None,
            "price_provider_hours": {
                source["provider"]["name"]: source["hours"]
                for source in used_sources
                if source["provider"].get("name")
            },
            "tariff_estimated_hours": tariff_estimated_hours,
            "tariff_unavailable_hours": tariff_unavailable_hours,
            "sell_cost_unknown_hours": raw_unknown_cost_hours,
            "period": {
                "start": hours[0].timestamp.isoformat(),
                "end": hours[-1].timestamp.isoformat(),
                "hours": len(hours),
                "days": round(len(hours) / 24.0, 1),
            },
            "coverage": coverage,
            "estimate": estimate,
            "assumptions": {
                **self._what_if_assumptions(cfg, scenario_settings, start_level),
                "solar_production": round(scenario_solar * 100.0, 2),  # % of the measured production
                "sell_price_history_available": sell_price_history_available,
                "sell_price_from_buy_sensor": sell_from_buy_sensor,
                # the scenario cannot change the fixed solar sell price (_CONFIG_OVERRIDES), so it is the same on both sides
                "sell_history_missing_hours": sell_history_missing_hours,
                "fixed_sell_price": self.config["solar"]["production_price"] != -1.0,
            },
            "current_assumptions": {
                **self._what_if_assumptions(current_cfg, current_settings, current_start_level), "solar_production": 100.0,
            },
            "data_sources": data_sources,
            "current": current,
            "scenario": summary,
            "difference": {
                "profit": round(summary["profit"] - current["profit"], 2),
                "bill": round(summary["with"]["bill"] - current["with"]["bill"], 2),
            },
        }
        # None when it is not included, also in results saved before it existed
        result["standby"] = (
            {"power": standby_power, "kwh": round(standby_kwh, 2), "cost": round(standby_cost, 2)}
            if standby_power > 0 else None
        )
        if standby_power > 0 and scenario_solar != 1.0:
            result["standby"]["scenario_cost"] = round(standby_by_solar[scenario_solar][1], 2)
        # None without a solar production sensor: nothing of the sun is known
        result["solar_battery"] = (
            {"current": four_cases(current_case, current_alone), "scenario": four_cases(scenario_case, scenario_alone)}
            if current_alone is not None and scenario_alone is not None else None
        )
        if capacity_range is not None:
            result["range"] = range_results
        if module_result is not None:
            result["module_comparison"] = module_result
        if solar_result is not None:
            result["solar_comparison"] = solar_result
        if payback_result is not None:
            result["current_payback"] = payback_result
        return result

    @staticmethod
    def _what_if_coverage(
        requested_period: dict | None,
        tz,
        timestamps: list[float],
        hours: list[OptimizerHour],
        required: dict[str, dict[float, float]],
        price_sources: list[dict],
        current: dict,
        scenario: dict,
    ) -> tuple[dict | None, dict | None]:
        """The simulated part of the requested period and an estimate of the whole period.

        (None, None) without a requested period or when less than MIN_MISSING_HOURS are missing.
        The estimate is None with too little data (MIN_ESTIMATE_COVERAGE, MIN_REFERENCE_HOURS).
        """
        if not requested_period:
            return None, None
        start, end = float(requested_period["start"]), float(requested_period["end"])
        requested = _requested_hours_per_month(start, end, tz)
        requested_hours = sum(requested.values())
        missing_hours = max(requested_hours - len(timestamps), 0)
        if missing_hours < MIN_MISSING_HOURS:
            return None, None
        simulated: dict[str, int] = {}
        for hour in hours:
            key = hour.timestamp.strftime("%Y-%m")
            simulated[key] = simulated.get(key, 0) + 1

        # the data starts with the entity that starts last; the prices with the provider that starts first
        firsts = {entity_id: min(values) for entity_id, values in required.items()}
        price_first = None
        for source in price_sources:
            if not source["timestamps"]:
                continue
            series = dict(zip(source["entity_ids"], (source["buy"], source["sell"])))
            entity_id = max(series, key=lambda key: min(series[key]))
            first = min(source["timestamps"])
            if price_first is None or first < price_first[1]:
                price_first = (entity_id, first)
        if price_first is not None:
            firsts[price_first[0]] = price_first[1]
        limited_by = None
        entity_id, first = max(firsts.items(), key=lambda item: item[1])
        if first - start >= MIN_MISSING_HOURS * 3600:
            limited_by = {
                "entity_id": entity_id,
                "first": datetime.datetime.fromtimestamp(first, tz).replace(tzinfo=None).isoformat(),
            }
        before = min(max(int((timestamps[0] - start) // 3600), 0), missing_hours)
        days = requested_period.get("days", round(requested_hours / 24.0, 1))
        coverage = {
            "requested_days": days,
            "requested_hours": requested_hours,
            "missing_hours": missing_hours,
            "missing_before_hours": before,
            "gap_hours": missing_hours - before,
            "limited_by": limited_by,
            "months": {
                key: {"requested_hours": month_hours, "simulated_hours": simulated.get(key, 0)}
                for key, month_hours in requested.items()
            },
        }
        if len(timestamps) < MIN_ESTIMATE_COVERAGE * requested_hours:
            return coverage, None
        found = _reference_months(requested, simulated, min(MIN_REFERENCE_HOURS, requested_hours / 4.0))
        if found is None:
            return coverage, None
        references, from_other_months = found
        columns = {}
        for name, column in (("current", current), ("scenario", scenario)):
            estimated = round(_estimated_bill(requested, simulated, column["months"], references), 2)
            columns[name] = {
                "bill": column["with"]["bill"],
                "estimated": estimated,
                "total": round(column["with"]["bill"] + estimated, 2),
            }
        estimate = {
            "days": days,
            "estimated_hours": sum(max(requested[key] - simulated.get(key, 0), 0) for key in references),
            "reference_months": references,
            "estimated_from_other_months": from_other_months,
            **columns,
            "difference": round(columns["scenario"]["total"] - columns["current"]["total"], 2),
        }
        return coverage, estimate

    def _what_if_setup(self, overrides: dict, live: dict | None = None) -> tuple[dict, dict]:
        """Configuration and settings of a replay: the current ones with the what-if values.

        live: what_if_live_inputs() of the live engine, for an engine that has none of the live databases.
        """
        config = deepcopy(self.config)
        solar = config["solar"]
        # the replay has no charging history: the measured round trip loss is used as configured
        solar["powerwall_charge_discharge_loss"] = self.get_charging_loss() if live is None else live["charging_loss"]
        solar["use_charge_discharge_loss_from_history"] = False
        # nor the analysis: measured efficiency curves are used as configured
        for direction in ("charging", "discharging"):
            key = f"battery_{direction}_efficiency_curve"
            if not parse_efficiency_curve(solar.get(key)):
                curve = self.learned_efficiency_curve(direction) if live is None else live["learned_efficiency"][direction]
                solar[key] = efficiency_curve_mapping(curve)
        settings = {key: self.setting(key) for key in (*SWITCH_SETTINGS, *NUMBER_SETTINGS, *SELECT_SETTINGS, *TEXT_SETTINGS)}
        for input_key, config_key in _CONFIG_OVERRIDES.items():
            if input_key in overrides:
                solar[config_key] = float(overrides[input_key])
        if "round_trip_loss" in overrides:
            # a fixed loss instead of the configured efficiency curves
            solar["powerwall_charge_discharge_loss"] = float(overrides["round_trip_loss"]) / 100.0
            settings["enhance_battery_efficiency"] = False
        for key in (*WHAT_IF_SWITCHES, *WHAT_IF_NUMBERS, *WHAT_IF_TEXTS):
            if key in overrides and not (key == "enhance_battery_efficiency" and "round_trip_loss" in overrides):
                settings[key] = overrides[key]
        return config, settings

    @staticmethod
    def _what_if_assumptions(cfg: OptimizerConfig, settings: dict, start_level: float) -> dict:
        def number(key: str) -> float:
            value = float_or_none(settings.get(key))
            return float(NUMBER_SETTINGS[key]["default"]) if value is None else value

        disabled = unsupported_switches(cfg.unsupported)

        def enabled(key: str) -> bool:
            if key in disabled:  # needs a battery action the inverter can't run
                return False
            value = settings.get(key)
            return bool(SWITCH_SETTINGS[key]["default"] if value is None else value)

        return {
            "battery_size": cfg.battery_size,
            "minimum_level": cfg.level_min,
            "maximum_level": cfg.level_max,
            "starting_level": start_level,
            "max_charging_power": cfg.max_charge * 1000.0,
            "max_discharging_power": cfg.max_discharge * 1000.0,
            "round_trip_loss": round((1.0 - cfg.efficiency**2) * 100.0, 2),
            # then the loss depends on the power and round_trip_loss is the one at the maximum power
            "efficiency_curves": bool(cfg.charge_efficiency_curve or cfg.discharge_efficiency_curve),
            "wear_cost_per_kwh": cfg.wear,
            **{key: number(key) for key in WHAT_IF_NUMBERS},
            "exclude_sell_hours": str(settings.get("exclude_sell_hours") or ""),
            "rules": {key: enabled(key) for key in WHAT_IF_SWITCHES},
            "control_mode": "optimizer" if enabled("optimizer_control") else "rules",
        }
