"""Read-only AI lookup tools for Home Assistant's conversation agents (the LLM API of the integration).

A user who ticks BattMind under the APIs of an AI conversation agent can ask about the battery ("why isn't it charging?", "when
should I start the dishwasher?"). The tools only read what BattMind has already published: the action and its rules, the plan's
periods and prices, the measured battery level and the saved analysis. They never call a service, change a setting, start a
calculation or write anything.

Registration: the API is registered as the first step of setting up a battery entry, and stays registered over unload, reload
and a failed setup (the tools then answer ``not_loaded``). It is removed only when the last battery entry is removed
(``async_remove_entry``). The main fuse and a flexible load do not count. Nothing here may raise into the setup.

Times: the price rows are naive local wall-clock times. The cheapest start works in UTC: each row is one real interval, mapped
with the first pass of a repeated hour (the chart holds one row for it, see prices/chart_rows.py). The figures of a plan are read
on the event loop, which is where the coordinator's published data changes.
"""
from .data import (
    PLAN_MAX_ROWS,
    MAX_RUN_HOURS,
    MAX_WITHIN_HOURS,
    MIN_RUN_KWH,
    MAX_RUN_KWH,
    _Period,
    _Slot,
    periods_from_rows,
    slots_from_periods,
    cheapest_run,
    expected_levels,
    _action_lookup,
    _level_target,
    _status,
    _plan,
    _savings,
)
from .tools import _battery_entries, _select, _limit_from, cheapest_start_request, async_cheapest_start_answer, _tool_specs
from .api import _DATA_KEY, async_add_battery_entry, async_remove_battery_entry

__all__ = [
    "PLAN_MAX_ROWS",
    "MAX_RUN_HOURS",
    "MAX_WITHIN_HOURS",
    "MIN_RUN_KWH",
    "MAX_RUN_KWH",
    "_Period",
    "_Slot",
    "periods_from_rows",
    "slots_from_periods",
    "cheapest_run",
    "expected_levels",
    "_action_lookup",
    "_level_target",
    "_status",
    "_plan",
    "_savings",
    "_battery_entries",
    "_select",
    "_limit_from",
    "cheapest_start_request",
    "async_cheapest_start_answer",
    "_tool_specs",
    "_DATA_KEY",
    "async_add_battery_entry",
    "async_remove_battery_entry",
]
