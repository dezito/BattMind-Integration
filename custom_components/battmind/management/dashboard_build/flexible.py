"""The flexible loads of a battery on its dashboard."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ...const import (
    DOMAIN,
    FLEXIBLE_DEFAULTS,
    FLEXIBLE_NEXT_START_KEY,
    FLEXIBLE_POWER_SENSOR_KEYS,
    FLEXIBLE_REMAINING_KEY,
    FLEXIBLE_PLANNING_KEY,
    FLEXIBLE_RUN_NOW_KEY,
    is_flexible_entry,
)
from ...utils.flexible_fuse import FUSE_REASONS, FUSE_STATUSES
from ...utils.flexible_options import flexible_fuse, flexible_power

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
