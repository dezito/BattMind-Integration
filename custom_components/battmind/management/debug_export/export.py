"""The debug file and the data of the diagnostics: what they hold, the notification and the download."""
from __future__ import annotations

import asyncio
import dataclasses
import datetime
import gzip
import json
import logging
import os
import platform
import re
from collections import deque
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from homeassistant.components import persistent_notification
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.loader import IntegrationNotFound, async_get_integration
from homeassistant.util import dt as dt_util, yaml as yaml_util

from ...utils.codec import encode
from ...const import DEFAULT_CONFIG, DOMAIN
from ..blueprint_install import SOURCE as BLUEPRINT_SOURCE, _normalized
from ..downloads import LINK_VALID, FileDownloadView, signed_link
from .redactor import ENTITY_DOMAINS, _LOCATION_DOMAINS, NAMED_SERVICE_DOMAINS, _references, Redactor
from .recorder import LOG_BUFFER

if TYPE_CHECKING:
    from ...coordinator import BattMindCoordinator
    from ...engine import Snapshot

_LOGGER = logging.getLogger(__name__)

DEBUG_DIR = f"{DOMAIN}_debug"
DEBUG_FORMAT = 1
KEEP_FILES = 5  # per instance
VIEW_URL = f"/api/{DOMAIN}/debug"
ISSUE_URL = "https://github.com/dezito/BattMind-Integration/issues/new"
ISSUE_TEMPLATE = "bug_report.yml"
LOG_FILE_LINES = 2000
STATE_TIMEOUT = 60
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json\.gz$")
# what a device is, not its name, serial number or identifiers
DEVICE_FIELDS = ("manufacturer", "model", "model_id", "sw_version", "hw_version")


def _round_time(value: Any, minutes: int = 5) -> Any:
    if not isinstance(value, datetime.datetime):
        return value
    rounded = round((value.hour * 60 + value.minute + value.second / 60) / minutes) * minutes
    return datetime.datetime.combine(value.date(), datetime.time()) + datetime.timedelta(minutes=rounded)


# ---------------------------------------------------------------------- #
# Blueprint automations, devices and integrations
# ---------------------------------------------------------------------- #


def _is_own_blueprint(path: str, bundled: set[str]) -> bool:
    """The bundled blueprint, also when it was imported from source_url into another folder."""
    return path.startswith(f"{DOMAIN}/") or Path(path).name in bundled


def _read_blueprints(automations_path: str, root: str) -> dict[str, Any]:
    """The automations of the bundled blueprints in automations.yaml (only read) and the
    blueprint files: installed, up to date, the content only when it differs (blocking)."""
    bundled = {source.name: source for source in BLUEPRINT_SOURCE.glob("*.yaml")}
    result: dict[str, Any] = {"automations": [], "automations_error": None, "files": {}}
    try:
        automations = yaml_util.load_yaml(automations_path) if os.path.isfile(automations_path) else []
    except HomeAssistantError as err:
        automations = []
        result["automations_error"] = str(err)
    for automation in automations if isinstance(automations, list) else []:
        blueprint = automation.get("use_blueprint") if isinstance(automation, dict) else None
        if not isinstance(blueprint, dict) or not _is_own_blueprint(str(blueprint.get("path") or ""), set(bundled)):
            continue
        item = {key: automation[key] for key in ("id", "alias", "mode", "initial_state") if key in automation}
        result["automations"].append({**item, "path": str(blueprint["path"]), "input": blueprint.get("input") or {}})

    folder = Path(root)
    paths = {f"{DOMAIN}/{name}" for name in bundled} | {item["path"] for item in result["automations"]}
    if (folder / DOMAIN).is_dir():
        paths |= {f"{DOMAIN}/{file.name}" for file in (folder / DOMAIN).glob("*.yaml")}
    for path in sorted(paths):
        file = (folder / path).resolve()
        if not file.is_relative_to(folder.resolve()) or not file.is_file():
            result["files"][path] = {"installed": False}
            continue
        try:
            content = file.read_text(encoding="utf-8", errors="replace")
            source = bundled.get(file.name)
            up_to_date = source is not None and _normalized(content) == _normalized(source.read_text(encoding="utf-8"))
        except OSError as err:
            result["files"][path] = {"installed": True, "error": str(err)}
            continue
        result["files"][path] = {"installed": True, "bundled": source is not None, "up_to_date": up_to_date}
        if not up_to_date:
            result["files"][path]["content"] = content
    return result


