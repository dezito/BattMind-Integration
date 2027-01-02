"""The dashboard's cards: only the bundled cards and Home Assistant's own, the overview layout, the values the cards read from
the config entry, the debug tab, and the repair for a saved copy of the dashboard that still uses the old cards."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN, LANGUAGES, build_config
from custom_components.battmind.management.dependency_checks import remove_issues
from custom_components.battmind.management.dashboard_build import (
    DEBUG_BUTTON_SWITCH,
    async_reset_dashboard,
    async_setup_dashboard,
    custom_store,
    dashboard_url,
    old_cards_issue,
    render_dashboard,
    template_text,
)
from custom_components.battmind.utils.formatting import load_texts

from .conftest import MOCK_OPTIONS, PREFIX, async_unload_and_join, set_source_states
from .engine_helpers import OPTIONS

ROOT = Path(__file__).parents[1]
CARD_FILE = ROOT / "custom_components" / "battmind" / "frontend" / "battmind-cards.js"
CHART = "custom:battmind-chart-card"
STATUS = "custom:battmind-status-card"
HEADING = "custom:battmind-heading-card"
MARKDOWN = "custom:battmind-markdown-card"
DEBUG_VIEW = {"title": "Effekter", "path": "effekter", "icon": "mdi:creation", "strategy": {"type": "custom:battmind-effects"}}
OLD_CARD_SAVED = {"views": [{"path": "overview", "sections": [{"type": "grid", "cards": [{"type": "custom:apexcharts-card"}]}]}]}
USER_CARDS_SAVED = {"views": [{"path": "overview", "sections": [{"type": "grid", "cards": [{"type": "custom:mushroom-entity-card"}, {"type": "markdown", "card_mod": {"style": "x"}}]}]}]}
CLEAN_SAVED = {"views": [{"path": "overview", "sections": [{"type": "grid", "cards": [{"type": STATUS}]}]}]}


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


def views_of(content: str) -> dict[str, dict]:
    return {view["path"]: view for view in yaml.safe_load(content)["views"]}


def config_for(language: str = "en") -> dict:
    return build_config({**OPTIONS, "language": language})


PRICE_OPTIONS = [{}, {"stromligning_buy_current_price": "sensor.sl_price"}]  # the one price chart: the default and Strømligning


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_dashboard_uses_only_the_bundled_and_built_in_cards_in_every_language(language: str) -> None:
    """Every language: the texts differ, the cards do not."""
    content = render_dashboard(config_for(language), "battmind")
    _assert_bundled_only(content)


@pytest.mark.parametrize("options", PRICE_OPTIONS, ids=["default_prices", "stromligning_prices"])
def test_the_debug_tab_and_the_price_providers_keep_the_bundled_cards(options: dict) -> None:
    content = render_dashboard(build_config({**OPTIONS, "language": "da", **options}), "battmind", {DEBUG_BUTTON_SWITCH})
    _assert_bundled_only(content)


def _assert_bundled_only(content: str) -> None:
    assert "card_mod" not in content
    for old in ("custom:apexcharts-card", "custom:config-template-card", "custom:mushroom-", "custom:timer-bar-card", "type: history-graph"):
        assert old not in content, old
    data = yaml.safe_load(content)
    custom = {node["type"] for node in walk(data) if str(node.get("type", "")).startswith("custom:")}
    assert custom and all(card.startswith("custom:battmind-") for card in custom), custom
    assert not any(node.get("type") == "heading" for node in walk(data))  # every heading is the bundled heading card
    assert "@@" not in content


def test_every_card_the_dashboard_uses_is_defined_in_the_card_file() -> None:
    js = CARD_FILE.read_text(encoding="utf-8")
    elements = {f"battmind-{name}" for name in re.findall(r"`\$\{P\}-([a-z-]+)`", js)} | set(re.findall(r"'(battmind-[a-z-]+)'", js))
    strategies = {f"battmind-{name}" for name in re.findall(r"ll-strategy-view-\$\{P\}-([a-z-]+)", js)}
    data = yaml.safe_load(render_dashboard(config_for("da"), "battmind", {DEBUG_BUTTON_SWITCH}))
    strategy = {node["strategy"]["type"].removeprefix("custom:") for node in walk(data) if "strategy" in node}
    used = {node["type"].removeprefix("custom:") for node in walk(data) if str(node.get("type", "")).startswith("custom:battmind-")} - strategy
    assert used and used <= elements, used - elements
    assert strategy == {"battmind-effects"} and strategy <= strategies


def test_the_debug_tab_is_a_view_only_while_its_switch_exists() -> None:
    with_switch = views_of(render_dashboard(config_for("da"), "battmind", {DEBUG_BUTTON_SWITCH}))
    assert list(with_switch) == ["overview", "settings", "analysis", "what-if", "effekter"]
    assert with_switch["effekter"] == DEBUG_VIEW
    badge = next(node for node in walk(with_switch["overview"]) if node.get("entity") == DEBUG_BUTTON_SWITCH)
    assert badge["type"] == "entity" and badge["visibility"][0]["state"] == "on"
    without = views_of(render_dashboard(config_for("da"), "battmind", set()))
    assert list(without) == ["overview", "settings", "analysis", "what-if"]
    assert not any(node.get("entity") == DEBUG_BUTTON_SWITCH for node in walk(without["overview"]))


def test_the_charging_rule_card_is_gone_the_status_card_takes_its_place_and_the_charging_history_the_status_place() -> None:
    texts = load_texts("en")
    config = config_for("en")
    config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar"  # the solar graph of the history is kept with solar
    content = render_dashboard(config, "battmind")
    views = views_of(content)
    assert "sensor.battmind_current_charging_rule" not in content
    sections = views["overview"]["sections"]
    status = sections[1]  # the charging rule card was in the second section
    assert status["cards"][0]["type"] == STATUS
    assert not any("charging_history" in card.get("content", "") for card in status["cards"])
    charging_history = sections[2]  # the status section's place
    assert charging_history["column_span"] == 1
    assert [(card["type"], card["content"]) for card in charging_history["cards"]] == [
        (MARKDOWN, "{{ states.sensor.battmind_charging_history.attributes.history }}"),
        (MARKDOWN, "{{ states.sensor.battmind_emoji_description.attributes.description }}"),  # the emoji explanation below it
    ]
    # as in the old design: no Read more on the overview, and no Status heading
    overview = views["overview"]
    assert not any("<details>" in str(node.get("content", "")) for node in walk(overview))
    assert not any(node.get("type") == HEADING for node in walk(overview))
    # the History graphs stay on the analysis page, last and full width
    overview_headings = [card.get("heading") for section in sections for card in section["cards"]]
    assert texts["dashboard.section_history"] not in overview_headings
    history = views["analysis"]["sections"][-1]
    assert history["column_span"] == 4 and history["cards"][0]["heading"] == texts["dashboard.section_history"]
    graphs = [card for card in history["cards"] if card["type"] == CHART]
    assert [card["grid_options"] for card in graphs] == [{"columns": 24, "rows": "auto"}, {"columns": 24}]


def test_the_status_card_reads_the_battery_sensors_the_sign_and_the_price_unit_from_the_entry() -> None:
    config = config_for("en")
    config["home"]["invert_powerwall_watt_flow_entity_id"] = True
    content = render_dashboard(config, "battmind")
    status = next(node for node in walk(yaml.safe_load(content)) if node.get("type") == STATUS)
    entity_ids = config["home"]["entity_ids"]
    live = {"soc": entity_ids["powerwall_battery_level_entity_id"], "battery_power": entity_ids["powerwall_watt_flow_entity_id"],
            "home_power": entity_ids["power_consumption_entity_id"]}
    assert status["live"] == live  # no solar production configured: no solar sensor, not the template's placeholder
    config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar"
    status = next(node for node in walk(yaml.safe_load(render_dashboard(config, "battmind"))) if node.get("type") == STATUS)
    assert status["live"] == {**live, "solar_power": "sensor.solar"}
    assert status["battery_power_invert"] is True
    assert status["price_unit"] == load_texts("en")["ui.common.valuta"]
    # the efficiency curve is drawn against power: it gets the live values as well
    curve = next(node for node in walk(views_of(content)["analysis"]) if node.get("type") == CHART and node.get("header", {}).get("title") == "Efficiency by power")
    assert curve["live"] == {"soc": live["soc"], "battery_power": live["battery_power"]}  # the chart's marker needs only the battery


def test_the_analysis_charts_carry_the_analysis_option_and_the_calendar_follows_the_monthly_savings() -> None:
    texts = load_texts("en")
    views = views_of(render_dashboard(config_for("en"), "battmind"))
    # the History graphs are plain history graphs (their Read more names no analysis effect)
    history = next(section for section in views["analysis"]["sections"] if section["cards"][0].get("heading") == texts["dashboard.section_history"])
    plain = [card for card in history["cards"] if card.get("type") == CHART]
    assert plain and not any(card.get("analysis") for card in plain)
    charts = [node for node in walk(views["analysis"]) if node.get("type") == CHART and not any(node is card for card in plain)]
    assert charts and all(chart.get("analysis") is True for chart in charts)
    for view in ("overview", "settings", "what-if"):
        assert not any(node.get("analysis") for node in walk(views[view]))
    cycles = next(node for node in walk(views["analysis"]) if node.get("type") == CHART and node.get("header", {}).get("title") == texts["dashboard.cycles_savings_title"])
    section = next(section for section in views["analysis"]["sections"] if cycles in section["cards"])
    calendar = next(card for card in section["cards"] if card.get("type") == "custom:battmind-calendar-card")
    assert section["cards"].index(calendar) == section["cards"].index(cycles) + 2  # the read more text sits between them
    assert calendar["entity"] == "sensor.battmind_analysis" and calendar["attribute"] == "scores" and calendar["value_key"] == "saved"
    assert calendar["unit"] == cycles["all_series_config"]["unit"]


def test_the_what_if_progress_is_the_progress_card() -> None:
    what_if = views_of(render_dashboard(config_for("en"), "battmind"))["what-if"]
    progress = [node for node in walk(what_if) if node.get("type") == "custom:battmind-progress-card"]
    assert len(progress) == 1 and progress[0]["entity"] == "sensor.battmind_what_if_progress"


def test_the_template_names_no_third_party_card() -> None:
    template = template_text()
    assert "apexcharts-card" not in template and "config-template-card" not in template and "card_mod" not in template
    assert "custom:mushroom-" not in template and "custom:timer-bar-card" not in template


def test_every_markdown_card_is_the_bundled_one_and_only_the_overview_has_the_h4_rule() -> None:
    """One look for every Read more: the bundled markdown card; the h4 separators only on the overview's plan text."""
    data = yaml.safe_load(template_text())
    assert not any(node.get("type") == "markdown" for node in walk(data))
    with_rule = [node for node in walk(data) if node.get("sections") is True]
    assert len(with_rule) == 1 and with_rule[0]["type"] == "custom:battmind-markdown-card"


