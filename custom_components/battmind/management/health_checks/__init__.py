"""Health checks of a battery entry: repairs for what was set up earlier and has gone wrong since.

HealthWatcher judges the setup of one BattMind entry and raises a repair (issue registry, not fixable, warning) when
something is wrong. A repair goes away by itself once the problem is positively fixed. The watcher only reads: it calls
no service and switches nothing. Its repairs are:

- entities_missing: a configured sensor is disabled, or is in neither the entity registry nor the states
- entity_units: a power or battery level sensor reports a unit BattMind does not read
- power_without_unit: a power sensor without a unit whose values look like kW (value_checks.py), so it is read 1000 times too small
- battery_level_fraction: a battery level read as % whose values look like a share 0..1, so it is read 100 times too small
- battery_sign_wrong: the battery level rises when the battery power says discharging, and the other way round (sign_check.py).
- battery_power_unsigned: the battery power shows the same sign while the level rises and while it falls (sign_check.py).
  While one of the two holds the main fuse limit counts the battery power as unknown (coordinator/grid_limit.py)
- price_unit_scale: a price sensor in a subunit of its currency (øre, cent), per MWh or per Wh, so the prices are in another scale (100 or 1000 times too large, or 1000 times too small)
- sell_price_near_buy: today's real sell prices are about the buy prices in most hours (prices/spread.py): usually the wrong sensor or missing tariffs, but net metering or fixed tariffs can do it too, so it is information only and can be ignored
- export_stop_not_working: the export stop is on, but the user's power sensor still shows an export above the limit for GRACE (management/export_watch.py): the stop does not work. Information only, and it changes nothing
- blueprint_automation_lost: the automation made from the BattMind blueprint was switched on, and is now off or deleted
- plan_not_followed: the battery did not do what the published action asked (engine/analysis/plan_check.py)
- battery_not_following: the battery does not do the grid charge or the sale the action asks for now (follow_watch.py, judged every
  minute; what may be judged: coordinator/following.py). Information only, and it changes nothing
- holiday_forgotten: the holiday mode is still on, but the use of the house looks as if somebody is home (engine/holiday.py)
- storm_gusts_missing: the weather entity chosen for the storm warning gives no hourly forecast with wind gusts (utils/storm_gusts.py),
  so it can not warn. Judged by the engine (attribute gusts_missing of the storm warning sensor)
- consumption_frozen: the house consumption sensor has shown the same value for FROZEN_AFTER or longer (only that sensor:
  the plan uses it, and a frozen value is not an error the other sensors show). Nothing is deleted or replaced during the
  CONSUMPTION_GRACE after a start.

The value and price repairs only judge: they never convert a value, and what they flag is kept in the store (the values),
so a restart can't clear a repair it can't judge again.

The sensors that the Strømligning and Solcast repairs (dependency_checks.py) judge are left out of entities_missing.

A check that can't tell leaves a repair as it is: nothing is judged before Home Assistant has started, and a sensor
that is unavailable, a file that can't be read or an automation that is not in the registry yet is not a finding. A
repair that was deleted and is raised again comes back without the user's "ignore", so it is only deleted when the
problem is gone.
"""
from .consumption import FROZEN_AFTER, CONSUMPTION_GRACE, _frozen_value
from .following import PLAN_MIN_CHECKED_HOURS
from .watcher import (
    RECHECK_INTERVAL,
    EVENT_AUTOMATION_RELOADED,
    store_key,
    SAVES_KEY,
    _pending_saves,
    async_remove_health_store,
    HealthWatcher,
)

__all__ = [
    "FROZEN_AFTER",
    "CONSUMPTION_GRACE",
    "_frozen_value",
    "PLAN_MIN_CHECKED_HOURS",
    "RECHECK_INTERVAL",
    "EVENT_AUTOMATION_RELOADED",
    "store_key",
    "SAVES_KEY",
    "_pending_saves",
    "async_remove_health_store",
    "HealthWatcher",
]
