"""Generated sidebar dashboard: the bundled template mapped onto one BattMind instance.

The template (dashboard/battmind.yaml) is written for the prefix ``battmind`` and the
author's price/solar entities. The price chart, one for every price integration, is a file of its own
(dashboard/price_chart.yaml) that the template includes with a ``# @include`` line.
At setup it is rewritten for this config entry:

* own entities ``<platform>.battmind_*`` -> ``<platform>.<prefix>_*``
* external entities (Energi Data Service, Strømligning, Solcast) -> the configured ones
* cards bound to an external entity that is not configured are removed
* the switches and settings of rules that need an unsupported battery action are removed
* a group heading of the analysis or settings view left without sections below it is removed (``_drop_empty_groups``)
* ``@@key@@`` placeholders -> ``dashboard.key`` of texts/<language>.json (BattMind's language),
  ``@@forecast_span@@`` -> days_to_predict - 0.5 days,
  ``@@valuta@@`` / ``@@valuta_kwh@@`` -> the currency of Home Assistant (also the status card's ``price_unit``)
* the status card's ``battery_power_invert`` -> the battery's sign setting (``invert_powerwall_watt_flow_entity_id``);
  its ``live`` sensors are the template's battery level, battery power, house consumption and solar production sensors,
  mapped like any other entity (a sensor that is not configured is left out)
* the debug tab (``custom:battmind-effects``) is a view only while ``input_boolean.dezito_show_debug_button`` exists

The result is written to .storage and served as a Lovelace dashboard that can be edited in
the UI: once the user saves it, the saved copy is shown instead of the generated one until
it is reset (reset_dashboard button, or deleting the config in the raw configuration editor).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml

from homeassistant.components import frontend
from homeassistant.components.lovelace import dashboard as lovelace_dashboard
from homeassistant.components.lovelace.const import LOVELACE_DATA, MODE_STORAGE
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.json import cached_json_fragment, json_fragment
from homeassistant.helpers.storage import Store

from ..const import (
    DOMAIN,
    FLEXIBLE_DEFAULTS,
    FLEXIBLE_NEXT_START_KEY,
    FLEXIBLE_POWER_SENSOR_KEYS,
    FLEXIBLE_REMAINING_KEY,
    FLEXIBLE_PLANNING_KEY,
    FLEXIBLE_RUN_NOW_KEY,
    WHAT_IF_SOLAR_INPUTS,
    dashboard_icon,
    is_battery_entry,
    is_flexible_entry,
    normalize_language,
    unsupported_actions,
    unsupported_switches,
)
from ..utils.flexible_fuse import FUSE_REASONS, FUSE_STATUSES
from ..utils.flexible_options import flexible_fuse, flexible_power
from ..utils.formatting import load_texts
from ..utils.solar_forecast import KEY_SEMANTICS
from ..prices import price_chart_provider_name, price_dashboard_entities
from .dependency_checks import ISSUE_OLD_CARDS

_LOGGER = logging.getLogger(__name__)

TEMPLATE = Path(__file__).parent.parent / "dashboard" / "battmind.yaml"
# the bundled cards (frontend/battmind-cards.js) and Home Assistant's own heading and markdown cards
HEADING_TYPES = ("heading", "custom:battmind-heading-card")
MARKDOWN_TYPES = ("markdown", "custom:battmind-markdown-card")
STATUS_CARD = "custom:battmind-status-card"
# the flexible loads of a battery: one card each in the settings view's own group. FLEXIBLE_SECTION_HEADINGS are removed with
# their group when no enabled flexible load names this battery. Entity ids come from the entity registry (unique id
# <entry_id>_<key>), so an id the user renamed is followed; the cards hold tokens that are replaced after the prefix swap.
FLEXIBLE_SECTION_HEADINGS = ("@@group_flexible@@", "@@section_flexible@@")
FLEXIBLE_STATUSES = ("planned", "done", "waiting", "prices_pending", "no_prices", "insufficient_window", "invalid_settings", "paused")
FLEXIBLE_REASONS = (
    "need_covered", "min_run_lock", "no_real_prices", "window_not_priced", "waiting_for_prices", "waiting_for_prices_constraints",
    "continue_running_block", "window_too_short", "no_starts_left", "work_budget", "invalid_hours", "invalid_window",
    "invalid_min_run", "invalid_max_starts", "starting", "no_battery", "battery_not_loaded", "no_price_provider", "error", "invalid_settings",
    "paused",
)
FLEXIBLE_ROWS = (FLEXIBLE_PLANNING_KEY, FLEXIBLE_RUN_NOW_KEY, FLEXIBLE_NEXT_START_KEY, FLEXIBLE_REMAINING_KEY, *FLEXIBLE_POWER_SENSOR_KEYS)
DEBUG_VIEW = {"title": "Effekter", "path": "effekter", "icon": "mdi:creation", "strategy": {"type": "custom:battmind-effects"}}

_INCLUDE = re.compile(r"^(?P<indent> *)# @include (?P<name>\S+) *$", re.MULTILINE)
_OWN_ENTITY = re.compile(r"\b(sensor|binary_sensor|switch|number|select|text|button|datetime|time)\.battmind_")
_PLACEHOLDER = re.compile(r"@@(\w+)@@")
_SOLCAST_DAYS = ("tomorrow", "day_3", "day_4", "day_5", "day_6", "day_7")
_DROP = object()
_GAP = object()  # where _prune removed a list item


def expand_includes(text: str, directory: Path = TEMPLATE.parent) -> str:
    """Replace every ``# @include <file>`` line by the lines of directory/<file>, indented like the marker.

    The price chart is such a file, dashboard/price_chart.yaml. A missing file raises: a card must never vanish silently.
    """

    def expand(match: re.Match[str]) -> str:
        lines = (directory / match["name"]).read_text(encoding="utf-8").removesuffix("\n").split("\n")
        return "\n".join(f"{match['indent']}{line}" if line else "" for line in lines)

    return _INCLUDE.sub(expand, text)


def template_text() -> str:
    """The dashboard template with its included files (blocking file I/O). Everything reads the template through this."""
    return expand_includes(TEMPLATE.read_text(encoding="utf-8"))


def dashboard_url(prefix: str) -> str:
    """Frontend url of the dashboard (Lovelace requires a '-' in it)."""
    return f"{prefix.replace('_', '-')}-dashboard"


def dashboard_file(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", f"{DOMAIN}.{entry_id}.dashboard.yaml"))


def custom_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The user's edited copy of the dashboard."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.dashboard_custom")


class BattMindDashboard(lovelace_dashboard.LovelaceYAML):
    """The generated YAML file, but editable: the frontend only offers editing in storage mode."""

    def __init__(
        self, hass: HomeAssistant, url_path: str, config: dict[str, Any], store: Store[dict[str, Any]], custom: dict[str, Any] | None,
        entry_id: str, prefix: str,
    ) -> None:
        super().__init__(hass, url_path, config)
        self._store = store
        self._custom = custom
        self._custom_json: json_fragment | None = None
        self._entry_id = entry_id
        self._prefix = prefix

    @property
    def mode(self) -> str:
        return MODE_STORAGE

    @property
    def customized(self) -> bool:
        return self._custom is not None

    async def async_get_info(self) -> dict[str, Any]:
        info = await super().async_get_info()
        return {**info, "mode": self.mode}

    async def async_load(self, force: bool) -> dict[str, Any]:
        if self._custom is not None:
            config = deepcopy(self._custom)
            if any(_has_legacy_what_if_card(view) for view in config.get("views") or ()):
                # a saved dashboard from before the what-if view was made of entities: the view with the removed
                # custom card is replaced by the generated What-if view, the rest of the edits stay
                generated = next(
                    (view for view in (await super().async_load(force)).get("views") or () if view.get("path") == "what-if"),
                    None,
                )
                if generated is not None:
                    config["views"] = [
                        deepcopy(generated) if _has_legacy_what_if_card(view) else view for view in config["views"]
                    ]
            return config
        return await super().async_load(force)

    async def async_json(self, force: bool) -> json_fragment:
        if self._custom is not None:
            if self._custom_json is None:
                self._custom_json = cached_json_fragment(await self.async_load(force))
            return self._custom_json
        return await super().async_json(force)

    async def async_save(self, config: dict[str, Any]) -> None:
        self._custom = config
        self._custom_json = None
        await self._store.async_save({"config": config})
        _set_old_cards_issue(self.hass, self._entry_id, self._prefix, _uses_old_cards(config))
        self._config_updated()

    async def async_delete(self) -> None:
        """Back to the generated dashboard."""
        self._custom = None
        self._custom_json = None
        await self._store.async_remove()
        _set_old_cards_issue(self.hass, self._entry_id, self._prefix, False)
        self._config_updated()


def _has_legacy_what_if_card(node: Any) -> bool:
    """Whether the node contains the custom card the what-if view used before it was made of entities."""
    if isinstance(node, dict):
        return node.get("type") == "custom:battmind-what-if" or any(_has_legacy_what_if_card(value) for value in node.values())
    if isinstance(node, list):
        return any(_has_legacy_what_if_card(value) for value in node)
    return False


def external_entities(config: dict[str, Any], forecast_platform: str | None = None) -> dict[str, str]:
    """Template entity id -> configured entity id ("" = not configured).

    forecast_platform: the integration of the solar forecast sensor (entity registry), None when unknown.
    """
    prices = config["prices"]["entity_ids"]
    home = config["home"]["entity_ids"]
    production = config["solar"]["entity_ids"]["production_entity_id"]
    storm_warning, storm_gusts = home.get("storm_warning_entity_id"), home.get("storm_gust_entity_id")
    mapping = {
        # status section on the overview
        "sensor.powerwall_charge": home["powerwall_battery_level_entity_id"],
        "sensor.powerwall_battery_now": home["powerwall_watt_flow_entity_id"],
        "sensor.house_power_consumption": home["power_consumption_entity_id"],
        "sensor.solar_power_production": production,
        # only created with solar production (sensor.py); the prefix is replaced afterwards
        "sensor.battmind_kwh_charged_by_solar": "sensor.battmind_kwh_charged_by_solar" if production else "",
        # only created with a storm warning entity or a weather entity for its gusts (sensor.py; the number needs the first one):
        # without them the storm section is left out. storm_warning_gusts is no entity: the rows that only the gusts fill
        "sensor.battmind_storm_warning": "sensor.battmind_storm_warning" if storm_warning or storm_gusts else "",
        "sensor.battmind_storm_warning_gusts": "sensor.battmind_storm_warning" if storm_gusts else "",
        "number.battmind_storm_cover_hours": "number.battmind_storm_cover_hours" if storm_warning else "",
        # the caution with the solar forecast only means something with a forecast: without one its switch and card are left out
        "switch.battmind_solar_forecast_caution": (
            "switch.battmind_solar_forecast_caution" if config["solar"]["entity_ids"]["forecast_entity_id"] else ""
        ),
        **price_dashboard_entities(prices),
    }
    # Solcast: forecast_today plus the per-day sensors next to it. The charts read their detailedHourly, which
    # Forecast.Solar and Helios Forecast don't have (and Forecast.Solar's energy_production_today would match the
    # _today rule): with those the Solcast entities stay unmapped, so the charts show no solar forecast
    forecast = config["solar"]["entity_ids"]["forecast_entity_id"] if forecast_platform not in KEY_SEMANTICS else ""
    base = forecast[: -len("today")] if forecast.endswith("_today") else ""
    mapping["sensor.solcast_pv_forecast_forecast_today"] = forecast
    for day in _SOLCAST_DAYS:
        mapping[f"sensor.solcast_pv_forecast_forecast_{day}"] = f"{base}{day}" if base else ""
    return mapping


DEBUG_BUTTON_SWITCH = "input_boolean.dezito_show_debug_button"
# the cards the generated dashboard used before it had its own: a saved copy that still names one needs the repair
# (ISSUE_OLD_CARDS); a card the user added (Mushroom, card-mod) is not one of them
OLD_CARD_MARKERS = ("custom:apexcharts-card", "custom:config-template-card", "custom:timer-bar-card")


# settings only used by the rules of an action: hidden with the rule switches when the action is unsupported
_ACTION_SETTINGS = {
    "grid_charging": (
        "number.battmind_cheap_price_periods",
        "number.battmind_cheap_price_period_rise_threshold",
        "number.battmind_cheapest_price_rise_threshold",
        # the full charge is a grid charge: its number and sensor mean nothing without grid charging
        "number.battmind_full_charge_recommended",
        "sensor.battmind_last_full_charge",
        # nothing to keep quiet and nothing to choose
        "switch.battmind_quiet_hours",
        "switch.battmind_quiet_hours_charge_when_needed",
        "time.battmind_quiet_hours_start",
        "time.battmind_quiet_hours_end",
        "select.battmind_chosen_hour",
        "select.battmind_chosen_hour_action",
        "button.battmind_apply_chosen_hour",
        "button.battmind_clear_chosen_hours",
    ),
}


def unsupported_entities(config: dict[str, Any]) -> set[str]:
    """Template entity ids of the rules that need an action the battery can't run."""
    unsupported = unsupported_actions(config)
    keys = unsupported_switches(unsupported)
    entities = {f"switch.battmind_{key}" for key in keys}
    # the what-if view has a scenario value for each rule and setting as well
    entities.update(f"select.battmind_what_if_{key}" for key in keys)
    for action in unsupported:
        for entity in _ACTION_SETTINGS.get(action, ()):
            entities.add(entity)
            domain, name = entity.split(".battmind_", 1)
            entities.add(f"{domain}.battmind_what_if_{name}")
    return entities


