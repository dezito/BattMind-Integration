"""The generated dashboard: every language, every setting, entity names without the device name."""
from __future__ import annotations

import re

import pytest
import yaml

from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import (
    ACTION_SWITCHES,
    CONTROLLABLE_ACTIONS,
    LANGUAGES,
    NUMBER_SETTINGS,
    SELECT_SETTINGS,
    SWITCH_SETTINGS,
    TEXT_SETTINGS,
    TIME_SETTINGS,
    WHAT_IF_BUTTON_KEYS,
    WHAT_IF_FLAGS,
    WHAT_IF_INPUT_NUMBERS,
    WHAT_IF_INPUT_SWITCHES,
    WHAT_IF_OVERRIDE_NUMBERS,
    WHAT_IF_OVERRIDE_TEXTS,
    WHAT_IF_RULE_SELECTS,
    build_config,
)
from custom_components.battmind.management.dashboard_build import TEMPLATE, expand_includes, render_dashboard, template_text
from custom_components.battmind.prices.factory import PROVIDER_CLASSES
from custom_components.battmind.utils.formatting import format_analysis_help_text, format_help_text, load_texts

from .conftest import MOCK_OPTIONS, PREFIX, async_unload_and_join, set_source_states
from .test_engine import OPTIONS


def rendered(language: str, prefix: str = "battmind") -> str:
    return render_dashboard(build_config({**OPTIONS, "language": language}), prefix)


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_every_language_renders_without_placeholders(language: str) -> None:
    content = rendered(language)
    assert "@@" not in content
    views = yaml.safe_load(content)["views"]
    assert [view["path"] for view in views] == ["overview", "settings", "analysis", "what-if"]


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


@pytest.mark.parametrize(
    ("platform", "forecast"),
    [("forecast_solar", "sensor.energy_production_today"), ("helios_forecast", "sensor.helios_forecast_power_now")],
)
def test_the_solcast_entities_are_not_mapped_to_another_forecast_integration(platform: str, forecast: str) -> None:
    """The charts read Solcast's detailedHourly. Forecast.Solar's energy_production_today would match the _today rule
    and Helios' power_now is in W: with those the Solcast entities stay unmapped (no solar forecast in the charts)."""
    from custom_components.battmind.management.dashboard_build import external_entities

    config = build_config({**OPTIONS, "forecast_entity_id": forecast})
    solcast = {key: value for key, value in external_entities(config, platform).items() if key.startswith("sensor.solcast_pv_forecast_forecast_")}
    assert len(solcast) == 7 and set(solcast.values()) == {""}
    content = render_dashboard(config, "battmind", forecast_platform=platform)
    assert forecast not in content and "sensor.energy_production_tomorrow" not in content
    # a Solcast sensor, and a sensor whose integration is unknown, are mapped as before
    solcast_config = build_config({**OPTIONS, "forecast_entity_id": "sensor.my_solcast_today"})
    mapping = external_entities(solcast_config, "solcast_solar")
    assert mapping["sensor.solcast_pv_forecast_forecast_today"] == "sensor.my_solcast_today"
    assert mapping["sensor.solcast_pv_forecast_forecast_day_3"] == "sensor.my_solcast_day_3"
    assert external_entities(solcast_config) == mapping
    assert "sensor.my_solcast_day_3" in render_dashboard(solcast_config, "battmind", forecast_platform="solcast_solar")


def test_the_savings_of_solar_and_battery_are_only_shown_with_a_solar_production_sensor() -> None:
    """Without a production sensor nothing of the sun is counted: the section (table, chart and its text) is not on the page."""
    texts = load_texts("en")
    heading = texts["dashboard.section_savings_total"]
    with_solar = render_dashboard(build_config({**OPTIONS, "language": "en", "production_entity_id": "sensor.solar"}), "battmind")
    without_solar = render_dashboard(build_config({**OPTIONS, "language": "en", "production_entity_id": ""}), "battmind")
    assert heading in with_solar and texts["dashboard.savings_total_title"] in with_solar
    assert heading not in without_solar and texts["dashboard.savings_total_title"] not in without_solar
    assert "a.total.saved_total" in with_solar and "a.total.saved_total" not in without_solar and "mdi:cash-multiple" in without_solar  # the rest of the analysis stays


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


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_solar_forecast_analysis_names_the_forecast_integration(language: str) -> None:
    content = rendered(language)
    label = load_texts(language)["dashboard.solar_integration"]
    assert f"('forecast', '{label}')" in content and "'Solcast'" not in content


def test_another_prefix_leaves_no_entity_of_the_default_prefix() -> None:
    """Every own entity domain is renamed, also the datetime entities of the extra consumption."""
    content = rendered("en", "house")
    assert "datetime.house_extra_consumption_start" in content and "datetime.house_extra_consumption_end" in content
    assert not re.findall(r"\b[a-z_]+\.battmind_\w+", content)


