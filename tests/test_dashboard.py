"""The generated dashboard: the layout, the settings, the analysis and the charts."""
from __future__ import annotations

import re

import pytest
import yaml

from homeassistant.core import HomeAssistant

from custom_components.battmind.const import (
    LANGUAGES,
    NUMBER_SETTINGS,
    SELECT_SETTINGS,
    SWITCH_SETTINGS,
    TEXT_SETTINGS,
    TIME_SETTINGS,
    build_config,
)
from custom_components.battmind.management.dashboard_build import TEMPLATE, render_dashboard, template_text
from custom_components.battmind.utils.formatting import format_analysis_help_text, format_help_text, load_texts

from .dashboard_helpers import SOLAR_FORECAST, _entities_by_heading, _weekday_forecast, rendered, walk
from .engine_helpers import OPTIONS


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_analysis_sections_are_grouped_under_full_width_headings(language: str) -> None:
    """One analysis view: results, the plan, forecasts, the battery, then the history. A group heading is a span 4 title."""
    texts = load_texts(language)
    analysis = next(view for view in yaml.safe_load(rendered(language))["views"] if view["path"] == "analysis")
    assert "dense_section_placement" not in analysis  # dense placement could pull a section above its group heading
    groups: list[tuple[str, list[str]]] = []
    for section in analysis["sections"]:
        cards = section["cards"]
        if len(cards) == 1 and cards[0]["type"] in ("heading", "custom:battmind-heading-card") and cards[0].get("heading_style") == "title":
            assert section["column_span"] == 4
            groups.append((cards[0]["heading"], []))
            continue
        headings = [card["heading"] for card in cards if card["type"] in ("heading", "custom:battmind-heading-card")]  # a section can hold several
        assert headings
        if headings == [texts["dashboard.section_history"]]:
            groups.append(("history", []))  # the History has its own heading and ends the last group
        else:
            groups[-1][1].extend(headings)
    expected = [
        ("group_results", ["section_month_bill", "section_economy", "section_rules", "section_score", "section_self_use", "section_cycles", "section_sufficiency"]),
        ("group_plan", ["section_planned", "section_expensive"]),
        ("group_forecasts", ["section_forecast", "consumption_forecast", "section_solar_forecast", "section_price_forecast"]),
        ("group_battery", ["section_loss", "section_efficiency_curve"]),
    ]
    assert groups == [(texts[f"dashboard.{group}"], [texts[f"dashboard.{key}"] for key in keys]) for group, keys in expected] + [("history", [])]


def test_the_analysis_page_has_the_layout_for_a_pc_screen() -> None:
    """The layout the user made: rules and score share a column; the two history graphs are side by side."""
    view = yaml.safe_load(template_text())
    analysis = next(item for item in (view["views"] if isinstance(view, dict) else view) if item["path"] == "analysis")
    layout = [
        (part.get("column_span", 1), [card["heading"].strip("@").removeprefix("section_") for card in part["cards"] if card["type"] in ("heading", "custom:battmind-heading-card")])
        for part in analysis["sections"]
    ]
    assert layout == [
        (4, ["group_results"]),
        (4, ["month_bill"]),
        (3, ["economy"]),
        (1, ["rules", "score"]),
        (4, ["savings_total"]),
        (4, ["self_use"]),
        (2, ["cycles"]),
        (2, ["sufficiency"]),
        (4, ["group_plan"]),
        (3, ["planned"]),
        (1, ["expensive"]),
        (4, ["group_forecasts"]),
        (2, ["forecast"]),
        (2, ["consumption_forecast"]),
        (2, ["solar_forecast"]),
        (2, ["price_forecast"]),
        (4, ["group_battery"]),
        (2, ["loss"]),
        (2, ["efficiency_curve"]),
        (4, ["history"]),
    ]
    graphs = [card["grid_options"] for card in analysis["sections"][-1]["cards"] if card["type"] == "custom:battmind-chart-card"]
    assert graphs == [{"columns": 24, "rows": "auto"}, {"columns": 24}]  # 24 of the section's 48 columns each


