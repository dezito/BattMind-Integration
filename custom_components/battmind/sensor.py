"""BattMind output sensors."""
from __future__ import annotations

import datetime
import math
from typing import Any

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import MATCH_ALL, PERCENTAGE, UnitOfElectricCurrent, UnitOfEnergy, UnitOfPower
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time, async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    APPLIANCE_ADVICE_KEY,
    APPLIANCE_ADVICE_STATES,
    AUTOMATION_TEST_STATUSES,
    DOMAIN,
    EXTRA_CONSUMPTION_SENSOR_KEY,
    EXTRA_CONSUMPTION_STATUSES,
    FLEXIBLE_NEXT_START_KEY,
    FLEXIBLE_PLANNED_COST_KEY,
    FLEXIBLE_PLANNED_ENERGY_KEY,
    FLEXIBLE_POWER_SENSOR_KEYS,
    FLEXIBLE_SENSOR_KEYS,
    LIVE_SENSOR_KEYS,
    MANUFACTURER,
    MONTH_BILL_SENSOR_KEY,
    POWERWALL_ACTION_STATES,
    SENSOR_KEYS,
    SIGNAL_SITE_VALUES,
    SITE_ALLOCATED_KEY,
    SITE_AVAILABLE_KEYS,
    SITE_CARS_ALLOCATED_KEY,
    SITE_GRID_KEYS,
    SITE_HOUSE_KEYS,
    SITE_LOAD_KEY,
    SITE_MEMBERS_KEY,
    SITE_SENSOR_KEYS,
    SITE_STATUS_KEY,
    SITE_STATUSES,
    SITE_TITLE,
    STORM_SENSOR_KEY,
    STORM_STATUSES,
    WHAT_IF_STATUSES,
    price_decimals,
)
from .coordinator import BattMindCoordinator
from .coordinator.grid_limit import GRID_LIMIT_KEY
from .coordinator.flexible import BattMindFlexibleLoad
from .coordinator.site import BattMindSite
from .entity import BattMindFlexibleEntity, BattMindUpdatingEntity, remove_entity, remove_entry_entity

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0

MAX_STATE_LENGTH = 255


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, BattMindSite):  # the main fuse (site entry): its own sensors
        async_add_entities(BattMindSiteSensor(entry.runtime_data, key) for key in SITE_SENSOR_KEYS)
        return
    if isinstance(entry.runtime_data, BattMindFlexibleLoad):  # a flexible load: its next start and the run time it still needs
        load = entry.runtime_data
        async_add_entities(BattMindFlexibleSensor(load, key) for key in FLEXIBLE_SENSOR_KEYS)
        if load.power_kw is not None:  # the planned cost and energy: only with a power
            async_add_entities(BattMindFlexibleSensor(load, key) for key in FLEXIBLE_POWER_SENSOR_KEYS)
        else:  # no power (any more): their entities are taken out of the registry, not left behind as restored ones
            for key in FLEXIBLE_POWER_SENSOR_KEYS:
                remove_entry_entity(hass, "sensor", load.entry.entry_id, key)
        return
    coordinator: BattMindCoordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        BattMindSensor(coordinator, key) for key in SENSOR_KEYS if key != "kwh_charged_by_solar"
    ]
    if coordinator.config["solar"]["entity_ids"]["production_entity_id"]:
        entities.append(BattMindSolarKwhSensor(coordinator))
    # the storm warning status: only with a storm warning entity or a weather entity for its gusts (options storm_warning_entity_id
    # and storm_gust_entity_id)
    home_entities = coordinator.config["home"]["entity_ids"]
    if home_entities.get("storm_warning_entity_id") or home_entities.get("storm_gust_entity_id"):
        entities.append(BattMindSensor(coordinator, STORM_SENSOR_KEY))
    else:
        remove_entity(hass, "sensor", coordinator, STORM_SENSOR_KEY)
    # a period of extra consumption: its status and the table of its hours
    entities.append(BattMindSensor(coordinator, EXTRA_CONSUMPTION_SENSOR_KEY))
    entities.extend((BattMindWhatIfSensor(coordinator), BattMindWhatIfStatusSensor(coordinator), BattMindWhatIfProgressSensor(coordinator)))
    entities.append(BattMindAutomationTestSensor(coordinator))
    entities.extend(BattMindLiveSensor(coordinator, key) for key in LIVE_SENSOR_KEYS)
    entities.append(BattMindApplianceAdviceSensor(coordinator))
    entities.append(BattMindGridLimitSensor(coordinator))
    async_add_entities(entities)


