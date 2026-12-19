"""The flexible loads in the battery's overview text: the lines (as the dashboard writes the runs), the marker, the states they
are read from, and the refresh when a load changes without a new calculation."""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant

from custom_components.battmind.const import LANGUAGES
from custom_components.battmind.utils.flexible_overview import (
    FLEXIBLE_OVERVIEW_ICON,
    FLEXIBLE_OVERVIEW_MARKER,
    FlexibleSummary,
    render_section,
    summary_from_states,
    with_section,
    without_marker,
)
from custom_components.battmind.utils.formatting import load_texts, translate

from .test_flexible_runtime import FOLD_DAY, _battery, _provider, _quarters, _start, _utc  # noqa: F401 (helpers of the runtime tests)

ZONE = ZoneInfo("Europe/Copenhagen")
TODAY = datetime.date(2026, 12, 19)


def _row(section: str) -> str:
    """The one line of a load in a rendered section (the rows start with '- ')."""
    return next(line for line in section.splitlines() if line.startswith("- "))


def _translator(language: str = "en"):
    texts = load_texts(language)
    return lambda key, default=None, **fmt: translate(texts, key, default, **fmt)


def _local(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute, tzinfo=ZONE)


def _state(state: str, **attributes) -> SimpleNamespace:
    return SimpleNamespace(state=state, attributes=attributes)


def test_no_load_renders_no_section_and_the_text_is_unchanged() -> None:
    assert render_section([], _translator(), TODAY) == ""
    plan = "A\n" + FLEXIBLE_OVERVIEW_MARKER + "\nB"
    assert with_section(plan, "") == "A\nB"  # the same text as the plan without any marker
    assert with_section("A", "") == "A"


def test_the_marker_is_replaced_in_place_and_without_one_the_section_is_added_at_the_end() -> None:
    assert with_section("A\n" + FLEXIBLE_OVERVIEW_MARKER + "\nB", "S") == "A\nS\nB"
    assert with_section("A", "S") == "A\nS"
    assert without_marker("A\n" + FLEXIBLE_OVERVIEW_MARKER + "\nB") == "A\nB"


def test_next_run_is_written_as_the_dashboard_writes_it() -> None:
    texts = load_texts("en")
    t = _translator()
    same_day = FlexibleSummary("BattMind – Pool", next_run=(_local(2026, 12, 20, 1), _local(2026, 12, 20, 4)))
    assert _row(render_section([same_day], t, TODAY)) == "- **BattMind – Pool**: 2026-12-20 01:00–04:00"
    over_midnight = FlexibleSummary("BattMind – Pool", next_run=(_local(2026, 12, 20, 23), _local(2026, 12, 21, 2)))
    assert _row(render_section([over_midnight], t, TODAY)) == "- **BattMind – Pool**: 2026-12-20 23:00–2026-12-21 02:00"
    assert f"## {FLEXIBLE_OVERVIEW_ICON} {texts['ui.flexible_overview.heading']} ##" in render_section([same_day], t, TODAY)


def test_a_running_load_shows_its_end_and_the_next_run_after_it() -> None:
    t = _translator()
    running = FlexibleSummary("BattMind – Pool", running_until=_local(2026, 12, 19, 16),
                              next_run=(_local(2026, 12, 20, 1), _local(2026, 12, 20, 4)))
    line = _row(render_section([running], t, TODAY))
    assert line == "- **BattMind – Pool**: Running now until 16:00 · 2026-12-20 01:00–04:00"
    over_midnight = FlexibleSummary("BattMind – Pool", running_until=_local(2026, 12, 20, 2))
    assert _row(render_section([over_midnight], t, TODAY)).endswith("Running now until 2026-12-20 02:00")


def test_waiting_statuses_are_shown_as_the_dashboard_has_them_and_not_as_none_planned() -> None:
    t = _translator()
    for status in ("prices_pending", "no_prices", "waiting", "insufficient_window", "invalid_settings"):
        line = _row(render_section([FlexibleSummary("P", status=status, reason="waiting_for_prices")], t, TODAY))
        assert line == f"- **P**: {t(f'dashboard.flex_status_{status}')}", status
        assert t("ui.flexible_overview.none_planned") not in line


def test_a_planned_load_without_a_run_has_none_planned_and_a_load_without_a_plan_is_unknown() -> None:
    t = _translator()
    planned = FlexibleSummary("P", status="planned", reason="need_covered")
    assert _row(render_section([planned], t, TODAY)) == "- **P**: None planned"
    no_plan = FlexibleSummary("P", status=None, reason="no_battery")
    assert _row(render_section([no_plan], t, TODAY)) == "- **P**: Unknown"
    assert _row(render_section([FlexibleSummary("P")], t, TODAY)) == "- **P**: Unknown"


