"""The problem sensor (binary_sensor.<prefix>_problem): asks the checks BattMind already has and keeps their answers in one list
(management/problems.py). It only reads: no plan, repair or notification depends on it.

The sources:
- the repairs of this entry in the issue registry (health_checks.py, dependency_checks.py). One the user ignores is no problem: it is
  the user's own choice. Left out are the ones that are only a hint or about a choice of the user (NOT_PROBLEMS).
- the conditions the engine and the coordinator report for the push notifications, whatever the user has chosen to be told.
- the last calculation: it failed, or none has come through for so long that the action no longer counts (the blueprint's fail-safe).
- the main fuse without a measurement.

A source that fails says nothing (None) and is logged once; the others are judged as usual."""
from __future__ import annotations

import datetime
import logging
import time
from collections.abc import Callable
from typing import Any

from homeassistant.core import Event, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, PROBLEM_KEY
from ..management import dependency_checks as checks
from ..management.problems import ProblemList, listed
from ..utils.site import site_entry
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
    "battery_not_following": (checks.ISSUE_NOT_FOLLOWING,),
    "automation_off": (checks.ISSUE_BLUEPRINT_LOST,),
    "export_stop_failed": (checks.ISSUE_EXPORT_STOP_NOT_WORKING,),
    "wind_gusts_missing": (checks.ISSUE_STORM_GUSTS,),
}
# repairs that are no problem: a hint about the setup, a reminder of the user's own choice, the look of a saved dashboard
NOT_PROBLEMS = (checks.ISSUE_SELL_NEAR_BUY, checks.ISSUE_HOLIDAY_FORGOTTEN, checks.ISSUE_OLD_CARDS)
# condition of the push notifications -> problem (the others are news or the user's own choice: a storm, a target that quiet hours
# keep the battery from, something learned). plan_not_followed, battery_not_following, entities_missing and consumption_frozen are repairs too
CONDITIONS = {
    "startup_failed": "start_failed",
    "history_failing": "history_failed",
    "battery_level_lost": "battery_level_lost",
    "temperature_stop": "battery_stopped",
    "prices_missing": "prices_missing",
    "sell_prices_missing": "sell_prices_missing",
}
FUSE_FAULTS = ("no_measurement", "error")
# the problems that say that the battery does not do what the plan says
BATTERY_FAULTS = ("battery_not_following", "plan_not_followed", "automation_off", "fuse_no_measurement")