class BattMindGridLimitSensor(BattMindUpdatingEntity, SensorEntity):
    """The most power the battery may take from the grid now (coordinator/grid_limit.py): the charge power while the main
    fuse protection is off, 0 when grid charging must wait (the automation runs solar charging only then)."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    # the slack and the cars' share change all the time: only the value is for the recorder
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, "sensor", GRID_LIMIT_KEY)

    @property
    def available(self) -> bool:
        return isinstance(self.coordinator.data.get(GRID_LIMIT_KEY), int)

    @property
    def native_value(self) -> int | None:
        value = self.coordinator.data.get(GRID_LIMIT_KEY)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    @property
    def extra_state_attributes(self):
        return self.coordinator.attributes.get(GRID_LIMIT_KEY)


class BattMindFlexibleSensor(BattMindFlexibleEntity, SensorEntity):
    """A value of a flexible load (coordinator/flexible.py): the next planned start (unknown without one), or the run time the
    load still needs in its window (hours less what it has run; unknown while the settings can't be planned)."""

    def __init__(self, load: BattMindFlexibleLoad, key: str) -> None:
        super().__init__(load, "sensor", key)
        if key == FLEXIBLE_NEXT_START_KEY:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        elif key == FLEXIBLE_PLANNED_COST_KEY:
            # the planned cost of the remaining runs: monetary, in the currency of the battery's prices (see native_unit_of_measurement)
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_suggested_display_precision = 2
        elif key == FLEXIBLE_PLANNED_ENERGY_KEY:
            # the planned energy of the remaining runs: no state_class, so it is not a meter for the energy dashboard or statistics
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_suggested_display_precision = 2
        else:
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = "h"
            self._attr_suggested_display_precision = 2

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and adding
        the entity again: the timer set up in async_added_to_hass is not keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._key in FLEXIBLE_POWER_SENSOR_KEYS:
            # a run in progress costs less with every minute: the value is looked at every minute and written only when it changed
            self.async_on_remove(async_track_time_interval(self.hass, self._minute, datetime.timedelta(minutes=1)))

    @callback
    def _minute(self, _now: datetime.datetime) -> None:
        self._update()

    @property
    def native_unit_of_measurement(self):
        if self._key == FLEXIBLE_PLANNED_COST_KEY:
            # the unit of the battery's price sensors; Home Assistant's currency only when that can't be told
            return self.load.cost_unit()
        return super().native_unit_of_measurement

    _run: tuple | None = None  # the next run of the write in progress (set by _what_is_shown())
    _next_cost: float | None = None  # the planned cost of that run (None when unknown)

    def _what_is_shown(self) -> tuple[Any, ...]:
        # the next run is worked out once per write: the state, its next_end and its next_cost come from the same run
        self._run, self._next_cost = None, None
        if self._key == FLEXIBLE_NEXT_START_KEY:
            self._run, self._next_cost = self.load.next_run_and_cost()
        # the unit too: the currency of the cost comes with the battery's price sensors, after the value may have stayed the same;
        # the end of the next run comes with its start (the same run)
        return (self.native_value, self.native_unit_of_measurement, self.extra_state_attributes)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._key != FLEXIBLE_NEXT_START_KEY:
            return None
        # the end of the run the next start is (BattMindFlexibleLoad.next_run(), the same run, in real time); None without a run
        run = self._run
        attributes: dict[str, Any] = {"next_end": None if run is None else run[1].isoformat(timespec="minutes")}
        if self._next_cost is not None:
            # the planned cost of that one run, with its unit (both or neither: the overview and the dashboard read them together)
            attributes["next_cost"] = self._next_cost
            attributes["next_cost_unit"] = self.load.cost_unit()
        return attributes

    @property
    def native_value(self) -> datetime.datetime | float | None:
        load = self.load
        if self._key in FLEXIBLE_POWER_SENSOR_KEYS:
            # the remaining planned runs in real time (utils/flexible_power.py): unknown without a power, a plan or a price
            cost, energy = load.planned_figures_now()
            value = cost if self._key == FLEXIBLE_PLANNED_COST_KEY else energy
            return None if value is None else round(value, 2)
        if self._key == FLEXIBLE_NEXT_START_KEY:
            # the start of the same run as next_end (next_run()): in the repeated autumn hour the pass still to come
            run = self._run
            return None if run is None else run[0]
        need = load.need_seconds()
        return None if need is None else round(need / 3600, 2)


class BattMindSiteSensor(SensorEntity):
    """A value of the main fuse (the site entry, coordinator/site.py): the current left and measured per phase, the status, the
    load of the busiest phase, the batteries behind the fuse and what they may take from the grid now. Unavailable while the value
    can't be told (a missing or stale phase sensor): never 0, never the fuse."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    # the batteries and the fuse change with the values: only the value is for the recorder
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, site: BattMindSite, key: str) -> None:
        self.site = site
        self._key = key
        self._shown: tuple[Any, ...] | None = None  # what was last written (see _update)
        self._attr_translation_key = key
        self._attr_unique_id = f"{site.entry.entry_id}_{key}"
        self.entity_id = f"sensor.battmind_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, site.entry.entry_id)},
            name=SITE_TITLE,
            manufacturer=MANUFACTURER,
            model=SITE_TITLE,
            entry_type=DeviceEntryType.SERVICE,
        )
        if key in (*SITE_AVAILABLE_KEYS, *SITE_GRID_KEYS, *SITE_HOUSE_KEYS):
            self._phase = int(key[-1]) - 1
            self._attr_device_class = SensorDeviceClass.CURRENT
            self._attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 1
        elif key == SITE_STATUS_KEY:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(SITE_STATUSES)
        elif key == SITE_LOAD_KEY:
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 1
        elif key in (SITE_ALLOCATED_KEY, SITE_CARS_ALLOCATED_KEY):
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif key == SITE_MEMBERS_KEY:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._shown = (self.available, self.native_value, self.extra_state_attributes)  # the first state is written on adding
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SITE_VALUES, self._update))

    @callback
    def _update(self) -> None:
        """Write only when what this entity shows changed: the signal is shared by all of the site's entities, and a battery's
        limit or another phase moving is nothing new for this one."""
        shown = (self.available, self.native_value, self.extra_state_attributes)
        if shown == self._shown:
            return
        self._shown = shown
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        values = self.site.values
        if values is None:
            return False
        return self.native_value is not None

    @property
    def native_value(self) -> float | int | str | None:
        values = self.site.values
        if values is None:
            return None
        if self._key in SITE_AVAILABLE_KEYS:
            return values.available[self._phase]
        if self._key in SITE_GRID_KEYS:
            return values.grid[self._phase]
        if self._key in SITE_HOUSE_KEYS:
            return values.house[self._phase]
        if self._key == SITE_CARS_ALLOCATED_KEY:
            return values.cars_allocated
        if self._key == SITE_STATUS_KEY:
            return values.status
        if self._key == SITE_LOAD_KEY:
            return values.load
        if self._key == SITE_MEMBERS_KEY:
            return values.members
        return values.allocated

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        values = self.site.values
        if values is None:
            return None
        if self._key == SITE_STATUS_KEY:
            return {"protection": values.protection, "fuse": list(values.fuse), "margin": values.margin, "island_limit": values.island_limit}
        if self._key in (SITE_MEMBERS_KEY, SITE_ALLOCATED_KEY):
            return {
                "batteries": [
                    {"prefix": battery.prefix, "limit": battery.limit, "reason": battery.reason, "grid_charging": battery.grid_charging}
                    for battery in values.batteries
                ]
            }
        return None


class BattMindLiveSensor(BattMindUpdatingEntity, SensorEntity):
    """price_now and flexible_surplus (engine/live_values.py): a value of now that counts until its valid_until. After it the
    entity is unavailable until a new calculation, so a job that fails never leaves an old price or surplus standing. A value
    the engine could not calculate (a lost sensor, no price) is unknown, with the reason as an attribute."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    # the parts change every calculation: only the value is for the recorder
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator: BattMindCoordinator, key: str) -> None:
        super().__init__(coordinator, "sensor", key)
        self._unsub_timer: CALLBACK_TYPE | None = None
        if key == "flexible_surplus":
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
            self._attr_suggested_display_precision = 2
        else:
            # the currency of the prices per kWh, like the settings in money ({valuta_kwh}). The text follows the language, so no
            # long-term statistics: a changed language would change their unit
            self._attr_native_unit_of_measurement = coordinator.t("ui.common.valuta_kwh")
            self._attr_state_class = None
            self._attr_suggested_display_precision = price_decimals(coordinator.config)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: the timer set up in async_added_to_hass is not keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._schedule()
        self.async_on_remove(self._cancel_timer)

    def _valid_until(self) -> datetime.datetime | None:
        value = (self.coordinator.attributes.get(self._key) or {}).get("valid_until")
        moment = dt_util.parse_datetime(value) if isinstance(value, str) else None
        return dt_util.as_utc(moment) if moment is not None and moment.tzinfo else None

    @staticmethod
    def _utcnow() -> datetime.datetime:
        return dt_util.utcnow()

    def _valid(self) -> bool:
        until = self._valid_until()
        return until is not None and self._utcnow() < until

    @callback
    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    @callback
    def _schedule(self) -> None:
        self._cancel_timer()
        until = self._valid_until()
        if until is not None and self._utcnow() < until:
            self._unsub_timer = async_track_point_in_time(self.hass, self._expired, until)

    @callback
    def _expired(self, _now: datetime.datetime) -> None:
        self._unsub_timer = None
        self.async_write_ha_state()

    @callback
    def _handle_update(self, key: Any) -> None:
        if key == self._key:
            self._schedule()
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._key in self.coordinator.attributes and self._valid()

    @property
    def native_value(self):
        value = self.coordinator.data.get(self._key)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None

    @property
    def extra_state_attributes(self):
        return self.coordinator.attributes.get(self._key)


