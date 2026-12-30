"""The price change trigger with a loaded entry: the real coordinator, engine and combined provider, the price sensor as a real state in
hass, and the real listener and debounce timer (coordinator/price_trigger.py, coordinator/events.py, coordinator/coordinator.py)."""
from __future__ import annotations

import asyncio
import copy
import datetime
import logging
import threading
import time

import pytest
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.battmind.const import build_config, default_options
from custom_components.battmind.coordinator import events
from custom_components.battmind.coordinator.price_trigger import (
    PRICE_CHECK_DEBOUNCE_SECONDS,
    PRICE_CHECK_MIN_INTERVAL_SECONDS,
)
from custom_components.battmind.prices import create_price_provider
from tests.conftest import PRICE, async_advance, price_rows
from tests.test_prices import NOW, _stromligning


def _today() -> datetime.date:
    return dt_util.now().date()


def _set_prices(hass: HomeAssistant, raw_today: list, raw_tomorrow: list, price_attributes: dict | None = None) -> None:
    """Changes the day rows of the price sensor and keeps the rest of its attributes (the forecast days beyond tomorrow):
    dropping them would look like partial data to the trigger."""
    current = hass.states.get(PRICE)
    attributes = dict(current.attributes) if current is not None else {"unit_of_measurement": "kr/kWh", "forecast": []}
    attributes.update({"raw_today": raw_today, "raw_tomorrow": raw_tomorrow, "tomorrow_valid": bool(raw_tomorrow)})
    hass.states.async_set(PRICE, "1.2", price_attributes or attributes)


def _count_plans(coordinator, monkeypatch) -> list:
    """Counts the plan requests of the trigger (the real request is wrapped, not replaced)."""
    calls: list = []
    trigger = coordinator._price_trigger
    original = trigger._plan

    def counted() -> None:
        calls.append(1)
        original()

    monkeypatch.setattr(trigger, "_plan", counted)
    return calls


def _count_checks(coordinator, monkeypatch) -> list:
    """Counts the checks of the trigger (each check takes the job lock, takes one snapshot and judges it)."""
    calls: list = []
    trigger = coordinator._price_trigger
    original = trigger._check

    async def counted():
        calls.append(1)
        return await original()

    monkeypatch.setattr(trigger, "_check", counted)
    return calls


def _notifications(monkeypatch) -> list:
    sent: list = []
    monkeypatch.setattr(persistent_notification, "async_create", lambda hass, message, *args, **kwargs: sent.append(message))
    return sent


def _engine_state(coordinator) -> tuple:
    engine = coordinator.engine
    provider = coordinator.price_provider
    return (
        copy.deepcopy((provider.get_buy_prices(), provider.get_sell_prices(), provider.snapshot_attributes)),
        copy.deepcopy(engine.grid_price_cache),
        copy.deepcopy(engine.sell_price_cache),
        copy.deepcopy(getattr(engine, "kwh_avg_prices_db", None)),
    )


async def _settle(hass: HomeAssistant) -> None:
    """The debounce runs (real timer through async_fire_time_changed), then the check task and what it started."""
    await async_advance(hass, PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)


def _set_grid_tariff(hass: HomeAssistant, grid: float) -> None:
    """The grid tariff of every hour on the price sensor (its tariffs attribute, kept with the rest of the attributes)."""
    current = hass.states.get(PRICE)
    attributes = dict(current.attributes)
    attributes["tariffs"] = {
        "additional_tariffs": {"transmissions_nettarif": 0.1, "systemtarif": 0.05, "elafgift": 0.9},
        "tariffs": {str(hour): grid for hour in range(24)},
    }
    hass.states.async_set(PRICE, "1.2", attributes)


def _lose_tariffs(hass: HomeAssistant) -> None:
    """The tariffs are there but incomplete (Energi Data Service after a failed tariff read): no grid tariff, no additional ones."""
    current = hass.states.get(PRICE)
    attributes = dict(current.attributes)
    attributes["tariffs"] = {"additional_tariffs": {}, "tariffs": {}}
    hass.states.async_set(PRICE, "1.2", attributes)


