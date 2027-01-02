"""The anonymisation of the debug export."""
from __future__ import annotations

import dataclasses
import datetime
import ipaddress
import re
from collections import deque
from typing import Any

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
# services of these domains are named after the user's things (notify.mobile_app_<phone>, script.<name>)
NAMED_SERVICE_DOMAINS = {"notify", "script"}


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