def _what_if_view(language: str, prefix: str = "battmind", **options) -> dict:
    content = render_dashboard(build_config({**OPTIONS, "language": language, **options}), prefix)
    return next(view for view in yaml.safe_load(content)["views"] if view["path"] == "what-if")


def _what_if_entities(view: dict) -> set[str]:
    """Every entity the view shows: entity rows, chart series and visibility conditions."""
    entities = {node["entity"] for node in walk(view) if isinstance(node.get("entity"), str)}
    for node in walk(view):
        if node.get("type") == "custom:battmind-template-card":
            entities |= set(node.get("entities", ()))
    return entities


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_what_if_view_is_made_of_standard_cards_and_entities(language: str) -> None:
    """The view has no custom card of BattMind: entities for the inputs, markdown and charts for the result."""
    view = _what_if_view(language, "house", production_entity_id="sensor.solar")
    text = yaml.safe_dump(view)
    assert "custom:battmind-what-if" not in text and "config_entry_id" not in text
    assert "/config/tools/action?service=battmind.what_if" in text

    expected = {
        *(f"number.house_{key}" for key in WHAT_IF_INPUT_NUMBERS),
        *(f"switch.house_{key}" for key in WHAT_IF_INPUT_SWITCHES),
        *(f"select.house_{key}" for key in WHAT_IF_RULE_SELECTS),
        *(f"number.house_{key}" for key in WHAT_IF_OVERRIDE_NUMBERS),
        *(f"text.house_{key}" for key in WHAT_IF_OVERRIDE_TEXTS),
        *(f"button.house_{key}" for key in WHAT_IF_BUTTON_KEYS),
        *(f"binary_sensor.house_{key}" for key in WHAT_IF_FLAGS),
        "sensor.house_what_if",
        "sensor.house_what_if_status",
    }
    assert _what_if_entities(view) >= expected
    # the progress sensor is read in the template of the progress card
    assert "sensor.house_what_if_progress" in text
    # no card for another instance or the default prefix is left behind
    assert not {entity for entity in _what_if_entities(view) if ".battmind_" in entity}
    other = yaml.safe_dump(_what_if_view(language))
    assert "sensor.battmind_what_if" in other and "house_" not in other


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_what_if_view_texts_have_no_corrupted_characters(language: str) -> None:
    view = _what_if_view(language)
    strings = [value for node in walk(view) for value in node.values() if isinstance(value, str)]
    assert strings
    assert all("\ufffd" not in value and "Ã" not in value for value in strings)
    if language == "da":
        text = yaml.safe_dump(view, allow_unicode=True)
        assert "Batteristørrelse (kWh)" in text or "Nuværende" in text


def _entity_names(language: str) -> dict[str, str]:
    import json
    from pathlib import Path

    path = Path(__file__).parents[1] / "custom_components" / "battmind" / "translations" / f"{language}.json"
    entity = json.loads(path.read_text(encoding="utf-8"))["entity"]
    return {f"{platform}.{key}": value["name"] for platform, items in entity.items() for key, value in items.items()}


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_what_if_read_more_covers_the_entities_shown_beneath_it(language: str) -> None:
    """Each "Read more" names every control of the card it belongs to (the entity name without its prefix)."""
    names = _entity_names(language)
    texts = load_texts(language)
    inputs_help = texts["dashboard.what_if_inputs_explain"]
    rules_help = texts["dashboard.what_if_rules_explain"]

    def label_of(name: str) -> str:
        """The name without its "What-if – " (some languages translate the word)."""
        return name.split(" – ", 1)[-1]

    for platform, keys in (
        ("number", WHAT_IF_INPUT_NUMBERS), ("switch", WHAT_IF_INPUT_SWITCHES),
    ):
        for key in keys:
            label = label_of(names[f"{platform}.{key}"])
            assert label in inputs_help, (language, key, label)
    assert names["switch.what_if_run"] in inputs_help  # one switch: on runs, off stops
    # the rules card: the rule selectors and settings are explained as groups, the text and the reset by name
    assert label_of(names["text.what_if_exclude_sell_hours"]) in rules_help
    assert label_of(names["button.reset_what_if_settings"]) in rules_help
    view = _what_if_view(language)
    markdown = [node["content"] for node in walk(view) if node.get("type") in ("markdown", "custom:battmind-markdown-card")]
    assert any(inputs_help in content for content in markdown)
    assert any(rules_help in content for content in markdown)


def test_what_if_view_hides_the_scenario_values_of_unsupported_rules() -> None:
    all_entities = _what_if_entities(_what_if_view("en"))
    for action in CONTROLLABLE_ACTIONS:
        entities = _what_if_entities(_what_if_view("en", unsupported_actions=[action]))
        hidden = {f"select.battmind_what_if_{key}" for key in ACTION_SWITCHES[action]}
        assert hidden <= all_entities
        assert not hidden & entities
        if action == "grid_charging":
            assert "number.battmind_what_if_cheap_price_periods" in all_entities
            assert not any(entity.startswith("number.battmind_what_if_cheap") for entity in entities)
        else:
            assert {entity for entity in all_entities - entities if entity.startswith("number.")} == set()