def test_analysis_charts_keep_the_card_effects() -> None:
    """The analysis effects (fan, heat map, last year, tiles, average, marks, best month, now marker) are the card's defaults."""
    analysis = views_of(render_dashboard(config_for("en"), "battmind"))["analysis"]
    charts = [node for node in walk(analysis) if node.get("type") == CHART]
    assert charts
    assert all("effects_off" not in chart and chart.get("effects") is not False for chart in charts)


async def _setup_dashboard(hass: HomeAssistant, tmp_path, entry: MockConfigEntry, saved: dict | None) -> None:
    """The dashboard of an entry, set up directly (no entry setup): with a saved copy if given."""
    assert await async_setup_component(hass, "lovelace", {})
    hass.config.config_dir = str(tmp_path)
    if saved is not None:
        await custom_store(hass, entry.entry_id).async_save({"config": saved})
    await async_setup_dashboard(hass, entry, build_config({**OPTIONS, "language": "en"}), PREFIX)


def _repair(hass: HomeAssistant, entry: MockConfigEntry):
    return ir.async_get(hass).async_get_issue(DOMAIN, old_cards_issue(entry.entry_id))


def _entry(template: MockConfigEntry) -> MockConfigEntry:
    entry = MockConfigEntry(domain=template.domain, title=template.title, data=dict(template.data), options={**MOCK_OPTIONS, "dashboard": True})
    return entry


