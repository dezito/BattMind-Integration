"""BattMind buttons (replaces the input_button helpers)."""
from __future__ import annotations

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .management.backup import BACKUP_DIR, async_export
from .const import DOMAIN, EXTRA_CONSUMPTION_RESET
from .coordinator import BattMindCoordinator
from .management.dashboard_build import async_reset_dashboard
from .management.debug_export import async_export_debug, async_notify_debug
from .management.history_files import async_export_history
from .entity import BattMindEntity
from .utils.grid_hours import AUTOMATIC

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: BattMindCoordinator = entry.runtime_data
    # removed button: an integration is reloaded from Settings > Devices & services
    registry = er.async_get(hass)
    if entity_id := registry.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_restart_script"):
        registry.async_remove(entity_id)
    entities = [
        BattMindEnforcePlanningButton(coordinator, "button", "enforce_planning"),
        BattMindExportButton(coordinator, "button", "export_data"),
        BattMindExportDebugButton(coordinator, "button", "export_debug"),
        BattMindExportHistoryButton(coordinator, "button", "export_history"),
        # the what-if view
        BattMindResetWhatIfSettingsButton(coordinator, "button", "reset_what_if_settings"),
        # clears the period of extra consumption
        BattMindExtraConsumptionResetButton(coordinator, "button", EXTRA_CONSUMPTION_RESET),
    ]
    entities += [BattMindChosenHourButton(coordinator, "button", key) for key in ("apply_chosen_hour", "clear_chosen_hours")]
    if coordinator.config.get("dashboard"):
        entities.append(BattMindResetDashboardButton(coordinator, "button", "reset_dashboard"))
    async_add_entities(entities)


class BattMindEnforcePlanningButton(BattMindEntity, ButtonEntity):
    """Recalculate the charging plan now, ignoring the unchanged-input shortcut."""

    async def async_press(self) -> None:
        self.coordinator.async_request_charge(force=True)


class _AdminButton(BattMindEntity, ButtonEntity):
    """A button only an administrator may press (it writes an export or deletes edits): button.press is not admin checked."""

    async def _async_require_admin(self) -> None:
        context = self._context
        if context is None or not context.user_id:
            return  # no user: an automation, as for an admin service
        user = await self.hass.auth.async_get_user(context.user_id)
        if user is None:
            raise UnknownUser(context=context)
        if not user.is_admin:
            raise Unauthorized(context=context)


class BattMindExportButton(_AdminButton):
    """Write a backup of the databases and settings to battmind_backups."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        name = await async_export(self.hass, self.coordinator.entry)
        prefix = self.coordinator.prefix
        persistent_notification.async_create(
            self.hass,
            self.coordinator.t("ui.backup.exported", file=f"{BACKUP_DIR}/{name}"),
            title=f"📟BattMind ({prefix})",
            notification_id=f"{prefix}_backup",
        )


class BattMindExportDebugButton(_AdminButton):
    """Write the anonymised debug file for a GitHub issue to battmind_debug."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        name = await async_export_debug(self.hass, self.coordinator)
        await async_notify_debug(self.hass, self.coordinator, name)


class BattMindExportHistoryButton(_AdminButton):
    """Write the charging history and the daily economy as CSV files to battmind_history."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        person = self._context is not None and bool(self._context.user_id)
        await async_export_history(self.hass, self.coordinator, person)


class BattMindResetDashboardButton(_AdminButton):
    """Throw away the edits made to the sidebar dashboard in the UI."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        await async_reset_dashboard(self.hass, self.coordinator.prefix)


class BattMindExtraConsumptionResetButton(BattMindEntity, ButtonEntity):
    """Clear the period of extra consumption (the hours it has covered stay out of the consumption history)."""

    async def async_press(self) -> None:
        await self.coordinator.async_reset_extra_consumption()


class BattMindChosenHourButton(BattMindEntity, ButtonEntity):
    """apply_chosen_hour: give the hour of the select chosen_hour the choice of chosen_hour_action. clear_chosen_hours: take every
    choice away. The same as the action choose_hours, for one hour; a refusal is shown to the one who pressed."""

    async def async_press(self) -> None:
        coordinator = self.coordinator
        if self._key == "clear_chosen_hours":
            await coordinator.async_choose_hours(None, 1, AUTOMATIC)
        elif (hour := coordinator.chosen_hour()) is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="hours_not_picked")
        else:
            await coordinator.async_choose_hours(hour, 1, coordinator.chosen_hour_action)


class BattMindResetWhatIfSettingsButton(BattMindEntity, ButtonEntity):
    """Set every scenario rule and setting of the what-if view back to Current."""

    async def async_press(self) -> None:
        self.coordinator.async_reset_what_if_settings()
