"""The changing AI tools (custom_components/battmind/llm_control.py): the second API, previews, codes, limits, permission, the
write and its read back, rollback, cancellation, reload, rate limit. Real entries, real users, real jobs."""
from __future__ import annotations

import asyncio
import datetime
import zoneinfo
from contextlib import suppress
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.auth.models import Group
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.helpers import entity_registry as er
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind import llm_control
from custom_components.battmind.const import DOMAIN
from custom_components.battmind.coordinator.control_state import CODE_VALID, RATE_LIMIT
from custom_components.battmind.const import BATTERY_HOLD_ACTION, CONF_ENTITY_PREFIX
from .conftest import MOCK_OPTIONS, async_unload_and_join
from .test_llm_tools import conversation_trace  # noqa: F401 - the conversation trace stub, used by the marker below

pytestmark = pytest.mark.usefixtures("conversation_trace")

SOURCE = llm_control.SOURCE
KW, PERCENT = llm_control.KW, llm_control.PERCENT
START, END = llm_control.START, llm_control.END
CONTROL_API = f"{DOMAIN}_control"
COPENHAGEN = zoneinfo.ZoneInfo("Europe/Copenhagen")


def ctx(user_id: str | None = None, agent: str = "agent.one", platform: str = "test") -> SimpleNamespace:
    """An LLM context as the changing tools read it (agent_id and user from the request)."""
    return SimpleNamespace(platform=platform, context=SimpleNamespace(user_id=user_id) if user_id else None,
                           assistant="conversation", agent_id=agent, language="en", device_id=None)


async def change(hass: HomeAssistant, kind: str, args: dict[str, Any], context: SimpleNamespace | None = None) -> dict[str, Any]:
    return await llm_control._change(hass, context or ctx(), kind, args)


def local_future(hours: float) -> str:
    """A naive local time (ISO) the given hours ahead, to the minute."""
    moment = dt_util.now().replace(tzinfo=None, second=0, microsecond=0)
    return (moment + datetime.timedelta(hours=hours)).isoformat()


# ---------------------------------------------------------------------- #
# Pure: the times of the user
# ---------------------------------------------------------------------- #


def test_a_repeated_or_missing_local_time_needs_an_offset() -> None:
    assert llm_control._local_time("2027-10-31T02:30", COPENHAGEN) == (None, "ambiguous_local_time")
    assert llm_control._local_time("2027-03-28T02:30", COPENHAGEN) == (None, "invalid_time")
    assert llm_control._local_time("2027-10-31T02:30:00+02:00", COPENHAGEN) == (datetime.datetime(2027, 10, 31, 2, 30), None)
    assert llm_control._local_time("2027-10-31T02:30:00+01:00", COPENHAGEN) == (None, "ambiguous_local_time")
    assert llm_control._local_time("2027-01-10T14:00", COPENHAGEN) == (datetime.datetime(2027, 1, 10, 14), None)
    assert llm_control._local_time("nonsense", COPENHAGEN) == (None, "invalid_time")


# ---------------------------------------------------------------------- #
# Registration: two APIs, each on its own
# ---------------------------------------------------------------------- #


async def test_both_apis_are_registered_and_only_the_control_one_changes(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    api_ids = [api.id for api in llm.async_get_apis(hass)]
    assert DOMAIN in api_ids and CONTROL_API in api_ids
    read_only = await llm.async_get_api(hass, DOMAIN, ctx_llm())
    assert sorted(tool.name for tool in read_only.tools) == ["battmind_cheapest_start", "battmind_plan", "battmind_savings", "battmind_status"]
    control = await llm.async_get_api(hass, CONTROL_API, ctx_llm())
    assert sorted(tool.name for tool in control.tools) == [
        "battmind_clear_extra_consumption", "battmind_hold_battery", "battmind_release_battery_hold", "battmind_set_extra_consumption"]
    assert all(tool.annotations.read_only is False and tool.annotations.destructive is False for tool in control.tools)


def ctx_llm() -> llm.LLMContext:
    return llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)