def _entities_by_heading(view: dict) -> dict[str, set[str]]:
    """The entity ids (without domain, prefix and what-if) shown beneath each heading of a view's sections."""
    groups: dict[str, set[str]] = {}
    for section in view["sections"]:
        heading = None
        for card in section.get("cards", ()):
            if card.get("type") in ("heading", "custom:battmind-heading-card"):
                heading = card["heading"]
            elif card.get("type") == "entities" and heading:
                for row in card["entities"]:
                    if isinstance(row, dict) and "entity" in row:
                        key = row["entity"].split(".", 1)[1].removeprefix("battmind_").removeprefix("what_if_")
                        groups.setdefault(heading, set()).add(key)
    return groups


def test_what_if_rules_are_in_the_sections_of_the_settings_view() -> None:
    """Each scenario rule and setting is beneath the same heading as the rule or setting it overrides."""
    what_if = _entities_by_heading(_what_if_view("en"))
    settings = _entities_by_heading(yaml.safe_load(rendered("en"))["views"][1])
    sections = {"Control", "Battery", "Profit requirements (all rules)", "Charging: cheapest hours", "Charging: other rules", "Discharging", "Selling", "Solar"}
    assert sections <= set(what_if) and sections <= set(settings)
    for heading in sections:
        assert what_if[heading] <= settings[heading], (heading, what_if[heading] - settings[heading])
    grouped = set().union(*(what_if[heading] for heading in sections))
    assert grouped == {key.removeprefix("what_if_") for key in (*WHAT_IF_RULE_SELECTS, *WHAT_IF_OVERRIDE_NUMBERS, *WHAT_IF_OVERRIDE_TEXTS)}


def test_what_if_rule_sections_leave_no_orphan_heading_when_their_rules_are_unsupported() -> None:
    """A section whose rules the battery cannot run is removed with its heading."""
    headings = lambda view: [card["heading"] for section in view["sections"] for card in section.get("cards", ()) if card.get("type") in ("heading", "custom:battmind-heading-card")]  # noqa: E731
    full = headings(_what_if_view("en"))
    reduced = headings(_what_if_view("en", unsupported_actions=["grid_charging"]))
    charging = ("Charging: cheapest hours", "Charging: other rules")
    assert all(heading in full and heading not in reduced for heading in charging)
    assert [heading for heading in full if heading not in charging] == reduced
    for section in _what_if_view("en", unsupported_actions=["grid_charging"])["sections"]:
        assert section.get("cards")
    # no entity is shown twice
    rows = [node["entity"] for node in walk(_what_if_view("en")) if isinstance(node.get("entity"), str) and node["entity"].startswith(("select.", "number.", "text.", "button.", "switch."))]
    assert len(rows) == len(set(rows))


