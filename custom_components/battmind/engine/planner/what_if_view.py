"""Derived values of a what-if result for the dashboard.

The what-if view is made of standard cards (markdown and charts), which only format values. Everything that is
calculated from a simulation lives here, so it is tested in Python: the interval rates of a capacity range, the best
month, the payback of a battery or module and the plain-language summary of the module comparison.

Nothing is invented: a value that cannot be calculated from the result stays ``None`` and the sentence or row that
needs it is left out (never filled with 0).
"""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from .what_if_charts import category_chart, payback_chart

# the payback graph shows at most this many years
PAYBACK_MAX_YEARS = 30
PAYBACK_MIN_YEARS = 5
# the monthly bar charts of a range or a module comparison show at most this many setups
MAX_MONTHLY_SERIES = 6
# a calendar chart is only useful with more than this many months
MIN_MONTHS = 4

Translate = Callable[..., str]

# switches of the what-if simulator that are rules of a group (the others are controller switches)
_RULE_GROUPS = (
    ("charging", (
        "solar_charging", "cheapest_hour_fill_planner", "cheapest_hour_fill_up", "most_expensive_planner",
        "needed_before_max_level_planner", "negative_price_planner", "optimize_solar_charging",
    ), ("cheap_price_periods", "cheapest_price_rise_threshold", "cheap_price_period_rise_threshold")),
    ("discharging", (
        "only_discharge_on_profit", "prioritize_discharge_hours_by_energy_cost", "force_powerwall_max_hours_old_discharge",
    ), ("powerwall_max_hours_old",)),
    ("selling", (
        "grid_charge_to_sell", "most_profit", "sell_excess_kwh_available", "discharge_before_solar",
    ), ("min_total_profit", "min_sell_kwh", "exclude_sell_hours")),
    ("shared", (), ("usage_reserve", "min_profit_per_kwh")),
)
_PARAMETER_UNITS = {
    "usage_reserve": "%", "min_profit_per_kwh": "currency_kwh", "min_total_profit": "currency",
    "min_sell_kwh": "kWh", "cheap_price_periods": "", "cheapest_price_rise_threshold": "currency_kwh",
    "cheap_price_period_rise_threshold": "currency_kwh", "powerwall_max_hours_old": "h", "exclude_sell_hours": "text",
}
_SELLING_RULES = ("most_profit", "sell_excess_kwh_available", "grid_charge_to_sell", "force_powerwall_max_hours_old_discharge")


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if _finite(value) else None


def capacity_text(value: float) -> str:
    """A battery capacity with one decimal (20.0, 2.5)."""
    return f"{value:.1f}"


def money_text(value: float) -> str:
    return f"{value:.2f}"


def plural_category(language: str, count: int) -> str:
    """The CLDR plural category (one, few or other) of a whole number in the supported languages."""
    language = (language or "en").lower().split("-")[0]
    if language in ("pl", "uk"):
        if language == "uk" and count % 10 == 1 and count % 100 != 11:
            return "one"
        if language == "pl" and count == 1:
            return "one"
        if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
            return "few"
        return "other"
    return "one" if count == 1 else "other"


def module_count_label(count: int, language: str, t: Translate) -> str:
    category = plural_category(language, count)
    key = {
        "one": "dashboard.what_if_module_graph_module",
        "few": "dashboard.what_if_module_graph_modules_few",
    }.get(category, "dashboard.what_if_module_graph_modules")
    return f"{count} {t(key)}"


def duration_text(years: float, t: Translate) -> str:
    """Years and months, rounded to a whole month ("2 yr 3 mo")."""
    total_months = round(years * 12)
    whole, months = divmod(total_months, 12)
    parts = []
    if whole > 0:
        parts.append(t("dashboard.what_if_duration_years", n=whole))
    if months > 0 or not parts:
        parts.append(t("dashboard.what_if_duration_months", n=months))
    return " ".join(parts)


def spread(items: list, limit: int) -> list:
    """At most limit items spread evenly over the list, the first and last included."""
    if len(items) <= limit:
        return list(items)
    return [items[round(index * (len(items) - 1) / (limit - 1))] for index in range(limit)]


def _month_values(months: dict | None, key: str = "profit") -> dict[str, float]:
    return {
        month: value[key] if isinstance(value, dict) else value
        for month, value in (months or {}).items()
        if _finite(value[key] if isinstance(value, dict) else value)
    }


def _monthly_series(simulation: dict) -> dict | None:
    """Current, scenario and their difference per calendar month (only with more than three months)."""
    scenario = simulation.get("scenario", {}).get("months")
    current = simulation.get("current", {}).get("months")
    keys = sorted(scenario or {})
    if len(keys) < MIN_MONTHS or not current:
        return None
    current_values = _month_values(current)
    scenario_values = _month_values(scenario)
    # a month that one side has no value for has no difference (it is not counted as 0)
    difference = {
        key: scenario_values[key] - current_values[key] for key in keys if key in scenario_values and key in current_values
    }
    series = {"current": current_values, "scenario": scenario_values, "difference": difference}
    return {
        "order": keys,
        **{name: {key: _round(value) for key, value in values.items()} for name, values in series.items()},
        "best": {
            name: max(values, key=values.get) if values else None
            for name, values in series.items()
        },
    }


