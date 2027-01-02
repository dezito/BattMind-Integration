"""What is kept in memory for the debug export: the last log records, and the last jobs with their snapshots."""
from __future__ import annotations

import datetime
import logging
import traceback
from collections import deque
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ...engine import JobResult, Snapshot

LOG_RECORDS = 1000
JOB_HISTORY = 50
SNAPSHOTS = 2
# jobs of the debug services themselves are not part of the history
DEBUG_JOBS = {"debug_info", "debug_state"}
# the snapshot of the last planning job is kept as well, so small jobs cannot push it out
PLANNING_JOBS = {"charge_if_needed"}
# larger job arguments (the databases of startup, statistics) are not kept
MAX_ARG_ITEMS = 50


# ---------------------------------------------------------------------- #
# Log ring buffer
# ---------------------------------------------------------------------- #


class _LogBuffer(logging.Handler):
    """The last log records of the package (what the logger level lets through)."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: deque[dict[str, Any]] = deque(maxlen=LOG_RECORDS)
        self._formatter = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            item = {
                "time": datetime.datetime.fromtimestamp(record.created).isoformat(timespec="milliseconds"),
                "level": record.levelname,
                "logger": record.name,
                "thread": record.threadName,
                "message": record.getMessage(),
            }
            if record.exc_info:
                item["traceback"] = self._formatter.formatException(record.exc_info)
            self.records.append(item)
        except Exception:  # noqa: BLE001
            self.handleError(record)


LOG_BUFFER = _LogBuffer()


def install_log_buffer() -> None:
    package_logger = logging.getLogger(__package__.rsplit(".", 2)[0])
    if LOG_BUFFER not in package_logger.handlers:
        package_logger.addHandler(LOG_BUFFER)


# ---------------------------------------------------------------------- #
# Job history
# ---------------------------------------------------------------------- #


def _arg_summary(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple, set)) and len(value) > MAX_ARG_ITEMS:
        return f"<{type(value).__name__} with {len(value)} items, not exported>"
    return value


class DebugRecorder:
    """The last jobs of a coordinator and the snapshots they ran with."""

    def __init__(self) -> None:
        self.jobs: deque[dict[str, Any]] = deque(maxlen=JOB_HISTORY)
        self.snapshots: deque[dict[str, Any]] = deque(maxlen=SNAPSHOTS)
        self.failed: dict[str, Any] | None = None
        self.planning: dict[str, Any] | None = None

    def record(self, job_name: str, args: tuple, snapshot: Snapshot, result: JobResult, rule: Any) -> None:
        if job_name in DEBUG_JOBS:
            return
        job = {
            "job": job_name,
            "now": snapshot.now.isoformat(),
            "seconds": round(result.duration, 3),
            "error": f"{type(result.error).__name__}: {result.error}" if result.error else None,
            "charging_rule": rule,
        }
        if result.error:
            job["traceback"] = "".join(traceback.format_exception(result.error))
        self.jobs.append(job)
        item = {"job": job_name, "args": [_arg_summary(arg) for arg in args], "error": job["error"], "snapshot": snapshot}
        self.snapshots.append(item)
        if result.error:
            self.failed = item
        if job_name in PLANNING_JOBS:
            self.planning = item
