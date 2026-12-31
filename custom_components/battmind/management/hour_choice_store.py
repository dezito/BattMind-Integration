"""The hours the user has chosen (action choose_hours, coordinator/grid_hours.py), kept over restarts and reloads.

A store of its own ({"hours": {UTC start of the hour: choice}}), so an older version never reads it. Not part of the backup: a choice
is for one hour. What can't be read is left out, and without a readable store there are no choices: the plan decides.
"""
from __future__ import annotations

import datetime
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ..const import DOMAIN
from ..utils.grid_hours import read_choices, write_choices

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.chosen_hours"


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, STORE_VERSION, store_key(entry_id), private=True, atomic_writes=True)


async def async_remove_hour_choices(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the store of a config entry that was removed."""
    await _store(hass, entry_id).async_remove()


async def async_load_hour_choices(hass: HomeAssistant, entry_id: str) -> dict[datetime.datetime, str]:
    """The stored choices, also those whose hour is over."""
    try:
        data = await _store(hass, entry_id).async_load()
    except Exception:  # noqa: BLE001 - a broken file must not stop the start
        _LOGGER.exception("Could not read the hours chosen for BattMind %s, starting without them", entry_id)
        return {}
    return read_choices(data.get("hours") if isinstance(data, dict) else None)


async def async_save_hour_choices(hass: HomeAssistant, entry_id: str, choices: dict[datetime.datetime, str]) -> None:
    await _store(hass, entry_id).async_save({"hours": write_choices(choices)})
