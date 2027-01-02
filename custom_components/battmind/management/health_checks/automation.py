"""The health check of the blueprint automation."""
from __future__ import annotations

from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.core import Event, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from ..automation_inputs import blueprint_automation_ids
from ..dependency_checks import ISSUE_BLUEPRINT_LOST, _lines
from .common import AUTOMATION_ON

AUTOMATION_OFF = "off"


class AutomationChecks:
    """The check of the blueprint automation, mixed into HealthWatcher."""

    @callback
    def _automation_changed(self, event: Event) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if old is None or new is None or old.state != new.state:
            self._schedule()

    async def _async_check_blueprint(self) -> None:
        """blueprint_automation_lost: the automations of the blueprint in automations.yaml, mapped to their entities.

        An automation that was on is remembered (persisted). Once it was seen, the repair is raised when every automation
        of the file is off (or the file lists none), and deleted as soon as one is on. An automation that is not in the
        registry, or has no state, is unclear and leaves the repair as it is. An automation disabled in the registry has
        no state at all and is off. Automations kept in other files are not found and never raise the repair."""
        path = self.hass.config.path(AUTOMATION_CONFIG_PATH)
        ids = await self.hass.async_add_executor_job(blueprint_automation_ids, path, self.action_sensor)
        if self._stopped or ids is None:
            return  # the file can't be read: nothing is known
        registry = er.async_get(self.hass)
        entities: set[str] = set()
        running = unclear = False
        off: list[str] = []
        for automation_id in ids:
            entity_id = registry.async_get_entity_id("automation", "automation", automation_id)
            if entity_id is None:
                unclear = True  # not in the registry yet (a new automation or one Home Assistant has not loaded)
                continue
            entities.add(entity_id)
            entry = registry.async_get(entity_id)
            state = self.hass.states.get(entity_id)
            if entry is not None and entry.disabled_by:
                off.append(entry.name or entry.original_name or entity_id)
            elif state is None or state.state not in (AUTOMATION_ON, AUTOMATION_OFF):
                unclear = True
            elif state.state == AUTOMATION_ON:
                running = True
            else:
                off.append(state.attributes.get("friendly_name") or entity_id)
        self._watch_automations(frozenset(entities))
        if running:
            if not self._automation_seen:
                self._automation_seen = True
                await self._async_save()
            self._delete(ISSUE_BLUEPRINT_LOST)
        elif not unclear and self._automation_seen:
            self._create(ISSUE_BLUEPRINT_LOST, {"automations": _lines(off)})

    def _watch_automations(self, entities: frozenset[str]) -> None:
        """Listen to the state of the blueprint automations found by the last check (again when the set changes)."""
        if entities == self._automations:
            return
        self._automations = entities
        if self._automation_unsub is not None:
            self._automation_unsub()
            self._automation_unsub = None
        if entities:
            self._automation_unsub = async_track_state_change_event(self.hass, sorted(entities), self._automation_changed)
