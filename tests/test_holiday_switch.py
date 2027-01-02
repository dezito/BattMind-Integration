"""The holiday switch itself: turning it on and off stores the period in the saved analysis database."""

from __future__ import annotations

import datetime
import json

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import mock_restore_cache

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.coordinator.statistics import CoordinatorStatistics
from custom_components.battmind.utils.codec import decode, encode

from .conftest import PREFIX, async_join_workers, async_unload_and_join, set_source_states

SWITCH = f"switch.{PREFIX}_holiday_mode"


async def _set_switch(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call("switch", service, {"entity_id": SWITCH}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _stored_periods(loaded_entry) -> list[dict]:
    """The periods as the store holds them (the saved database, not the memory of the engine)."""
    raw = await loaded_entry.runtime_data.storage.async_load_raw()
    return decode(raw["analysis"]).get("holiday", [])


async def test_the_switch_stores_the_period_when_it_is_turned_on_and_off(hass: HomeAssistant, loaded_entry, freezer: FrozenDateTimeFactory) -> None:
    """Off by default. On stores one open period; off, two hours later, closes it at that time and keeps it in the store."""
    assert hass.states.get(SWITCH).state == "off"
    assert await _stored_periods(loaded_entry) == []

    on_at = dt_util.now().replace(microsecond=0)
    freezer.move_to(on_at)
    await _set_switch(hass, "turn_on")
    assert hass.states.get(SWITCH).state == "on"
    stored = await _stored_periods(loaded_entry)
    assert stored == [{"start": on_at.replace(tzinfo=None), "end": None}]

    off_at = on_at + datetime.timedelta(hours=2)
    freezer.move_to(off_at)
    await _set_switch(hass, "turn_off")
    assert hass.states.get(SWITCH).state == "off"
    stored = await _stored_periods(loaded_entry)
    assert stored == [{"start": on_at.replace(tzinfo=None), "end": off_at.replace(tzinfo=None)}]


@pytest.mark.parametrize("switch", ["on", "off"])
async def test_the_period_is_synced_before_the_startup_backfill(hass: HomeAssistant, mock_entry, hass_storage, monkeypatch, switch: str) -> None:
    """The switch may have been on since before a restart or a restore whose database has no open period: the backfill must
    already know the period, or it writes the holiday hours as normal use. A switch that went off has ended it."""
    start = dt_util.now().replace(tzinfo=None, minute=0, second=0, microsecond=0) - datetime.timedelta(days=2)
    if switch == "off":
        key = f"{DOMAIN}.{mock_entry.entry_id}.analysis"
        hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": encode({"holiday": [{"start": start, "end": None}]})}
    seen = []

    async def backfill(self) -> None:
        seen.append(self.engine.holiday_periods())

    monkeypatch.setattr(CoordinatorStatistics, "_async_power_values_backfill", backfill)
    mock_restore_cache(hass, [State(SWITCH, switch)])
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(seen) == 1 and len(seen[0]) == 1
    assert (seen[0][0][1] is None) is (switch == "on")
    await async_unload_and_join(hass, mock_entry)


@pytest.mark.parametrize("now_on", [True, False], ids=["on now", "off now"])
async def test_a_restore_leaves_the_holiday_switch_as_it_is(hass: HomeAssistant, loaded_entry, tmp_path, now_on: bool) -> None:
    """A new backup does not hold the switch, and one written before that is not read: the switch says how things are now."""
    hass.config.config_dir = str(tmp_path)
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    file = response["files"][PREFIX]
    backup = json.loads((tmp_path / file).read_text(encoding="utf-8"))
    assert "switch.cheapest_hour_fill_up" in backup["settings"] and "switch.holiday_mode" not in backup["settings"]
    backup["settings"]["switch.holiday_mode"] = "off" if now_on else "on"
    (tmp_path / file).write_text(json.dumps(backup), encoding="utf-8")
    if now_on:
        await _set_switch(hass, "turn_on")
    before = await _stored_periods(loaded_entry)
    assert len(before) == now_on

    old_coordinator = loaded_entry.runtime_data
    await hass.services.async_call(DOMAIN, "import_data", {"config_entry_id": loaded_entry.entry_id, "file": file}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_join_workers(hass, old_coordinator)
    assert hass.states.get(SWITCH).state == ("on" if now_on else "off")
    assert await _stored_periods(loaded_entry) == before  # still the same open period, or none
