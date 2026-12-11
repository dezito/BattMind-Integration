"""BattMind dates and times: the start and end of a period of extra consumption (engine/extra_consumption.py).

The settings hold naive local datetimes (None = not set), like the plan's hours.
"""
from __future__ import annotations

import datetime as dt

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import EXTRA_CONSUMPTION_DATETIMES
from .coordinator import BattMindCoordinator
from .entity import BattMindUpdatingEntity

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


def parse_local(value) -> dt.datetime | None:
    """A state (ISO with a time zone) -> naive local datetime, None when it is not a time."""
    parsed = dt_util.parse_datetime(str(value)) if value is not None else None
    if parsed is None:
        return None
    if parsed.tzinfo is not None:
        parsed = dt_util.as_local(parsed).replace(tzinfo=None)
    return parsed.replace(microsecond=0)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: BattMindCoordinator = entry.runtime_data
    async_add_entities(BattMindDateTime(coordinator, key) for key in EXTRA_CONSUMPTION_DATETIMES)


class BattMindDateTime(BattMindUpdatingEntity, DateTimeEntity, RestoreEntity):
    """A date and time stored in the coordinator; the coordinator sets it too (a period that is filled in or ends)."""

    def __init__(self, coordinator: BattMindCoordinator, key: str) -> None:
        super().__init__(coordinator, "datetime", key)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        value = None
        if (last := await self.async_get_last_state()) is not None and last.state not in ("unknown", "unavailable"):
            value = parse_local(last.state)
        self.coordinator.async_set_setting(self._key, value, initial=True)

    @property
    def native_value(self) -> dt.datetime | None:
        value = self.coordinator.settings.get(self._key)
        if isinstance(value, dt.datetime):
            return value.replace(tzinfo=dt_util.get_default_time_zone())
        return None

    async def async_set_value(self, value: dt.datetime) -> None:
        self.coordinator.async_set_extra_consumption(self._key, dt_util.as_local(value).replace(tzinfo=None, microsecond=0))
        self.async_write_ha_state()
