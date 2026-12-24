"""The values derived from a what-if result for the dashboard (engine/planner/what_if_view.py)."""
from __future__ import annotations

import math

import pytest

from custom_components.battmind.engine.planner import what_if_view
from custom_components.battmind.engine.planner.what_if_charts import gradient_color
from custom_components.battmind.engine.planner.what_if_view import (
    build_view,
    duration_text,
    module_count_label,
    payback_series,
    plural_category,
    spread,
)
from custom_components.battmind.utils.formatting import load_texts, translate

MONTHS = ["2026-01", "2026-02", "2026-03", "2026-04"]


def translator(language: str = "en"):
    texts = load_texts(language, "DKK")
    return lambda key, default=None, **fmt: translate(texts, key, default, **fmt)


def months(values: list[float]) -> dict:
    return {key: {"profit": value, "bill": 0.0, "hours": 720} for key, value in zip(MONTHS, values)}


def assumptions(size: float, **rules) -> dict:
    return {
        "battery_size": size,
        "control_mode": "optimizer",
        "usage_reserve": 10.0,
        "min_profit_per_kwh": 0.25,
        "min_total_profit": 0.0,
        "min_sell_kwh": 0.2,
        "cheap_price_periods": 2.0,
        "cheapest_price_rise_threshold": 0.5,
        "cheap_price_period_rise_threshold": 0.1,
        "powerwall_max_hours_old": 48.0,
        "exclude_sell_hours": "17, 18",
        "rules": {"solar_charging": True, "cheapest_hour_fill_planner": True, "most_profit": True, **rules},
    }


def simulation(**extra) -> dict:
    result = {
        "period": {"start": "2026-01-01T00:00:00+01:00", "end": "2026-04-30T23:00:00+02:00", "hours": 2880, "days": 120.0},
        "current_assumptions": assumptions(10.0),
        "assumptions": assumptions(20.0, most_profit=False),
        "current": {"profit": 100.0, "with": {"bill": 900.0}, "months": months([10, 40, 30, 20])},
        "scenario": {"profit": 150.0, "with": {"bill": 850.0}, "months": months([20, 50, 40, 40])},
        "difference": {"profit": 50.0, "bill": -50.0},
    }
    result.update(extra)
    return result


def view(sim: dict, language: str = "en", inputs: dict | None = None) -> dict:
    return build_view(sim, translator(language), language, "kr", inputs)


def test_summary_and_monthly_series_with_the_best_month() -> None:
    result = view(simulation())

    assert result["summary"] == {
        "current_capacity": 10.0,
        "scenario_capacity": 20.0,
        "profit": {"current": 100.0, "scenario": 150.0, "difference": 50.0},
        "bill": {"current": 900.0, "scenario": 850.0, "difference": -50.0},
        # a result without them: standby is not included and the loss is unknown
        "standby": None,
        "round_trip_loss": {"current": None, "scenario": None, "current_curves": False, "scenario_curves": False},
        "cycles": {"days": 120, "partial_year": True, "current": None, "scenario": None},
        "practice": None,
        "current_payback": None,
        "solar_battery": None,
        "solar_production": None,
    }
    monthly = result["months"]
    assert monthly["order"] == MONTHS
    assert monthly["difference"] == {"2026-01": 10.0, "2026-02": 10.0, "2026-03": 10.0, "2026-04": 20.0}
    assert monthly["best"] == {"current": "2026-02", "scenario": "2026-02", "difference": "2026-04"}


def test_the_four_cases_are_compared_with_neither_solar_nor_battery() -> None:
    cases = {
        "current": {"neither": 1000.0, "solar_only": 700.0, "battery_only": 900.0, "both": 550.0},
        "scenario": {"neither": 1000.0, "solar_only": 400.0, "battery_only": None, "both": -50.0},
    }
    sim = simulation(solar_battery=cases)
    sim["assumptions"]["solar_production"] = 200.0
    summary = view(sim, inputs={"solar_production": 200.0, "without_solar": True})["summary"]
    rows = {row["case"]: row for row in summary["solar_battery"]}
    assert list(rows) == ["neither", "solar_only", "battery_only", "both"]
    assert rows["neither"]["current"] == {"bill": 1000.0, "saved": None}
    assert rows["battery_only"]["current"] == {"bill": 900.0, "saved": 100.0}
    assert rows["battery_only"]["scenario"] == {"bill": None, "saved": None}  # unknown is not a saving
    assert rows["both"]["scenario"] == {"bill": -50.0, "saved": 1050.0}
    assert summary["solar_production"] == 200.0
    sim["assumptions"]["solar_production"] = 100.0
    assert view(sim)["summary"]["solar_production"] is None


def test_the_sizes_show_what_they_save_against_neither_only_when_it_is_known() -> None:
    old = {"battery_size": 10.0, "profit": 100.0, "bill": 900.0}
    result = view(simulation(range=[old]))["range"]
    assert result["has_saved_total"] is False and result["has_battery_only"] is False and result["rows"][0]["saved_total"] is None
    result = view(simulation(range=[{**old, "saved_total": 0.0}]))["range"]
    assert result["has_saved_total"] is True and result["has_battery_only"] is False
    result = view(simulation(range=[{**old, "saved_total": 300.0, "battery_only_saved": 90.0}]))["range"]
    assert result["has_battery_only"] is True and result["rows"][0]["battery_only_saved"] == 90.0


