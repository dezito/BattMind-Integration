"""The review round of the flexible loads: the restore of a paused load, the neutral state after a resume, the next start worked
out once per write, the overview's escaping and unknown states, the signal to the battery overview, the debug export and a
dashboard that cannot be written."""

from __future__ import annotations

import datetime
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.battmind.const import SIGNAL_FLEXIBLE_OVERVIEW
from custom_components.battmind.coordinator import BattMindCoordinator
from custom_components.battmind.coordinator.flexible import BattMindFlexibleLoad, planning as flexible_planning
from custom_components.battmind.engine import JobResult
from custom_components.battmind.management.dashboard_build import setup as dashboard_setup
from custom_components.battmind.management.debug_export import _exported_attributes
from custom_components.battmind.utils.flexible_overview import (
    FLEXIBLE_OVERVIEW_MARKER,
    FlexibleSummary,
    render_section,
    summary_from_states,
)
from custom_components.battmind.utils.formatting import load_texts

from .test_flexible_planning_switch import CHEAP, DAY, _switch_now
from .flexible_helpers import (  # noqa: F401 (copenhagen: the autouse time zone)
    _at, _battery, _load, _provider, _quarters, _record_on, _run_now, _start, _store_data, _stored, _utc_iso, copenhagen,
)
from .planner_helpers import planned

TODAY = datetime.date(2026, 12, 19)
HELD_RUN = "binary_sensor.pool_run_now"


def _row(section: str) -> str:
    """The one line of a load in a rendered section (the rows start with '- ')."""
    return next(line for line in section.splitlines() if line.startswith("- "))


def _translator(language: str = "en"):
    texts = load_texts(language)
    return lambda key, default=None, **fmt: texts.get(key, default if default is not None else key)


def _state(state: str, **attributes) -> SimpleNamespace:
    return SimpleNamespace(state=state, attributes=attributes)


def _local(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    return _at(day, hour, minute)


async def test_a_paused_load_restored_with_a_running_block_does_not_run(hass: HomeAssistant, freezer, hass_storage) -> None:
    """A stored block of a load that is paused (planning False) is not restored as running: nothing runs and run_now is never on,
    not even for the moment of the restart."""
    now = _at(DAY, 10)
    _store_data(
        hass_storage, "flex1", planning=False, window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
        block_counted=True,
    )
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    changes = _record_on(hass, HELD_RUN)
    entry = await _start(hass, freezer, now, entry_id="flex1", hours=2, contiguous=True, min_run_minutes=60)
    state = _run_now(hass)
    assert state.state == "off" and state.attributes["status"] == "paused" and state.attributes["reason"] == "paused"
    assert not _load(entry).running and _stored(hass_storage, entry)["running_since"] is None  # the stored block is written off
    assert all(new != "on" for _, new in changes), "a paused load is never on, not even after a restart"


async def test_right_after_a_resume_the_row_is_neither_paused_nor_none_planned(hass: HomeAssistant, freezer, monkeypatch) -> None:
    """While the calculation of the resume is held in the executor the row says it is being planned: not paused."""
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=3)
    real_plan = flexible_planning.plan_flexible
    held: dict[str, bool] = {"block": False}
    entered, release = threading.Event(), threading.Event()

    def plan(*args, **kwargs):
        if held["block"]:
            held["block"] = False
            entered.set()
            release.wait(10)
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(flexible_planning, "plan_flexible", plan)
    await _switch_now(hass, "turn_off")
    held["block"] = True
    await _switch_now(hass, "turn_on")
    await hass.async_add_executor_job(entered.wait, 10)
    attributes = _run_now(hass).attributes
    assert attributes["status"] != "paused" and attributes["reason"] != "paused"
    release.set()
    await hass.async_block_till_done()


async def test_the_next_start_is_worked_out_once_per_write(hass: HomeAssistant, freezer, monkeypatch) -> None:
    """One write of the flexible load's entities calculates the next run once (the next-start sensor keeps it for its attributes)."""
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=3)
    load = _load(entry)
    original = BattMindFlexibleLoad.next_run
    calls: list[datetime.datetime | None] = []

    def counting(self, now=None):
        calls.append(now)
        return original(self, now)

    monkeypatch.setattr(BattMindFlexibleLoad, "next_run", counting)
    async_dispatcher_send(hass, load.signal)
    await hass.async_block_till_done()
    assert len(calls) == 1
    assert hass.states.get("sensor.pool_next_start").state == "2026-12-20T00:00:00+00:00"


async def test_switching_the_load_tells_the_battery_overview(hass: HomeAssistant, freezer) -> None:
    """The overview of the battery is told when a load shows a new state (_show): the signal is sent, so the section is written again."""
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=3)
    received: list[str] = []
    async_dispatcher_connect(hass, SIGNAL_FLEXIBLE_OVERVIEW.format(entry_id=_load(entry).battery_entry_id), lambda: received.append("x"))
    await _switch_now(hass, "turn_off")
    await hass.async_block_till_done()
    assert received, "a load that changes its shown state tells the battery overview"


def test_a_title_with_markdown_or_html_characters_is_escaped_and_stays_on_one_line() -> None:
    title = "Pool *big* _x_ [a] `c` | <b>d</b>\nnext"
    text = render_section([FlexibleSummary(title, status="waiting", reason="waiting_for_prices")], _translator(), TODAY)
    rows = [row for row in text.splitlines() if row.startswith("- ")]
    assert len(rows) == 1, "a line break in a title does not start a new list item"
    line = rows[0]
    assert "\\*big\\*" in line and "\\_x\\_" in line and "\\[a\\]" in line and "\\`c\\`" in line and "\\|" in line
    assert "&lt;b&gt;d&lt;/b&gt;" in line and "<b>" not in line


