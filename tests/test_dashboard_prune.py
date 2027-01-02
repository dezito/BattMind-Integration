"""The generated dashboard: what is left out of it when the battery has no entities or rules for it."""
from __future__ import annotations

import pytest
import yaml

from custom_components.battmind.const import ACTION_SWITCHES, CONTROLLABLE_ACTIONS, build_config
from custom_components.battmind.management.dashboard_build import render_dashboard
from custom_components.battmind.utils.formatting import load_texts

from .dashboard_helpers import SOLAR_FORECAST, rendered, walk
from .engine_helpers import OPTIONS


def test_the_savings_of_solar_and_battery_are_only_shown_with_a_solar_production_sensor() -> None:
    """Without a production sensor nothing of the sun is counted: the section (table, chart and its text) is not on the page."""
    texts = load_texts("en")
    heading = texts["dashboard.section_savings_total"]
    with_solar = render_dashboard(build_config({**OPTIONS, "language": "en", "production_entity_id": "sensor.solar"}), "battmind")
    without_solar = render_dashboard(build_config({**OPTIONS, "language": "en", "production_entity_id": ""}), "battmind")
    assert heading in with_solar and texts["dashboard.savings_total_title"] in with_solar
    assert heading not in without_solar and texts["dashboard.savings_total_title"] not in without_solar
    assert "a.total.saved_total" in with_solar and "a.total.saved_total" not in without_solar and "mdi:cash-multiple" in without_solar  # the rest of the analysis stays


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
