"""The read-only AI lookup tools: the battery they are about, their arguments and the tool classes."""
from __future__ import annotations

import datetime
import logging
from typing import Any, Awaitable, Callable

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, is_battery_entry
from ..engine.appliance_advice import real_cost
from ..prices.currency import price_currency_of
from .data import MAX_RUN_HOURS, MAX_WITHIN_HOURS, MIN_RUN_KWH, MAX_RUN_KWH, _finite, _status, _plan, _cheapest, _savings

_LOGGER = logging.getLogger(__name__)

# The schema library of the running Home Assistant: probatio where llm uses it (its tools convert with probatio.to_openapi),
# else voluptuous (older versions).
if getattr(llm, "probatio", None) is not None:
    import probatio as _schema
else:
    import voluptuous as _schema

try:  # annotations exist in Home Assistant 2026.12 and later
    _ANNOTATIONS: Any = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)
except AttributeError:
    _ANNOTATIONS = None
_TOOL_RESULT = getattr(llm, "ToolResult", None)

# ---------------------------------------------------------------------- #
# Tools
# ---------------------------------------------------------------------- #

Handler = Callable[[HomeAssistant, dict[str, Any]], Awaitable[dict[str, Any]]]


def _battery_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """The loaded battery entries (not the main fuse, not a flexible load), in the order Home Assistant lists them."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED and is_battery_entry(entry) and getattr(entry, "runtime_data", None) is not None
    ]


def _select(entries: list[ConfigEntry], args: dict[str, Any]) -> tuple[list[ConfigEntry], dict[str, Any] | None]:
    """The batteries the question is about: all, or the one named (case ignored). An unknown name gives the valid names."""
    if not entries:
        return [], {"available": False, "reason": "not_loaded"}
    wanted = args.get("name")
    if not isinstance(wanted, str) or not wanted.strip():
        return entries, None
    matches = [entry for entry in entries if entry.title.casefold() == wanted.strip().casefold()]
    if not matches:
        return [], {"available": False, "reason": "unknown_name", "valid_names": [entry.title for entry in entries]}
    return matches, None


def _per_battery(hass: HomeAssistant, args: dict[str, Any],
                 build: Callable[[ConfigEntry, datetime.datetime, datetime.tzinfo, str | None], dict],
                 now: datetime.datetime | None = None) -> dict:
    entries, error = _select(_battery_entries(hass), args)
    if error is not None:
        return error
    if now is None:
        now = dt_util.now().replace(microsecond=0)  # whole seconds: a run that ends where the window ends still fits
    tz = dt_util.get_default_time_zone()
    answers = []
    for entry in entries:
        currency = price_currency_of(entry.options, hass.states.get, hass.config.currency)
        answers.append({"name": entry.title, **build(entry, now, tz, currency)})
    return {"batteries": answers}


async def _status_tool(hass: HomeAssistant, args: dict[str, Any]) -> dict[str, Any]:
    return _per_battery(hass, args, lambda entry, now, tz, currency: _status(entry.runtime_data, now, tz, currency))


async def _plan_tool(hass: HomeAssistant, args: dict[str, Any]) -> dict[str, Any]:
    return _per_battery(hass, args, lambda entry, now, tz, currency: _plan(entry.runtime_data, now, tz, currency))


async def _savings_tool(hass: HomeAssistant, args: dict[str, Any]) -> dict[str, Any]:
    return _per_battery(hass, args, lambda entry, now, tz, currency: _savings(entry.runtime_data, now, currency))


def _limit_from(args: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo) -> tuple[datetime.datetime | None, str | None]:
    """(the latest finish in UTC or None, an error code). A blank latest_finish is not given."""
    within = args.get("within_hours")
    if isinstance(within, str) and not within.strip():
        within = None  # a blank value is not given
    latest = args.get("latest_finish")
    latest = latest.strip() if isinstance(latest, str) else latest
    if within is not None and latest:
        return None, "give_within_hours_or_latest_finish_not_both"
    if within is not None:
        hours = _finite(within)
        if hours is None or not 0 < hours <= MAX_WITHIN_HOURS:
            return None, "invalid_within_hours"
        return (now + datetime.timedelta(hours=hours)).astimezone(datetime.timezone.utc), None
    if latest:
        try:
            parsed = dt_util.parse_datetime(str(latest))  # ValueError for an impossible date such as 30 February
        except ValueError:
            parsed = None
        if parsed is None:
            return None, "invalid_latest_finish"
        return (parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=tz)).astimezone(datetime.timezone.utc), None
    return None, None


def cheapest_start_request(args: dict[str, Any], now: datetime.datetime, tz: datetime.tzinfo) -> tuple[dict[str, Any] | None, str | None]:
    """The checked question of battmind_cheapest_start and of the battmind.cheapest_start action: ({"run_hours", "limit"}, None),
    or (None, the error code). The limit is the latest finish in UTC, or None. "energy_kwh" is only there when it was given."""
    run_hours = _finite(args.get("run_hours"))
    if run_hours is None or not 0 < run_hours <= MAX_RUN_HOURS:
        return None, "invalid_run_hours"
    limit, error = _limit_from(args, now, tz)
    if error is not None:
        return None, error
    request = {"run_hours": run_hours, "limit": limit}
    if args.get("energy_kwh") is not None:
        energy = _finite(args["energy_kwh"])
        if energy is None or not MIN_RUN_KWH <= energy <= MAX_RUN_KWH:
            return None, "invalid_energy_kwh"
        request["energy_kwh"] = energy
    return request, None


def cheapest_start_answer(hass: HomeAssistant, entries: list[ConfigEntry], request: dict[str, Any],
                          now: datetime.datetime, tz: datetime.tzinfo) -> dict[str, Any]:
    """The cheapest start of each entry (the same calculation for the tool and the action): {"batteries": [...]}."""
    answers = []
    for entry in entries:
        currency = price_currency_of(entry.options, hass.states.get, hass.config.currency)
        answers.append({"name": entry.title, **_cheapest(entry.runtime_data, now, tz, request["run_hours"], request["limit"], currency)})
    return {"batteries": answers}


async def async_cheapest_start_answer(hass: HomeAssistant, entries: list[ConfigEntry], request: dict[str, Any],
                                      now: datetime.datetime, tz: datetime.tzinfo) -> dict[str, Any]:
    """cheapest_start_answer(), and with an energy what the run really costs under each battery's plan ("real_cost"). That follows the
    plan for every start time, so it is not done on the event loop."""
    answer = cheapest_start_answer(hass, entries, request, now, tz)
    if (energy := request.get("energy_kwh")) is None:
        return answer
    for entry, battery in zip(entries, answer["batteries"]):
        if not battery["available"] and battery["reason"] in ("not_calculated_yet", "calculation_failed", "plan_stale"):
            cost = {"available": False, "reason": battery["reason"]}  # no plan to ask
        else:
            try:
                cost = await hass.async_add_executor_job(real_cost, entry.runtime_data.engine, now, request["run_hours"], energy, request["limit"])
            except Exception:  # noqa: BLE001
                _LOGGER.exception("The real cost of a run could not be calculated")
                cost = {"available": False, "reason": "error"}
        battery["real_cost"] = {"energy_kwh": energy, **cost}
    return answer


async def _cheapest_tool(hass: HomeAssistant, args: dict[str, Any]) -> dict[str, Any]:
    now = dt_util.now().replace(microsecond=0)  # one now for the whole call: the window, the start and the saving
    tz = dt_util.get_default_time_zone()
    request, error = cheapest_start_request(args, now, tz)
    if error is not None:
        return {"available": False, "reason": error}
    entries, error = _select(_battery_entries(hass), args)
    if error is not None:
        return error
    return await async_cheapest_start_answer(hass, entries, request, now, tz)


def _tool_specs() -> list[tuple[str, str, Any, Handler]]:
    name_field = {_schema.Optional("name", description="The battery's name as the answer lists it. Leave out for all batteries."): str}
    return [
        (
            "battmind_status",
            "Use for questions about what the home battery is doing now and why: the action now, the rules behind it, whether the "
            "battery is held, the battery level as measured at the last calculation, the battery level target the user has set and "
            "what it costs extra, and the price now. Read only.",
            _schema.Schema(name_field),
            _status_tool,
        ),
        (
            "battmind_plan",
            "Use for questions about the coming hours and days: per clock hour the buy and sell price (the buy price marked as a "
            "forecast or not), the planned action and the expected battery level at the end of the hour, up to 48 hours. Read only.",
            _schema.Schema(name_field),
            _plan_tool,
        ),
        (
            "battmind_cheapest_start",
            "Use when the user asks when to start something that runs for a number of hours, e.g. a dishwasher or a car. Finds the "
            "cheapest unbroken run of run_hours in the known prices (optionally ending before latest_finish or within within_hours) "
            "and compares it with starting now. Uses the buy price only. With energy_kwh it also gives real_cost: what the run really "
            "costs with the solar surplus and the home battery, and whether to start now or wait. Read only.",
            _schema.Schema(
                {
                    _schema.Required("run_hours", description="Hours the run lasts, e.g. 2.5."): _schema.All(
                        _schema.Coerce(float), _schema.Range(min=0.25, max=MAX_RUN_HOURS)
                    ),
                    _schema.Optional("energy_kwh", description="kWh the run uses, only when the user has said it. Never guess it."): _schema.All(
                        _schema.Coerce(float), _schema.Range(min=MIN_RUN_KWH, max=MAX_RUN_KWH)
                    ),
                    _schema.Optional("within_hours", description="The run must finish within this many hours from now."): _schema.All(
                        _schema.Coerce(float), _schema.Range(min=0.25, max=MAX_WITHIN_HOURS)
                    ),
                    _schema.Optional("latest_finish", description="The run must finish before this local time, ISO 8601."): str,
                    **name_field,
                }
            ),
            _cheapest_tool,
        ),
        (
            "battmind_savings",
            "Use for questions about the home battery's savings per month and in total (up to 13 months). These are figures BattMind "
            "has calculated; saved figures marked as estimated are estimates. Read only.",
            _schema.Schema(name_field),
            _savings_tool,
        ),
    ]


class _BattMindTool(llm.Tool):
    """One read-only tool: its handler reads the published results and never raises into the conversation."""

    def __init__(self, name: str, description: str, parameters: Any, handler: Handler) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters
        self.integration = DOMAIN
        if _ANNOTATIONS is not None:
            self.annotations = _ANNOTATIONS
        self._handler = handler

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext):
        try:
            data = await self._handler(hass, dict(tool_input.tool_args or {}))
            return _result(data)
        except Exception:  # noqa: BLE001 - a tool never raises into the conversation
            _LOGGER.debug("The BattMind tool %s failed", self.name, exc_info=True)
            return _result({"available": False, "reason": "error"}, error=True)


def _result(data: dict[str, Any], error: bool = False):
    if _TOOL_RESULT is None:  # Home Assistant before ToolResult: the plain object is the answer
        return data
    return _TOOL_RESULT(data=data, error=error)
