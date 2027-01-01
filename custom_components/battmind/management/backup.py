"""Export and import of a BattMind entry (databases, settings and configuration).

A backup is one JSON file in <config>/battmind_backups. It is written by the export_data
service/button and automatically when an entry is deleted, and it is restored by the
import_data service, the options flow or (for a new entry) the config flow.

The settings are stored as entity states (the strings the entities restore from), so the
entities validate an imported value exactly like their own last state.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.json import save_json
from homeassistant.helpers.restore_state import StoredState, async_get as async_get_restore_data
from homeassistant.util import dt as dt_util
from homeassistant.util.json import load_json

from ..const import CONF_ENTITY_PREFIX, DOMAIN, OPTIONS_VERSION, default_options, is_battery_entry, strip_removed_options, upgrade_options
from ..engine.analysis.helpers import BILL_BACKFILL_KEY
from ..engine.extra_consumption import clean_hours
from ..engine.frozen_consumption import DB_KEY as FROZEN_KEY
from ..engine.holiday import DB_KEY, SWITCH_KEY, clean_periods, merge_periods, open_watch, store_periods
from ..utils.codec import decode, encode
from .storage import DB_NAMES, BattMindStorage

_LOGGER = logging.getLogger(__name__)

BACKUP_DIR = f"{DOMAIN}_backups"
BACKUP_FORMAT = 1


def backup_options(backup: dict) -> dict:
    """The options of a backup made current: a backup without "options_version" was written before it existed (version 1)."""
    options = backup.get("options")
    if not isinstance(options, dict):
        return {}
    version = backup.get("options_version")
    return upgrade_options(options, version if isinstance(version, int) and not isinstance(version, bool) else 1)
# entities whose state is part of the backup: the settings and the accumulated solar kWh
SETTINGS_PLATFORMS = ("number", "switch", "select", "text", "time")
EXTRA_SETTINGS = ("sensor.kwh_charged_by_solar",)
# not a setting to keep but how things are now: the holiday switch stays as it is when a backup is restored (its periods are
# in the analysis database, engine/holiday.py)
NOT_RESTORED_SETTINGS = (f"switch.{SWITCH_KEY}",)
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json$")


def backup_dir(hass: HomeAssistant) -> str:
    return hass.config.path(BACKUP_DIR)


@callback
def async_get_stored_state(hass: HomeAssistant, entity_id: str) -> StoredState | None:
    """The state the restore state helper stored for entity_id, also when the entity is not loaded.

    Home Assistant 2026.11 indexes the stored states by entity registry id and replaced
    RestoreStateData.last_states with async_get_stored_state; older versions only have last_states.
    """
    data = async_get_restore_data(hass)
    if (get_stored_state := getattr(data, "async_get_stored_state", None)) is not None:
        return get_stored_state(entity_id)
    return data.last_states.get(entity_id)


def _collect_settings(hass: HomeAssistant, entry_id: str) -> dict[str, str]:
    """platform.key -> state of the entry's settings entities (last stored state when unloaded)."""
    ent_reg = er.async_get(hass)
    settings: dict[str, str] = {}
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry_id):
        key = f"{reg_entry.domain}.{reg_entry.unique_id.removeprefix(f'{entry_id}_')}"
        if reg_entry.domain not in SETTINGS_PLATFORMS and key not in EXTRA_SETTINGS:
            continue
        if key in NOT_RESTORED_SETTINGS:
            continue
        # the what-if inputs only feed a simulation, they are not settings of the planner; a period of extra consumption is
        # for one day or a few, never a setting to restore, and the selects chosen_hour are what the button works on
        if key.split(".", 1)[1].startswith(("what_if_", "extra_consumption_", "chosen_hour")):
            continue
        state = hass.states.get(reg_entry.entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            stored = async_get_stored_state(hass, reg_entry.entity_id)
            state = stored.state if stored else None
        if state is not None and state.state not in ("unknown", "unavailable"):
            settings[key] = state.state
    return settings


async def async_export(hass: HomeAssistant, entry: ConfigEntry, reason: str = "export") -> str:
    """Write the backup of entry, returns the file name (in backup_dir). Only a battery has data to back up: the main fuse
    and a flexible load are refused (their stores are not a battery's databases)."""
    if not is_battery_entry(entry):
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="not_an_entry", translation_placeholders={"entry_id": entry.entry_id}
        )
    if entry.state is ConfigEntryState.LOADED:
        storage = entry.runtime_data.storage
    else:
        storage = BattMindStorage(hass, entry.entry_id)
    now = dt_util.now()
    prefix = entry.data.get(CONF_ENTITY_PREFIX, DOMAIN)
    backup = {
        "integration": DOMAIN,
        "format": BACKUP_FORMAT,
        "created": now.isoformat(timespec="seconds"),
        "reason": reason,
        "title": entry.title,
        CONF_ENTITY_PREFIX: prefix,
        # in the form of OPTIONS_VERSION also for an entry not migrated yet (one that is not loaded, deleted, ...)
        "options": upgrade_options(entry.options, entry.minor_version),
        "options_version": max(entry.minor_version, OPTIONS_VERSION),  # (a newer minor version: a downgrade)
        "settings": _collect_settings(hass, entry.entry_id),
        "databases": await storage.async_load_raw(),
    }
    suffix = "" if reason == "export" else f"_{reason}"
    name = f"{prefix}_{now.strftime('%Y%m%d_%H%M%S')}{suffix}.json"
    folder = backup_dir(hass)

    def _write() -> None:
        os.makedirs(folder, exist_ok=True)
        save_json(os.path.join(folder, name), backup, atomic_writes=True)

    await hass.async_add_executor_job(_write)
    _LOGGER.info("Exported BattMind %s to %s", prefix, os.path.join(BACKUP_DIR, name))
    return name


