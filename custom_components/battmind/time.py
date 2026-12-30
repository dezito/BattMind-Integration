"""BattMind times of day: when the battery level target has to be reached (engine/level_target.py).

The setting is kept as "HH:MM", local time.
"""
from __future__ import annotations

import datetime as dt

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import TIME_SETTINGS
from .coordinator import BattMindCoordinator
from .engine.level_target import parse_clock
from .entity import BattMindEntity

# the entities change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: BattMindCoordinator = entry.runtime_data
    async_add_entities(BattMindTime(coordinator, key) for key in TIME_SETTINGS)


class BattMindTime(BattMindEntity, TimeEntity, RestoreEntity):
    """A time of day planner setting stored in the coordinator."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BattMindCoordinator, key: str) -> None:
        super().__init__(coordinator, "time", key)
        self._default = TIME_SETTINGS[key]["default"]

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        clock = None
        if (last := await self.async_get_restored_state()) is not None:
            clock = parse_clock(last.state)
        self.coordinator.async_set_setting(self._key, clock.strftime("%H:%M") if clock else self._default, initial=True)

    @property
    def native_value(self) -> dt.time | None:
        return parse_clock(self.coordinator.settings.get(self._key, self._default))

    async def async_set_value(self, value: dt.time) -> None:
        # to the minute: the plan works in minutes, and "07:00:30" would be read as 07:00
        self.coordinator.async_set_setting(self._key, value.strftime("%H:%M"))
        self.async_write_ha_state()
