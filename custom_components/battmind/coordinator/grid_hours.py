"""battmind.choose_hours and the dashboard's selects and buttons: the hours the user charges in, or keeps free of grid charging.

What a choice means is decided in utils/grid_hours.py and engine/grid_hours.py. Here the choices are checked, kept (a store of their
own, UTC hours), given to the engine with every snapshot, and forgotten when their hour is over.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..management.hour_choice_store import async_load_hour_choices, async_save_hour_choices
from ..utils.grid_hours import (
    AUTOMATIC, CHARGE, CHOICES, HOUR, UTC, clock_text, current_choices, following_hours, hour_start, local_hour,
)

_LOGGER = logging.getLogger(__name__)

MAX_HOURS = 24  # hours of one request
HOURS_OFFERED = 48  # hours ahead the select chosen_hour offers


def _refused(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


class CoordinatorGridHours:
    """Answers battmind.choose_hours and keeps the chosen hours."""

    def _init_grid_hours(self) -> None:
        self.grid_choices: dict[datetime.datetime, str] = {}
        self._grid_choices_lock = asyncio.Lock()
        self._grid_choices_closed = False  # the entry unloads: nothing is stored any more
        self._grid_choices_unplanned = False  # the plan with the stored choices could not be made yet
        # what the selects of the dashboard say the button apply_chosen_hour is about (kept in memory only)
        self.chosen_hour_start: datetime.datetime | None = None
        self.chosen_hour_action = CHARGE

    async def _async_load_grid_choices(self) -> None:
        """Before the first job, so a chosen hour goes on where a restart broke it off."""
        self.grid_choices = current_choices(await async_load_hour_choices(self.hass, self.entry.entry_id), dt_util.utcnow())

    async def _async_close_grid_choices(self) -> None:
        """The entry unloads: a choice that is being stored is finished first, so the entry that is loaded again reads it, and a store
        that is deleted with the entry is not written again."""
        self._grid_choices_closed = True
        async with self._grid_choices_lock:
            pass

    async def _async_store_grid_choices(self, choices: dict[datetime.datetime, str]) -> None:
        await async_save_hour_choices(self.hass, self.entry.entry_id, choices)
        self.grid_choices = choices

    async def async_expire_grid_choices(self) -> None:
        """Forget the choices whose hour is over (after a plan). The plan leaves them out by itself."""
        async with self._grid_choices_lock:
            if self._grid_choices_closed:
                return
            left = current_choices(self.grid_choices, dt_util.utcnow())
            if left != self.grid_choices:
                await self._async_store_grid_choices(left)

    # ------------------------------------------------------------------ #
    # The hours of the plan
    # ------------------------------------------------------------------ #

    def plan_hours(self) -> list[datetime.datetime]:
        """The hours of the plan from the one going on (UTC starts). Empty without a plan."""
        flow = (self.attributes.get("powerwall_action") or {}).get("battery_level_flow") or []
        planned = {item["hour"].replace(tzinfo=None) for item in flow if isinstance(item.get("hour"), datetime.datetime)}
        if not planned:
            return []
        tz = dt_util.get_default_time_zone()
        first = hour_start(dt_util.utcnow(), tz)
        count = max(int((max(planned) - local_hour(first, tz)) / HOUR) + 2, 0)  # one more: the hour repeated in the autumn
        return [start for start in following_hours(first, count) if local_hour(start, tz) in planned]

    def hour_options(self) -> dict[str, datetime.datetime]:
        """{local time as it is shown: UTC start} of the hours the select chosen_hour offers."""
        tz = dt_util.get_default_time_zone()
        return {clock_text(start, tz): start for start in self.plan_hours()[:HOURS_OFFERED]}

    def chosen_hour(self) -> datetime.datetime | None:
        """The hour of the select chosen_hour, None when none is picked or it is over (never another hour instead)."""
        return self.chosen_hour_start if self.chosen_hour_start in self.hour_options().values() else None

    def _first_hour(self, start: datetime.datetime) -> datetime.datetime:
        """The UTC start of the hour the user has given. A local time without an offset that happens twice is the first of the two
        that is not over; one that doesn't exist (the clocks go forward) is refused."""
        tz = dt_util.get_default_time_zone()
        if start.tzinfo is not None:
            return hour_start(start, tz)
        for fold in (0, 1):
            moment = start.replace(tzinfo=tz, fold=fold).astimezone(UTC)
            if moment.astimezone(tz).replace(tzinfo=None, fold=0) != start.replace(fold=0):
                raise _refused("hours_not_in_plan")
            hour = hour_start(moment, tz)
            if hour + HOUR > dt_util.utcnow():
                break
        return hour

    # ------------------------------------------------------------------ #
    # The action
    # ------------------------------------------------------------------ #

    async def async_choose_hours(self, start: datetime.datetime | None, hours: int, choice: str) -> dict[str, Any]:
        """The answer of the action: {"choices": [the hours chosen now, with what the new plan makes of them]}. When the plan can't be
        made the choice is stored all the same (the selects show it) and the error says so; the same call again, and every regular
        calculation, tries again.

        Shielded: a caller that is cancelled still gets its choice stored and planned."""
        return await asyncio.shield(self._async_choose_hours(start, hours, choice))

    async def _async_choose_hours(self, start: datetime.datetime | None, hours: int, choice: str) -> dict[str, Any]:
        if not self.started or self.engine is None or self.battery_hold_closed():  # starting, or the entry unloads
            raise _refused("history_not_ready")
        if choice not in CHOICES or not 1 <= hours <= MAX_HOURS or (start is None and choice != AUTOMATIC):
            raise _refused("hours_not_valid")
        async with self._grid_choices_lock:
            if self._grid_choices_closed:  # the entry was unloaded while this waited
                raise _refused("history_not_ready")
            choices = current_choices(self.grid_choices, dt_util.utcnow())
            if start is None:
                choices = {}
            else:
                wanted = following_hours(self._first_hour(start), hours)
                if choice == AUTOMATIC:
                    choices = {hour: chosen for hour, chosen in choices.items() if hour not in wanted}
                elif not set(wanted) <= set(self.plan_hours()):
                    raise _refused("hours_not_in_plan")  # all of them or none
                else:
                    choices = dict(sorted({**choices, **dict.fromkeys(wanted, choice)}.items()))
            changed = choices != self.grid_choices
            if changed:
                await self._async_store_grid_choices(choices)
                self._grid_choices_unplanned = True
        if self._grid_choices_unplanned:
            await self._async_plan_grid_choices()
        return {"choices": self.chosen_hours_now()}

    async def _async_plan_grid_choices(self) -> None:
        """The plan with the stored choices. Raises hours_plan_failed when it can't be made."""
        try:
            await self._async_charge_if_needed()
            made = (self.attributes.get("powerwall_action") or {}).get("calculation_ok") is True
        except Exception:  # noqa: BLE001 - the choice is stored: the user is told that, and not the raw error
            _LOGGER.exception("The plan with the chosen hours could not be made")
            made = False
        self._grid_choices_unplanned = not made
        if made:
            return
        async_dispatcher_send(self.hass, self.signal, "powerwall_action")  # the select shows the stored choices
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="hours_plan_failed")

    def chosen_hours_now(self) -> list[dict[str, Any]]:
        """The chosen hours with what the plan makes of them (attribute grid_hours of the action sensor). One the last plan doesn't know
        yet (a calculation that failed) has no result."""
        tz = dt_util.get_default_time_zone()
        attribute = (self.attributes.get("powerwall_action") or {}).get("grid_hours") or {}
        told = {datetime.datetime.fromisoformat(item["start"]).astimezone(UTC): item for item in attribute.get("chosen") or []}
        result = []
        for start, choice in current_choices(self.grid_choices, dt_util.utcnow()).items():
            item = told.get(start)
            if item is None or item["choice"] != choice:
                item = {
                    "start": start.astimezone(tz).isoformat(), "choice": choice, "result": None, "kwh": None, "price_known": None,
                    "text": f"**{clock_text(start, tz)}: {self.t('ui.grid_hours.choice_' + choice)}**",
                }
            result.append(dict(item))
        return result
