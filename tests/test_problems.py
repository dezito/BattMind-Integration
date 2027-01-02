"""The problem sensor: the list with its delays (management/problems.py), what the coordinator asks (coordinator/problems.py), the
entity, the texts and the dashboard."""
from __future__ import annotations

import dataclasses
import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from homeassistant.components.automation import DOMAIN as AUTOMATION
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_mock_service

from custom_components.battmind.const import DOMAIN, build_config
from custom_components.battmind.coordinator import problems as source
from custom_components.battmind.engine.planner.future.optimizer import SALE_RULES
from custom_components.battmind.engine.state import JobResult
from custom_components.battmind.management import dependency_checks as checks
from custom_components.battmind.management.dashboard_build import render_dashboard
from custom_components.battmind.management.debug_export import async_debug_data
from custom_components.battmind.management.notifier import CATEGORIES
from custom_components.battmind.management.problems import DELAY, DELAYS, PROBLEMS, RESTORE_MAX_AGE, RESTORE_WAIT, ProblemList
from custom_components.battmind.utils.formatting import load_texts

from .conftest import CONSUMPTION, PREFIX, async_unload_and_join, set_source_states
from .engine_helpers import DAY, OPTIONS, snapshot, started_engine

SENSOR = f"binary_sensor.{PREFIX}_problem"
KEY = "consumption_frozen"  # one with the usual delays
BEFORE, AFTER = DELAY


# --- the list ----------------------------------------------------------------------------------------------------------


def judged(found: ProblemList, now: float) -> bool | None:
    found.evaluate(now, True)
    return found.state


def test_a_problem_counts_after_its_delay_and_is_over_after_another() -> None:
    found = ProblemList()
    assert judged(found, 0.0) is False
    found.report(KEY, True, 10.0)
    assert judged(found, 10.0 + BEFORE - 1) is False and found.shown == []
    assert judged(found, 10.0 + BEFORE) is True and found.shown == [(KEY, 10.0)]  # since it was first seen
    found.report(KEY, False, 1000.0)
    assert judged(found, 1000.0 + AFTER - 1) is True
    assert judged(found, 1000.0 + AFTER) is False and found.shown == []


def test_a_problem_that_is_gone_is_over_although_it_is_judged_every_minute() -> None:
    found = ProblemList()
    found.report(KEY, True, 0.0)
    assert judged(found, BEFORE) is True
    for minute in range(int(AFTER / 60.0) + 1):
        found.report(KEY, False, 1000.0 + minute * 60.0)
        judged(found, 1000.0 + minute * 60.0)
    assert found.shown == []


def test_the_oldest_problem_is_first() -> None:
    found = ProblemList()
    for key, since in (("history_failed", 5.0), ("sensor_units", 9.0), ("plan_failed", 5.0)):
        found.report(key, True, since)
    judged(found, 5000.0)
    assert found.shown == [("plan_failed", 5.0), ("history_failed", 5.0), ("sensor_units", 9.0)]


@pytest.mark.parametrize("key", ["prices_missing", "sell_prices_missing"])
def test_missing_prices_wait_half_an_hour(key: str) -> None:
    problems = ProblemList()
    problems.report(key, True, 0.0)
    problems.evaluate(1799.0, True)
    assert problems.shown == [] and problems.state is None
    problems.evaluate(1800.0, True)
    assert problems.shown == [(key, 0.0)]


def test_a_short_absence_is_no_problem_and_a_short_return_is_not_its_end() -> None:
    found = ProblemList()
    assert judged(found, 0.0) is False
    for start in range(0, 3000, 200):  # away for 100 s, there for 100 s
        found.report(KEY, True, start)
        assert judged(found, start + 100) is False
        found.report(KEY, False, start + 100)
    found.report(KEY, True, 4000.0)
    assert judged(found, 4000.0 + BEFORE) is True
    found.report(KEY, False, 5000.0)
    found.report(KEY, True, 5000.0 + AFTER - 10)
    assert judged(found, 6000.0) is True and found.shown == [(KEY, 4000.0)]


