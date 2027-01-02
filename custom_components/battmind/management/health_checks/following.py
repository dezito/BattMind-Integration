"""The health checks of what the battery does with the plan: battery_not_following and plan_not_followed."""
from __future__ import annotations

import datetime
import logging
import math
from typing import Any, NamedTuple

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ...const import DOMAIN
from ..dependency_checks import ISSUE_NOT_FOLLOWING, ISSUE_PLAN_NOT_FOLLOWED, NOTHING
from ..follow_watch import JUDGED_ACTIONS, Verdict
from .common import PUSH_KINDS, UNJUDGED_STATES, AUTOMATION_ON, _utcnow

_LOGGER = logging.getLogger(__name__)

FOLLOW_EVERY = datetime.timedelta(minutes=1)
# an action that has not failed again for this long says nothing about the battery now (the days of the plan check)
FOLLOW_KEEP = datetime.timedelta(days=14)
# how often the time of the last failure is moved (and saved) while the battery goes on not following
FOLLOW_NOTE = datetime.timedelta(hours=1)
# plan_not_followed: the plan check (engine/analysis/plan_check.py) must have judged at least this many hours ...
PLAN_MIN_CHECKED_HOURS = 24
# ... and at least this many of them must not match the action the battery was given ...
PLAN_MIN_MISMATCHES = 6
# ... and fewer than this share (percent) of the judged hours may match; above it the battery follows the plan well enough
PLAN_MAX_MATCH_PERCENT = 80


def _hour_text(key: str) -> str:
    """The local hour of the plan check ('2026-11-20T14') as it is read: '2026-11-20 14:00'."""
    day, _, hour = key.partition("T")
    return f"{day} {hour}:00" if len(day) == 10 and len(hour) == 2 and hour.isdigit() else key


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class NotFollowing(NamedTuple):
    """What battery_not_following knows of an action: since when the battery has not done it and when that was last seen (aware), and its
    average power when it was found (W, + charging)."""

    action: str
    since: datetime.datetime
    last: datetime.datetime
    power: int


def _aware(value: Any) -> datetime.datetime | None:
    moment = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return moment if moment is not None and moment.tzinfo is not None else None


def _not_following(data: dict) -> dict[str, NotFollowing]:
    """The saved findings by action, without those that are not in the shape the check writes. A store with a single finding (the action
    beside the sensor) is read too, and one without a time of its last failure counts from the first."""
    saved = data.get("found", [data])
    found = {}
    for item in saved if isinstance(saved, list) else []:
        if not isinstance(item, dict) or item.get("action") not in JUDGED_ACTIONS or not _is_number(item.get("power")):
            continue
        if (since := _aware(item.get("since"))) is not None:
            found[item["action"]] = NotFollowing(item["action"], since, max(since, _aware(item.get("last")) or since), round(item["power"]))
    return found


class PlanSummary(NamedTuple):
    """The plan check as it is published on the action sensor (engine/analysis/plan_check.py summarize_plan_check)."""

    days: int
    checked: int
    mismatches: int
    percent: float
    latest: list[tuple[str, str, float, float]]  # (hour as text, action key, charged kWh, discharged kWh), the latest first


def _plan_summary(value: Any) -> PlanSummary | None:
    """The published plan check, or None when it is missing or does not have the shape the check publishes."""
    if not isinstance(value, dict):
        return None
    days, checked, matching = value.get("days"), value.get("checked_hours"), value.get("matching_hours")
    percent, latest = value.get("match_percent"), value.get("latest_mismatches")
    if not (_is_count(days) and _is_count(checked) and _is_count(matching)) or matching > checked:
        return None
    if not (percent is None and checked == 0) and not _is_number(percent):
        return None
    if not isinstance(latest, list):
        return None
    rows: list[tuple[str, str, float, float]] = []
    for item in latest:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("hour"), str)
            or not isinstance(item.get("action"), str)
            or not _is_number(item.get("charged_kwh"))
            or not _is_number(item.get("discharged_kwh"))
        ):
            return None
        rows.append((_hour_text(item["hour"]), item["action"], float(item["charged_kwh"]), float(item["discharged_kwh"])))
    return PlanSummary(days, checked, checked - matching, float(percent or 0), rows)


