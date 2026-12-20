"""Triggers, charge requests and settings changes."""
from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_change

from ..const.flexible import SIGNAL_FLEXIBLE_OVERVIEW
from ..utils.formatting import format_charging_rule
from .constants import SETTINGS_DEBOUNCE_SECONDS

_LOGGER = logging.getLogger(__name__)

# the minutes a price period can start on: every price interval of the providers (60, 30, 20, 15, 10 or 5 minutes, and a common
# grid of them) starts on a whole 5 minutes
PERIOD_STARTS = tuple(range(0, 60, 5))
# a tariff sensor that gave no number when the prices were read (starting up, or just updating) drops the sell prices that need it:
# they are read again at the next runs, this many times before the next full read at minute 2
PRICE_RETRIES_PER_HOUR = 3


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

    @callback
    def _handle_cron(self, _now: datetime.datetime) -> None:
        self._read_prices_again_when_a_tariff_is_unknown()
        self.async_request_charge()

    _price_retries = 0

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
        if not self.started:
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

    @callback
    def async_set_setting(self, key: str, value: Any, initial: bool = False) -> None:
        old = self.settings.get(key)
        self.settings[key] = value
        if initial or old == value or not self.started:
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