def _solar_battery_view(simulation: dict) -> list[dict] | None:
    """The net bill without solar panels and battery, with one of them and with both, and what each saves against neither.

    One row per case with both sides; None without a solar production sensor or in a result saved before it existed."""
    data = simulation.get("solar_battery")
    if not data:
        return None
    rows = []
    for case in ("neither", "solar_only", "battery_only", "both"):
        row: dict[str, Any] = {"case": case}
        for name in ("current", "scenario"):
            side = data.get(name) or {}
            bill, neither = side.get(case), side.get("neither")
            row[name] = {
                "bill": _round(bill),
                "saved": _round(neither - bill) if case != "neither" and _finite(bill) and _finite(neither) else None,
            }
        rows.append(row)
    return rows


def _solar_production(simulation: dict) -> float | None:
    """The scenario's solar production in % of the measured one, None when it is not changed."""
    share = (simulation.get("assumptions") or {}).get("solar_production")
    return share if _finite(share) and share != 100 else None


def _saved_against_neither(item: dict) -> dict[str, float | None]:
    """What a battery size saves against no solar panels and no battery, with the sun and without it (None when unknown)."""
    return {key: _round(item.get(key)) for key in ("saved_total", "battery_only_saved")}


def _range_view(simulation: dict, months: dict | None, t: Translate) -> dict | None:
    items = simulation.get("range")
    if not items:
        return None
    profits = [item["profit"] for item in items if _finite(item.get("profit"))]
    highest_profit = max(profits) if len(profits) > 1 else None
    rates: list[float | None] = []
    for index, item in enumerate(items):
        previous = items[index - 1] if index else None
        capacity = item["battery_size"] - previous["battery_size"] if previous else None
        if (
            previous is None or not _finite(capacity) or capacity <= 0
            or not _finite(item.get("profit")) or not _finite(previous.get("profit"))
        ):
            rates.append(None)
        else:
            rates.append((item["profit"] - previous["profit"]) / capacity)
    finite_rates = [rate for rate in rates if rate is not None]
    highest_rate = max(finite_rates) if finite_rates else None
    rows = []
    intervals = []
    for index, item in enumerate(items):
        previous = items[index - 1] if index else None
        rate = rates[index]
        row = {
            "battery_size": item["battery_size"],
            "profit": _round(item.get("profit")),
            "bill": _round(item.get("bill")),
            "best_profit": highest_profit is not None and item.get("profit") == highest_profit,
            "interval_profit": _round(item["profit"] - previous["profit"]) if rate is not None else None,
            "rate": _round(rate, 4),
            "best_rate": rate is not None and rate == highest_rate,
            **_saved_against_neither(item),
        }
        rows.append(row)
        if rate is not None:
            intervals.append({
                "label": f"{capacity_text(previous['battery_size'])}–{capacity_text(item['battery_size'])} kWh",
                "start": previous["battery_size"],
                "end": item["battery_size"],
                "position": (previous["battery_size"] + item["battery_size"]) / 2,
                "rate": _round(rate, 4),
                "best": rate == highest_rate,
            })
    monthly = None
    if months and all(item.get("months") for item in items):
        picked = spread(items, MAX_MONTHLY_SERIES)
        monthly = [
            {"battery_size": item["battery_size"], "months": {key: _round(item["months"].get(key)) for key in months["order"]}}
            for item in picked
        ]
    # the charts without a time axis (see what_if_charts): the profit of each size, and the profit per added kWh of
    # each interval
    profit_chart = category_chart(
        "profit",
        t("dashboard.what_if_profit"),
        [
            {"label": capacity_text(row["battery_size"]), "tooltip": f"{capacity_text(row['battery_size'])} kWh",
             "y": row["profit"], "best": row["best_profit"], "rate": row["rate"]}
            for row in rows
        ],
        gradient="segments",  # each segment is coloured by the profit per added kWh it adds
    )
    interval_chart = category_chart(
        "interval",
        t("dashboard.what_if_interval_per_kwh"),
        [
            {"label": f"{capacity_text(item['start'])}–{capacity_text(item['end'])}",
             "tooltip": f"{capacity_text(item['start'])}–{capacity_text(item['end'])} kWh", "y": item["rate"], "best": item["best"]}
            for item in intervals
        ],
        gradient="values",
    )
    return {
        "rows": rows,
        "has_saved_total": any(row["saved_total"] is not None for row in rows),
        "has_battery_only": any(row["battery_only_saved"] is not None for row in rows),
        "intervals": intervals,
        "monthly": monthly,
        "profit_chart": profit_chart,
        "interval_chart": interval_chart,
    }


def _entered_current_cost(comparison: dict) -> float | None:
    """The entered price of the current battery, or None when it is priced like the modules.

    Only with a current battery and a module price above 0: the extra modules are never drawn as free next to it.
    """
    values = [comparison.get(key) for key in ("current_battery_cost", "base_capacity", "module_price")]
    return values[0] if all(_finite(value) and value > 0 for value in values) else None


def _wear_excluded(annual: dict) -> bool:
    """True when every setup with a yearly bill has a yearly wear: payback is then calculated from the saving before
    wear, because the purchase price already is what the wear stands for. An older saved result has no yearly wear and
    keeps the saving after wear."""
    rows = [row for row in annual.get("rows") or [] if _finite((row.get("annual_bill") or {}).get("with"))]
    return bool(rows) and all(_finite(row.get("annual_wear")) for row in rows)


