"""The stored run state of a flexible load."""
from __future__ import annotations

import datetime
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ...const import DOMAIN
from ...utils.flexible import window_instance
from .common import PAUSE_OFF, PAUSE_RESTORED, _UTC, _finite, _utcnow

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
# a block that was running when Home Assistant stopped goes on after a restart only when it was saved at most this long ago
RESTORE_MAX_GAP = datetime.timedelta(minutes=10)
# while a block runs its counters are written at least this often, in seconds (a start, a stop and a new window at once)
SAVE_DELAY = 60


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.flexible"


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, STORE_VERSION, store_key(entry_id), private=True, atomic_writes=True)


async def async_remove_flexible_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the store of a flexible load entry that was removed."""
    await _store(hass, entry_id).async_remove()


def _parse_utc(value: Any) -> datetime.datetime | None:
    moment = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if moment is None or moment.tzinfo is None:
        return None
    return moment.astimezone(_UTC)


class FlexibleLoadStorage:
    """Writes the run state of a flexible load and restores it after a restart."""

    # ------------------------------------------------------------------ #
    # Store
    # ------------------------------------------------------------------ #

    @callback
    def _data(self) -> dict[str, Any]:
        """What is stored (UTC times); the run time is counted up to now first."""
        now = _utcnow()
        self._account(now)
        running = self.running and self.running_since is not None
        return {
            **({} if self.fuse is None else {"fuse": {**self.fuse.data(), "on": self.is_on(now)}}),
            "window_start": None if self._real_start is None else self._real_start.isoformat(),
            "done_seconds": round(self.done_seconds, 1),
            "starts_used": self.starts_used,
            "planning": self.planning,
            "running_since": self.running_since.isoformat() if running else None,
            "block_counted": self._block_counted if running else None,
            # a held block (see the module): why, and until when the hold lasts (a restart never makes it longer)
            "paused": self._pause_kind if running and self.paused else None,
            "hold_until": None if not running or self._hold_until is None else self._hold_until.isoformat(),
            "saved_at": now.isoformat(),
        }

    @callback
    def _save(self, at_once: bool) -> None:
        """Write a start, a stop or a new window at once; while a block runs, at most SAVE_DELAY later in any case (so a
        restart finds saved_at at most about that old: a delayed write that every event pushed back would not be)."""
        if at_once:
            self.entry.async_create_task(self.hass, self._async_save_now(), f"battmind_{self.prefix}_flexible_save")
        if self.running and self._save_unsub is None and not self._stopped:
            self._save_unsub = async_call_later(self.hass, SAVE_DELAY, self._save_due)

    @callback
    def _save_due(self, _now: datetime.datetime) -> None:
        self._save_unsub = None
        if self._stopped:
            return
        self.entry.async_create_task(self.hass, self._async_save_now(), f"battmind_{self.prefix}_flexible_save")
        self._save(False)  # again in SAVE_DELAY while the block runs

    @callback
    def _cancel_save_timer(self) -> None:
        if self._save_unsub is not None:
            self._save_unsub()
            self._save_unsub = None

    async def _async_save_now(self) -> None:
        try:
            if self.settings is None:
                # invalid settings: nothing is planned and no run state is written (the stored counters are kept for when they are
                # fixed), but the planning switch is written: it must survive a restart
                stored = await self._store.async_load()
                data = dict(stored) if isinstance(stored, dict) else {}
                data["planning"] = self.planning
                await self._store.async_save(data)
                return
            await self._store.async_save(self._data())
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not store the run time of %s", self.entry.entry_id)

    async def _restore(self, now: datetime.datetime) -> None:
        """The counters of the window instance going on now; a running block only after a short gap (see the module)."""
        self._last = now
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not read the stored run time of %s", self.entry.entry_id)
            data = None
        if not isinstance(data, dict):
            return
        self.planning = data.get("planning") is not False  # a store from before the switch: on
        if self.settings is None:
            return
        start, end = window_instance(now, self.settings.window_start, self.settings.window_end, self.tz)
        if self.fuse is not None:
            self.fuse.restore(data.get("fuse"), _parse_utc(data.get("window_start")) == self._utc(start), now)
        if _parse_utc(data.get("window_start")) != self._utc(start):
            return  # another window instance: its run time does not count for this one
        self._set_window(start, end)
        self.done_seconds = max(_finite(data.get("done_seconds")) or 0.0, 0.0)
        starts = data.get("starts_used")
        self.starts_used = starts if isinstance(starts, int) and not isinstance(starts, bool) and starts > 0 else 0
        since, saved_at = _parse_utc(data.get("running_since")), _parse_utc(data.get("saved_at"))
        # a block is restored only while planning is on: a paused load never runs (run_now stays off, status paused)
        if self.planning and since is not None and saved_at is not None and since <= saved_at and datetime.timedelta(0) <= now - saved_at <= RESTORE_MAX_GAP:
            # the block goes on (the min run time still holds); the gap is not counted as run time. It is held, its time not
            # counted, until it is seen running (the first plan, or the running entity once it is known again), and until a
            # plan is made (the battery may still be loading) at most for what is left of the restore gap or of a hold that
            # was going on when it was saved
            self.running = True
            self.running_since = since
            stored_fuse = data.get("fuse")
            self._run_now = isinstance(stored_fuse, dict) and stored_fuse.get("on") is True
            counted = data.get("block_counted")
            self._block_counted = counted if isinstance(counted, bool) else False  # unknown: counted again (never a start too few)
            self.paused = True
            self._pause_kind = PAUSE_OFF if data.get("paused") == PAUSE_OFF else PAUSE_RESTORED
            hold_until = saved_at + RESTORE_MAX_GAP
            stored_hold = _parse_utc(data.get("hold_until"))
            self._hold_until = hold_until if stored_hold is None else min(hold_until, stored_hold)
        elif not self.planning and since is not None:
            # a paused load runs nothing: the block stored when it was saved is over (its time is in done_seconds), so it is written off
            await self._async_save_now()
        # else: a block that was running ended when it was saved (its time up to then is in done_seconds)
