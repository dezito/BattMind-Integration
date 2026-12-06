"""A new entity_id from the entity registry is applied in place (Home Assistant 2026.11+), not by removing and adding
the entity again: every entity class that defines async_added_to_hass also defines async_entity_id_changed."""
from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity as ha_entity
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from pytest_homeassistant.common import MockConfigEntry

import custom_components.battmind as package
from custom_components.battmind.const import DOMAIN
from custom_components.battmind.switch import SWITCH_SETTINGS, BattMindSwitch


def _entity_classes() -> list[type[Entity]]:
    """Every entity class defined in the integration (all modules are imported, so a new one is never missed)."""
    classes: dict[str, type[Entity]] = {}
    for info in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
        module = importlib.import_module(info.name)
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, Entity) and cls.__module__ == module.__name__:
                classes[f"{cls.__module__}.{cls.__qualname__}"] = cls
    return list(classes.values())


def test_every_entity_class_changes_its_entity_id_in_place() -> None:
    requires_readd = getattr(ha_entity, "_entity_class_requires_readd", None)
    if requires_readd is None:
        pytest.skip("this Home Assistant has no remove-and-add fallback for an entity_id change (removed in 2027.11)")
    classes = _entity_classes()
    assert BattMindSwitch in classes
    assert [cls.__qualname__ for cls in classes if requires_readd(cls)] == []


async def test_renamed_setting_keeps_its_entity_and_value(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = loaded_entry.runtime_data
    registry = er.async_get(hass)
    key, info = next(iter(SWITCH_SETTINGS.items()))
    old = registry.async_get_entity_id("switch", DOMAIN, f"{loaded_entry.entry_id}_{key}")
    assert old is not None
    value = not info["default"]
    await hass.services.async_call("switch", "turn_on" if value else "turn_off", {"entity_id": old}, blocking=True)
    assert coordinator.settings[key] is value

    added: list[str] = []
    original = BattMindSwitch.async_added_to_hass

    async def counting(self: BattMindSwitch) -> None:
        added.append(self.entity_id)
        await original(self)

    monkeypatch.setattr(BattMindSwitch, "async_added_to_hass", counting)
    new = "switch.renamed_setting"
    registry.async_update_entity(old, new_entity_id=new)
    await hass.async_block_till_done()

    assert hass.states.get(old) is None
    assert hass.states.get(new).state == ("on" if value else "off")
    assert added == []  # changed in place: not added again, so nothing is restored a second time
    assert coordinator.settings[key] is value

    # the entity still works under its new entity_id
    await hass.services.async_call("switch", "turn_off" if value else "turn_on", {"entity_id": new}, blocking=True)
    assert coordinator.settings[key] is not value
    assert hass.states.get(new).state == ("off" if value else "on")