async def test_a_saved_copy_with_old_cards_raises_the_repair(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    entry = _entry(mock_entry)
    entry.add_to_hass(hass)
    await _setup_dashboard(hass, tmp_path, entry, OLD_CARD_SAVED)
    issue = _repair(hass, entry)
    assert issue is not None and issue.translation_key == "dashboard_old_cards"
    assert issue.translation_placeholders == {"prefix": PREFIX}
    assert issue.config_entry_id == entry.entry_id  # removed with the entry


async def test_no_repair_for_an_entry_home_assistant_no_longer_knows(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    """A check that ends after the entry was removed raises nothing: Home Assistant would never clear that repair."""
    entry = _entry(mock_entry)  # not added to Home Assistant
    await _setup_dashboard(hass, tmp_path, entry, OLD_CARD_SAVED)
    assert _repair(hass, entry) is None


@pytest.mark.parametrize("saved", [CLEAN_SAVED, USER_CARDS_SAVED, None], ids=["clean_copy", "own_mushroom_and_card_mod", "no_copy"])
async def test_no_repair_without_the_old_cards(hass: HomeAssistant, tmp_path, mock_entry, saved: dict | None) -> None:
    entry = _entry(mock_entry)
    entry.add_to_hass(hass)
    await _setup_dashboard(hass, tmp_path, entry, saved)
    assert _repair(hass, entry) is None


async def test_saving_and_deleting_the_dashboard_re_evaluates_the_repair(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    entry = _entry(mock_entry)
    entry.add_to_hass(hass)
    await _setup_dashboard(hass, tmp_path, entry, None)
    dashboard = hass.data[LOVELACE_DATA].dashboards[dashboard_url(PREFIX)]
    await dashboard.async_save(OLD_CARD_SAVED)
    assert _repair(hass, entry) is not None
    await dashboard.async_save(CLEAN_SAVED)
    assert _repair(hass, entry) is None
    await dashboard.async_save(OLD_CARD_SAVED)
    assert _repair(hass, entry) is not None
    await dashboard.async_delete()  # back to the generated dashboard: nothing saved, nothing to repair
    assert _repair(hass, entry) is None


async def test_a_reset_of_the_dashboard_clears_the_repair(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    entry = _entry(mock_entry)
    entry.add_to_hass(hass)
    await _setup_dashboard(hass, tmp_path, entry, OLD_CARD_SAVED)
    assert _repair(hass, entry) is not None
    await async_reset_dashboard(hass, PREFIX)
    assert _repair(hass, entry) is None


async def test_a_reset_without_the_dashboard_keeps_the_repair(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    """Without the registered dashboard (another one holds its URL) nothing is reset: the saved copy and its repair stay."""
    entry = _entry(mock_entry)
    entry.add_to_hass(hass)
    await _setup_dashboard(hass, tmp_path, entry, OLD_CARD_SAVED)
    hass.data[LOVELACE_DATA].dashboards.pop(dashboard_url(PREFIX))
    await async_reset_dashboard(hass, PREFIX)
    assert _repair(hass, entry) is not None


async def test_the_repair_goes_when_the_copy_is_clean_on_the_next_setup(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    entry = _entry(mock_entry)
    entry.add_to_hass(hass)
    await _setup_dashboard(hass, tmp_path, entry, OLD_CARD_SAVED)
    assert _repair(hass, entry) is not None
    await custom_store(hass, entry.entry_id).async_save({"config": CLEAN_SAVED})
    await async_setup_dashboard(hass, entry, build_config({**OPTIONS, "language": "en"}), PREFIX)
    assert _repair(hass, entry) is None


async def test_turning_the_dashboard_option_off_clears_the_repair(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    entry = _entry(mock_entry)
    entry.add_to_hass(hass)
    await _setup_dashboard(hass, tmp_path, entry, OLD_CARD_SAVED)
    assert _repair(hass, entry) is not None
    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard": False})
    set_source_states(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _repair(hass, entry) is None
    await async_unload_and_join(hass, entry)


async def test_removing_the_entry_clears_the_repair(hass: HomeAssistant, tmp_path, mock_entry) -> None:
    entry = _entry(mock_entry)
    entry.add_to_hass(hass)
    await _setup_dashboard(hass, tmp_path, entry, OLD_CARD_SAVED)
    assert _repair(hass, entry) is not None
    remove_issues(hass, entry.entry_id)
    assert _repair(hass, entry) is None


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_every_language_has_the_repair_texts(language: str) -> None:
    issue = json.loads((ROOT / "custom_components" / "battmind" / "translations" / f"{language}.json").read_text(encoding="utf-8"))["issues"]["dashboard_old_cards"]
    assert issue["title"] and issue["description"] and "{prefix}" in issue["title"]
    assert "Mushroom" not in issue["description"] and "card-mod" not in issue["description"]


@pytest.mark.parametrize("days", [0, 1, 15, 16, 30])
def test_the_hindsight_score_table_folds_the_days_after_the_newest_15(days: int) -> None:
    """15 days or fewer: one table. More: the 15 newest, then the older days in a collapsed list with its own header."""
    import jinja2

    texts = load_texts("en")
    views = views_of(render_dashboard(config_for("en"), "battmind"))
    card = next(node for node in walk(views["analysis"]) if node.get("type") == MARKDOWN and "score_rows_shown" in node.get("content", ""))
    scores = [{"date": f"2026-11-{day:02d}", "score": 0.8, "saved": 1.0, "possible": 2.0} for day in range(1, days + 1)]
    attributes = {"scores": scores, "score_30": 0.8, "score_days": days, "score_missing": {}}
    states = {"sensor": {"battmind_analysis": {"attributes": attributes}}}
    text = jinja2.Environment().from_string(card["content"]).render(states=states)
    rows = [line for line in text.splitlines() if re.match(r"\| \d\d/\d\d \|", line)]
    assert len(rows) == days
    older = texts["dashboard.score_older"]
    if days <= 15:
        assert "<details" not in text and "</details>" not in text
        return
    folded = days - 15
    assert text.count("<details>") == 1 and text.count("</details>") == 1
    assert f"<summary>{older} ({folded})</summary>" in text
    before, inside = text.split("<details>")
    assert before.endswith("\n\n") and len(re.findall(r"^\| \d\d/\d\d \|", before, re.M)) == 15
    assert len(re.findall(r"^\| \d\d/\d\d \|", inside, re.M)) == folded
    assert "|:---|---:|---:|---:|:---|" in before and "|:---|---:|---:|---:|:---|" in inside  # the header is repeated
    assert "\n\n</details>" in text
    assert rows[0].startswith(f"| {days:02d}/11 |")  # newest first
