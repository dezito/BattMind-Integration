"""Triggers, charge requests and settings changes."""
from __future__ import annotations

import asyncio
import copy
import datetime
import logging
import threading
from collections.abc import Callable
from functools import partial
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_change
from homeassistant.util import dt as dt_util

from ..const.flexible import SIGNAL_FLEXIBLE_OVERVIEW
from ..prices.intervals import quiet_warnings
from ..utils.formatting import format_charging_rule
from ..utils.helpers import reset_time_to_hour
from .constants import SETTINGS_DEBOUNCE_SECONDS
from .price_trigger import PriceChangeTrigger

_LOGGER = logging.getLogger(__name__)

# the minutes a price period can start on: every price interval of the providers (60, 30, 20, 15, 10 or 5 minutes, and a common
# grid of them) starts on a whole 5 minutes
PERIOD_STARTS = tuple(range(0, 60, 5))
# a tariff sensor that gave no number when the prices were read (starting up, or just updating) drops the sell prices that need it:
# they are read again at the next runs, this many times before the next full read at minute 2
PRICE_RETRIES_PER_HOUR = 3


_TRIAL = threading.local()


class _NotInTrial(logging.Filter):
    """Drops the price providers' records made by a trial on this thread only (other threads keep logging)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(_TRIAL, "active", False)


_NOT_IN_TRIAL = _NotInTrial()


def _trial_maps(provider, snapshot: dict, now: datetime.datetime, tz) -> tuple:
    """Runs in the executor (under the job lock). The copy is made here, from the live provider, and only the copy is updated.
    The copy does not take the last attributes of the live provider along (the update sets new ones), the providers' warnings
    are dropped on this thread, and the interval warnings are not recorded: nothing the live provider keeps is changed. A
    failure raises (the check logs it once)."""
    for name, logger in list(logging.Logger.manager.loggerDict.items()):
        if name.startswith("custom_components.battmind.prices") and isinstance(logger, logging.Logger):
            if _NOT_IN_TRIAL not in logger.filters:
                logger.addFilter(_NOT_IN_TRIAL)
    _TRIAL.active = True
    try:
        with quiet_warnings():
            # the providers hold no locks and no Home Assistant objects: nothing is shared with the live copy
            memo = {id(provider.snapshot_attributes): {}}
            trial = copy.deepcopy(provider, memo)
            trial.update_prices(snapshot, now, tz)
            return (
                dict(trial.get_buy_prices()), dict(trial.get_buy_real_prices()),
                dict(trial.get_sell_prices()), dict(trial.get_sell_real_prices()),
            )
    finally:
        _TRIAL.active = False


class CoordinatorEvents:
    """Cron, hour end and price triggers, charge requests and settings changes."""

    def _register_triggers(self) -> None:
        interval = int(self.config["cron_interval"])
        self._unsubs.append(async_track_time_change(self.hass, self._handle_cron, minute=f"/{interval}", second=0))
        # a charge or a sale is planned for its price period (it starts and ends on it, e.g. a quarter): a period start the
        # interval misses (10, 20, ... with 15 minute prices) gets a run of its own, only when a price period does start then
        if missed := [minute for minute in PERIOD_STARTS if minute % interval]:
            self._unsubs.append(async_track_time_change(self.hass, self._handle_period_start, minute=missed, second=0))
        self._unsubs.append(async_track_time_change(self.hass, self._handle_hour_end, minute=59, second=0))
        # a flexible load of this battery changed: its section of the overview is written again (no calculation)
        self._unsubs.append(async_dispatcher_connect(
            self.hass, SIGNAL_FLEXIBLE_OVERVIEW.format(entry_id=self.entry.entry_id), self._flexible_overview_changed))
        self._unsubs.append(async_track_time_change(self.hass, self._handle_price_update, minute=2, second=0))
        self._register_price_entities()

    def _register_price_entities(self) -> None:
        """Read the prices again when a price entity of the configured providers changes (coordinator/price_trigger.py)."""
        provider = self.price_provider
        entity_ids = provider.price_entity_ids() if provider is not None else []
        self._price_trigger = PriceChangeTrigger(
            schedule_later=self._schedule_price_check,
            start_task=lambda coro: self.entry.async_create_background_task(
                self.hass, coro, name=f"battmind_{self.prefix}_price_change"),
            clock=self.hass.loop.time,
            usable=self._prices_usable,
            check=self._async_price_check,
            plan=self.async_request_charge,
            current_hour=lambda: reset_time_to_hour(self._local_now()),
        )
        self._unsubs.append(self._price_trigger.close)
        if entity_ids:
            self._unsubs.append(async_track_state_change_event(self.hass, entity_ids, self._price_entity_changed))
            # a change that came during the startup is checked too (the entities are judged as they are now)
            self._price_trigger.event()

    @callback
    def _schedule_price_check(self, seconds: float, action: Callable[[], None]) -> Callable[[], None]:
        @callback
        def fired(_now: datetime.datetime) -> None:
            action()

        return async_call_later(self.hass, seconds, fired)

    @callback
    def _price_entity_changed(self, event: Event) -> None:
        """A state tick alone (the current hour) schedules nothing: the prices are read from the attributes, and a tariff sensor from
        its state. An attribute change schedules a check, which stores and plans only when the prices changed (coordinator/price_trigger.py)."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        provider = self.price_provider
        tariff = provider is not None and provider.is_tariff_entity(event.data["entity_id"])
        if (not tariff and old_state is not None and old_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
                and old_state.attributes == new_state.attributes):
            return
        if self._price_trigger is not None:
            self._price_trigger.event()

    def _price_maps(self) -> tuple | None:
        """The combined prices the plan uses: buy, real buy, sell, real sell (copies, so a later read does not change them)."""
        provider = self.price_provider
        if provider is None:
            return None
        return (
            dict(provider.get_buy_prices()), dict(provider.get_buy_real_prices()),
            dict(provider.get_sell_prices()), dict(provider.get_sell_real_prices()),
        )

    def _prices_usable(self) -> bool:
        """The trigger's test (PriceChangeTrigger's usable): every price entity that gave prices at the last stored read has a state
        and no selected tariff is unknown. Asked when the check fires and again once it holds the job lock."""
        provider = self.price_provider
        return provider is not None and provider.usable(self.hass.states.get)

    async def _async_price_check(self) -> tuple[str, tuple | None]:
        """One check of the price entities, under the job lock: the snapshot is taken once, judged on a trial (a copy of the
        provider), and stored only when it changes the prices and loses no hour to come. The store uses the same snapshot, so
        nothing is stored that was not judged. The live provider, the engine's caches and the price history are untouched by a trial.
        Returns (outcome, the stored maps after the check): see PriceChangeTrigger."""
        provider = self.price_provider
        trigger = self._price_trigger
        if provider is None or trigger is None:
            return "failed", None
        async with self._job_lock:
            # the entities can change while the check waits for the lock: usable is asked again, so a tariff that went missing
            # meanwhile is not judged or stored (the same test as the trigger's, at the time of the snapshot)
            if not self._prices_usable():
                return "failed", None
            snapshot = provider.snapshot(self.hass.states.get)
            stored = self._price_maps()
            hour = reset_time_to_hour(self._local_now())
            # the same entities, stored prices, plan and hour as the last check: the same outcome. A change of the plan or of
            # the hour can change it (a snapshot that was worse may now be neither), so those are part of the key
            key = (snapshot, stored, trigger.planned, hour)
            if self._price_checked is not None and self._price_checked == key:
                return "same", stored
            try:
                trial = await self.hass.loop.run_in_executor(
                    self._executor,
                    partial(_trial_maps, provider, snapshot, self._local_now(), dt_util.get_default_time_zone()),
                )
            except RuntimeError:
                if not trigger.closed:
                    raise  # a failed trial is logged by the trigger (once)
                return "failed", None  # the executor is shut down by the unload: no trial, no store
            if trigger.closed:
                return "failed", None  # unloaded during the trial: nothing is stored
            outcome = trigger.judge(trial, stored)
            if outcome == "store":
                # the same snapshot as the trial: the job does not take a new one after the wait for the lock
                await self._async_run_job_locked(
                    "update_grid_prices", (), include_prices=True, include_forecast=False, publish=True, job_kwargs={},
                    price_snapshot=snapshot,
                )
                stored = self._price_maps()
            self._price_checked = (snapshot, stored, trigger.planned, hour)
            return outcome, stored

    @callback
    def _handle_cron(self, _now: datetime.datetime) -> None:
        self._read_prices_again_when_a_tariff_is_unknown()
        self.async_request_charge()

    _price_retries = 0
    # (snapshot, stored maps, planned maps, hour) of the last price change check: the same key again is not judged a second time
    _price_checked: tuple | None = None

    def _read_prices_again_when_a_tariff_is_unknown(self) -> None:
        """Without this the sell prices stay dropped until minute 2 of the next hour. A tariff sensor that stays unknown (disabled,
        gone) is read this few times an hour: the repair names it."""
        if self._price_retries >= PRICE_RETRIES_PER_HOUR:
            return
        try:
            provider = self.price_provider
            unknown = provider is not None and provider.has_unknown_tariff(self.hass.states.get) is True
        except Exception:  # noqa: BLE001
            return
        if unknown:
            self._price_retries += 1
            self._start_price_update()

    @callback
    def _handle_period_start(self, now: datetime.datetime) -> None:
        """A run at a minute the interval misses: only when a buy or a sell price period starts then (prices are local and
        naive; the forecast too, as the plan's sessions start on its periods as well). When that can not be read, it runs: a
        missed period start is worse than a run too many."""
        moment = now.replace(tzinfo=None, second=0, microsecond=0)
        try:
            provider = self.price_provider
            starts = provider is not None and (moment in provider.get_buy_prices() or moment in provider.get_sell_prices())
        except Exception:  # noqa: BLE001
            starts = True
        if starts:
            self.async_request_charge()

    @callback
    def _handle_hour_end(self, _now: datetime.datetime) -> None:
        self.entry.async_create_background_task(self.hass, self._async_hour_end(), name=f"battmind_{self.prefix}_hour_end")

    @callback
    def _handle_price_update(self, _now: datetime.datetime) -> None:
        self._price_retries = 0
        self._start_price_update()

    def _start_price_update(self) -> None:
        self.entry.async_create_background_task(
            self.hass, self.async_run_job("update_grid_prices", include_prices=True), name=f"battmind_{self.prefix}_prices"
        )

    async def _async_hour_end(self) -> None:
        timestamp = self._local_now().replace(minute=0, second=0, microsecond=0)
        delay = 2
        for attempt in range(1, 4):
            result = await self.async_run_job("hour_end", timestamp, include_forecast=True)
            if result.error is None:
                self.notice("history_failing", False)
                self.start_history_backfills()  # (only until the statistics have been read)
                return
            if attempt < 3:
                _LOGGER.warning("Hour end job failed (%s/3): %s. Retrying in %ss", attempt, result.error, delay)
                await asyncio.sleep(delay)
                delay *= 2
        self.notice("history_failing", True, error=str(result.error)[:300])
        persistent_notification.async_create(
            self.hass,
            f"Charging history failed with\nerror: {result.error}",
            title=f"BattMind ({self.prefix}) error",
            notification_id=f"{self.prefix}_charging_history_failed",
        )

    @callback
    def async_request_charge(self, force: bool = False) -> None:
        """Request a planning run. Requests while one is running are coalesced."""
        if not self.started or self._unloading:
            return
        if self._charge_task and not self._charge_task.done():
            self._charge_rerun = True
            self._charge_rerun_force = self._charge_rerun_force or force
            return
        self._charge_task = self.entry.async_create_background_task(
            self.hass, self._async_charge_loop(force), name=f"battmind_{self.prefix}_charge_if_needed"
        )

    async def _async_charge_loop(self, force: bool) -> None:
        while True:
            await self._async_charge_if_needed(force)
            if not self._charge_rerun:
                return
            force = self._charge_rerun_force
            self._charge_rerun = False
            self._charge_rerun_force = False

    async def _async_charge_if_needed(self, force: bool = False) -> None:
        await self.async_run_job("charge_if_needed", force, include_forecast=True)
        # a period of extra consumption whose end has passed is cleared (coordinator/extra_consumption.py)
        await self.async_expire_extra_consumption()
        await self.async_expire_grid_choices()

    @callback
    def async_set_setting(self, key: str, value: Any, initial: bool = False) -> None:
        old = self.settings.get(key)
        self.settings[key] = value
        if key == "holiday_mode" and not initial and old != value:
            # the period starts or ends at the time of the change (engine/holiday.py), not at the next plan
            self.hass.async_create_task(self.async_sync_holiday_mode(bool(value)))
        if initial or old == value or not self.started or self._unloading:  # (the unload has stopped the timer already)
            return
        if self._settings_debounce:
            self._settings_debounce()
        self._settings_debounce = async_call_later(self.hass, SETTINGS_DEBOUNCE_SECONDS, self._settings_changed)

    @callback
    def _settings_changed(self, _now) -> None:
        self._settings_debounce = None
        self.async_request_charge()

    @callback
    def set_charging_rule(self, text: str) -> None:
        """Progress text during startup (the engine sets the rule afterwards)."""
        self.data["current_charging_rule"] = format_charging_rule(text)
        async_dispatcher_send(self.hass, self.signal, "current_charging_rule")