def _is_type(node: Any, *types: str) -> bool:
    return isinstance(node, dict) and node.get("type") in types


def _tidy(items: list[Any]) -> list[Any]:
    """After a removal (_GAP): no divider at the ends or twice in a row, and no heading left with only its help text."""
    groups: list[list[Any]] = []
    for item in items:
        if not groups or _is_type(item, *HEADING_TYPES):
            groups.append([])
        groups[-1].append(item)
    result: list[Any] = []
    for group in groups:
        if _is_type(group[0], *HEADING_TYPES) and _GAP in group and all(item is _GAP or _is_type(item, *HEADING_TYPES, *MARKDOWN_TYPES) for item in group):
            continue
        for item in group:
            if item is _GAP:
                continue
            if _is_type(item, "divider") and (not result or _is_type(result[-1], "divider")):
                continue
            result.append(item)
    while result and _is_type(result[-1], "divider"):
        result.pop()
    return result


def _prune(node: Any, missing: set[str]) -> Any:
    """Remove cards/series/list items bound to a missing entity, and containers left empty."""
    if isinstance(node, list):
        items = []
        for item in node:
            if isinstance(item, str) and item in missing:
                continue
            item = _prune(item, missing)
            items.append(_GAP if item is _DROP else item)
        return _tidy(items) if _GAP in items else items
    if isinstance(node, dict):
        if node.get("entity") in missing:
            return _DROP
        # (also visibility: without its entity the card must not end up always visible)
        if any(isinstance(cond, dict) and cond.get("entity") in missing for key in ("conditions", "visibility") for cond in node.get(key) or ()):
            return _DROP
        result = {}
        for key, value in node.items():
            pruned = _prune(value, missing)
            if pruned is _DROP:  # e.g. the single `card:` of a conditional
                return _DROP
            if isinstance(value, list) and value and not pruned and key in ("cards", "series", "entities", "sections"):
                return _DROP
            result[key] = pruned
        return result
    return node