@pytest.mark.parametrize(("partial", "estimated"), [(False, False), (True, False), (False, True)])
def test_the_table_of_solar_and_battery_ends_with_a_total_row(partial: bool, estimated: bool) -> None:
    """The total is a row of the same table (no blank line before it) and is marked when one of its months is."""
    from types import SimpleNamespace

    import jinja2

    keys = ("bill_without_all", "bill_solar_only", "bill_actual", "saved_solar", "saved_battery", "saved_total")
    plain = {"savings_partial": False, "savings_estimated": False}
    months = [
        {"label": "Jan", **dict(zip(keys, (10.0, 6.0, 5.0, 4.0, 1.0, 5.0))), **plain, "savings_partial": partial},
        {"label": "Feb", **dict(zip(keys, (20.0, 13.0, 11.0, 7.0, 2.0, 9.0))), **plain, "savings_estimated": estimated},
    ]
    total = {**{key: sum(month[key] for month in months) for key in keys}, "savings_estimated": estimated}
    states = SimpleNamespace(sensor=SimpleNamespace(battmind_analysis=SimpleNamespace(attributes={"months": months, "total": total})))
    view = yaml.safe_load(template_text())
    analysis = next(item for item in (view["views"] if isinstance(view, dict) else view) if item["path"] == "analysis")
    content = next(card["content"] for part in analysis["sections"] for card in part["cards"] if "bill_without_all" in card.get("content", ""))
    lines = jinja2.Environment().from_string(content).render(states=states).splitlines()
    first = next(index for index, line in enumerate(lines) if line.startswith("|"))
    table = lines[first:first + 5]
    assert [line.split("|")[1].strip(" *\\") for line in table[2:]] == ["Feb", "Jan", "@@total@@"]
    about = "≈" if estimated else ""
    figures = " | ".join(f"**{about}{total[key]}**" for key in keys)
    assert table[-1] == f"| **@@total@@**{' ' + chr(92) + '*' if partial else ''} | {figures} |"
    assert not "".join(lines[first + 5:first + 6]).strip()  # and the notes below are not part of the table


@pytest.mark.parametrize(("days", "span"), [(3, "2.5d"), (2, "1.5d"), (7, "6.5d")])
def test_chart_span_follows_days_to_predict(days: int, span: str) -> None:
    content = yaml.safe_load(render_dashboard(build_config({**OPTIONS, "days_to_predict": days}), "battmind"))
    # the analysis charts show fixed periods (months / the last 31 days)
    spans = [
        value for node in walk(content) for key, value in node.items()
        if key in ("graph_span", "selection_span") and "d" in str(value) and value not in ("400d", "31d", "6d", "8d")
        and not str(value).startswith("${")  # the what-if charts follow their result
    ]
    assert len(spans) == 4 and set(spans) == {span}


def test_every_setting_is_on_the_settings_view() -> None:
    """With a solar forecast: without one the caution with it is left out (test_the_caution_with_the_solar_forecast_...)."""
    settings_view = yaml.safe_load(render_dashboard(build_config({**OPTIONS, **SOLAR_FORECAST, "language": "en"}), "battmind"))["views"][1]
    entities = {node["entity"] for node in walk(settings_view) if isinstance(node.get("entity"), str)}
    for platform, keys in (("switch", SWITCH_SETTINGS), ("number", NUMBER_SETTINGS), ("select", SELECT_SETTINGS), ("text", TEXT_SETTINGS), ("time", TIME_SETTINGS)):
        for key in keys:
            assert f"{platform}.battmind_{key}" in entities, key


def test_settings_read_more_covers_the_displayed_rules() -> None:
    settings_view = yaml.safe_load(rendered("da"))["views"][1]
    help_texts = [node["content"] for node in walk(settings_view) if node.get("type") in ("markdown", "custom:battmind-markdown-card")]
    profit_help = next(text for text in help_texts if "Min. profit per kWh" in text)
    charging_help = next(text for text in help_texts if "Billigste timer" in text)

    assert "Reserve til huset" in profit_help
    assert "***Reserve til huset***\n" in profit_help
    assert "Billige prisperioder" in charging_help
    assert "***Billigste timer***\n" in charging_help
    assert "***Billige prisperioder***\n" in charging_help
    assert "Stigning for billige prisperioder" in charging_help
    assert "Stigning for billigste pris" in charging_help


