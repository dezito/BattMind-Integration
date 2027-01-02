"""The dashboard YAML of one BattMind instance."""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from homeassistant.const import __version__ as HA_VERSION

from ...const import FLEXIBLE_RUN_NOW_KEY, WHAT_IF_SOLAR_INPUTS, normalize_language
from ...utils.formatting import load_texts
from ...prices import price_chart_provider_name
from .template import template_text, external_entities, unsupported_entities
from .prune import STATUS_CARD, _prune, _drop_empty_groups, _drop_block, _drop_missing_live
from .flexible import FLEXIBLE_SECTION_HEADINGS, FlexibleView, _flexible_token, _add_flexible

DEBUG_VIEW = {"title": "Effekter", "path": "effekter", "icon": "mdi:creation", "strategy": {"type": "custom:battmind-effects"}}
_OWN_ENTITY = re.compile(r"\b(sensor|binary_sensor|switch|number|select|text|button|datetime|time)\.battmind_")
_PLACEHOLDER = re.compile(r"@@(\w+)@@")

DEBUG_BUTTON_SWITCH = "input_boolean.dezito_show_debug_button"


def _set_status_options(node: Any, invert: bool) -> None:
    """The status cards read the battery power with the sign of the battery setting (battery_power_invert)."""
    if isinstance(node, list):
        for item in node:
            _set_status_options(item, invert)
    elif isinstance(node, dict):
        if node.get("type") == STATUS_CARD:
            node["battery_power_invert"] = invert
        for value in node.values():
            _set_status_options(value, invert)


def _translate(node: Any, texts: dict[str, str]) -> Any:
    """Replace @@key@@ in every string with the dashboard text of the language (the key if missing)."""
    if isinstance(node, list):
        return [_translate(item, texts) for item in node]
    if isinstance(node, dict):
        return {key: _translate(value, texts) for key, value in node.items()}
    if isinstance(node, str) and "@@" in node:
        return _PLACEHOLDER.sub(lambda match: texts.get(f"dashboard.{match.group(1)}", match.group(1)), node)
    return node


class _Dumper(yaml.SafeDumper):
    """Keep the JavaScript templates readable: multi-line strings as literal blocks."""


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _represent_str)


def render_dashboard(
    config: dict[str, Any], prefix: str, existing: set[str] | None = None, currency: str | None = None,
    entry_id: str = "",
    forecast_platform: str | None = None,
    flexible: Sequence[FlexibleView] = (),
) -> str:
    """Build the dashboard YAML for one instance (blocking file I/O).

    existing: entity ids that exist in Home Assistant; the debug button is removed when its switch is not among them
    currency: hass.config.currency (None = the currency of the language's texts)
    forecast_platform: the integration of the solar forecast sensor (see external_entities)
    flexible: the enabled flexible loads that use this battery (flexible_views); none = no flexible section
    """
    mapping = external_entities(config, forecast_platform)
    template = yaml.safe_load(template_text())
    if not config["solar"]["entity_ids"]["forecast_entity_id"]:
        template = _drop_block(template, "@@section_solar_check@@")
    if not config["solar"]["entity_ids"]["production_entity_id"]:  # the saving of the solar panels is only counted with a production sensor
        template = _drop_block(template, "@@section_savings_total@@")
    if not any(FLEXIBLE_RUN_NOW_KEY in view.ids for view in flexible):  # no flexible load with a run-now entity: no section
        for heading in FLEXIBLE_SECTION_HEADINGS:
            template = _drop_block(template, heading)
    _set_status_options(template, bool(config["home"]["invert_powerwall_watt_flow_entity_id"]))
    texts = load_texts(normalize_language(config.get("language")), currency)
    # the link to the price provider report fills them in
    texts["dashboard.report_version"] = json.loads((Path(__file__).parent.parent.parent / "manifest.json").read_text(encoding="utf-8"))["version"]
    texts["dashboard.report_ha_version"] = HA_VERSION
    # one price chart for every price integration: it names the one whose buy sensor it watches
    texts["dashboard.price_provider"] = price_chart_provider_name(config["prices"]["entity_ids"])
    # the charts show the forecast period: days_to_predict minus the half day already passed
    texts["dashboard.forecast_span"] = f"{max(float(config['days_to_predict']) - 0.5, 0.5):g}d"
    if abs(config["prices"].get("refund", 0.0)):
        # the buy prices of the chart have it off (price_chart_rows); without a refund the label does not name one
        texts["dashboard.incl_taxes"] = texts["dashboard.incl_taxes_less_refund"]
    if not config["solar"]["entity_ids"]["forecast_entity_id"]:
        texts["dashboard.help_solar_caution"] = ""  # its switch is left out (external_entities)
    template = _translate(template, texts)
    if any(FLEXIBLE_RUN_NOW_KEY in view.ids for view in flexible):
        _add_flexible(template, flexible, texts)
    # the debug tab exists while its switch does (the same test as the debug badge's)
    if existing is not None and DEBUG_BUTTON_SWITCH in existing:
        template["views"].append(deepcopy(DEBUG_VIEW))
    missing = {source for source, target in mapping.items() if not target}
    if existing is not None and DEBUG_BUTTON_SWITCH not in existing:
        missing.add(DEBUG_BUTTON_SWITCH)
    # the rules the battery can't run (unsupported_actions) are off, so their switches and settings are hidden
    missing |= unsupported_entities(config)
    if not config["solar"]["entity_ids"]["production_entity_id"]:
        missing.update(WHAT_IF_SOLAR_INPUTS)
    _drop_missing_live(template, missing)
    content = yaml.dump(_drop_empty_groups(_prune(template, missing)), Dumper=_Dumper, allow_unicode=True, sort_keys=False, width=1000)

    replace = {source: target for source, target in mapping.items() if target and source != target}
    if replace:
        pattern = re.compile(r"(?<![\w.])(" + "|".join(map(re.escape, sorted(replace, key=len, reverse=True))) + r")(?!\w)")
        content = pattern.sub(lambda match: replace[match.group(1)], content)
    if prefix != "battmind":
        content = _OWN_ENTITY.sub(lambda match: f"{match.group(1)}.{prefix}_", content)
    # the flexible loads' own entity ids go in last: a prefix swap never touches them
    for index, view in enumerate(flexible):
        for key, entity_id in view.ids.items():
            content = content.replace(_flexible_token(index, key), entity_id)
    return content


def _write_if_changed(path: Path, content: str) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True
