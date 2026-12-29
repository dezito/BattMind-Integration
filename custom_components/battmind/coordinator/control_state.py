"""In-memory state of the changing AI tools (llm_control.py): the pending previews, the rate limit, the lock and the change log.

Kept in a module without the llm import: the coordinator uses it, and a missing AI library must never stop it. Nothing is kept over
a reload: the state belongs to the coordinator of the entry, and the coordinator is made again when the entry is set up again.
Times are aware UTC; the change log keeps local times as text for the status tool.
"""
from __future__ import annotations

import asyncio
import datetime
import secrets
from dataclasses import dataclass
from typing import Any

CODE_VALID = datetime.timedelta(minutes=5)
RATE_LIMIT = 10  # applied changes per entry ...
RATE_WINDOW = datetime.timedelta(hours=1)  # ... in this window (UTC)
LOG_KEEP = 50
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, no 1/I/L: read out loud, typed back


def new_code() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(8))


def plain(value: Any) -> Any:
    """A value as the change log and the status tool show it: datetimes as ISO text, everything else as it is."""
    if isinstance(value, datetime.datetime):
        return value.isoformat(timespec="minutes")
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    return value


@dataclass(frozen=True)
class Pending:
    """One preview: exactly what an apply may write, and the state the preview was worked out from."""

    kind: str  # hold, release, extra_set, extra_clear
    target: str  # the entry id
    request: dict[str, Any]  # the arguments of the preview (an apply must repeat them)
    values: dict[str, Any]  # what an apply writes
    fingerprint: Any  # the state the preview was worked out from
    actor: tuple[Any, ...]  # agent, platform and user of the preview
    expires: datetime.datetime  # UTC


class ControlState:
    """Pending previews (single use), the rate limit, the lock of the writes and the change log of one entry."""

    def __init__(self) -> None:
        self.pending: dict[str, Pending] = {}
        self.lock = asyncio.Lock()
        self.log: list[dict[str, Any]] = []
        self._applied: list[datetime.datetime] = []

    def add_pending(self, pending: Pending, now: datetime.datetime) -> str:
        """Keep a preview and return its code. Expired previews are dropped first."""
        for code in [code for code, item in self.pending.items() if item.expires <= now]:
            del self.pending[code]
        code = new_code()
        while code in self.pending:
            code = new_code()
        self.pending[code] = pending
        return code

    def take(self, code: str) -> Pending | None:
        """The preview of a code. A code is single use: it is gone after any attempt, right or wrong."""
        return self.pending.pop(code, None)

    def rate_limited(self, now: datetime.datetime) -> bool:
        self._applied = [moment for moment in self._applied if now - moment < RATE_WINDOW]
        return len(self._applied) >= RATE_LIMIT

    def record(self, now: datetime.datetime, when: str, what: str, old: Any, new: Any) -> None:
        """A change that was applied and read back: counted for the rate limit and kept for the status tool."""
        self._applied.append(now)
        self.log.append({"time": when, "what": what, "old": plain(old), "new": plain(new)})
        del self.log[:-LOG_KEEP]