def _is_group_heading(item: Any) -> bool:
    """A full-width section with only a title heading: the heading of a group of sections (analysis and settings view)."""
    cards = item.get("cards") if isinstance(item, dict) else None
    return (
        isinstance(item, dict) and item.get("type") == "grid" and item.get("column_span") == 4
        and isinstance(cards, list) and len(cards) == 1 and isinstance(cards[0], dict)
        and _is_type(cards[0], *HEADING_TYPES) and cards[0].get("heading_style") == "title"
    )


def _starts_history(item: Any) -> bool:
    """The History ends the last group: its section has the heading icon mdi:chart-line, or (when that heading was dropped as
    empty) its graphs are sections without any heading."""
    if not isinstance(item, dict) or item.get("type") != "grid":
        return False
    cards = [card for card in item.get("cards") or () if isinstance(card, dict)]
    headings = [card for card in cards if _is_type(card, *HEADING_TYPES)]
    return not headings or any(card.get("icon") == "mdi:chart-line" for card in headings)


def _drop_empty_groups(node: Any) -> Any:
    """In the analysis and settings view: a group heading with no section below it (before the next group, the History of the
    analysis or the end) is removed."""
    if isinstance(node, list):
        return [_drop_empty_groups(item) for item in node]
    if not isinstance(node, dict):
        return node
    node = {key: _drop_empty_groups(value) for key, value in node.items()}
    sections = node.get("sections")
    if node.get("path") in ("analysis", "settings") and isinstance(sections, list):
        history_ends = node.get("path") == "analysis"  # only the analysis has the History after its last group
        node["sections"] = [
            item for index, item in enumerate(sections)
            if not (_is_group_heading(item) and (
                index + 1 >= len(sections) or _is_group_heading(sections[index + 1]) or (history_ends and _starts_history(sections[index + 1]))
            ))
        ]
    return node


