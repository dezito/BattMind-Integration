"""BattMind - home battery planner for Home Assistant."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType

from .const import (
    DOMAIN,
    FLEXIBLE_PLATFORMS,
    OPTIONS_VERSION,
    PLATFORMS,
    SIGNAL_SITE_UPDATE,
    SITE_PLATFORMS,
    is_battery_entry,
    is_flexible_entry,
    is_site_entry,
    upgrade_options,
)
from .management.backup import async_export
from .management.blueprint_install import async_install_blueprints
from .coordinator import BattMindCoordinator
from .coordinator.flexible import BattMindFlexibleLoad, async_remove_flexible_store
from .coordinator.site import BattMindSite
from .management.dashboard_build import (
    async_listen_flexible_registry,
    async_refresh_flexible_dashboards,
    async_remove_dashboard_file,
    async_setup_dashboard,
    clear_old_cards_issue,
)
from .management.frontend import async_load_cards, async_unload_cards
from .management.history_files import forget_history_lock
from .management.dependency_checks import remove_issues
from .management.action_store import async_remove_action_store
from .management.health_checks import async_remove_health_store
from .management.hour_choice_store import async_remove_hour_choices
from .management.notifier import async_remove_notices_store
from .management.what_if_storage import WhatIfStorage
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

try:
    from .llm_tools import async_add_battery_entry, async_remove_battery_entry
except Exception:  # noqa: BLE001 - the AI tools are optional: the integration sets up without them
    _LOGGER.exception("The BattMind AI tools could not be loaded")
    async_add_battery_entry = None
    async_remove_battery_entry = None

try:  # the changing AI tools: a second API, ticked separately (llm_control/); optional like the read-only ones
    from .llm_control import async_add_battery_entry as async_add_control_entry
    from .llm_control import async_remove_battery_entry as async_remove_control_entry
except Exception:  # noqa: BLE001 - the integration sets up without them
    _LOGGER.exception("The BattMind changing AI tools could not be loaded")
    async_add_control_entry = None
    async_remove_control_entry = None

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

BattMindConfigEntry = ConfigEntry[BattMindCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the BattMind services."""
    async_setup_services(hass)
    await async_install_blueprints(hass)
    return True


