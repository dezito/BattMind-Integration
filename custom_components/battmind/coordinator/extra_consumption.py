"""A period of extra consumption (engine/extra_consumption.py): the values the user sets, filled in like a trip in Cable Juice
Planner, and the end of the period.

- kW and % exclude each other: a value above 0 clears the other.
- A value without a start starts now; a start without an end (or with an end that is not after it) ends at the next midnight.
- A start is never in the past: one set back in time starts now (only finished hours are measured, so nothing already in the
  histories holds the extra).
- An end without a start starts now; an end before the start moves the start to an hour before it (not before now). An end
  that is not after now leaves no period, and it is cleared.
- Once the end has passed, or with the button, every field is cleared. The hours the period covered are remembered first (the
  engine keeps them out of the consumption history).
"""
from __future__ import annotations

import datetime
import logging
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from ..const import EXTRA_CONSUMPTION_DATETIMES, EXTRA_CONSUMPTION_KEYS, EXTRA_CONSUMPTION_NUMBERS
from ..engine.extra_consumption import next_midnight
from ..utils.helpers import float_or_none

_LOGGER = logging.getLogger(__name__)

KW, PERCENT = EXTRA_CONSUMPTION_NUMBERS
START, END = EXTRA_CONSUMPTION_DATETIMES


def fill_period(values: dict[str, Any], key: str, now: datetime.datetime) -> dict[str, Any]:
    """The settings of the period after the user set key (values holds the new value already): what changes with it."""
    values = dict(values)
    value = values.get(key)
    if key == KW and (float_or_none(value) or 0.0) > 0.0:
        values[PERCENT] = 0.0
    elif key == PERCENT and (float_or_none(value) or 0.0) > 0.0:
        values[KW] = 0.0
    start = values.get(START) if isinstance(values.get(START), datetime.datetime) else None
    end = values.get(END) if isinstance(values.get(END), datetime.datetime) else None
    amount = any((float_or_none(values.get(name)) or 0.0) > 0.0 for name in EXTRA_CONSUMPTION_NUMBERS)
    hour = datetime.timedelta(hours=1)
    if key == START and start is not None:
        start = max(start, now)  # a period is planned from now on: what is measured already is never changed
        if end is None or end <= start:
            end = next_midnight(start)
    elif key == END and end is not None:
        if start is None:
            start = now
        elif start >= end:
            start = max(end - hour, now)
        # an end that is not after now leaves no period: it is cleared at the next plan (async_expire_extra_consumption)
    elif key in EXTRA_CONSUMPTION_NUMBERS and amount:
        if start is None:
            start = now
        if end is None or end <= start:
            end = next_midnight(start)
    values[START], values[END] = start, end
    return values


class CoordinatorExtraConsumption:
    """The settings of a period of extra consumption and its end."""

    @callback
    def async_set_extra_consumption(self, key: str, value: Any) -> None:
        """A value the user set: the fields that follow from it are set too, and the plan is made again (async_set_setting)."""
        now = self._local_now().replace(second=0)
        current = {name: self.settings.get(name) for name in EXTRA_CONSUMPTION_KEYS}
        values = fill_period({**current, key: value}, key, now)
        for name in EXTRA_CONSUMPTION_KEYS:
            if name == key or values[name] != current[name]:
                self.async_set_setting(name, values[name])
                if name != key:
                    async_dispatcher_send(self.hass, self.signal, name)

    @callback
    def async_apply_extra_consumption(self, values: dict[str, Any]) -> None:
        """Set several fields of the period together (the changing AI tools, llm_control.py): every field that differs is set in
        this one callback, so the plan is made again once (the settings are debounced), and the entities hear about each field.
        Only the fields of the period are accepted; the values are not checked here (the caller validates them)."""
        unknown = [name for name in values if name not in EXTRA_CONSUMPTION_KEYS]
        if unknown:
            raise ValueError(f"not a field of the extra consumption: {unknown}")
        for name, value in values.items():
            if self.settings.get(name) != value:
                self.async_set_setting(name, value)
                async_dispatcher_send(self.hass, self.signal, name)

    async def async_record_extra_consumption_hours(self) -> None:
        """Remember the hours the period has covered so far, while the settings still hold it. Never raises: every plan has
        remembered the hours so far."""
        if self.started and any(self.settings.get(name) for name in EXTRA_CONSUMPTION_KEYS):
            try:
                await self.async_run_job("record_extra_consumption_hours")
            except Exception:  # noqa: BLE001 - the period is cleared anyway
                _LOGGER.exception("The hours of the extra consumption could not be remembered")

    async def async_reset_extra_consumption(self) -> bool:
        """Clear the period. The hours it has covered are remembered first (a job: it may wait, and the period may change while it
        waits). The fields are cleared only if they are still the ones seen before the wait; otherwise nothing changes. Returns
        whether the period was cleared."""
        seen = {name: self.settings.get(name) for name in EXTRA_CONSUMPTION_KEYS}
        await self.async_record_extra_consumption_hours()
        if any(self.settings.get(name) != seen[name] for name in EXTRA_CONSUMPTION_KEYS):
            return False
        for name in EXTRA_CONSUMPTION_KEYS:
            cleared = 0.0 if name in EXTRA_CONSUMPTION_NUMBERS else None
            if self.settings.get(name) != cleared:
                self.async_set_setting(name, cleared)
                async_dispatcher_send(self.hass, self.signal, name)
        return True

    async def async_expire_extra_consumption(self) -> None:
        """Clear the period once its end has passed (after a plan, which has remembered its last hours).

        An amount without a start or an end (restored without them) gets them like a value the user set: else the engine's
        fallback (now until the next midnight) would move along with the time and never end."""
        end = self.settings.get(END)
        if isinstance(end, datetime.datetime) and self._local_now() >= end:
            await self.async_reset_extra_consumption()
            return
        dates = [self.settings.get(name) for name in EXTRA_CONSUMPTION_DATETIMES]
        amount = next((name for name in EXTRA_CONSUMPTION_NUMBERS if (float_or_none(self.settings.get(name)) or 0.0) > 0.0), None)
        if amount is not None and not all(isinstance(value, datetime.datetime) for value in dates):
            self.async_set_extra_consumption(amount, self.settings.get(amount))