def test_not_judged_changes_nothing_and_an_unknown_key_is_left_out() -> None:
    found = ProblemList()
    found.report(KEY, None, 0.0)
    found.report("storm", True, 0.0)
    assert judged(found, 1e6) is False
    found.report(KEY, True, 1e6)
    assert judged(found, 1e6 + BEFORE) is True
    found.report(KEY, None, 1e6 + 2 * BEFORE)
    assert judged(found, 2e6) is True


def test_a_short_answer_before_it_can_not_be_judged_does_not_end_a_problem() -> None:
    found = ProblemList()
    found.report(KEY, True, 0.0)
    judged(found, BEFORE)
    for second in range(0, 7200, 60):  # it answers for 2 minutes of every 10, and says nothing in the others
        found.report(KEY, False if second % 600 < 120 else None, 1000.0 + second)
        assert judged(found, 1000.0 + second) is True and found.shown == [(KEY, 0.0)]
    for second in range(0, int(AFTER) + 1, 60):
        found.report(KEY, False, 9000.0 + second)
        assert judged(found, 9000.0 + second) is (second < AFTER)


def test_the_state_is_unknown_until_everything_is_judged_and_nothing_waits() -> None:
    found = ProblemList()
    found.evaluate(0.0, False)
    assert found.state is None
    found.report(KEY, True, 0.0)
    assert judged(found, 1.0) is None  # something is waiting: not "off" first and then "on"
    assert judged(found, BEFORE) is True
    # a problem counts also before the rest is judged
    found = ProblemList()
    found.report("start_failed", True, 0.0)
    found.evaluate(0.0, False)
    assert found.state is True
    # once it has been known, a new one that waits does not make it unknown again
    found = ProblemList()
    assert judged(found, 0.0) is False
    found.report(KEY, True, 1.0)
    assert judged(found, 2.0) is False


def restarted(problems: dict, saved: float = 1000.0, now: float = 1060.0) -> ProblemList:
    found = ProblemList()
    found.restore({"saved": saved, "problems": problems}, now)
    return found


def test_a_problem_that_waited_before_the_restart_goes_on_from_there() -> None:
    """The time nothing ran is not counted: an hour of it is not an hour of a problem."""
    before = ProblemList()
    before.report(KEY, True, 100.0)
    judged(before, 200.0)
    kept = before.as_dict(200.0)  # it has lasted 100 s
    found = ProblemList()
    found.restore(kept, 4000.0)
    found.evaluate(4000.0, False)
    assert found.state is None and found.shown == []
    assert found.as_dict(4005.0)["waiting"] == {KEY: 100.0}  # a restart again before it is seen
    found.report(KEY, True, 4010.0)
    assert judged(found, 4010.0) is None and judged(found, 3910.0 + BEFORE - 1) is None
    assert judged(found, 3910.0 + BEFORE) is True and found.shown == [(KEY, 3910.0)]
    # the same when it is seen again before the state is restored
    found = ProblemList()
    found.report(KEY, True, 4010.0)
    found.restore(kept, 4011.0)
    assert judged(found, 3910.0 + BEFORE - 1) is None and judged(found, 3910.0 + BEFORE) is True
    # it was solved meanwhile, or nobody judges it any more
    found = ProblemList()
    found.restore(kept, 4000.0)
    found.report(KEY, False, 4010.0)
    assert judged(found, 4010.0) is False
    found = ProblemList()
    found.restore(kept, 4000.0)
    assert judged(found, 4000.0 + RESTORE_WAIT - 1) is None and judged(found, 4000.0 + RESTORE_WAIT) is False
    for waiting in ([KEY], {KEY: "x"}, {KEY: -1.0}, {"storm": 1.0}):
        found = ProblemList()
        found.restore({"saved": 200.0, "problems": {}, "waiting": waiting}, 4000.0)
        assert judged(found, 4000.0) is False, waiting


def test_a_plan_that_fails_and_reloads_faster_than_the_delay_is_shown() -> None:
    """Planning every minute: the third failure reloads the integration after two minutes."""
    found, now = ProblemList(), 0.0
    for _ in range(4):
        for _ in range(3):
            found.report("plan_failed", True, now)
            found.evaluate(now, True)
            now += 60.0
        kept, found = found.as_dict(now - 60.0), ProblemList()
        found.restore(kept, now)
    assert found.state is True and [key for key, _ in found.shown] == ["plan_failed"]


