"""The live notification of the grid charging and the sale (engine/live_status.py, management/notifier.py, option notify_live_status).

BattMind has no plug-in, so the notification follows a window of the plan (the periods in a row with the same action): it starts
with the window, is updated in place when the end or the level moves, and is removed when the window is over. On by default."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import async_mock_service

from custom_components.battmind import const
from custom_components.battmind.coordinator.coordinator import BattMindCoordinator
from custom_components.battmind.engine import JobResult
from custom_components.battmind.flow.schema import NOT_IMPORTED_OPTIONS
from custom_components.battmind.management.notifier import RETRY_AFTER, clean_state

from .engine_helpers import DAY, plan, snapshot, started_engine
from .test_notifier import Clock, _notifier, _settle

PHONE = "mobile_app_test"
CLEAR = "clear_notification"


def _at(hour: int, minute: int) -> datetime.datetime:
    return datetime.datetime.combine(DAY, datetime.time(hour, minute))


# --- the window of the plan ----------------------------------------------------------------------------------------------------


def test_a_grid_charging_window_runs_to_the_end_of_the_periods_in_a_row_and_adds_what_the_plan_holds_for_them() -> None:
    now = _at(2, 30)
    engine = started_engine(now, 20)
    result = plan(engine, now, 20)

    sessions = {ts: row for ts, row in engine.charge_hours.items() if isinstance(ts, datetime.datetime) and DAY == ts.date()}
    in_a_row = [ts for ts in sorted(sessions) if _at(2, 0) <= ts <= _at(5, 0)]
    assert engine.last_powerwall_action == "grid_charging" and result.live_known
    assert [ts.hour for ts in in_a_row] == [2, 3, 4, 5]  # (the plan charges 02:00-06:00: one window)
    # the plan holds only what is left of the period going on (02:30), so the figures of the four sessions are added as they are
    expected = 20 + sum(sessions[ts]["battery_level"] for ts in in_a_row)
    assert result.live == {"kind": "grid_charging", "end": "06:00", "level": 20.0, "end_level": pytest.approx(min(expected, 100.0))}


def test_a_sale_window_runs_to_the_end_of_the_periods_in_a_row_and_sells_down_to_a_level_not_under_the_floor() -> None:
    now = _at(19, 10)
    engine = started_engine(now, 95)
    result = plan(engine, now, 95)

    sales = engine.plan[0]["force_discharge_timestamps"]
    assert engine.last_powerwall_action == "force_discharge" and sorted(ts.hour for ts in sales) == [19, 20]
    sold = sales[_at(19, 0)]["kwh"] + sales[_at(20, 0)]["kwh"]  # (the plan holds only what is left of 19:00)
    live = result.live
    assert (live["kind"], live["end"], live["level"]) == ("force_discharge", "21:00", 95.0)
    assert live["end_level"] == pytest.approx(95 - engine.kwh_to_percentage(sold)) and live["end_level"] < 95


def test_the_other_actions_show_nothing_and_the_window_is_over_when_the_action_is() -> None:
    now = _at(18, 10)
    engine = started_engine(now, 95)
    result = plan(engine, now, 95)

    assert engine.last_powerwall_action not in ("grid_charging", "force_discharge")
    assert result.live is None and result.live_known is True  # known: "no window" removes one that is on the phone


def test_a_test_action_of_the_automation_hides_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _at(2, 30)
    engine = started_engine(now, 20)
    monkeypatch.setattr(engine, "automation_hold_action", lambda action: "discharge_allowed")
    result = plan(engine, now, 20)
    assert result.live is None and result.live_known is True  # a window that was on the phone is removed


def test_without_a_fresh_level_there_is_no_level_and_no_end_level(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _at(2, 30)
    engine = started_engine(now, 20)
    monkeypatch.setattr(engine, "get_battery_level_or_none", lambda stale_ok=True: None if not stale_ok else 20.0)
    live = plan(engine, now, 20).live
    assert live["kind"] == "grid_charging" and live["level"] is None and live["end_level"] is None


def test_a_period_without_a_figure_gives_no_end_level_never_a_guess() -> None:
    now = _at(2, 30)
    engine = started_engine(now, 20)
    plan(engine, now, 20)
    engine.charge_hours[_at(4, 0)]["battery_level"] = None

    window = engine.run_job(snapshot(now, 20), lambda: engine._status_window("grid_charging"))
    assert window.error is None and window.value["end"] == "06:00" and window.value["end_level"] is None


def test_a_window_that_cannot_be_worked_out_removes_the_old_one_and_does_not_stay_on_the_phone(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _at(2, 30)
    engine = started_engine(now, 20)

    def broken(action: str):
        raise RuntimeError("no window")

    monkeypatch.setattr(engine, "_status_window", broken)
    result = plan(engine, now, 20)
    assert engine.last_powerwall_action == "grid_charging"  # the plan itself is not stopped
    assert result.live is None and result.live_known is True


def test_a_calculation_that_does_not_get_to_the_action_says_nothing() -> None:
    assert JobResult().live_known is False and JobResult().live is None


# --- the notifier --------------------------------------------------------------------------------------------------------------

WINDOW = {"kind": "grid_charging", "end": "05:00", "level": 34.0, "end_level": 80.0}
OPTIONS = {"notify_list": [f"notify.{PHONE}", "notify.telegram"]}


async def test_the_window_starts_one_live_notification_on_the_phone_and_not_on_the_other_services(hass: HomeAssistant, hass_storage) -> None:
    phone = async_mock_service(hass, "notify", PHONE)
    telegram = async_mock_service(hass, "notify", "telegram")
    notifier = await _notifier(hass, Clock(), **OPTIONS)

    notifier.live_status(WINDOW)
    await _settle(hass)

    assert telegram == [] and len(phone) == 1
    sent = phone[0].data
    assert sent["title"] == "ui.live_status.grid_charging" and sent["data"]["live_update"] is True
    assert sent["data"]["tag"] == "battmind_bm_live"
    assert sent["data"]["progress"] == 34 and sent["data"]["progress_max"] == 80 and sent["data"]["critical_text"] == "34 %"
    assert "ui.live_status.until" in sent["message"] and "ui.live_status.levels" in sent["message"]
    assert notifier.state["live"] is True


async def test_a_sale_has_no_progress_bar_because_the_level_goes_down(hass: HomeAssistant, hass_storage) -> None:
    phone = async_mock_service(hass, "notify", PHONE)
    notifier = await _notifier(hass, Clock(), **OPTIONS)

    notifier.live_status({"kind": "force_discharge", "end": "21:00", "level": 85.0, "end_level": 40.0})
    await _settle(hass)

    assert phone[0].data["title"] == "ui.live_status.force_discharge"
    assert "progress" not in phone[0].data["data"] and phone[0].data["data"]["critical_text"] == "85 %"


async def test_it_is_updated_in_place_for_a_new_end_a_new_kind_or_five_points_and_not_for_less(hass: HomeAssistant, hass_storage) -> None:
    phone = async_mock_service(hass, "notify", PHONE)
    notifier = await _notifier(hass, Clock(), **OPTIONS)

    for want in (WINDOW, WINDOW, {**WINDOW, "level": 37.0}, {**WINDOW, "end_level": 83.0}):  # the same, and under 5 points
        notifier.live_status(want)
        await _settle(hass)
    assert len(phone) == 1

    for want in ({**WINDOW, "level": 39.0}, {**WINDOW, "level": 39.0, "end": "06:00"}, {"kind": "force_discharge", "end": "06:00", "level": 39.0, "end_level": 20.0}):
        notifier.live_status(want)
        await _settle(hass)
    assert len(phone) == 4 and {call.data["data"]["tag"] for call in phone} == {"battmind_bm_live"}


async def test_it_is_removed_when_the_window_is_over_once(hass: HomeAssistant, hass_storage) -> None:
    phone = async_mock_service(hass, "notify", PHONE)
    notifier = await _notifier(hass, Clock(), **OPTIONS)
    notifier.live_status(WINDOW)
    await _settle(hass)

    notifier.live_status(None)
    notifier.live_status(None)
    await _settle(hass)

    assert len(phone) == 2 and phone[1].data == {"message": CLEAR, "data": {"tag": "battmind_bm_live"}}  # no title: the app would show a banner
    assert notifier.state["live"] is False
    notifier.live_status(None)
    await _settle(hass)
    assert len(phone) == 2  # nothing on the phone: nothing to remove


async def test_with_the_option_off_nothing_starts_and_one_on_the_phone_is_removed(hass: HomeAssistant, hass_storage) -> None:
    phone = async_mock_service(hass, "notify", PHONE)
    off = await _notifier(hass, Clock(), notify_live_status=False, **OPTIONS)
    off.live_status(WINDOW)
    await _settle(hass)
    assert phone == []

    off.state["live"] = True  # one was on the phone when the option was turned off (which reloads BattMind)
    off.live_status(WINDOW)
    await _settle(hass)
    assert len(phone) == 1 and phone[0].data["message"] == CLEAR and off.state["live"] is False


async def test_it_is_on_without_the_option_in_the_config(hass: HomeAssistant, hass_storage) -> None:
    phone = async_mock_service(hass, "notify", PHONE)
    notifier = await _notifier(hass, Clock(), **OPTIONS)  # (an old entry has no notify_live_status)
    notifier.live_status(WINDOW)
    await _settle(hass)
    assert len(phone) == 1


async def test_a_restart_keeps_what_is_on_the_phone_and_leaves_it_alone_until_the_first_plan_has_said(hass: HomeAssistant, hass_storage) -> None:
    phone = async_mock_service(hass, "notify", PHONE)
    clock = Clock()
    first = await _notifier(hass, clock, **OPTIONS)
    first.live_status(WINDOW)
    await _settle(hass)
    await first.async_shutdown()
    assert len(phone) == 1

    again = await _notifier(hass, clock, **OPTIONS)  # a restart or a reload: the state comes from the store
    assert again.state["live"] is True
    again.tick()
    clock.advance(120)
    again.tick()
    await _settle(hass)
    assert len(phone) == 1  # not removed and sent again a moment later: no plan has said anything yet

    again.live_status(WINDOW)  # the level and the end are not known after a restart: sent again, in place
    await _settle(hass)
    assert len(phone) == 2 and phone[1].data["data"]["live_update"] is True

    over = await _notifier(hass, clock, **OPTIONS)
    over.live_status(None)  # the first plan says there is no window any more
    await _settle(hass)
    assert phone[2].data["message"] == CLEAR and over.state["live"] is False


async def test_after_a_restart_with_the_option_off_it_is_removed_at_once(hass: HomeAssistant, hass_storage) -> None:
    phone = async_mock_service(hass, "notify", PHONE)
    first = await _notifier(hass, Clock(), **OPTIONS)
    first.live_status(WINDOW)
    await _settle(hass)
    await first.async_shutdown()

    off = await _notifier(hass, Clock(), notify_live_status=False, **OPTIONS)
    off.tick()
    await _settle(hass)
    assert len(phone) == 2 and phone[1].data["message"] == CLEAR


async def test_a_phone_that_registers_late_gets_it_at_the_next_tick(hass: HomeAssistant, hass_storage) -> None:
    clock = Clock()
    notifier = await _notifier(hass, clock, **OPTIONS)
    notifier.live_status(WINDOW)
    await _settle(hass)
    assert notifier.state["live"] is False

    phone = async_mock_service(hass, "notify", PHONE)
    notifier.tick()
    await _settle(hass)
    assert len(phone) == 1 and notifier.state["live"] is True


async def test_a_failed_delivery_is_tried_again_after_a_while_and_not_at_once(hass: HomeAssistant, hass_storage) -> None:
    clock = Clock()
    notifier = await _notifier(hass, clock, **OPTIONS)
    calls: list = []

    async def broken(call) -> None:
        calls.append(call)
        raise RuntimeError("no connection")

    hass.services.async_register("notify", PHONE, broken)
    notifier.live_status(WINDOW)
    await _settle(hass)
    notifier.tick()
    await _settle(hass)
    assert len(calls) == 1 and notifier.state["live"] is False  # (a failed one is not counted as sent)

    clock.advance(RETRY_AFTER + 1)
    notifier.tick()
    await _settle(hass)
    assert len(calls) == 2


async def test_phones_that_were_taken_out_of_the_list_leave_nothing_to_remove(hass: HomeAssistant, hass_storage) -> None:
    calls = async_mock_service(hass, "notify", "telegram")
    notifier = await _notifier(hass, Clock(), notify_list=["notify.telegram"])
    notifier.state["live"] = True
    notifier.live_status(None)
    await _settle(hass)
    assert calls == [] and notifier.state["live"] is False
    notifier.live_status(WINDOW)  # and the window itself goes to nobody
    await _settle(hass)
    assert calls == []


def test_the_stored_state_only_keeps_a_real_true() -> None:
    assert clean_state({"live": True})["live"] is True
    assert [clean_state({"live": value})["live"] for value in (False, "yes", 1, None)] == [False] * 4
    assert clean_state(None)["live"] is False


# --- the option and the coordinator --------------------------------------------------------------------------------------------


def test_the_option_is_on_by_default_in_the_notification_setup_and_not_turned_on_by_an_import() -> None:
    assert const.default_options()["notify_live_status"] is True
    assert const.build_config(const.default_options())["notify_live_status"] is True
    assert "notify_live_status" in const.FLOW_STEPS["notifications"]
    assert "notify_live_status" in NOT_IMPORTED_OPTIONS


def test_the_coordinator_hands_the_window_of_a_job_to_the_notifier_only_when_the_job_knows_it() -> None:
    seen: list = []
    notifier = SimpleNamespace(
        report=lambda *args, **kwargs: None, report_ready=lambda *args: None, report_summary=lambda *args, **kwargs: None,
        tick=lambda: None, live_status=lambda want: seen.append(want),
    )
    coordinator = BattMindCoordinator.__new__(BattMindCoordinator)
    coordinator.notifier = notifier
    coordinator.check_problems = lambda: None  # (test_problems.py)

    coordinator._push_notices(JobResult(live=WINDOW, live_known=True))
    coordinator._push_notices(JobResult(live=None, live_known=True))
    coordinator._push_notices(JobResult())  # a job that did not get to the action: nothing changes
    assert seen == [WINDOW, None]