def test_monthly_series_needs_more_than_three_months_of_both_results() -> None:
    sim = simulation()
    short = {key: sim["scenario"]["months"][key] for key in MONTHS[:3]}
    assert view({**sim, "scenario": {**sim["scenario"], "months": short}})["months"] is None
    assert view({**sim, "current": {**sim["current"], "months": None}})["months"] is None
    assert view(simulation())["range"] is None and view(simulation())["module"] is None


def test_a_month_missing_on_one_side_is_never_filled_with_a_favourable_value() -> None:
    sim = simulation()
    del sim["current"]["months"]["2026-04"]
    monthly = view(sim)["months"]
    assert "2026-04" not in monthly["current"]
    # a month without a Current value has no difference (it is not the scenario's whole profit), and is never "best"
    assert "2026-04" not in monthly["difference"]
    assert monthly["best"]["difference"] in monthly["difference"]


def test_range_rates_best_values_and_unavailable_intervals() -> None:
    sizes = [
        {"battery_size": 0.0, "profit": 0.0, "bill": 1000.0, "months": {key: 0.0 for key in MONTHS}},
        {"battery_size": 10.0, "profit": 100.0, "bill": 900.0, "months": {key: 25.0 for key in MONTHS}},
        {"battery_size": 20.0, "profit": 150.0, "bill": 850.0, "months": {key: 37.5 for key in MONTHS}},
        {"battery_size": 25.0, "profit": 140.0, "bill": 860.0, "months": {key: 35.0 for key in MONTHS}},
    ]
    result = view(simulation(range=sizes))["range"]

    rows = result["rows"]
    assert [row["rate"] for row in rows] == [None, 10.0, 5.0, -2.0]
    assert [row["interval_profit"] for row in rows] == [None, 100.0, 50.0, -10.0]
    assert [row["best_profit"] for row in rows] == [False, False, True, False]
    assert [row["best_rate"] for row in rows] == [False, True, False, False]
    assert [item["label"] for item in result["intervals"]] == ["0.0–10.0 kWh", "10.0–20.0 kWh", "20.0–25.0 kWh"]
    assert result["intervals"][1]["position"] == 15.0
    assert [item["battery_size"] for item in result["monthly"]] == [0.0, 10.0, 20.0, 25.0]

    # a size without a profit has no interval rate: nothing is made up
    sizes[2] = {**sizes[2], "profit": None}
    rows = view(simulation(range=sizes))["range"]["rows"]
    assert rows[2]["rate"] is None and rows[3]["rate"] is None and rows[2]["profit"] is None


def test_a_single_range_size_has_no_highlighted_best() -> None:
    rows = view(simulation(range=[{"battery_size": 10.0, "profit": 100.0, "bill": 900.0}]))["range"]["rows"]
    assert rows[0]["best_profit"] is False and rows[0]["best_rate"] is False


def test_monthly_range_series_are_limited_and_spread() -> None:
    sizes = [{"battery_size": float(size), "profit": float(size), "bill": 0.0, "months": {key: 1.0 for key in MONTHS}} for size in range(12)]
    monthly = view(simulation(range=sizes))["range"]["monthly"]
    assert [item["battery_size"] for item in monthly] == [0.0, 2.0, 4.0, 7.0, 9.0, 11.0]
    assert spread(list(range(3)), 6) == [0, 1, 2]


def module_comparison(**changes) -> dict:
    """Current 10 kWh, 5 kWh modules at 1000 each: current price 2000, bills 1200 without a battery."""
    annual_rows = [
        {"module_count": 0, "annual_bill": {"without": 1200.0, "with": 1000.0}, "cumulative_cost": 0.0,
         "marginal_vs_previous": {"annual_gain": None, "payback_years": None}},
        {"module_count": 1, "annual_bill": {"without": 1200.0, "with": 950.0}, "cumulative_cost": 1000.0,
         "marginal_vs_previous": {"annual_gain": 50.0, "payback_years": 20.0}},
        {"module_count": 2, "annual_bill": {"without": 1200.0, "with": 930.0}, "cumulative_cost": 2000.0,
         "marginal_vs_previous": {"annual_gain": 20.0, "payback_years": 50.0}},
    ]
    result = {
        "base_capacity": 10.0,
        "module_capacity": 5.0,
        "module_price": 1000.0,
        "module_count": 2,
        "annualization": {"available": True, "months": {"2025-11": {}}, "matched_hours": 8760, "represented_months": list(range(12))},
        "annual": {"method": "strict", "status_reason": None, "provenance": {}, "rows": annual_rows},
        "warnings": {"dst_replay_resets": 0, "tariff_estimated_hours": 0, "raw_current_sell_cost_hours": 0, "raw_unknown_sell_cost_hours": 0},
        "rows": [
            {"added_modules": 0, "battery_size": 10.0, "incremental_gain": None, "annualized_incremental_gain": None,
             "module_price": 0.0, "payback_years": None, "months": {key: 10.0 for key in MONTHS}},
            {"added_modules": 1, "battery_size": 15.0, "incremental_gain": 60.0, "annualized_incremental_gain": 60.0,
             "module_price": 1000.0, "payback_years": 16.67, "months": {key: 12.0 for key in MONTHS}},
            {"added_modules": 2, "battery_size": 20.0, "incremental_gain": 20.0, "annualized_incremental_gain": 20.0,
             "module_price": 1000.0, "payback_years": 50.0, "months": {key: 13.0 for key in MONTHS}},
        ],
    }
    result.update(changes)
    return result