def _marginal(annual_row: dict, excluded: bool) -> dict:
    """The yearly saving and payback of the last added module on its own, on the basis of the payback."""
    marginal = annual_row.get("marginal_vs_previous") or {}
    if not excluded:
        return marginal
    return {
        "annual_gain": marginal.get("annual_saving_before_wear"),
        "payback_years": marginal.get("payback_before_wear_years"),
    }


def _over_lifetime(years: float | None, gain_after_wear: float | None) -> bool:
    """A payback before wear is longer than the lifetime the wear setting implies (price / yearly wear) exactly when
    the gain after wear is below 0."""
    return _finite(years) and years > 0 and _finite(gain_after_wear) and gain_after_wear < 0


def payback_series(comparison: dict, annual: dict, t: Translate, language: str) -> list[dict] | None:
    """One result per setup against no battery (price, yearly saving, payback), or None when the numbers are unknown.

    The yearly bill is without wear when every setup has a yearly wear (_wear_excluded()).
    The accumulated cost over time at a constant yearly bill is ``start + rate * years``. The dashed "without battery"
    line starts at 0 and rises with the whole yearly bill. The current battery and every +N modules start at the
    purchase price (current battery price plus the added modules) and rise with the yearly bill of that setup.

    Two times from the start (None = never, there is no saving):
    * ``total_years``: where the line crosses the no-battery line, the whole setup has paid back;
    * ``years``: where the line crosses the line before it. For the current battery that is the no-battery line, for
      +N modules the last added module on its own (its price divided by its extra yearly saving).

    The current battery price is the one the user entered (_entered_current_cost()), else the module price per kWh.

    The series is None when the price of the current battery is unknown, negative or (with a current battery) zero,
    or the yearly bill without a battery is not a number: a missing price is never treated as 0. A negative bill is a
    real net-exporter bill and is drawn.
    """
    rows = annual.get("rows") or []
    base_capacity = comparison.get("base_capacity")
    module_capacity = comparison.get("module_capacity")
    module_price = comparison.get("module_price")
    if not all(_finite(value) for value in (base_capacity, module_capacity, module_price)) or module_capacity <= 0:
        return None
    has_current_battery = base_capacity > 0
    entered = _entered_current_cost(comparison)
    current_cost = base_capacity / module_capacity * module_price if entered is None else entered
    usable = [
        row for row in rows
        if _finite((row.get("annual_bill") or {}).get("with")) and _finite(row.get("cumulative_cost"))
    ]
    without = next(
        (row["annual_bill"]["without"] for row in rows if _finite((row.get("annual_bill") or {}).get("without"))), None
    )
    if (
        not any(row.get("module_count") == 0 for row in usable) or not _finite(without)
        or not _finite(current_cost) or current_cost < 0 or (has_current_battery and current_cost == 0)
    ):
        return None
    none = {
        "modules": -1, "dashed": True, "label": t("dashboard.what_if_module_payback_none"),
        "capacity": 0, "extra": module_capacity, "start": 0.0, "rate": without, "years": None, "total_years": None,
    }
    excluded = _wear_excluded(annual)
    setups = []
    for row in usable:
        if row["module_count"] > 0 or has_current_battery:
            setups.append({
                "modules": row["module_count"],
                "dashed": False,
                "label": t("dashboard.what_if_module_payback_current") if row["module_count"] == 0
                else f"+{module_count_label(row['module_count'], language, t)}",
                "capacity": base_capacity + row["module_count"] * module_capacity,
                "extra": module_capacity,
                "start": current_cost + row["cumulative_cost"],
                "rate": row["annual_bill"]["with"] - (row["annual_wear"] if excluded else 0.0),
                "gain_after_wear": without - row["annual_bill"]["with"],
                "years": None,
                "total_years": None,
            })
    setups = [item for item in setups if item["start"] > 0]
    reference = none
    for item in setups:
        saving = reference["rate"] - item["rate"]
        years = (item["start"] - reference["start"]) / saving if saving > 0 else None
        item["years"] = years if years is not None and math.isfinite(years) and years >= 0 else None
        total_saving = none["rate"] - item["rate"]
        total = item["start"] / total_saving if total_saving > 0 else None
        item["total_years"] = total if total is not None and math.isfinite(total) and total >= 0 else None
        reference = item
    return [none, *setups] if setups else None


def _payback_chart(lines: list[dict], t: Translate) -> dict | None:
    """Two points per line (0 years and the horizon) and a marker where a setup has paid back."""
    crossings = [value for item in lines for value in (item["years"], item["total_years"]) if value is not None]
    horizon = min(PAYBACK_MAX_YEARS, max(PAYBACK_MIN_YEARS, math.ceil(max([0, *crossings]) * 1.6 / 5) * 5))

    def value_at(item: dict, time: float) -> float:
        return item["start"] + item["rate"] * time

    if any(not math.isfinite(value_at(item, time)) for item in lines for time in (0, horizon)):
        return None

    def name(item: dict) -> str:
        return item["label"] if item["dashed"] else f"{capacity_text(item['capacity'])} kWh · {item['label']}"

    legend = _payback_legend(lines, t)
    markers = []
    chart_lines = []
    for index, item in enumerate(lines):
        chart_lines.append({
            "name": name(item),
            "legend": legend[index],
            "dashed": item["dashed"],
            "points": [[0, _round(value_at(item, 0))], [horizon, _round(value_at(item, horizon))]],
        })
        total = item["total_years"]
        if not item["dashed"] and total is not None and total <= horizon:
            markers.append({
                "name": f"{capacity_text(item['capacity'])} kWh {t('dashboard.what_if_module_in_total')} · {duration_text(total, t)}",
                "x": round(total, 3),
                "y": _round(value_at(lines[0], total)),
            })
    return {"horizon": horizon, "lines": chart_lines, "markers": markers}