async def test_the_control_api_is_removed_with_the_last_battery_only(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    other = MockConfigEntry(domain=DOMAIN, title="BattMind (other)", data={CONF_ENTITY_PREFIX: "other", "legacy_prefix": None,
                                                                          "initial_settings": {}}, options=dict(MOCK_OPTIONS))
    other.add_to_hass(hass)
    llm_control.async_remove_battery_entry(hass, loaded_entry)  # another battery entry is still there: kept
    assert CONTROL_API in [api.id for api in llm.async_get_apis(hass)]
    await hass.config_entries.async_remove(other.entry_id)  # the real removal of the other entry
    llm_control.async_remove_battery_entry(hass, loaded_entry)  # the last battery entry is removed: the API goes
    assert CONTROL_API not in [api.id for api in llm.async_get_apis(hass)]


# ---------------------------------------------------------------------- #
# Preview, apply, codes
# ---------------------------------------------------------------------- #


async def test_a_preview_changes_nothing_and_an_apply_writes_once_and_reads_back(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    assert preview["status"] == "preview" and preview["changes_nothing"] is True and len(preview["code"]) == 8
    assert coordinator.battery_hold_status()["holds"] == {}
    applied = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert applied["status"] == "applied" and applied["changed"] is True and applied["device_confirmed"] is False
    assert SOURCE in coordinator.battery_hold_status()["holds"]
    assert applied["read_back"]["matches"] is True
    again = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert again == {"status": "refused", "changes_nothing": True, "reason": "code_unknown"}  # single use


async def test_an_expired_code_is_refused_and_writes_nothing(hass: HomeAssistant, loaded_entry: MockConfigEntry, freezer) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    freezer.tick(CODE_VALID + datetime.timedelta(seconds=5))
    result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert result["reason"] == "code_expired" and coordinator.battery_hold_status()["holds"] == {}


async def test_an_altered_request_is_refused_and_the_code_is_used_up(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    preview = await change(hass, "hold", {"minutes": 30})
    assert (await change(hass, "hold", {"minutes": 31, "confirmation": preview["code"]}))["reason"] == "code_altered"
    assert (await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}))["reason"] == "code_unknown"


async def test_a_code_of_another_agent_or_user_is_refused(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    preview = await change(hass, "hold", {"minutes": 30}, ctx(agent="agent.one"))
    other_agent = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}, ctx(agent="agent.two"))
    assert other_agent["reason"] == "code_wrong_actor"
    preview = await change(hass, "hold", {"minutes": 30}, ctx(agent="agent.one"))
    other_platform = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}, ctx(agent="agent.one", platform="x"))
    assert other_platform["reason"] == "code_wrong_actor"


async def test_a_state_that_changed_since_the_preview_gives_a_new_preview_and_no_write(hass: HomeAssistant,
                                                                                     loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    await coordinator.async_hold_battery("degree_dealer", 20)  # another source holds the battery in between
    result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert result["status"] == "preview" and result["reason"] == "state_changed" and result["code"] != preview["code"]
    assert SOURCE not in coordinator.battery_hold_status()["holds"]


async def test_the_round_trip_through_the_llm_api_applies_the_previewed_values(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    api = await llm.async_get_api(hass, CONTROL_API, ctx_llm())
    preview = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_hold_battery", tool_args={"minutes": 15}))).data
    assert preview["status"] == "preview", preview
    applied = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_hold_battery",
                                                       tool_args={"minutes": 15, "confirmation": preview["code"]}))).data
    assert applied["status"] == "applied" and applied["changed"] is True
    released_preview = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_release_battery_hold", tool_args={}))).data
    assert released_preview["status"] == "preview"
    released = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_release_battery_hold",
                                                        tool_args={"confirmation": released_preview["code"]}))).data
    assert released["changed"] is True


# ---------------------------------------------------------------------- #
# Limits, refusals that do nothing
# ---------------------------------------------------------------------- #