def test_what_if_view_has_the_layout_of_the_dev_environment() -> None:
    """Controls first (inputs and the rules in the sections of the settings view), then the results in two columns."""
    view = _what_if_view("en")
    assert view["max_columns"] == 4 and view["dense_section_placement"] is True
    sections = view["sections"]
    assert [section.get("column_span", 1) for section in sections] == [4, 1, 1, 1, 1, 4, 4, 2, 2, 2, 2, 2, 4]
    assert [card["type"] for card in sections[0]["cards"]] == ["custom:battmind-heading-card", "custom:battmind-markdown-card"]
    inputs = sections[1]["cards"][0]
    assert inputs["type"] == "entities" and inputs["entities"][0]["entity"] == "number.battmind_what_if_history_days"
    # with solar panels their production is right below it
    with_solar = _what_if_view("en", production_entity_id="sensor.solar")["sections"][1]["cards"][0]["entities"]
    assert [row["entity"] for row in with_solar[:2]] == ["number.battmind_what_if_history_days", "number.battmind_what_if_solar_production"]
    # the rules: the explanation and the reset button, then the sections of the settings view
    assert [card["type"] for card in sections[2]["cards"][:3]] == ["custom:battmind-heading-card", "custom:battmind-markdown-card", "entities"]
    headings = lambda section: [card["heading"] for card in section["cards"] if card["type"] in ("heading", "custom:battmind-heading-card")]  # noqa: E731
    assert headings(sections[2])[1:] == ["Control", "Battery", "Profit requirements (all rules)"]
    assert headings(sections[3]) == ["Charging: cheapest hours", "Charging: other rules", "Solar"] and headings(sections[4]) == ["Discharging", "Selling"]
    # the progress of a running simulation (below the Selling section), then the heading above the results
    progress = sections[5]
    message, read_more, bar = progress["cards"]
    assert message["type"] == "custom:battmind-markdown-card" and "progress" in message["content"]
    assert read_more["type"] == "custom:battmind-markdown-card" and "<details>" in read_more["content"]  # its Read more covers the bar
    # the progress card: the sensor's state is the percent done, read while the simulation runs or stops
    assert bar["type"] == "custom:battmind-progress-card" and bar["entity"] == "sensor.battmind_what_if_progress"
    assert (bar["state_attribute"], bar["active_state"]) == ("status", ["running", "stopping"])
    assert {c["entity"] for cond in progress["visibility"] for c in cond["conditions"]} == {"sensor.battmind_what_if_status"}
    assert {c["state"] for cond in progress["visibility"] for c in cond["conditions"]} == {"running", "stopping"}
    assert [card["type"] for card in sections[6]["cards"]] == ["custom:battmind-heading-card"] and sections[6]["cards"][0]["heading"] == "Results"

    # the status and the result with the monthly chart, then the modules, the solar production, the capacity interval and the rules table
    result = sections[7]["cards"]
    assert [card["type"] for card in result] == ["custom:battmind-markdown-card", "conditional"]
    assert "█" not in result[0]["content"]  # the bar is in its own card
    assert "sensor.battmind_what_if_status" in result[0]["content"] and result[0]["grid_options"]["columns"] == "full"

    def conditions(section: dict) -> set[str]:
        return {c["entity"] for node in walk(section) if node.get("type") == "conditional" for c in node["conditions"]}

    assert conditions(sections[8]) == {"binary_sensor.battmind_what_if_has_modules", "binary_sensor.battmind_what_if_has_months"}
    assert conditions(sections[9]) == {"binary_sensor.battmind_what_if_has_solar"}
    assert conditions(sections[10]) == {"binary_sensor.battmind_what_if_has_range", "binary_sensor.battmind_what_if_has_months"}
    assert "v.rules" in sections[11]["cards"][0]["content"]
    # a section that only holds a part of the result is hidden until the result has that part
    assert [section["visibility"][0]["entity"] for section in sections[8:12]] == [
        "binary_sensor.battmind_what_if_has_modules", "binary_sensor.battmind_what_if_has_solar",
        "binary_sensor.battmind_what_if_has_range", "sensor.battmind_what_if",
    ]
    # no card option was lost in the layout: nothing in the view is empty (null)
    assert [node for node in walk(view) for value in node.values() if value is None] == []


def test_the_charts_of_the_range_and_the_modules_are_higher() -> None:
    """The monthly charts under the range and the module tables are 50 % higher than the others, the payback chart 100 %."""
    texts = load_texts("en")
    titles = {texts["dashboard.what_if_module_monthly_range_title"], texts["dashboard.what_if_module_monthly_modules_title"]}
    charts = [node for node in walk(_what_if_view("en")) if node.get("type") == "custom:battmind-chart-card" and isinstance(node.get("header"), dict)]
    halves = [node for node in charts if " ".join(str(node["header"].get("title", "")).split()) in titles]
    assert len(halves) == 2
    assert {node["apex_config"]["chart"]["height"] for node in halves} == {"420px"}
    # the other what-if charts (results by month, profit, interval, payback) stay at 280 px
    from custom_components.battmind.engine.planner.what_if_charts import CHART_HEIGHT, PAYBACK_HEIGHT

    assert (CHART_HEIGHT, PAYBACK_HEIGHT) == ("280px", "560px")
    others = [node for node in walk(_what_if_view("en")) if node.get("type") == "custom:battmind-chart-card" and node not in halves]
    assert all(node["apex_config"] == "${vars.chart.apex}" or node["apex_config"]["chart"]["height"] == "280px" for node in others)


def test_what_if_page_shows_money_with_two_decimals_and_kwh_with_one() -> None:
    view = _what_if_view("en")
    for node in walk(view):
        if isinstance(node.get("content"), str) and "{% macro" in node["content"]:
            assert "kWh{%- endmacro" not in node["content"].replace("'%.1f' | format(x) }} kWh{%- endmacro", "")
            assert "'%g'" not in node["content"]
    charts = [node for node in walk(view) if node.get("type") == "custom:battmind-chart-card"]
    assert charts
    for chart in charts:  # every chart of the page is in the currency (or the currency per kWh)
        assert chart["yaxis"] == [{"decimals": 2}] and chart["all_series_config"]["float_precision"] == 2


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_colour_notes_of_the_charts_are_only_shown_when_the_chart_is_coloured(language: str) -> None:
    texts = load_texts(language)
    markdown = [node["content"] for node in walk(_what_if_view(language)) if node.get("type") in ("markdown", "custom:battmind-markdown-card") and "content" in node]
    for flag, key in (("rg.profit_chart.gradient", "what_if_chart_growth_legend"), ("rg.interval_chart.gradient", "what_if_interval_color_legend"),
                      ("so.chart and so.chart.gradient", "what_if_solar_color_legend")):
        note = texts[f"dashboard.{key}"]
        card = next(content for content in markdown if note in content)
        assert card.split(note)[0].rstrip().endswith("{% if " + flag + " %}")