async def test_tomorrows_prices_are_stored_and_planned_once(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    today = _today()
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)  # the scheduled minute-2 read is not what this checks
    # tomorrow is not published yet: a real read stores that, and the plan is noted with it (a plan that used these prices)
    _set_prices(hass, price_rows(today, 1.0), [])
    await coordinator.async_run_job("update_grid_prices", include_prices=True)
    coordinator._price_trigger.note_plan(coordinator._price_maps())
    tomorrow_hours = {row for row in coordinator.price_provider.get_buy_prices() if row.date() == today + datetime.timedelta(days=1)}
    assert tomorrow_hours == set()
    plans = _count_plans(coordinator, monkeypatch)

    _set_prices(hass, price_rows(today, 1.0), price_rows(today + datetime.timedelta(days=1), 0.8))
    await _settle(hass)

    stored = {row for row in coordinator.price_provider.get_buy_prices() if row.date() == today + datetime.timedelta(days=1)}
    assert len(stored) == 24
    assert len(plans) == 1


async def test_partial_tomorrow_changes_nothing_stored_and_no_plan_or_notification(
    hass: HomeAssistant, loaded_entry, monkeypatch
) -> None:
    coordinator = loaded_entry.runtime_data
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    before = _engine_state(coordinator)
    plans = _count_plans(coordinator, monkeypatch)
    sent = _notifications(monkeypatch)
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)  # the scheduled minute-2 read is not what this checks

    _set_prices(hass, price_rows(today, 1.0), price_rows(tomorrow, 0.8)[:12])  # half of tomorrow is gone
    await _settle(hass)

    assert _engine_state(coordinator) == before
    assert plans == []
    assert sent == []


def _quarter_rows(day: datetime.date, base: float, hours: range = range(24)) -> list[dict]:
    """Energi Data Service rows of 15 minutes (hours given: a 23 hour day has no row for the skipped hour)."""
    tz = dt_util.get_default_time_zone()
    return [
        {"hour": datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=tz).isoformat(), "price": base + hour / 100 + minute / 1000}
        for hour in hours for minute in (0, 15, 30, 45)
    ]


@pytest.mark.parametrize("kind", ["energidataservice", "stromligning", "energidataservice_15min", "energidataservice_23h_day"])
async def test_a_trial_on_changed_prices_leaves_the_live_provider_unchanged(kind: str) -> None:
    from custom_components.battmind.coordinator.events import _trial_maps

    tomorrow = NOW.date() + datetime.timedelta(days=1)
    if kind == "energidataservice":
        config = build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds"})
        data = {"attributes": {"sensor.eds": {"raw_today": price_rows(NOW.date(), 1.0), "raw_tomorrow": price_rows(tomorrow, 0.8)}}, "values": {}}
    elif kind == "energidataservice_15min":  # quarter prices: 96 periods a day
        config = build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds"})
        data = {"attributes": {"sensor.eds": {"raw_today": _quarter_rows(NOW.date(), 1.0), "raw_tomorrow": _quarter_rows(tomorrow, 0.8)}}, "values": {}}
    elif kind == "energidataservice_23h_day":  # a day with 23 hours (no row for 2 o'clock)
        config = build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds"})
        no_two_am = [row for row in price_rows(tomorrow, 0.8) if not row["hour"].startswith(f"{tomorrow.isoformat()}T02:")]
        data = {"attributes": {"sensor.eds": {"raw_today": price_rows(NOW.date(), 1.0), "raw_tomorrow": no_two_am}}, "values": {}}
    else:
        config, data = _stromligning()
    live = create_price_provider(config)
    live.update_prices(data, NOW)
    before_maps = (copy.deepcopy(live.get_buy_prices()), copy.deepcopy(live.get_sell_prices()))
    before_attributes = copy.deepcopy(live.snapshot_attributes)

    def raised(value):
        if isinstance(value, dict):
            return {key: raised(item) for key, item in value.items()}
        if isinstance(value, list):
            return [{**row, "price": row["price"] + 1.0} if isinstance(row, dict) and "price" in row else raised(row) for row in value]
        return value

    changed = {"attributes": raised(data["attributes"]), "values": data.get("values", {})}
    trial = _trial_maps(live, changed, NOW, None)

    assert trial is not None and trial[0] != before_maps[0]  # the trial did change its own copy
    assert live.snapshot_attributes == before_attributes
    assert live.get_buy_prices() == before_maps[0]
    assert live.get_sell_prices() == before_maps[1]