def test_payback_series_crossings_follow_the_yearly_bills() -> None:
    comparison = module_comparison()
    lines = payback_series(comparison, comparison["annual"], translator(), "en")

    assert [line["modules"] for line in lines] == [-1, 0, 1, 2]
    none, current, first, second = lines
    assert (none["start"], none["rate"], none["dashed"]) == (0.0, 1200.0, True)
    # the current battery (10 kWh = two modules of 1000) pays back against no battery: 2000 / (1200 - 1000)
    assert (current["start"], current["years"], current["total_years"]) == (2000.0, 10.0, 10.0)
    # +1 module: the module alone 1000 / (1000 - 950); the whole battery 3000 / (1200 - 950)
    assert (first["start"], first["years"], first["total_years"]) == (3000.0, 20.0, 12.0)
    assert second["years"] == 50.0 and second["total_years"] == pytest.approx(4000 / 270)
    assert [line["capacity"] for line in lines[1:]] == [10.0, 15.0, 20.0]


def test_payback_never_comes_when_the_battery_saves_nothing() -> None:
    comparison = module_comparison()
    comparison["annual"]["rows"][1]["annual_bill"]["with"] = 1000.0
    comparison["annual"]["rows"][2]["annual_bill"]["with"] = 1010.0
    lines = payback_series(comparison, comparison["annual"], translator(), "en")
    assert lines[2]["years"] is None and lines[2]["total_years"] == pytest.approx(3000 / 200)
    assert lines[3]["years"] is None
    assert lines[3]["total_years"] == pytest.approx(4000 / 190)
    comparison["annual"]["rows"][0]["annual_bill"]["with"] = 1200.0
    lines = payback_series(comparison, comparison["annual"], translator(), "en")
    assert lines[1]["years"] is None and lines[1]["total_years"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"module_price": None},
        {"module_price": -1.0},
        {"module_capacity": 0.0},
        {"base_capacity": None},
    ],
)
def test_payback_series_is_unavailable_without_a_known_price(changes: dict) -> None:
    comparison = {**module_comparison(), **changes}
    assert payback_series(comparison, comparison["annual"], translator(), "en") is None


def test_payback_series_is_unavailable_without_known_bills() -> None:
    comparison = module_comparison()
    comparison["annual"]["rows"][0]["annual_bill"] = {"without": None, "with": None}
    assert payback_series(comparison, comparison["annual"], translator(), "en") is None
    comparison = module_comparison()
    # a current battery that is free is not a price: it is never treated as 0
    comparison["module_price"] = 0.0
    assert payback_series(comparison, comparison["annual"], translator(), "en") is None
    # without a current battery and with free modules every setup costs nothing: there is nothing to pay back
    comparison = module_comparison(base_capacity=0.0, module_price=0.0)
    for row in comparison["annual"]["rows"]:
        row["cumulative_cost"] = 0.0
    assert payback_series(comparison, comparison["annual"], translator(), "en") is None


def test_a_net_exporter_bill_is_drawn() -> None:
    comparison = module_comparison()
    for row in comparison["annual"]["rows"]:
        row["annual_bill"] = {"without": -100.0, "with": -300.0 - 10 * row["module_count"]}
    lines = payback_series(comparison, comparison["annual"], translator(), "en")
    assert lines[0]["rate"] == -100.0
    assert lines[1]["total_years"] == pytest.approx(2000 / 200)


def test_module_view_rows_chart_summary_and_monthly_extra_gain() -> None:
    result = view(simulation(module_comparison=module_comparison()))["module"]

    assert result["status"] is None and result["method"] == "strict"
    assert result["represented_months"] == 12 and result["matched_hours"] == 8760
    first, second, third = result["rows"]
    assert (first["added_modules"], first["whole_cost"], first["whole_gain"], first["whole_payback_years"]) == (0, 2000.0, 200.0, 10.0)
    assert first["payback_years"] is None and first["annual_gain"] is None
    assert (second["payback_years"], second["annual_gain"], second["whole_payback_years"]) == (20.0, 50.0, 12.0)
    assert third["payback_years"] == 50.0 and not result["has_no_payback"]

    chart = result["payback_chart"]
    assert chart["horizon"] == 30
    assert [line["dashed"] for line in chart["lines"]] == [True, False, False, False]
    assert chart["lines"][0]["points"] == [[0, 0.0], [30, 36000.0]]
    assert chart["lines"][1]["points"] == [[0, 2000.0], [30, 32000.0]]
    assert chart["lines"][1]["legend"].endswith("10 yr")
    assert [marker["x"] for marker in chart["markers"]] == [10.0, 12.0, 14.815]

    assert len(result["summary"]) == 4
    assert "10.0 kWh" in result["summary"][0] and "2000.00" in result["summary"][0] and "10 yr" in result["summary"][0]
    assert result["monthly"][0]["months"] == {key: 2.0 for key in MONTHS}
    assert result["monthly"][1]["months"] == {key: 3.0 for key in MONTHS}


def test_module_summary_leaves_out_sentences_with_unknown_numbers() -> None:
    comparison = module_comparison()
    comparison["annual"]["rows"][1]["marginal_vs_previous"] = {"annual_gain": None, "payback_years": None}
    summary = view(simulation(module_comparison=comparison))["module"]["summary"]
    # the sentence about the added module needs its yearly gain, the others do not
    assert len(summary) == 3
    assert all("None" not in sentence and "nan" not in sentence for sentence in summary)