def test_what_if_charts_only_show_when_the_result_has_their_part() -> None:
    """A chart of a capacity interval, a module comparison or months is behind the binary sensor of that part."""
    view = _what_if_view("en")
    for node in walk(view):
        if node.get("type") != "conditional":
            continue
        entities = {condition["entity"] for condition in node["conditions"]}
        assert entities <= {f"binary_sensor.battmind_{key}" for key in WHAT_IF_FLAGS}
    sections = [section for section in walk(view) if section.get("type") == "conditional"]
    assert {condition["entity"] for node in sections for condition in node["conditions"]} == {
        f"binary_sensor.battmind_{key}" for key in WHAT_IF_FLAGS
    }


def test_texts_follow_the_language() -> None:
    da = yaml.safe_load(rendered("da"))
    en = yaml.safe_load(rendered("en"))
    assert da["views"][1]["title"] == "Indstillinger"
    assert en["views"][1]["title"] == "Settings"
    assert da["views"][0]["sections"][0]["cards"][0]["header"]["title"] == "Prognose for husbatteriets niveau"
    assert en["views"][0]["sections"][0]["cards"][0]["header"]["title"] == "Home battery level forecast"


def test_currency_follows_home_assistant() -> None:
    texts = load_texts("en", "DKK")
    assert (texts["ui.common.valuta"], texts["ui.common.valuta_kwh"]) == ("kr", "kr/kWh")
    assert texts["dashboard.price_chart_title"].endswith("(kr/kWh)")
    assert load_texts("da", "EUR")["ui.common.valuta_kwh"] == "€/kWh"
    assert load_texts("da", "CHF")["ui.common.valuta"] == "CHF"
    content = render_dashboard(build_config({**OPTIONS, "language": "da"}), "battmind", currency="EUR")
    assert "€/kWh" in content and "kr/kWh" not in content and "{valuta" not in content


def test_every_language_has_every_text() -> None:
    """A key missing in a language (and in English, the fallback) is shown as the raw key."""
    import json
    from pathlib import Path

    def flat(data: dict, prefix: str = "") -> set[str]:
        keys: set[str] = set()
        for key, value in data.items():
            keys |= flat(value, f"{prefix}{key}.") if isinstance(value, dict) else {f"{prefix}{key}"}
        return keys

    folder = Path(__file__).parents[1] / "custom_components" / "battmind" / "texts"
    keys = {path.stem: flat(json.loads(path.read_text(encoding="utf-8"))) for path in folder.glob("*.json")}
    every = set().union(*keys.values())
    assert {language: sorted(every - found) for language, found in keys.items() if every - found} == {}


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


SOLAR_FORECAST = {"production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_pv_forecast_forecast_today"}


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


def test_own_entity_rows_show_the_entity_name() -> None:
    """name: {type: entity} - the entity name without "BattMind" in front."""
    content = yaml.safe_load(rendered("en", prefix="house"))
    for node in walk(content):
        entity = node.get("entity")
        if not isinstance(entity, str) or not entity.split(".")[-1].startswith("house_"):
            continue
        if "data_generator" in node or str(node.get("type", "")).startswith("custom:") or node.get("condition"):
            continue  # apexcharts series / custom cards / visibility conditions are not entity rows
        if "tap_action" in node:  # badges: the name is text
            assert isinstance(node.get("name"), str) and node["name"], entity
            if entity == "button.house_enforce_planning":
                assert node.get("name") == "Force planning"
            continue
        assert node.get("name") == {"type": "entity"}, entity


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


def test_the_template_includes_the_one_price_chart_once() -> None:
    """One chart file for every price integration, and each integration has its own name for it."""
    main = (TEMPLATE.parent / "battmind.yaml").read_text(encoding="utf-8")
    assert main.count("# @include price_chart.yaml") == 1 and main.count("# @include") == 1  # twice would draw the chart twice
    assert not list((TEMPLATE.parent / "prices").glob("*.yaml"))
    names = [cls.display_name for cls in PROVIDER_CLASSES.values()]
    assert all(names) and len(set(names)) == len(names)


def test_the_expanded_template_has_the_price_chart_and_no_marker_left() -> None:
    text = template_text()
    assert "@include" not in text
    # exactly one chart stack: its first card is the "integration is down" notice
    stacks = [card for card in walk(yaml.safe_load(text)["views"]) if card.get("type") == "vertical-stack"]
    first_entities = [
        (stack["cards"][0].get("conditions") or [{}])[0].get("entity") for stack in stacks if stack["cards"] and stack["cards"][0].get("type") == "conditional"
    ]
    assert first_entities.count("sensor.price_chart_provider") == 1


