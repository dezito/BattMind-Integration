"""The sidebar dashboard: editing, resetting and its icon."""
from __future__ import annotations

import yaml

from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from .conftest import MOCK_OPTIONS, PREFIX, async_unload_and_join, set_source_states


async def test_sidebar_dashboard_can_be_edited_and_reset(
    hass: HomeAssistant, hass_ws_client, mock_entry: MockConfigEntry, tmp_path
) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = MockConfigEntry(domain=mock_entry.domain, title=mock_entry.title, data=dict(mock_entry.data), options={**MOCK_OPTIONS, "dashboard": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    client = await hass_ws_client(hass)

    async def command(message: dict) -> dict:
        await client.send_json_auto_id({"url_path": f"{PREFIX}-dashboard", **message})
        response = await client.receive_json()
        assert response["success"], response
        return response["result"]

    generated = await command({"type": "lovelace/config"})
    assert generated["views"]
    # storage mode: the frontend offers the edit UI and the raw configuration editor
    assert hass.data["frontend_panels"][f"{PREFIX}-dashboard"].config == {"mode": "storage"}

    await command({"type": "lovelace/config/save", "config": {"views": [{"title": "Mine"}]}})
    assert await command({"type": "lovelace/config"}) == {"views": [{"title": "Mine"}]}

    # the generated what-if view has no custom card, only entities and standard cards
    assert "custom:battmind-what-if" not in yaml.safe_dump(generated)
    custom = {"views": [{"title": "Mine", "cards": [{"type": "markdown", "content": "My own card"}]}]}
    await command({"type": "lovelace/config/save", "config": custom})
    restored = await command({"type": "lovelace/config"})
    assert restored == custom

    # a saved dashboard with the removed custom what-if card gets the generated What-if view instead of that view
    legacy = {"views": [
        {"title": "Mine", "cards": [{"type": "markdown", "content": "My own card"}]},
        {"title": "Old what-if", "cards": [{"type": "custom:battmind-what-if", "config_entry_id": entry.entry_id, "labels": {}}]},
    ]}
    await command({"type": "lovelace/config/save", "config": legacy})
    migrated = await command({"type": "lovelace/config"})
    assert migrated["views"][0] == legacy["views"][0]
    assert migrated["views"][1]["path"] == "what-if" and "custom:battmind-what-if" not in yaml.safe_dump(migrated)
    await command({"type": "lovelace/config/save", "config": custom})

    # the edits survive a reload, the generated dashboard is not shown over them
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await command({"type": "lovelace/config"}) == restored

    await hass.services.async_call("button", "press", {"entity_id": f"button.{PREFIX}_reset_dashboard"}, blocking=True)
    assert await command({"type": "lovelace/config"}) == generated
    await async_unload_and_join(hass, entry)


async def test_sidebar_icon_follows_the_dashboard_icon_option(hass: HomeAssistant, mock_entry: MockConfigEntry, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = MockConfigEntry(domain=mock_entry.domain, title=mock_entry.title, data=dict(mock_entry.data), options={**MOCK_OPTIONS, "dashboard": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    # no choice yet: the default icon
    assert hass.data["frontend_panels"][f"{PREFIX}-dashboard"].sidebar_icon == "mdi:home-battery"

    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard_icon": "mdi:solar-power"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data["frontend_panels"][f"{PREFIX}-dashboard"].sidebar_icon == "mdi:solar-power"
    assert hass.data[LOVELACE_DATA].dashboards[f"{PREFIX}-dashboard"].config["icon"] == "mdi:solar-power"

    # a stored value that is not an icon name falls back to the default instead of breaking the sidebar
    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard_icon": "not an icon"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data["frontend_panels"][f"{PREFIX}-dashboard"].sidebar_icon == "mdi:home-battery"
    await async_unload_and_join(hass, entry)
