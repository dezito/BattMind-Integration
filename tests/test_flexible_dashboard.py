"""The flexible loads on a home battery's dashboard: their section in the settings view, one card per load, the entity ids from
the entity registry, the translated status, what the Read more covers, and the refresh when a load changes."""
from __future__ import annotations

import ast
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED, RegistryEntryDisabler
from homeassistant.helpers.template import Template
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import CONF_ENTITY_PREFIX, DOMAIN, FLEXIBLE_DEFAULTS, LANGUAGES, build_config
from custom_components.battmind.management.dashboard_build import (
    FLEXIBLE_REASONS,
    FLEXIBLE_STATUSES,
    FlexibleView,
    async_listen_flexible_registry,
    async_refresh_flexible_dashboards,
    dashboard_url,
    flexible_views,
    render_dashboard,
)
from custom_components.battmind.management.dashboard_build import setup as dashboard_setup
from custom_components.battmind.utils import flexible as planner
from custom_components.battmind.utils.formatting import load_texts

from .engine_helpers import OPTIONS

RUN_NOW = "binary_sensor.pool_run_now"
RUN = {"run_now": RUN_NOW, "next_start": "sensor.pool_next_start", "remaining": "sensor.pool_remaining"}
POWER = {**RUN, "planned_cost": "sensor.pool_planned_cost", "planned_energy": "sensor.pool_planned_energy"}
LABEL_KEYS = ("planning", "status", "reason", "run_now", "next_start", "remaining", "planned_cost", "planned_energy", "window", "hours")
ENTITY_NAMES = {"planning": ("switch", "flexible_planning"), "run_now": ("binary_sensor", "flexible_run_now"), "next_start": ("sensor", "flexible_next_start"), "remaining": ("sensor", "flexible_remaining"), "planned_cost": ("sensor", "flexible_planned_cost"), "planned_energy": ("sensor", "flexible_planned_energy")}
ROOT = Path(__file__).parents[1] / "custom_components" / "battmind"
JS = ROOT / "frontend" / "battmind-cards.js"
PLANNER = ROOT / "utils" / "flexible"
COORDINATOR = ROOT / "coordinator" / "flexible"


def _content(language: str = "en", flexible=(), prefix: str = "battmind") -> str:
    return render_dashboard(build_config({**OPTIONS, "language": language}), prefix, flexible=flexible)


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _section(content: str, language: str = "en") -> dict | None:
    """The flexible section of the settings view (None when there is none)."""
    heading = load_texts(language)["dashboard.section_flexible"]
    settings = yaml.safe_load(content)["views"][1]
    return next((section for section in settings["sections"] if any(card.get("heading") == heading for card in section["cards"])), None)


def _cards(content: str, language: str = "en") -> list[dict]:
    """The load cards: the markdown cards of the section after its Read more."""
    section = _section(content, language)
    return [] if section is None else [card for card in section["cards"] if card["type"] == "custom:battmind-markdown-card"][1:]


def _card_text(content: str, language: str = "en") -> str:
    """The text of the load cards only (the Read more of the section names every label, so it is left out)."""
    return "\n".join(card["content"] for card in _cards(content, language))


def _render(hass: HomeAssistant, content: str) -> str:
    return Template(_cards(content)[0]["content"], hass).async_render()


def test_no_flexible_load_leaves_no_trace_in_any_language() -> None:
    for language in LANGUAGES:
        texts = load_texts(language)
        content = _content(language)
        assert texts["dashboard.group_flexible"] not in content
        assert texts["dashboard.section_flexible"] not in content
        assert "FLEXID" not in content and "@@" not in content
        # a load without a run-now entity (or none disabled) is the same as none
        assert _content(language, [FlexibleView("Pool", {}, False)]) == content


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_section_is_a_group_of_its_own_after_power_for_other_consumers(language: str) -> None:
    texts = load_texts(language)
    settings = yaml.safe_load(_content(language, [FlexibleView("Pool", RUN, False)]))["views"][1]
    headings = [card.get("heading") for section in settings["sections"] for card in section.get("cards", ())]
    group = headings.index(texts["dashboard.group_flexible"])
    assert headings[group + 1] == texts["dashboard.section_flexible"]
    assert headings.index(texts["dashboard.section_other_consumers"]) < group < headings.index(texts["dashboard.group_settings_checks"])


