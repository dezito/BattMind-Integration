"""Generated sidebar dashboard: the bundled template mapped onto one BattMind instance.

The template (dashboard/battmind.yaml) is written for the prefix ``battmind`` and the
author's price/solar entities. The price chart, one for every price integration, is a file of its own
(dashboard/price_chart.yaml) that the template includes with a ``# @include`` line.
At setup it is rewritten for this config entry:

* own entities ``<platform>.battmind_*`` -> ``<platform>.<prefix>_*``
* external entities (Energi Data Service, Strømligning, Solcast) -> the configured ones
* cards bound to an external entity that is not configured are removed
* the switches and settings of rules that need an unsupported battery action are removed
* a group heading of the analysis or settings view left without sections below it is removed (``_drop_empty_groups``)
* ``@@key@@`` placeholders -> ``dashboard.key`` of texts/<language>.json (BattMind's language),
  ``@@forecast_span@@`` -> days_to_predict - 0.5 days,
  ``@@valuta@@`` / ``@@valuta_kwh@@`` -> the currency of Home Assistant (also the status card's ``price_unit``)
* the status card's ``battery_power_invert`` -> the battery's sign setting (``invert_powerwall_watt_flow_entity_id``);
  its ``live`` sensors are the template's battery level, battery power, house consumption and solar production sensors,
  mapped like any other entity (a sensor that is not configured is left out)
* the debug tab (``custom:battmind-effects``) is a view only while ``input_boolean.dezito_show_debug_button`` exists

The result is written to .storage and served as a Lovelace dashboard that can be edited in
the UI: once the user saves it, the saved copy is shown instead of the generated one until
it is reset (reset_dashboard button, or deleting the config in the raw configuration editor).
"""
from .template import TEMPLATE, expand_includes, template_text, external_entities, unsupported_entities
from .prune import _drop_empty_groups
from .flexible import FLEXIBLE_STATUSES, FLEXIBLE_REASONS, FlexibleView, flexible_views
from .render import DEBUG_BUTTON_SWITCH, render_dashboard
from .setup import (
    dashboard_url,
    custom_store,
    old_cards_issue,
    async_setup_dashboard,
    async_refresh_flexible_dashboards,
    async_listen_flexible_registry,
    clear_old_cards_issue,
    async_reset_dashboard,
    async_remove_dashboard_file,
)

__all__ = [
    "TEMPLATE",
    "expand_includes",
    "template_text",
    "external_entities",
    "unsupported_entities",
    "_drop_empty_groups",
    "FLEXIBLE_STATUSES",
    "FLEXIBLE_REASONS",
    "FlexibleView",
    "flexible_views",
    "DEBUG_BUTTON_SWITCH",
    "render_dashboard",
    "dashboard_url",
    "custom_store",
    "old_cards_issue",
    "async_setup_dashboard",
    "async_refresh_flexible_dashboards",
    "async_listen_flexible_registry",
    "clear_old_cards_issue",
    "async_reset_dashboard",
    "async_remove_dashboard_file",
]