def test_entered_current_battery_cost_replaces_the_derived_price() -> None:
    comparison = module_comparison(current_battery_cost=3000.0)
    none, current, first, second = payback_series(comparison, comparison["annual"], translator(), "en")
    assert (current["start"], current["total_years"]) == (3000.0, 15.0)
    # the whole battery starts at the entered price plus the modules, the module alone is unchanged
    assert (first["start"], first["years"]) == (4000.0, 20.0)
    assert first["total_years"] == pytest.approx(4000 / 250)
    assert second["start"] == 5000.0

    module = view(simulation(module_comparison=comparison))["module"]
    assert module["current_price_entered"] is True
    assert module["rows"][0]["whole_cost"] == 3000.0
    assert any("at your price of 3000.00" in sentence for sentence in module["summary"])
    assert not any("bought the whole battery today" in sentence for sentence in module["summary"])


@pytest.mark.parametrize("cost", [None, 0.0, -5.0, math.nan])
def test_without_an_entered_cost_the_current_battery_is_priced_like_the_modules(cost) -> None:
    comparison = module_comparison(current_battery_cost=cost)
    lines = payback_series(comparison, comparison["annual"], translator(), "en")
    assert lines[1]["start"] == 2000.0
    module = view(simulation(module_comparison=comparison))["module"]
    assert module["current_price_entered"] is False
    assert any("is priced at about 2000.00" in sentence for sentence in module["summary"])


def test_entered_cost_needs_a_current_battery_and_a_module_price() -> None:
    comparison = module_comparison(current_battery_cost=3000.0, base_capacity=0.0)
    lines = payback_series(comparison, comparison["annual"], translator(), "en")
    assert [line["start"] for line in lines] == [0.0, 1000.0, 2000.0]
    # a module price of 0 (the default of the input) never draws extra modules as free next to a real battery price
    comparison = module_comparison(current_battery_cost=3000.0, module_price=0.0)
    for row in comparison["annual"]["rows"]:
        row["cumulative_cost"] = 0.0
    assert payback_series(comparison, comparison["annual"], translator(), "en") is None
    assert view(simulation(module_comparison=comparison))["module"]["current_price_entered"] is False


def test_module_without_payback_is_marked_and_the_summary_says_so() -> None:
    comparison = module_comparison()
    comparison["annual"]["rows"][1]["marginal_vs_previous"] = {"annual_gain": -5.0, "payback_years": None}
    result = view(simulation(module_comparison=comparison))["module"]
    assert result["has_no_payback"] and result["rows"][1]["no_payback"]
    assert result["rows"][1]["payback_years"] is None


@pytest.mark.parametrize(
    ("annual", "annualization", "status"),
    [
        (None, {"available": True, "months": {"2025-11": {}}}, None),
        (None, {"available": False, "months": {"2025-11": {}}, "reason": "partial_year"}, "estimate_unavailable"),
        (None, {"available": True}, "rerun"),
        ({"method": "unavailable", "status_reason": "missing_sell_price", "rows": []}, {"months": {"2025-11": {}}}, "missing_sell_price"),
        ({"method": "unavailable", "status_reason": "missing_sell_cost", "rows": []}, {"months": {"2025-11": {}}}, "missing_sell_cost"),
        ({"method": "unavailable", "status_reason": "insufficient_coverage", "rows": []}, {"months": {"2025-11": {}}}, "estimate_unavailable"),
    ],
)
def test_module_status_when_the_annual_estimate_is_unavailable(annual, annualization, status) -> None:
    comparison = module_comparison(annual=annual, annualization={"matched_hours": 100, **annualization})
    result = view(simulation(module_comparison=comparison))["module"]
    assert result["status"] == status
    if status:
        assert result["payback_chart"] is None and result["summary"] == []
        assert all(row["annual_gain"] is None and row["payback_years"] is None for row in result["rows"])


def test_estimated_annual_result_reports_its_provenance() -> None:
    comparison = module_comparison()
    comparison["annual"] = {
        **comparison["annual"], "method": "estimated",
        "provenance": {"estimated_hours": 2000, "estimated_from_other_months": ["2025-12"]},
    }
    result = view(simulation(module_comparison=comparison))["module"]
    assert result["estimated"] and result["estimated_hours"] == 2000 and result["estimated_months"] == ["2025-12"]


def test_rules_table_lists_only_rules_active_on_a_side() -> None:
    rules = view(simulation())["rules"]

    assert rules["known"] == [True, True]
    groups = {group["group"]: group["rows"] for group in rules["groups"]}
    assert set(groups) == {"charging", "selling", "shared"}
    names = [row[0] for row in groups["charging"]]
    assert names[0] == "Control" and "Charging: Cheapest periods planner" in names
    most_profit = next(row for row in groups["selling"] if row[0].startswith("Discharging: Maximise"))
    assert most_profit[1:] == ["On", "—"]
    reserve = next(row for row in groups["shared"] if row[0].startswith("Reserve"))
    assert reserve[1:] == ["10 %", "10 %"]
    # the scenario has no selling rule: the selling settings are dashes, not the current values
    hours = next(row for row in groups["selling"] if row[0] == "Exclude selling hours")
    assert hours[1:] == ["17,18", "—"]
    minimum = next(row for row in groups["shared"] if row[0].startswith("Min. profit"))
    assert minimum[1:] == ["0.25 kr/kWh", "0.25 kr/kWh"]


