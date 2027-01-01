"""Event loop side of the site entry's entities (the main fuse): what the phase sensors show and what the batteries behind it
may take, as sensors on the main fuse's own device.

The site only observes. Its limit still comes from ``utils/site.py`` (``protected_site``, read from the config entry) and the
batteries' limits from the shared calculation (``coordinator/grid_limit.py``, ``GridPool``); nothing here reaches either. A
phase sensor that is missing, stale or in a unit that is no current makes the values that need it unavailable and the status
``no_measurement`` (never 0, never the fuse). Works with no battery at all (a site that only Cable Juice Planner uses) and with
the protection switch off. Only light work on the event loop, no I/O.
"""
from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, SIGNAL_SITE_REFRESH, SIGNAL_SITE_UPDATE, SIGNAL_SITE_VALUES
from ..utils.cjp import cjp_cars_allocated, cjp_house_current
from ..utils.site import SiteBattery, SiteValues, site_options, site_values
from .grid_limit import CHECK_INTERVAL, GRID_LIMIT_KEY, POOL_KEY, battery_charge_watt, read_phases, sign_doubted

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

# a phase sensor that stops reporting sends no event: the values are also read on this timer (stale data)
REFRESH_INTERVAL: datetime.timedelta = CHECK_INTERVAL


class BattMindSite:
    """The site entry's runtime object (``entry.runtime_data``): the values its entities show. Made when the entry is set up,
    stopped when it unloads."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.values: SiteValues | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._track_unsub: CALLBACK_TYPE | None = None
        self._tracked: tuple[str, ...] = ()
        # the grid-available sensor said off (explicitly) the last time it said on or off: unknown and unavailable change nothing (an
        # inverter integration often goes unavailable during the very outage), no explicit state yet means not islanded. Only shown:
        # BattMind itself does not act on it (Cable Juice Planner reads the island fields); a reload starts from not islanded
        self._grid_off = False
        self._grid_entity = ""

    @callback
    def start(self) -> CALLBACK_TYPE:
        """Read the values, follow the phase sensors, the batteries' calculation and the site's options; returns the stop."""
        self._unsubs.append(async_track_time_interval(self.hass, self._interval, REFRESH_INTERVAL))
        self._unsubs.append(async_dispatcher_connect(self.hass, SIGNAL_SITE_UPDATE, self.refresh))
        self._unsubs.append(async_dispatcher_connect(self.hass, SIGNAL_SITE_REFRESH, self.refresh))
        self.refresh()
        return self.stop

    @callback
    def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._track_unsub is not None:
            self._track_unsub()
            self._track_unsub = None
        self._tracked = ()
        self.values = None  # nothing stale for a reader (Cable Juice Planner's site_batteries_allocated) after a stop

    @property
    def grid_off(self) -> bool:
        """The grid-available sensor said off the last time it said on or off, whatever the protection and the island limit are set to."""
        return self._grid_off

    @callback
    def _interval(self, _now: datetime.datetime) -> None:
        self.refresh()

    @callback
    def _sensor_changed(self, _event: Event) -> None:
        self.refresh()

    def _draw(self, limiter, voltage: float, now_ts: float) -> tuple[float, float, float] | None:
        """What the battery takes from the main meter's phases now (A per phase, + charging, - discharging): its power sensor
        spread over the phases it is on. None without a fresh number in a power unit: never a guess."""
        try:
            config = limiter.coordinator.config
            entity_id = config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"]
            state = self.hass.states.get(entity_id) if entity_id else None
            watt = battery_charge_watt(state, bool(config["home"]["invert_powerwall_watt_flow_entity_id"]), now_ts)
            if watt is None or sign_doubted(limiter.coordinator):
                return None
            phases = limiter.settings((0.0, 0.0, 0.0), 0.0, voltage).phases
            amps = watt / (voltage * len(phases))
        except (TypeError, ValueError, KeyError, ZeroDivisionError):  # one battery's settings: only the house is unknown, not the whole device
            return None
        return tuple(amps if index in phases else 0.0 for index in range(3))  # type: ignore[return-value]

    def _batteries(self, voltage: float, now_ts: float) -> tuple[SiteBattery, ...]:
        """The batteries behind the fuse now: the limiters of the shared calculation (none while there is no battery)."""
        pool = self.hass.data.get(DOMAIN, {}).get(POOL_KEY)
        batteries = []
        for limiter in list(getattr(pool, "limiters", ())):
            coordinator = limiter.coordinator
            limit = coordinator.data.get(GRID_LIMIT_KEY)
            batteries.append(
                SiteBattery(
                    prefix=coordinator.prefix,
                    limit=limit if isinstance(limit, int) and not isinstance(limit, bool) else None,
                    reason=(coordinator.attributes.get(GRID_LIMIT_KEY) or {}).get("reason"),
                    grid_charging=coordinator.data.get("powerwall_action") == "grid_charging",
                    draw=self._draw(limiter, voltage, now_ts),
                )
            )
        return tuple(sorted(batteries, key=lambda battery: battery.prefix))

    def _read_grid(self, entity_id: str) -> None:
        """Only an explicit on or off of the grid-available sensor counts (see __init__); another sensor starts from not islanded."""
        if entity_id != self._grid_entity:
            self._grid_entity = entity_id
            self._grid_off = False
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is not None and state.state in ("on", "off"):
            self._grid_off = state.state == "off"

    def _track(self, entities: tuple[str, ...]) -> None:
        """Follow the chosen phase sensors and the grid-available sensor (again when the site's options changed them)."""
        wanted = tuple(sorted({entity for entity in entities if entity}))
        if wanted == self._tracked:
            return
        if self._track_unsub is not None:
            self._track_unsub()
            self._track_unsub = None
        self._tracked = wanted
        if wanted:
            self._track_unsub = async_track_state_change_event(self.hass, list(wanted), self._sensor_changed)

    @callback
    def refresh(self) -> None:
        """Read the values again; the entities write their state only when something they show changed (the shared
        calculation asks every 10 s from every battery)."""
        values = self._read()
        if values == self.values:
            return
        self.values = values
        async_dispatcher_send(self.hass, SIGNAL_SITE_VALUES)

    def _read(self) -> SiteValues | None:
        """The values now. None (every entity unavailable, never the last numbers): the site is disabled (an unload follows) or an
        option is malformed."""
        options = site_options(self.hass)
        if options is None:
            return None
        try:
            entities = tuple(str(options[f"phase_l{i}_entity_id"] or "").strip() for i in (1, 2, 3))
            self._track((*entities, str(options["grid_available_entity_id"] or "").strip()))
            voltage = float(options["voltage"] or 0.0)
            voltage = voltage if voltage > 0 else 230.0
            now_ts = dt_util.utcnow().timestamp()
            readings, _ages = read_phases(self.hass, entities, voltage, now_ts)
            self._read_grid(str(options["grid_available_entity_id"] or "").strip())
            return site_values(
                options,
                readings,
                self._batteries(voltage, now_ts),
                cjp_house_current(self.hass),
                cjp_cars_allocated(self.hass),
                self._grid_off,
            )
        except (TypeError, ValueError, KeyError):  # nothing is shown rather than a made-up number
            return None