def _known_services(hass: HomeAssistant) -> set[str]:
    """Registered services that look like entity ids (number.set_value), kept by the Redactor."""
    return {
        f"{domain}.{service}"
        for domain, services in hass.services.async_services().items()
        if domain in ENTITY_DOMAINS and domain not in NAMED_SERVICE_DOMAINS
        for service in services
    }


def _automation_state(hass: HomeAssistant, entity_id: str | None) -> dict[str, Any]:
    state = hass.states.get(entity_id) if entity_id else None
    if state is None:
        return {"entity_id": entity_id, "state": None}
    return {
        "entity_id": entity_id,
        "state": state.state,
        "last_triggered": state.attributes.get("last_triggered"),
        "current": state.attributes.get("current"),
    }


async def _async_blueprint_data(
    hass: HomeAssistant, entry_id: str, services: set[str]
) -> tuple[dict[str, Any], dict[str, set[str]]]:
    """The blueprint automations with their state and what their inputs refer to."""
    data = await hass.async_add_executor_job(
        _read_blueprints, hass.config.path(AUTOMATION_CONFIG_PATH), hass.config.path("blueprints", "automation")
    )
    ent_reg = er.async_get(hass)
    own = {entry.entity_id for entry in er.async_entries_for_config_entry(ent_reg, entry_id)}
    referenced: dict[str, set[str]] = {"entities": set(), "devices": set(), "domains": set()}
    listed: set[str] = set()
    for automation in data["automations"]:
        automation_id = automation.pop("id", None)
        entity_id = ent_reg.async_get_entity_id("automation", "automation", str(automation_id)) if automation_id else None
        if entity_id:
            listed.add(entity_id)
        found = _references(automation["input"], services)
        for key, values in found.items():
            referenced[key] |= values
        automation["this_instance"] = bool(own & found["entities"])
        automation["entity"] = _automation_state(hass, entity_id)
    # automations of the blueprint outside automations.yaml (packages): only their state
    from homeassistant.components.automation import automations_with_blueprint

    for path, file in data["files"].items():
        if not file.get("installed"):
            continue
        for entity_id in automations_with_blueprint(hass, path):
            if entity_id not in listed:
                data["automations"].append({"path": path, "input": None, "this_instance": None, "entity": _automation_state(hass, entity_id)})
    return data, referenced


def _device_info(hass: HomeAssistant, device_id: str | None) -> dict[str, Any] | None:
    """What the device is and which integrations provide it (no name, serial or identifiers)."""
    device = dr.async_get(hass).async_get(device_id) if device_id else None
    if device is None:
        return None
    info: dict[str, Any] = {field: value for field in DEVICE_FIELDS if (value := getattr(device, field, None))}
    # a device belongs to one config entry since 2026.10 (config_entries is deprecated there)
    entry_ids = [device.config_entry_id] if hasattr(device, "config_entry_id") else list(device.config_entries)
    info["integrations"] = sorted(
        {entry.domain for entry_id in entry_ids if entry_id and (entry := hass.config_entries.async_get_entry(entry_id))}
    )
    return info


def _entity_info(hass: HomeAssistant, entity_id: str, platform: str | None = None) -> dict[str, Any]:
    state = hass.states.get(entity_id)
    entry = er.async_get(hass).async_get(entity_id)
    info: dict[str, Any] = {
        "platform": platform or (entry.platform if entry else None),
        "state": state.state if state else None,
        "unit": state.attributes.get("unit_of_measurement") if state else None,
        "device_class": state.attributes.get("device_class") if state else None,
        "last_changed": state.last_changed.isoformat() if state else None,
    }
    if entry and (device := _device_info(hass, entry.device_id)):
        info["device"] = device
    return info


async def _async_integrations(hass: HomeAssistant, domains: set[str]) -> dict[str, Any]:
    """Version (custom integrations) and config entry states of the integrations in use."""
    result: dict[str, Any] = {}
    for domain in sorted(domain for domain in domains if domain and domain != DOMAIN):
        try:
            integration = await async_get_integration(hass, domain)
        except IntegrationNotFound:
            result[domain] = {"found": False}
            continue
        result[domain] = {
            "custom": not integration.is_built_in,
            "version": str(integration.version) if integration.version else None,
            "entries": sorted(entry.state.value for entry in hass.config_entries.async_entries(domain)),
        }
    return result


# ---------------------------------------------------------------------- #
# Export
# ---------------------------------------------------------------------- #


def debug_dir(hass: HomeAssistant) -> str:
    return hass.config.path(DEBUG_DIR)