def _drop_block(node: Any, heading: str) -> Any:
    """Remove a heading and the cards under it, up to the next heading of its section (a section left without cards goes too)."""
    if isinstance(node, list):
        return [item for item in (_drop_block(item, heading) for item in node) if item is not _DROP]
    if not isinstance(node, dict):
        return node
    node = {key: _drop_block(value, heading) for key, value in node.items()}
    cards = node.get("cards")
    if node.get("type") == "grid" and isinstance(cards, list):
        kept, dropping = [], False
        for card in cards:
            if _is_type(card, *HEADING_TYPES):
                dropping = card.get("heading") == heading
            if not dropping:
                kept.append(card)
        if cards and not kept:
            return _DROP  # a section that held only that block goes with it
        node["cards"] = kept
    return node


def _drop_missing_live(node: Any, missing: set[str]) -> None:
    """A card's live sensor that is not configured is left out (the card then decides from its rows, or shows no marker)."""
    if isinstance(node, list):
        for item in node:
            _drop_missing_live(item, missing)
    elif isinstance(node, dict):
        live = node.get("live")
        if isinstance(live, dict):
            for key in [key for key, value in live.items() if value in missing]:
                del live[key]
        for value in node.values():
            _drop_missing_live(value, missing)


def _set_status_options(node: Any, invert: bool) -> None:
    """The status cards read the battery power with the sign of the battery setting (battery_power_invert)."""
    if isinstance(node, list):
        for item in node:
            _set_status_options(item, invert)
    elif isinstance(node, dict):
        if node.get("type") == STATUS_CARD:
            node["battery_power_invert"] = invert
        for value in node.values():
            _set_status_options(value, invert)


def _translate(node: Any, texts: dict[str, str]) -> Any:
    """Replace @@key@@ in every string with the dashboard text of the language (the key if missing)."""
    if isinstance(node, list):
        return [_translate(item, texts) for item in node]
    if isinstance(node, dict):
        return {key: _translate(value, texts) for key, value in node.items()}
    if isinstance(node, str) and "@@" in node:
        return _PLACEHOLDER.sub(lambda match: texts.get(f"dashboard.{match.group(1)}", match.group(1)), node)
    return node


class _Dumper(yaml.SafeDumper):
    """Keep the JavaScript templates readable: multi-line strings as literal blocks."""


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _represent_str)


@dataclass(frozen=True)
class FlexibleView:
    """One flexible load of a battery, as the dashboard needs it: its title, the entity id of each shown key (a key that is
    missing or disabled is not in ids), whether it has a power (the planned cost and energy are shown only then), and whether it waits
    for room under the main fuse (its row is shown only then)."""

    title: str
    ids: Mapping[str, str]
    power: bool
    fuse: bool = False


def _flexible_token(index: int, key: str) -> str:
    """Placeholder for a flexible load's entity id while the content is built (replaced after the prefix swap)."""
    return f"FLEXID{index}_{key}"


def _flexible_entities(index: int, view: FlexibleView, texts: dict[str, str]) -> dict[str, Any]:
    """The entities card of one flexible load: one row per entity it has (a row is tapped to open the entity's more-info). The
    planned cost and energy are in ids only with a power, so they have a row only then."""
    rows = [
        {"entity": _flexible_token(index, key), "name": texts[f"dashboard.flex_label_{key}"]}
        for key in (FLEXIBLE_PLANNING_KEY, FLEXIBLE_RUN_NOW_KEY, FLEXIBLE_NEXT_START_KEY, FLEXIBLE_REMAINING_KEY, *(("planned_cost", "planned_energy") if view.power else ()))
        if key in view.ids
    ]
    return {"type": "entities", "title": view.title, "entities": rows}


