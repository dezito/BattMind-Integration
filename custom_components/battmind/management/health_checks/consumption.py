"""The health checks of the use of the house: consumption_frozen and holiday_forgotten."""
from __future__ import annotations

import datetime
import math
from typing import Any, NamedTuple

from homeassistant.core import Event, State, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ...const import DOMAIN
from ...engine.holiday import KIND_NORMAL as HOLIDAY_KIND_NORMAL
from ..dependency_checks import ISSUE_CONSUMPTION_FROZEN, ISSUE_HOLIDAY_FORGOTTEN
from ..value_checks import number_text
from .common import UNJUDGED_STATES, _utcnow

# consumption_frozen: the house consumption sensor has shown the same value for this long (its last_changed is that old)
FROZEN_AFTER = datetime.timedelta(hours=6)
# consumption_frozen: no answer is given for this long after a start (a template may still show another value while Home
# Assistant starts). Until it is over, a repair is only kept or re-created from the store, or raised by the FROZEN_AFTER rule
CONSUMPTION_GRACE = datetime.timedelta(minutes=30)
# holiday_forgotten: the text (translation key) when the use of the house has never been clearly low
TEXT_HOLIDAY_NEVER_LOW = "holiday_forgotten_never_low"


def _finite_number(value: Any) -> float | None:
    """The value as a finite number, None when it is no number (a state such as "unavailable" or "abc")."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class FrozenValue(NamedTuple):
    """The value consumption_frozen is about: the sensor, the state it shows (as text) and the time that state began (aware)."""

    entity: str
    value: str
    since: datetime.datetime


def _frozen_value(data: Any) -> FrozenValue | None:
    """The saved frozen value, or None when it is missing or not in the shape the check writes (it is then judged anew)."""
    if not isinstance(data, dict):
        return None
    entity, value, since = data.get("entity"), data.get("value"), data.get("since")
    if not isinstance(entity, str) or not entity or not isinstance(value, str) or _finite_number(value) is None:
        return None
    if not isinstance(since, str):
        return None
    moment = dt_util.parse_datetime(since)
    if moment is None or moment.tzinfo is None:
        return None
    return FrozenValue(entity, value, moment)


class ConsumptionChecks:
    """The checks of the use of the house, mixed into HealthWatcher."""

    async def _check_consumption_frozen(self) -> None:
        """consumption_frozen: the house consumption sensor shows the same value for FROZEN_AFTER or longer (inform only).

        last_changed says how long the value has been the same, and the time of the repair is the earlier of that and the
        saved time. The repair is deleted only on a positive answer: a finite number different from the saved one (at a check,
        or at once by the listener, see _consumption_changed), a sensor that is no longer configured, or a repair that names
        another sensor while the saved value is lost. Unavailable, unknown and text are unclear: the repair and the saved value
        stay as they are.

        During CONSUMPTION_GRACE after the start nothing is deleted and nothing saved is replaced (see _judge_in_grace). The
        configuration answers need no reading, so they wait for the same time: the first check at least CONSUMPTION_GRACE after
        the start is judged by the rules after the grace."""
        before = self._frozen
        self._judge_consumption_frozen()
        if self._frozen != before:
            await self._async_save()

    @callback
    def _consumption_changed(self, event: Event) -> None:
        """A new state of the house consumption sensor: after the grace, a finite number different from the saved one is a
        positive answer for the repair, at once. Other states (unavailable, unknown, text, the saved value again) change
        nothing, and during the grace the listener does nothing at all (Home Assistant may still be starting)."""
        new = event.data.get("new_state")
        if not self._grace_over or self._frozen is None or new is None or new.state in UNJUDGED_STATES:
            return
        value = _finite_number(new.state)
        if value is None or value == _finite_number(self._frozen.value):
            return
        self._forget_frozen()
        self._save_soon()

    def _judge_consumption_frozen(self) -> None:
        now = _utcnow()
        entity = self._consumption
        saved = self._frozen
        exists, named = self._issue_entity()
        # the configuration answers: no sensor, the saved sensor replaced, a repair that names another sensor (saved value lost)
        replaced = saved is not None and saved.entity != entity
        names_other = saved is None and exists and named not in (None, entity)
        if not entity or replaced or names_other:
            if self._grace_passed(now):
                self._forget_frozen()
            return
        state = self.hass.states.get(entity)
        value = _finite_number(state.state) if state is not None and state.state not in UNJUDGED_STATES else None
        if state is None or value is None:
            return  # unclear: the repair and the saved value stay as they are
        if not self._grace_passed(now):
            self._judge_in_grace(entity, state, now, saved, exists, named)
        else:
            self._judge_after_grace(entity, state, now, saved, exists, named, value)

    def _judge_in_grace(
        self, entity: str, state: State, now: datetime.datetime, saved: FrozenValue | None, exists: bool, named: str | None
    ) -> None:
        """During the grace nothing is deleted or replaced. A repair that exists is raised again from the saved values (the
        registry may have lost them; its Ignore is kept). Without a saved value a repair that exists is left as it is: no
        baseline is taken from a lost store before the grace is over. A new repair comes by the FROZEN_AFTER rule only when
        no repair for this sensor exists."""
        if saved is not None:
            if exists:
                self._raise_frozen(saved)
            elif _finite_number(state.state) == _finite_number(saved.value) and now - saved.since >= FROZEN_AFTER:
                self._raise_frozen(saved)
            return
        if exists:
            return
        if now - state.last_changed >= FROZEN_AFTER:
            frozen = FrozenValue(entity, state.state, state.last_changed)
            self._frozen = frozen
            self._raise_frozen(frozen)

    def _judge_after_grace(
        self,
        entity: str,
        state: State,
        now: datetime.datetime,
        saved: FrozenValue | None,
        exists: bool,
        named: str | None,
        value: float,
    ) -> None:
        if saved is not None:
            if value != _finite_number(saved.value):
                self._forget_frozen()  # the value changed: a positive answer
                return
            # the same value as saved; a restart resets last_changed, so the earlier of the two times is kept
            frozen = FrozenValue(entity, saved.value, min(saved.since, state.last_changed))
            self._frozen = frozen
            if (exists and named == entity) or now - frozen.since >= FROZEN_AFTER:
                self._raise_frozen(frozen)
            return
        if exists and named == entity:
            # the repair names this sensor, but its saved value is lost: the value seen now is the new baseline
            frozen = FrozenValue(entity, state.state, state.last_changed)
            self._frozen = frozen
            self._raise_frozen(frozen)
            return
        if now - state.last_changed >= FROZEN_AFTER:
            frozen = FrozenValue(entity, state.state, state.last_changed)
            self._frozen = frozen
            self._raise_frozen(frozen)
            return
        if exists:
            # a repair with unknown placeholders and the value not frozen long enough: baselined, not raised, so that a later
            # change removes it; it is raised at FROZEN_AFTER like any other
            self._frozen = FrozenValue(entity, state.state, state.last_changed)

    def _grace_passed(self, now: datetime.datetime) -> bool:
        """Whether the startup grace of consumption_frozen is over. It ends at the first check at least CONSUMPTION_GRACE after
        the start (that check is judged by the rules after the grace); it is never set back."""
        if not self._grace_over and self._grace_started is not None and now - self._grace_started >= CONSUMPTION_GRACE:
            self._grace_over = True
        return self._grace_over

    def _forget_frozen(self) -> None:
        """A positive answer: delete the repair and the saved value."""
        self._delete(ISSUE_CONSUMPTION_FROZEN)
        self._frozen = None

    def _raise_frozen(self, frozen: FrozenValue) -> None:
        """The repair text: the entity, the value as the language shows numbers, and since when (local time)."""
        self._create(
            ISSUE_CONSUMPTION_FROZEN,
            {
                "entity": frozen.entity,
                "value": number_text(_finite_number(frozen.value) or 0.0, self.hass.config.language),
                "since": dt_util.as_local(frozen.since).strftime("%Y-%m-%d %H:%M"),
            },
        )

    async def _check_holiday(self) -> None:
        """holiday_forgotten: judged on holiday_check, published on the action sensor by the engine (engine/holiday.py). It only
        tells, the switch is never changed. Raised on True, deleted on False (the use is really low again, or no holiday is on);
        None (cannot tell) and a missing or malformed check keep the repair as it is. A use that has never been clearly low has a
        text of its own: there is no level and no time it changed."""
        state = self.hass.states.get(self.action_sensor)
        if state is None or state.state in UNJUDGED_STATES:
            return
        verdict = state.attributes.get("holiday_check")
        if not isinstance(verdict, dict) or verdict.get("found") not in (True, False):
            return
        if not verdict["found"]:
            self._delete(ISSUE_HOLIDAY_FORGOTTEN)
            return
        since = str(verdict["since"]).replace("T", " ")
        if verdict.get("kind") == HOLIDAY_KIND_NORMAL:
            self._create(ISSUE_HOLIDAY_FORGOTTEN, {"since": since}, TEXT_HOLIDAY_NEVER_LOW)
            return
        self._create(
            ISSUE_HOLIDAY_FORGOTTEN,
            {
                "since": since,
                "changed": str(verdict["changed"]).replace("T", " "),
                "level": f"{float(verdict['level']) * 100:.0f} %",
                "recent": f"{float(verdict['recent']) * 100:.0f} %",
                "up": str(verdict["up"]),
            },
        )

    def _issue_entity(self) -> tuple[bool, str | None]:
        """Whether the consumption_frozen repair is in the issue registry, and the sensor it names. The sensor is None when the
        repair has no placeholders: the registry restores a non-persistent issue after a restart without them."""
        found = ir.async_get(self.hass).async_get_issue(DOMAIN, self._issue_id(ISSUE_CONSUMPTION_FROZEN))
        if found is None:
            return False, None
        return True, (found.translation_placeholders or {}).get("entity")
