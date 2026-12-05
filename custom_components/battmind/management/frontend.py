"""The bundled dashboard cards: served by the integration and loaded on every page.

The cards are one JavaScript module in the integration's frontend folder. Home Assistant serves it from a static
path (a module is fetched without a login, so the path is not under /api) and loads it on every page with the
frontend's extra module URLs. No Lovelace resource is written: the cards are for the user's own dashboards too, and
a resource would be a change to the user's configuration.

The URL carries a hash of the file content, so a new release is not served from the browser cache. Several config
entries share one registration; the URL is removed when the last entry unloads.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CARDS_FILE = Path(__file__).resolve().parent.parent / "frontend" / "battmind-cards.js"
CARDS_PATH = "/battmind_frontend/battmind-cards.js"
# the state of the cards in hass.data: the entries that need them, the URL on every page, and whether the static path
# is registered (static paths cannot be removed, so this stays set across unload and reload)
_STATE_KEY = f"{DOMAIN}_cards"


def _state(hass: HomeAssistant) -> dict[str, Any]:
    if (state := hass.data.get(_STATE_KEY)) is None:
        state = hass.data[_STATE_KEY] = {"entries": set(), "url": None, "static": False, "lock": asyncio.Lock()}
    return state


def _content_hash(path: Path) -> str:
    """Short hash of the file, for the URL. Reads the file, so it runs in the executor."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


async def async_load_cards(hass: HomeAssistant, entry_id: str) -> None:
    """Serve the cards and load them on every page, once for all entries."""
    state = _state(hass)
    async with state["lock"]:
        state["entries"].add(entry_id)
        if state["url"] is not None:
            return
        if getattr(hass, "http", None) is None:  # no web server (e.g. a test without http): nothing to serve
            return
        if not state["static"]:
            try:
                await hass.http.async_register_static_paths([StaticPathConfig(CARDS_PATH, str(CARDS_FILE), True)])
            except Exception as err:  # noqa: BLE001 - the cards are optional: the entry sets up without them
                _LOGGER.warning("Could not serve the BattMind dashboard cards %s: %s", CARDS_FILE, err)
                return
            state["static"] = True
        try:
            digest = await hass.async_add_executor_job(_content_hash, CARDS_FILE)
        except OSError as err:  # the dashboard cards are missing, the integration itself still works
            _LOGGER.warning("Could not read the BattMind dashboard cards %s: %s", CARDS_FILE, err)
            return
        if not state["entries"]:  # every entry unloaded while the file was read
            return
        url = f"{CARDS_PATH}?v={digest}"
        frontend.add_extra_js_url(hass, url)
        state["url"] = url


@callback
def async_unload_cards(hass: HomeAssistant, entry_id: str) -> None:
    """Stop loading the cards on every page once no entry needs them. A later load adds the URL again."""
    state = hass.data.get(_STATE_KEY)
    if state is None:
        return
    state["entries"].discard(entry_id)
    if state["entries"] or state["url"] is None:
        return
    frontend.remove_extra_js_url(hass, state["url"])
    state["url"] = None
