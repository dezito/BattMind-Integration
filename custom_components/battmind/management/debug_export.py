"""Debug export: one anonymised file a user attaches to a GitHub issue.

The coordinator keeps the last jobs (name, duration, error, charging rule), the snapshots of
the last jobs and of the last failed job, and the package log goes to a ring buffer. The
export_debug service/button writes them with the configuration, the settings, the engine
state and the databases to <config>/battmind_debug/<prefix>_debug_<time>.json.gz and
creates a notification with a download link and a prefilled GitHub issue.

The file also holds the automations of the bundled blueprint (read from automations.yaml,
inputs included) with their state, the installed blueprint files (the content only when
it differs from the bundled one), and for the entities they and the configuration use the
integration, the device (manufacturer, model, firmware) and the integration's version.

The file is meant to hold nothing personal: entity ids of other integrations are replaced by
the config key or blueprint input they are used for (sensor.power_consumption), names of
people, the home and notify services are replaced by <redacted>, the names of zones and other
places a tracker shows by zone_1, zone_2 ... (home and not_home stay), coordinates are rounded
to whole degrees and keys, addresses and locations are removed. Web addresses, e-mails, IP and
MAC addresses, VINs, Bearer and JWT tokens and .local host names are also removed from free
text, in their usual forms. Free text can still hold something the patterns don't know, so the
user is told to look before uploading.
Service names (number.set_value) are kept. Device and config entry names, serial numbers and
identifiers are not exported. The snapshots can be replayed with tests/debug_replay.py.
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime
import gzip
import ipaddress
import json
import logging
import os
import platform
import re
import traceback
from collections import deque
from copy import deepcopy
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from aiohttp import web

from homeassistant.components import persistent_notification
from homeassistant.components.http import HomeAssistantView
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.http import KEY_HASS
from homeassistant.loader import IntegrationNotFound, async_get_integration
from homeassistant.util import dt as dt_util, yaml as yaml_util

from ..utils.codec import encode
from ..const import DEFAULT_CONFIG, DOMAIN
from .blueprint_install import SOURCE as BLUEPRINT_SOURCE, _normalized

if TYPE_CHECKING:
    from ..coordinator import BattMindCoordinator
    from ..engine import JobResult, Snapshot

_LOGGER = logging.getLogger(__name__)

DEBUG_DIR = f"{DOMAIN}_debug"
DEBUG_FORMAT = 1
KEEP_FILES = 5  # per instance
LINK_VALID = datetime.timedelta(hours=24)
VIEW_URL = f"/api/{DOMAIN}/debug"
ISSUE_URL = "https://github.com/dezito/BattMind-Integration/issues/new"
ISSUE_TEMPLATE = "bug_report.yml"
LOG_RECORDS = 1000
LOG_FILE_LINES = 2000
JOB_HISTORY = 50
SNAPSHOTS = 2
# jobs of the debug services themselves are not part of the history
DEBUG_JOBS = {"debug_info", "debug_state"}
# the snapshot of the last planning job is kept as well, so small jobs cannot push it out
PLANNING_JOBS = {"charge_if_needed"}
# larger job arguments (the databases of startup, statistics) are not kept
MAX_ARG_ITEMS = 50
STATE_TIMEOUT = 60
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json\.gz$")

ENTITY_DOMAINS = (
    "alarm_control_panel", "automation", "binary_sensor", "button", "calendar", "camera", "climate", "counter",
    "cover", "date", "datetime", "device_tracker", "event", "fan", "group", "humidifier", "image", "input_boolean",
    "input_button", "input_datetime", "input_number", "input_select", "input_text", "lawn_mower", "light", "lock",
    "media_player", "notify", "number", "person", "remote", "scene", "script", "select", "sensor", "siren", "sun",
    "switch", "text", "time", "timer", "todo", "update", "vacuum", "valve", "water_heater", "weather", "zone",
)
# not preceded by a path or module name (custom_components/battmind/sensor.py, homeassistant.components.sensor)
_ENTITY_RE = re.compile(r"(?<![\w./\\-])(" + "|".join(ENTITY_DOMAINS) + r")\.([a-z0-9_]+)(?!\w)")
# Solcast style sensors next to the configured one keep their day, so the replay finds them
_SUFFIX_RE = re.compile(r"^(.+?)(_today|_tomorrow|_day_\d+)$")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
# web addresses, and an address of any kind with a user in it (mqtt://user:password@broker)
_URL_RE = re.compile(r"\b(?:(?:https?|wss?)://|[A-Za-z][A-Za-z0-9+.-]{1,15}://(?=[^\s/\"'<>]*@))[^\s)\"'<>]+")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# The patterns below are strict on purpose: they run over every string and key of the export, also over the times, prices
# and ids the replay needs.
_BEARER_RE = re.compile(r"\b((?i:bearer))\s+(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{8,}")  # (a token has a digit)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]+")
_MAC_RE = re.compile(r"(?<![\w:-])[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}(?![\w:-])")
# what could be an IPv6 address, judged by _ipv6()
_IPV6_RE = re.compile(r"(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
# 17 capitals and digits without I, O and Q, with at least one of each
_VIN_RE = re.compile(r"(?<![\w-])(?=[A-HJ-NPR-Z0-9]{0,16}[A-HJ-NPR-Z])(?=[A-HJ-NPR-Z0-9]{0,16}[0-9])[A-HJ-NPR-Z0-9]{17}(?![\w-])")
_LOCAL_HOST_RE = re.compile(r"(?<![\w./\\-])(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+(?i:local)(?![\w-]|\.\w|[/\\(])")  # not threading.local()
# the host right after the // of an address without a user (mqtt://name.local:1883), where a path may follow
_URL_LOCAL_HOST_RE = re.compile(r"(?<=://)(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+(?i:local)(?![\w-]|\.\w)")
_SENSITIVE_KEY_RE = re.compile(
    r"^(address|street|city|postal_code|zip_code|country|price_country|vin|serial|serial_number|mpan|tariff_code|username|user_name|email|phone|"
    r"mac|ip|ip_address|host|url|entity_picture|friendly_name|notify_list|location_name|name_by_user|location|gps|ssid|zone_name)$"
    r"|token|password|secret|api_?key|webhook"
    r"|(?:^|_)[be]?ssid(?:$|_)"
)
# states of a device tracker or a person that name no place
_NO_PLACE_STATES = ("", "home", "not_home", "unknown", "unavailable")
_LOCATION_DOMAINS = ("device_tracker", "person")
# the time zone is kept as it is: the replay reads it, and its city can also be the name of a zone or a person
_TIME_ZONE_KEYS = {"time_zone", "tz"}
_COORDINATE_KEYS = {"latitude", "longitude", "lat", "lon", "lng"}
_ROUNDED_KEYS = {"elevation": -2, "altitude": -2, "gps_accuracy": -2}
REDACTED = "<redacted>"
# what a device is, not its name, serial number or identifiers
DEVICE_FIELDS = ("manufacturer", "model", "model_id", "sw_version", "hw_version")
# services of these domains are named after the user's things (notify.mobile_app_<phone>, script.<name>)
NAMED_SERVICE_DOMAINS = {"notify", "script"}

# ---------------------------------------------------------------------- #
# Log ring buffer
# ---------------------------------------------------------------------- #


class _LogBuffer(logging.Handler):
    """The last log records of the package (what the logger level lets through)."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: deque[dict[str, Any]] = deque(maxlen=LOG_RECORDS)
        self._formatter = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            item = {
                "time": datetime.datetime.fromtimestamp(record.created).isoformat(timespec="milliseconds"),
                "level": record.levelname,
                "logger": record.name,
                "thread": record.threadName,
                "message": record.getMessage(),
            }
            if record.exc_info:
                item["traceback"] = self._formatter.formatException(record.exc_info)
            self.records.append(item)
        except Exception:  # noqa: BLE001
            self.handleError(record)