def _payback_legend(lines: list[dict], t: Translate) -> list[str]:
    def duration(value: float | None) -> str:
        return duration_text(value, t) if value is not None else t("dashboard.what_if_module_graph_no_payback")

    legend = []
    for item in lines:
        if item["dashed"]:
            legend.append(item["label"])
            continue
        title = f"{capacity_text(item['capacity'])} kWh · {item['label']}"
        if item["modules"] == 0:
            legend.append(f"{title}: {duration(item['years'])}")
        else:
            extra = t("dashboard.what_if_module_extra_only", extra=capacity_text(item["extra"]))
            legend.append(
                f"{title}: {t('dashboard.what_if_module_in_total')} {duration(item['total_years'])} · {extra} {duration(item['years'])}"
            )
    return legend


def module_summary(annual: dict, comparison: dict, lines: list[dict] | None, t: Translate, language: str) -> list[str]:
    """Plain-language sentences for the module comparison. A sentence is left out unless every number in it is known."""
    currency = t("ui.common.valuta")
    sentences = []

    def line(modules: int) -> dict | None:
        return next((item for item in lines or [] if item["modules"] == modules), None)

    excluded = _wear_excluded(annual)
    current = line(0)
    if current and current["total_years"] is not None:
        sentences.append(t(
            "dashboard.what_if_module_summary_current" if _entered_current_cost(comparison) is None
            else "dashboard.what_if_module_summary_current_entered",
            capacity=capacity_text(current["capacity"]), price=money_text(current["start"]),
            gain=money_text(lines[0]["rate"] - current["rate"]), currency=currency,
            time=duration_text(current["total_years"], t),
        ))
    added_row = next((row for row in annual["rows"] if row.get("module_count") == 1), None)
    step = _marginal(added_row, excluded) if added_row else None
    base_capacity = comparison.get("base_capacity")
    module_capacity, module_price = comparison.get("module_capacity"), comparison.get("module_price")
    if (
        step and _finite(step.get("annual_gain")) and _finite(module_capacity) and module_capacity > 0
        and _finite(module_price) and module_price > 0 and _finite(base_capacity)
    ):
        payback = step.get("payback_years")
        values = {
            "modules": module_count_label(1, language, t),
            "capacity": capacity_text(base_capacity + comparison["module_capacity"]),
            "extra": capacity_text(comparison["module_capacity"]),
            "price": money_text(comparison["module_price"]),
            "gain": money_text(step["annual_gain"]),
            "currency": currency,
            "time": duration_text(payback, t) if _finite(payback) else "",
        }
        key = (
            "dashboard.what_if_module_summary_added"
            if step["annual_gain"] > 0 and _finite(payback) else "dashboard.what_if_module_summary_added_none"
        )
        sentences.append(t(key, **values))
    first = line(1)
    if current and first and first["total_years"] is not None:
        # The whole battery's time is an average of the current battery and the module: it is only shorter than the
        # module alone when the current battery pays back faster, so only then say that (and why).
        payback = (step or {}).get("payback_years")
        faster = not _finite(payback) or first["total_years"] < payback
        sentences.append(t(
            # not "as if bought today" with an entered price: that one was paid earlier
            "dashboard.what_if_module_summary_total" if faster and _entered_current_cost(comparison) is None else "dashboard.what_if_module_summary_total_plain",
            capacity=capacity_text(first["capacity"]), time=duration_text(first["total_years"], t),
        ))
    if sentences:
        if excluded:
            if current and _over_lifetime(current["total_years"], current["gain_after_wear"]):
                sentences.append(t(
                    "dashboard.what_if_module_summary_lifetime_current", capacity=capacity_text(current["capacity"])
                ))
            after_wear = ((added_row or {}).get("marginal_vs_previous") or {}).get("annual_gain")
            if step and _over_lifetime(step.get("payback_years"), after_wear) and _finite(module_capacity):
                sentences.append(t(
                    "dashboard.what_if_module_summary_lifetime_added", extra=capacity_text(module_capacity)
                ))
            sentences.append(t("dashboard.what_if_module_summary_wear"))
        sentences.append(t("dashboard.what_if_module_summary_advice"))
    return sentences


def _expected_gain(gain: float, standby: float, share: float) -> float:
    """The gain expected in practice: share % of what the battery earns, less the whole standby cost (it is not reduced
    by worse planning). A battery that earns nothing even in the simulation keeps its gain: a share never makes a loss
    smaller."""
    earned = gain + standby
    return earned * share / 100.0 - standby if earned > 0 else gain


def _practice_view(simulation: dict, share: float | None) -> dict | None:
    """The gain of the simulated period expected in practice, None without a share."""
    if share is None:
        return None
    result = {"share": share}
    for name in ("current", "scenario"):
        side = simulation.get(name) or {}
        gain, standby = side.get("profit"), (side.get("with") or {}).get("standby_cost", 0.0)
        result[name] = _round(_expected_gain(gain, standby, share)) if _finite(gain) and _finite(standby) else None
    return result


