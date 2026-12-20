"""The planned cost of the next run of a flexible load: the next-start sensor's next_cost and next_cost_unit, and the overview
line and the dashboard Markdown that show them. The cost is that of the one next run, with the guards of the planned cost
(planned_remaining()); a run of the repeated autumn hour is priced in real time."""

from __future__ import annotations

import dataclasses
import datetime
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.battmind.management.dashboard_build import FlexibleView
from custom_components.battmind.utils.flexible import (
    STATUS_INSUFFICIENT,
    STATUS_INVALID,
    STATUS_NO_PRICES,
    STATUS_PRICES_PENDING,
    STATUS_WAITING,
    PriceSlot,
)
from custom_components.battmind.utils.flexible_overview import FlexibleSummary, render_section, summary_from_states
from custom_components.battmind.utils.flexible_power import planned_figures
from custom_components.battmind.utils.formatting import load_texts

from .test_flexible_dashboard import POWER, RUN_NOW, _content, _render
from .test_flexible_overview import TODAY, _local, _row, _state, _translator
from .test_flexible_runtime import DAY, _at, _battery, _hourly, _load, _move, _provider, _run_now, _start, copenhagen  # noqa: F401 (autouse)

NEXT = "sensor.pool_next_start"
PLANNED_COST = "sensor.pool_planned_cost"


def _utc(*args: int) -> datetime.datetime:
    return datetime.datetime(*args, tzinfo=datetime.UTC)


# ---------------------------------------------------------------- the next-start sensor (runtime)


async def test_the_next_start_has_the_cost_of_the_next_run_only(hass: HomeAssistant, freezer) -> None:
    """Two runs, 03:00-04:00 at 0.2 and 05:00-06:00 at 0.3, 1.5 kW: the next run costs 0.3 and the planned cost (both runs) 0.75."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.9, 5: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    nxt = hass.states.get(NEXT)
    assert dt_util.as_local(dt_util.parse_datetime(nxt.state)).hour == 3
    assert nxt.attributes["next_end"].startswith("2026-12-17T04:00")
    assert nxt.attributes["next_cost"] == pytest.approx(0.3)  # 1.5 kW x 0.2 x 1 h
    assert nxt.attributes["next_cost_unit"] == hass.states.get(PLANNED_COST).attributes["unit_of_measurement"]
    assert float(hass.states.get(PLANNED_COST).state) == pytest.approx(0.75)  # both runs: 1.5 kW x (0.2 + 0.3)


async def test_a_run_in_progress_is_not_the_next_run_and_its_cost_is_the_one_after_it(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.9, 5: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    await _move(hass, freezer, _at(DAY, 3))  # the run starts at 03:00
    assert _run_now(hass).state == "on"
    await _move(hass, freezer, _at(DAY, 3, 30))
    assert hass.states.get(NEXT).attributes["next_end"].startswith("2026-12-17T06:00")
    assert float(hass.states.get(NEXT).attributes["next_cost"]) == pytest.approx(0.45)  # 1.5 kW x 0.3 x 1 h at 05:00
    assert float(hass.states.get(PLANNED_COST).state) == pytest.approx(0.6)  # 0.5 h at 0.2 and the run at 0.3, from now


async def test_the_next_cost_of_a_run_through_the_repeated_autumn_hour_counts_both_passes(hass: HomeAssistant, freezer) -> None:
    """The literal figure of test_flexible_runtime (2.2): 00:00 to 03:00 wall clock is 4 real hours on 2026-10-25."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_hourly(autumn, {2: 0.1}, default=1.0)))
    load = _load(await _start(hass, freezer, _at(autumn, 0, 0), hours=3, power_kw=1.0))
    before = _utc(2026, 10, 24, 22, 0) - datetime.timedelta(minutes=30)  # before the run starts (00:00 CEST = 22:00 UTC)
    run, cost = load.next_run_and_cost(before)
    assert run[1].replace(tzinfo=None) == datetime.datetime(2026, 10, 25, 3, 0)  # 03:00 CET, the real end
    assert cost == pytest.approx(2.2)


async def test_without_a_power_the_next_start_has_no_cost(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.9, 5: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2)
    assert "next_cost" not in hass.states.get(NEXT).attributes
    assert "next_cost_unit" not in hass.states.get(NEXT).attributes
    assert _load(entry).next_run_and_cost(dt_util.utcnow())[1] is None


@pytest.mark.parametrize(("field", "value"), [
    ("status", STATUS_NO_PRICES),
    ("status", STATUS_INVALID),
    ("status", STATUS_WAITING),
    ("status", STATUS_PRICES_PENDING),
    ("mandatory_only", True),
])
async def test_a_next_run_without_known_prices_or_with_mandatory_only_has_no_cost(hass: HomeAssistant, freezer, field, value) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.9, 5: 0.3})))
    load = _load(await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5))
    load.plan = dataclasses.replace(load.plan, **{field: value})
    run, cost = load.next_run_and_cost(dt_util.utcnow())
    assert run is not None and cost is None  # the run is known, its cost is not: never 0


