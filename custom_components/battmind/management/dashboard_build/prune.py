"""Leaving cards, rows and empty groups out of the dashboard."""
from __future__ import annotations

from typing import Any

# the bundled cards (frontend/battmind-cards.js) and Home Assistant's own heading and markdown cards
HEADING_TYPES = ("heading", "custom:battmind-heading-card")
MARKDOWN_TYPES = ("markdown", "custom:battmind-markdown-card")
STATUS_CARD = "custom:battmind-status-card"
_DROP = object()
_GAP = object()  # where _prune removed a list item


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
