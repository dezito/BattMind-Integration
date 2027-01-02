"""The snapshot of Home Assistant data, buffers and statistics."""
from __future__ import annotations

import asyncio
import datetime
import logging
import time

from homeassistant.const import SUN_EVENT_SUNRISE, SUN_EVENT_SUNSET
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, is_battery_entry
from ..engine import Snapshot
from ..engine.storm import STORM_ATTRIBUTES
from ..utils.cjp import CJP_DOMAIN, is_cjp_car_entry
from ..utils.solar_forecast import KEY_SEMANTICS, async_solar_forecast_rows
from ..utils.solcast import SOLCAST_ENDINGS, strip_forecast_suffix
from ..utils.storm_gusts import PROBLEM_FAILED, PROBLEM_UNAVAILABLE
from ..utils.weather_gusts import async_gust_forecast
from .constants import FORECAST_TIMEOUT, GUST_REFRESH_SECONDS, GUST_RETRY_SECONDS

_LOGGER = logging.getLogger(__name__)


class CoordinatorData:
    """Collects the snapshot for the worker and keeps the history buffers."""

    async def _async_snapshot(self, include_prices: bool = False, include_forecast: bool = False) -> Snapshot:
        await self._async_refresh_statistics()
        now = self._local_now()
        tz = dt_util.get_default_time_zone()

        entity_states = {}
        units = {}
        reported = {}
        for entity_id in self.snapshot_entities:
            state = self.hass.states.get(entity_id)
            entity_states[entity_id] = state.state if state else None
            units[entity_id] = state.attributes.get("unit_of_measurement") if state else None
            last_reported = getattr(state, "last_reported", None) if state else None
            reported[entity_id] = last_reported.timestamp() if last_reported else None

        self._prune_buffers()
        sun_events = self._sun_events(now)
        snapshot = Snapshot(
            now=now,
            now_utc=dt_util.utcnow(),
            tz=tz,
            settings=dict(self.settings),
            entity_states=entity_states,
            entity_platforms=dict(self._entity_platforms),
            units=units,
            reported=reported,
            buffers={entity_id: list(rows) for entity_id, rows in self._buffers.items()},
            statistics={entity_id: list(rows) for entity_id, rows in self._statistics.items()},
            sun_events=sun_events,
            polar_night=self._polar_night(sun_events),
            ev_charging=self._ev_charging_snapshot(),
            storm_alert=self._storm_snapshot(),
            storm_gusts=self._gust_forecast,
            fuse_held=self.grid_limiter.held_seconds(now) if self.grid_limiter is not None else {},
            fuse_stops=self.grid_limiter is not None and self.grid_limiter.holds_now,
            battery_faults=self.battery_faults(),
            other_batteries=self._other_batteries(),
            grid_choices=dict(self.grid_choices),
        )
        if include_prices:
            snapshot.price_data = self._price_snapshot()
        if include_forecast:
            snapshot.forecast_dict = await self._async_weather_forecasts()
            snapshot.storm_gusts = await self._async_storm_gusts(snapshot.forecast_dict)
            # the hourly solar forecast rows: Solcast's own detailedHourly, else the energy platform of Forecast.Solar
            # or Helios Forecast (utils/solar_forecast.py), normalised to the same rows
            snapshot.solcast = self._solcast_snapshot() or await self._async_energy_forecast_snapshot()
            snapshot.solar_source = self._solar_source()
        return snapshot

    def _other_batteries(self) -> int:
        """The other enabled batteries of BattMind that read the same house consumption sensor: they supply the same house."""
        house = self.config["home"]["entity_ids"]["power_consumption_entity_id"]
        return sum(
            1 for entry in self.hass.config_entries.async_entries(DOMAIN, include_disabled=False)
            if entry.entry_id != self.entry.entry_id and is_battery_entry(entry)
            and house and entry.options.get("power_consumption_entity_id") == house
        )

    def _failure_snapshot(self) -> Snapshot:
        """States, units and time only: nothing that can fail the way collecting the data of a calculation can. Enough for
        the jobs that end a forced mode (the temperature is read from it)."""
        states = {entity_id: self.hass.states.get(entity_id) for entity_id in self.snapshot_entities}
        return Snapshot(
            now=self._local_now(),
            now_utc=dt_util.utcnow(),
            tz=dt_util.get_default_time_zone(),
            settings=dict(self.settings),
            entity_states={entity_id: state.state if state else None for entity_id, state in states.items()},
            units={entity_id: state.attributes.get("unit_of_measurement") if state else None for entity_id, state in states.items()},
            grid_choices=dict(self.grid_choices),  # an hour the user has closed ends grid charging at the first failure
        )

    def _price_snapshot(self) -> dict:
        provider = self.price_provider
        return provider.snapshot(self.hass.states.get) if provider else {"attributes": {}, "values": {}}

    def _storm_snapshot(self) -> dict | None:
        """The state of the storm warning entity with only the attributes the plan reads (the others name places)."""
        entity_id = self.config["home"]["entity_ids"].get("storm_warning_entity_id")
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        attributes = state.attributes if state else {}
        return {
            "entity_id": entity_id,
            "state": state.state if state else None,
            "attributes": {key: attributes[key] for key in STORM_ATTRIBUTES if key in attributes},
        }

    async def _async_storm_gusts(self, forecasts: dict) -> dict | None:
        """The gusts of the weather entity of the storm warning, None without the option. Read every GUST_REFRESH_SECONDS; a read that
        gives nothing keeps the last forecast (with its own age, which the engine judges) and is tried again after
        GUST_RETRY_SECONDS, twice as long after each failure in a row. The age is counted from the read: Home Assistant does not say when
        the weather service made the forecast. forecasts: the weather forecasts of this snapshot, used when they are from the same entity."""
        entity_id = self.config["home"]["entity_ids"].get("storm_gust_entity_id")
        if not entity_id:
            return None
        if self._gust_forecast is not None and time.monotonic() < self._gust_next_read:
            return self._gust_forecast
        same = self.config["forecast"]["entity_ids"].get("hourly_service_entity_id") == entity_id
        answer = await async_gust_forecast(self.hass, entity_id, forecasts.get("hourly") if same else None)
        last = self._gust_forecast
        if answer["problem"] in (PROBLEM_FAILED, PROBLEM_UNAVAILABLE) and last is not None and last["fetched"] is not None:
            answer = {**last, "problem": answer["problem"]}
        if answer["problem"] != (last or {}).get("problem"):
            if answer["problem"]:
                _LOGGER.info("No wind gust forecast from %s for the storm warning (%s)", entity_id, answer["problem"])
            elif last is not None:
                _LOGGER.info("The wind gust forecast from %s is available again", entity_id)
        self._gust_forecast = answer
        # a service that hangs holds the calculation up for GUST_TIMEOUT each time: it is asked less and less often
        self._gust_failures = self._gust_failures + 1 if answer["problem"] == PROBLEM_FAILED else 0
        wait = GUST_RETRY_SECONDS * 2 ** min(max(self._gust_failures - 1, 0), 8)
        self._gust_next_read = time.monotonic() + (min(wait, GUST_REFRESH_SECONDS) if answer["problem"] else GUST_REFRESH_SECONDS)
        return answer

    def _ev_charging_snapshot(self) -> list[dict]:
        """The planned charging of each Cable Juice Planner car (charge_plan of its current_charging_rule)."""
        registry = er.async_get(self.hass)
        cars = []
        for entry in self.hass.config_entries.async_entries(CJP_DOMAIN):
            if not is_cjp_car_entry(entry) or entry.disabled_by:
                continue
            entity_id = registry.async_get_entity_id("sensor", CJP_DOMAIN, f"{entry.entry_id}_current_charging_rule")
            state = self.hass.states.get(entity_id) if entity_id else None
            plan = state.attributes.get("charge_plan") if state else None
            cars.append({
                "name": str(entry.data.get("name") or "").strip() or str(entry.data.get("entity_prefix") or "").strip() or entry.title,
                "charge_plan": [dict(row) for row in plan if isinstance(row, dict)] if isinstance(plan, list) else None,
            })
        return cars

    def _solar_source(self) -> str | None:
        """The integration the forecast rows are read by (the platform cached at the start, as both readers use it),
        "" when it is not known, None without a sensor."""
        forecast_entity = self.config["solar"]["entity_ids"]["forecast_entity_id"]
        if not forecast_entity:
            return None
        return self._entity_platforms.get(forecast_entity) or ""

    def _solcast_snapshot(self) -> dict[str, list]:
        forecast_entity = self.config["solar"]["entity_ids"]["forecast_entity_id"]
        if not forecast_entity or self._entity_platforms.get(forecast_entity) != "solcast_solar":
            return {}
        base = strip_forecast_suffix(forecast_entity)
        result = {}
        for ending in SOLCAST_ENDINGS:
            state = self.hass.states.get(f"{base}_{ending}")
            if state is not None:
                result[state.entity_id] = list(state.attributes.get("detailedHourly") or [])
        return result

    async def _async_energy_forecast_snapshot(self) -> dict[str, list]:
        """The rows of a Forecast.Solar or Helios Forecast sensor, under the configured sensor (the debug export and its
        replay keep them there). No rows (the forecast is unavailable, see utils/solar_forecast.py) is the same as no
        forecast: the stored solar history is used. A changed reason is logged once, not at every plan."""
        forecast_entity = self.config["solar"]["entity_ids"]["forecast_entity_id"]
        platform = self._entity_platforms.get(forecast_entity) if forecast_entity else None
        if platform not in KEY_SEMANTICS:
            return {}
        rows, problem = await async_solar_forecast_rows(self.hass, forecast_entity, dt_util.get_default_time_zone())
        if problem != self._solar_forecast_problem:
            if problem:
                _LOGGER.warning("No solar forecast from %s (%s): the stored solar history is used instead", platform, problem)
            elif self._solar_forecast_problem:
                _LOGGER.info("The solar forecast from %s is available again", platform)
            self._solar_forecast_problem = problem
        return {forecast_entity: rows} if rows else {}

    async def _async_weather_forecasts(self) -> dict:
        result: dict[str, list] = {"hourly": [], "daily": []}
        if not self.hass.services.has_service("weather", "get_forecasts"):
            return result
        for forecast_type, key in (("hourly", "hourly_service_entity_id"), ("daily", "daily_service_entity_id")):
            entity_id = self.config["forecast"]["entity_ids"].get(key)
            if not entity_id or self.hass.states.get(entity_id) is None:
                continue
            try:
                async with asyncio.timeout(FORECAST_TIMEOUT):
                    response = await self.hass.services.async_call(
                        "weather",
                        "get_forecasts",
                        {"entity_id": entity_id, "type": forecast_type},
                        blocking=True,
                        return_response=True,
                    )
                result[forecast_type] = list((response or {}).get(entity_id, {}).get("forecast") or [])
            except Exception as err:  # noqa: BLE001 - whatever the weather integration does, it is only a missing forecast
                _LOGGER.warning("Cant get %s forecast from %s: %s", forecast_type, entity_id, err)
        return result

    def _sun_events(self, now: datetime.datetime) -> dict:
        """Sunrise/sunset (naive local) for yesterday .. +5 days, cached per date."""
        dates = [(now + datetime.timedelta(days=day)).date() for day in range(-1, 6)]
        self._sun_cache.update(self._sun_events_of([date for date in dates if date not in self._sun_cache]))
        self._sun_cache = {date: self._sun_cache[date] for date in dates}
        return dict(self._sun_cache)

    def _sun_events_of(self, dates: list[datetime.date]) -> dict:
        """{date: {"sunrise", "sunset"}} (naive local, None on a day without one)."""
        result = {}
        for date in dates:
            sunrise = get_astral_event_date(self.hass, SUN_EVENT_SUNRISE, date)
            sunset = get_astral_event_date(self.hass, SUN_EVENT_SUNSET, date)
            result[date] = {
                "sunrise": dt_util.as_local(sunrise).replace(tzinfo=None) if sunrise else None,
                "sunset": dt_util.as_local(sunset).replace(tzinfo=None) if sunset else None,
            }
        return result

    def _polar_night(self, sun_events: dict) -> frozenset[datetime.date]:
        """The dates without a sunrise and a sunset on which the sun is down at its highest too (else it is the midnight sun)."""
        dates = [date for date, events in sun_events.items() if events["sunrise"] is None and events["sunset"] is None]
        if not dates:
            return frozenset()
        try:
            import astral.sun  # noqa: PLC0415  (as Home Assistant does: only read where there is such a day)

            config = self.hass.config
            observer = astral.Observer(config.latitude, config.longitude, config.elevation)
            return frozenset(date for date in dates if astral.sun.elevation(observer, astral.sun.noon(observer, date)) < 0.0)
        except Exception:  # noqa: BLE001 - only for the comparison with plain self-use: it then needs the solar sensor
            _LOGGER.exception("The height of the sun could not be calculated")
            return frozenset()
