#!/usr/bin/env python3
"""Generate the chart presets of the bundled cards from the dashboard template.

The dashboard template (``dashboard/<domain>.yaml`` with its includes) stays the one source of every chart. This script turns each
chart of it into a preset of the chart card (``preset: <name>``), so a card on a page of the user's own needs a preset and a
sensor instead of the generators. The result is written between the markers ``generated presets`` in
``custom_components/<domain>/frontend/<prefix>-cards.js``; a test runs ``--check`` and fails when the file is out of date.

    python tools/gen_presets.py            write the block
    python tools/gen_presets.py --check    exit 1 when the block is not up to date
    python tools/gen_presets.py --list     list the charts found (index, name, sensor, externals, placeholders)

The same file is in BattMind and in Cable Juice Planner (it reads everything it needs from the repository).
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
LANGS = ("da", "en", "de", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
START = "/* ---- generated presets (tools/gen_presets.py): do not edit by hand ---- */"
END = "/* ---- end generated presets ---- */"
# the generated block sits just before the integration's texts join the shared tables
ANCHOR = "/* the integration's texts join the shared tables */"
OWN_DOMAINS = "sensor|binary_sensor|switch|number|select|text|button|time|datetime|event"
CHART_SUFFIX = "-chart-card"
TEMPLATE_SUFFIX = "-template-card"

# a placeholder of a text that the preset fills in itself (options of the card), not a text of the language
SPECIAL = {"valuta": "price_unit", "valuta_kwh": "price_unit", "forecast_span": "graph_span", "incl_taxes": "refund"}
# external sensors of the template (the builder maps them from the config entry) and the option that stands for them
EXTERNALS = {
    "sensor.powerwall_charge": "soc",
    "sensor.powerwall_battery_now": "battery_power",
}
# the Solcast day sensors: one option (today's sensor), the others end in the same way
SOLCAST = re.compile(r"^sensor\.solcast_pv_forecast_forecast_(today|tomorrow|day_[3-7])$")


def component() -> Path:
    found = [p for p in (ROOT / "custom_components").iterdir() if (p / "frontend").is_dir() and list((p / "frontend").glob("*-cards.js"))]
    if len(found) != 1:
        raise SystemExit(f"expected one component with a cards file, found {found}")
    return found[0]


COMP = component()
CARDS = next((COMP / "frontend").glob("*-cards.js"))
PREFIX = CARDS.name.removesuffix("-cards.js")


def base_default() -> str:
    match = re.search(r"baseDefault: '(\w+)'", CARDS.read_text(encoding="utf-8"))
    if not match:
        raise SystemExit("baseDefault is missing in SPEC")
    return match.group(1)


def template() -> dict:
    """The dashboard template with its includes (like management/dashboard_build.template_text)."""
    base = COMP / "dashboard"
    main = base / f"{COMP.name}.yaml"
    text = main.read_text(encoding="utf-8")

    def include(match: re.Match) -> str:
        indent = match.group(1)
        body = (base / match.group(2)).read_text(encoding="utf-8")
        return "\n".join(indent + line if line.strip() else line for line in body.rstrip("\n").split("\n"))

    return yaml.safe_load(re.sub(r"^([ ]*)# @include (\S+)$", include, text, flags=re.M))


def is_type(node, suffix: str) -> bool:
    return isinstance(node, dict) and str(node.get("type", "")).endswith(suffix)


def inner_chart(node) -> dict | None:
    """The chart card a template card holds: directly, or inside conditional cards."""
    while isinstance(node, dict) and node.get("type") == "conditional":
        node = node.get("card")
    # (the series of a chart in a template card may be a template of their own)
    return node if is_type(node, CHART_SUFFIX) else None


def units(tree) -> list[dict]:
    """Every chart of the template, in order: a chart card, or the template card around one."""
    found: list[dict] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if is_type(node, TEMPLATE_SUFFIX) and inner_chart(node.get("card")) is not None:
                found.append({"kind": "template", "node": node})
                return
            if is_type(node, CHART_SUFFIX):
                if isinstance(node.get("series"), list):  # (a history graph style chart has entities, not series)
                    found.append({"kind": "chart", "node": node})
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(tree)
    return found


def chart_of(unit: dict) -> dict:
    return inner_chart(unit["node"]["card"]) if unit["kind"] == "template" else unit["node"]


def dump(node) -> str:
    return json.dumps(node, ensure_ascii=False)


def title_key(unit: dict) -> str | None:
    header = chart_of(unit).get("header") or {}
    match = re.search(r"@@(\w+)@@", dump(header))
    return match.group(1) if match else None


def own_key(unit: dict, base: str) -> str | None:
    match = re.search(rf"\bsensor\.{re.escape(base)}_(\w+)", dump(unit["node"]))
    return match.group(1) if match else None


def externals(unit: dict, base: str) -> list[str]:
    ids = set(re.findall(rf"\b(?:{OWN_DOMAINS}|weather|sun)\.[a-z0-9_]+", dump(unit["node"])))
    return sorted(i for i in ids if not re.match(rf"\w+\.{re.escape(base)}_", i))


def placeholders(unit: dict) -> list[str]:
    return sorted(set(re.findall(r"@@(\w+)@@", dump(unit["node"]))))


def auto_name(key: str | None) -> str | None:
    if not key:
        return None
    return re.sub(r"(_chart)?_title$", "", key)


def main_names(tree_units: list[dict], base: str, names: dict[int, str]) -> list[str]:
    out = []
    for index, unit in enumerate(tree_units):
        name = names.get(index) or auto_name(title_key(unit))
        if not name:
            raise SystemExit(f"chart {index} has no title: give it a name in NAMES")
        out.append(name)
    if len(set(out)) != len(out):
        dupes = sorted({n for n in out if out.count(n) > 1})
        raise SystemExit(f"duplicate preset names {dupes}: give them names in NAMES")
    return out


# the names of the presets that the title of the chart does not give (index of the chart in the template -> name)
NAMES = {
    "battmind": {0: "battery_forecast", 17: "what_if_monthly", 18: "what_if_module_payback", 20: "what_if_solar_saved", 21: "what_if_range_profit", 22: "what_if_range_interval"},
    "cjp": {0: "battery_forecast"},
}
# the text of the dropdown for a chart without a title of its own (index -> key of the dashboard text)
LABELS = {
    "battmind": {17: "what_if_module_monthly_title", 18: "what_if_module_payback_title", 20: "what_if_solar_saved", 21: "what_if_chart", 22: "what_if_interval_chart"},
    "cjp": {},
}
# Charts that are a part of another chart, for a page of the user's own that needs one of them only: the parent's chart with some of
# its series (index in the parent's series list), the axes and per-series options that belong to them, and optionally a title of
# its own (key of an existing dashboard text). The dashboard keeps the whole chart; the template stays the one source.
# The names are user API (tests/test_generated_presets.py pins them): add a split at the end, never rename one.
SPLITS = {
    "battmind": [
        {"name": "price_only", "parent": "price", "keep": [0, 1, 3]},
        {"name": "price_solar", "parent": "price", "keep": [2], "title": "solar_forecast", "need": ["solar_forecast"]},
        {"name": "price_plan", "parent": "price", "keep": [0, 1, 3, 4, 5]},
    ],
    "cjp": [
        {"name": "price_only", "parent": "price", "keep": [0, 1, 3]},
        {"name": "price_solar", "parent": "price", "keep": [2], "title": "solar_forecast", "need": ["solar_forecast"]},
        {"name": "price_plan", "parent": "price", "keep": [0, 1, 3, 4]},
        {"name": "battery_level", "parent": "battery_forecast", "keep": [1, 2]},
        {"name": "battery_distance", "parent": "battery_forecast", "keep": [0], "title": "distance_per_day"},
    ],
}
# the dropdown text of a split that has no title of its own (one with a title uses that text); en-GB holds only what differs from English
SPLIT_LABELS = {
    "price_only": {"da": "Kun elpriser", "en": "Electricity prices only", "de": "Nur Strompreise", "pl": "Tylko ceny prądu", "uk": "Лише ціни на електроенергію", "nl": "Alleen elektriciteitsprijzen", "sv": "Endast elpriser", "nb": "Kun elpriser", "fr": "Uniquement les prix de l’électricité", "fi": "Vain sähkön hinnat", "es": "Solo precios de la electricidad", "it": "Solo prezzi dell’elettricità"},
    "price_plan": {
        "cjp": {"da": "Priser og ladeplan", "en": "Prices and charging plan", "de": "Preise und Ladeplan", "pl": "Ceny i plan ładowania", "uk": "Ціни та план заряджання", "nl": "Prijzen en laadplan", "sv": "Priser och laddplan", "nb": "Priser og ladeplan", "fr": "Prix et plan de recharge", "fi": "Hinnat ja lataussuunnitelma", "es": "Precios y plan de carga", "it": "Prezzi e piano di ricarica"},
        "battmind": {"da": "Priser og batteriplan", "en": "Prices and battery plan", "de": "Preise und Batterieplan", "pl": "Ceny i plan pracy baterii", "uk": "Ціни та план роботи батареї", "nl": "Prijzen en accuplan", "sv": "Priser och batteriplan", "nb": "Priser og batteriplan", "fr": "Prix et plan de batterie", "fi": "Hinnat ja akkusuunnitelma", "es": "Precios y plan de batería", "it": "Prezzi e piano della batteria"},
    },
    "battery_level": {"da": "Batteriniveau og opladning", "en": "Battery level and charging", "de": "Akkustand und Laden", "pl": "Poziom baterii i ładowanie", "uk": "Рівень батареї та заряджання", "nl": "Accustand en laden", "sv": "Batterinivå och laddning", "nb": "Batterinivå og lading", "fr": "Niveau de batterie et recharge", "fi": "Akun varaustaso ja lataus", "es": "Nivel de batería y carga", "it": "Livello della batteria e ricarica"},
}
# the options of a preset: the name is also the key in the config of the card
OPTIONS = {
    "price_unit": {"text": {}},
    "refund": {"boolean": {}},
    "soc": {"entity": {"domain": ["sensor", "number"]}},  # (a number: the simulated or virtual battery level of Cable Juice Planner)
    "battery_power": {"entity": {"domain": "sensor"}},
    "price_sensor": {"entity": {"domain": "sensor"}},
    "solar_forecast": {"entity": {"domain": "sensor"}},
    "charger_power": {"entity": {"domain": "sensor"}},
    "temp": {"entity": {"domain": "sensor"}},
}
# the x axis quantity of a chart (live_axis in the template; the dashboard builder gives the chart the one sensor it reads for it) -> the
# key of the chart's live sensors, which is also the option that names the sensor
LIVE_AXES = {"soc": "soc", "power": "charger_power", "temp": "temp"}
# keys of the chart that belong to the dashboard layout (the user's own page decides those)
LAYOUT_KEYS = ("view_layout", "grid_options", "layout_options", "visibility")
# texts that the preset fills in itself, and the ones it needs besides the @@placeholders@@
SELF_TEXTS = ("incl_taxes", "incl_taxes_less_refund")
# the unit of the car's distance: from the unit system of Home Assistant (km or mi), like the dashboard builder's distance argument
UNIT_PLACEHOLDERS = ("distance", "distance_kwh")
# a token {x} in a text the builder replaces by a value that only the integration's config knows: not supported in a preset
UNSUPPORTED_TOKENS = ("{price_correction_max}",)


def external_option(entity: str) -> str:
    """The option that stands for an external sensor of the template ("opt" or "opt~suffix" for the Solcast day sensors)."""
    if entity in EXTERNALS:
        return EXTERNALS[entity]
    if entity == "sensor.price_chart_provider":
        return "price_sensor"
    if match := SOLCAST.match(entity):
        return "solar_forecast" if match.group(1) == "today" else f"solar_forecast~{match.group(1)}"
    raise SystemExit(f"unknown external sensor {entity}: say which option stands for it (EXTERNALS / external_option)")


def deep_update(target: dict, source: dict) -> dict:
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            deep_update(target[key], value)
        else:
            target[key] = value
    return target


def language_json(lang: str) -> dict:
    """texts/<lang>.json over the English (like load_texts)."""
    data: dict = {}
    for name in dict.fromkeys(("en", lang)):
        path = COMP / "texts" / f"{name}.json"
        if path.is_file():
            deep_update(data, json.loads(path.read_text(encoding="utf-8")))
    return data


def derived_texts(data: dict, flat: dict[str, str]) -> dict[str, str]:
    """Dashboard texts the builder writes itself: Cable Juice Planner's name of the CJP column of What-if Scenario A by charging method."""
    methods = data.get("ui", {}).get("cheap_grid_charge_hours", {}).get("departure_plan", {}).get("method")
    source = COMP / "management" / "dashboard_build.py"
    found = re.search(r"WHAT_IF_OWN_METHODS = \(([^)]*)\)", source.read_text(encoding="utf-8")) if source.is_file() else None
    if not (methods and found and "what_if_col_cjp" in flat):
        return {}
    own = {part.strip().removeprefix("CHARGING_METHOD_").lower() for part in found.group(1).split(",") if part.strip()}
    return {f"what_if_cjp_{key}": name if key in own else f"{flat['what_if_col_cjp']} ({name})" for key, name in methods.items()}


