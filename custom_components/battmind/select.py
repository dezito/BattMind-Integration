"""BattMind select settings (replaces input_select.<prefix>_forecast_type)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import SELECT_SETTINGS, WHAT_IF_OVERRIDE_CURRENT, WHAT_IF_RULE_OPTIONS, WHAT_IF_RULE_SELECTS
from .coordinator import BattMindCoordinator
from .entity import BattMindEntity, BattMindUpdatingEntity

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: BattMindCoordinator = entry.runtime_data
    async_add_entities(BattMindSelect(coordinator, key, info) for key, info in SELECT_SETTINGS.items())
    async_add_entities(BattMindWhatIfRuleSelect(coordinator, key) for key in WHAT_IF_RULE_SELECTS)


class BattMindSelect(BattMindEntity, SelectEntity, RestoreEntity):
    """A select planner setting stored in the coordinator."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BattMindCoordinator, key: str, info: dict[str, Any]) -> None:
        super().__init__(coordinator, "select", key)
        self._attr_options = list(info["options"])
        self._default = info["default"]

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        value = self._default
        if (last := await self.async_get_restored_state()) is not None and last.state in self.options:
            value = last.state
        elif (legacy := self.legacy_state()) is not None and legacy.state in self.options:
            value = legacy.state
        self.coordinator.async_set_setting(self._key, value, initial=True)

    @property
    def current_option(self) -> str | None:
        return self.coordinator.settings.get(self._key, self._default)

    async def async_select_option(self, option: str) -> None:
        self.coordinator.async_set_setting(self._key, option)
        self.async_write_ha_state()


class BattMindWhatIfRuleSelect(BattMindUpdatingEntity, SelectEntity, RestoreEntity):
    """The scenario's value of a rule switch: current (not changed), on or off. Only feeds a simulation."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(WHAT_IF_RULE_OPTIONS)

    def __init__(self, coordinator: BattMindCoordinator, key: str) -> None:
        super().__init__(coordinator, "select", key)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        value = WHAT_IF_OVERRIDE_CURRENT
        if (last := await self.async_get_last_state()) is not None and last.state in self.options:
            value = last.state
        self.coordinator.async_set_what_if_input(self._key, value)

    @property
    def current_option(self) -> str:
        return self.coordinator.what_if_inputs.get(self._key, WHAT_IF_OVERRIDE_CURRENT)

    async def async_select_option(self, option: str) -> None:
        self.coordinator.async_set_what_if_input(self._key, option)
        self.async_write_ha_state()