def test_read_more_text_uses_spaced_bold_italic_labels() -> None:
    assert format_help_text(
        "Group overview.\n* **First entity**: First explanation.\n  * **Nested entity**: Nested explanation.\n* **Second entity**: Second explanation."
    ) == (
        "Group overview.\n\n"
        "***First entity***\nFirst explanation.\n\n"
        "***Nested entity***\nNested explanation.\n\n"
        "***Second entity***\nSecond explanation."
    )
    assert format_help_text("Overview. **First metric**: one. **Second metric**: two.") == (
        "Overview.\n\n***First metric***\none.\n\n***Second metric***\ntwo."
    )
    assert format_analysis_help_text(
        "Summary. **First metric**: first detail. Second detail. Use e.g. Carnot."
    ) == (
        "Summary.\n***First metric***\nfirst detail.\nSecond detail.\nUse e.g. Carnot."
    )
    assert format_analysis_help_text("Minimum target level: next line. Following sentence.") == (
        "Minimum target level:\nNext line.\nFollowing sentence."
    )
    # only the first letter after a colon or semicolon is raised; the rest keeps its case
    assert format_analysis_help_text("Sparet i alt: Gennemsnit af Månedens Priser.") == "Sparet i alt:\nGennemsnit af Månedens Priser."
    # the score text names its columns with the labels of the table, in every language
    for language in LANGUAGES:
        score = load_texts(language)
        assert f"**{score['dashboard.saved']}**" in score["dashboard.score_explain"], language
        assert f"**{score['dashboard.possible']}**" in format_analysis_help_text(score["dashboard.score_explain"]), language
    # Polish and Ukrainian abbreviations in a bold label do not split the label over two lines
    assert "Śr. kWh/godz." in format_analysis_help_text("Pierwsze zdanie. **Śr. kWh/godz.** to zużycie.")
    assert "Сер. кВт·год/год" in format_analysis_help_text("Перше речення. **Сер. кВт·год/год** — споживання.")
    assert load_texts("da")["dashboard.rules_explain"].startswith("Ladning pr. regel:")
    # the abbreviated "estimated gain" label of the rules table stays in one piece in every language
    labels = {
        "da": "anslået gevinst", "de": "gesch. Gewinn", "en": "est. gain", "pl": "szac. zysk", "uk": "оцін. виграш",
        "nl": "geschatte winst", "sv": "uppskattad vinst", "nb": "anslått gevinst", "fr": "gain estimé", "fi": "arvioitu hyöty", "es": "ganancia est.", "it": "guadagno stimato",
    }
    for language, label in labels.items():
        rules = format_analysis_help_text(load_texts(language)["dashboard.rules_explain"])
        assert f"**{label}** =" in rules, language
        assert len(rules.splitlines()) == 6, (language, rules)
    assert "***Ladet (☀️)***\n" in load_texts("da")["dashboard.economy_explain"]


def test_analysis_sections_include_controls_for_their_graphs() -> None:
    dashboard = yaml.safe_load(rendered("da"))
    sections = dashboard["views"][2]["sections"]
    texts = load_texts("da")

    def section_entities(title: str) -> set[str]:
        section = next(
            section
            for section in sections
            if any(card.get("heading") == title for card in walk(section))
        )
        return {node["entity"] for node in walk(section) if isinstance(node.get("entity"), str)}

    assert section_entities(texts["dashboard.section_rules"]) == set()
    assert "switch.battmind_enhance_battery_efficiency" in section_entities(texts["dashboard.section_efficiency_curve"])
    assert "switch.battmind_learn_battery_capacity" in section_entities(texts["dashboard.section_efficiency_curve"])  # (also its off notice)
    assert "select.battmind_forecast_type" in section_entities(texts["dashboard.section_forecast"])
    assert "switch.battmind_auto_forecast_type" in section_entities(texts["dashboard.section_forecast"])
    assert "switch.battmind_price_forecast_correction" in section_entities(texts["dashboard.section_price_forecast"])


