"""What the dashboard tests share: a generated dashboard and a walk through its cards."""
from __future__ import annotations

from custom_components.battmind.const import build_config
from custom_components.battmind.management.dashboard_build import render_dashboard

from .engine_helpers import OPTIONS


def rendered(language: str, prefix: str = "battmind") -> str:
    return render_dashboard(build_config({**OPTIONS, "language": language}), prefix)


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


def _entities_by_heading(view: dict) -> dict[str, set[str]]:
    """The entity ids (without domain, prefix and what-if) shown beneath each heading of a view's sections."""
    groups: dict[str, set[str]] = {}
    for section in view["sections"]:
        heading = None
        for card in section.get("cards", ()):
            if card.get("type") in ("heading", "custom:battmind-heading-card"):
                heading = card["heading"]
            elif card.get("type") == "entities" and heading:
                for row in card["entities"]:
                    if isinstance(row, dict) and "entity" in row:
                        key = row["entity"].split(".", 1)[1].removeprefix("battmind_").removeprefix("what_if_")
                        groups.setdefault(heading, set()).add(key)
    return groups


SOLAR_FORECAST = {"production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_pv_forecast_forecast_today"}


def _weekday_forecast() -> dict:
    """A published consumption forecast: the last 7 and 30 days, and the 7 weekdays with Wednesday not recorded."""
    def errors(ema: float) -> dict:
        return {"days": 8, "hours": 192, "actual": 0.5, **{
            kind: {"mae": mae, "bias": 0.01, "relative": 0.1, "forecast": 0.5}
            for kind, mae in (("ema", ema), ("trend", 0.2), ("average", 0.3))
        }}
    weekdays = [{"weekday": 2, "days": 0} if day == 2 else {"weekday": day, **errors(0.1), "best": "ema"} for day in range(7)]
    return {"selected": "ema", "best": "ema", "manual": "ema", "auto": False, "auto_waiting": False, "auto_min_days": 7,
            "last_7": errors(0.1), "last_30": errors(0.1), "weekday_days": 56, "weekdays": weekdays}