async def test_the_limits_are_in_code(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    assert (await change(hass, "hold", {"minutes": 4}))["reason"] == "invalid_minutes"
    assert (await change(hass, "hold", {"minutes": 181}))["reason"] == "invalid_minutes"
    assert (await change(hass, "extra_set", {"kw": 21, "start": local_future(1)}))["reason"] == "amount_above_limit"
    assert (await change(hass, "extra_set", {"percent": 301, "start": local_future(1)}))["reason"] == "amount_above_limit"
    assert (await change(hass, "extra_set", {"kw": 5, "percent": 5}))["reason"] == "both_amounts"
    assert (await change(hass, "extra_set", {"kw": 0}))["reason"] == "invalid_amount"
    assert (await change(hass, "extra_set", {"kw": 5, "start": "2020-01-01T10:00"}))["reason"] == "past_time"
    assert (await change(hass, "extra_set", {"kw": 5, "start": local_future(3), "end": local_future(2)}))["reason"] == "end_not_after_start"
    assert (await change(hass, "extra_set", {"kw": 5, "start": local_future(1), "end": local_future(1 + 8 * 24)}))["reason"] == "period_too_long"


async def test_a_hold_already_running_and_a_release_with_nothing_to_release_do_nothing(hass: HomeAssistant,
                                                                                       loaded_entry: MockConfigEntry) -> None:
    assert (await change(hass, "release", {}))["reason"] == "nothing_to_change"
    preview = await change(hass, "hold", {"minutes": 30})
    await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert (await change(hass, "hold", {"minutes": 10}))["reason"] == "already_held"


async def test_an_automation_test_or_a_failing_calculation_refuses_a_hold(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    engine = loaded_entry.runtime_data.engine
    engine._automation_hold = {"action": "discharge_allowed", "until": dt_util.utcnow(), "since": dt_util.utcnow()}
    try:
        assert (await change(hass, "hold", {"minutes": 30}))["reason"] == "automation_test_running"
    finally:
        engine._automation_hold = None
    engine.error_count = 3
    try:
        assert (await change(hass, "hold", {"minutes": 30}))["reason"] == "calculation_failing"
    finally:
        engine.error_count = 0


async def test_a_hold_preview_names_the_other_source_and_its_release_keeps_it(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    await coordinator.async_hold_battery("degree_dealer", 60)
    preview = await change(hass, "hold", {"minutes": 30})
    assert "degree_dealer" in preview["other_holds"]
    assert any(effect.startswith("Another source holds the battery until") for effect in preview["effects"]), preview["effects"]
    applied = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert applied["changed"] is True
    release = await change(hass, "release", {})
    assert "degree_dealer" in release["other_holds"]
    applied_release = await change(hass, "release", {"confirmation": release["code"]})
    assert applied_release["changed"] is True
    assert list(coordinator.battery_hold_status()["holds"]) == ["degree_dealer"]  # the other source's hold is untouched


async def test_a_real_failing_write_is_not_reported_as_made(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    with patch.object(coordinator.engine, "battery_hold_set", side_effect=RuntimeError("boom")):
        result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert result["status"] == "failed" and result["changed"] is False and result["reason"] == "write_failed"
    assert coordinator.battery_hold_status()["holds"] == {}


# ---------------------------------------------------------------------- #
# Extra consumption: several fields together, rollback, undo
# ---------------------------------------------------------------------- #


async def test_extra_consumption_is_set_together_read_back_and_cleared(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start, end = local_future(1), local_future(3)
    preview = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end})
    assert preview["replaces"] is None and preview["until"]
    applied = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end, "confirmation": preview["code"]})
    assert applied["changed"] is True
    assert coordinator.settings[llm_control.KW] == 5.0 and coordinator.settings[llm_control.PERCENT] == 0.0
    assert coordinator.settings[llm_control.START] == datetime.datetime.fromisoformat(start)
    assert coordinator.settings[llm_control.END] == datetime.datetime.fromisoformat(end)
    replacing = await change(hass, "extra_set", {"percent": 40.0, "start": start, "end": end})
    assert replacing["replaces"][llm_control.KW] == 5.0  # the period that is set is named, with its values
    clear = await change(hass, "extra_clear", {})
    assert clear["from"][llm_control.KW] == 5.0
    cleared = await change(hass, "extra_clear", {"confirmation": clear["code"]})
    assert cleared["changed"] is True
    assert coordinator.settings[llm_control.KW] == 0.0 and coordinator.settings[llm_control.START] is None
    assert [item["what"] for item in coordinator.control_state.log] == ["extra consumption", "extra consumption"]


async def test_a_failing_extra_write_leaves_the_old_fields_and_reports_no_change(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start, end = local_future(1), local_future(2)
    preview = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end})
    with patch.object(coordinator, "async_apply_extra_consumption", side_effect=RuntimeError("boom")):
        result = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end, "confirmation": preview["code"]})
    assert result["changed"] is False
    assert coordinator.settings[llm_control.KW] == 0.0 and coordinator.settings[llm_control.START] is None


# ---------------------------------------------------------------------- #
# Ambiguity, permission, not loaded, reload, cancellation, rate limit
# ---------------------------------------------------------------------- #


async def test_permission_is_checked_per_user_at_preview_and_at_apply(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    await hass.auth.async_create_user("Owner")  # the first user is the owner (who sees everything): the others are not
    nobody = await hass.auth.async_create_user("No rights", group_ids=[])
    nobody_result = await change(hass, "hold", {"minutes": 30}, ctx(user_id=nobody.id))
    assert nobody_result.get("reason") == "no_permission", nobody_result
    assert (await change(hass, "hold", {"minutes": 30}, ctx(user_id="not-a-user")))["reason"] == "user_unknown"
    admin = await hass.auth.async_create_user("Admin", group_ids=[GROUP_ID_ADMIN])
    preview = await change(hass, "hold", {"minutes": 30}, ctx(user_id=admin.id))
    assert preview["status"] == "preview", preview
    await hass.auth.async_update_user(admin, group_ids=[])  # the permission is taken away between preview and apply
    result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}, ctx(user_id=admin.id))
    assert result.get("reason") == "no_permission", result