def _price_charts(**options) -> list[str]:
    content = yaml.safe_load(render_dashboard(build_config({**OPTIONS, **options}), "battmind"))
    # (the series of a what-if chart is a template string, those charts have no price axis)
    return [
        node["series"][0]["entity"] for node in walk(content)
        if node.get("type") == "custom:battmind-chart-card" and isinstance(node.get("series"), list)
        and node["series"][0].get("yaxis_id") == "price"
    ]


def test_one_price_chart_stromligning_preferred() -> None:
    assert _price_charts() == ["sensor.price"]
    assert _price_charts(stromligning_buy_current_price="sensor.sl_price") == ["sensor.sl_price"]


def test_no_price_chart_takes_the_sell_fee_off_again() -> None:
    """The chart draws the plan's sell price (price_chart of the plan entity), which has the sell fee off already."""
    text = (TEMPLATE.parent / "price_chart.yaml").read_text(encoding="utf-8")
    assert "sell_fee_value" not in text and "sellFee" not in text


def test_every_chart_has_only_the_tooltip_options_the_card_reads() -> None:
    """The card reads tooltip.enabledOnSeries and the x format; the other tooltip options of ApexCharts are not written."""
    content = yaml.safe_load(rendered("en"))
    charts = [node for node in walk(content) if node.get("type") == "custom:battmind-chart-card"]
    assert charts
    for chart in charts:
        if "apex_config" not in chart:
            continue
        if isinstance(chart["apex_config"], str):
            # the options come from the what-if result (engine/whatif/charts.py, tested in test_what_if_charts.py)
            assert chart["apex_config"].startswith("${vars.")
            continue
        tooltip = chart["apex_config"].get("tooltip") or {}
        assert set(tooltip) <= {"enabledOnSeries", "x"}, tooltip
        assert set(tooltip.get("x") or {}) <= {"format", "formatter"}, tooltip


def test_overview_plan_chart_series_share_the_battery_flow_hours() -> None:
    overview = yaml.safe_load(rendered("en"))["views"][0]
    chart = next(node for node in walk(overview) if node.get("type") == "custom:battmind-chart-card" and len(node.get("series", [])) == 5)
    assert "enabledOnSeries" not in chart["apex_config"]["tooltip"]
    assert chart["apex_config"]["tooltip"]["x"]["format"] == "ddd dd/MM HH:mm"  # the options the card reads
    for series in chart["series"]:
        generator = series["data_generator"]
        assert "const flow = entity.attributes.battery_level_flow || [];" in generator
        assert "return flow.map(p =>" in generator
    assert all(series.get("curve") == "stepline" for series in chart["series"][1:])
    assert [series["color"] for series in chart["series"]] == ["#4CAF50", "#2196F3", "#FF9800", "#FDD835", "#F44336"]
    assert chart["series"][0]["curve"] == "straight"
    assert chart["series"][0]["opacity"] == 0.25
    assert chart["series"][1]["opacity"] == 0.6
    assert [series.get("show", {}).get("hidden_by_default", False) for series in chart["series"]] == [False, False, False, True, False]


def test_price_overview_shows_the_battery_plan() -> None:
    for options in ({}, {"stromligning_buy_current_price": "sensor.sl_price"}):
        content = yaml.safe_load(render_dashboard(build_config({**OPTIONS, **options, "language": "en"}), "battmind"))
        chart = next(
            node for node in walk(content)
            if node.get("type") == "custom:battmind-chart-card" and node.get("series", [{}])[0].get("yaxis_id") == "price"
        )
        actions = [series for series in chart["series"] if series.get("yaxis_id") == "state"]
        assert chart["apex_config"]["stroke"]["curve"] == "stepline"  # the bands are hour blocks
        assert [series["name"] for series in actions] == ["Charge", "Force discharge"]
        assert all(series["type"] == "area" and series["curve"] == "stepline" for series in actions)
        assert all("_timestamps" in series["data_generator"] and "group_by" not in series for series in actions)
        assert all(not series.get("show", {}).get("hidden_by_default", False) for series in actions)
        assert chart["apex_config"]["tooltip"]["enabledOnSeries"] == [0, 1, 2, 4, 5]
        for index in (0, 1, 2, 4, 5):
            generator = chart["series"][index]["data_generator"]
            assert "const times = [...new Set(" in generator
            assert "return times.map(time =>" in generator


