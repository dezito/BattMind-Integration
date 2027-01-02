"""The requested period and the yearly figures, estimated from the simulated hours."""
from __future__ import annotations

import datetime
import math

# a calendar month estimates missing hours with this many simulated hours (or a quarter of a short period)
MIN_REFERENCE_HOURS = 7 * 24
# Annualized module comparisons require a full rolling year and monthly coverage.
ANNUAL_HOURS = 365 * 24
MIN_MODULE_ANNUAL_HOURS = math.ceil(ANNUAL_HOURS * 0.9)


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
