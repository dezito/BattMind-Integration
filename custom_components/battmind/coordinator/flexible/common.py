"""What the parts of a flexible load share: the clock, the time limits and the reasons of a hold."""
from __future__ import annotations

import datetime
import math
from typing import Any

from homeassistant.util import dt as dt_util

_UTC = datetime.timezone.utc
# a running block is held (not ended, not started again) at most this long while there is no plan, or while the running entity
# is unknown or unavailable (a short Wi-Fi drop, or a restart before its integration is loaded)
HOLD_MAX_GAP = datetime.timedelta(minutes=10)
# why a running block is held (stored)
PAUSE_OFF = "off"  # no plan, and the binary sensor off (the lock over): the load really stopped, a run after it gets a new lock
PAUSE_UNKNOWN = "unknown"  # the running entity unknown or unavailable: it may have run on
PAUSE_RESTORED = "restored"  # restored after a restart, not seen running yet


def _utcnow() -> datetime.datetime:
    """The clock (tests replace it)."""
    return dt_util.utcnow()


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None
