"""The parts of the view put together (:func:`build_view`)."""
from __future__ import annotations

from typing import Any

from ..charts import category_chart
from .series import MAX_MONTHLY_SERIES, Translate, _finite, _monthly_series, _round, _saved_against_neither, capacity_text, spread
from .modules import _current_payback_view, _module_view, _practice_view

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