def test_overview_does_not_show_raw_powerwall_action_card() -> None:
    overview = yaml.safe_load(rendered("en"))["views"][0]
    assert not any(node.get("entity") == "sensor.battmind_powerwall_action" for node in walk(overview) if "data_generator" not in node)
    assert "sensor.battmind_current_charging_rule" not in yaml.safe_dump(overview)  # its card is gone, the status card is in its place


def test_the_price_chart_plan_series_sit_on_a_hidden_on_off_axis() -> None:
    """The charge and force-discharge bands are on a hidden 0..1 axis: the card shows them as on or off, as hour blocks."""
    content = yaml.safe_load(render_dashboard(build_config({**OPTIONS, "language": "en"}), "battmind"))
    chart = next(
        node for node in walk(content)
        if node.get("type") == "custom:battmind-chart-card" and node.get("series", [{}])[0].get("yaxis_id") == "price"
    )
    assert [axis for axis in chart["yaxis"] if axis["id"] == "state"] == [{"id": "state", "min": 0, "max": 1, "show": False}]
    bands = [series for series in chart["series"] if series.get("yaxis_id") == "state"]
    assert [series["name"] for series in bands] == ["Charge", "Force discharge"]
    assert all(series["type"] == "area" for series in bands)
    assert chart["apex_config"]["stroke"]["curve"] == "stepline"


def test_price_forecast_chart_series_share_the_same_hours() -> None:
    content = yaml.safe_load(rendered("en"))
    chart = next(node for node in walk(content) if node.get("type") == "custom:battmind-chart-card" and node.get("graph_span") == "6d")
    assert chart["span"] == {"start": "day", "offset": "-2d"}
    assert len(chart["series"]) == 9
    for series in chart["series"]:
        generator = series["data_generator"]
        assert "const hours = ((entity.attributes.price_forecast || {}).hours || []);" in generator
        assert "return hours.map(h =>" in generator
        assert ".filter(" not in generator


def test_price_forecast_analysis_matches_the_cjp_dashboard() -> None:
    content = yaml.safe_load(rendered("en"))
    cards = [
        node for node in walk(content)
        if node.get("type") in ("markdown", "custom:battmind-markdown-card") and "| Days ahead |" in node.get("content", "")
    ]
    assert len(cards) == 1
    table = cards[0]["content"]
    assert "| Days ahead | days | Error 7 days | Error 30 days | Bias | Worst hour | Cheapest found | Correction |" in table
    assert "Most expensive found" not in table
    assert "first figures tomorrow at 13:00" in table


def test_efficiency_curve_chart_keeps_points_inside_its_time_window() -> None:
    content = yaml.safe_load(rendered("en"))
    chart = next(
        node for node in walk(content)
        if node.get("type") == "custom:battmind-chart-card"
        and node.get("header", {}).get("title") == "Efficiency by power"
    )
    assert chart["graph_span"] == "24h"
    assert chart["span"] == {"end": "minute"}
    # the curves BattMind uses, and dashed every measured power step
    assert [series["name"] for series in chart["series"]] == ["Charging", "Discharging", "Charging, measured", "Discharging, measured"]
    assert [series.get("stroke_dash") for series in chart["series"]] == [None, None, 5, 5]
    # the power axis ends at efficiency_curves.max_power (W, 10 kW without it): the template card puts it into the axis
    # labels and the generators, so the axis and the points agree
    template = next(
        node for node in walk(content)
        if node.get("type") == "custom:battmind-template-card" and node.get("card") is chart
    )
    assert template["entities"] == ["sensor.battmind_analysis"]
    assert "efficiency_curves || {}).max_power" in template["variables"]["w"]
    assert "w > 0 ? w : 10000" in template["variables"]["w"]
    formatters = [chart["apex_config"]["xaxis"]["labels"]["formatter"], chart["apex_config"]["tooltip"]["x"]["formatter"]]
    assert "function(value, timestamp)" in formatters[0]
    for formatter in formatters:
        assert "(${vars.w} / 1000 * (1 + (timestamp - Date.now()) / 86400000)).toFixed(1) + ' kW'" in formatter
        # the template card resolves every ${...}: a JavaScript template string would be evaluated there
        assert "`" not in formatter
    for series in chart["series"]:
        generator = series["data_generator"]
        assert "const range = end.getTime() - start.getTime();" in generator
        assert "start.getTime() + (p.power / ${vars.w}) * range" in generator
        assert "entity.attributes.efficiency_curves" in generator
    assert ".measured || {}).charging" in chart["series"][2]["data_generator"]


