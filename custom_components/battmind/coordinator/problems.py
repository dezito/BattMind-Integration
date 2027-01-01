"""The problem sensor (binary_sensor.<prefix>_problem): asks the checks BattMind already has and keeps their answers in one list
(management/problems.py). It only reads: no plan, repair or notification depends on it.

The sources:
- the repairs of this entry in the issue registry (health_checks.py, dependency_checks.py). One the user ignores is no problem: it is
  the user's own choice. Left out are the ones that are only a hint or about a choice of the user (NOT_PROBLEMS).
- the conditions the engine and the coordinator report for the push notifications, whatever the user has chosen to be told.
- the last calculation: it failed, or none has come through for so long that the action no longer counts (the blueprint's fail-safe).
- the main fuse without a measurement."""
from __future__ import annotations

import datetime
import logging
import time
from typing import Any

from homeassistant.core import Event, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, PROBLEM_KEY
from ..management import dependency_checks as checks
from ..management.problems import ProblemList, listed
from .grid_limit import GRID_LIMIT_KEY

_LOGGER = logging.getLogger(__name__)

CHECK_EVERY = datetime.timedelta(minutes=1)

# problem -> the repairs that say it
ISSUES: dict[str, tuple[str, ...]] = {
    "sensors_missing": (checks.ISSUE_ENTITIES_MISSING,),
    "consumption_frozen": (checks.ISSUE_CONSUMPTION_FROZEN,),
    "battery_sign_wrong": (checks.ISSUE_BATTERY_SIGN,),
    "battery_power_unsigned": (checks.ISSUE_BATTERY_UNSIGNED,),
    "sensor_units": (checks.ISSUE_ENTITY_UNITS, checks.ISSUE_POWER_WITHOUT_UNIT, checks.ISSUE_BATTERY_FRACTION, checks.ISSUE_PRICE_UNIT),
    "price_sensors": (checks.ISSUE_STROMLIGNING, checks.ISSUE_FORECAST_ONLY),
    "solar_sensors": (checks.ISSUE_SOLCAST,),
    "plan_not_followed": (checks.ISSUE_PLAN_NOT_FOLLOWED,),
    "automation_off": (checks.ISSUE_BLUEPRINT_LOST,),
    "export_stop_failed": (checks.ISSUE_EXPORT_STOP_NOT_WORKING,),
    "wind_gusts_missing": (checks.ISSUE_STORM_GUSTS,),
}
# repairs that are no problem: a hint about the setup, a reminder of the user's own choice, the look of a saved dashboard
NOT_PROBLEMS = (checks.ISSUE_SELL_NEAR_BUY, checks.ISSUE_HOLIDAY_FORGOTTEN, checks.ISSUE_OLD_CARDS)
# condition of the push notifications -> problem (the others are news or the user's own choice: a storm, a target that quiet hours
# keep the battery from, something learned). plan_not_followed, entities_missing and consumption_frozen are repairs too
CONDITIONS = {
    "startup_failed": "start_failed",
    "history_failing": "history_failed",
    "battery_level_lost": "battery_level_lost",
    "temperature_stop": "battery_stopped",
    "prices_missing": "prices_missing",
    "sell_prices_missing": "sell_prices_missing",
}
FUSE_FAULTS = ("no_measurement", "error")


class CoordinatorProblems:
    """Keeps the list of problems up to date and tells the sensor when it changed."""

    def _init_problems(self) -> None:
        self.problems = ProblemList()
        self.health_watcher: Any = None  # management/health_checks.py, made in async_setup
        self._problems_published: tuple | None = None

    def _start_problems(self) -> None:
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._problems_tick, CHECK_EVERY))
        self.entry.async_on_unload(self.hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, self._problem_issue_changed))

    @property
    def problem_attributes(self) -> dict[str, Any]:
        found = listed(self.problems.shown, self.t, dt_util.get_default_time_zone())
        return {"count": len(found), "keys": [problem["key"] for problem in found], "problems": found}

    @callback
    def _problem_condition(self, kind: str, active: bool | None) -> None:
        """A condition of the push notifications, also when no notification is wanted."""
        if (key := CONDITIONS.get(kind)) is not None:
            self.problems.report(key, active, time.time())

    @callback
    def _problem_issue_changed(self, event: Event) -> None:
        if event.data.get("domain") == DOMAIN:
            self.check_problems()

    @callback
    def _problems_tick(self, _now: datetime.datetime) -> None:
        self.check_problems()

    @callback
    def check_problems(self) -> None:
        """Ask every source and publish the list when it changed. Never raises: it is only shown."""
        now = time.time()
        try:
            asked = self._ask_problem_sources(now)
        except Exception:  # noqa: BLE001 - the sensor must not take a calculation with it
            _LOGGER.exception("The problems of BattMind could not be checked")
            return
        self.problems.evaluate(now, asked)
        published = (self.problems.state, *self.problems.shown)
        if published != self._problems_published:
            self._problems_published = published
            async_dispatcher_send(self.hass, self.signal, PROBLEM_KEY)

    def _ask_problem_sources(self, now: float) -> bool:
        """Report what every source says now. True when all of them have been asked since the start."""
        action = self.attributes.get("powerwall_action") or {}
        health = self.health_watcher
        checked = health is not None and health.checked
        registry = ir.async_get(self.hass)
        for key, names in ISSUES.items():
            issues = [registry.async_get_issue(DOMAIN, f"{self.entry.entry_id}_{name}") for name in names]
            found = any(issue is not None and issue.active and issue.dismissed_version is None for issue in issues)
            # (before the first check a repair that is not there says nothing)
            self.problems.report(key, True if found else False if checked else None, now)
        if health is not None:
            waiting, unsure = health.unavailable_sensors()
            self.problems.report("sensors_unavailable", True if waiting else None if unsure else False, now)
        failed_start = any(key == "start_failed" for key, _ in self.problems.shown)
        self.problems.report("plan_failed", None if failed_start else self._plan_failed(action), now)
        fuse = (self.attributes.get(GRID_LIMIT_KEY) or {}).get("reason")
        # (no reason yet: the limit has not been calculated since the start, which does not say that the fault is over)
        self.problems.report("fuse_no_measurement", False if self.grid_limiter is None else None if fuse is None else fuse in FUSE_FAULTS, now)
        return checked and "calculation_ok" in action

    @staticmethod
    def _plan_failed(action: dict[str, Any]) -> bool | None:
        """The last calculation failed, or the action it gave has run out; None before the first one."""
        if "calculation_ok" not in action:
            return None
        until = dt_util.parse_datetime(str(action.get("valid_until") or ""))
        return action["calculation_ok"] is not True or (until is not None and until.tzinfo is not None and dt_util.utcnow() >= until)