def flat_texts(lang: str) -> dict[str, str]:
    """The dashboard texts of a language, English for what it lacks (like load_texts), and the ones the builder derives."""
    data = language_json(lang)
    flat = dict(data.get("dashboard", {}))
    flat.update(derived_texts(data, flat))
    return flat


def common_units(lang: str) -> dict[str, str]:
    """The units of the language the dashboard builder uses (ui.common.*): the kWh of the price unit, the car's distance units."""
    common: dict[str, str] = {}
    for name in dict.fromkeys(("en", lang)):
        path = COMP / "texts" / f"{name}.json"
        if path.is_file():
            common.update(json.loads(path.read_text(encoding="utf-8")).get("ui", {}).get("common", {}))
    per_kwh = common["valuta_kwh"]
    units = {"u_kwh": per_kwh[per_kwh.find("/") + 1:] if "/" in per_kwh else per_kwh}
    if "distance_kwh" in common:  # (Cable Juice Planner)
        units.update({"u_dist": common["distance_type"], "u_dist_kwh": common["distance_kwh"]})
    return units


def plain_label(text: str, units: dict[str, str]) -> str:
    """A dropdown text: the currency tokens leave no empty brackets."""
    # (a dropdown has no unit of the user's: the generic currency sign stands for it)
    text = text.replace("{valuta_kwh}", f"¤/{units['u_kwh']}").replace("{valuta}", "¤")
    text = text.replace("{distance_kwh}", units.get("u_dist_kwh", "km/kWh")).replace("{distance}", units.get("u_dist", "km"))
    return re.sub(r"\s*\(\s*\)", "", text).strip()


