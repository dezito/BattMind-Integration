"""BattMind's site entry (the main fuse) read from its config entry: no runtime object, so its options count also before
it has loaded and in any order of the entries' setup."""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from ..const import DOMAIN, SITE_DEFAULTS, is_site_entry


def site_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """The site entry, also a disabled one (None without one)."""
    return next((entry for entry in hass.config_entries.async_entries(DOMAIN) if is_site_entry(entry)), None)


def site_options(hass: HomeAssistant) -> dict[str, Any] | None:
    """The options of the enabled site entry with its defaults; None without one or when the user disabled it."""
    entry = site_entry(hass)
    if entry is None or entry.disabled_by:
        return None
    return {**SITE_DEFAULTS, **{key: entry.options[key] for key in SITE_DEFAULTS if key in entry.options}}


def protected_site(hass: HomeAssistant) -> dict[str, Any] | None:
    """The site's options when it protects the main fuse (enabled, the switch on); else None: no limit, the batteries
    charge with their charge power."""
    options = site_options(hass)
    return options if options is not None and options.get("fuse_protection") else None