LOG_BUFFER = _LogBuffer()


def install_log_buffer() -> None:
    package_logger = logging.getLogger(__package__.rpartition(".")[0])
    if LOG_BUFFER not in package_logger.handlers:
        package_logger.addHandler(LOG_BUFFER)


# ---------------------------------------------------------------------- #
# Job history
# ---------------------------------------------------------------------- #


def _arg_summary(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple, set)) and len(value) > MAX_ARG_ITEMS:
        return f"<{type(value).__name__} with {len(value)} items, not exported>"
    return value


class DebugRecorder:
    """The last jobs of a coordinator and the snapshots they ran with."""

    def __init__(self) -> None:
        self.jobs: deque[dict[str, Any]] = deque(maxlen=JOB_HISTORY)
        self.snapshots: deque[dict[str, Any]] = deque(maxlen=SNAPSHOTS)
        self.failed: dict[str, Any] | None = None
        self.planning: dict[str, Any] | None = None

    def record(self, job_name: str, args: tuple, snapshot: Snapshot, result: JobResult, rule: Any) -> None:
        if job_name in DEBUG_JOBS:
            return
        job = {
            "job": job_name,
            "now": snapshot.now.isoformat(),
            "seconds": round(result.duration, 3),
            "error": f"{type(result.error).__name__}: {result.error}" if result.error else None,
            "charging_rule": rule,
        }
        if result.error:
            job["traceback"] = "".join(traceback.format_exception(result.error))
        self.jobs.append(job)
        item = {"job": job_name, "args": [_arg_summary(arg) for arg in args], "error": job["error"], "snapshot": snapshot}
        self.snapshots.append(item)
        if result.error:
            self.failed = item
        if job_name in PLANNING_JOBS:
            self.planning = item


