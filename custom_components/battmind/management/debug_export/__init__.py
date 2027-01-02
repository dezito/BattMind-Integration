"""Debug export: one anonymised file a user attaches to a GitHub issue.

The coordinator keeps the last jobs (name, duration, error, charging rule), the snapshots of
the last jobs and of the last failed job, and the package log goes to a ring buffer. The
export_debug service/button writes them with the configuration, the settings, the engine
state and the databases to <config>/battmind_debug/<prefix>_debug_<time>.json.gz and
creates a notification with a download link and a prefilled GitHub issue.

The file also holds the automations of the bundled blueprint (read from automations.yaml,
inputs included) with their state, the installed blueprint files (the content only when
it differs from the bundled one), and for the entities they and the configuration use the
integration, the device (manufacturer, model, firmware) and the integration's version.

The file is meant to hold nothing personal: entity ids of other integrations are replaced by
the config key or blueprint input they are used for (sensor.power_consumption), names of
people, the home and notify services are replaced by <redacted>, the names of zones and other
places a tracker shows by zone_1, zone_2 ... (home and not_home stay), coordinates are rounded
to whole degrees and keys, addresses and locations are removed. Web addresses, e-mails, IP and
MAC addresses, VINs, Bearer and JWT tokens and .local host names are also removed from free
text, in their usual forms. Free text can still hold something the patterns don't know, so the
user is told to look before uploading.
Service names (number.set_value) are kept. Device and config entry names, serial numbers and
identifiers are not exported. The snapshots can be replayed with tests/debug_replay.py.
"""
from .redactor import _SENSITIVE_KEY_RE, REDACTED, Redactor
from .recorder import PLANNING_JOBS, install_log_buffer, DebugRecorder
from .export import (
    DEBUG_DIR,
    KEEP_FILES,
    snapshot_dict,
    _exported_attributes,
    async_debug_data,
    jsonable,
    async_export_debug,
    async_notify_debug,
    DebugDownloadView,
)

__all__ = [
    "_SENSITIVE_KEY_RE",
    "REDACTED",
    "Redactor",
    "PLANNING_JOBS",
    "install_log_buffer",
    "DebugRecorder",
    "DEBUG_DIR",
    "KEEP_FILES",
    "snapshot_dict",
    "_exported_attributes",
    "async_debug_data",
    "jsonable",
    "async_export_debug",
    "async_notify_debug",
    "DebugDownloadView",
]
