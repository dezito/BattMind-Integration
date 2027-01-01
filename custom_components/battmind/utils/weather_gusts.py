"""The wind gusts of a weather entity's hourly forecast (Home Assistant's weather.get_forecasts), for the storm warning.

Only reads; what the gusts mean is decided in storm_gusts.py. Never raises: whatever the weather integration does, it is only a
forecast that is missing, with the reason in "problem".
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.components.weather import ATTR_FORECAST_TIME, ATTR_FORECAST_WIND_GUST_SPEED, ATTR_WEATHER_WIND_SPEED_UNIT, WeatherEntityFeature
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

from .storm_gusts import PROBLEM_FAILED, PROBLEM_MISSING, PROBLEM_NO_HOURLY, PROBLEM_UNAVAILABLE

_LOGGER = logging.getLogger(__name__)

GUST_TIMEOUT = 10


def has_hourly_forecast(state: State | None) -> bool | None:
    """Whether the weather entity has an hourly forecast, None when it can't be told now (no state, or one without the features)."""
    features = state.attributes.get(ATTR_SUPPORTED_FEATURES) if state is not None and state.state != "unavailable" else None
    return bool(features & WeatherEntityFeature.FORECAST_HOURLY) if isinstance(features, int) else None


def _answer(entity_id: str, **values: Any) -> dict[str, Any]:
    return {"entity_id": entity_id, "unit": None, "problem": None, "fetched": None, "rows": [], **values}


async def async_gust_forecast(hass: HomeAssistant, entity_id: str, hourly: list | None = None, timeout: float = GUST_TIMEOUT) -> dict[str, Any]:
    """{"entity_id", "unit", "problem", "fetched" (epoch seconds), "rows": [[time, gust]]}: the gusts in the unit of the entity.

    hourly: the entity's hourly forecast when the caller has just read it (it is then not read again)."""
    state = hass.states.get(entity_id)
    if state is None:
        # an entity that is still in the registry comes back (its integration is starting or is reloaded)
        return _answer(entity_id, problem=PROBLEM_UNAVAILABLE if er.async_get(hass).async_get(entity_id) else PROBLEM_MISSING)
    if state.state == "unavailable":
        return _answer(entity_id, problem=PROBLEM_UNAVAILABLE)
    if has_hourly_forecast(state) is False:
        return _answer(entity_id, problem=PROBLEM_NO_HOURLY)
    if not hourly:
        try:
            async with asyncio.timeout(timeout):
                response = await hass.services.async_call(
                    "weather", "get_forecasts", {"entity_id": entity_id, "type": "hourly"}, blocking=True, return_response=True,
                )
            hourly = list((response or {}).get(entity_id, {}).get("forecast") or [])
        except Exception as err:  # noqa: BLE001 - whatever the weather integration does, it is only a missing forecast
            _LOGGER.debug("No hourly forecast from %s: %s", entity_id, err)
            hourly = []
    if not hourly:
        return _answer(entity_id, problem=PROBLEM_FAILED)
    return _answer(
        entity_id,
        unit=state.attributes.get(ATTR_WEATHER_WIND_SPEED_UNIT),
        fetched=time.time(),
        rows=[[row.get(ATTR_FORECAST_TIME), row.get(ATTR_FORECAST_WIND_GUST_SPEED)] for row in hourly if isinstance(row, dict)],
    )