def test_a_problem_that_was_shown_stays_shown_until_it_is_judged() -> None:
    """A plan that keeps failing reloads the integration every quarter of an hour: the sensor must not go off "on" and back each time."""
    def reloaded() -> ProblemList:
        before = ProblemList()
        before.report(KEY, True, 100.0)
        before.report("sensor_units", True, 200.0)
        before.report("history_failed", True, 900.0)  # (does not count yet)
        assert judged(before, 1000.0) is True
        found = ProblemList()
        found.restore(before.as_dict(1000.0), 1060.0)
        return found

    found = reloaded()
    assert judged(found, 1060.0) is True and found.shown == [(KEY, 100.0), ("sensor_units", 200.0)]
    found.report(KEY, None, 1100.0)
    found.report("sensor_units", False, 1100.0)
    assert judged(found, 1100.0) is True
    found.report(KEY, True, 1200.0)
    assert judged(found, 1060.0 + RESTORE_WAIT) is True and found.shown == [(KEY, 100.0)]
    # it is over: after the usual delay, not at once
    found = reloaded()
    found.report(KEY, False, 1100.0)
    found.report("sensor_units", False, 1100.0)
    assert judged(found, 1100.0 + AFTER - 1) is True and judged(found, 1100.0 + AFTER) is None  # (the one that waits is not judged)
    # nobody judges it any more
    found = reloaded()
    assert judged(found, 1060.0 + RESTORE_WAIT - 1) is True and judged(found, 1060.0 + RESTORE_WAIT) is False
    # it was solved, and the answer takes longer than RESTORE_WAIT to count: only the delay decides
    found = reloaded()
    found.report(KEY, False, 1060.0 + RESTORE_WAIT - 1)
    assert judged(found, 1060.0 + RESTORE_WAIT) is True


def test_what_the_first_version_kept_of_a_waiting_problem_is_left_out() -> None:
    found = ProblemList()
    found.restore({"saved": 1000.0, "problems": {KEY: 100.0, "sensor_units": 900.0}, "shown": [KEY]}, 1060.0)
    assert judged(found, 1060.0) is True and found.shown == [(KEY, 100.0)]
    found = ProblemList()
    found.restore({"saved": 1000.0, "problems": {KEY: 100.0}, "shown": "consumption_frozen"}, 1060.0)
    assert judged(found, 1060.0) is False


def test_what_was_over_before_the_restart_or_is_malformed_or_old_is_not_kept() -> None:
    before = ProblemList()
    before.report(KEY, True, 100.0)
    judged(before, 1000.0)
    before.report(KEY, False, 1001.0)
    assert before.as_dict(1002.0)["problems"] == {}
    for data in (None, [], {"saved": "x", "problems": {KEY: 1.0}}, {"saved": 1000.0, "problems": [KEY]}, {"saved": 1000.0, "problems": {KEY: "x", "storm": 1.0, "sensor_units": 1e9}}):
        found = ProblemList()
        found.restore(data, 1060.0)
        assert judged(found, 1060.0) is False, data
    late = 1000.0 + RESTORE_MAX_AGE
    assert judged(restarted({KEY: 100.0}, now=late), late) is True and judged(restarted({KEY: 100.0}, now=late + 1), late + 1) is False
    # what is seen before the state is restored keeps its report, with the earlier time
    found = ProblemList()
    found.report(KEY, True, 1050.0)
    found.restore({"saved": 1000.0, "problems": {KEY: 100.0}}, 1060.0)
    assert judged(found, 1060.0) is True and found.shown == [(KEY, 100.0)]