async def test_a_next_run_with_an_unpriced_minute_has_no_cost(hass: HomeAssistant, freezer) -> None:
    """A price missing inside the next run (a slot with no price) gives no cost, never 0."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.9, 5: 0.3})))
    load = _load(await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5))
    load._plan_slots = [dataclasses.replace(slot, price=None) for slot in load._plan_slots]
    run, cost = load.next_run_and_cost(dt_util.utcnow())
    assert run is not None and cost is None


async def test_a_changed_utc_offset_or_an_unpriced_window_or_a_cut_run_has_no_cost(hass: HomeAssistant, freezer, monkeypatch) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.9, 5: 0.3})))
    load = _load(await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5))
    now = dt_util.utcnow()
    assert load.next_run_and_cost(now)[1] is not None
    load._plan_offset = datetime.timedelta(hours=5)  # the offset of the plan is not the one of now
    assert load.next_run_and_cost(now) == (load.next_run(now), None)
    load._plan_offset = None
    monkeypatch.setattr(load, "_run_cut_at_change", lambda now: True)
    assert load.next_run_and_cost(now) == (load.next_run(now), None)
    monkeypatch.undo()
    load.plan = dataclasses.replace(load.plan, status=STATUS_INSUFFICIENT)
    monkeypatch.setattr(load, "_unpriced_left", lambda plan, now: True)
    assert load.next_run_and_cost(now) == (load.next_run(now), None)


async def test_the_cost_unit_is_the_one_of_the_planned_cost(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.9, 5: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    assert hass.states.get(NEXT).attributes["next_cost_unit"] == hass.states.get(PLANNED_COST).attributes["unit_of_measurement"]


# ---------------------------------------------------------------- the planned figures of one run (real time)


def test_a_run_in_the_second_pass_of_the_repeated_hour_is_priced_in_real_time() -> None:
    """Copenhagen, 2026-10-25: the repeated hour 02:00-03:00 has one price key (0.1) that is paid for both passes. The second
    pass is 01:00-02:00 UTC (02:00-03:00 CET). Seen from 00:30 UTC (still the first pass) at 1 kW it costs 0.1 for 1 kWh."""
    tz = ZoneInfo("Europe/Copenhagen")
    slots = [PriceSlot(datetime.datetime(2026, 10, 25, 2), datetime.datetime(2026, 10, 25, 3), 0.1)]
    assert planned_figures([(_utc(2026, 10, 25, 1), _utc(2026, 10, 25, 2))], slots, 1.0, tz, _utc(2026, 10, 25, 0, 30)) == (
        pytest.approx(0.1), pytest.approx(1.0))


def test_a_run_over_both_passes_of_the_repeated_hour_pays_the_key_twice() -> None:
    tz = ZoneInfo("Europe/Copenhagen")
    slots = [PriceSlot(datetime.datetime(2026, 10, 25, 2), datetime.datetime(2026, 10, 25, 3), 0.1)]
    cost, energy = planned_figures([(_utc(2026, 10, 25, 0), _utc(2026, 10, 25, 2))], slots, 1.0, tz, _utc(2026, 10, 24, 23))
    assert cost == pytest.approx(0.2) and energy == pytest.approx(2.0)


# ---------------------------------------------------------------- the overview line


def test_the_next_run_line_has_its_cost_and_unit_after_the_run() -> None:
    summary = FlexibleSummary("P", next_run=(_local(2026, 12, 20, 1), _local(2026, 12, 20, 2)), next_cost=1.23, cost_unit="DKK")
    assert _row(render_section([summary], _translator("en"), TODAY)) == "- **P**: 2026-12-20 01:00–02:00 · 1.23 DKK"


@pytest.mark.parametrize("kwargs", [{}, {"next_cost": None, "cost_unit": "DKK"}, {"next_cost": 1.2, "cost_unit": None}])
def test_without_a_known_cost_or_unit_the_line_has_no_cost(kwargs) -> None:
    summary = FlexibleSummary("P", next_run=(_local(2026, 12, 20, 1), _local(2026, 12, 20, 2)), **kwargs)
    assert _row(render_section([summary], _translator("en"), TODAY)) == "- **P**: 2026-12-20 01:00–02:00"


def test_a_running_load_shows_the_cost_of_the_next_run_after_the_next_run() -> None:
    t = _translator("en")
    summary = FlexibleSummary("P", running_until=_local(2026, 12, 19, 16), next_run=(_local(2026, 12, 20, 1), _local(2026, 12, 20, 2)),
                              next_cost=1.23, cost_unit="DKK")
    assert _row(render_section([summary], t, TODAY)) == (
        f"- **P**: {t('ui.flexible_overview.running_until', end='16:00')} · 2026-12-20 01:00–02:00 · 1.23 DKK")


@pytest.mark.parametrize(("attributes", "cost", "unit"), [
    ({"next_cost": 1.234, "next_cost_unit": "DKK"}, 1.23, "DKK"),
    ({"next_cost": -0.0, "next_cost_unit": "DKK"}, 0.0, "DKK"),  # never -0.00
    ({"next_cost": float("nan"), "next_cost_unit": "DKK"}, None, None),
    ({"next_cost": float("inf"), "next_cost_unit": "DKK"}, None, None),
    ({"next_cost": True, "next_cost_unit": "DKK"}, None, None),
    ({"next_cost": "1.2", "next_cost_unit": "DKK"}, None, None),
    ({"next_cost": 1.2, "next_cost_unit": ""}, None, None),
    ({"next_cost": 1.2}, None, None),
    ({"next_cost_unit": "DKK"}, None, None),
])
def test_the_states_give_the_cost_only_as_a_finite_number_with_a_unit(attributes, cost, unit) -> None:
    summary = summary_from_states("P", None, _state("2026-12-20T00:00:00+00:00", next_end="2026-12-20T03:00+00:00", **attributes),
                                  _local(2026, 12, 19, 12))
    assert summary.next_run is not None
    assert (summary.next_cost, summary.cost_unit) == (cost, unit)
    assert repr(summary.next_cost) != "-0.0"  # equal to 0.0 in ==, but it would be written as -0.00


def test_a_next_run_from_the_run_list_has_no_cost() -> None:
    run = _state("on", status="planned", runs=[["2026-12-20T00:00:00+00:00", "2026-12-20T03:00:00+00:00"]])
    summary = summary_from_states("P", run, None, _local(2026, 12, 19, 12))
    assert summary.next_run is not None and summary.next_cost is None


# ---------------------------------------------------------------- the dashboard Markdown


async def test_the_markdown_has_the_cost_of_the_next_run_with_its_unit(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    texts = load_texts("en")
    content = _content(flexible=[FlexibleView("Pool", POWER, True)])
    hass.states.async_set(RUN_NOW, "off", {"status": "planned", "reason": "need_covered"})
    hass.states.async_set(NEXT, "2026-12-19T13:30:00+00:00",
                          {"next_end": "2026-12-19T16:30:00+00:00", "next_cost": 1.2, "next_cost_unit": "DKK"})
    text = _render(hass, content)
    assert f"- **{texts['dashboard.flex_label_next_start']}:** 2026-12-19 14:30–17:30 · 1.20 DKK\n" in text


@pytest.mark.parametrize("attributes", [
    {"next_end": "2026-12-19T16:30:00+00:00"},
    {"next_end": "2026-12-19T16:30:00+00:00", "next_cost": None, "next_cost_unit": "DKK"},
    {"next_end": "2026-12-19T16:30:00+00:00", "next_cost": 1.2},
    {"next_end": "2026-12-19T16:30:00+00:00", "next_cost": "1.2", "next_cost_unit": "DKK"},
])
async def test_the_markdown_has_no_cost_text_without_a_known_cost_and_unit_and_never_a_zero(hass: HomeAssistant, attributes) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    texts = load_texts("en")
    content = _content(flexible=[FlexibleView("Pool", POWER, True)])
    hass.states.async_set(RUN_NOW, "off", {"status": "planned", "reason": "need_covered"})
    hass.states.async_set(NEXT, "2026-12-19T13:30:00+00:00", attributes)
    text = _render(hass, content)
    assert f"- **{texts['dashboard.flex_label_next_start']}:** 2026-12-19 14:30–17:30\n" in text
    assert "0.00" not in text and "DKK" not in text and "·" not in text


async def test_an_unknown_next_start_shows_a_dash_and_no_cost(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    texts = load_texts("en")
    content = _content(flexible=[FlexibleView("Pool", POWER, True)])
    hass.states.async_set(RUN_NOW, "off", {"status": "planned", "reason": "need_covered"})
    hass.states.async_set(NEXT, "unknown", {"next_end": None, "next_cost": 1.2, "next_cost_unit": "DKK"})
    text = _render(hass, content)
    assert f"- **{texts['dashboard.flex_label_next_start']}:** –\n" in text
    assert "DKK" not in text


async def test_the_markdown_and_the_overview_write_the_same_cost(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    attributes = {"next_end": "2026-12-19T16:30:00+00:00", "next_cost": 1.5, "next_cost_unit": "DKK"}
    content = _content(flexible=[FlexibleView("Pool", POWER, True)])
    hass.states.async_set(RUN_NOW, "off", {"status": "planned", "reason": "need_covered"})
    hass.states.async_set(NEXT, "2026-12-19T13:30:00+00:00", attributes)
    line = _row(render_section([summary_from_states("Pool", hass.states.get(RUN_NOW), hass.states.get(NEXT), _local(2026, 12, 19, 12))],
                               _translator("en"), TODAY))
    assert line.endswith("· 1.50 DKK")
    assert "· 1.50 DKK\n" in _render(hass, content)