class BattMindApplianceAdviceSensor(BattMindLiveSensor):
    """Start an appliance now or wait (engine/appliance_advice.py): start_now, wait or no_advice, with the figures as attributes. Like
    the live values it is unavailable after its valid_until: a job that fails or comes late never leaves an old advice standing."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(APPLIANCE_ADVICE_STATES)

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, APPLIANCE_ADVICE_KEY)
        self._attr_native_unit_of_measurement = self._attr_suggested_display_precision = None

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: the timer set up in async_added_to_hass is not keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    @property
    def native_value(self) -> str | None:
        value = self.coordinator.data.get(self._key)
        return value if value in APPLIANCE_ADVICE_STATES else None


class BattMindSensor(BattMindUpdatingEntity, SensorEntity):
    """State and attributes published by the BattMind worker."""

    # the markdown/plan attributes are large; keep them out of the recorder database
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator: BattMindCoordinator, key: str) -> None:
        super().__init__(coordinator, "sensor", key)
        if key == "battery_level_needed":
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif key == "powerwall_action":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(POWERWALL_ACTION_STATES)
        elif key == STORM_SENSOR_KEY:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(STORM_STATUSES)
        elif key == EXTRA_CONSUMPTION_SENSOR_KEY:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(EXTRA_CONSUMPTION_STATUSES)
        elif key in ("analysis", MONTH_BILL_SENSOR_KEY):
            # state: savings this month, or what the electricity is expected to cost this month
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_suggested_display_precision = 2
        elif key == "last_full_charge":
            # a timezone-aware datetime, None while the battery has not been seen full
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_unit_of_measurement(self):
        if self._key == MONTH_BILL_SENSOR_KEY and self.hass:
            return self.coordinator.price_currency()
        if self._key == "analysis":
            return self.hass.config.currency if self.hass else None
        return super().native_unit_of_measurement

    @property
    def native_value(self):
        value = self.coordinator.data.get(self._key)
        if self._key == "powerwall_action" and value not in POWERWALL_ACTION_STATES:
            return None
        if self._key == STORM_SENSOR_KEY and value not in STORM_STATUSES:
            return None
        if self._key == EXTRA_CONSUMPTION_SENSOR_KEY and value not in EXTRA_CONSUMPTION_STATUSES:
            return None
        if isinstance(value, str) and len(value) > MAX_STATE_LENGTH:
            return value[: MAX_STATE_LENGTH - 1] + "…"
        return value

    @property
    def extra_state_attributes(self):
        return self.coordinator.attributes.get(self._key)


class BattMindSolarKwhSensor(BattMindUpdatingEntity, RestoreSensor):
    """kWh charged into the home battery from solar (accumulated, like the old input_number)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, "sensor", "kwh_charged_by_solar")

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        value = self.coordinator.restore_settings.get("sensor.kwh_charged_by_solar")
        if value is None and (last := await self.async_get_last_sensor_data()) is not None:
            value = last.native_value
        if value is None and (legacy := self.legacy_state()) is not None:
            value = legacy.state
        try:
            self.coordinator.solar_kwh_total = float(value) if value is not None else 0.0
        except (TypeError, ValueError):
            self.coordinator.solar_kwh_total = 0.0

    @property
    def native_value(self):
        return self.coordinator.solar_kwh_total