async def _async_run_after_home_assistant_started(
    hass: HomeAssistant,
    entry: ConfigEntry,
    action: Callable[[], Coroutine[Any, Any, None]],
    name: str,
) -> None:
    """Run post-setup work after every integration has had its startup turn."""
    if hass.state is CoreState.running:
        await action()
        return

    async def _async_run() -> None:
        # Let all other homeassistant_started listeners run before inspecting
        # their entities. This keeps generated dashboards independent of setup order.
        await asyncio.sleep(0)
        await action()

    unsub: Callable[[], None] | None = None

    @callback
    def _started(_event: Event) -> None:
        # HA removed the fired one-time listener, removing it again on unload logs an error
        nonlocal unsub
        unsub = None
        entry.async_create_task(hass, _async_run(), name=name)

    @callback
    def _cancel() -> None:
        if unsub is not None:
            unsub()

    unsub = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _started)
    entry.async_on_unload(_cancel)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Options stored by an older version made current (const/config.py upgrade_options; the minor version is the options
    version). An entry of a newer major version is not loaded."""
    if entry.version > 1:
        return False
    if entry.minor_version < OPTIONS_VERSION:
        # only a battery's options are upgraded: the main fuse and a flexible load have options of their own
        options = upgrade_options(entry.options, entry.minor_version) if is_battery_entry(entry) else dict(entry.options)
        hass.config_entries.async_update_entry(entry, options=options, minor_version=OPTIONS_VERSION)
        _LOGGER.debug("Migrated %s to version 1.%s", entry.entry_id, OPTIONS_VERSION)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BattMindConfigEntry) -> bool:
    # the AI tools (llm_tools/) are registered first: a ticked API that is not registered makes the conversation agent fail,
    # and the registration stays over unload, reload and a failed setup; a battery's removal takes it away with the last one
    if async_add_battery_entry is not None and is_battery_entry(entry):
        async_add_battery_entry(hass, entry)
    if async_add_control_entry is not None and is_battery_entry(entry):
        async_add_control_entry(hass, entry)  # independent of the read-only API: each one registers and removes on its own
    if is_site_entry(entry):
        # the main fuse: its options are read by the batteries' limits (utils/site.py) and by Cable Juice Planner; a change
        # is calculated at once (also a removal or disabling, which unloads it). Its runtime object only observes (the phase
        # sensors and the batteries' calculation) and owns the sensors of the main fuse's device (coordinator/site.py)
        site = BattMindSite(hass, entry)
        entry.runtime_data = site
        entry.async_on_unload(entry.add_update_listener(_async_site_changed))
        entry.async_on_unload(site.start())
        entry.async_on_unload(lambda: async_dispatcher_send(hass, SIGNAL_SITE_UPDATE))
        await hass.config_entries.async_forward_entry_setups(entry, SITE_PLATFORMS)
        async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
        return True
    if is_flexible_entry(entry):
        # a flexible load: plans when it runs on the real prices of the battery it names (coordinator/flexible/) and owns the
        # entities of its own device; it never switches the load. A change of its options reloads it
        load = BattMindFlexibleLoad(hass, entry)
        entry.runtime_data = load
        # the counters first: the entities' first state is then the restored one (never the full hours, never off in a lock)
        await load.async_restore()
        await hass.config_entries.async_forward_entry_setups(entry, FLEXIBLE_PLATFORMS)
        entry.async_on_unload(async_listen_flexible_registry(hass, entry))
        entry.async_on_unload(entry.add_update_listener(_async_update_listener))
        await load.async_start()
        # the battery's dashboard names this load's entities: its section is made again (their ids exist now)
        await async_refresh_flexible_dashboards(hass)
        return True
    coordinator = BattMindCoordinator(hass, entry)
    entry.runtime_data = coordinator
    await coordinator.async_setup()
    # the last saved what-if result is shown by the what-if sensor, also after a restart
    await coordinator.async_load_what_if_result()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # registered before the cards are loaded: Home Assistant also runs it when a later setup step fails
    entry.async_on_unload(lambda: async_unload_cards(hass, entry.entry_id))
    # the dashboard cards are for every dashboard, not only the generated one: independent of the dashboard option
    await async_load_cards(hass, entry.entry_id)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    if coordinator.config.get("dashboard"):
        await _async_run_after_home_assistant_started(
            hass,
            entry,
            lambda: async_setup_dashboard(hass, entry, coordinator.config, coordinator.prefix),
            f"battmind_{coordinator.prefix}_dashboard_startup",
        )
    else:
        clear_old_cards_issue(hass, entry.entry_id, coordinator.prefix)
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BattMindConfigEntry) -> bool:
    if is_site_entry(entry):
        return await hass.config_entries.async_unload_platforms(entry, SITE_PLATFORMS)
    if is_flexible_entry(entry):
        unloaded = await hass.config_entries.async_unload_platforms(entry, FLEXIBLE_PLATFORMS)
        if unloaded and isinstance(load := getattr(entry, "runtime_data", None), BattMindFlexibleLoad):
            await load.async_stop()
        if unloaded:  # its section goes from the batteries' dashboards (this entry is left out even while its entities are registered)
            await async_refresh_flexible_dashboards(hass, exclude_entry_id=entry.entry_id)
        return unloaded
    # a running test of the automation puts BattMind's own action back first: with the entities gone nothing can publish it
    if (coordinator := getattr(entry, "runtime_data", None)) is not None:
        await coordinator.async_unload_automation_test()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # a what-if started by the action has no dashboard job for close() to cancel: stop it, or the unload waits for it
        entry.runtime_data.stop_what_ifs()
        await entry.runtime_data.what_if_store.close()
        await entry.runtime_data.async_unload()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: BattMindConfigEntry) -> None:
    from .management.storage import BattMindStorage

    if async_remove_battery_entry is not None and is_battery_entry(entry):
        async_remove_battery_entry(hass, entry)
    if async_remove_control_entry is not None and is_battery_entry(entry):
        async_remove_control_entry(hass, entry)

    remove_issues(hass, entry.entry_id)
    if is_site_entry(entry):
        return  # no data of its own
    if is_flexible_entry(entry):
        # only its run time (no databases, no backup)
        try:
            await async_remove_flexible_store(hass, entry.entry_id)
        except (OSError, HomeAssistantError) as err:
            _LOGGER.warning("Could not delete the stored run time of BattMind %s: %s", entry.entry_id, err)
        return
    try:
        await async_remove_health_store(hass, entry.entry_id)
    except (OSError, HomeAssistantError) as err:  # the removal goes on: the backup and the databases matter more
        _LOGGER.warning("Could not delete the health check state of BattMind %s: %s", entry.entry_id, err)
    try:
        await async_remove_notices_store(hass, entry.entry_id)
    except (OSError, HomeAssistantError) as err:
        _LOGGER.warning("Could not delete the push notification state of BattMind %s: %s", entry.entry_id, err)
    try:
        await async_remove_action_store(hass, entry.entry_id)
    except (OSError, HomeAssistantError) as err:
        _LOGGER.warning("Could not delete the stored battery action of BattMind %s: %s", entry.entry_id, err)
    try:
        await async_remove_hour_choices(hass, entry.entry_id)
    except (OSError, HomeAssistantError) as err:
        _LOGGER.warning("Could not delete the chosen hours of BattMind %s: %s", entry.entry_id, err)
    # the unload has closed the history; it is still open only when the unload failed: no import may write a database that is deleted
    if isinstance(coordinator := getattr(entry, "runtime_data", None), BattMindCoordinator):
        await coordinator.async_close_history()
    # the data can be imported again (config flow of a new entry, or import_data)
    try:
        await async_export(hass, entry, "deleted")
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not back up BattMind %s, its databases are kept in .storage", entry.entry_id)
        return
    await BattMindStorage(hass, entry.entry_id).async_remove()
    forget_history_lock(hass, entry.entry_id)
    await WhatIfStorage(hass, entry.entry_id).store.async_remove()
    await async_remove_dashboard_file(hass, entry.entry_id)


async def _async_update_listener(hass: HomeAssistant, entry: BattMindConfigEntry) -> None:
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def _async_site_changed(hass: HomeAssistant, _entry: BattMindConfigEntry) -> None:
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
