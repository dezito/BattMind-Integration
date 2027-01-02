"""The solar pages shared by the config flow and the options flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlowResult
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from ..const import default_options
from ..management.dependency_checks import solcast_flow_problems
from ..utils.solcast import solcast_endings_for_days
from ..utils.solar_sources import CONFIRMED_SOLAR_SOURCES, NO_SOLAR_SOURCE, SOLAR_SOURCES
from .schema import UNCONFIRMED_SUFFIX, ProviderSelector, forecast_selector, provider_of

# each choice of a solar forecast has its own solar page: a step id of its own gives it its own texts
SOLAR_PAGES = {"solcast_solar": "solar_solcast", "forecast_solar": "solar_forecast_solar", "helios_forecast": "solar_helios"}
# the Solcast page when every sensor the plan needs is ready: it says so, instead of an empty list of problems
SOLCAST_READY_PAGE = "solar_solcast_ready"


class SolarPages:
    """The solar pages, mixed into BattMindFlowPages."""

    async def async_step_solar_forecast_source(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Which solar forecast: the page before the solar page, whose sensor picker then offers that integration's sensors.

        The choice is not stored: it is read again from the platform of the forecast sensor. A sensor whose platform is not
        known (not in the entity registry, e.g. in a restored backup) is never cleared."""
        stored = self._options.get("forecast_entity_id") or ""
        platform = self._platform_of(stored)
        if user_input is not None:
            source = provider_of(str(user_input.get("solar_forecast_source") or NO_SOLAR_SOURCE))
            self._solar_source = source
            if source == NO_SOLAR_SOURCE or (platform is not None and platform != source):
                self._options["forecast_entity_id"] = ""  # no forecast, or a sensor of another source than the chosen one
            return await self._async_next()
        return self._show_solar_source()

    def _show_solar_source(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        stored = self._options.get("forecast_entity_id") or ""
        platform = self._platform_of(stored)
        # a value shows the label: the source's name, with the mark where nobody has confirmed it
        listed = {
            source: source if source == NO_SOLAR_SOURCE or source in CONFIRMED_SOLAR_SOURCES else source + UNCONFIRMED_SUFFIX
            for source in (NO_SOLAR_SOURCE, *SOLAR_SOURCES)
        }
        # a stored sensor of no forecast source (or one that is not known) preselects nothing: a guess would relabel it
        chosen = NO_SOLAR_SOURCE if not stored else platform if platform in SOLAR_SOURCES else None
        marker = vol.Required("solar_forecast_source", default=listed[chosen]) if chosen else vol.Required("solar_forecast_source")
        schema = vol.Schema(
            {
                marker: ProviderSelector(
                    selector.SelectSelectorConfig(options=list(listed.values()), mode=selector.SelectSelectorMode.LIST, translation_key="solar_forecast_sources")
                )
            }
        )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="solar_forecast_source" if chosen else "solar_forecast_source_unknown", data_schema=schema, errors=errors or {},
            description_placeholders={**self._placeholders(), "stored_sensor": stored},
        )

    async def async_step_solar_solcast(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_page("solar", user_input)

    def _solcast_waiting(self, forecast_entity: str) -> str:
        """What the Solcast sensors the plan needs still lack, "" when all are ready."""
        # all seven days while the Advanced page, where the days to plan are chosen, is still to come
        days = 7 if "advanced" in self._queue else int(self._options.get("days_to_predict") or default_options()["days_to_predict"])
        return solcast_flow_problems(self.hass, forecast_entity, solcast_endings_for_days(days))  # type: ignore[attr-defined]

    async def async_step_solar_forecast_source_unknown(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_solar_forecast_source(user_input)

    async def async_step_solar_solcast_ready(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_page("solar", user_input)

    async def async_step_solar_forecast_solar(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_page("solar", user_input)

    async def async_step_solar_helios(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_page("solar", user_input)

    def _platform_of(self, entity_id: str) -> str | None:
        """The integration of an entity in the entity registry, None when it is not known."""
        entry = er.async_get(self.hass).async_get(entity_id) if entity_id else None  # type: ignore[attr-defined]
        return entry.platform if entry else None

    def _solar_errors(self, values: dict[str, Any]) -> dict[str, str]:
        """The forecast sensor must be of the source chosen on the page before (an unknown platform is accepted)."""
        source = self._solar_source
        if source not in SOLAR_SOURCES:
            return {}
        entity_id = values.get("forecast_entity_id")
        if entity_id and self._platform_of(entity_id) not in (None, source):
            return {"forecast_entity_id": "forecast_wrong_source"}
        return {}

    def _solar_schema(self, schema: vol.Schema) -> vol.Schema:
        """The sensor picker offers the chosen source's sensors only. A stored sensor whose platform is not known keeps the
        picker of every source, so it can still be seen."""
        source = self._solar_source
        stored = self._options.get("forecast_entity_id") or ""
        if source not in SOLAR_SOURCES or (stored and self._platform_of(stored) is None):
            return schema
        return vol.Schema({key: forecast_selector(source) if key == "forecast_entity_id" else value for key, value in schema.schema.items()})

    async def async_step_solar(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("solar", user_input)