def test_two_loads_with_other_prefixes_use_their_own_ids() -> None:
    content = _content(flexible=[FlexibleView("Pool", RUN, False), FlexibleView("Heater", {"run_now": "binary_sensor.heater_on"}, False)])
    assert "binary_sensor.pool_run_now" in content and "binary_sensor.heater_on" in content
    assert "FLEXID" not in content


def test_a_flexible_id_with_the_battery_prefix_inside_is_not_renamed_by_the_prefix_swap() -> None:
    """A battery with another prefix renames its own entities only: a flexible load's id that starts with battmind_ stays."""
    content = _content(prefix="home", flexible=[FlexibleView("Pool", {"run_now": "binary_sensor.battmind_pool_run_now"}, False)])
    assert "binary_sensor.battmind_pool_run_now" in content
    assert "binary_sensor.home_pool_run_now" not in content
    assert "sensor.home_extra_consumption" in content  # the battery's own entities do follow the prefix


def test_a_renamed_entity_id_is_followed() -> None:
    content = _content(flexible=[FlexibleView("Pool", {**RUN, "run_now": "binary_sensor.my_pump_on"}, False)])
    assert "binary_sensor.my_pump_on" in content and RUN_NOW not in content


def test_missing_rows_are_left_out() -> None:
    texts = load_texts("en")
    text = _card_text(_content(flexible=[FlexibleView("Pool", {"run_now": RUN_NOW}, False)]))
    assert "sensor.pool_next_start" not in text and texts["dashboard.flex_label_next_start"] not in text
    assert "sensor.pool_remaining" not in text and texts["dashboard.flex_label_remaining"] not in text
    assert RUN_NOW in text


def test_a_load_without_its_run_now_entity_has_no_card_and_no_section() -> None:
    content = _content(flexible=[FlexibleView("Pool", {"next_start": "sensor.pool_next_start"}, False)])
    assert _section(content) is None and "sensor.pool_next_start" not in content


def test_a_leftover_token_never_reaches_the_dashboard() -> None:
    for language in LANGUAGES:
        content = _content(language, [FlexibleView("Pool", POWER, True), FlexibleView("Water", {"run_now": "binary_sensor.water_run_now"}, False)])
        assert "FLEXID" not in content and "@@" not in content


def _strings(node: ast.AST) -> set[str]:
    """The reason strings of a node: literals, and the planner's STATUS_ constants the coordinator uses for them (STATUS_PAUSED)."""
    codes: set[str] = set()
    for item in ast.walk(node):
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            codes.add(item.value)
        elif isinstance(item, ast.Name) and item.id.startswith("STATUS_"):
            codes.add(getattr(planner, item.id))
    return codes

def _target_name(target: ast.AST) -> str:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return ""


def _planner_reason_codes() -> set[str]:
    """Every reason code the planner and the coordinator can give, read from their source: the reason argument of result()
    and of _show(), the codes of settings_errors() and _battery(), and every value assigned to a reason."""
    codes: set[str] = set()
    for path in (*PLANNER.glob("*.py"), *COORDINATOR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name == "append" and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "errors":
                    codes |= _strings(node.args[0])  # settings_errors()
                elif name == "result" and len(node.args) >= 3:
                    codes |= _strings(node.args[2])
                elif name == "_show" and len(node.args) >= 2:
                    codes |= _strings(node.args[1])
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple) and len(node.value.elts) == 2:
                codes |= _strings(node.value.elts[1])  # _battery(): (provider, reason)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any("reason" in _target_name(target) for target in targets):
                    codes |= _strings(node.value)
    return codes


