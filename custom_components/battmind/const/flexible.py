"""BattMind's flexible load entries: a load (a pool pump, a water heater, a washing machine) that should run its hours in the
cheapest part of a daily window. Each load is a config entry of its own; BattMind never switches it, the user's own automation
follows its binary sensor (coordinator/flexible.py, planning in utils/flexible.py)."""
from __future__ import annotations

from typing import Any

from .site import is_site_entry

# entry data: this entry is a flexible load, not a battery. Cable Juice Planner reads BattMind's entries and counts every entry
# that is neither the site nor a flexible load as a battery: keep the key and the value True
CONF_FLEXIBLE_LOAD = "flexible_load"
FLEXIBLE_TITLE = "BattMind – {name}"
FLEXIBLE_PLATFORMS = ["sensor", "binary_sensor", "switch"]
# the options of a flexible load entry (the window is whole minutes 'HH:MM', equal start and end = the whole day from start)
FLEXIBLE_DEFAULTS: dict[str, Any] = {
    "name": "",
    # the battery entry whose prices are used (BattMind's price providers live in a battery entry)
    "battery_entry_id": "",
    "hours": 2.0,
    "window_start": "00:00",
    "window_end": "00:00",
    "min_run_minutes": 0,
    "contiguous": False,
    "max_starts": 0,
    # optional: a switch, binary sensor, input boolean or light that is on while the load runs; without it the time the
    # entry's own binary sensor is on counts as run time
    "running_entity_id": "",
}
FLEXIBLE_FIELDS = list(FLEXIBLE_DEFAULTS)
FLEXIBLE_RUNNING_DOMAINS = ["switch", "binary_sensor", "input_boolean", "light"]
FLEXIBLE_HOURS_RANGE = (0.25, 24.0)
FLEXIBLE_HOURS_STEP = 0.25
FLEXIBLE_MIN_RUN_MAX = 720
FLEXIBLE_MAX_STARTS_MAX = 10
# optional, with no default: the power of the load while it runs, in kW. It is stored only when given (never 0 for "none"); with it
# the planned cost and energy of the remaining runs are shown (utils/flexible_power.py). It changes nothing in the plan.
FLEXIBLE_POWER_KEY = "power_kw"
FLEXIBLE_POWER_MAX_KW = 100.0
FLEXIBLE_POWER_STEP_KW = 0.01
# optional, stored only when they differ from "as before": the load waits for room under the main fuse (only True turns it on),
# the phases it is on (utils/grid_limit.py BATTERY_PHASES: three, l1, l2, l3), and whether it may be paused when the fuse is
# overloaded (only False keeps it running). utils/flexible_fuse.py, coordinator/flexible_fuse.py
FLEXIBLE_FUSE_KEY = "fuse_limit"
FLEXIBLE_FUSE_PHASES_KEY = "fuse_phases"
FLEXIBLE_FUSE_PAUSE_KEY = "fuse_pause"

# the entities (unique_id f"{entry_id}_{key}", entity id f"<domain>.<prefix>_{key}", translation key f"flexible_{key}")
FLEXIBLE_RUN_NOW_KEY = "run_now"
# the planning switch: off pauses the load (nothing is planned, a run stops); on by default and kept in the flexible store
FLEXIBLE_PLANNING_KEY = "planning"
FLEXIBLE_NEXT_START_KEY = "next_start"
FLEXIBLE_REMAINING_KEY = "remaining"
FLEXIBLE_SENSOR_KEYS = (FLEXIBLE_NEXT_START_KEY, FLEXIBLE_REMAINING_KEY)
# only with a power: the cost in the currency of Home Assistant and the energy in kWh of the remaining planned runs (no state_class)
FLEXIBLE_PLANNED_COST_KEY = "planned_cost"
FLEXIBLE_PLANNED_ENERGY_KEY = "planned_energy"
FLEXIBLE_POWER_SENSOR_KEYS = (FLEXIBLE_PLANNED_COST_KEY, FLEXIBLE_PLANNED_ENERGY_KEY)
# the plan of the entry changed (or the clock passed an edge): its entities write their state when what they show changed
SIGNAL_FLEXIBLE_UPDATE = "battmind_flexible_update_{entry_id}"
# a flexible load of the battery (entry_id) changed or stopped: the battery rewrites the flexible section of its overview
SIGNAL_FLEXIBLE_OVERVIEW = "battmind_flexible_overview_{entry_id}"


def is_flexible_entry(entry) -> bool:
    return bool(entry.data.get(CONF_FLEXIBLE_LOAD))


def is_battery_entry(entry) -> bool:
    """A home battery: every BattMind entry that is neither the main fuse nor a flexible load (the same rule as Cable Juice
    Planner's reader of BattMind's entries)."""
    return not is_site_entry(entry) and not is_flexible_entry(entry)
