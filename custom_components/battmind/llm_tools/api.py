"""The LLM API of the read-only tools and its registration, from the first battery entry until the last one is removed."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from ..const import DOMAIN, is_battery_entry
from .tools import _tool_specs, _BattMindTool

_LOGGER = logging.getLogger(__name__)

API_NAME = "BattMind"
API_PROMPT = (
    "You answer questions about the BattMind home battery integration with its tools only. The tools read the latest results "
    "BattMind has already calculated. These lookup tools change nothing: they never change a setting, start a calculation or control the battery. Answer in the "
    "user's language. Times are local times with their UTC offset: say them as local times. Never invent a number. When a tool "
    "says a value is unavailable, stale, not measured or not calculated yet, say so, give the reason, and give the times it "
    "gives (when the plan was calculated and when BattMind last checked). Prices marked as forecast are forecasts, not measured "
    "prices. Savings are figures BattMind has calculated; the ones marked as estimated are estimates. The cheapest start uses the "
    "buy price only (no solar, no battery loss or wear), except real_cost, which it gives when you give energy_kwh: what the run really "
    "costs with the solar surplus and the battery. Never guess the energy of an appliance: ask for it. When automation_test is true, the action now is the test of the user's "
    "automation, not the plan, and it has no rules."
)


class BattMindLLMAPI(llm.API):
    """The LLM API of BattMind: one instance per call, the same read-only tools."""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        tools = [_BattMindTool(name, text, parameters, handler) for name, text, parameters, handler in _tool_specs()]
        return llm.APIInstance(api=self, api_prompt=API_PROMPT, llm_context=llm_context, tools=tools)


# ---------------------------------------------------------------------- #
# Registration: from the first step of a battery's setup until the last battery is removed
# ---------------------------------------------------------------------- #

_DATA_KEY = f"{DOMAIN}_llm_unregister"


def async_add_battery_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Called first when a battery entry is set up. Registers the API once; never raises."""
    try:
        if hass.data.get(_DATA_KEY) is None:
            hass.data[_DATA_KEY] = llm.async_register_api(hass, BattMindLLMAPI(hass=hass, id=DOMAIN, name=API_NAME))
    except Exception:  # noqa: BLE001 - the AI tools never stop a setup
        _LOGGER.exception("Could not register the BattMind AI tools for %s", entry.entry_id)


def async_remove_battery_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Called when a battery entry is removed. The API goes only with the last battery entry; never raises."""
    try:
        others = [
            other for other in hass.config_entries.async_entries(DOMAIN)
            if other.entry_id != entry.entry_id and is_battery_entry(other)
        ]
        if others:
            return
        unregister = hass.data.pop(_DATA_KEY, None)
        if unregister is not None:
            unregister()
    except Exception:  # noqa: BLE001 - removing an entry never fails because of the AI tools
        _LOGGER.exception("Could not remove the BattMind AI tools")
