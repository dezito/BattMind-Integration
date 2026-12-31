"""The options flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult, OptionsFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from ..management.backup import BACKUP_DIR, async_export, async_import, backup_dir, list_backups
from ..management.history_files import HISTORY_DIR, async_import_history, list_history_files, report_text
from ..const import CONF_ENTITY_PREFIX, OPTIONS_MENU, default_options, normalize_language, strip_removed_options
from ..prices import providers_from_options
from ..utils.history_csv import TEXT_KEY
from .schema import BACKUP_EXPORT
from .pages import BattMindFlowPages


class BattMindOptionsFlow(BattMindFlowPages, OptionsFlow):
    """Change the BattMind configuration (the entry is reloaded when saved)."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._queue: list[str] = []
        self._providers: list[str] = []
        self._baseline = ("", "", "")
        self._detections = {}
        self._history_file = ""
        self._history_hash = ""  # of the content that was checked and shown

    def _placeholders(self) -> dict[str, str]:
        return {"prefix": self.config_entry.data.get(CONF_ENTITY_PREFIX, "")}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._options = {**default_options(), **self.config_entry.options}
        self._options["language"] = normalize_language(self._options.get("language"))
        self._providers = providers_from_options(self._options)
        self._set_baseline()
        self._detections = {}
        return self.async_show_menu(step_id="init", menu_options=[*(f"menu_{group}" for group in OPTIONS_MENU), "backup", "import_history"])

    async def async_step_backup(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Export the data now, or replace it with a backup (the entry is reloaded)."""
        if user_input is not None:
            choice = user_input.get("backup", BACKUP_EXPORT)
            if choice == BACKUP_EXPORT:
                name = await async_export(self.hass, self.config_entry)
                return self.async_abort(reason="backup_exported", description_placeholders={"file": f"{BACKUP_DIR}/{name}"})
            try:
                await async_import(self.hass, self.config_entry, choice, bool(user_input.get("restore_configuration")))
            except HomeAssistantError as err:
                return self.async_abort(reason="backup_failed", description_placeholders={"error": str(err)})
            return self.async_abort(reason="backup_imported", description_placeholders={"file": f"{BACKUP_DIR}/{choice}"})

        backups = await self.hass.async_add_executor_job(list_backups, backup_dir(self.hass))
        schema = vol.Schema(
            {
                vol.Required("backup", default=BACKUP_EXPORT): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=BACKUP_EXPORT, label=BACKUP_EXPORT),
                            *(selector.SelectOptionDict(value=name, label=label) for name, label in backups.items()),
                        ],
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="backup_action",
                    )
                ),
                vol.Required("restore_configuration", default=False): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="backup", data_schema=schema, description_placeholders={**self._placeholders(), "folder": BACKUP_DIR}
        )

    async def async_step_import_history(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose a CSV file of the history folder; it is only checked, and the next step shows what would be imported."""
        if user_input is not None:
            self._history_file = user_input["file"]
            return await self.async_step_import_history_confirm()
        files = await self.hass.async_add_executor_job(list_history_files, self.hass.config.path(HISTORY_DIR))
        if not files:
            return self.async_abort(reason="history_no_files", description_placeholders={"folder": HISTORY_DIR})
        schema = vol.Schema(
            {vol.Required("file", default=files[0]): selector.SelectSelector(selector.SelectSelectorConfig(options=files, mode=selector.SelectSelectorMode.LIST))}
        )
        return self.async_show_form(
            step_id="import_history", data_schema=schema, description_placeholders={**self._placeholders(), "folder": HISTORY_DIR}
        )

    async def async_step_import_history_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Shows the dry run of the chosen file; sending the form imports it. A file that changed meanwhile is checked and shown again."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="history_failed", description_placeholders={"error": self.config_entry.state.value})
        coordinator = self.config_entry.runtime_data
        changed = False
        try:
            try:
                report = await async_import_history(
                    self.hass, coordinator, self._history_file, dry_run=user_input is None, file_hash=self._history_hash
                )
            except HomeAssistantError as err:
                if err.translation_key != "history_file_changed":
                    raise
                changed = True
                report = await async_import_history(self.hass, coordinator, self._history_file, dry_run=True)
        except HomeAssistantError as err:
            return self.async_abort(reason="history_failed", description_placeholders={"error": str(err)})
        text = report_text(self.hass, coordinator, report)
        if changed:
            text = f"{coordinator.t(f'{TEXT_KEY}.changed')}\n\n{text}"
        self._history_hash = report["file_hash"]
        if not report["dry_run"] or report["error_count"] or not report["added"]:
            return self.async_abort(reason="history_report", description_placeholders={"report": text})
        return self.async_show_form(step_id="import_history_confirm", data_schema=vol.Schema({}), description_placeholders={"report": text}, last_step=True)

    async def _async_menu(self, group: str) -> ConfigFlowResult:
        self._queue = list(OPTIONS_MENU[group])
        return await self._async_next()

    async def async_step_menu_general(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("general")

    async def async_step_menu_battery(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("battery")

    async def async_step_menu_grid_fuse(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("grid_fuse")

    async def async_step_menu_consumption(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("consumption")

    async def async_step_menu_prices(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("prices")

    async def async_step_menu_solar(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("solar")

    async def async_step_menu_notifications(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("notifications")

    async def async_step_menu_advanced(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("advanced")

    async def _async_finish(self) -> ConfigFlowResult:
        self._apply_price_scale()
        return self.async_create_entry(data=strip_removed_options(self._options))
