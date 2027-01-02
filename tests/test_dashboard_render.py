"""The generated dashboard: every language, entities mapped to the battery, entity names without the device name, the template put together."""
from __future__ import annotations

import re

import pytest
import yaml

from custom_components.battmind.const import LANGUAGES, build_config
from custom_components.battmind.management.dashboard_build import TEMPLATE, expand_includes, render_dashboard, template_text
from custom_components.battmind.prices.factory import PROVIDER_CLASSES
from custom_components.battmind.utils.formatting import load_texts

from .dashboard_helpers import rendered, walk
from .engine_helpers import OPTIONS


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_every_language_renders_without_placeholders(language: str) -> None:
    content = rendered(language)
    assert "@@" not in content
    views = yaml.safe_load(content)["views"]
    assert [view["path"] for view in views] == ["overview", "settings", "analysis", "what-if"]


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


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_every_read_more_body_is_markdown(language: str) -> None:
    """A blank line after </summary>: without it the body is part of the HTML block and its markdown is not rendered."""
    contents = [node["content"] for node in walk(yaml.safe_load(rendered(language))) if isinstance(node.get("content"), str)]
    assert any("</summary>" in content for content in contents)
    assert [content[:80] for content in contents if re.search(r"</summary>\n(?!\n)", content)] == []
