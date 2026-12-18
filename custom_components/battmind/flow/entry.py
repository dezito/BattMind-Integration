"""The config flow (first setup, restore of a backup, import of legacy data)."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from ..management.backup import BACKUP_DIR, async_load_backup, backup_dir, backup_options, list_backups
from ..const import CONF_ENTITY_PREFIX, CONF_FLEXIBLE_LOAD, CONF_SITE, DEFAULT_ENTITY_PREFIX, DOMAIN, FLEXIBLE_POWER_SENSOR_KEYS, FLEXIBLE_RUN_NOW_KEY, FLEXIBLE_SENSOR_KEYS, NUMBER_SETTINGS, OPTIONS_VERSION, SENSOR_KEYS, SITE_TITLE, dashboard_icon, default_options, is_battery_entry, is_flexible_entry, is_site_entry, normalize_language, price_scale, strip_removed_options
from ..management.storage import find_legacy_sources, load_legacy_config
from ..prices import providers_from_options
from .energy_prefs import async_energy_suggestions
from .pages import BattMindFlowPages
from .options import BattMindOptionsFlow
from .schema import CONFIG_FLOW_STEPS, normalize_input, validate_step, IMPORT_NONE, PREFIX_RE, SELECTORS, options_from_legacy
from .site import SITE_STEP, BattMindSiteOptionsFlow, site_defaults, site_errors, site_options, site_schema
from .flexible import FLEXIBLE_STEP, BattMindFlexibleOptionsFlow, battery_entries, flexible_defaults, flexible_options, flexible_page_errors, flexible_schema, flexible_title, foreign_entity_ids

# the Energy dashboard's suggestions (flow/energy_prefs.py) and the option each one fills
ENERGY_OPTION_KEYS = {
    "solar_power": "production_entity_id",
    "battery_power": "powerwall_watt_flow_entity_id",
    "battery_capacity": "powerwall_battery_size",
}


class BattMindConfigFlow(BattMindFlowPages, ConfigFlow, domain=DOMAIN):
    """Handle the BattMind config flow."""

    VERSION = 1
    MINOR_VERSION = OPTIONS_VERSION  # the version of the stored options (const/config.py upgrade_options)
    _new_entry = True

    def __init__(self) -> None:
        self._prefix = DEFAULT_ENTITY_PREFIX
        self._options: dict[str, Any] = default_options()
        self._initial_settings: dict[str, Any] = {}
        self._legacy_sources: dict[str, list[str]] = {}
        self._legacy_prefix: str | None = None
        self._backups: dict[str, str] = {}
        self._restore_backup: str | None = None
        self._queue: list[str] = []
        self._providers: list[str] = ["energidataservice"]
        self._baseline = ("", "", "")
        self._detections = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        if is_site_entry(config_entry):
            return BattMindSiteOptionsFlow()
        if is_flexible_entry(config_entry):
            return BattMindFlexibleOptionsFlow()
        return BattMindOptionsFlow()

    def _placeholders(self) -> dict[str, str]:
        return {"prefix": self._prefix}

    def _foreign_entities(self, prefix: str) -> list[str]:
        """Entity ids this prefix would create that already belong to something else (e.g. PyScript)."""
        ent_reg = er.async_get(self.hass)
        found = []
        for key in SENSOR_KEYS:
            entity_id = f"sensor.{prefix}_{key}"
            entry = ent_reg.async_get(entity_id)
            if (entry is not None and entry.platform != DOMAIN) or (entry is None and self.hass.states.get(entity_id)):
                found.append(entity_id)
        return found

    def _foreign_flexible_entities(self, prefix: str) -> list[str]:
        """The entity ids of a flexible load with this prefix that already belong to something else, the planned cost and energy
        too: power_kw may be set later, and then they are made."""
        return foreign_entity_ids(
            self.hass,
            (
                f"binary_sensor.{prefix}_{FLEXIBLE_RUN_NOW_KEY}",
                *(f"sensor.{prefix}_{key}" for key in (*FLEXIBLE_SENSOR_KEYS, *FLEXIBLE_POWER_SENSOR_KEYS)),
            ),
        )

    def _used_prefixes(self) -> set[str]:
        """The prefixes of every entry that has one (the batteries and the flexible loads): a prefix is used once."""
        return {
            entry.data.get(CONF_ENTITY_PREFIX)
            for entry in self._async_current_entries()
            if is_battery_entry(entry) or is_flexible_entry(entry)
        }

    def _site_exists(self) -> bool:
        return any(is_site_entry(entry) for entry in self._async_current_entries())

    def _battery_exists(self) -> bool:
        """A battery a flexible load can be planned on (a disabled one has no prices)."""
        return bool(battery_entries(self.hass))

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A battery, the main fuse (once), which every battery shares (as Cable Juice Planner's grid connection), or a
        flexible load (only with a battery: its prices are the battery's). Only the battery left: straight to its page."""
        menu = ["battery"]
        if not self._site_exists():
            menu.append("site")
        if self._battery_exists():
            menu.append(FLEXIBLE_STEP)
        if menu == ["battery"]:
            return await self.async_step_battery()
        return self.async_show_menu(step_id="user", menu_options=menu)

    async def async_step_flexible_load(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A flexible load: its own entry, planned on the real prices of the battery it names."""
        if not self._battery_exists():
            return self.async_abort(reason="no_battery")
        errors: dict[str, str] = {}
        values = flexible_defaults(self.hass)
        prefix = ""
        if user_input is not None:
            prefix = str(user_input.get(CONF_ENTITY_PREFIX) or "").strip().lower()
            options = flexible_options(user_input)
            errors = flexible_page_errors(self.hass, options)
            if not PREFIX_RE.match(prefix):
                errors[CONF_ENTITY_PREFIX] = "invalid_prefix"
            elif prefix in self._used_prefixes():
                errors[CONF_ENTITY_PREFIX] = "prefix_in_use"
            elif self._foreign_flexible_entities(prefix):
                errors[CONF_ENTITY_PREFIX] = "prefix_entities_exist"
            if not errors:
                return self.async_create_entry(
                    title=flexible_title(options["name"]),
                    data={CONF_FLEXIBLE_LOAD: True, CONF_ENTITY_PREFIX: prefix},
                    options=options,
                )
            values = {**values, **options}
        return self.async_show_form(step_id=FLEXIBLE_STEP, data_schema=flexible_schema(self.hass, values, prefix=prefix), errors=errors)

    async def async_step_site(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._site_exists():
            return self.async_abort(reason="site_exists")
        errors: dict[str, str] = {}
        values = site_defaults(self.hass)
        if user_input is not None:
            options = site_options(user_input)
            if not (errors := site_errors(options)):
                return self.async_create_entry(title=SITE_TITLE, data={CONF_SITE: True}, options=options)
            values = {**values, **options}
        return self.async_show_form(step_id=SITE_STEP, data_schema=site_schema(values), errors=errors)

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            prefix = user_input[CONF_ENTITY_PREFIX].strip().lower()
            used = self._used_prefixes()
            icon = normalize_input(["dashboard_icon"], user_input)
            if errors := validate_step("user", icon):
                pass
            elif not PREFIX_RE.match(prefix):
                errors[CONF_ENTITY_PREFIX] = "invalid_prefix"
            elif prefix in used:
                errors[CONF_ENTITY_PREFIX] = "prefix_in_use"
            elif self._foreign_entities(prefix):
                errors[CONF_ENTITY_PREFIX] = "prefix_entities_exist"
            else:
                self._prefix = prefix
                self._options["language"] = user_input.get("language", self._options["language"])
                self._options["dashboard_icon"] = icon["dashboard_icon"]
                # pre-filled from the Energy dashboard where the field is still empty or at its default: a restored backup or
                # an import replaces the options below, so their values win. The form only shows the value, the user decides.
                defaults = default_options()
                for key, value in (await async_energy_suggestions(self.hass, DOMAIN, ENERGY_OPTION_KEYS)).items():
                    option_key = ENERGY_OPTION_KEYS[key]
                    if not self._options.get(option_key) or self._options[option_key] == defaults.get(option_key):
                        self._options[option_key] = value
                self._queue = list(CONFIG_FLOW_STEPS)
                self._backups = await self.hass.async_add_executor_job(list_backups, backup_dir(self.hass))
                if self._backups:
                    return await self.async_step_restore_backup()
                return await self._async_legacy_or_next()

        language = normalize_language(self.hass.config.language)
        schema = vol.Schema(
            {
                vol.Required(CONF_ENTITY_PREFIX, default=DEFAULT_ENTITY_PREFIX): selector.TextSelector(),
                vol.Required("language", default=language): SELECTORS["language"],
                vol.Optional("dashboard_icon", description={"suggested_value": dashboard_icon(None)}): SELECTORS["dashboard_icon"],
            }
        )
        return self.async_show_form(step_id="battery", data_schema=schema, errors=errors)

    async def _async_legacy_or_next(self) -> ConfigFlowResult:
        self._legacy_sources = await self.hass.async_add_executor_job(find_legacy_sources, self.hass.config.config_dir)
        if self._legacy_sources:
            return await self.async_step_import_legacy()
        return await self._async_next()

    async def async_step_restore_backup(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask which exported or deleted BattMind entry (if any) should be restored."""
        if user_input is not None:
            name = user_input.get("backup", IMPORT_NONE)
            if name not in self._backups:
                return await self._async_legacy_or_next()
            backup = await async_load_backup(self.hass, name)
            self._restore_backup = name
            language, icon = self._options["language"], self._options["dashboard_icon"]
            self._options = {**default_options(), **strip_removed_options(backup_options(backup)), "language": language, "dashboard_icon": icon}
            self._providers = providers_from_options(self._options)
            self._set_baseline()
            return await self._async_next()

        schema = vol.Schema(
            {
                vol.Required("backup", default=next(iter(self._backups))): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            *(selector.SelectOptionDict(value=name, label=label) for name, label in self._backups.items()),
                            selector.SelectOptionDict(value=IMPORT_NONE, label=IMPORT_NONE),
                        ],
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="restore_backup",
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="restore_backup",
            data_schema=schema,
            description_placeholders={"prefix": self._prefix, "folder": BACKUP_DIR},
        )

    async def async_step_import_legacy(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask which PyScript installation (if any) should be imported."""
        if user_input is not None:
            source = user_input.get("import_source", IMPORT_NONE)
            if source in self._legacy_sources:
                self._legacy_prefix = source
                language, icon = self._options["language"], self._options["dashboard_icon"]
                legacy = await self.hass.async_add_executor_job(load_legacy_config, self.hass.config.config_dir, source)
                if legacy:
                    self._options, self._initial_settings = options_from_legacy(legacy)
                    self._options["language"] = language
                    self._options["dashboard_icon"] = icon
                    self._providers = providers_from_options(self._options)
                    self._set_baseline()
                # PyScript used the dashboard input_number, the yaml value was only its initial value
                if (state := self.hass.states.get(f"input_number.{source}_solar_sell_fixed_price")) is not None:
                    try:
                        self._options["production_price"] = float(state.state)
                    except ValueError:
                        pass
            return await self._async_next()

        sources = list(self._legacy_sources)
        default = self._prefix if self._prefix in sources else sources[0]
        schema = vol.Schema(
            {
                vol.Required("import_source", default=default): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[*sources, IMPORT_NONE],
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="import_source",
                    )
                )
            }
        )
        files = "\n".join(f"- **{source}**: {', '.join(names)}" for source, names in self._legacy_sources.items())
        return self.async_show_form(
            step_id="import_legacy",
            data_schema=schema,
            description_placeholders={"prefix": self._prefix, "files": files},
        )

    def _scale_money_defaults(self) -> None:
        """A new entry with prices that are not in kroner: the starting values of the two price rise thresholds follow the currency.

        They are number entities the user has not seen in the flow. Nothing the user has seen is changed (the sell fee and
        the wear cost are suggested in the price currency on the fee page, see _apply_price_scale), and nothing at all for
        an import or a restored backup."""
        if self._restore_backup is not None or self._legacy_prefix is not None:
            return
        scale = price_scale({"prices": {"price_scale": self._options.get("price_scale", 1.0)}})
        for key in ("cheapest_price_rise_threshold", "cheap_price_period_rise_threshold"):
            self._initial_settings.setdefault(key, round(NUMBER_SETTINGS[key]["default"] * scale, 3))

    async def _async_finish(self) -> ConfigFlowResult:
        title = "BattMind" if self._prefix == DEFAULT_ENTITY_PREFIX else f"BattMind ({self._prefix})"
        self._apply_price_scale()
        if self._kroner_defaults_scaled:
            self._scale_money_defaults()
        return self.async_create_entry(
            title=title,
            data={
                CONF_ENTITY_PREFIX: self._prefix,
                "legacy_prefix": self._legacy_prefix,
                "initial_settings": self._initial_settings,
                "restore_backup": self._restore_backup,
            },
            options=self._options,
        )
