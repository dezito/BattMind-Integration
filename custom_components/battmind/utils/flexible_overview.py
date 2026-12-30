"""The flexible loads of a battery in its overview text: one short line per load, after the plan section.

The lines are built on the event loop from the entities of the loads (the values the dashboard shows), never in the worker
thread: the engine writes FLEXIBLE_OVERVIEW_MARKER where the section goes, and the coordinator replaces it whenever a load
changes. Without a marker (the default text) the section is added at the end. With no load the text is unchanged."""

from __future__ import annotations

import datetime
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from homeassistant.util import dt as dt_util

FLEXIBLE_OVERVIEW_MARKER = "<!--battmind-flexible-->"
FLEXIBLE_OVERVIEW_ICON = "🔌"  # the heading's icon, as the other overview headings have theirs in the code
# the statuses that say why nothing is planned (translated as the dashboard does)
WAITING_STATUSES = frozenset({"prices_pending", "no_prices", "waiting", "insufficient_window", "invalid_settings", "paused"})
# the runtime reasons of a load without a plan: its plan is unknown, not "nothing planned"
NO_PLAN_REASONS = frozenset({"no_battery", "battery_not_loaded", "no_price_provider", "error"})
# the statuses of a load that is due and kept off by the main fuse (coordinator/flexible_fuse.py)
FUSE_HELD = frozenset({"waiting", "paused"})
_UNKNOWN_STATES = ("unknown", "unavailable")
# characters that Markdown or HTML would read in a load's title (and a line break, which would end the list item)
_MARKDOWN_SPECIAL = str.maketrans({"\\": "\\\\", "`": "\\`", "*": "\\*", "_": "\\_", "[": "\\[", "]": "\\]", "|": "\\|", "<": "&lt;", ">": "&gt;", "\n": " ", "\r": " "})


@dataclass(frozen=True)
class FlexibleSummary:
    """One load as the overview shows it: plain values, read from its entities on the event loop."""

    title: str
    running_until: datetime.datetime | None = None  # the local end of the run that is on now
    next_run: tuple[datetime.datetime, datetime.datetime] | None = None  # the local start and end of the next run
    status: str | None = None
    reason: str | None = None
    next_known: bool = True  # False when the next start is unavailable: then no "none planned" is written
    next_cost: float | None = None  # the planned cost of the next run (None when unknown; only with next_run)
    cost_unit: str | None = None  # its unit, with next_cost
    fuse: str | None = None  # the status under the main fuse, only for a load that waits for room there
    fuse_late: bool = False  # it can't finish before its window ends because of the main fuse


def _when(value: Any) -> datetime.datetime | None:
    """An ISO time as an aware local time (None when unreadable)."""
    moment = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return None if moment is None else dt_util.as_local(moment)


def _cost(attributes: Any) -> tuple[float | None, str | None]:
    """The planned cost of the next run and its unit, as the next-start sensor writes them (both or neither)."""
    cost = attributes.get("next_cost")
    unit = attributes.get("next_cost_unit")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or not isinstance(unit, str) or not unit.strip():
        return None, None
    return round(float(cost), 2) + 0.0, unit


def summary_from_states(title: str, run: Any, next_start: Any, now: datetime.datetime) -> FlexibleSummary:
    """The summary of one load from its run-now entity (binary sensor) and next-start sensor (None when the state is missing).
    The next run is the next-start state with its next_end attribute; the running end is the end of the block in the run
    list that holds now. Both are the same values the dashboard shows."""
    running_until = None
    status = reason = None
    runs: list[tuple[datetime.datetime, datetime.datetime]] = []
    if run is not None:
        status = run.attributes.get("status")
        reason = run.attributes.get("reason")
        for pair in run.attributes.get("runs") or ():
            start, end = (_when(pair[0]), _when(pair[1])) if isinstance(pair, (list, tuple)) and len(pair) == 2 else (None, None)
            if start is not None and end is not None:
                runs.append((start, end))
        if run.state == "on":
            running_until = next((end for start, end in runs if start <= now < end), None)
    next_run = None
    next_cost = cost_unit = None
    next_known = run is not None  # the run entity says what is planned; without it nothing is known
    if next_start is not None:
        # the next-start sensor: a time, or unknown (no next run) or unavailable (not known)
        next_known = next_start.state != "unavailable"
        if next_start.state not in _UNKNOWN_STATES:
            start, end = _when(next_start.state), _when(next_start.attributes.get("next_end"))
            if start is not None and end is not None:
                next_run = (start, end)
                next_cost, cost_unit = _cost(next_start.attributes)
    elif runs:
        # the next-start entity is disabled or missing: the first run of the run-now entity that is still to come (no cost: it is
        # not known which of the runs the next start would be)
        upcoming = [(start, end) for start, end in runs if start >= now]
        next_run = min(upcoming, default=None)
    fuse = None if run is None else run.attributes.get("fuse_status")
    late = run is not None and run.attributes.get("fuse_late") is True
    return FlexibleSummary(title, running_until, next_run, status, reason, next_known, next_cost, cost_unit, fuse, late)


