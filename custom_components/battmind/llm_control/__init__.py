"""The changing AI tools of BattMind: a second Home Assistant LLM API, off unless the user ticks it under the agent's settings.

Four tools, and nothing else: hold the battery from discharging for 5-180 minutes and release that hold (the source of an AI
assistant), and set or clear a period of extra consumption (kW or %, a start, an end; at most 20 kW or 300 %, at most 7 days).
Everything else stays out of reach: rules, limits, prices, the main fuse, the temperature safety and direct control of any device.

How a change is made: without confirmation a tool changes nothing and returns a preview (what changes, from what to what, until
when, what else it does, how to undo it) with a single-use code valid for 5 minutes, bound to these values, the tool, the
conversation agent, the platform and the user. A call with the code applies the previewed values after checking again: the
permission of the user on the entities the dashboard uses for the same change, the expiry, that the entry is still the loaded one,
the rate limit, and the state (a changed state gives a new preview). The write runs in a task the entry owns, so an unload waits
for it and a cancelled caller does not stop it; the state is read back and only then is the change reported as made. Home Assistant
cannot prove that a person said yes: the code only proves that there was a preview.

The state of the previews, the lock and the change log is in coordinator/control_state.py (no llm import). Registration: first step
of a battery entry's setup, kept over unload, reload and a failed setup, removed with the last battery entry (like llm_tools/).
"""
from .preview import SOURCE, KW, PERCENT, START, END, _local_time, _entity_ids
from .apply import _change
from .api import _ControlTool, async_add_battery_entry, async_remove_battery_entry

__all__ = [
    "SOURCE",
    "KW",
    "PERCENT",
    "START",
    "END",
    "_local_time",
    "_entity_ids",
    "_change",
    "_ControlTool",
    "async_add_battery_entry",
    "async_remove_battery_entry",
]