def _fuse_row(run: str, texts: dict[str, str]) -> str:
    """What the main fuse does with a load that waits for room under it: the status and why, how long the load was kept off in
    this window, when a paused load can start again, and whether it can't finish in time or missed hours in the last window."""

    def attr(name: str) -> str:
        return f"state_attr('{run}', 'fuse_{name}')"

    def words(kind: str, codes: Sequence[str]) -> str:
        return "{" + ", ".join(f"'{code}': '{texts[f'dashboard.flex_fuse_{kind}_{code}']}'" for code in codes) + "}"

    def text(key: str) -> str:
        return texts[f"dashboard.flex_fuse_{key}"]

    parts = [
        f"{words('status', FUSE_STATUSES)}.get({attr('status')}, {attr('status')} or '–')",
        f"(' (' ~ {words('reason', FUSE_REASONS)}.get({attr('reason')}, {attr('reason')}) ~ ')' if {attr('reason')} else '')",
        f"(' · ' ~ {attr('held_hours')} | round(1) ~ ' {text('held')}' if {attr('held_hours')} is number and {attr('held_hours')} >= 0.1 else '')",
        f"(' · {text('retry')} ' ~ as_local(as_datetime({attr('retry_at')})).strftime('%H:%M') if {attr('retry_at')} else '')",
        f"(' · {text('late')}' if {attr('late')} else '')",
        f"(' · ' ~ {attr('missed_hours')} ~ ' {text('missed')}' if {attr('missed_hours')} else '')",
    ]
    return f"- **{texts['dashboard.flex_label_fuse']}:** " + "{{ " + " ~ ".join(parts) + " }}"


def _flexible_content(index: int, view: FlexibleView, texts: dict[str, str]) -> str:
    """The Markdown under the entities of one flexible load: what the entities do not show. The next start is written as its
    run (start and end, the end's date only when it is another day) and, when it is known, the planned cost of that run with
    its unit (2 decimals, as the overview writes it), the status and reason words are translated (an unknown code is shown as
    it is), and the window and the hours done and planned. Unknown or unavailable values show '–'."""
    run = _flexible_token(index, FLEXIBLE_RUN_NOW_KEY)

    def label(key: str) -> str:
        return texts[f"dashboard.flex_label_{key}"]

    def jinja(expression: str) -> str:
        return "{{ " + expression + " }}"

    def attr(name: str) -> str:
        return f"state_attr('{run}', '{name}')"

    def hours(name: str) -> str:
        return f"({attr(name)} if {attr(name)} is not none else '–')"

    status_map = "{" + ", ".join(f"'{code}': '{texts[f'dashboard.flex_status_{code}']}'" for code in FLEXIBLE_STATUSES) + "}"
    reason_map = "{" + ", ".join(f"'{code}': '{texts[f'dashboard.flex_reason_{code}']}'" for code in FLEXIBLE_REASONS) + "}"
    rows = [
        f"- **{label('status')}:** " + jinja(f"{status_map}.get({attr('status')}, {attr('status')} or '–')"),
        f"- **{label('reason')}:** " + jinja(f"{reason_map}.get({attr('reason')}, {attr('reason')}) if {attr('reason')} else '–'"),
    ]
    if FLEXIBLE_NEXT_START_KEY in view.ids:
        token = _flexible_token(index, FLEXIBLE_NEXT_START_KEY)
        start = f"as_local(as_datetime(states('{token}')))"
        end = f"as_local(as_datetime(state_attr('{token}', 'next_end')))"
        known = f"states('{token}') not in ['unknown', 'unavailable'] and state_attr('{token}', 'next_end')"
        same_day = f"{end}.strftime('%Y-%m-%d') == {start}.strftime('%Y-%m-%d')"
        end_text = f"({end}.strftime('%H:%M') if {same_day} else {end}.strftime('%Y-%m-%d %H:%M'))"
        # the cost of that run is written only when the next-start sensor has it with its unit (never 0 for an unknown cost)
        cost = f"state_attr('{token}', 'next_cost')"
        cost_known = f"{cost} is number and state_attr('{token}', 'next_cost_unit')"
        cost_text = f"' · ' ~ '%.2f' | format({cost}) ~ ' ' ~ state_attr('{token}', 'next_cost_unit')"
        rows.append(
            f"- **{label('next_start')}:** "
            + jinja(f"(({start}.strftime('%Y-%m-%d %H:%M') ~ '–' ~ {end_text}) ~ (({cost_text}) if {cost_known} else '')) if {known} else '–'")
        )
    rows.append(
        f"- **{label('window')}:** "
        + jinja(
            f"(as_local(as_datetime({attr('window_start')})).strftime('%H:%M') ~ ' – ' ~ as_local(as_datetime({attr('window_end')})).strftime('%H:%M'))"
            f" if {attr('window_start')} and {attr('window_end')} else '–'"
        )
    )
    rows.append(f"- **{label('hours')}:** " + jinja(" ~ ' / ' ~ ".join(hours(name) for name in ("done_hours", "planned_hours"))))
    if view.fuse:
        rows.append(_fuse_row(run, texts))
    return "\n".join(rows)


