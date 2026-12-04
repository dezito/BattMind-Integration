"""The action last published on the action sensor, kept over restarts and reloads.

The inverter keeps running what it was last sent. When no calculation succeeds after a restart, this is how a forced mode
is still known and can be ended (engine/planning.py end_forced_action()). It only says what to end: it is never published
again. Without a stored one (the first start with the store, or an unreadable one) the recorder knows what the sensor
showed. Not part of the databases, the backup or the debug export.
"""
from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from ..const import DOMAIN, POWERWALL_ACTION_STATES

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
# state changes of the action sensor looked through for the newest real action: restarts leave unknown/unavailable rows
RECORDED_STATES = 20


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.action"


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, STORE_VERSION, store_key(entry_id), private=True, atomic_writes=True)


async def async_remove_action_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the store of a config entry that was removed."""
    await _store(hass, entry_id).async_remove()


async def async_recorded_action(hass: HomeAssistant, entry_id: str) -> str:
    """The newest real action of the action sensor in the recorder, "" without a recorder, a recorded one or an answer."""
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry_id}_powerwall_action")
    if not entity_id or "recorder" not in hass.config.components:
        return ""
    try:
        from homeassistant.components.recorder import get_instance, history

        states = await get_instance(hass).async_add_executor_job(
            history.get_last_state_changes, hass, RECORDED_STATES, entity_id
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not read the last battery action from the recorder")
        return ""
    for state in reversed(states.get(entity_id, [])):
        if state.state in POWERWALL_ACTION_STATES:
            return state.state
    return ""


class ActionStore:
    """The published action of one config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = _store(hass, entry_id)
        self._action = ""
        self._test = False

    @property
    def action(self) -> str:
        """The action that is stored, "" when none is."""
        return self._action

    @property
    def test(self) -> bool:
        """Whether the stored action was held by the test of the user's automation."""
        return self._test

    async def async_load(self) -> str | None:
        """The stored action, None without one or when the store can't be read or holds no known action."""
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not read the last published battery action")
            data = None
        action = data.get("action") if isinstance(data, dict) else None
        if not isinstance(action, str) or action not in POWERWALL_ACTION_STATES:
            self._action, self._test = "", False
            return None
        self._action, self._test = action, data.get("test") is True
        return action

    async def async_save(self, action: str, test: bool = False) -> None:
        """Store a published action at once, only when it or its mark changed. A failed write is logged and tried again."""
        if (action, test) == (self._action, self._test) or action not in POWERWALL_ACTION_STATES:
            return
        try:
            await self._store.async_save({"action": action, "test": test})
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not store the published battery action")
            return
        self._action, self._test = action, test