def list_backups(folder: str) -> dict[str, str]:
    """File name -> label of the BattMind backups, newest first (blocking)."""
    if not os.path.isdir(folder):
        return {}
    found = []
    for name in os.listdir(folder):
        if not _NAME_RE.match(name):
            continue
        try:
            backup = load_backup(folder, name)
        except HomeAssistantError as err:
            if err.translation_key == "backup_unsupported_format":
                _LOGGER.warning(
                    "Backup %s is not offered: this version of BattMind can't read its format (%s)",
                    name, (err.translation_placeholders or {}).get("format"),
                )
            continue
        databases = ", ".join(sorted(backup.get("databases") or {})) or "-"
        label = f"{backup.get('title', name)} - {backup.get('created', '?')[:16].replace('T', ' ')} ({databases})"
        found.append((backup.get("created", ""), name, label))
    return {name: label for _created, name, label in sorted(found, reverse=True)}


def load_backup(folder: str, name: str) -> dict[str, Any]:
    """Read and check a backup file (blocking). A format this version can't read is refused, never guessed: a newer
    BattMind may store the data in another way. A file without the field is read as format 1."""
    if not _NAME_RE.match(name):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_invalid_name", translation_placeholders={"name": name})
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_not_found", translation_placeholders={"path": os.path.join(BACKUP_DIR, name)})
    try:
        backup = load_json(path)
    except Exception as err:  # noqa: BLE001
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_unreadable", translation_placeholders={"name": name, "error": str(err)}) from err
    if not isinstance(backup, dict) or backup.get("integration") != DOMAIN:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_wrong_integration", translation_placeholders={"name": name})
    version = backup.get("format", 1)
    if type(version) is not int or not 1 <= version <= BACKUP_FORMAT:  # (type: True is an int for isinstance)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="backup_unsupported_format",
            translation_placeholders={"name": name, "format": str(version)},
        )
    return backup


async def async_load_backup(hass: HomeAssistant, name: str) -> dict[str, Any]:
    return await hass.async_add_executor_job(load_backup, backup_dir(hass), name)


def pending_restores(hass: HomeAssistant) -> dict[str, str]:
    """entry_id -> backup file, applied by the coordinator on the next setup."""
    return hass.data.setdefault(DOMAIN, {}).setdefault("pending_restore", {})