def test_the_states_give_the_summary_the_dashboard_values() -> None:
    now = datetime.datetime(2026, 12, 19, 15, 0, tzinfo=datetime.UTC)  # 16:00 CET
    run = _state("on", status="planned", reason="need_covered",
                 runs=[["2026-12-19T14:00+00:00", "2026-12-19T16:30+00:00"], ["2026-12-20T00:00+00:00", "2026-12-20T03:00+00:00"]])
    nxt = _state("2026-12-20T00:00:00+00:00", next_end="2026-12-20T03:00+00:00")
    summary = summary_from_states("P", run, nxt, now)
    assert summary.running_until == _local(2026, 12, 19, 17, 30)  # 16:30 UTC is 17:30 CET
    assert summary.next_run == (_local(2026, 12, 20, 1), _local(2026, 12, 20, 4))
    assert summary.status == "planned" and summary.reason == "need_covered"
    off = summary_from_states("P", _state("off", status="waiting"), _state("unknown"), now)
    assert off.running_until is None and off.next_run is None and off.status == "waiting"
    missing_end = summary_from_states("P", None, _state("2026-12-20T00:00:00+00:00"), now)
    assert missing_end.next_run is None and missing_end.status is None


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_every_language_has_the_section_texts(language: str) -> None:
    texts = load_texts(language)
    for key in ("heading", "running_until", "none_planned", "unknown"):
        assert texts[f"ui.flexible_overview.{key}"], (language, key)
    assert "{end}" in texts["ui.flexible_overview.running_until"], language


def _shown(hass: HomeAssistant, battery) -> object:
    """The battery's coordinator with what the overview reads (the runtime tests' stub has only its engine)."""
    coordinator = battery.runtime_data
    coordinator.hass = hass
    coordinator.entry = battery
    coordinator.attributes = {}
    coordinator.texts = load_texts("en")
    return coordinator


async def test_the_section_of_a_battery_follows_its_load_and_no_calculation_runs_for_it(hass: HomeAssistant, freezer) -> None:
    battery = _battery(hass, None)
    await _start(hass, freezer, _utc(2026, 12, 19, 8, 0), battery_id="battery1", prefix="pool")
    coordinator = _shown(hass, battery)
    coordinator.engine.run_job = Mock()
    coordinator._overview_raw = "PLAN\n" + FLEXIBLE_OVERVIEW_MARKER + "\nEND"
    coordinator._flexible_overview_changed()
    text = coordinator.attributes["overview"]["overview"]
    assert text.startswith("PLAN\n<center>\n\n## 🔌 Flexible loads ##\n\n- **BattMind – pool**: ") and text.endswith("\n</center>\n\n***\nEND"), text
    assert FLEXIBLE_OVERVIEW_MARKER not in text
    coordinator._flexible_overview_changed()  # the same states: the text is not written again
    coordinator.engine.run_job.assert_not_called()


async def test_a_battery_without_loads_keeps_its_text_and_another_batterys_load_is_not_shown(hass: HomeAssistant, freezer) -> None:
    battery = _battery(hass, None)
    coordinator = _shown(hass, battery)
    coordinator._overview_raw = "PLAN\n" + FLEXIBLE_OVERVIEW_MARKER + "\nEND"
    coordinator._flexible_overview_changed()
    assert coordinator.attributes["overview"]["overview"] == "PLAN\nEND"  # no load: the same text as without the marker
    await _start(hass, freezer, _utc(2026, 12, 19, 8, 0), battery_id="other-battery", prefix="cellar")
    coordinator._flexible_overview_changed()
    assert coordinator.attributes["overview"]["overview"] == "PLAN\nEND"


def test_the_section_has_the_heading_and_the_block_of_the_other_overview_sections() -> None:
    """Like the other sections of the overview: a centred block, a `## icon title ##` heading, the loads, and a rule after it."""
    text = render_section([FlexibleSummary("P", status="planned", reason="need_covered")], _translator("en"), TODAY)
    assert text == "\n".join(["<center>", "", f"## {FLEXIBLE_OVERVIEW_ICON} Flexible loads ##", "", "- **P**: None planned", "",
                              "</center>", "", "***"])
    assert with_section("PLAN\n" + FLEXIBLE_OVERVIEW_MARKER + "\nEND", text) == "PLAN\n" + text + "\nEND"