def test_an_include_is_indented_like_its_marker_and_a_missing_file_raises(tmp_path) -> None:
    (tmp_path / "x.yaml").write_text("- a: 1\n  b: |\n    one\n\n    two\n", encoding="utf-8")
    assert expand_includes("k:\n    # @include x.yaml\nz: 1\n", tmp_path) == "k:\n    - a: 1\n      b: |\n        one\n\n        two\nz: 1\n"
    with pytest.raises(FileNotFoundError):
        expand_includes("k:\n    # @include missing.yaml\n", tmp_path)


def test_every_chart_has_only_the_tooltip_options_the_card_reads() -> None:
    """The card reads tooltip.enabledOnSeries and the x format; the other tooltip options of ApexCharts are not written."""
    content = yaml.safe_load(rendered("en"))
    charts = [node for node in walk(content) if node.get("type") == "custom:battmind-chart-card"]
    assert charts
    for chart in charts:
        if "apex_config" not in chart:
            continue
        if isinstance(chart["apex_config"], str):
            # the options come from the what-if result (what_if_charts.py, tested in test_what_if_charts.py)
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


def _weekday_forecast() -> dict:
    """A published consumption forecast: the last 7 and 30 days, and the 7 weekdays with Wednesday not recorded."""
    def errors(ema: float) -> dict:
        return {"days": 8, "hours": 192, "actual": 0.5, **{
            kind: {"mae": mae, "bias": 0.01, "relative": 0.1, "forecast": 0.5}
            for kind, mae in (("ema", ema), ("trend", 0.2), ("average", 0.3))
        }}
    weekdays = [{"weekday": 2, "days": 0} if day == 2 else {"weekday": day, **errors(0.1), "best": "ema"} for day in range(7)]
    return {"selected": "ema", "best": "ema", "manual": "ema", "auto": False, "auto_waiting": False, "auto_min_days": 7,
            "last_7": errors(0.1), "last_30": errors(0.1), "weekday_days": 56, "weekdays": weekdays}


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


