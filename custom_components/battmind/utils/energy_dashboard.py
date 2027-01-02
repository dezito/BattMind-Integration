"""The sources of Home Assistant's Energy dashboard in one format, whatever the version of Home Assistant.

The same file is in BattMind and Cable Juice Planner: change both together, with tests/test_energy_dashboard.py.

Home Assistant 2027.1 changed the data of its energy manager: the list is ``sources`` instead of ``energy_sources``, a source
is told by its ``resource`` and ``type`` together (electricity + meter instead of grid) and ``power_config`` is now
``rate_config``. The other keys kept their names. The integration reads the format from before 2027.1, so the new one is
translated to it here; the older one is returned as it is. Nothing is written back.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# (resource, type) from Home Assistant 2027.1 -> the type before it (LEGACY_SOURCE_TYPES of its energy integration)
_TYPES = {
    ("electricity", "meter"): "grid",
    ("electricity", "production"): "solar",
    ("electricity", "storage"): "battery",
    ("electricity", "home"): "home",
    ("gas", "meter"): "gas",
    ("water", "meter"): "water",
    ("heat", "meter"): "heat",
}
KNOWN_TYPES = frozenset(_TYPES.values())  # a source of another type is one this does not understand


def _older_format(source: Any) -> Any:
    """One source in the format before 2027.1. What is no source (no mapping, no type) is left for the reader to refuse."""
    if not isinstance(source, Mapping) or "type" not in source:
        return source
    older = {key: value for key, value in source.items() if key not in ("resource", "rate_config")}
    kind = (source.get("resource"), source["type"])
    # an unknown pair never gets the name of a known type: a "home" of another resource is not the house's meter
    older["type"] = _TYPES.get(kind, f"{kind[0]} {kind[1]}")
    if "rate_config" in source:
        older["power_config"] = source["rate_config"]
    return older


def energy_dashboard_sources(data: Mapping[str, Any] | None) -> Any:
    """The sources in the energy manager's data (None: nobody set the dashboard up), in the format before 2027.1.

    Data with neither list raises: read as "no sources" a changed format would pass unnoticed. The sources themselves are not
    checked; that is up to the reader.
    """
    if data is None:
        return []
    if not isinstance(data, Mapping) or not ("sources" in data or "energy_sources" in data):
        raise ValueError("unexpected data of the Energy dashboard")
    if "sources" not in data:
        return data["energy_sources"] or []
    sources = data["sources"] or []
    return [_older_format(source) for source in sources] if isinstance(sources, list) else sources
