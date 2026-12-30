"""Holiday mode (engine/holiday.py): the switch holiday_mode opens and closes the period the engine keeps.

The switch is read by the engine at every job, so the period is opened or closed by a job as soon as the switch changes (the
time of the change is the start or the end of the period). Never raises: the periods are updated again at every hour end."""
from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)


class CoordinatorHoliday:
    """The holiday periods, kept in step with the switch."""

    async def async_sync_holiday_mode(self, switch_on: bool) -> None:
        """Open or close the period at the time of the switch change (a job: it runs in the worker thread)."""
        if not self.started:
            return
        try:
            await self.async_run_job("sync_holiday_mode", switch_on)
        except Exception:  # noqa: BLE001 - the hour end updates the periods again
            _LOGGER.exception("The holiday periods could not be updated")
