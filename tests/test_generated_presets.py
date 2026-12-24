"""The chart presets of the cards file are generated from the dashboard template (tools/gen_presets.py).

The block must be up to date, and a preset card with the options the dashboard builder used must give the same chart as the generated
dashboard: tests/frontend/generated_parity.js compares them (series, axes, texts, sensors, code) in several languages, with another
prefix and with the optional sensors left out.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from custom_components.battmind.const import LANGUAGES, build_config
from custom_components.battmind.management.dashboard_build import external_entities, render_dashboard
from custom_components.battmind.utils.formatting import load_texts

from .test_engine import OPTIONS
from .test_frontend_js import CARDS, FRONTEND, RUNTIME

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "battmind"
_spec = importlib.util.spec_from_file_location("gen_presets", ROOT / "tools" / "gen_presets.py")
GEN = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(GEN)


# The names are what a user writes in `preset:`; a rename or a reorder of the template must not change them silently (add a name here, never edit one).
PRESET_NAMES = [
    "battery_forecast",
    "price",
    "economy_energy",
    "economy_prices",
    "savings_total",
    "cycles_savings",
    "sufficiency",
    "planned",
    "forecast",
    "forecast_weekday",
    "consumption_forecast",
    "solar_forecast",
    "price_forecast",
    "price_forecast_error",
    "loss",
    "efficiency_curve",
    "taper",
    "what_if_monthly",
    "what_if_module_payback",
    "what_if_module_monthly_modules",
    "what_if_solar_saved",
    "what_if_range_profit",
    "what_if_range_interval",
    "what_if_module_monthly_range",
    # parts of a chart (tools/gen_presets.py SPLITS)
    "price_only",
    "price_solar",
    "price_plan",
]


def test_the_preset_names_are_the_ones_users_write() -> None:
    presets, _ = GEN.preset_records()
    assert list(presets) == PRESET_NAMES


def test_a_part_of_a_chart_holds_the_series_and_axes_it_is_named_for() -> None:
    # written out, not derived: the parity test builds both sides with the same split, so a wrong index would pass it
    presets, texts = GEN.preset_records()
    expected = {
    "price_only": (["@@incl_taxes@@", "@@sell_price@@", "@@forecast@@"], ["price", "zone"], [0, 1]),
    "price_solar": (["@@solar_forecast@@"], ["solar"], [0]),
    "price_plan": (["@@incl_taxes@@", "@@sell_price@@", "@@forecast@@", "@@charge@@", "@@force_discharge@@"], ["price", "zone", "state"], [0, 1, 3, 4]),
    }
    assert list(expected) == [sp["name"] for sp in GEN.SPLITS[GEN.PREFIX]]
    for name, (series, axes, tooltip) in expected.items():
        record = presets[name]
        chart = GEN.chart_of({"kind": "template" if record.get("template") else "chart", "node": record["config"]})
        assert [s["name"] for s in chart["series"]] == series, name
        assert [a["id"] for a in chart["yaxis"]] == axes, name
        assert {s["yaxis_id"] for s in chart["series"]} <= set(axes), name
        assert chart["apex_config"].get("tooltip", {}).get("enabledOnSeries") == tooltip or tooltip is None, name
        assert all(f"preset_{name}" in texts[lang] for lang in texts if lang != "en-GB"), name
    # the part that is the solar forecast alone cannot be drawn without a forecast sensor: the card says so instead of showing a flat 0
    assert "solar_forecast" in presets["price_solar"]["need"]


def test_the_generated_presets_are_up_to_date() -> None:
    text, _ = GEN.current()
    assert GEN.merged(text) == text, "run python tools/gen_presets.py"


def test_every_chart_of_the_template_is_a_preset_with_a_text_in_every_language() -> None:
    presets, texts = GEN.preset_records()
    assert len(presets) == len(GEN.units(GEN.template())) + len(GEN.SPLITS.get(GEN.PREFIX, [])) and presets
    for lang in [lang for lang in LANGUAGES if lang != "en-GB"]:
        assert all(f"preset_{name}" in texts[lang] for name in presets), lang
    # the keys of every language are the same (English is the fallback only of en-GB, which holds just what differs)
    assert len({tuple(sorted(table)) for lang, table in texts.items() if lang != "en-GB"}) == 1


def _scenario(name: str, language: str, prefix: str, length: str = "km", **options) -> dict:
    # with a solar production sensor: without one the chart of the savings of the sun is not built (the template has it)
    config = build_config({**OPTIONS, "language": language, "production_entity_id": "sensor.solar", **options})
    mapping = external_entities(config)
    text = render_dashboard(config, prefix)
    built = GEN.units(yaml.safe_load(text))
    units = GEN.units(GEN.template())
    assert len(built) == len(units), "a chart of the template is missing in the built dashboard: the scenario must keep them all"
    presets, _ = GEN.preset_records()
    names = GEN.main_names(units, GEN.base_default(), GEN.NAMES.get(GEN.PREFIX, {}))
    span = f"{max(float(config['days_to_predict']) - 0.5, 0.5):g}d"
    values = {
        "price_unit": load_texts(language)["dashboard.valuta"], "refund": abs(config["prices"].get("refund", 0.0)) > 0,
        "soc": mapping["sensor.powerwall_charge"], "battery_power": mapping["sensor.powerwall_battery_now"],
        "price_sensor": mapping["sensor.price_chart_provider"], "solar_forecast": mapping["sensor.solcast_pv_forecast_forecast_today"],
    }
    charts = []
    # the parts of a chart (SPLITS) are compared with the same split of the built chart
    parts = [(GEN.split_unit(built[names.index(sp["parent"])], sp, load_texts(language)), sp["name"]) for sp in GEN.SPLITS.get(GEN.PREFIX, [])]
    unbuildable: list[str] = []
    for unit, preset in [*zip(built, names), *parts]:
        record = presets[preset]
        chosen = {o["name"]: values[o["name"]] for o in record.get("options", []) if values[o["name"]]}
        if any(n not in chosen for n in record.get("need", [])):
            unbuildable.append(preset)  # (cannot be drawn without it: the card says so, which the needs check of the script covers)
            continue
        if "@@forecast_span@@" in json.dumps(record["config"]):
            chosen["graph_span"] = span
        charts.append({"preset": preset, "entity": f"sensor.{prefix}_{record['entity']}", "options": chosen, "expected": GEN.cleaned(unit)})
    return {
        "unbuildable": unbuildable, "name": name, "language": language, "length": length, "charts": charts,
        # every sensor of the integration the dashboard names: the card finds its own sensor among them, as it does on a page of the user's own
        "sensors": sorted({c["entity"] for c in charts} | set(re.findall(rf"sensor\.{prefix}_[a-z0-9_]+", text))),
        # the plan sensor holds this many hours (the period of the plan charts follows it when the card names none)
        "flowHours": round((float(config["days_to_predict"]) - 0.5) * 24),
    }


SCENARIOS = [
    ("default", ("da", "battmind"), {}),
    ("english, another prefix", ("en", "house2"), {}),
    ("german, solar forecast and a refund", ("de", "battmind"), {"forecast_entity_id": "sensor.my_solcast_today", "refund": 0.2}),
    ("polish, no battery sensors", ("pl", "battmind"), {"powerwall_battery_level_entity_id": "", "powerwall_watt_flow_entity_id": ""}),
    ("ukrainian, a short forecast", ("uk", "battmind"), {"days_to_predict": 2}),
]


@pytest.mark.skipif(RUNTIME is None, reason="Node is not installed (or set CARDS_JS_RUNTIME)")
def test_a_preset_card_gives_the_chart_of_the_generated_dashboard(tmp_path: Path) -> None:
    scenarios = [_scenario(name, *args, **options) for name, args, options in SCENARIOS]
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"domain": DOMAIN, "scenarios": scenarios}), encoding="utf-8")
    runtime, env = RUNTIME
    result = subprocess.run(
        [runtime, str(FRONTEND / "generated_parity.js"), str(CARDS[0]), str(cases)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, cwd=FRONTEND, env=env, check=False,
    )
    failed = [line for line in result.stdout.splitlines() if line.startswith("FAILED")]
    assert result.returncode == 0 and not failed and not result.stderr.strip(), "\n".join(failed) + result.stderr[-600:]
    assert re.search(r"\d+ checks, 0 FAILED", result.stdout)
    assert "ok     the price unit is the card's own, else the currency" in result.stdout  # (not skipped)
    assert "ok     the plan chart is built when the plan arrives" in result.stdout  # (not skipped)
