"""The charge and sale marks of the price chart (dashboard/price_chart.yaml): each covers the price period its session or
sale is for (charge_periods / force_discharge_periods), not its whole hour; without those attributes the whole hour, as
before. The chart's own JavaScript runs in Node (skipped without it, like tests/test_frontend_js.py)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest
import yaml

from .test_frontend_js import RUNTIME

CHART = Path(__file__).resolve().parents[1] / "custom_components" / "battmind" / "dashboard" / "price_chart.yaml"
DAY = "2026-12-07"


def _generator(name: str) -> str:
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("name") == name and "data_generator" in node:
                found.append(node["data_generator"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(yaml.safe_load(CHART.read_text(encoding="utf-8")))
    assert len(found) == 1, (name, len(found))
    return found[0]


def _marks(tmp_path: Path, name: str, attributes: dict) -> dict[str, int]:
    """{"HH:MM": mark} of the series `name`, for 15 minute prices from 12:00 to 15:45."""
    runtime, env = RUNTIME
    rows = [{"time": f"{DAY}T{hour:02d}:{minute:02d}:00", "buy": 1.0, "sell": 0.5, "forecast": False} for hour in range(12, 16) for minute in (0, 15, 30, 45)]
    entity = {"attributes": attributes}
    hass = {"states": {"sensor.battmind_powerwall_action": {"attributes": {"price_chart": rows}}}}
    script = tmp_path / "marks.js"
    script.write_text(
        f"const entity = {json.dumps(entity)}; const hass = {json.dumps(hass)}; const start = new Date(0), end = new Date(0);\n"
        f"const points = (() => {{\n{_generator(name)}\n}})();\n"
        "console.log(JSON.stringify(points.map(([t, v]) => { const d = new Date(t); return [`${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`, v]; })));\n",
        encoding="utf-8",
    )
    result = subprocess.run([runtime, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=60, env=env, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    return dict(json.loads(result.stdout.strip().splitlines()[-1]))


@pytest.mark.skipif(RUNTIME is None, reason="Node is not installed (or set CARDS_JS_RUNTIME)")
def test_a_quarter_session_marks_its_quarter_and_an_hourly_sale_its_hour(tmp_path: Path) -> None:
    charge = _marks(tmp_path, "@@charge@@", {
        "charge_timestamps": [f"{DAY}T13:15:00"],
        # an element that is not a period (null, no end) is left out, not a script error
        "charge_periods": [None, {"start": f"{DAY}T12:00:00"}, {"start": f"{DAY}T13:15:00", "end": f"{DAY}T13:30:00"}],
    })
    assert [time for time, mark in charge.items() if mark] == ["13:15"], charge
    sale = _marks(tmp_path, "@@force_discharge@@", {
        "force_discharge_timestamps": [f"{DAY}T14:00:00"],
        "force_discharge_periods": [{"start": f"{DAY}T14:00:00", "end": f"{DAY}T15:00:00"}],
    })
    assert [time for time, mark in sale.items() if mark] == ["14:00", "14:15", "14:30", "14:45"], sale


@pytest.mark.skipif(RUNTIME is None, reason="Node is not installed (or set CARDS_JS_RUNTIME)")
def test_without_the_periods_a_mark_covers_its_hour(tmp_path: Path) -> None:
    charge = _marks(tmp_path, "@@charge@@", {"charge_timestamps": [f"{DAY}T13:15:00"]})
    assert [time for time, mark in charge.items() if mark] == ["13:00", "13:15", "13:30", "13:45"], charge