def test_every_status_and_reason_code_of_the_planner_is_listed_and_translated_in_every_language() -> None:
    statuses = {value for name, value in vars(planner).items() if name.startswith("STATUS_")}
    assert statuses == set(FLEXIBLE_STATUSES)
    assert _planner_reason_codes() == set(FLEXIBLE_REASONS)
    for language in LANGUAGES:
        texts = load_texts(language)
        assert {key for key in texts if key.startswith("dashboard.flex_status_")} == {f"dashboard.flex_status_{code}" for code in FLEXIBLE_STATUSES}, language
        assert {key for key in texts if key.startswith("dashboard.flex_reason_")} == {f"dashboard.flex_reason_{code}" for code in FLEXIBLE_REASONS}, language
        assert all(texts[f"dashboard.flex_status_{code}"] for code in FLEXIBLE_STATUSES), language
        assert all(texts[f"dashboard.flex_reason_{code}"] for code in FLEXIBLE_REASONS), language


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_status_and_reason_codes_are_translated_with_a_fallback_to_the_raw_value(language: str) -> None:
    texts = load_texts(language)
    text = _cards(_content(language, [FlexibleView("Pool", RUN, False)]), language)[0]["content"]
    for code in FLEXIBLE_STATUSES:
        assert f"'{code}': '{texts[f'dashboard.flex_status_{code}']}'" in text
        assert texts[f"dashboard.flex_status_{code}"] != code
    for code in FLEXIBLE_REASONS:
        assert f"'{code}': '{texts[f'dashboard.flex_reason_{code}']}'" in text
    # an unknown code is shown as it is: the map's default is the raw state attribute
    assert ".get(state_attr('binary_sensor.pool_run_now', 'status'), state_attr('binary_sensor.pool_run_now', 'status') or '–')" in text


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_translated_words_have_no_quotes_that_break_the_jinja(language: str) -> None:
    texts = load_texts(language)
    for key, value in texts.items():
        if key.startswith(("dashboard.flex_status_", "dashboard.flex_reason_", "dashboard.flex_label_")):
            assert "'" not in value and '"' not in value and "{" not in value, (language, key)


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_read_more_names_every_label_the_card_shows(language: str) -> None:
    texts = load_texts(language)
    help_text = texts["dashboard.help_flexible"]
    section = _section(_content(language, [FlexibleView("Pool", POWER, True)]), language)
    read_more = next(card["content"] for card in section["cards"] if card.get("type") == "custom:battmind-markdown-card" and "<details>" in card["content"])
    assert "@@" not in read_more and help_text in read_more
    for key in LABEL_KEYS:
        assert f"**{texts[f'dashboard.flex_label_{key}']}**" in help_text, (language, key)
    # the names of the entities are the ones the translations give them (the entity names of the flexible sensors)
    translations = json.loads((ROOT / "translations" / f"{language}.json").read_text(encoding="utf-8"))["entity"]
    for key, (platform, entity) in ENTITY_NAMES.items():
        assert texts[f"dashboard.flex_label_{key}"] == translations[platform][entity]["name"], (language, key)


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_flexible_texts_are_in_every_language(language: str) -> None:
    da = load_texts("da")
    texts = load_texts(language)
    keys = [key for key in da if key.startswith(("dashboard.flex_", "dashboard.group_flexible", "dashboard.section_flexible", "dashboard.help_flexible"))]
    assert keys and all(key in texts and texts[key] for key in keys)


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_read_more_has_real_line_breaks_not_escaped_ones(language: str) -> None:
    help_text = load_texts(language)["dashboard.help_flexible"]
    assert "\\n" not in help_text, language
    assert "\n\n" in help_text, language

def _battery(hass: HomeAssistant, prefix: str) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ENTITY_PREFIX: prefix}, options={**FLEXIBLE_DEFAULTS})
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    return entry


def _flexible_load(hass: HomeAssistant, battery: MockConfigEntry, prefix: str, title: str = "BattMind – Pool",
                   state: ConfigEntryState = ConfigEntryState.LOADED, **options) -> MockConfigEntry:
    load = MockConfigEntry(
        domain=DOMAIN, title=title, data={"flexible_load": True, CONF_ENTITY_PREFIX: prefix},
        options={**FLEXIBLE_DEFAULTS, "name": title.removeprefix("BattMind – "), "battery_entry_id": battery.entry_id, **options},
    )
    load.add_to_hass(hass)
    load.mock_state(hass, state)
    return load