async def test_a_failed_or_uncalculated_plan_keeps_the_planned_prices(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    trigger = coordinator._price_trigger
    today = _today()
    # live prices change without a plan (a real read), so the planned prices and the live ones differ
    _set_prices(hass, price_rows(today, 1.0), price_rows(today + datetime.timedelta(days=1), 0.5))
    await coordinator.async_run_job("update_grid_prices", include_prices=True)
    planned_before = trigger._planned

    def raising(*args, **kwargs):
        engine.set_attr("powerwall_action", "calculation_ok", True)  # it said "calculated", then the job broke
        raise RuntimeError("calculation broke")

    monkeypatch.setattr(engine, "charge_if_needed", raising)
    await coordinator.async_run_job("charge_if_needed", False, include_forecast=True)
    assert trigger._planned is planned_before  # the job failed: not planned, even though it set calculation_ok

    def not_calculated(*args, **kwargs):
        engine.set_attr("powerwall_action", "calculation_ok", False)

    monkeypatch.setattr(engine, "charge_if_needed", not_calculated)
    await coordinator.async_run_job("charge_if_needed", False, include_forecast=True)
    assert trigger._planned is planned_before  # the engine reports calculation_ok False: not planned

    def calculated(*args, **kwargs):
        engine.set_attr("powerwall_action", "calculation_ok", True)

    monkeypatch.setattr(engine, "charge_if_needed", calculated)
    await coordinator.async_run_job("charge_if_needed", False, include_forecast=True)
    assert trigger._planned == coordinator._price_maps()  # a plan that calculated: these prices are planned
    assert trigger._planned is not planned_before


async def test_a_state_tick_alone_is_not_read(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    await _settle(hass)  # the check that the startup raised has run (and the interval after it is open)
    checks = _count_checks(coordinator, monkeypatch)
    current = hass.states.get(PRICE)
    hass.states.async_set(PRICE, "1.3", dict(current.attributes))  # the current price ticks, the attributes are the same
    await _settle(hass)
    assert checks == []


async def test_an_unload_while_the_check_waits_for_the_lock_is_clean(hass: HomeAssistant, loaded_entry, caplog) -> None:
    coordinator = loaded_entry.runtime_data
    trigger = coordinator._price_trigger
    today = _today()
    caplog.set_level(logging.ERROR)

    # the check waits for the job lock; the entry unloads meanwhile
    await coordinator._job_lock.acquire()
    _set_prices(hass, price_rows(today, 1.0), price_rows(today + datetime.timedelta(days=1), 0.5))
    await async_advance(hass, PRICE_CHECK_DEBOUNCE_SECONDS + 1)  # the check starts and waits for the lock
    unload = asyncio.ensure_future(hass.config_entries.async_unload(loaded_entry.entry_id))
    await asyncio.sleep(0.05)
    coordinator._job_lock.release()
    assert await unload is True
    await hass.async_block_till_done(wait_background_tasks=True)
    assert trigger._closed and trigger._timer_cancel is None
    assert [r for r in caplog.records if r.levelno >= logging.ERROR and "battmind" in r.name] == []


async def test_an_unload_while_a_trial_runs_is_clean(hass: HomeAssistant, loaded_entry, monkeypatch, caplog) -> None:
    coordinator = loaded_entry.runtime_data
    trigger = coordinator._price_trigger
    today = _today()
    caplog.set_level(logging.ERROR)
    original = events._trial_maps
    finished = threading.Event()

    def slow_trial(*args, **kwargs):
        time.sleep(0.3)  # a real trial on the coordinator's worker thread, still running when the entry unloads
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(events, "_trial_maps", slow_trial)
    _set_prices(hass, price_rows(today, 1.0), price_rows(today + datetime.timedelta(days=1), 0.5))
    await async_advance(hass, PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await asyncio.sleep(0.05)  # the trial has started
    assert await hass.config_entries.async_unload(loaded_entry.entry_id) is True
    await hass.async_block_till_done(wait_background_tasks=True)
    # the trial's worker thread outlives the unload by design (shutdown does not wait): the test lets it finish and joins it
    assert await hass.async_add_executor_job(finished.wait, 5)
    await hass.async_add_executor_job(_join_worker_threads)
    assert trigger._closed and trigger._timer_cancel is None
    assert [r for r in caplog.records if r.levelno >= logging.ERROR and "battmind" in r.name] == []


def _join_worker_threads() -> None:
    for thread in threading.enumerate():
        if thread.name.startswith("battmind_") and "_worker_" in thread.name:
            thread.join(5)


async def test_a_change_during_a_running_plan_is_planned_after_it(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    trigger = coordinator._price_trigger
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)  # the scheduled minute-2 read is not what this checks
    plans = _count_plans(coordinator, monkeypatch)
    trials: list = []
    original_check = trigger._check

    async def recorded_check():
        result = await original_check()
        trials.append(result[0])
        return result

    monkeypatch.setattr(trigger, "_check", recorded_check)
    today = _today()
    started = threading.Event()
    gate = threading.Event()
    runs: list = []

    def slow_plan(*args, **kwargs):
        runs.append(1)
        if len(runs) == 1:
            started.set()
            gate.wait(10)  # the running plan holds the job lock until the test lets it go
        engine.set_attr("powerwall_action", "calculation_ok", True)

    monkeypatch.setattr(engine, "charge_if_needed", slow_plan)
    plan = asyncio.ensure_future(coordinator.async_run_job("charge_if_needed", False, include_forecast=True))
    await hass.async_add_executor_job(started.wait, 10)
    # the price sensor changes while the plan runs: the debounce fires and the check waits for the lock. (The timer is fired
    # without async_advance, which would wait for the running plan.)
    _set_prices(hass, price_rows(today, 1.0), price_rows(today + datetime.timedelta(days=1), 0.5))
    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=PRICE_CHECK_DEBOUNCE_SECONDS + 1))
    await asyncio.sleep(0.05)
    assert not plan.done()
    gate.set()
    await plan
    await hass.async_block_till_done(wait_background_tasks=True)
    assert trials == ["store"]  # the one check ran after the plan released the lock, and stored the change
    assert len(runs) >= 2 and len(plans) == 1  # the change was planned once the running plan was done (cron and period runs may add more)
    stored = {row for row in coordinator.price_provider.get_buy_prices() if row.date() == today + datetime.timedelta(days=1)}
    assert len(stored) == 24


async def test_a_partial_rewrite_after_the_prices_were_stored_keeps_the_stored_prices(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    _set_prices(hass, price_rows(today, 1.0), price_rows(tomorrow, 0.8))
    await _settle(hass)  # the check stores tomorrow's 24 hours and plans
    stored = {row for row in coordinator.price_provider.get_buy_prices() if row.date() == tomorrow}
    assert len(stored) == 24
    plans = _count_plans(coordinator, monkeypatch)
    # the scheduled minute-2 read is not judged (it stays as it was): switched off here, so only the trigger's check can read
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)

    # the sensor is rewritten with 12 of the 24 hours, after the check interval has passed: the stored hours must stay
    _set_prices(hass, price_rows(today, 1.0), price_rows(tomorrow, 0.8)[:12])
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)

    still = {row for row in coordinator.price_provider.get_buy_prices() if row.date() == tomorrow}
    assert still == stored
    assert plans == []