def _end_text(start: datetime.datetime, end: datetime.datetime) -> str:
    """The end of a run as the dashboard writes it: the clock, with its date only when it is another day than the start."""
    return end.strftime("%H:%M") if end.date() == start.date() else end.strftime("%Y-%m-%d %H:%M")


def _markdown(text: str) -> str:
    """A title as plain text in the Markdown of the overview: its special characters are escaped, a line break is a space."""
    return text.translate(_MARKDOWN_SPECIAL)


def _line(summary: FlexibleSummary, t: Callable[..., str], today: datetime.date) -> str:
    """The line of one load, with a warning when the main fuse keeps it from finishing in time."""
    text = _state_text(summary, t, today)
    return f"{text} · {t('dashboard.flex_fuse_late')}" if summary.fuse_late else text


def _state_text(summary: FlexibleSummary, t: Callable[..., str], today: datetime.date) -> str:
    next_text = None
    if summary.next_run is not None:
        start, end = summary.next_run
        next_text = f"{start.strftime('%Y-%m-%d %H:%M')}–{_end_text(start, end)}"
        if summary.next_cost is not None and summary.cost_unit:
            next_text += f" · {summary.next_cost:.2f} {summary.cost_unit}"  # the cost of this run, as the planned cost sensor rounds it
    if summary.running_until is not None:
        end = summary.running_until
        until = end.strftime("%H:%M") if end.date() == today else end.strftime("%Y-%m-%d %H:%M")
        running = t("ui.flexible_overview.running_until", end=until)
        return f"{running} · {next_text}" if next_text else running
    if summary.fuse in FUSE_HELD:  # due now, but the main fuse keeps it off
        held = t(f"ui.flexible_overview.fuse_{summary.fuse}")
        return f"{held} · {next_text}" if next_text else held
    if next_text is not None:
        return next_text
    if summary.reason in NO_PLAN_REASONS:  # a battery that is missing or not ready: unknown, not "no prices" or "none planned"
        return t("ui.flexible_overview.unknown")
    if summary.status in WAITING_STATUSES:
        return t(f"dashboard.flex_status_{summary.status}")
    if summary.status in ("planned", "done") and summary.next_known:
        return t("ui.flexible_overview.none_planned")
    return t("ui.flexible_overview.unknown")


def render_section(loads: Sequence[FlexibleSummary], t: Callable[..., str], today: datetime.date) -> str:
    """The section, or "" without a load. It is written like the other sections of the overview: a centred block with a
    `## icon title ##` heading, the list of loads, and a rule (`***`) after it."""
    if not loads:
        return ""
    lines = ["<center>", "", f"## {FLEXIBLE_OVERVIEW_ICON} {t('ui.flexible_overview.heading')} ##", ""]
    lines.extend(f"- **{_markdown(load.title)}**: {_line(load, t, today)}" for load in loads)
    lines += ["", "</center>", "", "***"]
    return "\n".join(lines)


def with_section(text: str, section: str) -> str:
    """The overview text with its flexible section: in place of the marker (its line is removed with the marker when the section
    is empty, so the text is the same as without a marker); without a marker the section is added at the end."""
    if FLEXIBLE_OVERVIEW_MARKER not in text:
        return f"{text}\n{section}" if section else text
    if section:
        return text.replace(FLEXIBLE_OVERVIEW_MARKER, section, 1)
    if f"{FLEXIBLE_OVERVIEW_MARKER}\n" in text:
        return text.replace(f"{FLEXIBLE_OVERVIEW_MARKER}\n", "", 1)
    return text.replace(FLEXIBLE_OVERVIEW_MARKER, "", 1)


def without_marker(text: str) -> str:
    """The text as the history keeps it: the marker removed (the section is not part of the plan's own text)."""
    return with_section(text, "")
