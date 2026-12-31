"""Download of a file BattMind wrote (the debug export, the history as CSV): logged in, or with the signed link of the notification."""
from __future__ import annotations

import datetime
import logging
import os
import re
from http import HTTPStatus

from aiohttp import web

from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import KEY_HASS

_LOGGER = logging.getLogger(__name__)

LINK_VALID = datetime.timedelta(hours=24)


def signed_link(hass: HomeAssistant, url: str, name: str) -> str | None:
    """Signed link to the file name of the view at url, valid for LINK_VALID (None without the http integration)."""
    try:
        from homeassistant.components.http.auth import async_sign_path

        return async_sign_path(hass, f"{url}/{name}", LINK_VALID)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("No download link for %s: %s", name, err)
        return None


class FileDownloadView(HomeAssistantView):
    """The files of one folder whose whole name matches the pattern (so never a path out of the folder)."""

    requires_auth = True
    admin_only = False  # for a file that is not anonymised
    folder: str  # in the config folder
    pattern: re.Pattern[str]
    content_type: str

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app[KEY_HASS]
        if self.admin_only:
            # a link signed outside a session of a user is Home Assistant's own content user, which has no login
            user = request.get(KEY_HASS_USER)
            if user is None or not (user.is_admin or user.system_generated):
                return web.Response(status=HTTPStatus.UNAUTHORIZED)
        if not self.pattern.fullmatch(name):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        path = os.path.join(hass.config.path(self.folder), name)
        if not await hass.async_add_executor_job(os.path.isfile, path):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.FileResponse(
            path,
            headers={
                "Content-Disposition": f'attachment; filename="{name}"',
                "Content-Type": self.content_type,
                "Cache-Control": "no-store",
            },
        )