def snapshot_dict(snapshot: Snapshot) -> dict[str, Any]:
    """Snapshot fields in the encoding of the databases (codec.encode), sun times rounded."""
    data = {field.name: getattr(snapshot, field.name) for field in dataclasses.fields(snapshot)}
    data["tz"] = str(snapshot.tz)
    data["sun_events"] = {
        date: {event: _round_time(value) for event, value in events.items()} for date, events in (snapshot.sun_events or {}).items()
    }
    return encode(data)


async def _async_words(hass: HomeAssistant, coordinator: BattMindCoordinator) -> list[str]:
    """Names that must not end up in the file: people, users, the home and notify services."""
    words = [hass.config.location_name or ""]
    for state in hass.states.async_all("person"):
        name = str(state.attributes.get("friendly_name") or "")
        words += [name, state.object_id, *(part for part in re.split(r"[\s_-]+", name) if len(part) >= 4)]
    for user in await hass.auth.async_get_users():
        if not user.system_generated and user.name:
            words += [user.name, *(part for part in user.name.split() if len(part) >= 4)]
    notify = coordinator.config.get("notify_list") or []
    words += [str(name) for name in ([notify] if isinstance(notify, str) else notify)]
    return words


def _places(hass: HomeAssistant) -> list[str]:
    """The names of the zones (not the home) and every place a device tracker or a person shows now. No snapshot holds a
    location: BattMind reads none, only the user's blueprint automations can."""
    names = [str(state.attributes.get("friendly_name") or "") for state in hass.states.async_all("zone") if state.entity_id != "zone.home"]
    return names + [state.state for domain in _LOCATION_DOMAINS for state in hass.states.async_all(domain)]


def _log_file_tail(path: str) -> list[str] | None:
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as file:
        return [line.rstrip("\n") for line in deque(file, maxlen=LOG_FILE_LINES)]


def _write(folder: str, name: str, prefix: str, data: dict[str, Any], redactor: Redactor) -> int:
    """Anonymise and write the export, remove the oldest files of the instance (blocking)."""
    content = json.dumps(redactor.value(data), ensure_ascii=False, separators=(",", ":"), indent=4, sort_keys=True, default=str).encode("utf-8")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with gzip.open(f"{path}.tmp", "wb") as file:
        file.write(content)
    os.replace(f"{path}.tmp", path)
    own = sorted(file for file in os.listdir(folder) if file.startswith(f"{prefix}_debug_") and _NAME_RE.match(file))
    for old in own[:-KEEP_FILES]:
        os.remove(os.path.join(folder, old))
    return os.path.getsize(path)


def _exported_attributes(coordinator: Any) -> dict[str, Any]:
    """The battery's attributes for the export. The overview's flexible section is left out: it names the user's loads and
    their run times (the plan text without it is kept in _overview_raw)."""
    attributes = {key: dict(value) for key, value in coordinator.attributes.items()}
    raw = getattr(coordinator, "_overview_raw", None)
    if isinstance(raw, str) and isinstance(attributes.get("overview"), dict):
        attributes["overview"]["overview"] = raw
    return attributes