def test_every_check_of_the_integration_is_a_problem_or_left_out_on_purpose() -> None:
    """A new repair or push condition has to be put in one of the two lists."""
    repairs = {*checks.HEALTH_ISSUES, checks.ISSUE_STROMLIGNING, checks.ISSUE_SOLCAST, checks.ISSUE_FORECAST_ONLY, checks.ISSUE_OLD_CARDS}
    used = [name for names in source.ISSUES.values() for name in names]
    assert len(used) == len(set(used)) and {*used, *source.NOT_PROBLEMS} == repairs and not set(used) & set(source.NOT_PROBLEMS)
    pushed = {kind for kind, category in CATEGORIES.items() if category == "problems"}
    also_repairs = {"plan_not_followed", "battery_not_following", "entities_missing", "consumption_frozen"}
    assert pushed - set(source.CONDITIONS) - also_repairs == {
        "sensors_unavailable", "job_failing", "level_target_closed",  # (asked on their own, the second as plan_failed; a user's choice)
    }
    assert set(source.ISSUES) | set(source.CONDITIONS.values()) | {"plan_failed", "sensors_unavailable", "fuse_no_measurement"} == set(PROBLEMS)
    assert set(DELAYS) <= set(PROBLEMS)


@pytest.mark.parametrize("language", ["da", "de", "en", "es", "fi", "fr", "it", "nb", "nl", "pl", "sv", "uk"])
def test_every_problem_has_a_short_text_in_every_language(language: str) -> None:
    texts, english = load_texts(language, None), load_texts("en", None)
    found = [texts[f"ui.problem.{key}"] for key in PROBLEMS]
    assert language == "en" or not {english[f"ui.problem.{key}"] for key in PROBLEMS} & set(found)  # (a missing one falls back to English)
    assert len(set(found)) == len(PROBLEMS) and all(10 < len(text) < 200 and "{" not in text for text in found)
    assert texts["dashboard.section_attention"] and "dashboard.help_attention" not in texts  # (no Read more on the overview)


# --- the engine --------------------------------------------------------------------------------------------------------


def test_the_engine_says_when_there_are_no_prices() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    engine = started_engine(now, 50)
    good = engine.run_job(snapshot(now, 50), engine.charge_if_needed, True)
    assert good.error is None and good.conditions["prices_missing"] == (False, {})
    engine.grid_price_cache["using_offline_prices"] = True
    with patch.object(engine, "cheap_grid_charge_hours"):
        assert engine.run_job(snapshot(now, 50), engine.charge_if_needed).conditions["prices_missing"][0] is True


def test_the_engine_says_when_there_are_no_sell_prices_where_they_matter() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))

    def said(options: dict, settings: dict | None = None, buy_offline: bool = False, nothing: bool = False):
        engine = started_engine(now, 50, options=options)
        engine.sell_price_cache["using_offline_prices"] = True
        engine.grid_price_cache["using_offline_prices"] = buy_offline
        with patch.object(engine, "cheap_grid_charge_hours"), patch.object(type(engine.price_provider.providers[0]), "sells_nothing", nothing, create=True):
            return engine.run_job(snapshot(now, 50, settings), engine.charge_if_needed).conditions["sell_prices_missing"][0]

    sensor = {"energidataservice_sell_entity_id": "sensor.price"}
    solar = {**sensor, "production_entity_id": "sensor.solar"}
    no_sale = dict.fromkeys(SALE_RULES, False)
    assert said(solar, no_sale) is True
    assert said(sensor, {**no_sale, SALE_RULES[0]: True}) is True
    assert said(sensor, no_sale) is False  # nothing to sell with
    assert said({"production_entity_id": "sensor.solar"}, no_sale) is False  # no sensor chosen: BattMind makes the sell price itself
    assert said(solar, no_sale, nothing=True) is False  # a sale is worth nothing whatever happens
    assert said(solar, no_sale, buy_offline=True) is False  # no prices at all: one problem, not two
    engine = started_engine(now, 50, options=solar)
    assert engine.run_job(snapshot(now, 50), engine.charge_if_needed, True).conditions["sell_prices_missing"][0] is False


# --- the coordinator and the entity ------------------------------------------------------------------------------------


class Clock:
    def __init__(self, coordinator, monkeypatch) -> None:
        self.now = dt_util.utcnow().timestamp()
        self.coordinator = coordinator
        monkeypatch.setattr(source, "time", SimpleNamespace(time=lambda: self.now))

    def later(self, seconds: float) -> None:
        self.now += seconds
        self.coordinator.check_problems()

    def settle(self) -> list[str]:
        """What is shown when it has been as it is for longer than every delay."""
        self.later(0)
        self.later(2000)
        return [key for key, _ in self.coordinator.problems.shown]