def test_efficiency_status_table_follows_the_published_sources() -> None:
    content = yaml.safe_load(rendered("en"))
    table = next(
        node["content"] for node in walk(content)
        if node.get("type") in ("markdown", "custom:battmind-markdown-card") and "efficiency_curves" in str(node.get("content", ""))
    )
    assert "| | Curve used | | |" in table
    assert "configured{% elif source == 'measured' %}measured{% else %}none yet: round-trip loss" in table
    assert "power steps in use" in table and "kWh measured" in table
    assert "@@" not in table

def test_solar_forecast_chart_series_share_the_same_days() -> None:
    content = yaml.safe_load(rendered("en"))
    chart = next(
        node for node in walk(content)
        if node.get("type") == "custom:battmind-chart-card"
        and node.get("series", [{}])[0].get("type") == "column"
        and "entity.attributes.plans" in node.get("series", [{}])[0].get("data_generator", "")
    )
    assert len(chart["series"]) == 2
    for series in chart["series"]:
        generator = series["data_generator"]
        assert "const days = entity.attributes.plans || [];" in generator
        assert "return days.map(d =>" in generator
        assert ".filter(" not in generator


def test_consumption_forecast_is_aligned_and_visually_distinguishes_totals() -> None:
    content = yaml.safe_load(rendered("en"))
    chart = next(
        node for node in walk(content)
        if node.get("type") == "custom:battmind-chart-card" and node.get("header", {}).get("title") == "Consumption forecast"
    )
    assert len(chart["series"]) == 7
    # one dash per series, in their order: the last is the all-days curve
    assert chart["apex_config"]["stroke"]["dashArray"] == [0, 0, 0, 6, 6, 6, 3]
    assert chart["apex_config"]["legend"]["position"] == "bottom"
    assert [series["name"] for series in chart["series"][3:]] == ["Total Avg", "Total EMA", "Total Trend", "All days (type in use)"]
    for series in chart["series"][:6]:
        generator = series["data_generator"]
        assert "const keys = [...new Set([" in generator
        assert "return keys.map(ts =>" in generator
    all_days = chart["series"][6]
    assert "hour_cost_prediction_all_days" in all_days["data_generator"] and "yaxis_id" not in all_days


def test_forecast_accuracy_by_weekday_has_a_table_and_a_chart_monday_first() -> None:
    content = yaml.safe_load(rendered("en"))
    chart = next(
        node for node in walk(content)
        if node.get("type") == "custom:battmind-chart-card" and node.get("header", {}).get("title") == "Average error per hour by weekday"
    )
    assert chart["graph_span"] == "8d" and chart["span"] == {"end": "day"}
    assert [series["name"] for series in chart["series"]] == ["EMA", "Trend", "Average"]
    for series, kind in zip(chart["series"], ("ema", "trend", "average")):
        generator = series["data_generator"]
        assert f".filter(d => d.{kind}).map(d =>" in generator and f"d.{kind}.mae]" in generator
        assert "day.setDate(day.getDate() - 6 + d.weekday)" in generator
    names = "['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']"
    assert names in chart["apex_config"]["xaxis"]["labels"]["formatter"] and names in chart["apex_config"]["tooltip"]["x"]["formatter"]
    # the labels count from the chart's own start (the points too), a tick a day
    for formatter in (chart["apex_config"]["xaxis"]["labels"]["formatter"], chart["apex_config"]["tooltip"]["x"]["formatter"]):
        assert "opts.w.globals.minX" in formatter
    assert chart["apex_config"]["xaxis"]["tickAmount"] == 8
    markdown = next(node["content"] for node in walk(content) if "f.weekdays" in str(node.get("content", "")))
    assert "['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']" in markdown
    assert "| Weekday | days |" in markdown and "|:---|---:|---:|---:|---:|---:|" in markdown