def series_entities(node) -> set[str]:
    """The entities of the series inside a node."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "series" and isinstance(value, list):
                found.update(s["entity"] for s in value if isinstance(s, dict) and isinstance(s.get("entity"), str))
            found |= series_entities(value)
    elif isinstance(node, list):
        for value in node:
            found |= series_entities(value)
    return found


def cleaned(unit: dict) -> dict:
    """The chart of a unit as a preset keeps it (the template card: variables, card and entities): no layout keys."""
    node = copy.deepcopy(unit["node"])
    for key in LAYOUT_KEYS:
        node.pop(key, None)
    if unit["kind"] == "template":
        node = {k: v for k, v in node.items() if k in ("variables", "card", "entities")}
        for holder in (node["card"], inner_chart(node["card"])):
            for key in LAYOUT_KEYS:
                holder.pop(key, None)
    return node


def split_label(name: str, lang: str) -> str:
    labels = SPLIT_LABELS[name]
    labels = labels.get(PREFIX, labels)
    return labels.get(lang) or labels["en"]


def split_unit(unit: dict, split: dict, texts: dict[str, str] | None = None) -> dict:
    """A unit with some of the series of its chart: the axes of the others, their per-series options and the tooltip's list follow.

    texts: the dashboard's texts when the unit is a built chart (its title is text, not a @@placeholder@@).
    """
    node = copy.deepcopy(unit["node"])
    chart = chart_of({"kind": unit["kind"], "node": node})
    series, keep = chart.get("series"), split["keep"]
    if not keep or len(set(keep)) != len(keep) or min(keep) < 0:
        raise SystemExit(f"split {split['name']}: keep must be a list of different series indexes: {keep}")
    if not isinstance(series, list) or max(keep) >= len(series):
        raise SystemExit(f"split {split['name']}: the series of {split['parent']} are not a list that holds {keep}")
    chart["series"] = [series[i] for i in keep]
    used = {s.get("yaxis_id") for s in chart["series"]}
    axes = chart.get("yaxis")
    if isinstance(axes, list):
        # (a series without an axis id sits on the first axis)
        chart["yaxis"] = [y for n, y in enumerate(axes) if y.get("id") in used or (n == 0 and None in used)]
    apex = chart.get("apex_config") or {}
    tip = apex.get("tooltip") or {}
    if isinstance(tip.get("enabledOnSeries"), list):
        tip["enabledOnSeries"] = [keep.index(i) for i in tip["enabledOnSeries"] if i in keep]
    for group in ("stroke", "markers", "fill"):
        for key, value in (apex.get(group) or {}).items():
            if isinstance(value, list) and len(value) == len(series):
                apex[group][key] = [value[i] for i in keep]
    if split.get("title"):
        title = texts[f"dashboard.{split['title']}"] if texts else f"@@{split['title']}@@"
        chart["header"] = {**(chart.get("header") or {}), "title": title}
    return {"kind": unit["kind"], "node": node}


def split_units(all_units: list[dict], names: list[str]) -> list[tuple[dict, dict]]:
    """(split, unit) of every split of this integration."""
    return [(sp, split_unit(all_units[names.index(sp["parent"])], sp)) for sp in SPLITS.get(PREFIX, [])]


def preset_records() -> tuple[dict[str, dict], dict[str, dict[str, str]]]:
    base = base_default()
    all_units = units(template())
    names = main_names(all_units, base, NAMES.get(PREFIX, {}))
    labels = LABELS.get(PREFIX, {})
    splits = split_units(all_units, names)
    parent_entity = {sp['name']: own_key(all_units[names.index(sp['parent'])], base) for sp, _ in splits}
    entries = [(name, unit, None) for name, unit in zip(names, all_units)] + [(sp['name'], unit, sp) for sp, unit in splits]
    en = flat_texts("en")
    presets: dict[str, dict] = {}
    keys: dict[str, str] = {}  # preset -> key of the text of its dropdown entry
    needed: set[str] = set(SELF_TEXTS)
    for index, (name, unit, split) in enumerate(entries):
        # (a part of a chart finds the integration by the sensor of its parent: it may read none of the integration's own)
        entity = parent_entity[name] if split else own_key(unit, base)
        if not entity:
            raise SystemExit(f"chart {index} ({name}) reads none of the integration's sensors")
        label = (split.get("title") if split else labels.get(index) or title_key(unit))
        if not label and not split or label and label not in en:
            raise SystemExit(f"chart {index} ({name}) has no dashboard text for its dropdown entry: {label}")
        if label:
            keys[name] = label
        ph = placeholders(unit)
        needed.update(p for p in ph if p not in SPECIAL and p not in UNIT_PLACEHOLDERS)
        if label:
            needed.add(label)
        options: list[str] = []
        used_externals: dict[str, str] = {}
        for ext in externals(unit, base):
            used_externals[ext] = external_option(ext)
            options.append(used_externals[ext].split("~")[0])
        if any(p in ph for p in ("valuta", "valuta_kwh")) or any("{valuta" in en.get(k, "") for k in ph + [label]):
            options.append("price_unit")
        if "incl_taxes" in ph:
            options.append("refund")
        node = cleaned(unit)
        axis = chart_of({"kind": unit["kind"], "node": node}).pop("live_axis", None)
        if axis:
            options.append(LIVE_AXES[axis])
        # what the chart cannot be built without: a sensor that is the entity of a series, and the price unit when a title names it
        need = [opt.split("~")[0] for ext, opt in used_externals.items() if ext in series_entities(node)]
        if any("{valuta" in en.get(k, "") for k in (label, title_key(unit)) if k):
            need.append("price_unit")
        record: dict = {"entity": entity}
        if options:
            record["options"] = [{"name": o, "selector": OPTIONS[o]} for o in dict.fromkeys(options)]
        if used_externals:
            record["externals"] = used_externals
        if split:
            need += split.get("need", [])
        if need:
            record["need"] = list(dict.fromkeys(need))
        if axis:
            record["live"] = LIVE_AXES[axis]
        if unit["kind"] == "template":
            record["template"] = True
        record["config"] = node
        presets[name] = record
    for k in sorted(needed):
        if any(token in en.get(k, "") for token in UNSUPPORTED_TOKENS):
            raise SystemExit(f"text {k} has a token the preset cannot fill in: {en[k]}")
    bad = sorted(k for k in needed if k.startswith("help_") or k.endswith("_explain"))
    if bad:
        raise SystemExit(f"texts {bad} are formatted by the dashboard builder (format_help_text): not supported in a preset")
    langs = list(LANGS) + (["en-GB"] if (COMP / "texts" / "en-GB.json").is_file() else [])
    texts: dict[str, dict[str, str]] = {}
    for lang in langs:
        flat = flat_texts(lang)
        missing = sorted(k for k in needed if k not in flat)
        if missing:
            raise SystemExit(f"{lang}: dashboard texts missing: {missing}")
        table = {k: flat[k] for k in sorted(needed)}
        common = common_units(lang)
        table.update(common)
        for name, label in keys.items():
            table[f"preset_{name}"] = plain_label(flat[label], common)
        for sp, _ in splits:
            if not sp.get("title"):
                table[f"preset_{sp['name']}"] = split_label(sp["name"], lang.split("-")[0])
        if lang == "en-GB":  # only what differs from English
            table = {k: v for k, v in table.items() if v != texts["en"][k]}
        texts[lang] = table
    return presets, texts


def js(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def block() -> str:
    presets, texts = preset_records()
    lines = [START, "Object.assign(SPEC.presets, {"]
    lines += [f"  {js(name)}: {js(record)}," for name, record in presets.items()]
    lines += ["});", "for (const [lang, add] of Object.entries({"]
    lines += [f"  {js(lang)}: {js(table)}," for lang, table in texts.items()]
    lines += ["})) PRESET_TXT[lang] = Object.assign(PRESET_TXT[lang] || {}, add);", END]
    return "\n".join(lines) + "\n"


def current() -> tuple[str, str]:
    """The cards file (newlines as \\n) and its newline style."""
    raw = CARDS.read_bytes().decode("utf-8")
    return raw.replace("\r\n", "\n"), "\r\n" if "\r\n" in raw else "\n"


def merged(text: str) -> str:
    new = block()
    if START in text:
        head, rest = text.split(START, 1)
        if END not in rest:
            raise SystemExit("the end marker of the generated presets is missing")
        tail = rest.split(END, 1)[1].lstrip("\n")
        return head + new + tail
    if text.count(ANCHOR) != 1:
        raise SystemExit(f"anchor not found exactly once: {ANCHOR}")
    return text.replace(ANCHOR, new + ANCHOR)


def listing() -> None:
    base = base_default()
    for index, unit in enumerate(found := units(template())):
        print(f"{index:3} {unit['kind']:8} title={title_key(unit)!s:42} sensor={own_key(unit, base)!s:22} ext={externals(unit, base)} ph={[p for p in placeholders(unit) if p in SPECIAL]}")
    print(len(found), "charts")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.list:
        listing()
        sys.exit(0)
    text, newline = current()
    new = merged(text)
    if args.check:
        if new != text:
            print(f"{CARDS.name}: the generated presets are out of date: run python tools/gen_presets.py")
            sys.exit(1)
        print("generated presets are up to date")
    elif new != text:
        CARDS.write_bytes(new.replace("\n", newline).encode("utf-8"))
        print(f"wrote {CARDS.name}")
    else:
        print("no change")