def test_a_load_without_a_battery_is_unknown_and_not_no_prices() -> None:
    t = _translator()
    for reason in ("battery_not_loaded", "no_battery"):
        summary = summary_from_states("P", _state("off", status="no_prices", reason=reason), None, _local(TODAY, 12))
        assert _row(render_section([summary], t, TODAY)) == "- **P**: Unknown"


def test_a_missing_next_start_entity_takes_the_first_run_still_to_come_and_is_not_none_planned() -> None:
    now = _local(TODAY, 12)
    runs = [["2026-12-19T10:00:00+01:00", "2026-12-19T11:00:00+01:00"], ["2026-12-20T01:00:00+01:00", "2026-12-20T04:00:00+01:00"]]
    summary = summary_from_states("P", _state("off", status="planned", reason="need_covered", runs=runs), None, now)
    assert summary.next_run is not None and summary.next_run[0] == _local(datetime.date(2026, 12, 20), 1)
    line = _row(render_section([summary], _translator(), TODAY))
    assert line.endswith("2026-12-20 01:00–04:00") and "None planned" not in line


def test_an_unavailable_next_start_is_unknown_and_not_none_planned() -> None:
    summary = summary_from_states("P", _state("off", status="planned", reason="need_covered"),
                                  _state("unavailable"), _local(TODAY, 12))
    assert summary.next_known is False
    assert _row(render_section([summary], _translator(), TODAY)) == "- **P**: Unknown"


def test_the_debug_export_has_the_overview_text_without_the_flexible_section() -> None:
    section = "**Flexible loads**\n- **Pool**: Unknown"
    coordinator = SimpleNamespace(
        attributes={"overview": {"overview": "Plan\n" + section}, "other": {"a": 1}}, _overview_raw="Plan",
    )
    exported = _exported_attributes(coordinator)
    assert exported["overview"]["overview"] == "Plan"
    assert exported["other"] == {"a": 1}
    assert coordinator.attributes["overview"]["overview"] == "Plan\n" + section, "the battery's own attributes are not changed"


async def test_a_dashboard_that_cannot_be_written_does_not_stop_the_battery(hass: HomeAssistant, monkeypatch, caplog) -> None:
    assert await async_setup_component(hass, "lovelace", {})

    async def broken(*args, **kwargs):
        raise ValueError("no room for the sections")

    monkeypatch.setattr(dashboard_setup, "_async_write_dashboard", broken)
    entry = Mock(entry_id="flex1")
    await dashboard_setup.async_setup_dashboard(hass, entry, {"language": "en"}, "pool")
    assert "pool-dashboard" not in hass.data[LOVELACE_DATA].dashboards
    assert "Could not create the BattMind dashboard" in caplog.text


def test_the_overview_kept_in_the_history_has_no_flexible_marker() -> None:
    engine, _ = planned(0, 30, {"optimizer_control": True}, solar=True, negative=True)
    assert FLEXIBLE_OVERVIEW_MARKER not in engine.last_overview


async def test_a_paused_restore_does_not_restore_the_block_in_memory(hass: HomeAssistant, freezer, hass_storage) -> None:
    """The restore itself keeps a paused load's block off (the guard in _restore), and the stored block is written off at once."""
    now = _at(DAY, 0, 30)
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, now, hours=3)
    load = _load(entry)
    assert not load.running, "the premise: nothing runs before the restore"
    _store_data(
        hass_storage, entry.entry_id, planning=False, window_start=_utc_iso(_at(DAY, 0)), done_seconds=600.0, starts_used=1,
        running_since=_utc_iso(now - datetime.timedelta(minutes=10)), saved_at=_utc_iso(now - datetime.timedelta(minutes=2)),
        block_counted=True,
    )
    await load._restore(now)
    assert load.planning is False and load.running is False
    assert _stored(hass_storage, entry)["running_since"] is None


async def test_a_run_that_starts_now_is_not_the_next_start(hass: HomeAssistant, freezer) -> None:
    """The block that starts at this moment runs now: it is not the next start (the next run is after it, here none)."""
    _battery(hass, _provider(_quarters(DAY, CHEAP)))
    entry = await _start(hass, freezer, _at(DAY, 1, 0), hours=3)
    load = _load(entry)
    assert load.running, "the premise: the block starts at this moment"
    assert load.next_run(dt_util.as_utc(_at(DAY, 1, 0))) is None


async def test_the_publish_puts_the_flexible_section_in_place_of_the_marker(hass: HomeAssistant, monkeypatch) -> None:
    """_async_publish writes the overview with the section in place of the marker; the text with the marker is kept for the refresh."""
    coordinator = object.__new__(BattMindCoordinator)
    coordinator.hass = hass
    coordinator.entry = SimpleNamespace(entry_id="battery1")
    coordinator.attributes, coordinator.data = {}, {}
    coordinator.last_job = None
    coordinator.action_store = None
    coordinator.solar_kwh_total = None
    coordinator.storage = None
    coordinator._overview_raw = None
    coordinator.t = _translator()
    monkeypatch.setattr(coordinator, "_flexible_summaries", lambda: [FlexibleSummary("Pool", status="waiting", reason="waiting_for_prices")])
    monkeypatch.setattr(coordinator, "_push_notices", lambda result: None)
    raw = "Plan line\n" + FLEXIBLE_OVERVIEW_MARKER + "\nEnd"
    await coordinator._async_publish(JobResult(attributes={"overview": {"overview": raw}}), "test")
    text = coordinator.attributes["overview"]["overview"]
    assert FLEXIBLE_OVERVIEW_MARKER not in text
    assert text.startswith("Plan line\n<center>\n\n## 🔌 Flexible loads ##\n\n") and text.endswith("\n***\nEnd")
    assert coordinator._overview_raw == raw