def _flexible_cards(flexible: Sequence[FlexibleView], texts: dict[str, str]) -> list[dict[str, Any]]:
    """Per flexible load whose run-now entity is there (without it nothing can be shown): its entities card, then the Markdown
    of what the entities do not show. Both take the full width."""
    cards: list[dict[str, Any]] = []
    for index, view in enumerate(flexible):
        if FLEXIBLE_RUN_NOW_KEY not in view.ids:
            continue
        cards.append({**_flexible_entities(index, view, texts), "grid_options": {"columns": "full"}})
        cards.append({"type": "custom:battmind-markdown-card", "content": _flexible_content(index, view, texts), "grid_options": {"columns": "full"}})
    return cards


def _add_flexible(template: dict[str, Any], flexible: Sequence[FlexibleView], texts: dict[str, str]) -> None:
    """Append the cards to the section of the settings view (its heading is the translated section text)."""
    heading = texts["dashboard.section_flexible"]
    for view in template["views"]:
        for section in view.get("sections", ()):
            if any(card.get("heading") == heading for card in section.get("cards", ())):
                section["cards"].extend(_flexible_cards(flexible, texts))
                return
    raise ValueError("the settings view has no flexible section")


_SHOWN_STATES = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)  # setup runs the refresh before the entry is LOADED


def flexible_views(hass: HomeAssistant, battery_entry_id: str, exclude_entry_id: str | None = None) -> list[FlexibleView]:
    """The enabled flexible loads whose prices are this battery's (their option battery_entry_id), in the order of the config
    entries. Their entity ids are looked up in the entity registry by unique id; a disabled or missing entity is left out."""
    registry = er.async_get(hass)
    views: list[FlexibleView] = []
    for entry in hass.config_entries.async_entries(DOMAIN, include_disabled=False):
        # a load that failed to set up has no entities of its own to show (its registry entries may be left over)
        if not is_flexible_entry(entry) or entry.entry_id == exclude_entry_id or entry.state not in _SHOWN_STATES:
            continue
        options = {**FLEXIBLE_DEFAULTS, **entry.options}
        if options.get("battery_entry_id") != battery_entry_id:
            continue
        power = flexible_power(options) is not None
        ids: dict[str, str] = {}
        for key in FLEXIBLE_ROWS:
            if key in FLEXIBLE_POWER_SENSOR_KEYS and not power:
                continue
            platform = "switch" if key == FLEXIBLE_PLANNING_KEY else "binary_sensor" if key == FLEXIBLE_RUN_NOW_KEY else "sensor"
            entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
            registered = registry.async_get(entity_id) if entity_id else None
            if registered is not None and not registered.disabled:
                ids[key] = entity_id
        # the load's own name: on the battery's dashboard and overview the prefix of the entry title ("BattMind – ") is redundant
        views.append(FlexibleView(str(options.get("name") or "").strip() or entry.title, ids, power, flexible_fuse(options)))
    return views


def render_dashboard(
    config: dict[str, Any], prefix: str, existing: set[str] | None = None, currency: str | None = None,
    entry_id: str = "",
    forecast_platform: str | None = None,
    flexible: Sequence[FlexibleView] = (),
) -> str:
    """Build the dashboard YAML for one instance (blocking file I/O).

    existing: entity ids that exist in Home Assistant; the debug button is removed when its switch is not among them
    currency: hass.config.currency (None = the currency of the language's texts)
    forecast_platform: the integration of the solar forecast sensor (see external_entities)
    flexible: the enabled flexible loads that use this battery (flexible_views); none = no flexible section
    """
    mapping = external_entities(config, forecast_platform)
    template = yaml.safe_load(template_text())
    if not config["solar"]["entity_ids"]["forecast_entity_id"]:
        template = _drop_block(template, "@@section_solar_check@@")
    if not config["solar"]["entity_ids"]["production_entity_id"]:  # the saving of the solar panels is only counted with a production sensor
        template = _drop_block(template, "@@section_savings_total@@")
    if not any(FLEXIBLE_RUN_NOW_KEY in view.ids for view in flexible):  # no flexible load with a run-now entity: no section
        for heading in FLEXIBLE_SECTION_HEADINGS:
            template = _drop_block(template, heading)
    _set_status_options(template, bool(config["home"]["invert_powerwall_watt_flow_entity_id"]))
    texts = load_texts(normalize_language(config.get("language")), currency)
    # the link to the price provider report fills them in
    texts["dashboard.report_version"] = json.loads((Path(__file__).parent.parent / "manifest.json").read_text(encoding="utf-8"))["version"]
    texts["dashboard.report_ha_version"] = HA_VERSION
    # one price chart for every price integration: it names the one whose buy sensor it watches
    texts["dashboard.price_provider"] = price_chart_provider_name(config["prices"]["entity_ids"])
    # the charts show the forecast period: days_to_predict minus the half day already passed
    texts["dashboard.forecast_span"] = f"{max(float(config['days_to_predict']) - 0.5, 0.5):g}d"
    if abs(config["prices"].get("refund", 0.0)):
        # the buy prices of the chart have it off (price_chart_rows); without a refund the label does not name one
        texts["dashboard.incl_taxes"] = texts["dashboard.incl_taxes_less_refund"]
    if not config["solar"]["entity_ids"]["forecast_entity_id"]:
        texts["dashboard.help_solar_caution"] = ""  # its switch is left out (external_entities)
    template = _translate(template, texts)
    if any(FLEXIBLE_RUN_NOW_KEY in view.ids for view in flexible):
        _add_flexible(template, flexible, texts)
    # the debug tab exists while its switch does (the same test as the debug badge's)
    if existing is not None and DEBUG_BUTTON_SWITCH in existing:
        template["views"].append(deepcopy(DEBUG_VIEW))
    missing = {source for source, target in mapping.items() if not target}
    if existing is not None and DEBUG_BUTTON_SWITCH not in existing:
        missing.add(DEBUG_BUTTON_SWITCH)
    # the rules the battery can't run (unsupported_actions) are off, so their switches and settings are hidden
    missing |= unsupported_entities(config)
    if not config["solar"]["entity_ids"]["production_entity_id"]:
        missing.update(WHAT_IF_SOLAR_INPUTS)
    _drop_missing_live(template, missing)
    content = yaml.dump(_drop_empty_groups(_prune(template, missing)), Dumper=_Dumper, allow_unicode=True, sort_keys=False, width=1000)

    replace = {source: target for source, target in mapping.items() if target and source != target}
    if replace:
        pattern = re.compile(r"(?<![\w.])(" + "|".join(map(re.escape, sorted(replace, key=len, reverse=True))) + r")(?!\w)")
        content = pattern.sub(lambda match: replace[match.group(1)], content)
    if prefix != "battmind":
        content = _OWN_ENTITY.sub(lambda match: f"{match.group(1)}.{prefix}_", content)
    # the flexible loads' own entity ids go in last: a prefix swap never touches them
    for index, view in enumerate(flexible):
        for key, entity_id in view.ids.items():
            content = content.replace(_flexible_token(index, key), entity_id)
    return content