async def test_sidebar_dashboard_can_be_edited_and_reset(
    hass: HomeAssistant, hass_ws_client, mock_entry: MockConfigEntry, tmp_path
) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = MockConfigEntry(domain=mock_entry.domain, title=mock_entry.title, data=dict(mock_entry.data), options={**MOCK_OPTIONS, "dashboard": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    client = await hass_ws_client(hass)

    async def command(message: dict) -> dict:
        await client.send_json_auto_id({"url_path": f"{PREFIX}-dashboard", **message})
        response = await client.receive_json()
        assert response["success"], response
        return response["result"]

    generated = await command({"type": "lovelace/config"})
    assert generated["views"]
    # storage mode: the frontend offers the edit UI and the raw configuration editor
    assert hass.data["frontend_panels"][f"{PREFIX}-dashboard"].config == {"mode": "storage"}

    await command({"type": "lovelace/config/save", "config": {"views": [{"title": "Mine"}]}})
    assert await command({"type": "lovelace/config"}) == {"views": [{"title": "Mine"}]}

    # the generated what-if view has no custom card, only entities and standard cards
    assert "custom:battmind-what-if" not in yaml.safe_dump(generated)
    custom = {"views": [{"title": "Mine", "cards": [{"type": "markdown", "content": "My own card"}]}]}
    await command({"type": "lovelace/config/save", "config": custom})
    restored = await command({"type": "lovelace/config"})
    assert restored == custom

    # a saved dashboard with the removed custom what-if card gets the generated What-if view instead of that view
    legacy = {"views": [
        {"title": "Mine", "cards": [{"type": "markdown", "content": "My own card"}]},
        {"title": "Old what-if", "cards": [{"type": "custom:battmind-what-if", "config_entry_id": entry.entry_id, "labels": {}}]},
    ]}
    await command({"type": "lovelace/config/save", "config": legacy})
    migrated = await command({"type": "lovelace/config"})
    assert migrated["views"][0] == legacy["views"][0]
    assert migrated["views"][1]["path"] == "what-if" and "custom:battmind-what-if" not in yaml.safe_dump(migrated)
    await command({"type": "lovelace/config/save", "config": custom})

    # the edits survive a reload, the generated dashboard is not shown over them
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await command({"type": "lovelace/config"}) == restored

    await hass.services.async_call("button", "press", {"entity_id": f"button.{PREFIX}_reset_dashboard"}, blocking=True)
    assert await command({"type": "lovelace/config"}) == generated
    await async_unload_and_join(hass, entry)


def _status_entities(**options) -> list[str]:
    content = yaml.safe_load(render_dashboard(build_config({**OPTIONS, **options}), "battmind"))
    status = next(node for node in walk(content) if node.get("type") == "custom:battmind-status-card")
    return [row["entity"] for row in status["entities"]]


def test_status_section_shows_the_configured_entities() -> None:
    config = build_config(OPTIONS)
    home = config["home"]["entity_ids"]
    expected = [
        home["powerwall_battery_level_entity_id"],
        home["powerwall_watt_flow_entity_id"],
        home["power_consumption_entity_id"],
    ]
    if config["solar"]["entity_ids"]["production_entity_id"]:
        expected += [config["solar"]["entity_ids"]["production_entity_id"], "sensor.battmind_kwh_charged_by_solar"]
    expected += [config["prices"]["entity_ids"]["energidataservice_buy_entity_id"], "sensor.battmind_analysis"]
    assert _status_entities() == expected


def test_status_section_drops_missing_entities() -> None:
    entities = _status_entities(
        powerwall_watt_flow_entity_id="", production_entity_id="", stromligning_buy_current_price="sensor.sl_price"
    )
    assert "sensor.powerwall_battery_now" not in entities
    assert "sensor.solar_power_production" not in entities
    assert "sensor.battmind_kwh_charged_by_solar" not in entities
    assert entities[-2:] == ["sensor.sl_price", "sensor.battmind_analysis"]


def _settings_rows(unsupported: list[str]) -> tuple[list[str], list[str]]:
    """Headings and entity rows of the settings view."""
    content = yaml.safe_load(render_dashboard(build_config({**OPTIONS, "language": "en", "unsupported_actions": unsupported}), "battmind"))
    view = content["views"][1]
    headings = [node["heading"] for node in walk(view) if node.get("type") in ("heading", "custom:battmind-heading-card")]
    rows = [row for node in walk(view) if node.get("type") == "entities" for row in node["entities"]]
    return headings, [row["entity"] for row in rows if "entity" in row]


def _entities_lists(unsupported: list[str]) -> list[list[dict]]:
    content = yaml.safe_load(render_dashboard(build_config({**OPTIONS, "unsupported_actions": unsupported}), "battmind"))
    return [node["entities"] for node in walk(content["views"][1]) if node.get("type") == "entities"]


@pytest.mark.parametrize("action", list(CONTROLLABLE_ACTIONS))
def test_unsupported_action_hides_its_rules_on_the_settings_view(action: str) -> None:
    all_headings, all_entities = _settings_rows([])
    headings, entities = _settings_rows([action])

    hidden = {f"switch.battmind_{key}" for key in ACTION_SWITCHES[action]}
    assert hidden <= set(all_entities)
    assert not hidden & set(entities)
    # the settings only grid charging uses: the cheap price numbers, the full charge (a grid charge), the quiet and the chosen hours
    grid_settings = (
        "number.battmind_cheap", "number.battmind_full_charge_recommended", "sensor.battmind_last_full_charge",
        "switch.battmind_quiet_hours", "time.battmind_quiet_hours", "select.battmind_chosen_hour", "button.battmind_apply_chosen_hour",
        "button.battmind_clear_chosen_hours",
    )
    # everything else stays
    for entity in all_entities:
        if entity not in hidden and not (action == "grid_charging" and entity.startswith(grid_settings)):
            assert entity in entities, entity
    for rows in _entities_lists([action]):
        types = [row.get("type") for row in rows]
        assert rows and types[0] != "divider" and types[-1] != "divider", rows
        assert all(not (a == b == "divider") for a, b in zip(types, types[1:])), rows

    if action == "grid_charging":
        # the whole section goes: its switches and the settings only those rules use (cheap price, full charge)
        assert {"number.battmind_full_charge_recommended", "sensor.battmind_last_full_charge"} <= set(all_entities)
        assert not any(entity.startswith(grid_settings) for entity in entities)
        charging = (
            "Charging: cheapest hours", "Charging: other rules", "Charging: full charge", "Charging: quiet hours", "Charging: choose an hour",
        )
        assert all(heading in all_headings and heading not in headings for heading in charging)
    else:
        assert headings == all_headings


async def test_sidebar_icon_follows_the_dashboard_icon_option(hass: HomeAssistant, mock_entry: MockConfigEntry, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = MockConfigEntry(domain=mock_entry.domain, title=mock_entry.title, data=dict(mock_entry.data), options={**MOCK_OPTIONS, "dashboard": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    # no choice yet: the default icon
    assert hass.data["frontend_panels"][f"{PREFIX}-dashboard"].sidebar_icon == "mdi:home-battery"

    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard_icon": "mdi:solar-power"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data["frontend_panels"][f"{PREFIX}-dashboard"].sidebar_icon == "mdi:solar-power"
    assert hass.data[LOVELACE_DATA].dashboards[f"{PREFIX}-dashboard"].config["icon"] == "mdi:solar-power"

    # a stored value that is not an icon name falls back to the default instead of breaking the sidebar
    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard_icon": "not an icon"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data["frontend_panels"][f"{PREFIX}-dashboard"].sidebar_icon == "mdi:home-battery"
    await async_unload_and_join(hass, entry)


def _group(title: str) -> dict:
    return {"type": "grid", "column_span": 4, "cards": [{"type": "heading", "heading": title, "heading_style": "title"}]}


def _section(title: str, icon: str = "mdi:x") -> dict:
    return {"type": "grid", "column_span": 2, "cards": [{"type": "heading", "heading": title, "icon": icon}, {"type": "markdown", "content": "x"}]}


def test_a_group_heading_never_stands_alone() -> None:
    """Without a section below it (before the next group or the History) the group heading goes; other views are left alone."""
    from custom_components.battmind.management.dashboard_build import _drop_empty_groups

    history = _section("History", "mdi:chart-line")
    history["cards"][0]["type"] = "custom:battmind-heading-card"  # the bundled heading, as the template has it
    graphs = {"type": "grid", "cards": [{"type": "custom:battmind-chart-card"}]}  # (a History whose heading was dropped as empty)
    sections = [_group("A"), _section("a1"), _group("B"), _group("C"), _section("c1"), _group("D"), history, _group("E")]
    kept = _drop_empty_groups({"views": [{"path": "analysis", "sections": sections}]})["views"][0]["sections"]
    assert [s["cards"][0]["heading"] for s in kept] == ["A", "a1", "C", "c1", "History"]
    kept = _drop_empty_groups({"path": "analysis", "sections": [_group("A"), _section("a1"), _group("B"), graphs]})["sections"]
    assert [s["cards"][0].get("heading") for s in kept] == ["A", "a1", None]
    other = {"path": "what-if", "sections": [_group("A"), _group("B")]}
    assert _drop_empty_groups(other) == other
    # the settings view has no History: only a group at its end, or before the next group, has no section
    settings = {"path": "settings", "sections": [_group("A"), _section("a1"), _group("B"), _group("C"), _section("c1", "mdi:chart-line"), _group("D")]}
    assert [s["cards"][0]["heading"] for s in _drop_empty_groups(settings)["sections"]] == ["A", "a1", "C", "c1"]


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


@pytest.mark.parametrize("prefix", ["battmind", "pool"])
def test_the_caution_with_the_solar_forecast_is_only_there_with_a_forecast(prefix: str) -> None:
    """Its switch, the card with the figures and its Read more text; the other solar settings are the same without a forecast."""
    def solar(**options) -> list[dict]:
        view = yaml.safe_load(render_dashboard(build_config({**OPTIONS, "language": "en", **options}), prefix))["views"][1]
        return next(section["cards"] for section in view["sections"] if section["cards"][0].get("heading") == "Solar")

    switch = f"switch.{prefix}_solar_forecast_caution"
    _, help_card, entities, figures = solar(**SOLAR_FORECAST)
    assert "**Be cautious with the solar forecast**" in help_card["content"] and "It can cost money" in help_card["content"]
    assert [row["entity"] for row in entities["entities"]][-1] == switch
    # (without solar charging there are no figures: no empty card)
    assert figures["visibility"] == [{"condition": "state", "entity": entity, "state": "on"} for entity in (switch, f"switch.{prefix}_solar_charging")]
    assert f"state_attr('sensor.{prefix}_powerwall_action', 'solar_caution')" in figures["content"]

    _, help_card, entities = solar()
    assert "cautious" not in help_card["content"] and "**Optimise solar charging**" in help_card["content"]
    assert [row["entity"] for row in entities["entities"]] == [f"switch.{prefix}_solar_charging", f"switch.{prefix}_optimize_solar_charging"]


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_every_read_more_body_is_markdown(language: str) -> None:
    """A blank line after </summary>: without it the body is part of the HTML block and its markdown is not rendered."""
    contents = [node["content"] for node in walk(yaml.safe_load(rendered(language))) if isinstance(node.get("content"), str)]
    assert any("</summary>" in content for content in contents)
    assert [content[:80] for content in contents if re.search(r"</summary>\n(?!\n)", content)] == []


@pytest.mark.parametrize("prefix", ["battmind", "pool"])
def test_extra_consumption_table_card_is_shown_only_when_there_is_a_table(prefix: str) -> None:
    """The table card of Extra consumption has a visibility condition on its own sensor (followed by the prefix): an empty card
    is not drawn. The Jinja guard in its content stays as a second safety net."""
    settings = yaml.safe_load(rendered("en", prefix))["views"][1]
    cards = [node for node in walk(settings) if node.get("type") == "custom:battmind-markdown-card" and "_extra_consumption'" in str(node.get("content", ""))]
    assert len(cards) == 1
    card = cards[0]
    assert card["visibility"] == [
        {"condition": "state", "entity": f"sensor.{prefix}_extra_consumption", "state_not": ["none", "unavailable", "unknown"]},
    ]
    assert f"is_state('sensor.{prefix}_extra_consumption', 'none')" in card["content"]