async def test_flexible_views_follow_the_registry_and_the_battery(hass: HomeAssistant) -> None:
    battery = _battery(hass, "home")
    other = _battery(hass, "cellar")
    load = _flexible_load(hass, battery, "pool")
    failed = _flexible_load(hass, battery, "heater", "BattMind – Heater", ConfigEntryState.SETUP_ERROR)
    registry = er.async_get(hass)
    registry.async_get_or_create("binary_sensor", DOMAIN, f"{load.entry_id}_run_now", config_entry=load, suggested_object_id="pool_run_now")
    registry.async_get_or_create("sensor", DOMAIN, f"{load.entry_id}_next_start", config_entry=load, suggested_object_id="pool_next_start")
    # the planned cost of a load without a power is registered too (an old entity): it is still not in the ids
    registry.async_get_or_create("sensor", DOMAIN, f"{load.entry_id}_planned_cost", config_entry=load, suggested_object_id="pool_planned_cost")
    registry.async_get_or_create("binary_sensor", DOMAIN, f"{failed.entry_id}_run_now", config_entry=failed, suggested_object_id="heater_run_now")

    views = flexible_views(hass, battery.entry_id)
    assert [(view.title, dict(view.ids), view.power) for view in views] == [
        ("Pool", {"run_now": RUN_NOW, "next_start": "sensor.pool_next_start"}, False),
    ]
    assert flexible_views(hass, other.entry_id) == []  # another battery's load
    assert flexible_views(hass, battery.entry_id, exclude_entry_id=load.entry_id) == []  # while it unloads

    registry.async_update_entity(RUN_NOW, new_entity_id="binary_sensor.my_pump_on")
    assert dict(flexible_views(hass, battery.entry_id)[0].ids)["run_now"] == "binary_sensor.my_pump_on"

    registry.async_update_entity("sensor.pool_next_start", disabled_by=RegistryEntryDisabler.USER)
    assert "next_start" not in dict(flexible_views(hass, battery.entry_id)[0].ids)

    hass.config_entries.async_update_entry(load, options={**load.options, "power_kw": 1.5})
    assert flexible_views(hass, battery.entry_id)[0].power is True


async def test_a_view_is_titled_with_the_loads_own_name_not_the_entry_title(hass: HomeAssistant) -> None:
    """The entry title starts with "BattMind – " (the device); on the battery's own dashboard and overview that is redundant."""
    battery = _battery(hass, "home")
    load = _flexible_load(hass, battery, "pool", "BattMind – Pool pump")
    assert [view.title for view in flexible_views(hass, battery.entry_id)] == ["Pool pump"]
    hass.config_entries.async_update_entry(load, options={**load.options, "name": "  "})  # no name: the entry title is shown
    assert [view.title for view in flexible_views(hass, battery.entry_id)] == ["BattMind – Pool pump"]