class BattMindAutomationTestSensor(BattMindUpdatingEntity, SensorEntity, RestoreEntity):
    """The test of the user's automation: its status, and the result of every step as markdown in the attributes.

    The result of the last finished test is kept over a restart. A test that was running is not: it did not finish."""

    _unrecorded_attributes = frozenset({MATCH_ALL})
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(AUTOMATION_TEST_STATUSES)

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, "sensor", "automation_test")

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state in ("done", "stopped", "failed"):
            self.coordinator.async_restore_automation_test({**last.attributes, "status": last.state})

    @property
    def native_value(self):
        return self.coordinator.automation_test_state["status"]

    @property
    def extra_state_attributes(self):
        state = self.coordinator.automation_test_state
        return {
            "markdown": state["markdown"], "steps": state["steps"], "reason": state["reason"], "finished": state["finished"],
            "automation": state.get("automation"), "plan": state.get("plan", []), "current": state.get("current"),
        }


class BattMindWhatIfSensor(BattMindUpdatingEntity, SensorEntity):
    """The last successful what-if simulation: the profit difference of the scenario, the result in the attributes."""

    # the result is large and not history: keep it out of the recorder database
    _unrecorded_attributes = frozenset({MATCH_ALL})
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, "sensor", "what_if")

    @property
    def native_unit_of_measurement(self):
        return self.hass.config.currency if self.hass else None

    @property
    def native_value(self):
        view = self.coordinator.what_if_view
        return view["summary"]["profit"]["difference"] if view else None

    @property
    def extra_state_attributes(self):
        record = self.coordinator.what_if_record
        if not record:
            return None
        # result: the simulation as calculated, view: the values derived from it for the dashboard
        return {
            "completed_at": record.get("completed_at"),
            "inputs": record.get("inputs"),
            "result": record.get("simulation"),
            "view": self.coordinator.what_if_view,
        }


