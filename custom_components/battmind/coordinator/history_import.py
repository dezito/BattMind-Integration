"""The import of hours into the charging history (management/history_files.py), stored before anything of it is shown.

Home Assistant's Store logs a file it can't write and goes on as if it was saved, so the imported hours are read back. When they are not
there the import is taken back: the engine, the file and the sensors are as they were, and the caller is told.

The unload of the entry closes the history first (async_close_history()). It waits HISTORY_UNLOAD_SECONDS for an export or import that is
going on, and then stops it, so a job that hangs in the worker thread never holds a reload. What that does to an import:
- before its hours are being saved (reading, waiting for the thread, the job itself): nothing is saved, not even when the thread finishes later;
- while they are being saved: it is waited for without a limit, as the new start reads the same file, and the import is told as what it became;
- while it is taken back: the file from before is already back, and the engine's copy ends with the unload.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from ..const import DOMAIN
from ..engine import JobResult, Snapshot
from ..engine.history.imported import DB_KEY
from ..management.history_files import history_lock

_LOGGER = logging.getLogger(__name__)

HISTORY_UNLOAD_SECONDS = 30.0  # an import takes a few seconds; only a job that hangs, or a very long plan before it, takes longer


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders)


class CoordinatorHistoryImport:
    """Adds the rows of a checked file and stores them, or changes nothing."""

    def _init_history_import(self) -> None:
        self.unloaded = False  # no export or import of the history is started or saved any more
        self.history_tasks: set[asyncio.Task] = set()  # the exports and imports going on (management/history_files.py)
        self._history_saving = asyncio.Lock()  # held while an import writes the databases

    async def async_close_history(self) -> None:
        """The unload or the removal of the entry: when this returns no import writes a database, now or later."""
        lock = history_lock(self.hass, self.entry.entry_id)
        try:
            async with asyncio.timeout(HISTORY_UNLOAD_SECONDS):
                await lock.acquire()
        except TimeoutError:
            self.unloaded = True
            async with self._history_saving:
                pass
            for task in self.history_tasks:
                task.cancel()
            _LOGGER.warning("BattMind %s is unloaded although an export or import of its history did not end", self.prefix)
        else:
            self.unloaded = True
            lock.release()

    async def async_import_history(self, rows: list) -> dict[str, Any]:
        """Add the rows: what import_history() of the engine says about them. Raises when it failed or could not be stored."""
        async with self._job_lock:  # no other job sees hours that may be taken back
            before = self.engine.imported_history()
            saving = False

            async def store(result: JobResult, snapshot: Snapshot) -> None:
                nonlocal saving
                if self.unloaded:
                    raise _error("history_reloading")  # the databases belong to the new start, or are deleted
                if result.error:
                    raise _error("action_failed", error=str(result.error)) from result.error
                if "analysis" not in result.db_saves:
                    return  # nothing was added
                await self._history_saving.acquire()  # (free: _job_lock is held; kept until the rest is saved by the publishing)
                saving = True
                try:
                    stored = await self.storage.async_save_checked("analysis", result.db_saves.pop("analysis"), DB_KEY)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("The imported history of BattMind %s could not be saved", self.prefix)
                    stored = False
                if not stored:
                    self._history_saving.release()
                    saving = False
                    await self._async_take_import_back(before, snapshot)
                    raise _error("history_not_stored")

            try:
                result = await self._async_run_job_locked(
                    "import_history", (), include_prices=False, include_forecast=False, publish=True,
                    job_kwargs={"rows": rows, "write": True}, before_publish=store,
                )
            finally:
                if saving:
                    self._history_saving.release()
        return result.value

    async def _async_take_import_back(self, before: dict, snapshot: Snapshot) -> None:
        _LOGGER.error("The import of history into BattMind %s was taken back: it could not be saved", self.prefix)
        undone = await self._async_in_worker(snapshot, self.engine.restore_imported_history, before)
        if self.unloaded:
            return  # the file from before is back already
        async with self._history_saving:
            for name, encoded in undone.db_saves.items():
                try:
                    await self.storage.async_save(name, encoded)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error("Could not save BattMind database %s: %s", name, err)