def _annual_standby(simulation: dict, scenario: bool = False) -> float:
    """The standby cost of a battery per year, scaled from the simulated hours; 0 when it is not included.

    scenario: with the scenario's solar production (the modules), which covers another part of it than the measured one."""
    standby = simulation.get("standby") or {}
    cost = standby.get("scenario_cost", standby.get("cost")) if scenario else standby.get("cost")
    hours = (simulation.get("period") or {}).get("hours")
    return cost * 8760 / hours if _finite(cost) and _finite(hours) and hours > 0 else 0.0


def _current_payback_view(simulation: dict, share: float | None, t: Translate) -> dict | None:
    """The payback of the current battery without the module comparison, None without an entered price."""
    data = simulation.get("current_payback")
    if not data:
        return None
    saving, gain, cost = data.get("annual_saving_before_wear"), data.get("annual_gain"), data.get("cost")
    status = None
    if not _finite(saving) or not _finite(cost):
        reason = data.get("status_reason")
        status = reason if reason in ("missing_sell_price", "missing_sell_cost") else "estimate_unavailable"
    capacity = capacity_text(data["battery_size"])
    result = {
        "capacity": capacity,
        "status": status,
        "estimated": data.get("method") == "estimated",
        "estimated_hours": data.get("estimated_hours"),
        "warnings": {key: (data.get("warnings") or {}).get(key) or 0 for key in (
            "dst_replay_resets", "tariff_estimated_hours", "raw_current_sell_cost_hours",
        )},
        "sentences": [],
    }
    if status:
        return result
    sentences = result["sentences"]
    years = data.get("payback_before_wear_years")
    if _finite(years):
        sentences.append(t(
            "dashboard.what_if_module_summary_current_entered", capacity=capacity, price=money_text(cost),
            gain=money_text(saving), currency=t("ui.common.valuta"), time=duration_text(years, t),
        ))
        sentences.append(t("dashboard.what_if_module_summary_wear"))
    else:
        sentences.append(t("dashboard.what_if_module_graph_no_payback"))
    over = _over_lifetime(years, gain)
    if over:
        sentences.append(t("dashboard.what_if_module_summary_lifetime_current", capacity=capacity))
    if share is not None:
        standby = _annual_standby(simulation)
        expected = _expected_gain(saving, standby, share)
        expected_years = cost / expected if expected > 0 else None
        if expected_years is None:
            sentences.append(
                f"{t('dashboard.what_if_practice_title')} ({round(share)} %): {t('dashboard.what_if_module_graph_no_payback')}"
            )
        else:
            sentences.append(t(
                "dashboard.what_if_current_payback_expected", share=round(share), time=duration_text(expected_years, t)
            ))
        # as in the module table: the share applies to the wear too
        if not over and _over_lifetime(expected_years, _expected_gain(gain, standby, share)):
            sentences.append(t("dashboard.what_if_expected_wear_warning"))
    return result