class BattMindWhatIfStatusSensor(BattMindUpdatingEntity, SensorEntity):
    """Whether a what-if simulation is running, with its progress, or why the last attempt failed or stopped."""

    _unrecorded_attributes = frozenset({MATCH_ALL})
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(WHAT_IF_STATUSES)

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, "sensor", "what_if_status")

    @property
    def native_value(self):
        return self.coordinator.what_if_state["status"]

    @property
    def extra_state_attributes(self):
        state = self.coordinator.what_if_state
        return {"reason": state["reason"], "error": state["error"], "progress": state["progress"]}


class BattMindWhatIfProgressSensor(BattMindUpdatingEntity, SensorEntity):
    """How far the running what-if simulation is, in percent.

    0 when none is running. While one runs it is at least 1, also while the history loads and no percent is known yet,
    so the progress card of the dashboard shows it as running. The attribute status is the status of the simulation
    (the card reads it to know that the bar is active).
    """

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, "sensor", "what_if_progress")

    @property
    def native_value(self) -> float:
        state = self.coordinator.what_if_state
        if state["status"] not in ("running", "stopping"):
            return 0.0
        progress = state["progress"]
        percent = progress.get("percent") if progress else None
        known = isinstance(percent, (int, float)) and not isinstance(percent, bool) and math.isfinite(percent)
        return min(max(float(percent), 1.0), 100.0) if known else 1.0

    @property
    def extra_state_attributes(self):
        return {"status": self.coordinator.what_if_state["status"]}
