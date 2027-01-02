"""The health check of the export stop automations: export_stop_not_working."""
from __future__ import annotations

import datetime

from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.core import Event, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from ...const import DOMAIN
from ...const.settings import EXPORT_STOP_KEY
from ..automation_inputs import export_stop_measurements
from ..dependency_checks import ISSUE_EXPORT_STOP_NOT_WORKING
from ..export_watch import GRACE, ExportWatch, export_watts
from .common import _utcnow


def _watch_key(cfg: dict) -> tuple[str, float, str]:
    """One timing per measurement: the same meter with another limit or sign is another measurement."""
    return cfg["power"], cfg["limit"], cfg["sign"]


class ExportChecks:
    """The check of the export stop, mixed into HealthWatcher."""

    def export_sensors(self) -> list[tuple[str, str]]:
        """(power sensor, "positive" or "negative" for an export) of the export stop automations of the blueprint: the only signed
        measurement of the grid BattMind knows of."""
        return [(cfg["power"], cfg["sign"]) for cfg in self._export_cfgs]

    async def _check_export_stop(self) -> None:
        """export_stop_not_working: reads the export stop automations of the blueprint (executor), then judges the states.

        The file is read again at every check, so an automation that is added, changed or removed is found at once (the
        automations are reloaded). The stop sensor is found by its unique id in the entity registry, so a renamed entity is
        still watched. A file that can't be read is unclear: the repair and the timings stay as they are. Without such an
        automation, or one without a power sensor, nothing is measured and the repair is deleted."""
        entity = er.async_get(self.hass).async_get_entity_id("binary_sensor", DOMAIN, f"{self.entry.entry_id}_{EXPORT_STOP_KEY}")
        if entity is None:
            return  # not in the registry yet: nothing is known
        path = self.hass.config.path(AUTOMATION_CONFIG_PATH)
        found = await self.hass.async_add_executor_job(export_stop_measurements, path, entity)
        if self._stopped or found is None:
            return
        self._export_known = True
        self._export_stop = entity
        self._export_cfgs = found
        self._export_watches = {_watch_key(cfg): self._export_watches.get(_watch_key(cfg), ExportWatch()) for cfg in found}
        self._watch_export(frozenset({entity, *(cfg["power"] for cfg in found)}))
        self._judge_export()

    def _watch_export(self, entities: frozenset[str]) -> None:
        """Listen to the export stop and the power sensors of the measurements found by the last check (again when they change)."""
        if entities == self._export_entities:
            return
        self._export_entities = entities
        if self._export_unsub is not None:
            self._export_unsub()
            self._export_unsub = None
        if entities:
            self._export_unsub = async_track_state_change_event(self.hass, sorted(entities), self._export_changed)

    @callback
    def _export_changed(self, _event: Event) -> None:
        self._judge_export()

    @callback
    def _export_timer(self, _now: datetime.datetime) -> None:
        self._export_later = None
        self._judge_export()

    @callback
    def _judge_export(self) -> None:
        """The repair from the states, for every measured automation: raised when the stop is on and an export is above its
        limit for GRACE; deleted when none is, for GRACE, with the stop on (export_watch.py). A stop that is off is no
        conclusion, and so is an unknown state.

        Created once when it is raised and deleted when it is not: the states change often, the issue registry is not
        written for each change. While a timing runs a timer judges again when GRACE has passed, since a power sensor that
        stays the same sends no state."""
        if not self._export_known or self._stopped:
            return
        if not self._export_cfgs:
            for watch in self._export_watches.values():
                watch.reset()
            if self._export_raised is not False:  # None: not judged since the start, a repair from before may still be there
                self._export_raised = False
                self._set_issue(ISSUE_EXPORT_STOP_NOT_WORKING, False, {})
            return
        stop = self.hass.states.get(self._export_stop)
        stop_on = stop is not None and stop.state == "on"  # any other state (off, unavailable, unknown) is a gap in the judgement
        solar = self.hass.states.get(self._solar_entity) if self._solar_entity else None
        solar_w = None  # no solar sensor is configured
        if self._solar_entity:
            # a sensor that gives no number (many are unavailable at night) does not show that the sun could have exported: 0 W
            read = None if solar is None else export_watts(solar.state, solar.attributes.get("unit_of_measurement"), "positive")
            solar_w = abs(read) if read is not None else 0.0  # (read without its sign, as everywhere else)
        now = _utcnow()
        verdicts: list[tuple[dict, bool | None]] = []
        for cfg in self._export_cfgs:
            meter = self.hass.states.get(cfg["power"])
            watts = None if meter is None else export_watts(meter.state, meter.attributes.get("unit_of_measurement"), cfg["sign"])
            verdicts.append((cfg, self._export_watches[_watch_key(cfg)].judge(now, stop_on, watts, cfg["limit"], solar_w)))
        raised = [cfg for cfg, verdict in verdicts if verdict is True]
        if not raised and any(verdict is None for _cfg, verdict in verdicts):
            if any(watch.pending for watch in self._export_watches.values()) and self._export_later is None:
                self._export_later = async_call_later(self.hass, GRACE + datetime.timedelta(seconds=1), self._export_timer)
            return
        verdict = bool(raised)
        if verdict == self._export_raised:
            return
        self._export_raised = verdict
        cfg = raised[0] if raised else self._export_cfgs[0]
        self._set_issue(ISSUE_EXPORT_STOP_NOT_WORKING, verdict, {"power": cfg["power"], "limit": f"{cfg['limit']:g}"})