@pytest.fixture
async def clock(hass: HomeAssistant, loaded_entry, monkeypatch) -> Clock:
    clock = Clock(loaded_entry.runtime_data, monkeypatch)
    clock.later(0)
    await hass.async_block_till_done()
    return clock


def keys(hass: HomeAssistant) -> list[str]:
    return hass.states.get(SENSOR).attributes["keys"]


def repair(hass: HomeAssistant, entry, name: str) -> str:
    issue_id = f"{entry.entry_id}_{name}"
    ir.async_create_issue(
        hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=name, translation_placeholders={},
    )
    return issue_id


async def test_nothing_wrong_is_off(hass: HomeAssistant, clock: Clock) -> None:
    state = hass.states.get(SENSOR)
    assert state.state == "off" and state.attributes["count"] == 0 and state.attributes["problems"] == []
    assert state.attributes["device_class"] == "problem"


async def test_before_the_checks_have_run_it_is_unknown(hass: HomeAssistant, clock: Clock) -> None:
    coordinator = clock.coordinator
    coordinator.problems = ProblemList()
    coordinator.health_watcher.checked = False
    coordinator.problems.restore({"saved": clock.now, "problems": {"sensor_units": clock.now - 500}}, clock.now)
    clock.later(1)
    clock.later(AFTER)
    assert [key for key, _ in coordinator.problems.shown] == ["sensor_units"]  # a repair that is not there yet does not say that it is over
    coordinator.problems = ProblemList()
    clock.later(1)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "unknown"
    coordinator.health_watcher.checked = True
    del coordinator.attributes["powerwall_action"]["calculation_ok"]  # no plan yet
    clock.later(1)
    assert coordinator.problems.state is None


