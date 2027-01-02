"""Pages shared by the config flow and the options flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlowResult
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from ..const import FLOW_STEPS, OPTIONS_MENU
from ..management.dependency_checks import NOTHING, disabled_sensors, sensors_registered
from ..prices import (
    STROMLIGNING_PAGE_PREFIXES,
    STROMLIGNING_PLATFORM,
    STROMLIGNING_UNUSED_PREFIXES,
    has_stromligning_sell_prices,
    price_currency_errors,
    price_sensor_errors,
    providers_for_country,
)
from ..utils.cjp import cjp_charger_power_entities
from ..utils.solar_sources import SOLAR_SOURCES
from ..utils.storm_gusts import GUST_DEFAULT_LIMIT, GUST_LIMITS, hourly_gusts, shown_speed, shown_unit, to_ms
from ..utils.weather_gusts import async_gust_forecast, has_hourly_forecast
from .detection import Detection, async_detect, evidence_placeholders, verdict_values
from .schema import (
    BOOLEAN,
    ENERGIDATASERVICE_URL,
    PRICE_PROVIDERS,
    SPOT_PRICE_PROVIDERS,
    build_schema,
    normalize_input,
    validate_step,
)
from .pages_prices import PricePages
from .pages_solar import SOLAR_PAGES, SOLCAST_READY_PAGE, SolarPages

# the sensors the suggestions are made from; they are only made again when one of them was changed in this session
DETECTION_SENSORS = ("power_consumption_entity_id", "powerwall_watt_flow_entity_id", "powerwall_battery_level_entity_id")
REDETECT = "redetect"  # a switch of the review page, not an option


class BattMindFlowPages(PricePages, SolarPages):
    """Pages shared by the config flow and the options flow.

    The subclass sets ``self._options`` (flat option dict), ``self._queue`` (remaining
    page ids) and implements ``_async_finish``.
    """

    _options: dict[str, Any]
    _queue: list[str]
    _providers: list[str]
    # the solar forecast chosen on the page before the solar page (not stored); None when that page was not shown
    _solar_source: str | None = None
    # why the price provider page is shown again (a price page was sent without a required sensor)
    _price_error: str = ""
    # the price page last sent without required sensors, and which: sent again like that, it leads back to the providers
    _price_warned: tuple[str, ...] = ()
    # what the Solcast page last shown listed as not ready
    _solcast_shown: str = ""
    # the three sensors as they were when the options were loaded (restored, imported, stored), and what was found for a set
    _baseline: tuple[str, ...]
    _baseline_sign: bool = False  # the sign the options had then: the stored one, not what the form says now
    _detections: dict[tuple[str, ...], Detection]

    def _detection_sensors(self) -> tuple[str, ...]:
        return tuple(self._options.get(key) or "" for key in DETECTION_SENSORS)

    def _set_baseline(self) -> None:
        """The sensors in the options now are not 'changed': what was stored, restored or imported is not detected again."""
        self._baseline = self._detection_sensors()
        self._baseline_sign = bool(self._options.get("invert_powerwall_watt_flow_entity_id"))

    def _page_enabled(self, step: str) -> bool:
        if step == "prices_energidataservice":
            return "energidataservice" in self._providers
        if step == "prices_energypriceforecast":
            return "energypriceforecast" in self._providers
        if step in ("prices_spotforecast", "prices_elprognos", "prices_wattcast", "prices_epexspot", "prices_gespot", "prices_octopus", "prices_nordpool"):
            return step.removeprefix("prices_") in self._providers
        if step == "prices_stromligning":
            return "stromligning" in self._providers
        if step == "prices_stromligning_tariffs":
            return "stromligning" in self._providers and has_stromligning_sell_prices(self._options)
        if step == "weather":
            return bool(self._options.get("production_entity_id"))
        if step == "storm_gusts":
            return bool(self._options.get("storm_gust_entity_id"))
        return True

    async def _async_next(self) -> ConfigFlowResult:
        while self._queue:
            step = self._queue.pop(0)
            if self._page_enabled(step):
                return await getattr(self, f"async_step_{step}")()
        return await self._async_finish()

    async def _async_finish(self) -> ConfigFlowResult:
        raise NotImplementedError

    # True while a new entry is made (not changed): the defaults that are amounts of money follow the price currency then
    _new_entry: bool = False

    # set when a new entry's prices are not in kroner: the starting values of the price rise thresholds are scaled on finish
    _kroner_defaults_scaled = False

    def _placeholders(self) -> dict[str, str]:
        return {}

    def _notify_services(self) -> list[str]:
        """The notify services and notify entities that can take a push notification ("notify.<name>"): not send_message (it needs an
        entity) and not persistent_notification (that is the bell, not a push)."""
        services = self.hass.services.async_services().get("notify", {})  # type: ignore[attr-defined]
        entities = self.hass.states.async_entity_ids("notify")  # type: ignore[attr-defined]
        return sorted({
            *(f"notify.{name}" for name in services if name not in ("send_message", "persistent_notification")),
            *entities,
        })

    def _page_keys(self, step: str) -> list[str]:
        """The fields of a page; the fee page also asks for the VAT and the surcharge when a wholesale price provider is chosen."""
        keys = FLOW_STEPS[step]
        if step == "price_fees" and any(name in self._providers for name in SPOT_PRICE_PROVIDERS):
            return [*keys, "spot_vat", "spot_surcharge"]
        return keys

    async def _async_page(self, step: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        keys = self._page_keys(step)
        if step == "solar" and self._solar_source not in SOLAR_SOURCES:
            keys = [key for key in keys if key != "forecast_entity_id"]  # no forecast: the page before cleared it
        errors: dict[str, str] = {}
        if step == "price_fees" and user_input is None:
            self._apply_price_scale(suggest_fee=True)  # the price pages are done: the fee suggestion follows the currency
        values_for_form = dict(self._options)
        if user_input is not None:
            values = normalize_input(keys, user_input)
            errors = validate_step(step, values)
            if step == "solar":
                errors = {**self._solar_errors(values), **errors}
            if step == "storm" and values.get("storm_gust_entity_id") and has_hourly_forecast(self.hass.states.get(values["storm_gust_entity_id"])) is False:  # type: ignore[attr-defined]
                errors["storm_gust_entity_id"] = "weather_no_hourly"
            if step.startswith("prices_"):
                get_state = self.hass.states.get  # type: ignore[attr-defined]
                registry = er.async_get(self.hass)  # type: ignore[attr-defined]
                unique_id_of = lambda entity_id: getattr(registry.async_get(entity_id), "unique_id", None)  # noqa: E731
                errors = {**price_currency_errors({**self._options, **values}, keys, get_state), **price_sensor_errors(values, get_state, unique_id_of), **errors}
            missing = [key for key in self._required_price_sensors(step, keys) if not values.get(key)]
            warned, self._price_warned = self._price_warned, (step, *missing) if missing else ()
            if missing:
                errors = {key: value for key, value in errors.items() if key not in missing}
                if not errors and warned == self._price_warned:
                    # back to the providers, then every price page of the choice again: never past a required sensor
                    self._price_warned = ()
                    self._options.update(values)
                    self._queue = [*OPTIONS_MENU["prices"][1:], *(page for page in self._queue if page not in OPTIONS_MENU["prices"])]
                    self._price_error = "price_sensor_not_chosen"
                    return await self.async_step_price_provider()
                # the first time the page stays, so a forgotten field costs nothing; the field says how to leave
                errors.update(dict.fromkeys(missing, "price_sensor_required"))
            if not errors and step == "solar" and self._solar_source == "solcast_solar" and values.get("forecast_entity_id"):
                # the page judged the sensor it showed: another one that lacks something else is shown once, it never blocks
                waits = self._solcast_waiting(values["forecast_entity_id"])
                if waits and waits != self._solcast_shown:
                    errors = {"base": "solcast_check_again"}
            if not errors and step == "solar" and self._solar_source in SOLAR_SOURCES and not values.get("forecast_entity_id"):
                # no sensor of the chosen forecast: back to the choice (a flow has no back button), the page's values kept
                self._options.update(values)
                self._queue.insert(0, "solar")
                return self._show_solar_source({"base": "forecast_sensor_missing"})
            if not errors:
                previous_country = self._price_country()
                self._options.update(values)
                if step == "general" and not self._new_entry and self._price_country() != previous_country and set(self._providers) - set(providers_for_country(self._price_country(), PRICE_PROVIDERS)):
                    # the country was changed and a chosen provider has no prices in the new one: the price pages follow, to choose again
                    self._queue = list(OPTIONS_MENU["prices"])
                return await self._async_next()
            values_for_form.update(values)
        data_schema = build_schema(
            keys,
            values_for_form,
            self.hass.config.currency,  # type: ignore[attr-defined]
            self._notify_services() if step == "notifications" else None,
        )
        if step == "solar":
            data_schema = self._solar_schema(data_schema)
        required = self._required_price_sensors(step, keys)
        if required:
            # optional in the form, so the page can be sent without them (see above)
            data_schema = vol.Schema({
                vol.Optional(str(key), description=key.description) if str(key) in required else key: field
                for key, field in data_schema.schema.items()
            })
        shown = SOLAR_PAGES.get(self._solar_source, step) if step == "solar" else step
        solcast_waits = ""
        if shown == SOLAR_PAGES["solcast_solar"]:
            solcast_waits = self._solcast_waiting(values_for_form.get("forecast_entity_id") or "")
            self._solcast_shown = solcast_waits
            shown = shown if solcast_waits else SOLCAST_READY_PAGE
        stromligning_off = ""
        if step in STROMLIGNING_PAGE_PREFIXES:
            # a page of its own for "all enabled" and for "none found": an empty list of disabled ones would not say which
            prefixes = STROMLIGNING_PAGE_PREFIXES[step]
            stromligning_off = disabled_sensors(self.hass, STROMLIGNING_PLATFORM, prefixes, STROMLIGNING_UNUSED_PREFIXES)  # type: ignore[attr-defined]
            if not sensors_registered(self.hass, STROMLIGNING_PLATFORM, prefixes, STROMLIGNING_UNUSED_PREFIXES):  # type: ignore[attr-defined]
                shown = f"{step}_missing"
            elif stromligning_off == NOTHING:
                shown = f"{step}_ready"
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id=shown,
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                **self._placeholders(),
                "eds_url": ENERGIDATASERVICE_URL,
                # the chargers BattMind leaves out of the house consumption by itself (the consumption page)
                "cjp_chargers": ", ".join(cjp_charger_power_entities(self.hass)) or "–",  # type: ignore[attr-defined]
                # the disabled sensors of Strømligning on its pages (the picker can't offer them), and what the Solcast sensors lack
                "stromligning_disabled": stromligning_off,
                "solcast_problems": solcast_waits,
            },
        )

    async def async_step_detection_review(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The battery sign and what the consumption includes, suggested from the recorder for the chosen sensors.

        Only looked up when one of the three sensors was changed in this session (or the user asks), so an import, a
        restored backup or stored options keep their values. What the history cannot decide keeps its current value.
        """
        keys = FLOW_STEPS["detection_review"]
        if user_input is not None and not user_input.get(REDETECT):
            self._options.update(normalize_input(keys, user_input))
            return await self._async_next()
        if user_input is not None:
            self._options.update(normalize_input(keys, user_input))
        sensors = self._detection_sensors()
        changed = sensors != self._baseline
        detection = self._detections.get(sensors)
        if all(sensors) and (user_input is not None or (changed and detection is None)):
            # a sign set before is only trusted for the sensor it was set for
            trusted = self._baseline_sign if sensors[1] == self._baseline[1] and self._baseline[1] else None
            detection = await async_detect(self.hass, sensors[0], sensors[1], sensors[2], trusted, None, self._left_out_consumers())
            if detection.reason not in ("timeout", "error"):  # these are tried again at the next visit
                self._detections[sensors] = detection
            self._options.update(verdict_values(detection))
        schema = build_schema(keys, self._options, self.hass.config.currency)  # type: ignore[attr-defined]
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="detection_review",
            data_schema=vol.Schema({**schema.schema, vol.Optional(REDETECT, default=False): BOOLEAN}),
            errors={"base": f"detection_{detection.reason}"} if detection and detection.reason else {},
            description_placeholders={**self._placeholders(), **evidence_placeholders(detection)},
        )

    def _left_out_consumers(self) -> list[str]:
        """What the engine leaves out of the house consumption, so the suggestions are read from the same number: the ignored
        ones and - only when the option is on, as in the engine - the chargers of Cable Juice Planner."""
        ignored = self._options.get("ignore_consumption_from_entity_ids") or []
        chargers = cjp_charger_power_entities(self.hass) if self._options.get("ignore_cjp_chargers", True) else []  # type: ignore[attr-defined]
        return [*([ignored] if isinstance(ignored, str) else ignored), *chargers]

    async def async_step_general(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("general", user_input)

    async def async_step_battery_entities(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("battery_entities", user_input)

    async def async_step_battery_specs(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("battery_specs", user_input)

    async def async_step_battery_actions(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("battery_actions", user_input)

    async def async_step_grid_fuse(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("grid_fuse", user_input)

    async def async_step_consumption(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("consumption", user_input)

    async def async_step_weather(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("weather", user_input)

    async def async_step_storm(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("storm", user_input)

    # the limit and the unit the page of the gusts was last shown with
    _gust_shown: tuple[float, str] = (GUST_DEFAULT_LIMIT, "m/s")

    async def async_step_storm_gusts(self, user_input=None) -> ConfigFlowResult:
        """The gust limit, in the unit of the weather entity and stored in m/s, with the strongest gust its forecast has now: "–" says
        that it has none, before the user relies on it."""
        if user_input is not None:
            limit, unit = self._gust_shown
            if (value := float(user_input["storm_gust_limit"])) != limit:  # (left as it is: the stored one is not rounded)
                # (the lowest and the highest that can be entered are rounded to whole mph or kn: a little outside the limits in m/s)
                self._options["storm_gust_limit"] = min(max(to_ms(value, unit), GUST_LIMITS[0]), GUST_LIMITS[1])
            return await self._async_next()
        entity_id = self._options["storm_gust_entity_id"]
        forecast = await async_gust_forecast(self.hass, entity_id)  # type: ignore[attr-defined]
        state = self.hass.states.get(entity_id)  # type: ignore[attr-defined]
        unit = shown_unit(forecast["unit"] or (state.attributes.get("wind_speed_unit") if state else None))
        stored = self._options.get("storm_gust_limit")
        limit = shown_speed(stored if isinstance(stored, (int, float)) and GUST_LIMITS[0] <= stored <= GUST_LIMITS[1] else GUST_DEFAULT_LIMIT, unit)
        self._gust_shown = (limit, unit)
        gusts, _ = hourly_gusts(forecast["rows"], forecast["unit"], dt_util.get_default_time_zone())
        lowest, most = (shown_speed(value, unit) for value in GUST_LIMITS)
        field = selector.NumberSelector(selector.NumberSelectorConfig(
            min=lowest, max=most, step=0.1 if unit == "m/s" else 1, mode=selector.NumberSelectorMode.BOX, unit_of_measurement=unit,
        ))
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="storm_gusts",
            data_schema=vol.Schema({vol.Required("storm_gust_limit", default=limit): field}),
            description_placeholders={
                **self._placeholders(), "entity": entity_id, "highest": f"{shown_speed(max(gusts.values()), unit):g} {unit}" if gusts else NOTHING,
            },
        )

    async def async_step_notifications(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("notifications", user_input)

    async def async_step_advanced(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("advanced", user_input)

    async def async_step_database(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("database", user_input)