async def async_debug_data(
    hass: HomeAssistant, coordinator: BattMindCoordinator, now: datetime.datetime, databases: bool = True
) -> tuple[dict[str, Any], Redactor]:
    """The debug data of coordinator and the redactor that anonymises it (debug file and diagnostics)."""
    prefix = coordinator.prefix
    engine_state: Any = None
    if coordinator.engine is not None:
        try:
            async with asyncio.timeout(STATE_TIMEOUT):
                engine_state = (await coordinator.async_run_job("debug_state")).value
        except TimeoutError:
            engine_state = "<timeout, a job is still running>"
    recorder = coordinator.debug
    services = _known_services(hass)
    blueprints, referenced = await _async_blueprint_data(hass, coordinator.entry.entry_id, services)
    entities = {
        entity_id: _entity_info(hass, entity_id, coordinator._entity_platforms.get(entity_id))
        for entity_id in coordinator.snapshot_entities  # incl. the chargers BattMind found itself
    }
    for entity_id in sorted(referenced["entities"] - set(entities)):
        entities[entity_id] = {**_entity_info(hass, entity_id), "blueprint": True}
    devices = {device_id: info for device_id in sorted(referenced["devices"]) if (info := _device_info(hass, device_id))}
    domains = {info["platform"] for info in entities.values()} | {domain for info in devices.values() for domain in info["integrations"]}
    domains |= {domain for domain in referenced["domains"] if domain not in ENTITY_DOMAINS and domain != "homeassistant"}
    snapshots = [{**item, "snapshot": snapshot_dict(item["snapshot"])} for item in recorder.snapshots]
    failed, planning = recorder.failed, recorder.planning
    config = deepcopy(coordinator.config)
    solar = config.setdefault("solar", {})
    solar.setdefault("battery_temperature_min", DEFAULT_CONFIG["solar"]["battery_temperature_min"])
    solar.setdefault("battery_temperature_max", DEFAULT_CONFIG["solar"]["battery_temperature_max"])
    data = {
        "integration": DOMAIN,
        "format": DEBUG_FORMAT,
        "created": now.isoformat(timespec="seconds"),
        "version": (await async_get_integration(hass, DOMAIN)).version,
        "ha_version": HA_VERSION,
        "python": platform.python_version(),
        "time_zone": hass.config.time_zone,
        "prefix": prefix,
        "status": {"started": coordinator.started, "last_job": dict(coordinator.last_job),
                   "problems": coordinator.problem_attributes["problems"]},
        "options": dict(coordinator.entry.options),
        "config": config,
        "entities": entities,
        "devices": devices,
        "integrations": await _async_integrations(hass, domains),
        "blueprints": blueprints,
        "settings": dict(coordinator.settings),
        "states": dict(coordinator.data),
        "attributes": _exported_attributes(coordinator),
        "jobs": list(recorder.jobs),
        "snapshots": snapshots,
        "failed_job": {**failed, "snapshot": snapshot_dict(failed["snapshot"])} if failed else None,
        "planning_job": {**planning, "snapshot": snapshot_dict(planning["snapshot"])} if planning else None,
        "engine": engine_state,
        "databases": await coordinator.storage.async_load_raw() if databases else "<only in the debug export>",
        # the snapshots only carry prices when they were refreshed, the replay falls back to these
        "price_data": coordinator._price_snapshot(),
        "log": list(LOG_BUFFER.records),
        "log_file": await hass.async_add_executor_job(_log_file_tail, hass.config.path(f"{DOMAIN}_{prefix}.log")),
    }
    inputs = [item["input"] for item in blueprints["automations"] if isinstance(item["input"], dict)]
    return data, Redactor(prefix, coordinator.config, await _async_words(hass, coordinator), services, inputs, _places(hass))


def jsonable(data: dict[str, Any], redactor: Redactor) -> dict[str, Any]:
    """The anonymised data as plain JSON values (blocking for large data)."""
    return json.loads(json.dumps(redactor.value(data), ensure_ascii=False, default=str))


async def async_export_debug(hass: HomeAssistant, coordinator: BattMindCoordinator) -> str:
    """Write the debug file of coordinator, returns its name (in debug_dir)."""
    now = dt_util.now()
    prefix = coordinator.prefix
    data, redactor = await async_debug_data(hass, coordinator, now)
    name = f"{prefix}_debug_{now.strftime('%Y%m%d_%H%M%S')}.json.gz"
    size = await hass.async_add_executor_job(_write, debug_dir(hass), name, prefix, data, redactor)
    _LOGGER.info("Debug info of BattMind %s written to %s (%s kB)", prefix, os.path.join(DEBUG_DIR, name), round(size / 1024))
    return name


async def async_notify_debug(hass: HomeAssistant, coordinator: BattMindCoordinator, name: str) -> None:
    """Notification with the download link and how to report the problem on GitHub."""
    version = (await async_get_integration(hass, DOMAIN)).version
    created = dt_util.now().strftime("%Y-%m-%d %H:%M")
    issue = f"{ISSUE_URL}?" + urlencode(
        {"template": ISSUE_TEMPLATE, "version": version, "ha_version": HA_VERSION, "when": created, "debug_file": name}
    )
    link = signed_link(hass, VIEW_URL, name)
    download = f'<a href="{link}" target="_blank" download="{name}">⬇️ {name}</a>' if link else f"`{DEBUG_DIR}/{name}`"
    persistent_notification.async_create(
        hass,
        coordinator.t("ui.debug.exported", download=download, file=f"{DEBUG_DIR}/{name}", issue=issue, hours=int(LINK_VALID.total_seconds() // 3600)),
        title=f"🐞BattMind ({coordinator.prefix})",
        notification_id=f"{coordinator.prefix}_debug_export",
    )


class DebugDownloadView(FileDownloadView):
    """Download of a debug file (logged in, or the signed link of the notification)."""

    url = VIEW_URL + "/{name}"
    name = f"api:{DOMAIN}:debug"
    folder = DEBUG_DIR
    pattern = _NAME_RE
    content_type = "application/gzip"
