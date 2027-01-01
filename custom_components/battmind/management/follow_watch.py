"""battery_not_following: BattMind asks for a charge or a sale now, and the battery does not do it (management/health_checks.py).

Pure. The plan check (engine/analysis/plan_check.py) judges whole hours over 14 days; this is the fast alarm of the action going on.
Only the two actions that ask for a power of their own are judged: grid_charging and force_discharge. In the others the power follows
the house and the sun.

Every minute there is a Reading, or None when nothing may be judged (coordinator/following.py: a test, a failed plan, an outage, the
automation off ...). The battery does not follow when its power in the direction of the action has stayed under MOVING_W for JUDGE_AFTER, in
every sample; the other direction is that too. The time begins SETTLE after the action was first seen, or after whatever kept the
battery from it was over: a command may have to be sent again by the automation (its repeat interval, 5 minutes by default).

Nothing of the timing is saved: after a restart it begins again, so a stale time never raises the repair."""
from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import NamedTuple

CHARGE, SELL = "grid_charging", "force_discharge"
JUDGED_ACTIONS = (CHARGE, SELL)

SETTLE = datetime.timedelta(minutes=5)
JUDGE_AFTER = datetime.timedelta(minutes=15)
CLEAR_AFTER = datetime.timedelta(minutes=3)
MAX_GAP = datetime.timedelta(minutes=3)  # longer than this between two samples (or without a number): the time begins again
MIN_SAMPLES = 12  # of the 15 or 16 a run of JUDGE_AFTER has: the samples must cover it
MOVING_W = 100.0  # the same as PLAN_CHECK_MIN_KWH in an hour: under it a battery does not move (its standby use, the noise of the sensor)
MIN_ASKED_W = 500.0  # a smaller power asked for (a small battery, little room on the main fuse) is too close to MOVING_W to judge
LEVEL_MARGIN = 5.0  # points from the highest and the lowest level: the battery or the inverter may hold back there
LEVEL_LOW = 10.0  # and never judged at or under this level in a sale, whatever the setting: many batteries stop there by themselves
LEVEL_MOVED = 1.0  # points the level has moved as asked: the battery follows, and it is the power sensor that says something else
SUN_SHARE = 0.5  # a sale with the sun at this share of the sale's power or more: the inverter may have no room for the battery
FULL_SHARE = 0.8  # this share of the power asked for is the action, when what normal operation would have moved is not known


@dataclass(frozen=True)
class Reading:
    """What is measured now. None is always "not known", never 0."""

    action: str
    asked_w: float  # the power of the action: the configured one, or what the main fuse leaves of it
    battery_w: float | None  # + charging, - discharging
    level: float | None
    level_min: float  # the lowest level a sale goes to (the reserve for the house counts)
    level_max: float
    solar_w: float | None  # 0 without a solar sensor and in the dark
    house_w: float | None
    export_w: float | None = None  # what goes to the grid, from a sensor with a sign


class Verdict(NamedTuple):
    """following False: the battery has not done what was asked since `since`, with power_w on average (+ charging)."""

    following: bool
    action: str
    since: datetime.datetime
    power_w: float


def can_follow(reading: Reading) -> bool | None:
    """Whether the battery should be able to do it. None: a number is missing (a sensor that drops out for a moment)."""
    if reading.action not in JUDGED_ACTIONS or reading.asked_w < MIN_ASKED_W:
        return False
    if reading.level is None or reading.battery_w is None:
        return None
    if reading.action == CHARGE:
        return reading.level < min(reading.level_max, 100.0) - LEVEL_MARGIN
    if reading.solar_w is None:
        return None
    return reading.level > max(reading.level_min + LEVEL_MARGIN, LEVEL_LOW) and reading.solar_w < SUN_SHARE * reading.asked_w


def toward(reading: Reading) -> float:
    """The battery power in the direction of the action (W)."""
    watts = reading.battery_w or 0.0
    return watts if reading.action == CHARGE else -watts


def proves(reading: Reading) -> bool:
    """The battery moves more than normal operation could: the sun alone also charges it, and the house alone also discharges it. An export
    above all the sun gives also comes from the battery. Without any of those measurements it takes nearly the whole power asked for."""
    if reading.action == SELL and reading.export_w is not None and reading.solar_w is not None:
        if reading.export_w - max(reading.solar_w, 0.0) >= MOVING_W and toward(reading) >= MOVING_W:
            return True
    normal = reading.solar_w if reading.action == CHARGE else reading.house_w
    if normal is None:
        return toward(reading) >= FULL_SHARE * reading.asked_w
    return toward(reading) - max(normal, 0.0) >= MOVING_W


class FollowWatch:
    """The timing of both answers."""

    def __init__(self) -> None:
        self._action: str | None = None
        self._last: datetime.datetime | None = None
        self._ready: datetime.datetime | None = None  # since when the action holds and nothing keeps the battery from it
        self._forget_run()

    def _forget_run(self) -> None:
        self._run: list[float] = []  # the battery power of each sample that did not follow
        self._run_start: datetime.datetime | None = None
        self._run_level = 0.0
        self._known: datetime.datetime | None = None
        self._proven: datetime.datetime | None = None

    def reset(self) -> None:
        self._action = self._last = self._ready = None
        self._forget_run()

    def judge(self, now: datetime.datetime, reading: Reading | None) -> Verdict | None:
        """One sample. None: no conclusion, what was found stays as it is."""
        if reading is None or reading.action not in JUDGED_ACTIONS:
            self.reset()
            return None
        gap = self._last is not None and not datetime.timedelta(0) <= now - self._last <= MAX_GAP
        if reading.action != self._action or gap:
            self.reset()
            self._action, self._ready = reading.action, now
        self._last = now
        able = can_follow(reading)
        if able is False:
            self._forget_run()
            self._ready = now
            return None
        if able is None:
            self._proven = None
            if self._known is not None and now - self._known > MAX_GAP:
                self._forget_run()
            return None
        if self._ready is None or now - self._ready < SETTLE:
            return None
        if toward(reading) >= MOVING_W:
            proven = self._proven or now
            self._forget_run()
            if not proves(reading):
                return None
            self._proven = proven
            return Verdict(True, reading.action, proven, reading.battery_w or 0.0) if now - proven >= CLEAR_AFTER else None
        self._proven = None
        if self._known is not None and now - self._known > MAX_GAP:
            self._forget_run()
        level = reading.level or 0.0
        if self._run_start is None:
            self._run_start, self._run_level = now, level
        self._known = now
        moved = level - self._run_level
        if (moved if reading.action == CHARGE else -moved) >= LEVEL_MOVED:
            self._forget_run()
            return None
        self._run.append(reading.battery_w or 0.0)
        if now - self._run_start < JUDGE_AFTER or len(self._run) < MIN_SAMPLES:
            return None
        return Verdict(False, reading.action, self._run_start, sum(self._run) / len(self._run))