async def test_a_repair_is_a_problem_until_it_is_gone_or_ignored(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    issue_id = repair(hass, loaded_entry, checks.ISSUE_ENTITY_UNITS)
    clock.later(1)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "off"
    clock.later(BEFORE)
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.state == "on" and state.attributes["count"] == 1
    [problem] = state.attributes["problems"]
    assert problem["key"] == "sensor_units" and problem["text"] == clock.coordinator.t("ui.problem.sensor_units")
    assert datetime.datetime.fromisoformat(problem["since"]).utcoffset() is not None
    ir.async_ignore_issue(hass, DOMAIN, issue_id, True)  # the user has decided that it is none
    await hass.async_block_till_done()
    clock.later(AFTER)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "off"


async def test_a_repair_from_before_the_restart_that_is_not_raised_again_is_no_problem(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    issue_id = repair(hass, loaded_entry, checks.ISSUE_ENTITY_UNITS)
    issues = ir.async_get(hass).issues
    issues[(DOMAIN, issue_id)] = dataclasses.replace(issues[(DOMAIN, issue_id)], active=False)
    clock.later(1)
    clock.later(BEFORE)
    assert clock.coordinator.problems.shown == []


async def test_a_hint_or_a_choice_of_the_user_is_no_problem(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    for name in source.NOT_PROBLEMS:
        repair(hass, loaded_entry, name)
    clock.coordinator._push_notices(JobResult(conditions={kind: (True, {}) for kind in ("storm", "level_target_closed", "learning_capacity")}))
    clock.later(10000)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "off"


async def test_the_conditions_count_without_a_notify_service(hass: HomeAssistant, clock: Clock) -> None:
    coordinator = clock.coordinator
    assert not coordinator.notifier._targets
    coordinator._push_notices(JobResult(conditions={kind: (True, {}) for kind in ("battery_level_lost", "temperature_stop", "prices_missing")}))
    coordinator.notice("history_failing", True, error="x")
    clock.later(BEFORE)
    await hass.async_block_till_done()
    assert set(keys(hass)) == {"battery_level_lost", "history_failed"}
    clock.later(2000)
    await hass.async_block_till_done()
    assert set(keys(hass)) == {"battery_level_lost", "history_failed", "battery_stopped", "prices_missing"}
    assert hass.states.get(SENSOR).attributes["count"] == 4


async def test_a_plan_that_fails_or_runs_out_is_a_problem(hass: HomeAssistant, clock: Clock) -> None:
    action = clock.coordinator.attributes["powerwall_action"]
    good = dict(action)
    action["calculation_ok"] = False
    clock.later(0)
    clock.later(BEFORE)
    await hass.async_block_till_done()
    assert keys(hass) == ["plan_failed"]
    action.update(good)
    clock.later(0)
    clock.later(AFTER)
    await hass.async_block_till_done()
    assert keys(hass) == []
    # nothing calculates any more: the action has run out, which is when the blueprint's fail-safe takes over
    action["valid_until"] = (dt_util.utcnow() - datetime.timedelta(minutes=1)).isoformat()
    clock.later(0)
    clock.later(BEFORE)
    await hass.async_block_till_done()
    assert keys(hass) == ["plan_failed"]


async def test_a_main_fuse_without_a_measurement_is_a_problem(hass: HomeAssistant, clock: Clock) -> None:
    limit = clock.coordinator.attributes[source.GRID_LIMIT_KEY]
    for reason, shown in (("no_measurement", ["fuse_no_measurement"]), ("limited", []), ("below_minimum", []), ("error", ["fuse_no_measurement"])):
        limit["reason"] = reason
        clock.later(0)
        clock.later(1000)
        await hass.async_block_till_done()
        assert keys(hass) == shown, reason


async def test_a_limit_that_is_not_calculated_yet_does_not_end_the_problem_of_the_fuse(hass: HomeAssistant, clock: Clock) -> None:
    coordinator = clock.coordinator
    limit = coordinator.attributes[source.GRID_LIMIT_KEY]
    limit["reason"] = "no_measurement"
    clock.later(0)
    clock.later(1000)
    since = coordinator.problems.shown[0][1]
    del coordinator.attributes[source.GRID_LIMIT_KEY]  # as after a restart
    clock.later(1000)
    clock.later(1000)
    assert coordinator.problems.shown == [("fuse_no_measurement", since)]
    coordinator.grid_limiter, limiter = None, coordinator.grid_limiter  # no protection any more: there is nothing to measure
    clock.later(0)
    clock.later(1000)
    coordinator.grid_limiter = limiter
    assert coordinator.problems.shown == []


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
async def test_a_sensor_the_plan_needs_that_gives_nothing_is_a_problem(hass: HomeAssistant, clock: Clock, freezer, state: str) -> None:
    clock.coordinator.health_watcher._notifier = None  # (the check for the push notification does not run without one)
    hass.states.async_set(CONSUMPTION, state)
    clock.later(3000)
    assert clock.coordinator.problems.shown == []  # (away for a moment, by its own clock)
    freezer.tick(datetime.timedelta(minutes=31))
    clock.later(0)
    clock.later(BEFORE)
    assert "sensors_unavailable" in [key for key, _ in clock.coordinator.problems.shown]


async def test_a_failed_start_is_shown_at_once(hass: HomeAssistant, mock_entry, monkeypatch) -> None:
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    with patch("custom_components.battmind.coordinator.BattMindCoordinator._async_setup_buffers", side_effect=RuntimeError("boom")):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR).state == "on" and keys(hass) == ["start_failed"]
    # the missing plan is the same problem: it is not told twice
    clock = Clock(mock_entry.runtime_data, monkeypatch)
    clock.coordinator.attributes.setdefault("powerwall_action", {})["calculation_ok"] = False
    clock.later(0)
    clock.later(BEFORE + 1)
    assert [key for key, _ in clock.coordinator.problems.shown] == ["start_failed"]
    await async_unload_and_join(hass, mock_entry)


@pytest.fixture
async def start_job_failed(hass: HomeAssistant, mock_entry, monkeypatch) -> Clock:
    """A start whose job failed: BattMind goes on."""
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    with patch("custom_components.battmind.engine.BattMindEngine.startup", side_effect=RuntimeError("boom")):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    clock = Clock(mock_entry.runtime_data, monkeypatch)
    yield clock
    await async_unload_and_join(hass, mock_entry)


def planned(clock: Clock, minutes: int) -> None:
    """A calculation that got through so many minutes after the failed start."""
    updated = clock.coordinator._start_failed_at + datetime.timedelta(minutes=minutes)
    clock.coordinator.attributes["powerwall_action"] = {"calculation_ok": True, "updated": updated.isoformat()}


async def test_a_failed_start_is_over_with_the_first_plan_that_gets_through(hass: HomeAssistant, start_job_failed: Clock) -> None:
    clock = start_job_failed
    coordinator = clock.coordinator
    planned(clock, -1)  # from before it failed
    assert coordinator.started and clock.settle() == ["start_failed"]
    planned(clock, 1)
    clock.later(0)
    assert coordinator.problems.shown == []


async def test_a_failed_start_is_not_hidden_by_a_failed_plan_from_before_it(hass: HomeAssistant, mock_entry, monkeypatch) -> None:
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    with patch("custom_components.battmind.coordinator.BattMindCoordinator._async_setup_buffers", side_effect=RuntimeError("boom")):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    clock = Clock(mock_entry.runtime_data, monkeypatch)
    coordinator = clock.coordinator
    assert not coordinator.started
    coordinator.problems.restore({"saved": clock.now, "problems": {"plan_failed": clock.now - 900}}, clock.now)
    clock.later(0)
    assert {key for key, _ in coordinator.problems.shown} == {"plan_failed", "start_failed"}
    clock.later(RESTORE_WAIT)
    assert [key for key, _ in coordinator.problems.shown] == ["start_failed"] and coordinator.problems.state is True
    await async_unload_and_join(hass, mock_entry)


async def test_a_plan_that_gets_through_in_a_failed_start_ends_the_failed_plan_from_before_it(hass: HomeAssistant, start_job_failed: Clock) -> None:
    clock = start_job_failed
    clock.coordinator.problems.restore({"saved": clock.now, "problems": {"plan_failed": clock.now - 900}}, clock.now)
    planned(clock, -1)
    assert clock.settle() == ["start_failed"]


async def test_a_failed_start_becomes_a_failed_plan_when_none_gets_through(hass: HomeAssistant, start_job_failed: Clock) -> None:
    clock = start_job_failed
    clock.coordinator.attributes["powerwall_action"] = {"calculation_ok": False}  # (one that fails has no new time)
    for seconds, shown in ((0, "start_failed"), (BEFORE - 1, "start_failed"), (1, "plan_failed"), (60, "plan_failed")):  # one, never none
        clock.later(seconds)
        assert [key for key, _ in clock.coordinator.problems.shown] == [shown]
    clock.coordinator.attributes["powerwall_action"]["calculation_ok"] = True
    assert clock.settle() == []


async def test_a_condition_that_is_not_judged_keeps_the_answer_before_it(hass: HomeAssistant, clock: Clock) -> None:
    coordinator = clock.coordinator
    coordinator._problem_condition("battery_level_lost", True)
    assert clock.settle() == ["battery_level_lost"]
    coordinator._problem_condition("battery_level_lost", False)
    coordinator._problem_condition("battery_level_lost", None)
    assert clock.settle() == []


async def test_a_reload_keeps_the_time_of_a_problem_that_goes_on(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    clock.coordinator.notice("history_failing", True)
    clock.coordinator.problems._found["history_failed"].since = clock.now - 5000
    clock.later(0)
    await hass.async_block_till_done()
    since = hass.states.get(SENSOR).attributes["problems"][0]["since"]
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    loaded_entry.runtime_data.check_problems()
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.state == "on" and state.attributes["problems"][0]["since"] == since  # nobody has said yet whether it goes on
    loaded_entry.runtime_data.notice("history_failing", True)
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.state == "on" and state.attributes["problems"][0]["since"] == since


async def test_a_source_that_fails_does_not_take_the_calculation_with_it(hass: HomeAssistant, clock: Clock) -> None:
    with patch.object(clock.coordinator.health_watcher, "unavailable_sensors", side_effect=RuntimeError("boom")):
        await clock.coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    assert clock.coordinator.attributes["powerwall_action"]["calculation_ok"] is True


@pytest.mark.parametrize("broken", ["_sensors_unavailable", "_fuse_unmeasured", "_plan_answer"])
async def test_a_source_that_fails_only_keeps_its_own_problems(hass: HomeAssistant, loaded_entry, clock: Clock, caplog, broken: str) -> None:
    coordinator = clock.coordinator
    coordinator.attributes[source.GRID_LIMIT_KEY]["reason"] = "no_measurement"
    assert clock.settle() == ["fuse_no_measurement"]
    caplog.clear()
    with patch.object(coordinator, broken, side_effect=RuntimeError("boom")):
        repair(hass, loaded_entry, checks.ISSUE_ENTITY_UNITS)
        for _ in range(3):
            shown = clock.settle()
        assert shown == ["fuse_no_measurement", "sensor_units"]  # the others are judged, and its own stay as they were
    assert caplog.text.count("Traceback") == 1
    clock.later(1)
    with patch.object(coordinator, broken, side_effect=RuntimeError("boom")):
        clock.later(1)
        clock.later(1)
    assert caplog.text.count("Traceback") == 2  # it worked in between


async def test_the_debug_export_has_the_problems(hass: HomeAssistant, clock: Clock) -> None:
    clock.coordinator.notice("history_failing", True)
    clock.later(BEFORE)
    data = (await async_debug_data(hass, clock.coordinator, dt_util.now()))[0]
    assert [problem["key"] for problem in data["status"]["problems"]] == ["history_failed"]


# --- the automation of the docs ----------------------------------------------------------------------------------------


async def test_the_automation_of_the_docs_tells_every_new_problem_once(hass: HomeAssistant) -> None:
    faq = (Path(__file__).parents[1] / "docs" / "faq-troubleshooting.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    section = faq[faq.index("## One sensor for everything that needs attention"):]
    automation = yaml.safe_load(section[section.index("```yaml\n") + 8 : section.index("\n```\n")])
    first = automation["triggers"][0]["entity_id"]
    calls = async_mock_service(hass, "notify", "mobile_app_your_phone")
    assert await async_setup_component(hass, AUTOMATION, {AUTOMATION: automation})
    await hass.async_block_till_done()
    [loaded] = hass.states.async_all(AUTOMATION)
    assert loaded.state == "on"

    async def told(state: str, *problems: str) -> list[tuple[str, str]]:
        calls.clear()
        hass.states.async_set(first, state, {"keys": list(problems), "problems": [{"key": key, "text": f"<{key}>"} for key in problems], "count": len(problems)}
                              if state != "unavailable" else {})
        await hass.async_block_till_done()
        return [(call.data["message"], call.data["data"]["tag"]) for call in calls]

    assert await told("unknown") == []  # the first state
    assert await told("on", "a") == [("<a>", first)]
    assert await told("on", "a", "b") == [("<a>\n<b>", first)]
    assert await told("on", "b") == []  # one is solved
    assert await told("on", "c") == [("<c>", first)]  # as many as before, but another one
    assert await told("unavailable") == [] and await told("on", "c") == []  # a restart
    assert await told("off") == []


# --- the dashboard -----------------------------------------------------------------------------------------------------


async def test_the_dashboard_lists_the_problems_only_while_there_are_some(hass: HomeAssistant) -> None:
    content = yaml.safe_load(render_dashboard(build_config({**OPTIONS, "language": "en"}), "other"))
    section = next(section["cards"] for section in content["views"][0]["sections"] if any("other_problem" in card.get("content", "") for card in section["cards"]))
    assert section[0]["type"] == "custom:battmind-status-card"
    listed = section[1]  # one card right below the status card, only while there is something in it
    assert listed["visibility"] == [{"condition": "state", "entity": "binary_sensor.other_problem", "state": "on"}] and "@@" not in listed["content"]
    hass.states.async_set("binary_sensor.other_problem", "on", {"problems": [
        {"key": "plan_failed", "text": "No plan.", "since": "2026-10-22T10:05:00+02:00"}, {"key": "price_sensors", "text": "No price.", "since": "2026-10-22T11:00:00+02:00"},
    ]})
    lines = [line for line in str(Template(listed["content"], hass).async_render(parse_result=False)).splitlines() if line.startswith("- ")]
    assert listed["content"].startswith("**Needs your attention**") and "<details>" not in listed["content"]
    assert len(lines) == 2 and "No plan." in lines[0] and "22/10" in lines[0] and "No price." in lines[1]
