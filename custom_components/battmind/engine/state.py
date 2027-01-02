"""The data handed to and returned from the engine worker."""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Snapshot:
    """Plain data collected on the event loop for one worker job."""

    now: datetime.datetime
    tz: Any
    settings: dict[str, Any] = field(default_factory=dict)
    entity_states: dict[str, Any] = field(default_factory=dict)
    entity_platforms: dict[str, str | None] = field(default_factory=dict)
    units: dict[str, str | None] = field(default_factory=dict)
    # entity_id -> epoch seconds of the state's last_reported (None: unknown); the sensors that stopped reporting
    reported: dict[str, float | None] = field(default_factory=dict)
    buffers: dict[str, list] = field(default_factory=dict)
    statistics: dict[str, list] = field(default_factory=dict)
    price_data: dict | None = None
    forecast_dict: dict = field(default_factory=lambda: {"hourly": [], "daily": []})
    # normalised hourly solar forecast rows by entity id: Solcast's detailedHourly, or the rows of Forecast.Solar or Helios
    # Forecast in the same shape (utils/solar_forecast.py); the name stays for the debug exports that hold it
    solcast: dict[str, list] = field(default_factory=dict)
    # set when the job read a configured solar forecast: the platform of its sensor ("" = not known); None otherwise
    solar_source: str | None = None
    sun_events: dict = field(default_factory=dict)
    # the dates of sun_events without a sunrise because the sun stays down (a date without one can also be the midnight sun)
    polar_night: frozenset = frozenset()
    # the hours the user has chosen (action choose_hours): {UTC start of the hour: "charge" or "no_charge"} (utils/grid_hours.py)
    grid_choices: dict[datetime.datetime, str] = field(default_factory=dict)
    # Cable Juice Planner cars: {"name", "charge_plan"}; charge_plan None = no plan available
    ev_charging: list[dict] = field(default_factory=list)
    # the storm warning entity (option storm_warning_entity_id): {"entity_id", "state", "attributes"} with only the attributes
    # engine/storm.py reads; None without the option
    storm_alert: dict | None = None
    # the wind gusts of the hourly weather forecast (option storm_gust_entity_id): {"entity_id", "unit", "problem", "fetched", "rows"}
    # (utils/weather_gusts.py), kept by the coordinator between its reads; None without the option
    storm_gusts: dict | None = None
    # the main fuse protection: seconds per hour (plan_check.hour_key) in which grid charging was held at 0 by the limit
    # (coordinator/grid_limit.py held_seconds); the plan check doesn't judge such an hour as not followed
    fuse_held: dict[str, float] = field(default_factory=dict)
    # grid charging is held at 0 by the main fuse right now (coordinator/grid_limit.py holds_now)
    fuse_stops: bool = False
    # why the battery can't be counted on to do what the plan says (coordinator/problems.py battery_faults()): only an advice reads it
    # (engine/appliance_advice.py), never the plan
    battery_faults: frozenset[str] = frozenset()
    # BattMind batteries on the same house consumption sensor besides this one: what each of them covered of the house is not
    # known, so the day is not compared with plain self-use (engine/analysis/self_use.py)
    other_batteries: int = 0
    # the real clock (UTC) of the job: the battery holds of other consumers expire on it, so a DST change is not read from
    # the naive local time (engine/battery_hold.py); None in a snapshot made without it (the local time is then converted)
    now_utc: datetime.datetime | None = None


@dataclass
class JobResult:
    """Everything a worker job wants the event loop to publish."""

    states: dict[str, Any] = field(default_factory=dict)
    # the published battery action is one the test of the user's automation holds
    held: bool = False
    attributes: dict[str, dict[str, Any]] = field(default_factory=dict)
    notifications: list[tuple[str, str, str]] = field(default_factory=list)
    # push notifications (management/notifier.py): kind -> (True active / False over / None not evaluated, text parameters)
    conditions: dict[str, tuple[bool | None, dict[str, Any]]] = field(default_factory=dict)
    # something learned: kind -> whether it is ready now
    ready: dict[str, bool | None] = field(default_factory=dict)
    # the live notification (management/notifier.py): the window going on now (engine/live_status.py), None = none; only read when
    # live_known (a job that did not get to the action says nothing, and nothing changes)
    live: dict[str, Any] | None = None
    live_known: bool = False
    # the daily summary of a date: {"date": iso date, ...text parameters}, None when there is none to send
    summary: dict[str, Any] | None = None
    db_saves: dict[str, Any] = field(default_factory=dict)
    solar_kwh_increment: float = 0.0
    value: Any = None
    error: BaseException | None = None
    request_reload: bool = False
    worker_thread: str = ""
    duration: float = 0.0