# ---------------------------------------------------------------------- #
# Anonymisation
# ---------------------------------------------------------------------- #


def _ipv6(match: re.Match) -> str:
    """"<ip>" for a real IPv6 address: all eight groups, or "::" with a hex letter or at least three groups (not a time,
    a ratio or a slice like [::2])."""
    text = match.group(0)
    shortened = "::" in text and (re.search(r"[A-Fa-f]", text) or sum(1 for group in text.split(":") if group) >= 3)
    if text.count(":") != 7 and not shortened:
        return text
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return text
    return "<ip>"


def _round_time(value: Any, minutes: int = 5) -> Any:
    if not isinstance(value, datetime.datetime):
        return value
    rounded = round((value.hour * 60 + value.minute + value.second / 60) / minutes) * minutes
    return datetime.datetime.combine(value.date(), datetime.time()) + datetime.timedelta(minutes=rounded)


def _references(value: Any, services: set[str] | frozenset[str], found: dict[str, set[str]] | None = None) -> dict[str, set[str]]:
    """Entity ids, device ids and integration domains in an automation configuration."""
    if found is None:
        found = {"entities": set(), "devices": set(), "domains": set()}
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ("action", "service") and isinstance(child, str) and "." in child:
                found["domains"].add(child.partition(".")[0])
            elif key == "device_id":
                found["devices"].update(item for item in (child if isinstance(child, list) else [child]) if isinstance(item, str))
            else:
                if key == "domain" and isinstance(child, str):
                    found["domains"].add(child)
                _references(child, services, found)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _references(child, services, found)
    elif isinstance(value, str):
        found["entities"].update(match.group(0) for match in _ENTITY_RE.finditer(value) if match.group(0) not in services)
    return found


