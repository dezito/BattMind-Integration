"""The what-if page of the generated dashboard: its cards, charts, rules and texts."""
from __future__ import annotations

import pytest
import yaml

from custom_components.battmind.const import (
    ACTION_SWITCHES,
    CONTROLLABLE_ACTIONS,
    LANGUAGES,
    WHAT_IF_BUTTON_KEYS,
    WHAT_IF_FLAGS,
    WHAT_IF_INPUT_NUMBERS,
    WHAT_IF_INPUT_SWITCHES,
    WHAT_IF_OVERRIDE_NUMBERS,
    WHAT_IF_OVERRIDE_TEXTS,
    WHAT_IF_RULE_SELECTS,
    build_config,
)
from custom_components.battmind.management.dashboard_build import render_dashboard
from custom_components.battmind.utils.formatting import load_texts

from .dashboard_helpers import _entities_by_heading, rendered, walk
from .engine_helpers import OPTIONS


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
    from custom_components.battmind.engine.whatif.charts import CHART_HEIGHT, PAYBACK_HEIGHT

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