def _module_view(
    simulation: dict, months: dict | None, t: Translate, language: str, share: float | None = None
) -> dict | None:
    comparison = simulation.get("module_comparison")
    if not comparison:
        return None
    annualization = comparison.get("annualization") or {}
    annual = comparison.get("annual")
    eligibility_known = isinstance(annualization.get("months"), dict)
    has_annual = bool(annual) and annual.get("method") in ("strict", "estimated") and isinstance(annual.get("rows"), list)
    annualization_available = has_annual or (not annual and eligibility_known and bool(annualization.get("available")))
    reason = (annual or {}).get("status_reason") or annualization.get("reason")
    if annualization_available:
        status = None
    elif not eligibility_known:
        status = "rerun"
    else:
        status = reason if reason in ("missing_sell_price", "missing_sell_cost") else "estimate_unavailable"
    warnings = comparison.get("warnings") or {}
    estimated = (annual or {}).get("method") == "estimated"
    provenance = (annual or {}).get("provenance") or {}
    lines = payback_series(comparison, annual, t, language) if has_annual else None
    excluded = has_annual and _wear_excluded(annual)

    rows = []
    has_no_payback = False
    for row in comparison["rows"]:
        annual_row = next((item for item in annual["rows"] if item.get("module_count") == row["added_modules"]), None) if has_annual else None
        marginal = _marginal(annual_row or {}, excluded)
        after_wear = ((annual_row or {}).get("marginal_vs_previous") or {}).get("annual_gain")
        gain = marginal.get("annual_gain") if has_annual else row.get("annualized_incremental_gain")
        years = marginal.get("payback_years") if has_annual else row.get("payback_years")
        no_payback = row["added_modules"] > 0 and annualization_available and not _finite(years)
        line = next((item for item in lines or [] if item["modules"] == row["added_modules"]), None)
        whole_years = line["total_years"] if line else None
        whole_no_payback = bool(line) and whole_years is None
        has_no_payback = has_no_payback or no_payback or whole_no_payback
        rows.append({
            "added_modules": row["added_modules"],
            "battery_size": row["battery_size"],
            "incremental_gain": _round(row.get("incremental_gain")),
            "annual_gain": _round(after_wear if excluded else gain) if annualization_available else None,
            "annual_saving": _round(gain) if excluded else None,
            "module_price": _round(row.get("module_price")),
            "payback_years": _round(years) if row["added_modules"] > 0 and annualization_available else None,
            "no_payback": no_payback,
            "whole_cost": _round(line["start"]) if line else None,
            "whole_gain": _round(lines[0]["rate"] - line["rate"]) if line else None,
            "whole_payback_years": _round(whole_years) if line else None,
            "whole_no_payback": whole_no_payback,
            "payback_over_lifetime": excluded and row["added_modules"] > 0 and _over_lifetime(years, after_wear),
            "whole_payback_over_lifetime": bool(excluded and line and _over_lifetime(whole_years, line.get("gain_after_wear"))),
            **_saved_against_neither(row),
        })
        if share is not None and line:
            gain = _expected_gain(lines[0]["rate"] - line["rate"], _annual_standby(simulation, scenario=True), share)
            rows[-1]["expected_whole_payback_years"] = _round(line["start"] / gain) if gain > 0 else None
            # the share applies to the wear too, so the lifetime is passed when the gain expected after wear is below 0
            rows[-1]["expected_payback_over_lifetime"] = bool(excluded and _over_lifetime(
                rows[-1]["expected_whole_payback_years"],
                _expected_gain(line["gain_after_wear"], _annual_standby(simulation, scenario=True), share),
            ))

    monthly = None
    baseline = next((row for row in comparison["rows"] if row["added_modules"] == 0), None)
    added = [row for row in comparison["rows"] if row["added_modules"] > 0 and row.get("months")]
    if months and baseline and baseline.get("months") and added:
        monthly = [
            {
                "label": module_count_label(row["added_modules"], language, t),
                "months": {
                    key: _round(row["months"][key] - baseline["months"][key])
                    for key in months["order"]
                    if _finite(row["months"].get(key)) and _finite(baseline["months"].get(key))
                },
            }
            for row in spread(added, MAX_MONTHLY_SERIES)
        ]

    chart = _payback_chart(lines, t) if lines else None
    payback_apex = payback_chart(chart, t("dashboard.what_if_module_years")) if chart else None
    return {
        "status": status,
        "method": (annual or {}).get("method"),
        "matched_hours": annualization.get("matched_hours"),
        "represented_months": len(annualization.get("represented_months") or []),
        "estimated": estimated,
        "estimated_hours": provenance.get("estimated_hours") if estimated else None,
        "estimated_months": list(provenance.get("estimated_from_other_months") or []) if estimated else [],
        "warnings": {key: warnings.get(key) or 0 for key in (
            "dst_replay_resets", "tariff_estimated_hours", "raw_current_sell_cost_hours", "raw_unknown_sell_cost_hours",
        )},
        "summary": module_summary(annual, comparison, lines, t, language) if has_annual else [],
        "rows": rows,
        "has_saved_total": any(row["saved_total"] is not None for row in rows),
        "has_battery_only": any(row["battery_only_saved"] is not None for row in rows),
        "has_no_payback": has_no_payback,
        "payback_basis": ("before_wear" if excluded else "after_wear") if annualization_available else None,
        "has_payback_over_lifetime": any(
            row["payback_over_lifetime"] or row["whole_payback_over_lifetime"] for row in rows
        ),
        # only in practice: the payback with perfect knowledge above it is within the lifetime
        "has_expected_over_lifetime": any(
            row.get("expected_payback_over_lifetime") and not row["whole_payback_over_lifetime"] for row in rows
        ),
        "payback_missing": has_annual and lines is None,
        "current_price_entered": bool(lines) and _entered_current_cost(comparison) is not None,
        "practice_share": share if lines else None,
        "payback_chart": chart,
        "payback_apex": payback_apex,
        "monthly": monthly,
    }


def _solar_view(simulation: dict, months: dict | None, t: Translate) -> dict | None:
    """The scenario with more and more solar production: what each step saves, and its payback.

    The savings are the difference in the net bill (after wear, unlike the payback of a battery: the price of solar panels
    does not stand for the wear of the battery). A price of 0 is not entered, so it gives no cost and no payback."""
    comparison = simulation.get("solar_comparison")
    if not comparison:
        return None
    annual = comparison.get("annual") or {}
    has_annual = annual.get("method") in ("strict", "estimated")
    reason = annual.get("status_reason")
    price = comparison.get("price")
    priced = _finite(price) and price > 0
    warnings = comparison.get("warnings") or {}
    annual_rows = {row.get("module_count"): row for row in annual.get("rows") or []} if has_annual else {}
    rows = []
    for row in comparison["rows"]:
        steps = row["steps"]
        annual_row = annual_rows.get(steps) or {}
        result = {
            "solar_production": row["solar_production"],
            "bill": _round(row.get("bill")),
            "saved": _round(row.get("saved")) if steps else None,
            "total_cost": _round(price * steps) if priced and steps else None,
        }
        for name, key in (("step", "marginal_vs_previous"), ("total", "cumulative_vs_baseline")):
            values = (annual_row.get(key) or {}) if steps else {}
            gain, years = values.get("annual_gain"), values.get("payback_years")
            result[f"{name}_gain"] = _round(gain)
            result[f"{name}_payback_years"] = _round(years) if priced else None
            result[f"{name}_no_payback"] = priced and _finite(gain) and not _finite(years)
        rows.append(result)
    monthly = None
    added = [row for row in comparison["rows"] if row["steps"] and row.get("months")]
    if months and added:
        monthly = [
            {
                "label": f"{row['solar_production']:g} %",
                "months": {key: _round(row["months"].get(key)) for key in months["order"]},
            }
            for row in spread(added, MAX_MONTHLY_SERIES)
        ]
    points = []
    for index, row in enumerate(rows):
        saved = 0.0 if index == 0 else row["saved"]
        previous = points[-1]["y"] if points else None
        # the steps are equally large, so what a step adds is its rate
        rate = _round(saved - previous) if _finite(saved) and _finite(previous) else None
        points.append({"label": f"{row['solar_production']:g} %", "y": saved, "rate": rate})
    return {
        "battery_size": comparison.get("battery_size"),
        "step_price": _round(price) if priced else None,
        "status": None if has_annual else (
            reason if reason in ("missing_sell_price", "missing_sell_cost") else "estimate_unavailable"
        ),
        "estimated_hours": (annual.get("provenance") or {}).get("estimated_hours") if annual.get("method") == "estimated" else None,
        "warnings": {key: warnings.get(key) or 0 for key in (
            "dst_replay_resets", "tariff_estimated_hours", "raw_current_sell_cost_hours", "raw_unknown_sell_cost_hours",
        )},
        "rows": rows,
        "has_no_payback": any(row["step_no_payback"] or row["total_no_payback"] for row in rows),
        "monthly": monthly,
        # each segment is coloured by what its step saves on top of the step before
        "chart": category_chart("solar", t("dashboard.what_if_solar_saved"), points, gradient="segments"),
    }