async def test_a_battery_that_is_not_loaded_is_refused(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    await async_unload_and_join(hass, loaded_entry)
    assert loaded_entry.state is ConfigEntryState.NOT_LOADED
    assert (await change(hass, "hold", {"minutes": 30}))["reason"] == "not_loaded"


async def test_a_reload_drops_the_codes_and_writes_nothing(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    preview = await change(hass, "hold", {"minutes": 30})
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert result["reason"] == "code_unknown"
    assert loaded_entry.runtime_data.battery_hold_status()["holds"] == {}


async def test_a_cancelled_caller_does_not_stop_the_write_and_it_is_logged(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    gate = asyncio.Event()
    original = coordinator.async_hold_battery

    async def slow(source: str, minutes: int):
        await gate.wait()
        return await original(source, minutes)

    with patch.object(coordinator, "async_hold_battery", side_effect=slow):
        caller = asyncio.create_task(change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}))
        try:
            await _settle()  # the write is waiting in the entry's task
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
        finally:
            gate.set()  # released even when the check fails, so the write task ends and teardown cannot hang
            await hass.async_block_till_done(wait_background_tasks=True)
    assert SOURCE in coordinator.battery_hold_status()["holds"]
    assert coordinator.control_state.log[-1]["what"] == "battery hold"


async def test_the_rate_limit_counts_real_changes(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    for _ in range(RATE_LIMIT // 2):
        preview = await change(hass, "hold", {"minutes": 5})
        assert (await change(hass, "hold", {"minutes": 5, "confirmation": preview["code"]}))["changed"] is True
        release = await change(hass, "release", {})
        assert (await change(hass, "release", {"confirmation": release["code"]}))["changed"] is True
    preview = await change(hass, "hold", {"minutes": 5})
    assert (await change(hass, "hold", {"minutes": 5, "confirmation": preview["code"]}))["reason"] == "rate_limited"


async def test_the_status_tool_shows_the_recent_changes(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    preview = await change(hass, "hold", {"minutes": 30})
    await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    api = await llm.async_get_api(hass, DOMAIN, ctx_llm())
    status = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_status", tool_args={}))).data["batteries"][0]
    assert status["recent_changes"] and status["recent_changes"][-1]["what"] == "battery hold"
    assert set(status["recent_changes"][-1]) == {"time", "what", "old", "new"}


# ---------------------------------------------------------------------- #
# Second round: the write and the report, the start, the numbers, the tool
# ---------------------------------------------------------------------- #


async def _settle() -> None:
    """Let the other tasks run until they wait for a lock, without a timer (the frozen clock of the freezer never fires one)."""
    for _ in range(200):
        await asyncio.sleep(0)


def local_past(minutes: float) -> str:
    moment = dt_util.now().replace(tzinfo=None, second=0, microsecond=0)
    return (moment - datetime.timedelta(minutes=minutes)).isoformat()


async def test_a_failed_release_is_not_reported_as_released(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    assert (await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}))["changed"] is True
    release = await change(hass, "release", {})
    with patch.object(coordinator.engine, "battery_hold_set", side_effect=RuntimeError("boom")):
        failed = await change(hass, "release", {"confirmation": release["code"]})
    assert failed["status"] == "failed" and failed["changed"] is False and failed["reason"] == "write_failed"
    assert SOURCE in coordinator.battery_hold_status()["holds"]  # the hold is still there: it is not reported as released
    release = await change(hass, "release", {})
    released = await change(hass, "release", {"confirmation": release["code"]})
    assert released["changed"] is True
    assert coordinator.control_state.log[-1]["old"] is not None  # the log keeps the held time, not None


async def test_a_hold_whose_job_waited_for_the_lock_is_reported_as_made(hass: HomeAssistant, loaded_entry: MockConfigEntry,
                                                                        freezer) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    await coordinator._job_lock.acquire()  # another job of the battery runs: the hold waits for it
    try:
        task = asyncio.create_task(change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}))
        await _settle()
        freezer.tick(datetime.timedelta(minutes=2))  # the wait takes two minutes: the hold ends 30 minutes after it starts
    finally:
        coordinator._job_lock.release()
    result = await task
    assert result["status"] == "applied" and result["changed"] is True, result


async def test_a_clear_does_not_overwrite_a_period_set_while_it_waits(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start, end = local_future(1), local_future(3)
    preview = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end})
    assert (await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end, "confirmation": preview["code"]}))["changed"] is True
    clear = await change(hass, "extra_clear", {})
    await coordinator._job_lock.acquire()  # the remembering of the hours waits for the lock
    try:
        task = asyncio.create_task(change(hass, "extra_clear", {"confirmation": clear["code"]}))
        await _settle()
        new_start = datetime.datetime.fromisoformat(local_future(1))
        coordinator.async_apply_extra_consumption({KW: 7.0, PERCENT: 0.0, START: new_start,
                                                   END: new_start + datetime.timedelta(hours=2)})  # the user sets a new period
    finally:
        coordinator._job_lock.release()
    result = await task
    assert result["status"] == "preview" and result["reason"] == "state_changed", result
    assert coordinator.settings[KW] == 7.0  # the new period is still there


def test_the_tool_works_without_tool_annotations(monkeypatch) -> None:
    monkeypatch.delattr(llm, "ToolAnnotations", raising=False)  # an older Home Assistant
    tool = llm_control._ControlTool("battmind_hold_battery", "text", None, lambda *args: None)
    assert tool.annotations is None


