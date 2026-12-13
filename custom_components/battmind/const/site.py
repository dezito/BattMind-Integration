"""BattMind's site entry: the house's main fuse, shared by every battery entry (and read by Cable Juice Planner)."""
from __future__ import annotations

from typing import Any

# entry data: this entry is the main fuse, not a battery (at most one)
CONF_SITE = "site"
SITE_TITLE = "BattMind – main fuse"
# Cable Juice Planner reads these options of the site entry (its own site uses the same keys): keep the names
SITE_DEFAULTS: dict[str, Any] = {
    # on: every battery's grid charging is limited to the room on its phases, and Cable Juice Planner's grid connection uses
    # this fuse, margin, voltage and these phase sensors instead of its own
    "fuse_protection": True,
    "fuse_l1": 25.0,
    "fuse_l2": 25.0,
    "fuse_l3": 25.0,
    "margin": 1.0,
    "voltage": 230.0,
    "phase_l1_entity_id": "",
    "phase_l2_entity_id": "",
    "phase_l3_entity_id": "",
    # whether the home battery's grid charging or Cable Juice Planner's cars come first on the phases
    "home_battery_priority": "battery_first",
    # island operation, read only by Cable Juice Planner (BattMind itself does not act on them): a binary sensor that is on while
    # the grid is there, and the most current per phase (A) its cars may draw without it, the house taken off (0 = none). While
    # the sensor says off, its cars may draw at most that when it is lower than the fuse
    "grid_available_entity_id": "",
    "offgrid_limit": 0.0,
}
SITE_FIELDS = list(SITE_DEFAULTS)
# battery_first: the battery may take what the cars draw; urgent_cars_first: urgent cars ahead of it, the rest behind;
# cars_first: every car ahead of it
HOME_BATTERY_PRIORITIES = ("battery_first", "urgent_cars_first", "cars_first")
# the site's options changed: the batteries' limits are calculated again at once
SIGNAL_SITE_UPDATE = "battmind_site_update"
# the shared calculation of the batteries (or a phase sensor) has new numbers: the site's own values are read again (they are
# written only when they changed, see coordinator/site.py). The site only observes: it never feeds the calculation
SIGNAL_SITE_REFRESH = "battmind_site_refresh"
# the site's values changed: its entities write their state
SIGNAL_SITE_VALUES = "battmind_site_values"

# The site's entities (platform sensor), the same keys and meaning as Cable Juice Planner's site except where the docs say so:
# `site_available_l1..3` the current left on each phase now (A), `site_grid_l1..3` the current the main meter shows (A: house,
# cars and batteries together), `site_status`, `site_load` (% of the fuse on the busiest phase), `site_members` (batteries behind the
# fuse) and `site_allocated` (W the batteries that charge from the grid may take now). A missing, stale or unreadable phase
# sensor makes the values that need it unavailable, never 0 and never the fuse
SITE_PLATFORMS = ["sensor", "binary_sensor"]
# the binary sensor: on while the grid is gone and an island limit is set (the same as Cable Juice Planner's)
SITE_ISLANDED_KEY = "site_islanded"
SITE_AVAILABLE_KEYS = ("site_available_l1", "site_available_l2", "site_available_l3")
SITE_GRID_KEYS = ("site_grid_l1", "site_grid_l2", "site_grid_l3")
# `site_house_l1..3` the house's own current (A): what the meter shows less what the batteries and Cable Juice Planner's cars draw
# (unavailable without Cable Juice Planner's site, a battery's power sensor or a fresh measurement), `site_cars_allocated` the
# power Cable Juice Planner's cars are given now (W, from its site; unavailable without it)
SITE_HOUSE_KEYS = ("site_house_l1", "site_house_l2", "site_house_l3")
SITE_CARS_ALLOCATED_KEY = "site_cars_allocated"
SITE_STATUS_KEY = "site_status"
SITE_LOAD_KEY = "site_load"
SITE_MEMBERS_KEY = "site_members"
SITE_ALLOCATED_KEY = "site_allocated"
SITE_SENSOR_KEYS = (
    *SITE_AVAILABLE_KEYS, *SITE_GRID_KEYS, *SITE_HOUSE_KEYS, SITE_STATUS_KEY, SITE_LOAD_KEY, SITE_MEMBERS_KEY, SITE_ALLOCATED_KEY,
    SITE_CARS_ALLOCATED_KEY,
)
# off: fuse_protection is off (the numbers are still shown); no_sensors: no phase sensor is chosen; no_measurement: a chosen phase
# sensor has no fresh number in a unit that is a current, a power or an apparent power; overloaded: a phase carries more than
# its fuse; active: the fuse is protected and every chosen phase is measured
# islanded: the protection is on, the grid-available sensor says off (explicitly) and an island limit is set (the phase sensors are
# on the grid side then: nothing is read from them)
SITE_STATUSES = ("active", "off", "no_sensors", "no_measurement", "overloaded", "islanded")


def is_site_entry(entry) -> bool:
    return bool(entry.data.get(CONF_SITE))
