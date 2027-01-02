"""The payback of the battery, and the comparison of battery modules."""
from __future__ import annotations

import math

from ..charts import payback_chart
from .series import (
    MAX_MONTHLY_SERIES, Translate, _finite, _round, _saved_against_neither, capacity_text, duration_text, module_count_label,
    money_text, spread,
)

# the payback graph shows at most this many years
PAYBACK_MAX_YEARS = 30
PAYBACK_MIN_YEARS = 5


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