async def test_a_start_of_now_is_moved_to_now_at_the_yes(hass: HomeAssistant, loaded_entry: MockConfigEntry, freezer) -> None:
    coordinator = loaded_entry.runtime_data
    end = local_future(3)
    preview = await change(hass, "extra_set", {"kw": 5.0, "end": end})
    freezer.tick(datetime.timedelta(minutes=3))  # the wait for the yes
    applied = await change(hass, "extra_set", {"kw": 5.0, "end": end, "confirmation": preview["code"]})
    assert applied["status"] == "applied" and applied["changed"] is True, applied
    assert "start_moved_to" in applied
    assert coordinator.settings[START] >= datetime.datetime.fromisoformat(preview["to"][START])


async def test_a_period_whose_end_has_passed_at_the_yes_is_refused(hass: HomeAssistant, loaded_entry: MockConfigEntry, freezer) -> None:
    coordinator = loaded_entry.runtime_data
    end = local_future(0.05)  # three minutes ahead: the code (five minutes) is still valid when the end has passed
    preview = await change(hass, "extra_set", {"kw": 5.0, "end": end})
    freezer.tick(datetime.timedelta(minutes=4))
    result = await change(hass, "extra_set", {"kw": 5.0, "end": end, "confirmation": preview["code"]})
    assert result["reason"] == "past_time", result
    assert coordinator.settings[KW] == 0.0


async def test_a_start_a_few_minutes_old_is_now_and_an_old_one_is_refused(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    assert (await change(hass, "extra_set", {"kw": 5.0, "start": local_past(5), "end": local_future(2)}))["status"] == "preview"
    assert (await change(hass, "extra_set", {"kw": 5.0, "start": local_past(30), "end": local_future(2)}))["reason"] == "past_time"


async def test_minutes_and_amounts_are_read_as_numbers(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    for good in (30, 30.0, "30"):
        assert (await change(hass, "hold", {"minutes": good}))["status"] == "preview", good
    for bad in (-5, 30.5, "abc", float("nan"), float("inf"), True):
        assert (await change(hass, "hold", {"minutes": bad}))["reason"] == "invalid_minutes", bad
    for bad in (float("nan"), float("inf"), "ten", -1.0):
        assert (await change(hass, "extra_set", {"kw": bad, "start": local_future(1), "end": local_future(2)}))["reason"] == \
            "invalid_amount", bad
    assert (await change(hass, "extra_set", {"kw": 5.0, "percent": -3.0, "end": local_future(2)}))["reason"] == "invalid_amount"


def test_an_impossible_date_is_an_invalid_time() -> None:
    assert llm_control._local_time("2027-02-30T10:00", COPENHAGEN) == (None, "invalid_time")


async def test_a_code_of_one_tool_does_not_work_in_another(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    preview = await change(hass, "hold", {"minutes": 30})
    assert (await change(hass, "release", {"confirmation": preview["code"]}))["reason"] == "code_wrong_tool"


async def test_a_missing_entity_is_refused(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("number", DOMAIN, f"{loaded_entry.entry_id}_{KW}")
    registry.async_remove(entity_id)
    assert (await change(hass, "extra_set", {"kw": 5.0, "end": local_future(2)}))["reason"] == "entity_missing"


async def test_a_user_without_the_policy_is_refused_for_the_period_too(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    await hass.auth.async_create_user("Owner")
    nobody = await hass.auth.async_create_user("No rights", group_ids=[])
    result = await change(hass, "extra_set", {"kw": 5.0, "end": local_future(2)}, ctx(user_id=nobody.id))
    assert result["reason"] == "no_permission"


async def test_a_hold_and_a_release_are_not_the_same_read_back(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    applied = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert applied["read_back"]["matches"] is True
    assert applied["read_back"]["hold_by_this_assistant"] is not None
    assert coordinator.battery_hold_status()["holds"][SOURCE] is not None


async def test_a_code_that_expires_while_it_waits_for_the_lock_is_refused(hass: HomeAssistant, loaded_entry: MockConfigEntry,
                                                                          freezer) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    await coordinator.control_state.lock.acquire()  # another change of this battery holds the lock
    try:
        task = asyncio.create_task(change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}))
        await _settle()
        freezer.tick(CODE_VALID + datetime.timedelta(seconds=30))  # the code runs out while the write waits
    finally:
        coordinator.control_state.lock.release()
    result = await task
    assert result["reason"] == "code_expired", result
    assert SOURCE not in coordinator.battery_hold_status()["holds"]


async def test_an_unknown_battery_name_is_refused_and_never_replaced(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    result = await change(hass, "hold", {"minutes": 30, "name": "nowhere"})
    assert result["reason"] == "unknown_name" and "valid_names" in result, result
    assert loaded_entry.runtime_data.battery_hold_status()["holds"] == {}


async def test_a_battery_that_stops_while_a_change_waits_is_not_written(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    await coordinator.control_state.lock.acquire()
    try:
        task = asyncio.create_task(change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}))
        await _settle()
        coordinator.started = False  # the battery stops while the change waits (as on an unload): nothing is written
    finally:
        coordinator.control_state.lock.release()
    result = await task
    coordinator.started = True
    assert result["reason"] == "not_loaded", result
    assert SOURCE not in coordinator.battery_hold_status()["holds"]


async def test_a_battery_that_is_not_running_gives_no_preview(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    coordinator.started = False
    try:
        result = await change(hass, "hold", {"minutes": 30})
    finally:
        coordinator.started = True
    assert result["reason"] == "not_loaded", result


async def test_a_write_waits_for_the_lock_of_the_battery(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    await coordinator.control_state.lock.acquire()
    try:
        task = asyncio.create_task(change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}))
        await _settle()
        assert not task.done()  # with the lock held nothing is written yet
        assert SOURCE not in coordinator.battery_hold_status()["holds"]
    finally:
        coordinator.control_state.lock.release()
    result = await task
    assert result["changed"] is True, result


async def test_a_period_set_by_someone_else_in_between_gives_a_new_preview(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start, end = local_future(1), local_future(3)
    preview = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end})
    coordinator.async_apply_extra_consumption({KW: 7.0, PERCENT: 0.0, START: datetime.datetime.fromisoformat(start),
                                               END: datetime.datetime.fromisoformat(end)})
    result = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end, "confirmation": preview["code"]})
    assert result["reason"] == "state_changed", result
    assert coordinator.settings[KW] == 7.0


async def test_a_partly_written_period_is_rolled_back(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    original = coordinator.async_apply_extra_consumption
    calls: list[dict] = []

    def partly(values: dict) -> None:
        calls.append(values)
        if len(calls) == 1:  # the first write sets one field, then fails
            first = next(iter(values))
            original({first: values[first]})
            raise RuntimeError("boom")
        original(values)  # the rollback

    start, end = local_future(1), local_future(3)
    preview = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end})
    with patch.object(coordinator, "async_apply_extra_consumption", side_effect=partly):
        result = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end, "confirmation": preview["code"]})
    assert result["status"] == "failed" and result["read_back"]["rolled_back"] is True, result
    assert (coordinator.settings.get(KW) or 0.0) == 0.0
    assert coordinator.settings.get(START) is None


