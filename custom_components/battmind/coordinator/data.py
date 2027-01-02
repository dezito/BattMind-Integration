"""The snapshot of Home Assistant data, buffers and statistics."""
from __future__ import annotations

import asyncio
import bisect
import datetime
import logging
import math
import time
from functools import partial

from homeassistant.const import SUN_EVENT_SUNRISE, SUN_EVENT_SUNSET
from homeassistant.core import Event, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, HISTORY_BUFFER_HOURS, is_battery_entry
from ..engine import Snapshot
from ..engine.analysis.helpers import ANALYSIS_DAYS
from ..engine.storm import STORM_ATTRIBUTES
from ..utils.efficiency import EFFICIENCY_BACKFILL_DAYS
from ..prices.intervals import price_grid_minutes
from ..utils.cjp import CJP_DOMAIN, is_cjp_car_entry
from ..utils.helpers import float_or_none
from ..utils.power import merge_rows
from ..utils.solar_forecast import KEY_SEMANTICS, async_solar_forecast_rows
from ..utils.solcast import SOLCAST_ENDINGS, strip_forecast_suffix
from ..utils.storm_gusts import PROBLEM_FAILED, PROBLEM_UNAVAILABLE
from ..utils.weather_gusts import async_gust_forecast
from .constants import BACKFILL_TRIES, FORECAST_TIMEOUT, GUST_REFRESH_SECONDS, GUST_RETRY_SECONDS, STATISTICS_REFRESH_SECONDS

_LOGGER = logging.getLogger(__name__)


