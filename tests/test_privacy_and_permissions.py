"""What the debug export must not hold (management/debug_export.py), and who may write exports: administrators only,
through the services and through the buttons."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management.backup import BACKUP_DIR
from custom_components.battmind.management.debug_export import DEBUG_DIR, REDACTED, Redactor
from custom_components.battmind.management.history_files import HISTORY_DIR

from .conftest import MOCK_OPTIONS, PREFIX, async_unload_and_join, set_source_states
from .test_history_files import SMALL, days_ago, put, seed


def _redactor() -> Redactor:
    return Redactor(PREFIX, {}, [])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://user:pw@host.example.com/api?key=abc", "<url>"),  # (the e-mail pattern left the path and the key)
        ("mail me@example.com now", "mail <email> now"),
        ("MAC aa:bb:cc:dd:ee:ff.", "MAC <mac>."),
        ("MAC AA-BB-CC-DD-EE-FF", "MAC <mac>"),
        ("at fe80::1ff:fe23:4567:890a port", "at <ip> port"),
        ("at 2001:db8::8a2e:370:7334", "at <ip>"),
        ("at 2001:0db8:0000:0000:0000:ff00:0042:8329", "at <ip>"),
        ("car 5YJ3E1EA7KF317000 asleep", "car <vin> asleep"),
        ("Authorization: Bearer abc123def456ghi", "Authorization: Bearer <token>"),
        ("jwt eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4", "jwt <token>"),
        ("connect to Johns-NAS.local failed", "connect to <host> failed"),
        ("connect to inverter.local.", "connect to <host>."),
        ("connect to nas.home.local now", "connect to <host> now"),
        ("mqtt://johns-nas.local:1883 refused", "mqtt://<host>:1883 refused"),
        ("rtsp://camera.local/stream", "rtsp://<host>/stream"),
        ("mqtt://user:pw@broker:1883 refused", "<url> refused"),
        ("rtsp://admin:pw@cam/stream", "<url>"),
        ("from ::ffff:192.168.1.10", "from ::ffff:<ip>"),
        ("at 2003:4711:200::5", "at <ip>"),
    ],
)
def test_personal_things_in_free_text_are_removed(text: str, expected: str) -> None:
    assert _redactor().text(text) == expected
    assert _redactor().key(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-03T12:34:56+01:00",
        "2026-10-25T02:00:00.123456",
        "12:30:45",
        "0:15:00",
        "00:00",
        "slice [::2] and [1::]",
        "price 1.2111, 0.1111, 55.123456",
        "1700000000000",
        "+01:00",
        "0123456789abcdef0123456789abcdef",
        "6f1c2b1e-9d3a-4a53-8a3e-0d5f4b7c9a10",
        "Home Assistant 2026.10.2",
        "bearer authentication failed",
        "ABCDEFGHJKLMNPRST",  # 17 letters without a digit: no VIN
        "12345678901234567",  # 17 digits without a letter: no VIN
        "custom_components/battmind/.local/file.py",
        "    self._data = threading.local()",
        "mqtt://broker:1883",  # no user or password in it
    ],
)
def test_times_prices_and_ids_survive(text: str) -> None:
    """The replay reads the snapshots out of the export: nothing it needs may be taken for something personal."""
    assert _redactor().text(text) == text
    assert _redactor().key(text) == text


def test_location_keys_are_removed() -> None:
    hidden = {"location": "Work", "gps": [55.6, 12.5], "ssid": "MyWifi", "wifi_ssid": "MyWifi", "bssid": "x", "zone_name": "Granny"}
    kept = {"state": "on", "classid": 3}
    assert _redactor().value({**hidden, **kept}) == {**dict.fromkeys(hidden, REDACTED), **kept}


ADMIN_SERVICES = ("export_data", "export_debug", "export_history", "debug_info", "recalc_charging_history_today")
EXPORT_BUTTONS = ("export_data", "export_debug", "export_history")


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    return tmp_path


def _files(config_dir: Path) -> list[Path]:
    return [path for folder in (BACKUP_DIR, DEBUG_DIR, HISTORY_DIR) if (config_dir / folder).is_dir() for path in (config_dir / folder).iterdir() if path.is_file()]


async def _user(hass: HomeAssistant) -> Context:
    """A normal user: may control entities, is no administrator. Create it after hass_admin_user: the first user of an
    installation becomes its owner."""
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    assert not user.is_admin
    return Context(user_id=user.id)


@pytest.mark.parametrize("service", ADMIN_SERVICES)
async def test_the_services_need_an_administrator(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_admin_user, service: str) -> None:
    seed(loaded_entry)  # (without a history export_history has nothing to write)
    before = _files(config_dir)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, service, {}, blocking=True, context=await _user(hass))
    assert _files(config_dir) == before


async def test_an_administrator_and_an_automation_get_the_exports(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_admin_user) -> None:
    seed(loaded_entry)
    for context in (Context(user_id=hass_admin_user.id), Context()):  # (an automation has no user)
        for service, key in (("export_data", "files"), ("export_debug", "files"), ("export_history", "files"), ("debug_info", "debug_info")):
            response = await hass.services.async_call(DOMAIN, service, {}, blocking=True, return_response=True, context=context)
            assert response[key][PREFIX]


async def test_the_import_of_a_history_needs_an_administrator(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_admin_user) -> None:
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    data = {"config_entry_id": loaded_entry.entry_id, "file": file, "dry_run": False}
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, "import_history", data, blocking=True, context=await _user(hass))
    assert loaded_entry.runtime_data.engine.imported_history() == {}
    await hass.services.async_call(DOMAIN, "import_history", data, blocking=True, context=Context(user_id=hass_admin_user.id))
    assert len(loaded_entry.runtime_data.engine.imported_history()) == 2


@pytest.mark.parametrize("button", EXPORT_BUTTONS)
async def test_the_export_buttons_need_an_administrator(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_admin_user, button: str) -> None:
    """button.press is not admin checked by Home Assistant: without a check of their own the buttons get around the services."""
    seed(loaded_entry)
    entity = {"entity_id": f"button.{PREFIX}_{button}"}
    before = _files(config_dir)
    with pytest.raises(Unauthorized):
        await hass.services.async_call("button", "press", entity, blocking=True, context=await _user(hass))
    assert _files(config_dir) == before
    for context in (Context(user_id=hass_admin_user.id), Context()):
        await hass.services.async_call("button", "press", entity, blocking=True, context=context)
    assert len(_files(config_dir)) > len(before)


async def test_reset_dashboard_needs_an_administrator(
        hass: HomeAssistant, config_dir: Path, mock_entry: MockConfigEntry, hass_admin_user) -> None:
    """It throws away the edits of the dashboard, which Home Assistant only lets administrators save."""
    set_source_states(hass)
    entry = MockConfigEntry(domain=mock_entry.domain, title=mock_entry.title, data=dict(mock_entry.data),
                            options={**MOCK_OPTIONS, "dashboard": True})  # only then is there a button
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    entity = {"entity_id": f"button.{PREFIX}_reset_dashboard"}
    assert hass.states.get(entity["entity_id"]) is not None
    with patch("custom_components.battmind.button.async_reset_dashboard") as reset:
        with pytest.raises(Unauthorized):
            await hass.services.async_call("button", "press", entity, blocking=True, context=await _user(hass))
        reset.assert_not_called()
        for context in (Context(user_id=hass_admin_user.id), Context()):
            await hass.services.async_call("button", "press", entity, blocking=True, context=context)
        assert reset.await_count == 2
    await async_unload_and_join(hass, entry)