# ---------------------------------------------------------------------- #
# Third round: real objects for the binding, the policy, the unload, the cancellation, the plan, the undo
# ---------------------------------------------------------------------- #


def _group(hass: HomeAssistant, name: str, policy: dict) -> Group:
    """A group of the real auth store with the given policy (the store keeps its groups in a dict)."""
    group = Group(name=name, policy=policy)
    hass.auth._store._groups[group.id] = group
    return group


def _unsupported_hold(loaded_entry: MockConfigEntry) -> None:
    """The battery's configuration lists the hold's action as one the inverter can not run (the engine reads it from its config)."""
    loaded_entry.runtime_data.engine.config.setdefault("home", {})["unsupported_actions"] = [BATTERY_HOLD_ACTION]


async def test_a_hold_is_refused_when_the_battery_cannot_run_the_hold_action(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    _unsupported_hold(loaded_entry)
    assert loaded_entry.runtime_data.battery_hold_status()["hold_unsupported"] is True
    result = await change(hass, "hold", {"minutes": 30})
    assert result == {"status": "refused", "changes_nothing": True, "reason": "not_supported", "hold_action": BATTERY_HOLD_ACTION}, result


async def test_a_battery_that_can_hold_gives_a_preview(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    assert loaded_entry.runtime_data.battery_hold_status()["hold_unsupported"] is False
    assert (await change(hass, "hold", {"minutes": 30}))["status"] == "preview"


async def test_a_code_of_another_user_is_refused_even_for_the_same_agent(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    await hass.auth.async_create_user("Owner")
    first = await hass.auth.async_create_user("First", group_ids=[GROUP_ID_ADMIN])
    second = await hass.auth.async_create_user("Second", group_ids=[GROUP_ID_ADMIN])
    preview = await change(hass, "hold", {"minutes": 30}, ctx(user_id=first.id, agent="agent.one"))
    result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}, ctx(user_id=second.id, agent="agent.one"))
    assert result["reason"] == "code_wrong_actor", result


async def test_a_read_only_user_is_refused_by_a_real_read_only_policy(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    await hass.auth.async_create_user("Owner")
    entity_id = llm_control._entity_ids(hass, loaded_entry, "hold")[0][0]
    reader = _group(hass, "Reader", {"entities": {"all": {POLICY_READ: True}}})
    user = await hass.auth.async_create_user("Reader user", group_ids=[reader.id])
    assert user.permissions.check_entity(entity_id, POLICY_READ) is True  # the policy really reads it ...
    assert user.permissions.check_entity(entity_id, POLICY_CONTROL) is False  # ... and does not control it
    result = await change(hass, "hold", {"minutes": 30}, ctx(user_id=user.id))
    assert result == {"status": "refused", "changes_nothing": True, "reason": "no_permission", "entity": entity_id}, result


async def test_an_ordinary_user_and_an_admin_get_exactly_what_their_policy_gives(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    await hass.auth.async_create_user("Owner")
    admin = await hass.auth.async_create_user("Admin", group_ids=[GROUP_ID_ADMIN])
    ordinary = await hass.auth.async_create_user("Ordinary", group_ids=[GROUP_ID_USER])
    assert (await change(hass, "hold", {"minutes": 30}, ctx(user_id=admin.id)))["status"] == "preview"
    # The default user group has the entities policy (control on every entity), so an ordinary user gets the same preview.
    result = await change(hass, "hold", {"minutes": 30}, ctx(user_id=ordinary.id))
    assert result["status"] == "preview" and "reason" not in result, result


async def _hold_one_minute_before_an_unload(hass: HomeAssistant, loaded_entry: MockConfigEntry, args: dict, kind: str):
    """Previews and starts a change whose write waits for the battery's job lock, then unloads the entry while it waits: the
    unload's own callbacks say when the unload has started (no sleep); then the lock is released and the write runs."""
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, kind, dict(args))
    await coordinator._job_lock.acquire()
    reached = asyncio.Event()
    loaded_entry.async_on_unload(reached.set)
    try:
        task = asyncio.create_task(change(hass, kind, {**args, "confirmation": preview["code"]}))
        await _settle()
        unload = asyncio.create_task(hass.config_entries.async_unload(loaded_entry.entry_id))
        for _ in range(1000):  # bounded: a yield each time, no timer (the frozen clock never fires one)
            if reached.is_set():
                break
            await asyncio.sleep(0)
        assert reached.is_set(), "the unload did not start"
    finally:
        coordinator._job_lock.release()
    result = await task
    assert await unload is True
    return result


async def test_the_write_runs_in_the_entry_task_so_an_unload_waits_for_it(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """The write is an entry task (HA waits for it on unload); a background task would be cancelled by the unload instead."""
    preview = await change(hass, "hold", {"minutes": 30})
    with patch.object(loaded_entry, "async_create_task", wraps=loaded_entry.async_create_task) as spy:
        result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert result["changed"] is True, result
    spy.assert_called_once()
    assert spy.call_args.kwargs["name"].endswith("_ai_change")


async def test_an_unload_during_a_hold_is_reported_as_reloaded(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    result = await _hold_one_minute_before_an_unload(hass, loaded_entry, {"minutes": 30}, "hold")
    assert result["status"] == "reloaded" and result["changed"] is None, result


async def test_an_unload_during_a_release_is_reported_as_reloaded(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    preview = await change(hass, "hold", {"minutes": 30})
    assert (await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]}))["changed"] is True
    result = await _hold_one_minute_before_an_unload(hass, loaded_entry, {}, "release")
    assert result["status"] == "reloaded" and result["changed"] is None, result
    assert coordinator.control_state.log[-1]["what"] == "battery hold"  # the earlier hold is the last one logged


async def test_an_unload_during_a_clear_is_refused_as_not_loaded_and_nothing_is_written(hass: HomeAssistant,
                                                                                         loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start, end = local_future(1), local_future(3)
    preview = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end})
    assert (await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end, "confirmation": preview["code"]}))["changed"] is True
    result = await _hold_one_minute_before_an_unload(hass, loaded_entry, {}, "extra_clear")
    assert result == {"status": "refused", "changes_nothing": True, "reason": "not_loaded"}, result
    assert coordinator.settings[KW] == 5.0  # the period was not cleared by the refused change