def _write_if_changed(path: Path, content: str) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def old_cards_issue(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_OLD_CARDS}"


def _uses_old_cards(config: dict[str, Any]) -> bool:
    """Whether a saved copy of the dashboard still names a third-party card the bundled cards replace (OLD_CARD_MARKERS)."""
    text = json.dumps(config, ensure_ascii=False)
    return any(marker in text for marker in OLD_CARD_MARKERS)


@callback
def _set_old_cards_issue(hass: HomeAssistant, entry_id: str, prefix: str, present: bool) -> None:
    """The repair while the saved copy uses the old cards; gone otherwise (a definite answer only: never on a failed read)."""
    if not present:
        ir.async_delete_issue(hass, DOMAIN, old_cards_issue(entry_id))
        return
    if hass.config_entries.async_get_entry(entry_id) is None:
        return  # the entry is being removed: Home Assistant would never clear a repair raised now
    ir.async_create_issue(
        hass,
        DOMAIN,
        old_cards_issue(entry_id),
        config_entry_id=entry_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_OLD_CARDS,
        translation_placeholders={"prefix": prefix},
    )


async def async_setup_dashboard(
    hass: HomeAssistant,
    entry: ConfigEntry,
    config: dict[str, Any],
    prefix: str,
) -> None:
    """Render the dashboard and add it to the sidebar until the entry unloads."""
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        _LOGGER.warning("Lovelace is not loaded, the BattMind dashboard is not available")
        return
    url_path = dashboard_url(prefix)
    existing = lovelace.dashboards.get(url_path)
    if existing is not None and not isinstance(existing, BattMindDashboard):
        _LOGGER.warning("A dashboard already uses /%s, the BattMind dashboard is not added", url_path)
        return

    path = dashboard_file(hass, entry.entry_id)

    try:
        changed = await _async_write_dashboard(hass, entry, config, prefix)
    except Exception as err:  # noqa: BLE001 - the battery must come up even when the dashboard (its flexible sections) cannot be made
        _LOGGER.exception("Could not create the BattMind dashboard: %s", err)
        return

    store = custom_store(hass, entry.entry_id)
    stored = await store.async_load()
    _set_old_cards_issue(hass, entry.entry_id, prefix, bool(stored) and _uses_old_cards(stored["config"]))
    title = "BattMind" if prefix == "battmind" else f"BattMind ({prefix})"
    icon = dashboard_icon(config.get("dashboard_icon"))
    battmind_dashboard = BattMindDashboard(
        hass,
        url_path,
        {"mode": MODE_STORAGE, "filename": str(path), "title": title, "icon": icon, "show_in_sidebar": True, "require_admin": False},
        store,
        stored["config"] if stored else None,
        entry.entry_id,
        prefix,
    )
    lovelace.dashboards[url_path] = battmind_dashboard
    frontend.async_register_built_in_panel(
        hass,
        "lovelace",
        frontend_url_path=url_path,
        sidebar_title=title,
        sidebar_icon=icon,
        require_admin=False,
        config={"mode": MODE_STORAGE},
        update=existing is not None,
    )
    _LOGGER.info("Dashboard available at /%s%s", url_path, " (edited in the UI)" if battmind_dashboard.customized else " (updated)" if changed else "")

    @callback
    def _remove() -> None:
        if lovelace.dashboards.get(url_path) is battmind_dashboard:
            lovelace.dashboards.pop(url_path)
            frontend.async_remove_panel(hass, url_path)

    entry.async_on_unload(_remove)


_DASHBOARD_LOCK = f"{DOMAIN}_dashboard_write_lock"


def _dashboard_lock(hass: HomeAssistant) -> asyncio.Lock:
    """One write at a time: a render that started earlier can then never be written after a later one."""
    return hass.data.setdefault(_DASHBOARD_LOCK, asyncio.Lock())