def restored_settings(backup: dict[str, Any]) -> dict[str, str]:
    """The settings of a backup the entities restore: never the ones that say how things are now (an older backup may hold them)."""
    return {key: value for key, value in (backup.get("settings") or {}).items() if key not in NOT_RESTORED_SETTINGS}


async def _async_with_holiday_periods(storage: BattMindStorage, raw: Any, created: Any) -> Any:
    """The restored analysis database with the holiday periods of the current one merged in (merge_periods()): restoring an
    older backup during a holiday must not lose the periods (the backfill would then write the holiday days as normal use), and
    a period that was open in the backup must not make the days since then a holiday. Unchanged when the periods stay as the
    backup has them. Damaged data is logged and never stops the setup: a damaged current database gives no periods, a damaged
    backup is returned as it is."""
    try:
        current = (await storage.async_load_raw()).get("analysis")
    except Exception:  # noqa: BLE001
        _LOGGER.exception("The current holiday periods could not be read: only those of the backup are restored")
        current = None

    def merge() -> Any:
        try:
            current_data = decode(current)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The current holiday periods could not be read: only those of the backup are restored")
            current_data = None
        known = current_data.get(DB_KEY) if isinstance(current_data, dict) else None
        try:
            restored_data = decode(raw)
            if not isinstance(restored_data, dict):
                return raw
            moment = dt_util.parse_datetime(created) if isinstance(created, str) else None
            # the clock time as written: a backup gives the local time where it was made, the same clock as its periods (it may
            # come from another time zone); never later than now (a clock that was wrong)
            closed_at = min(moment.replace(tzinfo=None), dt_util.now().replace(tzinfo=None)).replace(microsecond=0) if moment else None
            periods = merge_periods(clean_periods(known), clean_periods(restored_data.get(DB_KEY)), closed_at)
            merged = store_periods(periods, open_watch(known))
            # the hours with a house consumption that stood still, for the same reason: the backfill writes the days since the backup
            frozen = clean_hours(current_data.get(FROZEN_KEY)) if isinstance(current_data, dict) else []
            hours = sorted({*frozen, *clean_hours(restored_data.get(FROZEN_KEY))})
            if merged == (restored_data.get(DB_KEY) or []) and hours == (restored_data.get(FROZEN_KEY) or []):
                return raw
            restored_data[DB_KEY], restored_data[FROZEN_KEY] = merged, hours
            return encode(restored_data)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The holiday periods could not be merged: the analysis of the backup is restored as it is")
            return raw

    return await storage.hass.async_add_executor_job(merge)


async def async_restore_databases(storage: BattMindStorage, backup: dict[str, Any]) -> list[str]:
    """Write the databases of the backup into the stores, returns the restored names."""
    restored = []
    for name, raw in (backup.get("databases") or {}).items():
        if name in DB_NAMES and raw is not None:
            if name == "analysis":
                raw = await _async_with_holiday_periods(storage, raw, backup.get("created"))
                if isinstance(raw, dict) and BILL_BACKFILL_KEY in raw:
                    # the bills of the days since the backup are made from the statistics (start_history_backfills()). Never the year
                    # ("backfilled"): its days would be read again, with 0 for a sensor that has no statistics any more
                    raw = {key: value for key, value in raw.items() if key != BILL_BACKFILL_KEY}
            await storage.async_save(name, raw)
            restored.append(name)
    return sorted(restored)


async def async_import(hass: HomeAssistant, entry: ConfigEntry, name: str, restore_configuration: bool = False) -> None:
    """Replace the data of entry with the backup (the entry is reloaded)."""
    backup = await async_load_backup(hass, name)
    # the current data is kept as well, an import by mistake can be undone
    await async_export(hass, entry, "before_import")
    await hass.config_entries.async_unload(entry.entry_id)
    pending_restores(hass)[entry.entry_id] = name
    if restore_configuration and isinstance(backup.get("options"), dict):
        # while unloaded, so the update listener does not schedule another reload
        hass.config_entries.async_update_entry(entry, options=strip_removed_options({**entry.options, "price_country": default_options()["price_country"], **backup_options(backup)}))
    await hass.config_entries.async_setup(entry.entry_id)