def _rules_view(simulation: dict, t: Translate, currency: str) -> dict:
    """The rules and settings used by Current and the scenario, one row per rule that is active on either side."""
    sides = [simulation.get("current_assumptions"), simulation.get("assumptions")]
    known = [bool(side) and isinstance(side.get("rules"), dict) for side in sides]

    def active(side: dict | None) -> bool:
        return bool(side) and _finite(side.get("battery_size")) and side["battery_size"] > 0

    def enabled(side: dict | None, key: str) -> bool:
        if not active(side) or not isinstance(side.get("rules"), dict) or side["rules"].get(key) is not True:
            return False
        if key == "cheapest_hour_fill_up" and side["rules"].get("cheapest_hour_fill_planner") is not True:
            return False
        return not (key in ("optimize_solar_charging", "discharge_before_solar") and side["rules"].get("solar_charging") is not True)

    def selling(side: dict | None) -> bool:
        return active(side) and (
            any(enabled(side, key) for key in _SELLING_RULES)
            or (enabled(side, "discharge_before_solar") and enabled(side, "solar_charging"))
        )

    dash = "—"
    result = {"known": known, "groups": []}
    if not any(known):
        return result
    for group, rules, parameters in _RULE_GROUPS:
        rows: list[list[str]] = []
        if group == "charging" and any(known[index] and active(side) for index, side in enumerate(sides)):
            rows.append([
                t("dashboard.what_if_rule_mode"),
                *[
                    t("dashboard.what_if_rule_optimizer") if known[index] and active(side) and side.get("control_mode") == "optimizer"
                    else t("dashboard.what_if_rule_rules") if known[index] and active(side) and side.get("control_mode") == "rules"
                    else dash
                    for index, side in enumerate(sides)
                ],
            ])
        for key in rules:
            if any(known[index] and enabled(side, key) for index, side in enumerate(sides)):
                rows.append([
                    t(f"dashboard.what_if_rule_{key}"),
                    *[t("dashboard.what_if_rule_on") if known[index] and enabled(side, key) else dash for index, side in enumerate(sides)],
                ])
        for key in parameters:
            unit = _PARAMETER_UNITS[key]
            values = []
            for index, side in enumerate(sides):
                values.append(_parameter_text(side, key, unit, known[index], active, enabled, selling, currency))
            if any(value is not None for value in values):
                rows.append([t(f"dashboard.what_if_rule_{key}"), *[value if value is not None else dash for value in values]])
        if rows:
            result["groups"].append({"group": group, "title": t(f"dashboard.what_if_rule_group_{group}"), "rows": rows})
    return result


def _parameter_text(side, key, unit, known, active, enabled, selling, currency) -> str | None:
    if not known or not active(side):
        return None
    if key.startswith("cheap") and not enabled(side, "cheapest_hour_fill_planner"):
        return None
    if key == "powerwall_max_hours_old" and not enabled(side, "force_powerwall_max_hours_old_discharge"):
        return None
    if key in ("min_total_profit", "min_sell_kwh", "exclude_sell_hours") and not selling(side):
        return None
    value = side.get(key)
    if unit == "text":
        hours = [hour for hour in value.replace(" ", "").split(",") if hour.isdigit()] if isinstance(value, str) else []
        return ",".join(hours) if hours else None
    if not _finite(value):
        return None
    if unit in ("currency", "currency_kwh"):
        return f"{value:.2f} {currency}{'/kWh' if unit == 'currency_kwh' else ''}"
    if unit == "kWh":
        return f"{value:.1f} kWh"
    return f"{value:g}{' ' + unit if unit else ''}"