class Redactor:
    """Replaces everything personal in the export, see the module docstring."""

    def __init__(
        self,
        own_prefix: str,
        config: dict,
        words: list[str],
        services: set[str] | frozenset[str] = frozenset(),
        inputs: list[dict] | None = None,
        places: list[str] | None = None,
    ) -> None:
        # zone names and the other places trackers show, as zone_N: home stays apart from away
        names = sorted({name for name in (str(place).strip() for place in places or []) if name.lower() not in _NO_PLACE_STATES})
        self._places = {name: f"zone_{number}" for number, name in enumerate(names, 1)}
        # case matters, and the name stands alone: BattMind's own words ("work") and keys are not a zone called "Work"
        longest = sorted((name for name in names if len(name) >= 3), key=len, reverse=True)
        self._place_re = re.compile(r"(?<!\w)(" + "|".join(map(re.escape, longest)) + r")(?!\w)") if longest else None
        self.own_prefix = own_prefix
        self.services = services  # domain.service names that look like entity ids and are kept
        self.aliases: dict[str, str] = {}  # domain.object base -> alias base
        self._used: set[str] = set()
        self._collect_aliases(config)
        # entities of the blueprint automations are named after their input (after the config)
        for automation_inputs in inputs or []:
            for name, value in automation_inputs.items():
                for entity_id in sorted(_references(value, services)["entities"]):
                    domain, _, object_id = entity_id.partition(".")
                    if not self._own(domain, object_id):
                        self._alias(domain, object_id, str(name))
        words = sorted({word.strip() for word in words if word and len(word.strip()) >= 3}, key=len, reverse=True)
        self._words = re.compile(r"\b(" + "|".join(map(re.escape, words)) + r")\b", re.IGNORECASE) if words else None

    def _collect_aliases(self, node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for child_key, value in node.items():
                self._collect_aliases(value, str(child_key))
        elif isinstance(node, (list, tuple)):
            for index, value in enumerate(node, 1):
                self._collect_aliases(value, f"{key}_{index}")
        elif isinstance(node, str) and (match := _ENTITY_RE.fullmatch(node.strip())):
            name = re.sub(r"_entity_ids?(?=_\d+$|$)", "", key) or "entity"
            self._alias(match.group(1), match.group(2), name)

    def _alias(self, domain: str, object_id: str, name: str | None = None) -> str:
        suffix_match = _SUFFIX_RE.match(object_id)
        base, suffix = (suffix_match.group(1), suffix_match.group(2)) if suffix_match else (object_id, "")
        key = f"{domain}.{base}"
        if key not in self.aliases:
            alias = name.removesuffix(suffix) if name else f"entity_{len(self.aliases) + 1}"
            while f"{domain}.{alias}" in self._used:
                alias = f"{alias}_{len(self._used)}"
            self._used.add(f"{domain}.{alias}")
            self.aliases[key] = alias
        return f"{domain}.{self.aliases[key]}{suffix}"

    def _own(self, domain: str, object_id: str) -> bool:
        """Kept as they are: own entities, sun.sun and module names (sensor.py)."""
        return object_id == "py" or object_id.startswith(f"{self.own_prefix}_") or (domain == "sun" and object_id == "sun")

    def _entity(self, match: re.Match) -> str:
        domain, object_id = match.group(1), match.group(2)
        if self._own(domain, object_id) or match.group(0) in self.services:
            return match.group(0)
        return self._alias(domain, object_id)

    def _place(self, value: str) -> str:
        """Place names in a value (not in keys). Before text(): a person's name inside a zone name would break the match."""
        if value in self._places:
            return self._places[value]
        return self._place_re.sub(lambda match: self._places[match.group(1)], value) if self._place_re else value

    def text(self, value: str) -> str:
        value = _ENTITY_RE.sub(self._entity, value)
        value = _URL_RE.sub("<url>", value)  # before the e-mails: user:password@host is part of the URL
        value = _EMAIL_RE.sub("<email>", value)
        value = _BEARER_RE.sub(r"\1 <token>", value)
        value = _JWT_RE.sub("<token>", value)
        value = _MAC_RE.sub("<mac>", value)
        value = _IP_RE.sub("<ip>", value)  # before IPv6, which would take the first part of ::ffff:192.168.1.1
        value = _IPV6_RE.sub(_ipv6, value)
        value = _VIN_RE.sub("<vin>", value)
        value = _LOCAL_HOST_RE.sub("<host>", value)
        value = _URL_LOCAL_HOST_RE.sub("<host>", value)
        if self._words:
            value = self._words.sub(REDACTED, value)
        return value

    def key(self, key: Any) -> str:
        """Dict keys get the same treatment as text (e.g. overview snapshots keyed by the title)."""
        if not isinstance(key, str):
            key = key.isoformat() if isinstance(key, (datetime.date, datetime.time)) else str(key)
        return self.text(key)

    def value(self, value: Any, key: str = "") -> Any:
        lower = key.lower()
        if lower in _COORDINATE_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
            return round(value)
        if lower in _ROUNDED_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
            return round(value, _ROUNDED_KEYS[lower])
        if lower and _SENSITIVE_KEY_RE.search(lower) and value not in (None, "", [], {}):
            return REDACTED
        if isinstance(value, dict):
            return {self.key(k): self.value(v, k if isinstance(k, str) else "") for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset, deque)):
            return [self.value(item) for item in value]
        if isinstance(value, str):
            return value if lower in _TIME_ZONE_KEYS else self.text(self._place(value))
        if isinstance(value, (bool, int, float)) or value is None:
            return value
        if isinstance(value, datetime.datetime):
            return {"__dt__": value.isoformat()}
        if isinstance(value, datetime.date):
            return {"__date__": value.isoformat()}
        if isinstance(value, datetime.time):
            return {"__time__": value.isoformat()}
        if isinstance(value, datetime.timedelta):
            return str(value)
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            return self.value({field.name: getattr(value, field.name) for field in dataclasses.fields(value)}, key)
        return self.text(str(value))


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
        "status": {"started": coordinator.started, "last_job": dict(coordinator.last_job)},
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


