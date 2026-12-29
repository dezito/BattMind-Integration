"""battmind.hold_battery on the event loop: the job that holds or releases the battery, and the timer of the first expiry.

A request is answered by a job that publishes the held action at once (no planning run, engine/battery_hold.py). While a hold
is on, one timer runs the job again when the first hold ends, so an expired hold is released without waiting for the next
planning run. Nothing is kept over a restart: the holds are in the engine's memory.

The caller may be cancelled (a timeout of the calling automation): the job and the timer are shielded, so a publish or a
release is never lost by it. Times are aware UTC here; the engine converts them for what is shown.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any, Callable

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ..const import BATTERY_HOLD_ACTION
from ..engine import JobResult
from ..engine.battery_hold import hold_effect
from ..engine.planning import FORCED_ACTION_FAILURES

_LOGGER = logging.getLogger(__name__)

HOLD_EXPIRY_MARGIN_SECONDS = 1.0  # the timer runs just after the expiry, so the hold is over when it runs


class CoordinatorBatteryHold:
    """Answers battmind.hold_battery and keeps the timer of the first expiry."""

    def _init_battery_hold(self) -> None:
        self._hold_expiry_unsub: Callable[[], None] | None = None
        self._battery_hold_closed = False  # set when the entry unloads: no timer is started after it

    async def async_hold_battery(self, source: str, minutes: int) -> dict[str, Any]:
        """The answer of the service: {"held", "until", "reason"} (see engine/battery_hold.py)."""
        # shielded: a caller that is cancelled still gets its publish and its timer done
        return await asyncio.shield(self._async_hold_battery(source, minutes))

    async def _async_hold_battery(self, source: str, minutes: int) -> dict[str, Any]:
        not_running = {"held": False, "until": None, "reason": "not_running"}
        if not self.started or self.engine is None or self._battery_hold_closed:
            return not_running
        try:
            result = await self.async_run_job("battery_hold_set", source, minutes)
        except Exception:  # noqa: BLE001 - the answer says it; the caller's automation is not stopped by it
            _LOGGER.exception("The battery hold of %s could not be published", source)
            return not_running
        return self._battery_hold_answer(result, not_running)

    def _battery_hold_answer(self, result: JobResult, not_running: dict[str, Any]) -> dict[str, Any]:
        value = result.value
        if result.error is not None or not isinstance(value, dict):
            return not_running  # the holds of the timer stay as they are: the next calculation prunes them
        self._schedule_battery_hold_expiry(value["next_expiry"])
        return {key: value[key] for key in ("held", "until", "reason")}

    def battery_hold_closed(self) -> bool:
        """True once the entry unloads: no hold is taken any more."""
        return self._battery_hold_closed

    def battery_hold_status(self) -> dict[str, Any]:
        """What the holds are now, read without a job (the changing AI tools preview from it): the holds of the sources still
        running (aware UTC expiries), whether the calculation keeps failing, whether the automation test holds the action, the
        action the plan has now, and what a hold would do to it (hold_reason_now None: the battery would not discharge)."""
        engine = self.engine  # the holds, the failures and the test are the engine's (engine/battery_hold.py)
        if engine is None:
            return {"holds": {}, "failing": False, "automation_test": False, "action": "", "hold_reason_now": "not_running",
                    "published_if_held": "", "hold_unsupported": False}
        now = dt_util.utcnow()  # the expiry is compared with the clock, as the caller reads it
        action = engine.last_powerwall_action or ""
        published, reason = (hold_effect(action, engine.unsupported_actions(), engine._plan_old_energy)
                             if action else (action, "not_running"))
        return {
            "holds": {source: until for source, until in engine._source_holds.items() if until > now},
            "failing": engine.error_count >= FORCED_ACTION_FAILURES,
            "automation_test": engine._automation_hold is not None,
            "action": action,
            "hold_reason_now": reason,
            "published_if_held": published,
            "hold_unsupported": BATTERY_HOLD_ACTION in engine.unsupported_actions(),  # the hold can not be taken at all
        }

    @callback
    def _schedule_battery_hold_expiry(self, when: datetime.datetime | None) -> None:
        """One timer for the first expiry still to come (None: no hold is on). Never after the entry unloads."""
        self._cancel_battery_hold_expiry()
        if when is None or self._battery_hold_closed:
            return
        delay = max((when - dt_util.utcnow()).total_seconds(), 0.0) + HOLD_EXPIRY_MARGIN_SECONDS
        self._hold_expiry_unsub = async_call_later(self.hass, delay, self._async_battery_hold_expired)

    @callback
    def _cancel_battery_hold_expiry(self) -> None:
        if self._hold_expiry_unsub is not None:
            self._hold_expiry_unsub()
            self._hold_expiry_unsub = None

    @callback
    def _close_battery_hold(self) -> None:
        """The entry unloads: no timer is left, and a request that is still running starts none."""
        self._battery_hold_closed = True
        self._cancel_battery_hold_expiry()

    async def _async_battery_hold_expired(self, _now: datetime.datetime) -> None:
        """A hold ran out: publish what is left of the holds, and time the next expiry."""
        self._cancel_battery_hold_expiry()  # (the timer that ran is done; a call of this in a test leaves none behind)
        if not self.started or self.engine is None or self._battery_hold_closed:
            return
        try:
            result = await asyncio.shield(self.async_run_job("battery_hold_refresh"))
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The end of a battery hold could not be published")
            return
        if result.error is None and isinstance(result.value, dict):
            self._schedule_battery_hold_expiry(result.value["next_expiry"])
