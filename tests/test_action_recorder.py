"""The last battery action read from a real recorder (management/action_store.py async_recorded_action)."""
from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.action_store import async_recorded_action


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    """Replaces the conftest fixture: it sets up hass before the recorder, which the recorder fixture refuses. Nothing here
    loads the custom integration."""
    yield


async def test_the_last_action_is_read_from_the_recorder(recorder_mock, hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    assert await async_recorded_action(hass, entry.entry_id) == ""  # no sensor yet
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_powerwall_action", suggested_object_id="renamed_action", config_entry=entry
    )
    assert await async_recorded_action(hass, entry.entry_id) == ""  # never recorded
    for state in ("discharge_allowed", "grid_charging", "unknown", "unavailable"):
        hass.states.async_set("sensor.renamed_action", state)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    assert await async_recorded_action(hass, entry.entry_id) == "grid_charging"
