"""The chargers of Cable Juice Planner, whose consumption BattMind leaves out of the house consumption."""
from __future__ import annotations

from homeassistant.core import HomeAssistant

CJP_DOMAIN = "cable_juice_planner"
# The option of a CJP car entry with the power sensor of its charger: charger_power_entity_id, or the old misspelled
# power_consumtion_entity_id while CJP has not migrated the entry. Never read power_consumption_entity_id: in CJP
# that option is the HOUSE consumption sensor.
CJP_CHARGER_POWER_KEYS = ("charger_power_entity_id", "power_consumtion_entity_id")
# The option of a CJP car entry that says whether the house consumption sensor includes its charger (default True). A car
# with False has its charger on its own meter: the house consumption does not include it, so there is nothing to subtract.
CJP_CHARGER_IN_HOUSE_METER_KEY = "charger_in_house_meter"


def is_cjp_car_entry(entry) -> bool:
    """A Cable Juice Planner entry that is a car: not the grid connection ("site") and, from Cable Juice Planner 2.0, not a charger
    ("charger_unit": an entry of its own, without options; the same rule as CJP's is_car_entry)."""
    return not entry.data.get("site") and not entry.data.get("charger_unit")


def cjp_charger_power_entities(hass: HomeAssistant, *, include_own_meter: bool = False) -> list[str]:
    """The power sensors of the chargers of Cable Juice Planner, sorted and without repeats.

    Read from the config entries, not from a running CJP, so the answer is the same whatever order the integrations start in.
    1.x and 2.x alike: the options of every car (a 2.0 car has the sensor and the settings of the charger it is on NOW in its own
    options: data current_charger, else default_charger). From 2.0 also the other chargers, the charger entries
    (data entities.charger_power_entity_id) that no enabled car is on now; their own-meter setting is the charger's own
    (data settings.charger_in_house_meter, CJP's shared_values(): never a car's option, which is about another charger). A charger
    on its own meter that no car is on is left out of both lists: it is not at the house now, so there is nothing to
    subtract or to check. The shared site entry (no charger) and disabled entries are left out, and so are chargers on their own meter
    (CJP option charger_in_house_meter False) unless include_own_meter: the house consumption does not include
    them, so there is nothing to subtract, but they are still chargers.
    """
    found: set[str] = set()
    entries = [entry for entry in hass.config_entries.async_entries(CJP_DOMAIN) if not entry.data.get("site") and not entry.disabled_by]
    cars = [entry for entry in entries if is_cjp_car_entry(entry)]
    for entry in cars:
        if not include_own_meter and entry.options.get(CJP_CHARGER_IN_HOUSE_METER_KEY, True) is False:
            continue
        for key in CJP_CHARGER_POWER_KEYS:
            entity_id = entry.options.get(key)
            if isinstance(entity_id, str) and entity_id.strip():
                found.add(entity_id.strip())
                break
    on_now = {charger_id for car in cars if (charger_id := car.data.get("current_charger") or car.data.get("default_charger"))}
    for charger in entries:
        if is_cjp_car_entry(charger) or charger.entry_id in on_now:
            continue  # (a charger a car is on now is read from that car, above)
        entity_id = (charger.data.get("entities") or {}).get("charger_power_entity_id")
        if not isinstance(entity_id, str) or not entity_id.strip():
            continue
        if (charger.data.get("settings") or {}).get(CJP_CHARGER_IN_HOUSE_METER_KEY, True) is False:
            continue
        found.add(entity_id.strip())
    return sorted(found)