_INPUT_LABELS = {
    "history_days": "dashboard.what_if_history",
    "battery_size": "dashboard.what_if_battery",
    "solar_production": "dashboard.what_if_solar_production",
    "without_solar": "dashboard.what_if_without_solar",
    "solar_step": "dashboard.what_if_solar_step",
    "solar_step_price": "dashboard.what_if_solar_step_price",
    "solar_step_count": "dashboard.what_if_solar_step_count",
    "range_start": "dashboard.what_if_range_start",
    "range_end": "dashboard.what_if_range_end",
    "range_step": "dashboard.what_if_range_step",
    "module_capacity": "dashboard.what_if_module_capacity",
    "module_price": "dashboard.what_if_module_price",
    "module_count": "dashboard.what_if_module_count",
    "current_battery_cost": "dashboard.what_if_current_battery_cost",
    "standby_power": "dashboard.what_if_standby_power",
    "practice_share": "dashboard.what_if_practice_share",
}


# a capacity is shown with one decimal, a price with two, the days and the number of modules as they are
_INPUT_DECIMALS = {
    "battery_size": 1, "range_start": 1, "range_end": 1, "range_step": 1, "module_capacity": 1, "module_price": 2,
    "current_battery_cost": 2, "solar_step_price": 2,
}


def _input_text(key: str, value: float) -> str:
    decimals = _INPUT_DECIMALS.get(key)
    return f"{value:g}" if decimals is None else f"{value:.{decimals}f}"


def _inputs_view(inputs: dict | None, t: Translate) -> list[dict[str, str]]:
    """The values the simulation was started with, as label and value (a rule switch as enabled or disabled)."""
    result = []
    for key, value in (inputs or {}).items():
        if key == "config_entry_id":
            continue
        label = None
        for candidate in (_INPUT_LABELS.get(key), f"dashboard.what_if_rule_{key}", f"ui.what_if.{key}"):
            if candidate and t(candidate) != candidate:
                label = t(candidate)
                break
        if isinstance(value, bool):
            text = t("ui.what_if.enabled" if value else "ui.what_if.disabled")
        elif _finite(value):
            text = _input_text(key, value)
        else:
            text = str(value)
        result.append({"label": label or key, "value": text})
    return result


def _round_trip_view(simulation: dict) -> dict:
    """The round-trip loss (%) each side was simulated with, None without a battery or in an unknown result."""
    result: dict = {}
    for name, key in (("current", "current_assumptions"), ("scenario", "assumptions")):
        side = simulation.get(key) or {}
        size, loss = side.get("battery_size"), side.get("round_trip_loss")
        used = _finite(size) and size > 0 and _finite(loss)
        result[name] = loss if used else None
        result[f"{name}_curves"] = bool(used and side.get("efficiency_curves"))
    return result


def _cycles_view(simulation: dict) -> dict:
    """kWh out of the battery and full cycles (that / the battery size) per year of each side, to compare with a warranty.

    Scaled from the simulated hours; partial_year when they are under 90 % of a year (the season then matters). A side is
    None without a battery or without the numbers.
    """
    hours = (simulation.get("period") or {}).get("hours")
    result: dict = {"days": None, "partial_year": False, "current": None, "scenario": None}
    if not _finite(hours) or hours <= 0:
        return result
    result.update(days=round(hours / 24), partial_year=hours < 0.9 * 8760)
    for name, key in (("current", "current_assumptions"), ("scenario", "assumptions")):
        size = (simulation.get(key) or {}).get("battery_size")
        side = simulation.get(name) or {}
        house, sold = side.get("delivered_house_kwh"), (side.get("with") or {}).get("sold_kwh")
        if not all(_finite(value) for value in (size, house, sold)) or size <= 0:
            continue
        kwh = (house + sold) * 8760 / hours
        result[name] = {"kwh": round(kwh), "cycles": round(kwh / size)}
    return result


def build_view(
    simulation: dict, t: Translate, language: str, currency: str, inputs: dict | None = None
) -> dict:
    """The dashboard values of one simulation result (see the module docstring).

    t: the runtime text lookup of the entry (coordinator.t); language: its language code;
    inputs: the values the simulation was started with (shown as the selected values).
    """
    current = simulation["current"]
    scenario = simulation["scenario"]
    months = _monthly_series(simulation)
    share = (inputs or {}).get("practice_share")
    share = share if _finite(share) and 0 < share <= 100 else None
    return {
        "inputs": _inputs_view(inputs, t),
        "summary": {
            "current_capacity": simulation["current_assumptions"]["battery_size"],
            "scenario_capacity": simulation["assumptions"]["battery_size"],
            "profit": {
                "current": _round(current["profit"]), "scenario": _round(scenario["profit"]),
                "difference": _round(simulation["difference"]["profit"]),
            },
            "bill": {
                "current": _round(current["with"]["bill"]), "scenario": _round(scenario["with"]["bill"]),
                "difference": _round(simulation["difference"]["bill"]),
            },
            "standby": simulation.get("standby"),
            "round_trip_loss": _round_trip_view(simulation),
            "cycles": _cycles_view(simulation),
            "practice": _practice_view(simulation, share),
            "current_payback": _current_payback_view(simulation, share, t),
            "solar_battery": _solar_battery_view(simulation),
            "solar_production": _solar_production(simulation),
        },
        "months": months,
        "range": _range_view(simulation, months, t),
        "module": _module_view(simulation, months, t, language, share),
        "solar": _solar_view(simulation, months, t),
        "rules": _rules_view(simulation, t, currency),
    }