class CoordinatorProblems:
    """Keeps the list of problems up to date and tells the sensor when it changed."""

    def _init_problems(self) -> None:
        self.problems = ProblemList()
        self.health_watcher: Any = None  # management/health_checks.py, made in async_setup
        self._problem_sources_failed: set[str] = set()  # logged once, until they work again
        self._start_failed_at: datetime.datetime | None = None
        self._plan_fails = False  # what this check found
        self._problems_published: tuple | None = None

    def battery_faults(self) -> frozenset[str]:
        """Snapshot.battery_faults: the shown problems that make the battery do something else than the plan, and "grid_off" in an outage.
        Never raises: the calculation goes before what is only an advice."""
        try:
            site = getattr(site_entry(self.hass), "runtime_data", None)
            outage = ("grid_off",) if getattr(site, "grid_off", False) is True else ()
            return frozenset((*outage, *(key for key, _ in self.problems.shown if key in BATTERY_FAULTS)))
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not see whether the battery follows the plan")
            return frozenset(("unknown",))

    def _start_problems(self) -> None:
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._problems_tick, CHECK_EVERY))
        self.entry.async_on_unload(self.hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, self._problem_issue_changed))

    @property
    def problem_attributes(self) -> dict[str, Any]:
        found = listed(self.problems.shown, self.t, dt_util.get_default_time_zone())
        return {"count": len(found), "keys": [problem["key"] for problem in found], "problems": found}

    @callback
    def _problem_condition(self, kind: str, active: bool | None) -> None:
        """A condition of the push notifications, also when no notification is wanted. They are not asked every minute: one that can't
        be judged keeps the answer before it."""
        if (key := CONDITIONS.get(kind)) is None or active is None:
            return
        if key == "start_failed":
            # one that failed can still have come so far that BattMind goes on (self.started): then the plans after it decide
            self._start_failed_at = dt_util.utcnow() if active else None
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
        self._ask_problem_source("list", self._check_problems)

    def _check_problems(self) -> None:
        now = time.time()
        self._plan_fails = False
        asked = self._ask_problem_sources(now)
        self.problems.evaluate(now, asked)
        # (a plan_failed that is only remembered from before the restart says nothing about this start)
        if self._start_failed_at is not None and self._plan_fails and {"start_failed", "plan_failed"} <= {key for key, _ in self.problems.shown}:
            self._start_failed_at = None  # it runs, but no plan gets through: that is what is wrong now
            self.problems.report("start_failed", False, now)
            self.problems.evaluate(now, asked)
        published = (self.problems.state, *self.problems.shown)
        if published != self._problems_published:
            self._problems_published = published
            async_dispatcher_send(self.hass, self.signal, PROBLEM_KEY)

    def _ask_problem_source(self, name: str, ask: Callable[[], Any]) -> Any:
        """What a source says; None when it fails, which is logged once until it works again."""
        try:
            said = ask()
        except Exception:  # noqa: BLE001 - it is only shown: it must take neither a calculation nor the other problems with it
            if name not in self._problem_sources_failed:
                _LOGGER.exception("The problems of BattMind could not be checked (%s). Not logged again until it works", name)
            self._problem_sources_failed.add(name)
            return None
        self._problem_sources_failed.discard(name)
        return said

    def _ask_problem_sources(self, now: float) -> bool:
        """Report what every source says now. True when all of them have been asked since the start."""
        action = self.attributes.get("powerwall_action") or {}
        ask = self._ask_problem_source
        checked = ask("checks", lambda: self.health_watcher is not None and self.health_watcher.checked) is True
        for key, names in ISSUES.items():
            self.problems.report(key, ask(f"repair {key}", lambda names=names: self._issue_answer(names, checked)), now)
        self.problems.report("sensors_unavailable", ask("sensors", self._sensors_unavailable), now)
        self.problems.report("fuse_no_measurement", ask("main fuse", self._fuse_unmeasured), now)
        plan_failed = ask("plan", lambda: self._plan_answer(action))
        self.problems.report("plan_failed", plan_failed, now)
        self._plan_fails = plan_failed is True
        # a start that failed but goes on is over with the first plan since then that gets through
        if self._start_failed_at is not None and plan_failed is False and self._planned_since(action, self._start_failed_at):
            self._start_failed_at = None
            self.problems.report("start_failed", False, now)
        return checked and "calculation_ok" in action and not self._problem_sources_failed - {"list"}

    def _issue_answer(self, names: tuple[str, ...], checked: bool) -> bool | None:
        """An open repair the user has not chosen to ignore. Before the first check a repair that is not there says nothing."""
        registry = ir.async_get(self.hass)
        issues = [registry.async_get_issue(DOMAIN, f"{self.entry.entry_id}_{name}") for name in names]
        if any(issue is not None and issue.active and issue.dismissed_version is None for issue in issues):
            return True
        return False if checked else None

    def _sensors_unavailable(self) -> bool | None:
        if self.health_watcher is None:
            return None
        waiting, unsure = self.health_watcher.unavailable_sensors()
        return True if waiting else None if unsure else False

    def _fuse_unmeasured(self) -> bool | None:
        if self.grid_limiter is None:
            return False
        reason = (self.attributes.get(GRID_LIMIT_KEY) or {}).get("reason")
        # (no reason yet: the limit has not been calculated since the start, which does not say that the fault is over)
        return None if reason is None else reason in FUSE_FAULTS

    def _plan_answer(self, action: dict[str, Any]) -> bool | None:
        """None after a start that failed so early that nothing runs: that is start_failed, not two problems."""
        return None if self._start_failed_at is not None and not self.started else self._plan_failed(action)

    @staticmethod
    def _planned_since(action: dict[str, Any], moment: datetime.datetime) -> bool:
        """Only a calculation that succeeds renews `updated`."""
        updated = dt_util.parse_datetime(str(action.get("updated") or ""))
        return updated is not None and updated.tzinfo is not None and updated >= moment

    @staticmethod
    def _plan_failed(action: dict[str, Any]) -> bool | None:
        """The last calculation failed, or the action it gave has run out; None before the first one."""
        if "calculation_ok" not in action:
            return None
        until = dt_util.parse_datetime(str(action.get("valid_until") or ""))
        return action["calculation_ok"] is not True or (until is not None and until.tzinfo is not None and dt_util.utcnow() >= until)