class CoordinatorData:
    """Collects the snapshot for the worker and keeps the history buffers."""

    @staticmethod
    def _recorder_tariff_history(
        states: dict[str, list[State]],
    ) -> dict[str, list[tuple[float, dict]]]:
        """Keep timestamped tariff attributes so simulations use the tariff in effect then."""
        result = {}
        for entity_id, entity_states in states.items():
            rows = []
            for state in entity_states:
                tariffs = (state.attributes or {}).get("tariffs")
                if isinstance(tariffs, dict):
                    rows.append((state.last_updated.timestamp(), tariffs))
            result[entity_id] = sorted(rows, key=lambda row: row[0])
        return result

    @staticmethod
    def _recorder_hourly_means(
        states: dict[str, list[State]], start: datetime.datetime, end: datetime.datetime
    ) -> dict[str, list[tuple[float, float]]]:
        """Calculate time-weighted hourly means from Recorder states with full-hour coverage."""
        start_ts = start.timestamp()
        end_ts = end.timestamp()
        result = {}
        for entity_id, entity_states in states.items():
            by_time = {}
            for state in entity_states:
                try:
                    by_time[state.last_updated.timestamp()] = float_or_none(state.state)
                except AttributeError:
                    continue
            events = sorted(by_time.items())
            times = [timestamp for timestamp, _ in events]
            values = [value for _, value in events]
            rows = []
            hour_start = start_ts
            while hour_start + 3600.0 <= end_ts:
                index = bisect.bisect_right(times, hour_start) - 1
                if index >= 0:
                    cursor = hour_start
                    weighted_value = 0.0
                    valid = True
                    while cursor < hour_start + 3600.0:
                        if values[index] is None or not math.isfinite(values[index]):
                            valid = False
                            break
                        next_timestamp = times[index + 1] if index + 1 < len(times) else hour_start + 3600.0
                        segment_end = min(next_timestamp, hour_start + 3600.0)
                        if segment_end <= cursor:
                            index += 1
                            continue
                        weighted_value += values[index] * (segment_end - cursor)
                        cursor = segment_end
                        if cursor < hour_start + 3600.0:
                            index += 1
                            if index >= len(values):
                                valid = False
                                break
                    if valid and cursor == hour_start + 3600.0:
                        rows.append((hour_start, weighted_value / 3600.0))
                hour_start += 3600.0
            result[entity_id] = rows
        return result

    @staticmethod
    def _combine_what_if_statistics(
        entities: set[str],
        stats: dict[str, list[dict]],
        recorder_hourly: dict[str, list[tuple[float, float]]],
    ) -> tuple[dict[str, list[tuple[float, float]]], dict[str, list[float]]]:
        """Long-term statistics, with the time weighted hour means of the Recorder states where they are better.

        An hour's mean in the statistics is used as it is. Without one the statistics only have the state at the END of the
        hour (price sensors like Energi Data Service and Strømligning): with shorter price intervals that is the price of the
        last one, so the hour mean of the states is used where the Recorder still has them. The Recorder also fills the
        hours the statistics miss. Returns the rows and, per entity, the timestamps that came from the statistics.
        """
        combined_stats = {}
        statistical_timestamps = {}
        for entity_id in entities:
            recorded = dict(recorder_hourly.get(entity_id, []))
            combined = {}
            for row in stats.get(entity_id, []):
                value = row.get("mean") if row.get("mean") is not None else row.get("state")
                if isinstance(value, (int, float)) and math.isfinite(value):
                    timestamp = (
                        row["start"].timestamp()
                        if isinstance(row["start"], datetime.datetime)
                        else float(row["start"])
                    )
                    if row.get("mean") is None and timestamp in recorded:
                        continue  # filled from the states below
                    combined[timestamp] = value
            statistical_timestamps[entity_id] = list(combined)
            for timestamp, value in recorded.items():
                combined.setdefault(timestamp, value)
            combined_stats[entity_id] = sorted(combined.items())
        return combined_stats, statistical_timestamps

    @classmethod
    def _what_if_history(
        cls,
        entities: set[str],
        stats: dict[str, list[dict]],
        states: dict[str, list[State]],
        tariff_states: dict[str, list[State]],
        start: datetime.datetime,
        end: datetime.datetime,
    ) -> tuple[dict[str, list[tuple[float, float]]], dict[str, list[float]], dict[str, list[tuple[float, dict]]]]:
        """The hourly what-if history and the tariff history (run in an executor)."""
        recorder_hourly = cls._recorder_hourly_means(states, start, end)
        combined_stats, statistical_timestamps = cls._combine_what_if_statistics(entities, stats, recorder_hourly)
        return combined_stats, statistical_timestamps, cls._recorder_tariff_history(tariff_states)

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

    async def _async_setup_buffers(self) -> None:
        entities = self.buffered_entities
        if not entities:
            return
        for entity_id in entities:
            self._buffers[entity_id] = []

        @callback
        def _state_listener(event: Event) -> None:
            new_state = event.data.get("new_state")
            if new_state is None:
                return
            rows = self._buffers.setdefault(event.data["entity_id"], [])
            row = (new_state.last_updated.timestamp(), float_or_none(new_state.state))
            if rows and row[0] <= rows[-1][0]:
                if row[0] == rows[-1][0]:
                    rows[-1] = row
                return
            rows.append(row)

        self._unsubs.append(async_track_state_change_event(self.hass, entities, _state_listener))

        if "recorder" not in self.hass.config.components:
            _LOGGER.warning("Recorder is not loaded, BattMind starts without history")
            return

        from homeassistant.components.recorder import get_instance, history

        end = dt_util.utcnow()
        start = end - datetime.timedelta(hours=HISTORY_BUFFER_HOURS)
        try:
            states = await get_instance(self.hass).async_add_executor_job(
                partial(
                    history.get_significant_states,
                    self.hass,
                    start,
                    end,
                    entities,
                    None,
                    include_start_time_state=True,
                    significant_changes_only=False,
                    minimal_response=False,
                    no_attributes=True,
                )
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Could not load history for BattMind: %s", err)
            states = {}

        for entity_id in entities:
            loaded = []
            for state in states.get(entity_id, []):
                try:
                    loaded.append((state.last_updated.timestamp(), float_or_none(state.state)))
                except AttributeError:
                    continue
            self._buffers[entity_id] = merge_rows(loaded, self._buffers.get(entity_id, []))
        await self._async_refresh_statistics(force=True)

    async def _async_refresh_statistics(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._statistics_refreshed < STATISTICS_REFRESH_SECONDS:
            return
        if "recorder" not in self.hass.config.components:
            return
        entities = self.statistics_entities
        if not entities:
            return
        self._statistics_refreshed = time.monotonic()

        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import statistics_during_period

        end = dt_util.utcnow()
        hours = HISTORY_BUFFER_HOURS if force or not self._statistics else 4
        start = (end - datetime.timedelta(hours=hours)).replace(minute=0, second=0, microsecond=0)
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, set(entities), "hour", None, {"mean"}
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not load statistics for BattMind: %s", err)
            return

        for entity_id in entities:
            rows = []
            for row in stats.get(entity_id, []):
                start_value = row.get("start")
                if isinstance(start_value, datetime.datetime):
                    start_value = start_value.timestamp()
                mean = row.get("mean")
                if start_value is None or mean is None:
                    continue
                rows.append((float(start_value), float(mean)))
            self._statistics[entity_id] = merge_rows(self._statistics.get(entity_id, []), rows)

    def _prune_buffers(self) -> None:
        """Drop rows older than HISTORY_BUFFER_HOURS (keeping the state at the cutoff)."""
        cutoff = time.time() - HISTORY_BUFFER_HOURS * 3600
        for rows in self._buffers.values():
            index = bisect.bisect_left(rows, (cutoff,))
            if index > 1:
                del rows[: index - 1]
        for rows in self._statistics.values():
            del rows[: bisect.bisect_left(rows, (cutoff - 3600,))]

    async def _async_power_values_backfill(self) -> None:
        """Every start: the hours missing in the consumption history from the long-term statistics (engine/energy)."""
        if "recorder" not in self.hass.config.components or not self.statistics_entities:
            return
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import statistics_during_period

        days = int(self.config["database"]["power_values_db_data_to_save"])
        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, end - datetime.timedelta(days=days + 1), end,
                set(self.statistics_entities), "hour", None, {"mean"},
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Consumption history: could not read the long-term statistics: %s", err)
            return
        rows = {
            entity_id: [
                (row["start"].timestamp() if isinstance(row["start"], datetime.datetime) else float(row["start"]), row["mean"])
                for row in entity_rows if row.get("mean") is not None
            ]
            for entity_id, entity_rows in stats.items()
        }
        if not rows.get(self.config["home"]["entity_ids"]["power_consumption_entity_id"]):
            _LOGGER.info("Consumption history: no long-term statistics of the consumption, the history starts from now")
            return
        await self.async_run_job("power_values_backfill", rows)

    async def _async_efficiency_backfill(self) -> None:
        """The first time: the battery power and level of the recorder history for the measured efficiency (engine/analysis)."""
        if "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder import get_instance, history

        home = self.config["home"]["entity_ids"]
        entities = [home["powerwall_watt_flow_entity_id"], home["powerwall_battery_level_entity_id"]]
        if not all(entities):
            return
        rows: dict[str, list] = {entity_id: [] for entity_id in entities}
        end = dt_util.utcnow()
        first = end - datetime.timedelta(days=EFFICIENCY_BACKFILL_DAYS)
        start = first
        try:
            # a day at a time: a power sensor can have thousands of states a day
            while start < end:
                stop = min(start + datetime.timedelta(days=1), end)
                states = await get_instance(self.hass).async_add_executor_job(
                    partial(
                        history.get_significant_states,
                        self.hass,
                        start,
                        stop,
                        entities,
                        None,
                        include_start_time_state=start == first,
                        significant_changes_only=False,
                        minimal_response=False,
                        no_attributes=True,
                    )
                )
                for entity_id in entities:
                    for state in states.get(entity_id, []):
                        try:
                            rows[entity_id].append((state.last_updated.timestamp(), float_or_none(state.state)))
                        except AttributeError:
                            continue
                start = stop
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Efficiency: could not read the recorder history: %s", err)
            return
        await self.async_run_job(
            "analysis_efficiency_backfill", {"flow": merge_rows([], rows[entities[0]]), "level": merge_rows([], rows[entities[1]])}
        )

    async def _async_hourly_history(
        self, entities: set[str], price_ids: list[str], start: datetime.datetime, end: datetime.datetime, exact: bool = False,
    ) -> dict[str, list[tuple[float, float]]] | None:
        """{entity: [(hour start, value)]} of the long-term statistics, None when they can't be read. Power and battery level: the mean
        of the hour; prices (price_ids): see _combine_what_if_statistics, per kWh like the live prices. exact: a row without a mean only
        counts for a price, and only when a price lasts an hour (the row has the one at the END of the hour)."""
        from homeassistant.components.recorder import get_instance, history
        from homeassistant.components.recorder.statistics import statistics_during_period

        recorder = get_instance(self.hass)
        try:
            stats = await recorder.async_add_executor_job(
                statistics_during_period, self.hass, start, end, entities, "hour", None, {"mean", "state"}
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Analysis: could not read the long-term statistics: %s", err)
            return None
        # the hour means of the prices where the Recorder still has the states (see _combine_what_if_statistics)
        states: dict = {}
        if price_ids:
            try:
                states = await recorder.async_add_executor_job(
                    partial(
                        history.get_significant_states,
                        self.hass,
                        start,
                        end,
                        sorted(price_ids),
                        None,
                        include_start_time_state=True,
                        significant_changes_only=False,
                        minimal_response=False,
                        no_attributes=True,
                    )
                )
            except Exception as err:  # noqa: BLE001 - the statistics alone are still worth the backfill
                _LOGGER.warning("Analysis: could not read the recorder history of the prices: %s", err)
                if exact:
                    return None  # (read once: tried again later)
        if exact:
            hourly = set(price_ids) if self.price_provider and price_grid_minutes(self.price_provider.get_buy_real_prices()) >= 60 else set()
            stats = {
                entity_id: [row for row in rows if entity_id in hourly or row.get("mean") is not None] for entity_id, rows in stats.items()
            }
        combined, _ = await self.hass.async_add_executor_job(
            lambda: self._combine_what_if_statistics(set(entities), stats, self._recorder_hourly_means(states, start, end))
        )
        result = {entity_id: rows for entity_id, rows in combined.items() if rows}
        # a price sensor that gives the price per MWh (Energy Price Forecast): its history is per kWh like the live prices; a sensor in the wrong unit has none
        for entity_id, divisor in (self.price_provider.price_unit_divisors(self.hass.states.get) if self.price_provider else {}).items():
            if entity_id in result:
                result[entity_id] = [] if divisor is None else [(timestamp, value / divisor) for timestamp, value in result[entity_id]]
        return result

    async def _async_analysis_backfill(self) -> None:
        """The first time: the energy per hour of the last year from the long-term statistics (engine/analysis)."""
        if "recorder" not in self.hass.config.components:
            return
        # the buy price history of every price provider; the engine combines them (CombinedPriceProvider)
        price_ids = self.price_provider.buy_price_entity_ids() if self.price_provider else []
        home = self.config["home"]["entity_ids"]
        entities = {e for e in (*self.buffered_entities, *price_ids) if e}
        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        stats = await self._async_hourly_history(entities, price_ids, end - datetime.timedelta(days=ANALYSIS_DAYS), end)
        if stats is None:
            return
        data = {"stats": stats}
        if not data["stats"].get(home["power_consumption_entity_id"]):
            _LOGGER.info("Analysis: no long-term statistics of %s, the analysis starts from now", home["power_consumption_entity_id"])
        await self.async_run_job("analysis_update", data)

    def start_history_backfills(self) -> None:
        """What the analysis reads once from the statistics of Home Assistant, in the background: the days of the last year, then the grid
        bills of the days that have none. Called at the start and, until both are done, after every hour (BACKFILL_TRIES times)."""
        if self.engine.analysis_backfilled() and self.engine.month_bill_backfilled():
            return
        if (self._backfill_task is not None and not self._backfill_task.done()) or self._backfill_tries >= BACKFILL_TRIES:
            return
        self._backfill_tries += 1
        self.engine.month_bill_retry = self._backfill_tries < BACKFILL_TRIES
        self._backfill_task = self.entry.async_create_background_task(
            self.hass, self._async_history_backfills(), name=f"battmind_{self.prefix}_analysis_backfill"
        )

    async def _async_history_backfills(self) -> None:
        if not self.engine.analysis_backfilled():
            await self._async_analysis_backfill()
        if self.engine.analysis_backfilled() and not self.engine.month_bill_backfilled():
            await self._async_month_bill_backfill()

    async def _async_month_bill_backfill(self) -> None:
        """Once: the grid bill of the days of the month and of the last weeks that have none, from the hourly statistics
        (engine/analysis/month_bill.py), so the expected bill does not wait a week for data Home Assistant already has. When it can't be
        read it is tried again later. A sell price that is not ready does not keep the days away: only the hours that sold wait for it."""
        if "recorder" not in self.hass.config.components:
            return
        provider = self.price_provider
        price_ids: list[str] = []
        if provider is not None and provider.buy_price_entity_ids() and not self._other_batteries():
            price_ids = list(dict.fromkeys([*provider.buy_price_entity_ids(), *provider.sell_history_entity_ids()]))
        data: dict = {"stats": {}}
        if price_ids:  # (without a buy price in the history no hour has a bill: nothing to read)
            if not provider.get_buy_real_prices() or (not provider.first_buy_prices_read() and self._backfill_tries < BACKFILL_TRIES):
                # (the last time without it: a price sensor that is gone for good must not keep the days away)
                _LOGGER.info("Expected bill: the buy prices are not read yet: the statistics are read later")
                return
            tz = dt_util.get_default_time_zone()
            today = self._local_now().date()
            first = self.engine.month_bill_first_day(today)
            start, end = (dt_util.as_utc(datetime.datetime.combine(date, datetime.time(0), tzinfo=tz)) for date in (first, today))
            stats = await self._async_hourly_history({*self.statistics_entities, *price_ids}, price_ids, start, end, exact=True)
            if stats is None:
                return
            sun = self._sun_events_of([first + datetime.timedelta(days=day) for day in range((today - first).days)])
            data = {"stats": stats, "sun": sun, "polar_night": self._polar_night(sun)}
        await self.async_run_job("month_bill_backfill", data)