async def test_the_same_entities_as_the_last_check_are_not_tried_again(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    today = _today()
    _set_prices(hass, price_rows(today, 1.0), price_rows(today + datetime.timedelta(days=1), 0.8))
    await _settle(hass)
    trials: list = []
    original = events._trial_maps

    def counted(*args, **kwargs):
        trials.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(events, "_trial_maps", counted)
    assert await coordinator._async_price_check() == ("same", coordinator._price_maps())
    assert trials == []  # the snapshot and the stored prices are the ones the last check judged: no trial, no parse


async def test_a_change_while_the_trial_runs_is_not_stored_with_the_trial_judgement(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)  # the scheduled minute-2 read is not what this checks
    original = events._trial_maps

    def slow_trial(*args, **kwargs):
        time.sleep(0.3)  # the trial runs on the worker thread; the sensor changes meanwhile
        return original(*args, **kwargs)

    monkeypatch.setattr(events, "_trial_maps", slow_trial)
    first = min(row for row in coordinator.price_provider.get_buy_prices() if row.date() == tomorrow)
    before = coordinator.price_provider.get_buy_prices()[first]
    _set_prices(hass, price_rows(today, 1.0), price_rows(tomorrow, 0.5))  # the snapshot the trial judges
    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=PRICE_CHECK_DEBOUNCE_SECONDS + 1))
    await asyncio.sleep(0.1)  # the trial has started
    _set_prices(hass, price_rows(today, 1.0), price_rows(tomorrow, 0.3))  # the sensor changes again while it runs
    await hass.async_block_till_done(wait_background_tasks=True)

    # what was stored is what the trial judged (0.5), not the newer sensor (0.3): the difference to the old price has the ratio
    # 0.5 : 0.3 once the newer one is checked after the interval, so the same factor of the price transform holds for both
    first_difference = before - coordinator.price_provider.get_buy_prices()[first]
    assert first_difference > 0
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)  # the check is a background task: it has to finish first
    second_difference = before - coordinator.price_provider.get_buy_prices()[first]
    assert round(second_difference / first_difference, 6) == round(0.5 / 0.3, 6)