async def test_a_cancelled_write_task_is_reported_as_not_known(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    preview = await change(hass, "hold", {"minutes": 30})
    cancelled = asyncio.create_task(asyncio.sleep(3600))
    cancelled.cancel()
    with suppress(asyncio.CancelledError):
        await cancelled

    def hand_out_the_cancelled_task(_hass, target, name=None, **_kwargs):
        target.close()
        return cancelled

    with patch.object(loaded_entry, "async_create_task", side_effect=hand_out_the_cancelled_task):
        result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert result == {"status": "not_known", "changed": None, "note": result["note"]}, result
    assert SOURCE not in loaded_entry.runtime_data.battery_hold_status()["holds"]


async def test_a_write_cancelled_inside_the_job_is_reported_as_not_known(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    preview = await change(hass, "hold", {"minutes": 30})
    with patch.object(loaded_entry.runtime_data, "async_hold_battery", side_effect=asyncio.CancelledError):
        result = await change(hass, "hold", {"minutes": 30, "confirmation": preview["code"]})
    assert result["status"] == "not_known" and result["changed"] is None, result


async def test_a_period_set_while_a_reset_waits_is_kept(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start = datetime.datetime.fromisoformat(local_future(1))
    coordinator.async_apply_extra_consumption({KW: 5.0, PERCENT: 0.0, START: start, END: start + datetime.timedelta(hours=2)})
    await coordinator._job_lock.acquire()  # the hours the period has covered are remembered in a job that waits for the lock
    try:
        reset = asyncio.create_task(coordinator.async_reset_extra_consumption())
        await _settle()
        new_start = start + datetime.timedelta(hours=1)
        coordinator.async_apply_extra_consumption({KW: 7.0, PERCENT: 0.0, START: new_start, END: new_start + datetime.timedelta(hours=2)})
    finally:
        coordinator._job_lock.release()
    assert await reset is False
    assert coordinator.settings[KW] == 7.0 and coordinator.settings[START] == new_start  # nothing about the new period changed


async def test_a_reset_with_nothing_changed_clears_the_period(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start = datetime.datetime.fromisoformat(local_future(1))
    coordinator.async_apply_extra_consumption({KW: 5.0, PERCENT: 0.0, START: start, END: start + datetime.timedelta(hours=2)})
    assert await coordinator.async_reset_extra_consumption() is True
    assert (coordinator.settings.get(KW) or 0.0) == 0.0 and coordinator.settings.get(START) is None


async def test_a_period_is_still_set_after_a_reload(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start = datetime.datetime.fromisoformat(local_future(1))
    end = start + datetime.timedelta(hours=2)
    coordinator.async_apply_extra_consumption({KW: 5.0, PERCENT: 0.0, START: start, END: end})
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    reloaded = loaded_entry.runtime_data
    assert reloaded.settings[KW] == 5.0 and reloaded.settings[START] == start and reloaded.settings[END] == end


async def test_the_undo_names_the_dashboard_above_the_limits_and_after_a_start(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    coordinator = loaded_entry.runtime_data
    start = datetime.datetime.fromisoformat(local_future(1))
    coordinator.async_apply_extra_consumption({KW: 25.0, PERCENT: 0.0, START: start, END: start + datetime.timedelta(hours=2)})
    above = await change(hass, "extra_clear", {})
    assert "set it on the dashboard" in above["undo"] and "25" in above["undo"], above["undo"]
    coordinator.async_apply_extra_consumption({KW: 5.0, PERCENT: 0.0, START: datetime.datetime.fromisoformat(local_past(10)),
                                               END: start + datetime.timedelta(hours=2)})
    started = await change(hass, "extra_clear", {})
    assert "set it on the dashboard" in started["undo"], started["undo"]
    coordinator.async_apply_extra_consumption({KW: 5.0, PERCENT: 0.0, START: start, END: start + datetime.timedelta(hours=2)})
    inside = await change(hass, "extra_clear", {})
    assert "can be set again with battmind_set_extra_consumption" in inside["undo"], inside["undo"]
    coordinator.async_apply_extra_consumption({KW: 0.0, PERCENT: 0.0, START: start, END: start + datetime.timedelta(hours=2)})
    times_only = await change(hass, "extra_clear", {})
    assert "no extra consumption to put back" in times_only["undo"], times_only["undo"]


async def test_two_real_batteries_with_one_name_are_refused(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    twin = MockConfigEntry(domain=DOMAIN, title=loaded_entry.title,
                           data={CONF_ENTITY_PREFIX: "twin", "legacy_prefix": None, "initial_settings": {}}, options=dict(MOCK_OPTIONS))
    twin.add_to_hass(hass)
    assert await hass.config_entries.async_setup(twin.entry_id)
    assert twin.state is ConfigEntryState.LOADED
    named = await change(hass, "hold", {"minutes": 30, "name": loaded_entry.title})
    assert named["reason"] == "ambiguous_name" and len(named["valid_names"]) == 2, named
    assert (await change(hass, "hold", {"minutes": 30}))["reason"] == "ambiguous_name"
    assert await hass.config_entries.async_unload(twin.entry_id)


async def test_a_start_that_was_now_at_the_preview_is_applied_at_the_yes_moved_to_now(hass: HomeAssistant, loaded_entry: MockConfigEntry,
                                                                                    freezer) -> None:
    coordinator = loaded_entry.runtime_data
    start = local_past(8)  # eight minutes old at the preview: still "now" (the grace), as the preview says
    end = local_future(3)
    preview = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end})
    assert preview["status"] == "preview", preview
    freezer.tick(datetime.timedelta(minutes=3))  # the yes comes eleven minutes after the start: a dead end before this change
    applied = await change(hass, "extra_set", {"kw": 5.0, "start": start, "end": end, "confirmation": preview["code"]})
    assert applied["status"] == "applied" and applied["changed"] is True, applied
    assert applied["start_moved_to"] is not None
    assert coordinator.settings[KW] == 5.0
    assert coordinator.settings[START] >= datetime.datetime.fromisoformat(local_past(0))
