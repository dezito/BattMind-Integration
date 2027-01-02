"""The health check of a plan that is not followed (battery_not_following is in test_follow_watch.py)."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.health_checks import PLAN_MIN_CHECKED_HOURS

from .conftest import set_source_states
from .health_helpers import (  # noqa: F401 - with the fixtures
    ACTION,
    _stop_watchers,
    config_dir,
    entry,
    hourly_check,
    issue,
    plan,
    show_plan,
    start_watcher,
)


# --- plan_not_followed ----------------------------------------------------------------------------------------------


async def test_a_plan_that_is_not_followed_is_a_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    show_plan(hass, plan(30, 20))
    await start_watcher(hass, entry)

    found = issue(hass, entry, "plan_not_followed")
    assert found is not None and not found.is_fixable
    placeholders = found.translation_placeholders
    assert placeholders["days"] == "14"
    assert placeholders["checked"] == "30"
    assert placeholders["mismatches"] == "10"
    assert placeholders["percent"] == "67"
    assert placeholders["min_checked"] == str(PLAN_MIN_CHECKED_HOURS)
    assert placeholders["latest"] == "- 2026-11-20 14:00: Lad fra nettet – 0.00 / 0.00 kWh"


async def test_the_latest_mismatches_are_listed_with_their_measurements(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    latest = [
        {"hour": "2026-11-21T03", "action": "force_discharge", "charged_kwh": 0.5, "discharged_kwh": 0.0},
        {"hour": "2026-11-20T23", "action": "grid_charging", "charged_kwh": 0.02, "discharged_kwh": 1.25},
        {"hour": "2026-11-20T22", "action": "no_such_action", "charged_kwh": 0, "discharged_kwh": 0},
    ]
    show_plan(hass, plan(30, 20, latest))
    await start_watcher(hass, entry)
    # the actions are named in the entry's language; an action without a name is shown by its key
    assert issue(hass, entry, "plan_not_followed").translation_placeholders["latest"] == (
        "- 2026-11-21 03:00: Tvungen afladning – 0.50 / 0.00 kWh\n"
        "- 2026-11-20 23:00: Lad fra nettet – 0.02 / 1.25 kWh\n"
        "- 2026-11-20 22:00: no_such_action – 0.00 / 0.00 kWh"
    )


async def test_a_plan_that_is_followed_again_removes_the_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    show_plan(hass, plan(30, 20))
    await start_watcher(hass, entry)
    assert issue(hass, entry, "plan_not_followed") is not None

    show_plan(hass, plan(30, 29))
    await hourly_check(hass)
    assert issue(hass, entry, "plan_not_followed") is None


@pytest.mark.parametrize(
    ("checked", "matching", "raised"),
    [
        (24, 18, True),  # exactly 6 mismatches and 75 %
        (24, 19, False),  # 5 mismatches: not enough
        (100, 80, False),  # 20 mismatches, but 80 % is not below the limit
        (100, 79, True),  # 79 % is below it
    ],
)
async def test_the_limits_of_the_plan_repair(hass: HomeAssistant, entry: MockConfigEntry, checked: int, matching: int, raised: bool) -> None:
    set_source_states(hass)
    show_plan(hass, plan(checked, matching))
    await start_watcher(hass, entry)
    assert (issue(hass, entry, "plan_not_followed") is not None) == raised


async def test_fewer_checked_hours_are_unclear_and_keep_the_repair(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    show_plan(hass, plan(30, 20))
    await start_watcher(hass, entry)

    show_plan(hass, plan(23, 0))  # 23 hours is not enough to judge: the repair stays
    await hourly_check(hass)
    assert issue(hass, entry, "plan_not_followed") is not None


@pytest.mark.parametrize(
    "value",
    [
        "garbage",
        None,
        {"days": 14, "checked_hours": 30, "matching_hours": 20, "match_percent": 67},  # no latest list
        {"days": 14, "checked_hours": True, "matching_hours": 20, "match_percent": 67, "latest_mismatches": []},
        {"days": 14, "checked_hours": 30, "matching_hours": 40, "match_percent": 67, "latest_mismatches": []},  # more matches than hours
        {"days": 14, "checked_hours": 30, "matching_hours": 20, "match_percent": 67, "latest_mismatches": [{"hour": 5}]},
    ],
)
async def test_a_malformed_plan_check_is_unclear(hass: HomeAssistant, entry: MockConfigEntry, value: Any) -> None:
    set_source_states(hass)
    show_plan(hass, plan(30, 20))
    await start_watcher(hass, entry)

    show_plan(hass, value)
    await hourly_check(hass)
    assert issue(hass, entry, "plan_not_followed") is not None


async def test_a_plan_check_that_is_missing_or_unavailable_is_unclear(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    show_plan(hass, plan(30, 20))
    await start_watcher(hass, entry)

    show_plan(hass, plan(30, 20), state="unavailable")
    await hourly_check(hass)
    assert issue(hass, entry, "plan_not_followed") is not None

    hass.states.async_set(ACTION, "grid_charging")  # the attribute is gone
    await hourly_check(hass)
    assert issue(hass, entry, "plan_not_followed") is not None


async def test_the_plan_repair_is_checked_when_the_plan_check_is_published(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    await start_watcher(hass, entry)
    assert issue(hass, entry, "plan_not_followed") is None

    show_plan(hass, plan(30, 20))  # a new plan check, without the hourly timer
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue(hass, entry, "plan_not_followed") is not None


async def test_an_ignored_plan_repair_stays_ignored(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    set_source_states(hass)
    show_plan(hass, plan(30, 20))
    await start_watcher(hass, entry)
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_plan_not_followed", True)

    show_plan(hass, plan(31, 21))
    await hourly_check(hass)

    found = issue(hass, entry, "plan_not_followed")
    assert found is not None and found.dismissed_version is not None
