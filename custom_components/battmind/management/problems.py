"""What needs the user's attention now, as one list (binary_sensor.<prefix>_problem).

Pure: no Home Assistant objects. It finds nothing itself: the coordinator hands it what the checks of the integration already say
(coordinator/problems.py). Every problem has a delay before it counts and one before it is over, so a sensor that is away for a
moment, a reload or a start never gives a false alarm.

A report has three answers, like the push notifications (notifier.py): True (it holds), False (an explicit "it is fine") and None (it
can't be judged now: nothing changes). The list is not known (None) from a start until every source has been asked once and nothing is
waiting for its delay. What was known before a restart is kept with its time: a problem that was shown stays shown until it is judged
again, so a reload is no news (a plan that keeps failing reloads the integration again and again).

The keys name what is wrong in general words, not the check that found it, so another integration can use the same ones."""
from __future__ import annotations

import datetime
import math
from dataclasses import dataclass
from typing import Any

# key -> the text ui.problem.<key>; in this order when they are equally old
PROBLEMS = (
    "start_failed",  # the integration could not start
    "plan_failed",  # no plan gets through
    "battery_level_lost",  # no battery level: the plan does not know what is in the battery
    "battery_stopped",  # the battery is stopped because of its temperature
    "sensors_unavailable",  # a sensor the plan can not be made without gives nothing
    "sensors_missing",  # a sensor is disabled or gone
    "consumption_frozen",  # the house consumption shows the same value for hours
    "battery_sign_wrong",  # charging is read as discharging and the other way round
    "battery_power_unsigned",  # charging and discharging can not be told apart
    "sensor_units",  # a sensor in a unit or a scale that is read wrong
    "prices_missing",  # no prices: the plan guesses from earlier ones
    "sell_prices_missing",  # no sell prices: what a sale is worth is guessed from earlier ones
    "price_sensors",  # a price sensor is disabled, missing or has no published prices
    "solar_sensors",  # a solar forecast sensor is disabled, missing or without hours
    "fuse_no_measurement",  # the main fuse can't be measured, so nothing is charged from the grid
    "plan_not_followed",  # the battery does not do what the plan says
    "automation_off",  # the automation that controls the battery is off
    "export_stop_failed",  # the export goes on although it should be stopped
    "history_failed",  # the hours are not saved
    "wind_gusts_missing",  # the storm warning has nothing to look at
)
# seconds a problem must hold before it counts, and be gone before it is over
DELAY = (300.0, 300.0)
DELAYS: dict[str, tuple[float, float]] = {
    "start_failed": (0.0, 0.0),  # (nothing more happens after it: BattMind stands still until it is started again)
    "battery_stopped": (900.0, 900.0),  # (a temperature that moves around its limit, like the push notification)
    "prices_missing": (1800.0, 300.0),  # (right after a start the price sensors may come later than the first plan)
    "sell_prices_missing": (1800.0, 300.0),
    "fuse_no_measurement": (600.0, 300.0),
}
# a problem from before a restart that nobody has judged since is dropped after this long (the last source to answer is the hour end)
RESTORE_WAIT = 4500.0
# and one that was saved longer ago than this is not the same one any more
RESTORE_MAX_AGE = 86400.0


@dataclass
class Problem:
    since: float  # when it was first seen (epoch seconds)
    shown: bool = False
    gone_since: float | None = None
    restored: bool = False  # from before the restart, not seen again yet


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


class ProblemList:
    """The problems of one entry. The times are epoch seconds, given by the caller."""

    def __init__(self) -> None:
        self._found: dict[str, Problem] = {}
        self._settled = False  # the list has been known once since the start
        self._restored_at = 0.0

    def report(self, key: str, active: bool | None, now: float) -> None:
        """What a source says about a problem: True, False or None (not judged: nothing changes)."""
        if active is None or key not in PROBLEMS:
            return
        problem = self._found.get(key)
        if active:
            if problem is None:
                problem = self._found[key] = Problem(since=now)
            problem.gone_since, problem.restored = None, False
        elif problem is not None:
            problem.restored = False
            if problem.shown:
                problem.gone_since = now if problem.gone_since is None else problem.gone_since
            else:
                del self._found[key]  # it never counted (or was only remembered from before the restart)

    def evaluate(self, now: float, judged: bool) -> None:
        """Let the delays pass. judged: every source has been asked since the start."""
        for key, problem in list(self._found.items()):
            before, after = DELAYS.get(key, DELAY)
            if problem.restored:
                if now - self._restored_at >= RESTORE_WAIT:
                    del self._found[key]
            elif not problem.shown:
                problem.shown = now - problem.since >= before
            elif problem.gone_since is not None and now - problem.gone_since >= after:
                del self._found[key]
        self._settled = self._settled or (judged and all(problem.shown for problem in self._found.values()))

    @property
    def shown(self) -> list[tuple[str, float]]:
        """(key, since) of the problems that count now, the oldest first."""
        found = [(key, problem.since) for key, problem in self._found.items() if problem.shown]
        return sorted(found, key=lambda item: (item[1], PROBLEMS.index(item[0])))

    @property
    def state(self) -> bool | None:
        """True: something needs attention, False: nothing does, None: that is not known yet."""
        if self.shown:
            return True
        return False if self._settled else None

    def as_dict(self, now: float) -> dict[str, Any]:
        """What is kept over a restart."""
        kept = {key: problem for key, problem in self._found.items() if problem.gone_since is None}
        return {"saved": now, "problems": {key: problem.since for key, problem in kept.items()}, "shown": [key for key, problem in kept.items() if problem.shown]}

    def restore(self, data: Any, now: float) -> None:
        """What was known before the restart. Anything malformed or too old is dropped; what is seen already keeps its report, with
        the earlier time."""
        saved = _number(data.get("saved")) if isinstance(data, dict) else None
        problems = data.get("problems") if isinstance(data, dict) else None
        if saved is None or not isinstance(problems, dict) or not 0.0 <= now - saved <= RESTORE_MAX_AGE:
            return
        shown = data.get("shown") if isinstance(data.get("shown"), list) else []
        self._restored_at = now
        for key, value in problems.items():
            since = _number(value)
            if key not in PROBLEMS or since is None or since > now:
                continue
            if (known := self._found.get(key)) is not None:
                known.since = min(known.since, since)
            else:
                self._found[key] = Problem(since=since, shown=key in shown, restored=True)


def listed(problems: list[tuple[str, float]], text, tz: datetime.tzinfo) -> list[dict[str, str]]:
    """The attribute `problems`: [{"key", "text", "since"}], the time with its offset."""
    return [
        {"key": key, "text": text(f"ui.problem.{key}"), "since": datetime.datetime.fromtimestamp(since, tz).isoformat(timespec="minutes")}
        for key, since in problems
    ]