class _FakeDashboard:
    """Stands in for BattMindDashboard: the refresh only reads its entry id and tells the frontend of a change."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id
        self.updated = 0

    def _config_updated(self) -> None:
        self.updated += 1


def _shown_battery(hass: HomeAssistant, prefix: str, state: ConfigEntryState = ConfigEntryState.LOADED) -> tuple[MockConfigEntry, _FakeDashboard]:
    battery = MockConfigEntry(domain=DOMAIN, data={CONF_ENTITY_PREFIX: prefix}, options={**FLEXIBLE_DEFAULTS})
    battery.runtime_data = SimpleNamespace(config={"dashboard": True}, prefix=prefix)
    battery.add_to_hass(hass)
    battery.mock_state(hass, state)
    return battery, _FakeDashboard(battery.entry_id)


@pytest.fixture
def lovelace(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(dashboard_setup, "BattMindDashboard", _FakeDashboard)
    dashboards: dict[str, _FakeDashboard] = {}
    hass.data[LOVELACE_DATA] = SimpleNamespace(dashboards=dashboards)
    return dashboards


async def test_a_refresh_writes_each_shown_battery_and_tells_the_frontend_only_on_change(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, lovelace) -> None:
    battery, dashboard = _shown_battery(hass, "home")
    _, hidden = _shown_battery(hass, "cellar", ConfigEntryState.NOT_LOADED)
    lovelace[dashboard_url("home")] = dashboard
    lovelace[dashboard_url("cellar")] = hidden
    calls: list[tuple[str, str | None]] = []
    changed = False

    async def fake_write(hass_, entry, config, prefix, exclude_entry_id=None) -> bool:
        calls.append((prefix, exclude_entry_id))
        return changed

    monkeypatch.setattr(dashboard_setup, "_async_write_dashboard", fake_write)
    await async_refresh_flexible_dashboards(hass, exclude_entry_id="unloading")
    assert calls == [("home", "unloading")]  # the battery that is not loaded is not written
    assert dashboard.updated == 0

    changed = True
    await async_refresh_flexible_dashboards(hass)
    assert dashboard.updated == 1


async def test_a_dashboard_failure_is_logged_and_never_breaks_the_flexible_load(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, lovelace, caplog) -> None:
    _, dashboard = _shown_battery(hass, "home")
    lovelace[dashboard_url("home")] = dashboard

    async def failing_write(*args, **kwargs) -> bool:
        raise RuntimeError("disk full")

    monkeypatch.setattr(dashboard_setup, "_async_write_dashboard", failing_write)
    caplog.set_level(logging.ERROR)
    await async_refresh_flexible_dashboards(hass)  # no exception
    assert "Could not update the BattMind dashboard" in caplog.text
    assert dashboard.updated == 0


async def test_one_registry_listener_serves_every_flexible_load_and_is_released_with_the_last(hass: HomeAssistant) -> None:
    battery = _battery(hass, "home")
    first = _flexible_load(hass, battery, "pool")
    second = _flexible_load(hass, battery, "water", "BattMind – Water")
    before = hass.bus.async_listeners().get(EVENT_ENTITY_REGISTRY_UPDATED, 0)
    unsubscribe_first = async_listen_flexible_registry(hass, first)
    unsubscribe_second = async_listen_flexible_registry(hass, second)
    assert hass.bus.async_listeners().get(EVENT_ENTITY_REGISTRY_UPDATED, 0) == before + 1
    unsubscribe_first()
    assert hass.bus.async_listeners().get(EVENT_ENTITY_REGISTRY_UPDATED, 0) == before + 1
    unsubscribe_second()
    assert hass.bus.async_listeners().get(EVENT_ENTITY_REGISTRY_UPDATED, 0) == before


async def test_a_renamed_or_disabled_load_entity_refreshes_once_and_other_entities_do_not(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    battery = _battery(hass, "home")
    load = _flexible_load(hass, battery, "pool")
    registry = er.async_get(hass)
    registry.async_get_or_create("binary_sensor", DOMAIN, f"{load.entry_id}_run_now", config_entry=load, suggested_object_id="pool_run_now")
    registry.async_get_or_create("sensor", DOMAIN, f"{load.entry_id}_next_start", config_entry=load, suggested_object_id="pool_next_start")
    registry.async_get_or_create("sensor", "other_integration", "unrelated", suggested_object_id="other_sensor")
    refreshes: list[int] = []

    async def fake_refresh(hass_, exclude_entry_id=None) -> None:
        refreshes.append(1)

    monkeypatch.setattr(dashboard_setup, "async_refresh_flexible_dashboards", fake_refresh)
    unsubscribe = async_listen_flexible_registry(hass, load)
    registry.async_update_entity("sensor.other_sensor", new_entity_id="sensor.renamed_other")
    await hass.async_block_till_done()
    assert refreshes == []
    registry.async_update_entity(RUN_NOW, new_entity_id="binary_sensor.my_pump_on")
    await hass.async_block_till_done()
    assert refreshes == [1]
    registry.async_update_entity("sensor.pool_next_start", disabled_by=RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    assert refreshes == [1, 1]
    unsubscribe()


async def test_the_dashboard_write_lock_is_one_per_home_assistant(hass: HomeAssistant) -> None:
    assert dashboard_setup._dashboard_lock(hass) is dashboard_setup._dashboard_lock(hass)


async def test_a_flexible_load_refreshes_the_dashboards_when_it_is_set_up_and_unloaded(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    import custom_components.battmind as integration

    calls: list[str | None] = []

    async def fake_refresh(hass_, exclude_entry_id=None) -> None:
        calls.append(exclude_entry_id)

    monkeypatch.setattr(integration, "async_refresh_flexible_dashboards", fake_refresh)
    load = MockConfigEntry(
        domain=DOMAIN, title="BattMind – Pool", data={"flexible_load": True, CONF_ENTITY_PREFIX: "pool"},
        options={**FLEXIBLE_DEFAULTS, "name": "Pool", "battery_entry_id": "no-battery-yet"},
    )
    load.add_to_hass(hass)
    assert await hass.config_entries.async_setup(load.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == [None]  # the set-up refresh: nothing is excluded

    assert await hass.config_entries.async_unload(load.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == [None, load.entry_id]  # the unload refreshes without the load that goes away


async def test_two_refreshes_at_once_write_one_after_the_other(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    seen: list[int] = []

    async def fake_locked(hass_, entry, config, prefix, exclude_entry_id) -> bool:
        nonlocal active
        active += 1
        seen.append(active)  # more than one writer inside at a time would show as 2
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        active -= 1
        return True

    monkeypatch.setattr(dashboard_setup, "_async_write_locked", fake_locked)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ENTITY_PREFIX: "home"})
    await asyncio.gather(
        dashboard_setup._async_write_dashboard(hass, entry, {}, "home"),
        dashboard_setup._async_write_dashboard(hass, entry, {}, "home"),
    )
    assert seen == [1, 1]


def _entities(content: str, language: str = "en") -> list[dict]:
    """The entities cards of the flexible sections: one per flexible load, before its markdown card."""
    section = _section(content, language)
    return [] if section is None else [card for card in section["cards"] if card["type"] == "entities"]


def _rows(content: str, language: str = "en") -> list[dict]:
    return [row for card in _entities(content, language) for row in card["entities"]]


def test_one_card_per_flexible_load_in_its_order() -> None:
    content = _content(flexible=[FlexibleView("Pool", RUN, False), FlexibleView("Water", {"run_now": "binary_sensor.water_run_now"}, False)])
    assert [card["title"] for card in _entities(content)] == ["Pool", "Water"]
    cards = _cards(content)
    assert "state_attr('binary_sensor.pool_run_now', 'status')" in cards[0]["content"]
    assert "state_attr('binary_sensor.water_run_now', 'status')" in cards[1]["content"]
    assert all(card["grid_options"] == {"columns": "full"} for card in cards + _entities(content))


def test_the_entity_rows_are_the_entities_the_load_has() -> None:
    texts = load_texts("en")
    rows = _rows(_content(flexible=[FlexibleView("Pool", POWER, True)]))
    assert [row["entity"] for row in rows] == [RUN_NOW, "sensor.pool_next_start", "sensor.pool_remaining", "sensor.pool_planned_cost", "sensor.pool_planned_energy"]
    assert [row["name"] for row in rows] == [texts[f"dashboard.flex_label_{key}"] for key in ("run_now", "next_start", "remaining", "planned_cost", "planned_energy")]


def test_power_rows_only_with_a_power() -> None:
    texts = load_texts("en")
    without = [row["entity"] for row in _rows(_content(flexible=[FlexibleView("Pool", POWER, False)]))]
    assert without == [RUN_NOW, "sensor.pool_next_start", "sensor.pool_remaining"]  # even with ids: no power, no planned rows
    with_power = _rows(_content(flexible=[FlexibleView("Pool", POWER, True)]))
    assert [row["entity"] for row in with_power][-2:] == ["sensor.pool_planned_cost", "sensor.pool_planned_energy"]
    assert with_power[-1]["name"] == texts["dashboard.flex_label_planned_energy"]
    assert "pool_planned" not in _card_text(_content(flexible=[FlexibleView("Pool", POWER, False)]))


def test_a_missing_entity_has_no_row() -> None:
    rows = _rows(_content(flexible=[FlexibleView("Pool", {"run_now": RUN_NOW}, False)]))
    assert [row["entity"] for row in rows] == [RUN_NOW]


def test_unknown_and_unavailable_values_show_a_dash() -> None:
    text = _cards(_content(flexible=[FlexibleView("Pool", POWER, True)]))[0]["content"]
    assert "not in ['unknown', 'unavailable']" in text
    assert "'–'" in text


async def test_the_markdown_shows_the_next_run_from_start_to_end(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    texts = load_texts("en")
    content = _content(flexible=[FlexibleView("Pool", POWER, True)])
    hass.states.async_set(RUN_NOW, "on", {
        "status": "planned", "reason": "need_covered", "window_start": "2026-12-19T08:00:00+00:00",
        "window_end": "2026-12-19T20:00:00+00:00", "done_hours": 1.0, "planned_hours": 2.5,
    })
    hass.states.async_set("sensor.pool_next_start", "2026-12-19T13:30:00+00:00", {"next_end": "2026-12-19T16:30:00+00:00"})
    text = _render(hass, content)
    assert f"- **{texts['dashboard.flex_label_status']}:** {texts['dashboard.flex_status_planned']}" in text
    assert f"- **{texts['dashboard.flex_label_reason']}:** {texts['dashboard.flex_reason_need_covered']}" in text
    assert f"- **{texts['dashboard.flex_label_next_start']}:** 2026-12-19 14:30–17:30" in text  # local time, the end on the same day
    assert "09:00 – 21:00" in text  # the window in local time
    assert "1.0 / 2.5" in text
    assert "Run now" not in text and "12.4" not in text  # the entities show those, not the Markdown


async def test_a_next_run_over_midnight_shows_the_end_date(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    texts = load_texts("en")
    content = _content(flexible=[FlexibleView("Pool", RUN, False)])
    hass.states.async_set(RUN_NOW, "off", {"status": "planned", "reason": "need_covered"})
    hass.states.async_set("sensor.pool_next_start", "2026-12-20T22:00:00+00:00", {"next_end": "2026-12-21T02:00:00+01:00"})
    text = _render(hass, content)
    assert f"- **{texts['dashboard.flex_label_next_start']}:** 2026-12-20 23:00–2026-12-21 02:00" in text


async def test_unknown_states_and_missing_attributes_show_a_dash(hass: HomeAssistant) -> None:
    texts = load_texts("en")
    content = _content(flexible=[FlexibleView("Pool", POWER, True)])
    hass.states.async_set(RUN_NOW, "unavailable")
    hass.states.async_set("sensor.pool_next_start", "unknown")
    text = _render(hass, content)
    for label in ("status", "reason", "next_start", "window"):
        assert f"- **{texts[f'dashboard.flex_label_{label}']}:** –" in text, label
    assert f"- **{texts['dashboard.flex_label_hours']}:** – / –" in text


async def test_a_known_start_without_an_end_shows_a_dash(hass: HomeAssistant) -> None:
    texts = load_texts("en")
    content = _content(flexible=[FlexibleView("Pool", RUN, False)])
    hass.states.async_set(RUN_NOW, "off")
    hass.states.async_set("sensor.pool_next_start", "2026-12-20T00:00:00+00:00", {"next_end": None})
    assert f"- **{texts['dashboard.flex_label_next_start']}:** –" in _render(hass, content)


async def test_invalid_settings_and_an_unknown_code_are_shown(hass: HomeAssistant) -> None:
    texts = load_texts("en")
    content = _content(flexible=[FlexibleView("Pool", RUN, False)])
    hass.states.async_set(RUN_NOW, "off", {"status": "invalid_settings", "reason": "invalid_hours"})
    text = _render(hass, content)
    assert f"- **{texts['dashboard.flex_label_status']}:** {texts['dashboard.flex_status_invalid_settings']}" in text
    assert f"- **{texts['dashboard.flex_label_reason']}:** {texts['dashboard.flex_reason_invalid_hours']}" in text
    hass.states.async_set(RUN_NOW, "off", {"status": "some_new_code", "reason": "other_new_code"})
    text = _render(hass, content)
    assert "some_new_code" in text and "other_new_code" in text


def test_the_title_is_plain_text_in_the_entities_card() -> None:
    entity = _entities(_content(flexible=[FlexibleView("{{ 1+1 }}{% if x %}{#", {"run_now": RUN_NOW}, False)]))[0]
    assert entity["title"] == "{{ 1+1 }}{% if x %}{#"  # the entities card does not render templates


def test_the_cards_are_the_bundled_ones_and_exist_in_the_frontend() -> None:
    section = _section(_content(flexible=[FlexibleView("Pool", POWER, True)]))
    types = {node["type"] for node in _walk(section) if "type" in node and node["type"] != "grid"}
    assert types <= {"custom:battmind-heading-card", "custom:battmind-markdown-card", "entities"}
    js = JS.read_text(encoding="utf-8")
    assert "prefix: 'battmind'" in js
    assert "`${P}-markdown-card`" in js and "`${P}-heading-card`" in js


async def test_the_planning_switch_is_found_in_the_registry_and_a_renamed_switch_is_followed(hass: HomeAssistant) -> None:
    battery = _battery(hass, "home")
    load = _flexible_load(hass, battery, "pool")
    registry = er.async_get(hass)
    registry.async_get_or_create("switch", DOMAIN, f"{load.entry_id}_planning", config_entry=load, suggested_object_id="pool_planning")
    (view,) = flexible_views(hass, battery.entry_id)
    assert view.ids["planning"] == "switch.pool_planning"
    registry.async_update_entity("switch.pool_planning", new_entity_id="switch.pool_pump_planning")
    (view,) = flexible_views(hass, battery.entry_id)
    assert view.ids["planning"] == "switch.pool_pump_planning"