async def test_a_tariff_change_that_changes_the_sell_price_leads_to_one_plan(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    tomorrow = _today() + datetime.timedelta(days=1)
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)  # the scheduled read is not what this checks

    def set_grid_tariff(grid: float) -> None:
        """The grid tariff of every hour on the price sensor (the sell price is the buy price less the tariffs it has)."""
        current = hass.states.get(PRICE)
        attributes = dict(current.attributes)
        attributes["tariffs"] = {
            "additional_tariffs": {"transmissions_nettarif": 0.1, "systemtarif": 0.05, "elafgift": 0.9},
            "tariffs": {str(hour): grid for hour in range(24)},
        }
        hass.states.async_set(PRICE, "1.2", attributes)

    def tomorrow_sell() -> dict:
        return {hour: price for hour, price in coordinator.price_provider.get_sell_prices().items() if hour.date() == tomorrow}

    set_grid_tariff(0.3)
    await _settle(hass)  # the first tariffs are checked: their sell prices are stored and planned
    before = tomorrow_sell()
    assert before, "the sell prices of tomorrow are there"
    plans = _count_plans(coordinator, monkeypatch)

    set_grid_tariff(0.6)  # the sell price changes; the check interval has to pass first
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)

    after = tomorrow_sell()
    assert after != before
    assert all(after[hour] < before[hour] for hour in before)  # a higher grid tariff: a lower sell price
    assert len(plans) == 1


async def test_tariffs_that_go_incomplete_while_the_check_waits_for_the_lock_are_judged_not_refused(
    hass: HomeAssistant, loaded_entry, monkeypatch
) -> None:
    """The check is due with the tariffs there; they go incomplete while it waits for the job lock. The snapshot taken under the lock
    is judged, not refused (usable() no longer stops a check for a lost tariff). The prices of the hours that were stored with their
    tariffs are kept (prices/energidataservice.py), so this read changes nothing and makes no plan."""
    coordinator = loaded_entry.runtime_data
    tomorrow = _today() + datetime.timedelta(days=1)
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)
    _set_grid_tariff(hass, 0.3)
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)
    before = _engine_state(coordinator)
    plans = _count_plans(coordinator, monkeypatch)
    checks = _count_checks(coordinator, monkeypatch)

    await coordinator._job_lock.acquire()
    _set_prices(hass, price_rows(_today(), 1.0), price_rows(tomorrow, 0.5))  # a change: the check is due
    # the interval since the last check has to pass first: the check fires while the tariffs are complete, and waits for the lock
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    _lose_tariffs(hass)  # the tariffs go incomplete meanwhile, and the forecast days lose them too (0.3 + 0.1 + 0.05 + 0.9)
    current = dict(hass.states.get(PRICE).attributes)
    current["forecast"] = [{**row, "price": row["price"] - 1.35} for row in current["forecast"]]
    hass.states.async_set(PRICE, "1.2", current)
    await asyncio.sleep(0.05)
    coordinator._job_lock.release()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(checks) == 1  # judged once, under the lock
    # the hours that a good read gave keep the price they were made with: tomorrow's 18:00 (2.48, made with its tariffs) and today's
    # 03:00 (as before); the lost read has no tariffs, so it changes no kept hour
    assert plans == []
    prices = coordinator.price_provider.get_buy_prices()
    tomorrow_18 = datetime.datetime.combine(tomorrow, datetime.time(18))
    assert prices[tomorrow_18] == pytest.approx(2.48, abs=0.011)
    today_3 = datetime.datetime.combine(_today(), datetime.time(3))
    assert prices[today_3] == before[0][0][today_3]


