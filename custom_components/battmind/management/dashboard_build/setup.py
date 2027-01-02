"""The sidebar dashboard in Home Assistant: its file, the saved copy of the user, the repair of old cards and the refreshes."""
from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from homeassistant.components import frontend
from homeassistant.components.lovelace import dashboard as lovelace_dashboard
from homeassistant.components.lovelace.const import LOVELACE_DATA, MODE_STORAGE
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.json import cached_json_fragment, json_fragment
from homeassistant.helpers.storage import Store

from ...const import DOMAIN, dashboard_icon, is_battery_entry, is_flexible_entry
from ..dependency_checks import ISSUE_OLD_CARDS
from .flexible import flexible_views
from .render import render_dashboard, _write_if_changed

_LOGGER = logging.getLogger(__name__)


def dashboard_url(prefix: str) -> str:
    """Frontend url of the dashboard (Lovelace requires a '-' in it)."""
    return f"{prefix.replace('_', '-')}-dashboard"


def dashboard_file(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", f"{DOMAIN}.{entry_id}.dashboard.yaml"))


def custom_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The user's edited copy of the dashboard."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.dashboard_custom")


class BattMindDashboard(lovelace_dashboard.LovelaceYAML):
    """The generated YAML file, but editable: the frontend only offers editing in storage mode."""

    def __init__(
        self, hass: HomeAssistant, url_path: str, config: dict[str, Any], store: Store[dict[str, Any]], custom: dict[str, Any] | None,
        entry_id: str, prefix: str,
    ) -> None:
        super().__init__(hass, url_path, config)
        self._store = store
        self._custom = custom
        self._custom_json: json_fragment | None = None
        self._entry_id = entry_id
        self._prefix = prefix

    @property
    def mode(self) -> str:
        return MODE_STORAGE

    @property
    def customized(self) -> bool:
        return self._custom is not None

    async def async_get_info(self) -> dict[str, Any]:
        info = await super().async_get_info()
        return {**info, "mode": self.mode}

    async def async_load(self, force: bool) -> dict[str, Any]:
        if self._custom is not None:
            config = deepcopy(self._custom)
            if any(_has_legacy_what_if_card(view) for view in config.get("views") or ()):
                # a saved dashboard from before the what-if view was made of entities: the view with the removed
                # custom card is replaced by the generated What-if view, the rest of the edits stay
                generated = next(
                    (view for view in (await super().async_load(force)).get("views") or () if view.get("path") == "what-if"),
                    None,
                )
                if generated is not None:
                    config["views"] = [
                        deepcopy(generated) if _has_legacy_what_if_card(view) else view for view in config["views"]
                    ]
            return config
        return await super().async_load(force)

    async def async_json(self, force: bool) -> json_fragment:
        if self._custom is not None:
            if self._custom_json is None:
                self._custom_json = cached_json_fragment(await self.async_load(force))
            return self._custom_json
        return await super().async_json(force)

    async def async_save(self, config: dict[str, Any]) -> None:
        self._custom = config
        self._custom_json = None
        await self._store.async_save({"config": config})
        _set_old_cards_issue(self.hass, self._entry_id, self._prefix, _uses_old_cards(config))
        self._config_updated()

    async def async_delete(self) -> None:
        """Back to the generated dashboard."""
        self._custom = None
        self._custom_json = None
        await self._store.async_remove()
        _set_old_cards_issue(self.hass, self._entry_id, self._prefix, False)
        self._config_updated()


def _has_legacy_what_if_card(node: Any) -> bool:
    """Whether the node contains the custom card the what-if view used before it was made of entities."""
    if isinstance(node, dict):
        return node.get("type") == "custom:battmind-what-if" or any(_has_legacy_what_if_card(value) for value in node.values())
    if isinstance(node, list):
        return any(_has_legacy_what_if_card(value) for value in node)
    return False


# the cards the generated dashboard used before it had its own: a saved copy that still names one needs the repair
# (ISSUE_OLD_CARDS); a card the user added (Mushroom, card-mod) is not one of them
OLD_CARD_MARKERS = ("custom:apexcharts-card", "custom:config-template-card", "custom:timer-bar-card")


def old_cards_issue(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_OLD_CARDS}"


def _uses_old_cards(config: dict[str, Any]) -> bool:
    """Whether a saved copy of the dashboard still names a third-party card the bundled cards replace (OLD_CARD_MARKERS)."""
    text = json.dumps(config, ensure_ascii=False)
    return any(marker in text for marker in OLD_CARD_MARKERS)


@callback
def _set_old_cards_issue(hass: HomeAssistant, entry_id: str, prefix: str, present: bool) -> None:
    """The repair while the saved copy uses the old cards; gone otherwise (a definite answer only: never on a failed read)."""
    if not present:
        ir.async_delete_issue(hass, DOMAIN, old_cards_issue(entry_id))
        return
    if hass.config_entries.async_get_entry(entry_id) is None:
        return  # the entry is being removed: Home Assistant would never clear a repair raised now
    ir.async_create_issue(
        hass,
        DOMAIN,
        old_cards_issue(entry_id),
        config_entry_id=entry_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_OLD_CARDS,
        translation_placeholders={"prefix": prefix},
    )


async def async_setup_dashboard(
    hass: HomeAssistant,
    entry: ConfigEntry,
    config: dict[str, Any],
    prefix: str,
) -> None:
    """Render the dashboard and add it to the sidebar until the entry unloads."""
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        _LOGGER.warning("Lovelace is not loaded, the BattMind dashboard is not available")
        return
    url_path = dashboard_url(prefix)
    existing = lovelace.dashboards.get(url_path)
    if existing is not None and not isinstance(existing, BattMindDashboard):
        _LOGGER.warning("A dashboard already uses /%s, the BattMind dashboard is not added", url_path)
        return

    path = dashboard_file(hass, entry.entry_id)

    try:
        changed = await _async_write_dashboard(hass, entry, config, prefix)
    except Exception as err:  # noqa: BLE001 - the battery must come up even when the dashboard (its flexible sections) cannot be made
        _LOGGER.exception("Could not create the BattMind dashboard: %s", err)
        return

    store = custom_store(hass, entry.entry_id)
    stored = await store.async_load()
    _set_old_cards_issue(hass, entry.entry_id, prefix, bool(stored) and _uses_old_cards(stored["config"]))
    title = "BattMind" if prefix == "battmind" else f"BattMind ({prefix})"
    icon = dashboard_icon(config.get("dashboard_icon"))
    battmind_dashboard = BattMindDashboard(
        hass,
        url_path,
        {"mode": MODE_STORAGE, "filename": str(path), "title": title, "icon": icon, "show_in_sidebar": True, "require_admin": False},
        store,
        stored["config"] if stored else None,
        entry.entry_id,
        prefix,
    )
    lovelace.dashboards[url_path] = battmind_dashboard
    frontend.async_register_built_in_panel(
        hass,
        "lovelace",
        frontend_url_path=url_path,
        sidebar_title=title,
        sidebar_icon=icon,
        require_admin=False,
        config={"mode": MODE_STORAGE},
        update=existing is not None,
    )
    _LOGGER.info("Dashboard available at /%s%s", url_path, " (edited in the UI)" if battmind_dashboard.customized else " (updated)" if changed else "")

    @callback
    def _remove() -> None:
        if lovelace.dashboards.get(url_path) is battmind_dashboard:
            lovelace.dashboards.pop(url_path)
            frontend.async_remove_panel(hass, url_path)

    entry.async_on_unload(_remove)


_DASHBOARD_LOCK = f"{DOMAIN}_dashboard_write_lock"


def _dashboard_lock(hass: HomeAssistant) -> asyncio.Lock:
    """One write at a time: a render that started earlier can then never be written after a later one."""
    return hass.data.setdefault(_DASHBOARD_LOCK, asyncio.Lock())


async def _async_write_dashboard(hass: HomeAssistant, entry: ConfigEntry, config: dict[str, Any], prefix: str, exclude_entry_id: str | None = None) -> bool:
    """Render the dashboard file of a battery and write it when it changed (the rendering and the write run in the executor)."""
    async with _dashboard_lock(hass):
        return await _async_write_locked(hass, entry, config, prefix, exclude_entry_id)


async def _async_write_locked(hass: HomeAssistant, entry: ConfigEntry, config: dict[str, Any], prefix: str, exclude_entry_id: str | None) -> bool:
    existing_ids = set(hass.states.async_entity_ids())
    forecast_entity = config["solar"]["entity_ids"]["forecast_entity_id"]
    forecast_entry = er.async_get(hass).async_get(forecast_entity) if forecast_entity else None
    forecast_platform = forecast_entry.platform if forecast_entry else None
    flexible = flexible_views(hass, entry.entry_id, exclude_entry_id)
    path = dashboard_file(hass, entry.entry_id)

    def _render() -> bool:
        content = render_dashboard(config, prefix, existing_ids, hass.config.currency, entry.entry_id, forecast_platform, flexible)
        return _write_if_changed(path, content)

    return await hass.async_add_executor_job(_render)


async def async_refresh_flexible_dashboards(hass: HomeAssistant, exclude_entry_id: str | None = None) -> None:
    """Re-render the dashboards of the batteries after a flexible load was set up, unloaded or renamed. Only a battery whose
    dashboard is shown is written, and the frontend is told only when the file changed. Batteries are not reloaded."""
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        return
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if not is_battery_entry(entry):
            continue
        coordinator = getattr(entry, "runtime_data", None)
        config = getattr(coordinator, "config", None)
        prefix = getattr(coordinator, "prefix", None)
        if not config or not prefix or not config.get("dashboard"):
            continue
        dashboard = lovelace.dashboards.get(dashboard_url(prefix))
        if not isinstance(dashboard, BattMindDashboard) or dashboard._entry_id != entry.entry_id:
            continue
        try:
            changed = await _async_write_dashboard(hass, entry, config, prefix, exclude_entry_id)
        except Exception:  # noqa: BLE001 - a dashboard failure never breaks the setup or unload of a flexible load
            _LOGGER.exception("Could not update the BattMind dashboard of %s", entry.entry_id)
            continue
        if changed:
            dashboard._config_updated()


_REGISTRY_LISTENER = f"{DOMAIN}_flexible_registry_listener"


@callback
def _flexible_registry_changed(hass: HomeAssistant, event: Event) -> None:
    data = event.data
    changes = data.get("changes") or {}
    if data.get("action") != "update" or ("entity_id" not in changes and "disabled_by" not in changes):
        return
    registered = er.async_get(hass).async_get(data.get("entity_id") or "")
    if registered is None or registered.platform != DOMAIN or registered.config_entry_id is None:
        return
    owner = hass.config_entries.async_get_entry(registered.config_entry_id)
    if owner is not None and is_flexible_entry(owner):
        hass.async_create_background_task(async_refresh_flexible_dashboards(hass), "battmind_flexible_dashboards")


@callback
def async_listen_flexible_registry(hass: HomeAssistant, entry: ConfigEntry) -> Callable[[], None]:
    """Re-render when an entity of a flexible load is renamed or disabled (the battery's dashboard names its entity id).
    Removal needs no listener: the unload of the flexible load re-renders. One listener serves all flexible loads and is
    removed with the last of them. Returns the unsubscribe of this load."""
    state = hass.data.setdefault(_REGISTRY_LISTENER, {"users": set(), "unsub": None})
    state["users"].add(entry.entry_id)
    if state["unsub"] is None:

        @callback
        def _changed(event: Event) -> None:
            _flexible_registry_changed(hass, event)

        state["unsub"] = hass.bus.async_listen(EVENT_ENTITY_REGISTRY_UPDATED, _changed)

    @callback
    def _release() -> None:
        state["users"].discard(entry.entry_id)
        if not state["users"] and state["unsub"] is not None:
            state["unsub"]()
            state["unsub"] = None

    return _release


def clear_old_cards_issue(hass: HomeAssistant, entry_id: str, prefix: str) -> None:
    """No dashboard is shown for the entry (the option is off): the old-cards repair goes."""
    _set_old_cards_issue(hass, entry_id, prefix, False)


async def async_reset_dashboard(hass: HomeAssistant, prefix: str) -> None:
    """Drop the user's edits: the generated dashboard is shown again, and the old-cards repair goes with the saved copy
    (BattMindDashboard.async_delete). Without the dashboard (another one holds its URL) the copy stays, and so does the repair."""
    lovelace = hass.data.get(LOVELACE_DATA)
    dashboard = lovelace.dashboards.get(dashboard_url(prefix)) if lovelace else None
    if isinstance(dashboard, BattMindDashboard):
        await dashboard.async_delete()


async def async_remove_dashboard_file(hass: HomeAssistant, entry_id: str) -> None:
    await hass.async_add_executor_job(dashboard_file(hass, entry_id).unlink, True)
    await custom_store(hass, entry_id).async_remove()
    ir.async_delete_issue(hass, DOMAIN, old_cards_issue(entry_id))
