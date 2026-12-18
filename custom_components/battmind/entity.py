"""Base entity for BattMind."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

if TYPE_CHECKING:  # annotations only: Undefined is new in Home Assistant 2026.12 (UndefinedType is deprecated)
    from homeassistant.helpers.typing import Undefined

from .const import DOMAIN, MANUFACTURER
from .coordinator import BattMindCoordinator
from .coordinator.flexible import BattMindFlexibleLoad

# Platform -> helper domain used by the PyScript version (values are migrated once)
LEGACY_DOMAINS = {
    "switch": "input_boolean",
    "number": "input_number",
    "select": "input_select",
    "text": "input_text",
    "sensor": "input_number",
}


def remove_entity(hass, platform: str, coordinator: BattMindCoordinator, key: str) -> None:
    """Take an entity of this entry out of the entity registry (an optional entity whose option was cleared)."""
    remove_entry_entity(hass, platform, coordinator.entry.entry_id, key)


def remove_entry_entity(hass, platform: str, entry_id: str, key: str) -> None:
    """The same for an entry that is not a battery (a flexible load): its entity is taken out, never left as a restored one."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{entry_id}_{key}")
    if entity_id:
        registry.async_remove(entity_id)


class BattMindEntity(Entity):
    """Common BattMind entity."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: BattMindCoordinator, platform: str, key: str) -> None:
        self.coordinator = coordinator
        self._key = key
        self._platform_domain = platform
        prefix = coordinator.prefix
        self.entity_id = f"{platform}.{prefix}_{key}"
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        # name from translations/<language>.json of the entry's language (see name) and icon from
        # icons.json (entity.<platform>.<key>)
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name="BattMind" if prefix == "battmind" else f"BattMind ({prefix})",
            manufacturer=MANUFACTURER,
            model="BattMind",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def name(self) -> str | Undefined | None:
        """Name in the language chosen for the entry, HA's translation_key uses its own UI language."""
        name = self.coordinator.entity_names.get(f"{self._platform_domain}.{self._key}")
        if name is None:
            return super().name
        try:
            return name.format(**self.translation_placeholders)
        except (KeyError, IndexError, ValueError):
            return name

    def legacy_state(self) -> State | None:
        """State of the matching PyScript helper (input_boolean.battmind_x, ...)."""
        domain = LEGACY_DOMAINS.get(self._platform_domain)
        legacy_prefix = self.coordinator.legacy_prefix
        if domain is None or legacy_prefix is None:
            return None
        state = self.hass.states.get(f"{domain}.{legacy_prefix}_{self._key}")
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        return state

    async def async_get_restored_state(self) -> State | None:
        """The value of an imported backup (management/backup.py) before the entity's own last state."""
        if (value := self.coordinator.restore_settings.get(f"{self._platform_domain}.{self._key}")) is not None:
            return State(self.entity_id, value)
        return await self.async_get_last_state()  # type: ignore[attr-defined]


class BattMindFlexibleEntity(Entity):
    """An entity of a flexible load entry (coordinator/flexible.py): on the load's own device, named from the translations,
    written only when what it shows changed."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, load: BattMindFlexibleLoad, platform: str, key: str) -> None:
        self.load = load
        self._key = key
        self._shown: tuple[Any, ...] | None = None
        self._attr_translation_key = f"flexible_{key}"
        self._attr_unique_id = f"{load.entry.entry_id}_{key}"
        self.entity_id = f"{platform}.{load.prefix}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, load.entry.entry_id)},
            name=load.entry.title,
            manufacturer=MANUFACTURER,
            model="BattMind flexible load",
            entry_type=DeviceEntryType.SERVICE,
        )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+): nothing set up in
        async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    def _what_is_shown(self) -> tuple[Any, ...]:
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._shown = self._what_is_shown()  # the first state is written on adding
        self.async_on_remove(async_dispatcher_connect(self.hass, self.load.signal, self._update))

    @callback
    def _update(self) -> None:
        shown = self._what_is_shown()
        if shown == self._shown:
            return
        self._shown = shown
        self.async_write_ha_state()


class BattMindUpdatingEntity(BattMindEntity):
    """Entity that writes its state when the coordinator publishes its key."""

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, self.coordinator.signal, self._handle_update))

    @callback
    def _handle_update(self, key: Any) -> None:
        if key == self._key:
            self.async_write_ha_state()
