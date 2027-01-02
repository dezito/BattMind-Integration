"""Numbers and words of the view, and the series per month."""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

# the monthly bar charts of a range or a module comparison show at most this many setups
MAX_MONTHLY_SERIES = 6
# a calendar chart is only useful with more than this many months
MIN_MONTHS = 4

Translate = Callable[..., str]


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


def _saved_against_neither(item: dict) -> dict[str, float | None]:
    """What a battery size saves against no solar panels and no battery, with the sun and without it (None when unknown)."""
    return {key: _round(item.get(key)) for key in ("saved_total", "battery_only_saved")}