def _download_link(hass: HomeAssistant, name: str) -> str | None:
    """Signed link to the file, valid for LINK_VALID (None without the http integration)."""
    try:
        from homeassistant.components.http.auth import async_sign_path

        return async_sign_path(hass, f"{VIEW_URL}/{name}", LINK_VALID)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("No download link for %s: %s", name, err)
        return None


async def async_notify_debug(hass: HomeAssistant, coordinator: BattMindCoordinator, name: str) -> None:
    """Notification with the download link and how to report the problem on GitHub."""
    version = (await async_get_integration(hass, DOMAIN)).version
    created = dt_util.now().strftime("%Y-%m-%d %H:%M")
    issue = f"{ISSUE_URL}?" + urlencode(
        {"template": ISSUE_TEMPLATE, "version": version, "ha_version": HA_VERSION, "when": created, "debug_file": name}
    )
    link = _download_link(hass, name)
    download = f'<a href="{link}" target="_blank" download="{name}">⬇️ {name}</a>' if link else f"`{DEBUG_DIR}/{name}`"
    persistent_notification.async_create(
        hass,
        coordinator.t("ui.debug.exported", download=download, file=f"{DEBUG_DIR}/{name}", issue=issue, hours=int(LINK_VALID.total_seconds() // 3600)),
        title=f"🐞BattMind ({coordinator.prefix})",
        notification_id=f"{coordinator.prefix}_debug_export",
    )


class DebugDownloadView(HomeAssistantView):
    """Download of a debug file (logged in, or the signed link of the notification)."""

    url = VIEW_URL + "/{name}"
    name = f"api:{DOMAIN}:debug"
    requires_auth = True

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app[KEY_HASS]
        if not _NAME_RE.match(name):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        path = os.path.join(debug_dir(hass), name)
        if not await hass.async_add_executor_job(os.path.isfile, path):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.FileResponse(
            path, headers={"Content-Disposition": f'attachment; filename="{name}"', "Content-Type": "application/gzip"}
        )