class FollowingChecks:
    """The checks of what the battery does, mixed into HealthWatcher."""

    async def _check_plan(self) -> None:
        """plan_not_followed: judged on the plan check published on the action sensor. Fewer hours than the minimum, a
        missing or malformed summary, or an unavailable sensor is unclear and leaves the repair as it is."""
        state = self.hass.states.get(self.action_sensor)
        if state is None or state.state in UNJUDGED_STATES:
            return
        summary = _plan_summary(state.attributes.get("plan_check"))
        if summary is None or summary.checked < PLAN_MIN_CHECKED_HOURS:
            return
        found = summary.mismatches >= PLAN_MIN_MISMATCHES and summary.percent < PLAN_MAX_MATCH_PERCENT
        latest = "\n".join(
            f"- {hour}: {self._action_text(action)} – {charged:.2f} / {discharged:.2f} kWh"
            for hour, action, charged, discharged in summary.latest
        )
        self._set_issue(
            ISSUE_PLAN_NOT_FOLLOWED,
            found,
            {
                "days": str(summary.days),
                "checked": str(summary.checked),
                "mismatches": str(summary.mismatches),
                "percent": str(round(summary.percent)),
                "min_checked": str(PLAN_MIN_CHECKED_HOURS),
                "min_mismatches": str(PLAN_MIN_MISMATCHES),
                "max_percent": str(PLAN_MAX_MATCH_PERCENT),
                "latest": latest or NOTHING,
            },
        )

    async def _check_following(self) -> None:
        """battery_not_following at the start and every hour: the findings from before a restart are raised again. Each is kept until the
        battery does that action (_follow_tick). One that can't be judged any more is dropped, and nobody is told that it is over: the
        action is not used any more or has not failed again for FOLLOW_KEEP, another sensor or sign was chosen, or the sign of the battery
        power is in doubt (then it was perhaps never true; only a wrong or a missing sign has a repair of its own)."""
        now = _utcnow()
        kept = {} if self.battery_sign_doubted else {
            action: found for action, found in self._follow_found.items() if action not in self._unsupported and now - found.last <= FOLLOW_KEEP
        }
        dropped = len(kept) < len(self._follow_found) or self._follow_gone
        self._follow_found = kept
        if kept:
            self._raise_following()
        elif dropped:
            self._drop_following()
        if dropped:
            self._follow_gone = False
            await self._async_save()

    def _battery_controlled(self) -> bool:
        """Whether something is known to carry out the actions: the blueprint's automation is on. Without one (an automation of the
        user's own, Node-RED) BattMind can't see it, so the battery must have followed an action in the days of the plan check."""
        if self._automations:
            return any((state := self.hass.states.get(entity_id)) is not None and state.state == AUTOMATION_ON for entity_id in self._automations)
        if self._automation_seen:
            return False  # it was deleted
        state = self.hass.states.get(self.action_sensor)
        summary = _plan_summary(state.attributes.get("plan_check")) if state is not None else None
        return summary is not None and summary.checked > summary.mismatches

    @callback
    def _follow_tick(self, _now: datetime.datetime) -> None:
        """Every minute: judge the charge or the sale going on. Never raises: it is information only."""
        if self._stopped or not self.checked or self._following is None:
            return
        try:
            reading = self._following()
            verdict = self._follow_watch.judge(_utcnow(), reading if reading is not None and self._battery_controlled() else None)
            if verdict is not None:
                self._follow_judged(verdict)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("BattMind health check battery_not_following failed (%s)", self.prefix)

    def _follow_judged(self, verdict: Verdict) -> None:
        """The finding of the action that was judged; the other action's stays as it is (a sale says nothing about the charging)."""
        now = _utcnow()
        found = self._follow_found.get(verdict.action)
        if not verdict.following:
            if found is None:
                self._follow_found[verdict.action] = NotFollowing(verdict.action, verdict.since, now, round(verdict.power_w))
                self._raise_following()
                self._save_soon()
            elif now - found.last >= FOLLOW_NOTE:
                self._follow_found[verdict.action] = found._replace(last=now)
                self._save_soon()
        elif found is not None:
            del self._follow_found[verdict.action]
            if self._follow_found:
                self._raise_following()
            else:
                self._follow_cleared = True
                self._delete(ISSUE_NOT_FOLLOWING)
            self._save_soon()
        elif not self._follow_found and not self._follow_cleared:
            self._drop_following()  # a finding whose store was lost: nobody knows which action it was about

    def _drop_following(self) -> None:
        """Take the repair away without the push that says it is over."""
        self._follow_cleared = True
        if self._notifier is not None:
            self._notifier.forget(PUSH_KINDS[ISSUE_NOT_FOLLOWING])
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(ISSUE_NOT_FOLLOWING))

    def _raise_following(self) -> None:
        """One repair with a line per action; the push is about the action found last."""
        def words(found: NotFollowing) -> dict[str, str]:
            return {
                "action": self._action_text(found.action),
                "power": f"{found.power:+d}" if found.power else "0",
                "since": dt_util.as_local(found.since).strftime("%Y-%m-%d %H:%M"),
            }

        every = sorted(self._follow_found.values(), key=lambda found: found.since)
        lines = [f"- **{text['action']}**: {text['power']} W ({text['since']})" for text in map(words, every)]
        self._create(ISSUE_NOT_FOLLOWING, {**words(every[-1]), "findings": "\n".join(lines), "entity": self._sign_about["entity"]})

    def _action_text(self, action: str) -> str:
        """The name of the action in the language of the entry (texts/<language>.json); the key itself when there is none."""
        return self._text(f"ui.automation_test.action.{action}", action)