def test_rules_of_a_side_without_battery_are_dashes_and_unknown_rules_are_flagged() -> None:
    sim = simulation()
    sim["current_assumptions"] = {**assumptions(0.0)}
    sim["assumptions"] = {key: value for key, value in assumptions(20.0).items() if key != "rules"}
    rules = view(sim)["rules"]
    assert rules["known"] == [True, False]
    assert rules["groups"] == []


def test_selected_values_use_labels_and_enabled_text() -> None:
    inputs = {"history_days": 365, "battery_size": 20.0, "most_profit": False, "usage_reserve": 25.0, "exclude_sell_hours": "1,3", "config_entry_id": "x", "unknown_key": 1.5}
    values = view(simulation(), inputs=inputs)["inputs"]
    assert values[0] == {"label": "History (days)", "value": "365"}
    assert {"label": "Battery size (kWh)", "value": "20.0"} in values
    switch = next(item for item in values if item["label"] == "Discharging: Maximise profit")
    assert switch["value"] not in ("False", "True", "")
    assert {"label": "unknown_key", "value": "1.5"} in values
    assert all(item["label"] != "config_entry_id" for item in values)


@pytest.mark.parametrize(
    ("language", "counts", "categories"),
    [
        ("en", [1, 2, 5], ["one", "other", "other"]),
        ("da", [1, 2], ["one", "other"]),
        ("pl", [1, 2, 4, 5, 12, 22], ["one", "few", "few", "other", "other", "few"]),
        ("uk", [1, 2, 5, 11, 21, 24], ["one", "few", "other", "other", "one", "few"]),
    ],
)
def test_plural_category_of_the_module_count(language: str, counts: list[int], categories: list[str]) -> None:
    assert [plural_category(language, count) for count in counts] == categories


def test_module_count_label_uses_the_plural_text_of_the_language() -> None:
    t = translator("pl")
    assert module_count_label(1, "pl", t) == "1 moduł"
    assert module_count_label(2, "pl", t) == "2 moduły"
    assert module_count_label(5, "pl", t) == "5 modułów"


@pytest.mark.parametrize(
    ("years", "expected"),
    [(0.0, "0 mo"), (0.04, "0 mo"), (0.5, "6 mo"), (2.0, "2 yr"), (2.5, "2 yr 6 mo"), (11.99, "12 yr"), (1.96, "2 yr")],
)
def test_duration_rounds_to_whole_months_and_carries_into_years(years: float, expected: str) -> None:
    assert duration_text(years, translator("en")) == expected