async def _async_write_dashboard(hass: HomeAssistant, entry: ConfigEntry, config: dict[str, Any], prefix: str, exclude_entry_id: str | None = None) -> bool:
    """Render the dashboard file of a battery and write it when it changed (the rendering and the write run in the executor)."""
    async with _dashboard_lock(hass):
        return await _async_write_locked(hass, entry, config, prefix, exclude_entry_id)


async def _async_write_locked(hass: HomeAssistant, entry: ConfigEntry, config: dict[str, Any], prefix: str, exclude_entry_id: str | None) -> bool:
    existing_ids = set(hass.states.async_entity_ids())
    forecast_entity = config["solar"]["entity_ids"]["forecast_entity_id"]
    forecast_entry = er.async_get(hass).async_get(forecast_entity) if forecast_entity else None
    forecast_platform = forecast_entry.platform if forecast_entry else None
    flexible = flexible_views(hass, entry.entry_id, exclude_entry_id)
    path = dashboard_file(hass, entry.entry_id)

    def _render() -> bool:
        content = render_dashboard(config, prefix, existing_ids, hass.config.currency, entry.entry_id, forecast_platform, flexible)
        return _write_if_changed(path, content)

    return await hass.async_add_executor_job(_render)


async def async_refresh_flexible_dashboards(hass: HomeAssistant, exclude_entry_id: str | None = None) -> None:
    """Re-render the dashboards of the batteries after a flexible load was set up, unloaded or renamed. Only a battery whose
    dashboard is shown is written, and the frontend is told only when the file changed. Batteries are not reloaded."""
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        return
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if not is_battery_entry(entry):
            continue
        coordinator = getattr(entry, "runtime_data", None)
        config = getattr(coordinator, "config", None)
        prefix = getattr(coordinator, "prefix", None)
        if not config or not prefix or not config.get("dashboard"):
            continue
        dashboard = lovelace.dashboards.get(dashboard_url(prefix))
        if not isinstance(dashboard, BattMindDashboard) or dashboard._entry_id != entry.entry_id:
            continue
        try:
            changed = await _async_write_dashboard(hass, entry, config, prefix, exclude_entry_id)
        except Exception:  # noqa: BLE001 - a dashboard failure never breaks the setup or unload of a flexible load
            _LOGGER.exception("Could not update the BattMind dashboard of %s", entry.entry_id)
            continue
        if changed:
            dashboard._config_updated()


_REGISTRY_LISTENER = f"{DOMAIN}_flexible_registry_listener"


@callback
def _flexible_registry_changed(hass: HomeAssistant, event: Event) -> None:
    data = event.data
    changes = data.get("changes") or {}
    if data.get("action") != "update" or ("entity_id" not in changes and "disabled_by" not in changes):
        return
    registered = er.async_get(hass).async_get(data.get("entity_id") or "")
    if registered is None or registered.platform != DOMAIN or registered.config_entry_id is None:
        return
    owner = hass.config_entries.async_get_entry(registered.config_entry_id)
    if owner is not None and is_flexible_entry(owner):
        hass.async_create_background_task(async_refresh_flexible_dashboards(hass), "battmind_flexible_dashboards")


@callback
def async_listen_flexible_registry(hass: HomeAssistant, entry: ConfigEntry) -> Callable[[], None]:
    """Re-render when an entity of a flexible load is renamed or disabled (the battery's dashboard names its entity id).
    Removal needs no listener: the unload of the flexible load re-renders. One listener serves all flexible loads and is
    removed with the last of them. Returns the unsubscribe of this load."""
    state = hass.data.setdefault(_REGISTRY_LISTENER, {"users": set(), "unsub": None})
    state["users"].add(entry.entry_id)
    if state["unsub"] is None:

        @callback
        def _changed(event: Event) -> None:
            _flexible_registry_changed(hass, event)

        state["unsub"] = hass.bus.async_listen(EVENT_ENTITY_REGISTRY_UPDATED, _changed)

    @callback
    def _release() -> None:
        state["users"].discard(entry.entry_id)
        if not state["users"] and state["unsub"] is not None:
            state["unsub"]()
            state["unsub"] = None

    return _release


def clear_old_cards_issue(hass: HomeAssistant, entry_id: str, prefix: str) -> None:
    """No dashboard is shown for the entry (the option is off): the old-cards repair goes."""
    _set_old_cards_issue(hass, entry_id, prefix, False)


async def async_reset_dashboard(hass: HomeAssistant, prefix: str) -> None:
    """Drop the user's edits: the generated dashboard is shown again, and the old-cards repair goes with the saved copy
    (BattMindDashboard.async_delete). Without the dashboard (another one holds its URL) the copy stays, and so does the repair."""
    lovelace = hass.data.get(LOVELACE_DATA)
    dashboard = lovelace.dashboards.get(dashboard_url(prefix)) if lovelace else None
    if isinstance(dashboard, BattMindDashboard):
        await dashboard.async_delete()


async def async_remove_dashboard_file(hass: HomeAssistant, entry_id: str) -> None:
    await hass.async_add_executor_job(dashboard_file(hass, entry_id).unlink, True)
    await custom_store(hass, entry_id).async_remove()
    ir.async_delete_issue(hass, DOMAIN, old_cards_issue(entry_id))
