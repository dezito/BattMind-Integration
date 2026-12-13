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


def is_site_entry(entry) -> bool:
    return bool(entry.data.get(CONF_SITE))