async def test_a_sell_sensor_without_a_state_at_the_last_read_is_stored_and_planned_without_an_error(
    hass: HomeAssistant, loaded_entry, monkeypatch, caplog
) -> None:
    coordinator = loaded_entry.runtime_data
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)
    caplog.set_level(logging.ERROR)
    for sub in coordinator.price_provider.providers:  # the last stored read had no state for the sensor
        sub.attributes.pop(PRICE, None)
    plans = _count_plans(coordinator, monkeypatch)

    _set_grid_tariff(hass, 0.3)
    _set_prices(hass, price_rows(today, 1.0), price_rows(tomorrow, 0.8))  # it has its state now, with tomorrow's prices
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)

    stored = {row for row in coordinator.price_provider.get_buy_prices() if row.date() == tomorrow}
    assert len(stored) == 24
    assert len(plans) == 1
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_a_failing_trial_is_logged_once_and_nothing_is_stored(hass: HomeAssistant, loaded_entry, monkeypatch, caplog) -> None:
    coordinator = loaded_entry.runtime_data
    tomorrow = _today() + datetime.timedelta(days=1)
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)
    caplog.set_level(logging.WARNING)

    def broken(*args, **kwargs):
        raise RuntimeError("trial broke")

    monkeypatch.setattr(events, "_trial_maps", broken)
    before = _engine_state(coordinator)
    _set_prices(hass, price_rows(_today(), 1.0), price_rows(tomorrow, 0.5))
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _engine_state(coordinator) == before
    failures = [r for r in caplog.records if "price change check failed" in r.getMessage()]
    assert len(failures) == 1 and "trial broke" in failures[0].getMessage()


async def test_a_snapshot_judged_worse_is_judged_again_when_the_hour_has_moved_on(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """Judged worse at 10:30 (the 11:00 price is missing). At 12:30 the same entities are not "the same" as the last check: 11:00 has
    ended, so the check runs again (a trial) and the outcome is no longer worse."""
    coordinator = loaded_entry.runtime_data
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)
    now = {"value": datetime.datetime.combine(today, datetime.time(10, 30))}
    monkeypatch.setattr(coordinator, "_local_now", lambda: now["value"])
    trials: list = []
    original = events._trial_maps

    def counted(*args, **kwargs):
        trials.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(events, "_trial_maps", counted)
    _set_prices(hass, price_rows(today, 1.0), price_rows(tomorrow, 0.8))
    await coordinator._async_price_check()  # stored, with today's 11:00 price
    _set_prices(hass, [row for row in price_rows(today, 1.0) if not row["hour"].startswith(f"{today.isoformat()}T11:")], price_rows(tomorrow, 0.8))
    outcome, _ = await coordinator._async_price_check()
    assert outcome == "worse" and len(trials) == 2

    now["value"] = datetime.datetime.combine(today, datetime.time(12, 30))
    outcome, _ = await coordinator._async_price_check()
    assert outcome != "same" and len(trials) == 3


async def test_a_plan_without_buy_prices_is_not_noted_as_planned(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """With no buy prices the plan works from the engine's cached prices, which are not the prices the trigger holds."""
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    trigger = coordinator._price_trigger
    provider = coordinator.price_provider
    planned_before = trigger._planned
    monkeypatch.setattr(provider, "get_buy_prices", lambda: {})
    monkeypatch.setattr(provider, "get_buy_real_prices", lambda: {})

    def calculated(*args, **kwargs):
        engine.set_attr("powerwall_action", "calculation_ok", True)

    monkeypatch.setattr(engine, "charge_if_needed", calculated)
    await coordinator.async_run_job("charge_if_needed", False, include_forecast=True)
    assert trigger._planned is planned_before


async def test_a_returning_sensor_with_only_todays_prices_does_not_replace_tomorrows(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    today = _today()
    tomorrow = today + datetime.timedelta(days=1)
    monkeypatch.setattr(coordinator, "_start_price_update", lambda: None)
    _set_prices(hass, price_rows(today, 1.0), price_rows(tomorrow, 0.8))
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len({row for row in coordinator.price_provider.get_buy_prices() if row.date() == tomorrow}) == 24
    before = _engine_state(coordinator)
    plans = _count_plans(coordinator, monkeypatch)

    hass.states.async_set(PRICE, "unavailable", dict(hass.states.get(PRICE).attributes))  # it gave prices: now it is unavailable
    await hass.async_block_till_done()
    _set_prices(hass, price_rows(today, 1.0), [])  # it is back with today's prices only
    await async_advance(hass, PRICE_CHECK_MIN_INTERVAL_SECONDS + PRICE_CHECK_DEBOUNCE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _engine_state(coordinator) == before
    assert plans == []