def test_every_language_formats_the_view_without_missing_texts() -> None:
    for language in ("da", "de", "en", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"):
        result = view(simulation(module_comparison=module_comparison(), solar_comparison=solar_comparison()), language)
        text = repr(result)
        assert "dashboard." not in text and "ui.what_if" not in text, language
        assert not math.isnan(result["summary"]["profit"]["difference"])


def test_summary_shows_the_standby_consumption_and_the_round_trip_loss_used() -> None:
    standby = {"power": 50.0, "kwh": 438.0, "cost": 700.0}
    sim = simulation(standby=standby)
    sim["current_assumptions"] = {**sim["current_assumptions"], "round_trip_loss": 15.0}
    sim["assumptions"] = {**sim["assumptions"], "round_trip_loss": 20.6, "efficiency_curves": True}

    result = view(sim, inputs={"standby_power": 50.0})

    assert result["summary"]["standby"] == standby
    assert result["summary"]["round_trip_loss"] == {
        "current": 15.0, "scenario": 20.6, "current_curves": False, "scenario_curves": True,
    }
    assert result["inputs"] == [{"label": translator("en")("dashboard.what_if_standby_power"), "value": "50"}]

    # without a battery there is no loss
    sim["assumptions"] = {**sim["assumptions"], "battery_size": 0.0}
    assert view(sim)["summary"]["round_trip_loss"] == {
        "current": 15.0, "scenario": None, "current_curves": False, "scenario_curves": False,
    }


def test_summary_scales_the_cycles_to_a_year_for_each_battery() -> None:
    sim = simulation(period={"hours": 4380})  # half a year
    sim["current"] = {**sim["current"], "delivered_house_kwh": 1500.0, "with": {"bill": 900.0, "sold_kwh": 150.0}}
    sim["scenario"] = {**sim["scenario"], "delivered_house_kwh": 3000.0, "with": {"bill": 850.0, "sold_kwh": 0.0}}

    assert view(sim)["summary"]["cycles"] == {
        "days": 182, "partial_year": True,
        "current": {"kwh": 3300, "cycles": 330},  # 10 kWh
        "scenario": {"kwh": 6000, "cycles": 300},  # 20 kWh
    }

    sim["period"] = {"hours": 8760}
    sim["assumptions"] = {**sim["assumptions"], "battery_size": 0.0}
    cycles = view(sim)["summary"]["cycles"]
    assert cycles["partial_year"] is False
    assert cycles["current"] == {"kwh": 1650, "cycles": 165}
    assert cycles["scenario"] is None


def test_the_share_expected_in_practice_scales_what_the_battery_earns_but_not_the_standby_cost() -> None:
    sim = simulation()
    sim["current"] = {**sim["current"], "profit": 100.0, "with": {"bill": 900.0, "standby_cost": 20.0}}
    sim["scenario"] = {**sim["scenario"], "profit": -30.0, "with": {"bill": 850.0, "standby_cost": 20.0}}

    # (100 + 20) * 90 % - 20; a setup that earns nothing (-30 + 20 <= 0) is not made better
    assert view(sim, inputs={"practice_share": 90.0})["summary"]["practice"] == {
        "share": 90.0, "current": 88.0, "scenario": -30.0,
    }
    for inputs in (None, {}, {"practice_share": 0.0}):
        assert view(sim, inputs=inputs)["summary"]["practice"] is None


def test_the_share_expected_in_practice_lengthens_the_whole_battery_payback() -> None:
    sim = simulation(module_comparison=module_comparison())
    perfect = view(sim)["module"]
    expected = view(sim, inputs={"practice_share": 80.0})["module"]

    assert perfect["practice_share"] is None
    assert not any("expected_whole_payback_years" in row for row in perfect["rows"])
    assert expected["practice_share"] == 80.0
    paid = [row for row in expected["rows"] if row["whole_payback_years"] is not None]
    assert paid
    for row in paid:
        assert row["expected_whole_payback_years"] == pytest.approx(row["whole_payback_years"] / 0.8, abs=0.02)
    # the unchanged figures stay
    assert [row["whole_payback_years"] for row in expected["rows"]] == [row["whole_payback_years"] for row in perfect["rows"]]
    assert expected["summary"] == perfect["summary"]


def test_the_payback_expected_in_practice_keeps_the_standby_cost_whole() -> None:
    sim = simulation(
        module_comparison=module_comparison(),
        standby={"power": 50.0, "kwh": 438.0, "cost": 100.0}, period={"hours": 8760},
    )

    rows = view(sim, inputs={"practice_share": 80.0})["module"]["rows"]

    # savings 200, 250 and 270 a year for 2000, 3000 and 4000: 80 % of (saving + 100) - 100 = 140, 180 and 196
    assert [row["expected_whole_payback_years"] for row in rows] == [14.29, 16.67, 20.41]
    assert what_if_view._expected_gain(1000.0, 200.0, 80.0) == 760.0
    assert what_if_view._expected_gain(-300.0, 200.0, 80.0) == -300.0  # earns nothing: never made smaller


def module_comparison_with_wear(rows: list[tuple[float, float]] | None = None) -> dict:
    """module_comparison() with the yearly bill and wear of each setup, as a new simulation stores them."""
    comparison = module_comparison()
    values = rows or [(1000.0, 100.0), (950.0, 120.0), (930.0, 130.0)]
    previous = None
    for row, (bill, wear) in zip(comparison["annual"]["rows"], values):
        row["annual_bill"]["with"] = bill
        row["annual_wear"] = wear
        if previous:
            gain = previous[0] - bill
            saving = gain + wear - previous[1]
            row["marginal_vs_previous"] = {
                "annual_gain": gain, "payback_years": round(1000.0 / gain, 2) if gain > 0 else None,
                "annual_saving_before_wear": saving,
                "payback_before_wear_years": round(1000.0 / saving, 2) if saving > 0 else None,
            }
        previous = (bill, wear)
    return comparison


def test_payback_is_calculated_from_the_saving_before_wear() -> None:
    comparison = module_comparison_with_wear()
    none, current, first, second = payback_series(comparison, comparison["annual"], translator(), "en")

    assert (none["rate"], current["rate"], first["rate"], second["rate"]) == (1200.0, 900.0, 830.0, 800.0)
    assert current["total_years"] == pytest.approx(2000 / 300)
    assert first["years"] == pytest.approx(1000 / 70) and first["total_years"] == pytest.approx(3000 / 370)

    module = view(simulation(module_comparison=comparison), inputs={"practice_share": 80.0})["module"]
    assert module["payback_basis"] == "before_wear" and not module["has_payback_over_lifetime"]
    rows = module["rows"]
    assert (rows[1]["annual_saving"], rows[1]["annual_gain"], rows[1]["payback_years"]) == (70.0, 50.0, 14.29)
    assert (rows[0]["whole_gain"], rows[0]["whole_payback_years"]) == (300.0, 6.67)
    assert rows[0]["expected_whole_payback_years"] == 8.33  # 80 % of the saving before wear
    assert any("do not deduct wear" in sentence for sentence in module["summary"])
    assert not any("lifetime" in sentence for sentence in module["summary"])
    assert any("70.00" in sentence for sentence in module["summary"])


def test_a_payback_longer_than_the_lifetime_of_the_wear_setting_is_flagged() -> None:
    # the current battery: saving 400 before wear, -100 after it. The second module: saving 10, gain -5
    comparison = module_comparison_with_wear([(1300.0, 500.0), (950.0, 120.0), (955.0, 135.0)])
    module = view(simulation(module_comparison=comparison))["module"]
    current, first, second = module["rows"]

    assert (current["whole_payback_years"], current["whole_payback_over_lifetime"]) == (5.0, True)
    assert (second["payback_years"], second["payback_over_lifetime"]) == (100.0, True)
    assert not first["payback_over_lifetime"] and not first["whole_payback_over_lifetime"]
    # it wears far less than the current battery: a gain after wear, but nothing saved before it
    assert (first["annual_gain"], first["annual_saving"], first["payback_years"], first["no_payback"]) == (350.0, -30.0, None, True)
    assert module["has_payback_over_lifetime"]
    assert any("current battery" in sentence and "lifetime" in sentence for sentence in module["summary"])


def test_a_saved_result_without_yearly_wear_keeps_the_payback_after_wear() -> None:
    module = view(simulation(module_comparison=module_comparison()))["module"]
    assert module["payback_basis"] == "after_wear" and not module["has_payback_over_lifetime"]
    assert module["rows"][1]["annual_saving"] is None and module["rows"][1]["payback_years"] == 20.0
    assert not any("wear" in sentence for sentence in module["summary"])
    # one setup without it is enough: the bases are never mixed
    comparison = module_comparison_with_wear()
    del comparison["annual"]["rows"][2]["annual_wear"]
    assert view(simulation(module_comparison=comparison))["module"]["payback_basis"] == "after_wear"


def test_the_summary_warns_when_the_first_extra_module_does_not_cover_its_wear() -> None:
    # the module saves 30 a year before wear and loses 5 after it
    comparison = module_comparison_with_wear([(1000.0, 100.0), (1005.0, 135.0), (990.0, 140.0)])
    module = view(simulation(module_comparison=comparison))["module"]

    assert module["rows"][1]["payback_over_lifetime"]
    warnings = [sentence for sentence in module["summary"] if "lifetime" in sentence]
    assert len(warnings) == 1 and "extra 5.0 kWh" in warnings[0]


@pytest.mark.parametrize(
    "share, standby, years, flagged",
    [
        (100.0, 0.0, 6.67, False),  # as the payback with perfect knowledge
        (30.0, 0.0, 22.22, False),  # the wear shrinks with the share: 60 is still gained after it
        (30.0, 100.0, 100.0, True),  # the standby kept whole: 20 saved before wear, 10 lost after it
        (20.0, 100.0, None, False),  # nothing saved: no payback to compare with a lifetime
    ],
)
def test_the_expected_payback_is_flagged_when_nothing_is_gained_after_wear(share, standby, years, flagged) -> None:
    extra = {"standby": {"power": 50.0, "kwh": 438.0, "cost": standby}, "period": {"hours": 8760}} if standby else {}
    sim = simulation(module_comparison=module_comparison_with_wear(), **extra)
    module = view(sim, inputs={"practice_share": share})["module"]
    current = module["rows"][0]

    assert current["expected_whole_payback_years"] == years
    assert current["expected_payback_over_lifetime"] is flagged and not current["whole_payback_over_lifetime"]
    # with perfect knowledge every setup covers its wear: only the warning of the practice table may show
    assert not module["has_payback_over_lifetime"]
    assert module["has_expected_over_lifetime"] is any(row["expected_payback_over_lifetime"] for row in module["rows"])


def test_the_expected_payback_of_the_modules_uses_the_standby_cost_of_the_scenarios_solar_production() -> None:
    def years(standby: dict) -> float:
        sim = simulation(module_comparison=module_comparison_with_wear(), standby={"power": 50.0, "kwh": 438.0, **standby}, period={"hours": 8760})
        return view(sim, inputs={"practice_share": 30.0})["module"]["rows"][0]["expected_whole_payback_years"]

    assert years({"cost": 0.0, "scenario_cost": 100.0}) == years({"cost": 100.0}) == 100.0


def current_payback(**changes) -> dict:
    result = {
        "battery_size": 10.0, "cost": 2000.0, "annual_gain": 200.0, "annual_wear": 100.0,
        "annual_saving_before_wear": 300.0, "payback_before_wear_years": 6.67, "method": "strict",
        "status_reason": None, "estimated_hours": 0, "warnings": {},
    }
    result.update(changes)
    return result


def payback_view(inputs: dict | None = None, **changes) -> dict:
    return view(simulation(current_payback=current_payback(**changes)), inputs=inputs)["summary"]["current_payback"]


def test_the_payback_of_the_current_battery_on_its_own() -> None:
    result = payback_view()
    assert result["status"] is None and result["capacity"] == "10.0"
    first, wear = result["sentences"]
    assert "2000.00" in first and "300.00" in first and "do not deduct wear" in wear

    # 80 % of 300 saved before wear
    assert any("Expected in practice (80 %)" in sentence for sentence in payback_view({"practice_share": 80.0})["sentences"])
    # more wear than is saved: longer than the lifetime, said once
    sentences = payback_view({"practice_share": 80.0}, annual_gain=-50.0, annual_wear=350.0)["sentences"]
    assert len([sentence for sentence in sentences if "lifetime" in sentence]) == 1


def test_the_current_battery_without_a_saving_or_a_year_has_no_payback() -> None:
    none = payback_view({"practice_share": 80.0}, annual_saving_before_wear=-10.0, payback_before_wear_years=None)
    assert len(none["sentences"]) == 2 and all("nothing is saved" in sentence for sentence in none["sentences"])
    for reason, status in (("missing_sell_price", "missing_sell_price"), ("partial_year", "estimate_unavailable")):
        result = payback_view(annual_saving_before_wear=None, payback_before_wear_years=None, status_reason=reason)
        assert result["status"] == status and result["sentences"] == []
    assert view(simulation())["summary"]["current_payback"] is None


def test_a_current_payback_passing_the_lifetime_only_in_practice_says_so() -> None:
    sim = simulation(
        current_payback=current_payback(), standby={"power": 50.0, "kwh": 438.0, "cost": 100.0}, period={"hours": 8760}
    )
    sentences = view(sim, inputs={"practice_share": 30.0})["summary"]["current_payback"]["sentences"]

    warnings = [sentence for sentence in sentences if "lifetime" in sentence]
    assert len(warnings) == 1 and warnings[0].startswith("\u26a0\ufe0f In practice")


def test_the_oldest_saved_results_without_a_yearly_estimate_ask_for_a_new_run_too() -> None:
    module = view(simulation(module_comparison=module_comparison(annual=None)))["module"]

    assert module["rows"][1]["payback_years"] == 16.67  # the payback after wear of the old result
    assert module["payback_basis"] == "after_wear" and not module["has_payback_over_lifetime"]


def solar_comparison(**changes) -> dict:
    """100, 125 and 150 %: the first step saves 400 a year for 4000, the second nothing."""
    def gains(gain, years) -> dict:
        return {"annual_gain": gain, "payback_years": years}

    result = {
        "battery_size": 20.0, "step": 25.0, "price": 4000.0, "count": 2,
        "annual": {
            "method": "estimated", "status_reason": None, "provenance": {"estimated_hours": 100},
            "rows": [
                {"module_count": 0, "cumulative_vs_baseline": gains(0.0, None), "marginal_vs_previous": gains(None, None)},
                {"module_count": 1, "cumulative_vs_baseline": gains(400.0, 10.0), "marginal_vs_previous": gains(400.0, 10.0)},
                {"module_count": 2, "cumulative_vs_baseline": gains(400.0, 20.0), "marginal_vs_previous": gains(0.0, None)},
            ],
        },
        "warnings": {"dst_replay_resets": 2},
        "rows": [
            {"steps": 0, "solar_production": 100.0, "bill": 850.0, "saved": 0.0, "months": {key: 0.0 for key in MONTHS}},
            {"steps": 1, "solar_production": 125.0, "bill": 725.0, "saved": 125.0, "months": dict(zip(MONTHS, [5.0, 10.0, 45.0, 65.0]))},
            {"steps": 2, "solar_production": 150.0, "bill": 725.0, "saved": 125.0, "months": dict(zip(MONTHS, [5.0, 10.0, 45.0, 65.0]))},
        ],
    }
    result.update(changes)
    return result


def test_the_solar_comparison_shows_the_step_alone_and_all_steps() -> None:
    solar = view(simulation(solar_comparison=solar_comparison()))["solar"]
    today, first, second = solar["rows"]
    # the current solar panels are the baseline: no saving, price or payback of their own
    assert today["bill"] == 850.0 and {value for key, value in today.items() if key not in ("solar_production", "bill")} == {None, False}
    assert (first["saved"], first["step_gain"], first["step_payback_years"]) == (125.0, 400.0, 10.0)
    assert (first["total_cost"], first["total_gain"], first["total_payback_years"]) == (4000.0, 400.0, 10.0)
    assert (second["step_gain"], second["step_payback_years"], second["step_no_payback"]) == (0.0, None, True)
    assert (second["total_cost"], second["total_payback_years"], second["total_no_payback"]) == (8000.0, 20.0, False)
    assert solar["has_no_payback"] and solar["status"] is None and solar["estimated_hours"] == 100
    assert [item["label"] for item in solar["monthly"]] == ["125 %", "150 %"] and solar["monthly"][0]["months"]["2026-04"] == 65.0
    assert "[[1,0.0],[2,125.0],[3,125.0]]" in solar["chart"]["series"][0]["data_generator"]


def test_the_solar_chart_is_coloured_by_what_each_step_saves() -> None:
    def chart(*saved) -> dict:
        rows = [
            {"steps": index, "solar_production": 100.0 + 25 * index, "bill": 850.0, "saved": value, "months": None}
            for index, value in enumerate(saved)
        ]
        return view(simulation(solar_comparison=solar_comparison(rows=rows)))["solar"]["chart"]

    # the steps save 100, 60 and 20: green, in between and red
    colored = chart(0.0, 100.0, 160.0, 180.0)
    stops = colored["apex_config"]["fill"]["gradient"]["colorStops"][0]
    assert colored["gradient"] and [stop["color"] for stop in stops[::2]] == [gradient_color(ratio) for ratio in (1.0, 0.5, 0.0)]
    # equal steps (also when they only differ by less than the rounding), one step and an unknown saving have no colours
    for saved in ((0.0, 100.0, 200.0), (0.0, 100.001, 200.0), (0.0, 100.0), (0.0, 100.0, None, 300.0)):
        plain = chart(*saved)
        assert plain["gradient"] is False and "fill" not in plain["apex_config"]


def test_the_solar_comparison_without_a_price_or_a_year_has_no_payback() -> None:
    # a price of 0 is not entered: never a payback of 0 years
    solar = view(simulation(solar_comparison=solar_comparison(price=0.0)))["solar"]
    assert solar["step_price"] is None and not solar["has_no_payback"] and solar["rows"][1]["step_gain"] == 400.0
    assert all(row[key] is None for row in solar["rows"] for key in ("total_cost", "step_payback_years", "total_payback_years"))

    unavailable = {"method": "unavailable", "status_reason": "missing_sell_price", "rows": []}
    solar = view(simulation(solar_comparison=solar_comparison(annual=unavailable)))["solar"]
    assert solar["status"] == "missing_sell_price" and solar["rows"][1]["saved"] == 125.0 and solar["rows"][1]["total_cost"] == 4000.0
    assert all(row[key] is None for row in solar["rows"] for key in ("step_gain", "total_gain", "total_payback_years"))
    partial = {"method": "unavailable", "status_reason": "partial_year", "rows": []}
    assert view(simulation(solar_comparison=solar_comparison(annual=partial)))["solar"]["status"] == "estimate_unavailable"
    assert view(simulation())["solar"] is None
