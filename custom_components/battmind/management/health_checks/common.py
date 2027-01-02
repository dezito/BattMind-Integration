"""What several health checks share: the clock, the states that are not judged and the repairs that are also pushed."""
from __future__ import annotations

import datetime

from homeassistant.util import dt as dt_util

from ..dependency_checks import (
    ISSUE_CONSUMPTION_FROZEN,
    ISSUE_ENTITIES_MISSING,
    ISSUE_NOT_FOLLOWING,
    ISSUE_PLAN_NOT_FOLLOWED,
)

# the repairs that are also pushed (management/notifier.py): repair -> kind of the push notification
PUSH_KINDS = {
    ISSUE_ENTITIES_MISSING: "entities_missing",
    ISSUE_PLAN_NOT_FOLLOWED: "plan_not_followed",
    ISSUE_NOT_FOLLOWING: "battery_not_following",
    ISSUE_CONSUMPTION_FROZEN: "consumption_frozen",
}
# a sensor in one of these states is not judged: it keeps its previous verdict
UNJUDGED_STATES = ("unavailable", "unknown")
AUTOMATION_ON = "on"


def _utcnow() -> datetime.datetime:
    """The clock of the history reads of the value checks (tests set it to age a read)."""
    return dt_util.utcnow()
