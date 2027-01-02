"""The price pages shared by the config flow and the options flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlowResult
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from ..const import ENTITY_OPTION_KEYS, PRICE_PROVIDER_KEYS, PRICE_PROVIDER_PRIORITY, default_options, price_scale
from ..prices import (
    detect_price_scale,
    DEFAULT_COUNTRY,
    default_providers,
    provider_errors,
    providers_for_country,
    unconfirmed_providers,
    provider_sections,
)
from .schema import (
    PRICE_PROVIDER_NAMES,
    PRICE_PROVIDERS,
    SELECTORS,
    REQUIRED_KEYS,
    UNCONFIRMED_SUFFIX,
    ProviderSelector,
    provider_of,
)


class PricePages:
    """The price pages, mixed into BattMindFlowPages."""

    def _apply_price_scale(self, suggest_fee: bool = False) -> None:
        """Store prices.price_scale from the unit of the price sensors (kept as it is when no sensor has a known unit).

        suggest_fee (the page of the fee, before it is shown): a new installation gets the default sell fee (0.03 kroner) and
        wear cost (0.1 kroner) in the price currency, so the user sees the amount that is stored. Not for an import or a
        restored backup (their own values stay) and not once the user has seen the page. For a new installation the
        thresholds follow on finish (_scale_money_defaults)."""
        previous = price_scale({"prices": {"price_scale": self._options.get("price_scale", 1.0)}})
        scale = detect_price_scale(self._options, self.hass.states.get)  # type: ignore[attr-defined]
        if scale is None:
            return
        self._options["price_scale"] = scale
        own_values = getattr(self, "_restore_backup", None) is not None or getattr(self, "_legacy_prefix", None) is not None
        if self._new_entry and not own_values and previous == 1.0 and scale != 1.0:
            self._kroner_defaults_scaled = True
            for key in ("sell_fee", "powerwall_wear_cost_per_kwh"):
                default = default_options()[key]
                if suggest_fee and self._options.get(key) == default:
                    self._options[key] = round(default * scale, 3)

    async def async_step_country(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The country of the prices: the page before the providers (the options have it on the General page).

        Home Assistant's country is suggested for a new entry; a restored backup or an import shows its own, as before."""
        own_values = getattr(self, "_restore_backup", None) is not None or getattr(self, "_legacy_prefix", None) is not None
        if user_input is not None:
            country = str(user_input.get("price_country") or DEFAULT_COUNTRY).upper()
            self._options["price_country"] = country
            if not own_values:
                self._providers = default_providers(country)
            return await self._async_next()
        country = self._options.get("price_country") if own_values else self.hass.config.country  # type: ignore[attr-defined]
        schema = vol.Schema({vol.Required("price_country", default=str(country or DEFAULT_COUNTRY).upper()): SELECTORS["price_country"]})
        return self.async_show_form(step_id="country", data_schema=schema, description_placeholders=self._placeholders())  # type: ignore[attr-defined]

    def _price_country(self) -> str:
        """The country of the prices (the country page of the config flow, the General page of the options): it decides which providers are offered."""
        return str(self._options.get("price_country") or DEFAULT_COUNTRY).upper()

    async def async_step_prices_stromligning_ready(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_page("prices_stromligning", user_input)

    async def async_step_prices_stromligning_missing(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_page("prices_stromligning", user_input)

    async def async_step_prices_stromligning_tariffs_ready(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_page("prices_stromligning_tariffs", user_input)

    async def async_step_prices_stromligning_tariffs_missing(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_page("prices_stromligning_tariffs", user_input)

    @staticmethod
    def _required_price_sensors(step: str, keys: list[str]) -> list[str]:
        """The sensors a price page can't do without."""
        return [key for key in keys if step.startswith("prices_") and key in REQUIRED_KEYS and key in ENTITY_OPTION_KEYS]

    async def async_step_price_provider(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {"base": self._price_error} if self._price_error else {}
        self._price_error = ""
        country = self._price_country()
        # only the providers that have prices in the country, in the order their prices are taken in (the lists follow it)
        offered = providers_for_country(country, PRICE_PROVIDER_PRIORITY)
        unconfirmed = unconfirmed_providers(country, offered)
        listed = {p: p + UNCONFIRMED_SUFFIX if p in unconfirmed else p for p in offered}  # the value shows 🧪
        if user_input is not None:
            picked = {provider_of(value) for part in provider_sections(offered) for value in user_input.get(part, {}).get("providers", [])}
            providers = [p for p in offered if p in picked]
            if not providers:
                errors["base"] = "no_price_provider"
            elif errors := provider_errors(country, providers):
                self._providers = providers
            else:
                self._providers = providers
                for provider, keys in PRICE_PROVIDER_KEYS.items():
                    if provider not in providers:
                        for key in keys:
                            self._options[key] = ""
                return await self._async_next()
        # what was chosen before stays as far as the country has it; nothing left starts as a new entry in the country does
        chosen = [p for p in self._providers if p in offered] or default_providers(country)
        # two sections, both open: the providers with a forecast, and those with published prices only
        fields = {
            vol.Required(part): section(
                vol.Schema(
                    {
                        vol.Required("providers", default=[listed[p] for p in names if p in chosen]): ProviderSelector(
                            selector.SelectSelectorConfig(
                                options=[listed[p] for p in names], multiple=True, mode=selector.SelectSelectorMode.LIST, translation_key="price_providers"
                            )
                        )
                    }
                ),
                {"collapsed": False},
            )
            for part, names in provider_sections(offered).items()
            if names
        }
        schema = vol.Schema(fields)
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="price_provider",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                **self._placeholders(),
                "country": country,
                # what the country does not have, so the user sees why a provider is missing from the list
                "unavailable": ", ".join(PRICE_PROVIDER_NAMES[p] for p in PRICE_PROVIDERS if p not in offered) or "–",
                # the order the prices are taken in, for the providers the country has
                "priority": " → ".join(PRICE_PROVIDER_NAMES[p] for p in offered),
            },
        )

    async def async_step_prices_energidataservice(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_energidataservice", user_input)

    async def async_step_prices_energypriceforecast(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_energypriceforecast", user_input)

    async def async_step_prices_spotforecast(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_spotforecast", user_input)

    async def async_step_prices_elprognos(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_elprognos", user_input)

    async def async_step_prices_wattcast(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_wattcast", user_input)

    async def async_step_prices_epexspot(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_epexspot", user_input)

    async def async_step_prices_gespot(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_gespot", user_input)

    async def async_step_prices_octopus(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_octopus", user_input)

    async def async_step_prices_nordpool(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_nordpool", user_input)

    async def async_step_prices_stromligning(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_stromligning", user_input)

    async def async_step_prices_stromligning_tariffs(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("prices_stromligning_tariffs", user_input)

    async def async_step_price_fees(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("price_fees", user_input)