def _weekday_rows(out: str) -> list[str]:
    """The 7 rows of the weekday table: after the intro that names its 56 days."""
    lines = out.splitlines()
    intro = next(number for number, line in enumerate(lines) if " 56 " in line)
    start = next(number for number in range(intro, len(lines)) if lines[number].startswith("|:---|"))
    return lines[start + 1:start + 8]


async def test_forecast_accuracy_by_weekday_renders_in_every_language(hass: HomeAssistant) -> None:
    """The weekday table renders in every language, Monday first, a weekday without a recorded forecast as dashes; it is
    shown also when the last 30 days have no recorded forecast."""
    from homeassistant.helpers.template import Template  # noqa: PLC0415

    for language in LANGUAGES:
        content = next(node["content"] for node in walk(yaml.safe_load(rendered(language))) if "f.weekdays" in str(node.get("content", "")))
        sensor = re.search(r"states\.(sensor\.\w+)\.attributes\.forecast", content).group(1)
        texts = {key.removeprefix("dashboard."): value for key, value in load_texts(language).items() if key.startswith("dashboard.")}
        hass.states.async_set(sensor, "0", {"forecast": _weekday_forecast()})
        out = Template(content, hass).async_render(parse_result=False)
        assert "@@" not in out, language
        rows = _weekday_rows(out)
        assert [row.split(" | ")[0] for row in rows] == ["| " + texts[day] for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")], language
        assert rows[0] == f"| {texts['monday']} | 8 | 0.5 | ⭐ 0.1 | 0.2 | 0.3 |", language
        assert rows[2] == f"| {texts['wednesday']} | 0 | – | – | – | – |", language
        hass.states.async_set(sensor, "0", {"forecast": {**_weekday_forecast(), "last_7": None, "last_30": None}})
        out = Template(content, hass).async_render(parse_result=False)
        assert len(_weekday_rows(out)) == 7 and texts["forecast_type"] not in out, language
        # no recorded forecast at all (every weekday 0 days): the info line, no empty weekday table
        empty = {**_weekday_forecast(), "last_7": None, "last_30": None, "weekdays": [{"weekday": day, "days": 0} for day in range(7)]}
        hass.states.async_set(sensor, "0", {"forecast": empty})
        out = Template(content, hass).async_render(parse_result=False)
        assert texts["no_data_yet"] in out and texts["weekday"] not in out, language


async def test_the_forecast_accuracy_shows_the_correction_factor_of_the_plan(hass: HomeAssistant) -> None:
    """The factor the plan multiplies the forecast by, in every language, also before any forecast error is recorded; no line without it."""
    from homeassistant.helpers.template import Template  # noqa: PLC0415

    for language in LANGUAGES:
        content = next(node["content"] for node in walk(yaml.safe_load(rendered(language))) if "f.weekdays" in str(node.get("content", "")))
        texts = load_texts(language)
        label = texts["dashboard.forecast_correction"]
        assert f"**{label.split(' (')[0]}**" in texts["dashboard.forecast_explain"], language
        for forecast in (_weekday_forecast(), {}):
            hass.states.async_set("sensor.battmind_analysis", "0", {"forecast": forecast})
            for factor, shown in ((1.084, "**1.08** (+8 %)"), (0.5, "**0.50** (-50 %)"), (1.0, "**1.00** (+0 %)")):
                hass.states.async_set("sensor.battmind_powerwall_action", "x", {"hour_cost_prediction_correction_factor": factor})
                lines = Template(content, hass).async_render(parse_result=False).splitlines()
                line = lines.index(f"🎚️ {label}: {shown}")
                assert not lines[line + 1].strip(), language  # its own paragraph, the table or notice below still renders
            hass.states.async_set("sensor.battmind_powerwall_action", "x", {})
            assert label not in Template(content, hass).async_render(parse_result=False), language


def _settings_groups(**options) -> list[tuple[str, list[str]]]:
    """The group headings of the settings view in order, each with the headings of its sections."""
    view = yaml.safe_load(render_dashboard(build_config({**OPTIONS, "language": "en", **options}), "battmind"))["views"][1]
    assert view["path"] == "settings"
    assert "dense_section_placement" not in view  # dense placement pulls a section into a gap above its group heading
    groups: list[tuple[str, list[str]]] = []
    for section in view["sections"]:
        headings = [card for card in section["cards"] if card["type"] in ("heading", "custom:battmind-heading-card")]
        if section.get("column_span") == 4 and len(section["cards"]) == 1 and headings[0].get("heading_style") == "title":
            groups.append((headings[0]["heading"], []))
        else:
            groups[-1][1].append(headings[0]["heading"])
            assert len(headings) == 1, "one topic in each section"
    return groups


def test_settings_view_is_in_groups_that_belong_together() -> None:
    """Like the analysis: a full-width heading for each group, one section for each topic beneath it, the most important first."""
    groups = dict(_settings_groups())
    assert list(groups) == ["Rules", "Plan settings", "Checks and help"]
    assert groups["Rules"] == ["Profit requirements (all rules)", "Charging: cheapest hours", "Charging: other rules", "Charging: full charge", "Charging: battery level target", "Charging: quiet hours", "Charging: choose an hour", "Discharging", "Selling", "Export stop", "Solar"]
    # (the storm warning follows Battery when one is chosen; the values for other consumers are last: they are not part of the plan)
    assert groups["Plan settings"] == ["Control", "Extra consumption", "Holiday mode", "Forecasts", "Battery", "Power for other consumers", "Start an appliance now or wait", "Expected electricity bill this month"]
    assert groups["Checks and help"][0] == "Test my automation" and groups["Checks and help"][-1] == "Problem or error?"
    view = yaml.safe_load(rendered("en"))["views"][1]
    shown = _entities_by_heading(view)
    assert shown["Forecasts"] == {"forecast_type", "auto_forecast_type", "price_forecast_correction", "solar_forecast_correction"}
    assert shown["Control"] == {"optimizer_control"}
    assert shown["Extra consumption"] == {
        "extra_consumption_kw", "extra_consumption_percent", "extra_consumption_start", "extra_consumption_end",
        "extra_consumption_reset", "extra_consumption",
    }
    assert shown["Battery"] == {"enhance_battery_efficiency", "learn_charge_taper", "learn_discharge_taper", "learn_battery_capacity", "standby_drain_in_plan"}
    assert shown["Power for other consumers"] == {
        "price_hours_per_day", "cheap_now", "expensive_now", "price_now", "surplus_battery_first", "flexible_surplus",
    }
    assert shown["Start an appliance now or wait"] == {"appliance_advice", "appliance_run_hours", "appliance_energy", "appliance_within_hours"}
    assert shown["Expected electricity bill this month"] == {"month_fixed_cost"}
    bill = next(section for section in view["sections"] if section["cards"][0].get("heading") == "Expected electricity bill this month")
    figure = bill["cards"][-1]["content"]  # the estimate with its range, never as a bare number
    assert "sensor.battmind_month_bill" in figure and "a.low" in figure and "a.high" in figure and "The range is wider than the amount" in figure
    assert shown["Export stop"] == {"export_stop_enabled", "export_stop_threshold", "export_stop"}
    assert shown["Solar"] == {"solar_charging", "optimize_solar_charging"}
    assert shown["Charging: full charge"] == {"full_charge_recommended", "last_full_charge"}
    assert shown["Charging: battery level target"] == {"level_target", "level_target_percent", "level_target_time"}
    assert shown["Charging: quiet hours"] == {"quiet_hours", "quiet_hours_start", "quiet_hours_end", "quiet_hours_charge_when_needed"}
    assert shown["Charging: choose an hour"] == {"chosen_hour", "chosen_hour_action", "apply_chosen_hour", "clear_chosen_hours"}
    assert shown["Charging: other rules"] == {"most_expensive_planner", "needed_before_max_level_planner", "negative_price_planner"}
    assert len(shown["Charging: cheapest hours"]) == 5
    # a topic is in exactly one group
    every = [heading for _, headings in _settings_groups() for heading in headings]
    assert len(every) == len(set(every))
