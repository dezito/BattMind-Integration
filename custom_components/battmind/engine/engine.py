"""BattMind calculation engine.

The engine owns all runtime state (databases, charging plan, price cache, ...) and runs
in the BattMind worker thread. Each call goes through :meth:`BattMindEngine.run_job`
with a :class:`Snapshot` of Home Assistant data collected on the event loop. One engine
runs one job at a time (run_job keeps the per-job state on the instance): the what-if
simulation therefore runs on an engine of its own, in a thread of its own. Nothing in
the engine touches Home Assistant; outputs (states, attributes, notifications, database
saves) are returned in a :class:`JobResult` and published by the coordinator.

The algorithm is split in parts:

* :mod:`planner.planner` - the charging plan and the overview markdown
* :mod:`history.history` - charging history and the cost of the energy in the battery
* :mod:`energy`  - power measurements, solar prediction and the hourly databases
* :mod:`analysis.analysis` - economy, energy and planning quality per month and day
"""
from __future__ import annotations

import datetime
import logging
import threading
import time
from typing import Any, Callable

from ..utils.codec import encode
from ..const import (
    ENTITY_UNAVAILABLE_STATES,
    LEARNING_DISABLED_SWITCHES,
    NUMBER_SETTINGS,
    SWITCH_SETTINGS,
    TIME_SETTINGS,
    supported_action,
    unsupported_actions,
    unsupported_switches,
)
from .analysis.analysis import Analysis
from .appliance_advice import ApplianceAdvice
from .automation_test import AutomationTest
from .battery_hold import BatteryHold
from .energy.energy import Energy
from .export_stop import ExportStop
from .extra_consumption import ExtraConsumption
from .holiday import HolidayMode
from .frozen_consumption import FrozenConsumption
from .full_charge import FullCharge
from .grid_hours import GridHours
from .level_target import LevelTarget
from .live_status import LiveStatus
from .live_values import LiveValues
from .reserve import ForecastReserve
from .solar_caution import SolarCaution
from .solar_correction import SolarCorrection
from .storm_warning import StormWarning
from .history.history import History
from .planner.planner import Planner
from ..utils.formatting import format_charging_rule, get_list_values, translate
from ..utils.helpers import (
    average,
    calculate_ema,
    calculate_trend,
    float_or_none,
    minutes_between,
    reverse_list,
    start_of_day,
)
from ..utils.power import WindowCalculator
from ..prices import create_price_provider
from .state import Snapshot, JobResult
from .battery import Battery
from .pricing import Pricing
from .planning import Planning
from .diagnostics import Diagnostics

_LOGGER = logging.getLogger(__name__)

# Power values of windows ending before now - this are cached between jobs
POWER_CACHE_SETTLED = datetime.timedelta(hours=2)
POWER_CACHE_MAX_AGE = datetime.timedelta(hours=52)


class BattMindEngine(Planner, History, Energy, Analysis, Battery, Pricing, Planning, Diagnostics, AutomationTest, BatteryHold, FullCharge, LevelTarget, GridHours, StormWarning, ForecastReserve, SolarCorrection, SolarCaution, LiveValues, LiveStatus, ExtraConsumption, HolidayMode, FrozenConsumption, ExportStop, ApplianceAdvice):
    """Holds the BattMind state and implements the algorithm."""

    def __init__(self, config: dict, prefix: str, texts: dict[str, str]) -> None:
        self.config = config
        self.name = prefix
        self.texts = texts  # runtime texts, see formatting.translate
        self.title = f"BattMind ({prefix})"

        solar = config["solar"]
        self.max_kwh_charging = solar["powerwall_charging_power_limit"] / 1000
        self.max_kwh_discharging = solar["powerwall_discharging_power"] / 1000

        try:
            self.price_provider = create_price_provider(config)
        except ValueError as err:
            _LOGGER.error("BattMind price provider not configured: %s", err)
            self.price_provider = None

        # databases (persisted)
        self.charging_history_db: dict = {}
        self.power_values_db: dict = {}
        self.kwh_avg_prices_db: dict = {}
        self.solar_available_db: dict = {}
        self.analysis_db: dict = {"hours": {}, "days": {}, "plans": {}, "rule_days": {}, "price_hours": {}, "price_days": {}, "plan_check": {}, "why_work": {}}

        # runtime state
        self.grid_price_cache: dict = {"using_offline_prices": False}
        self.sell_price_cache: dict = {"using_offline_prices": False}
        self.plan: dict = {}
        self.optimizer_shadow: dict | None = None
        self.shadow_plan_actions: dict | None = None
        # the grid cost per hour of both plans, only for the expected bill of the month (engine/analysis/month_bill.py)
        self.plan_grid_costs: dict | None = None
        # what the plan is explained with while it is made, and the value of a kWh in the battery (plan_value.py)
        self.plan_run = None
        self.stored_value: dict | None = None
        self.stored_value_of_plan: dict | None = None  # the one published with the plan in use (kept while the value is not known)
        # what a run of an appliance is asked about (engine/appliance_advice.py): the last plan, or why there is none to ask
        self.appliance_plan = None
        self.appliance_reason: str | None = "no_plan"
        self.appliance_stopped: str | None = None  # the plan is not made again now (the calculation fails, no prices)
        self.appliance_blocked: str | None = None  # the battery does something else than the plan now, or the house is not known yet
        self.overview_text = ""  # the overview as published, with the marker of the flexible loads (last_overview has none)
        self._month_bill_shown: tuple | None = None
        self.month_bill_retry = True  # the statistics for the bill are read again after the next hour (set by the coordinator)
        self.charge_hours: dict = {}
        self.battery_expenses: dict = {}
        self.charging_history_total: dict = {}
        self.history_footer_bytes: int | None = None
        self.session_rules: dict = {}
        self.solar_prediction_db: dict = {}
        self.powerwall_price_details: dict = {}
        self.integration_offline_since: dict = {}
        self.overview_history: dict = {}
        self.forecast_type = "ema"
        self.forecast_type_manual = "ema"
        self.forecast_type_auto: str | None = None
        # forecast_state() when the analysis was published (None: not yet)
        self.published_forecast_state: tuple | None = None
        self.last_plan_hash: str | None = None
        self.last_overview = ""
        self.last_powerwall_action = ""
        # the action on the sensor before a restart or reload (management/action_store.py): only to know what to end when no
        # calculation succeeds (end_forced_action()), never to publish again
        self.restored_action = ""
        self.restored_test = False  # restored_action was held by the test of the user's automation
        # the action the test of the user's automation holds on the action sensor for a while, and why one ended by itself
        self._automation_hold: dict | None = None
        self._automation_abort: str | None = None
        # the action that last reached the action sensor (the held one during a test)
        self._published_action: str | None = None
        # the holds of other consumers (engine/battery_hold.py): source -> when it ends (aware UTC); the rule text and the max. age
        # flag of the last plan, which the holds need when they are published again without a calculation
        self._source_holds: dict[str, datetime.datetime] = {}
        self._plan_rule = ""
        self._plan_old_energy = False
        # the days that had a real price for every hour, kept for the rest of the day (engine/live_values.py)
        self.live_day_prices: dict = {}
        # the time each published action held per hour, until the hour is judged (engine/analysis/plan_check.py)
        self._plan_tally: dict = {"last": None, "action": None, "hours": {}}
        # the hour in which the battery last ran something else than blocked_solar_charge
        self.unblocked_hour: datetime.datetime | None = None
        self.error_count = 0
        self._solar_kwh_hour: datetime.datetime | None = None  # the last hour counted by the kWh sensor (hour_end)
        # full charge (engine/full_charge.py): whether the battery was full at the last check (None: not checked yet), the
        # epoch time up to which the battery level buffer was checked, and the full charge of the last plan
        self._full_charge_full: bool | None = None
        self._full_charge_scanned: float | None = None
        self.full_charge_plan: dict | None = None
        self.reserve_state: dict | None = None  # the reserve of the last plan (engine/reserve.py), None without the switch
        self.reserve_published = False  # the attribute usage_reserve of the action sensor was set (it is cleared when the extra reserve ends)
        self.solar_correction_published = False  # the same for the attribute solar_correction
        self.solar_caution_published = False  # the same for the attribute solar_caution
        self.level_target_plan: dict | None = None  # the battery level target of the last plan (engine/level_target.py), None without
        self.level_target_published = False  # the same for the attribute level_target
        self.grid_hours_plan: dict | None = None  # the quiet and chosen hours of the last plan (engine/grid_hours.py), None without
        self.grid_hours_published = False  # the same for the attribute grid_hours

        # per job
        self._snap: Snapshot | None = None
        self._out: JobResult | None = None
        self._wc: WindowCalculator | None = None
        self._dirty: set[str] = set()
        self._job_cache: dict[str, Any] = {}
        # (from, to) -> power_values() result, kept between jobs for settled windows
        self._power_cache: dict[tuple[datetime.datetime, datetime.datetime], dict] = {}
        # ignored consumers that have stopped reporting and were already warned about (until they report again)
        self._stale_warned: set[str] = set()

    # ------------------------------------------------------------------ #
    # Jobs
    # ------------------------------------------------------------------ #

    def run_job(self, snapshot: Snapshot, func: Callable, *args, **kwargs) -> JobResult:
        """Run func with snapshot as input. Called in the engine's own single thread (one job at a time per engine)."""
        started = time.perf_counter()
        self._snap = snapshot
        self._out = result = JobResult(worker_thread=threading.current_thread().name)
        self._wc = WindowCalculator(snapshot.buffers, snapshot.statistics, snapshot.units, snapshot.tz)
        self._dirty = set()
        self._job_cache = {}
        self._prune_power_cache(snapshot.now)
        try:
            if snapshot.solar_source is not None:
                self.set_attr("powerwall_action", "solar_check", self.solar_check())
            result.value = func(*args, **kwargs)
        except Exception as err:  # noqa: BLE001
            from .planner.replay import WhatIfCancelled
            if not isinstance(err, WhatIfCancelled):
                _LOGGER.exception("BattMind job %s failed", getattr(func, "__name__", func))
            result.error = err
        finally:
            for name in self._dirty:
                result.db_saves[name] = encode(self._databases()[name])
            self._snap = self._out = self._wc = None
        result.duration = time.perf_counter() - started
        return result

    def _databases(self) -> dict[str, dict]:
        return {
            "charging_history": self.charging_history_db,
            "power_values": self.power_values_db,
            "kwh_avg_prices": self.kwh_avg_prices_db,
            "solar_available": self.solar_available_db,
            "analysis": self.analysis_db,
        }

    def mark_dirty(self, name: str) -> None:
        self._dirty.add(name)

    def startup(self, databases: dict) -> dict:
        """Load the databases, set the static entities and fetch the prices."""
        self.set_charging_rule(f"📟{self.t('ui.startup.loading_db')}")
        self.emoji_description()
        self.set_default_entity_states()
        self.load_power_values_db(databases.get("power_values"))
        self.load_solar_available_db(databases.get("solar_available"))
        self.load_kwh_prices(databases.get("kwh_avg_prices"))
        self.update_grid_prices(initial_run=True)
        self.load_charging_history(databases.get("charging_history"))
        self.load_analysis_db(databases.get("analysis"))
        if self.imported_history():  # the imported hours of the history table are in the analysis database (engine/history/imported.py)
            self.charging_history_combine_and_set(get_ending_byte_size=True)
            self.charging_history_combine_and_set()
        self.publish_analysis()
        # the last full charge: the stored time, or the first time the battery level history (sensor last_full_charge)
        self.full_charge_check()
        self.full_charge_publish()
        _LOGGER.info(
            "Loaded databases: charging history %s entries, power values %s hours, price history %s days, solar %s hours",
            len(self.charging_history_db), len(self.power_values_db), len(self.kwh_avg_prices_db.get("mean", [])),
            len(self.solar_available_db),
        )
        _LOGGER.info(
            "Prices: %s buy and %s sell periods (%s)",
            len(self.grid_price_cache.get("prices", {})), len(self.sell_price_cache.get("prices", {})),
            "offline from the price history" if self.grid_price_cache.get("using_offline_prices") else "online",
        )
        # save everything once, so databases imported from the PyScript YAML files are kept
        self._dirty.update(self._databases())
        return {"solar_configured": self.is_solar_configured(), "powerwall_configured": self.is_powerwall_configured()}

    def hour_end(self, timestamp: datetime.datetime):
        """Runs at minute 59: store the hour in the databases and the charging history."""
        self.full_charge_check()  # a peak of the hour between two plans is in the battery level buffer
        self.current_battery_level_expenses()
        # an hour with extra consumption (engine/extra_consumption.py) is no normal hour: kept out of the consumption and the
        # solar surplus history
        self.remember_extra_consumption_hours()
        # a holiday hour (engine/holiday.py) is no normal use either: kept out of the same histories
        self.remember_holiday_hours()
        # hours in which the house consumption sensor stood still (engine/frozen_consumption.py) are left out where they are read
        self.remember_frozen_hours()
        self.record_holiday_hour(timestamp)  # the home again judgment, before analysis_hour_end() publishes it
        if not self.extra_consumption_hour(timestamp) and not self.holiday_hour(timestamp):
            # an hour in which the export was stopped (engine/export_stop.py) had its sun cut on purpose: no measurement of the sun
            if not self.export_stop_hour(timestamp):
                self.solar_available_append_to_db(
                    self.local_energy_available(period=60, without_all_exclusion=True, solar_only=True)
                )
            self.power_values_to_db(self.power_values(period=60))
        # once per hour: the kWh sensor adds up also when a job fails, and a retried hour end runs this again
        if self._solar_kwh_hour != timestamp:
            self.kwh_charged_by_solar()
            self._solar_kwh_hour = timestamp
        session = self.charging_history(timestamp=timestamp)
        self.analysis_hour_end(timestamp)
        try:
            self.solar_correction_record(timestamp)
        except Exception:  # noqa: BLE001 - the measuring of the solar forecast never fails the hour
            _LOGGER.exception("The solar forecast of the hour %s could not be measured", timestamp)
        return session

    # ------------------------------------------------------------------ #
    # Snapshot access
    # ------------------------------------------------------------------ #

    def t(self, key: str, default: str | None = None, **fmt) -> str:
        return translate(self.texts, key, default, **fmt)

    def now(self) -> datetime.datetime:
        return self._snap.now if self._snap else datetime.datetime.now().replace(microsecond=0)

    def setting(self, key: str):
        value = self._snap.settings.get(key) if self._snap else None
        if value is not None:
            return value
        if key in SWITCH_SETTINGS:
            return SWITCH_SETTINGS[key]["default"]
        if key in NUMBER_SETTINGS:
            return NUMBER_SETTINGS[key]["default"]
        if key in TIME_SETTINGS:
            return TIME_SETTINGS[key]["default"]
        return None

    def unsupported_actions(self) -> frozenset[str]:
        """The battery actions the inverter can't run (configuration)."""
        return unsupported_actions(self.config)

    def supported_action(self, action: str) -> str:
        """action, or what the battery runs instead when the inverter can't run it."""
        return supported_action(action, self.unsupported_actions())

    def enabled(self, key: str) -> bool:
        """State of a setting switch.

        The selling and solar blocking rules are off while learning, and every rule that needs a
        battery action the inverter can't run is off.
        """
        if key in LEARNING_DISABLED_SWITCHES and self.is_learning():
            return False
        if key in unsupported_switches(self.unsupported_actions()):
            return False
        return bool(self.setting(key))

    def number(self, key: str) -> float:
        """Value of a setting number."""
        value = float_or_none(self.setting(key))
        return float(NUMBER_SETTINGS[key]["default"]) if value is None else value

    def entity_state(self, entity_id: str):
        return self._snap.entity_states.get(entity_id) if self._snap else None

    def get_sun_events(self, dt: datetime.datetime | None = None) -> dict:
        dt = dt or self.now()
        events = (self._snap.sun_events if self._snap else {}).get(dt.date())
        if events and events.get("sunrise") and events.get("sunset"):
            return events
        base = start_of_day(dt)
        return {"sunrise": base.replace(hour=7), "sunset": base.replace(hour=19)}

    # ------------------------------------------------------------------ #
    # Output
    # ------------------------------------------------------------------ #

    def set_state(self, key: str, value) -> None:
        if self._out is not None:
            self._out.states[key] = value

    def set_attr(self, key: str, attr: str, value) -> None:
        if self._out is not None:
            self._out.attributes.setdefault(key, {})[attr] = value

    def notify(self, message: str, title: str = "", notification_id: str | None = None) -> None:
        if self._out is not None:
            self._out.notifications.append((message, title, notification_id or f"{self.name}_notification"))

    def notice(self, kind: str, active: bool | None, **params: Any) -> None:
        """A push notification condition (management/notifier.py): True it holds, False it is over (an explicit answer), None it was
        not evaluated. Only the live engine's jobs are read: the what-if and replay engines are never published."""
        if self._out is not None:
            self._out.conditions[kind] = (active, params)

    def notice_ready(self, kind: str, ready: bool | None) -> None:
        """Something learned (a push notification once, when it becomes ready). None: not clear this time, nothing changes."""
        if self._out is not None:
            self._out.ready[kind] = None if ready is None else bool(ready)

    def set_charging_rule(self, text: str = "") -> None:
        self.set_state("current_charging_rule", format_charging_rule(text))

    # ------------------------------------------------------------------ #
    # Configuration and settings
    # ------------------------------------------------------------------ #

    def is_solar_configured(self) -> bool:
        return bool(self.config["solar"]["entity_ids"]["production_entity_id"])

    def is_powerwall_configured(self) -> bool:
        return bool(self.config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"])

    def is_entity_available(self, entity_id: str) -> bool:
        """Availability check that warns once an integration has been offline for 30 min."""
        integration = self._snap.entity_platforms.get(entity_id) if self._snap else None
        state = self.entity_state(entity_id)
        if state not in ENTITY_UNAVAILABLE_STATES:
            if integration is not None:
                self.integration_offline_since.pop(integration, None)
            return True

        _LOGGER.warning("Entity %s not available: state is %s", entity_id, state)
        if integration is not None:
            since = self.integration_offline_since.setdefault(integration, self.now())
            if minutes_between(since, self.now()) > 30:
                self.notify(
                    f"⛔{self.t('ui.entity_unavailable.message', entity=entity_id, timestamp=since)}",
                    title=f"{self.title} {self.t('ui.entity_unavailable.title')}",
                    notification_id=f"{self.name}_is_entity_available_{entity_id}",
                )
        return False

    def get_exclude_sell_hours(self) -> list[int]:
        value = str(self.setting("exclude_sell_hours") or "")
        return [int(hour) for hour in value.replace(" ", "").split(",") if hour.isdigit()]

    def get_min_profit_per_kwh(self) -> float:
        """Used by every charge/discharge rule, not only by only_discharge_on_profit."""
        return self.number("min_profit_per_kwh")

    def get_min_total_profit(self) -> float:
        return self.number("min_total_profit")

    def get_forecast_type(self) -> str:
        """The consumption forecast type the plan uses: the selected one, or with the switch
        auto_forecast_type the one that hit best lately (engine/analysis)."""
        value = str(self.setting("forecast_type") or "ema").split(" ")[0].lower()
        self.forecast_type_manual = value if value in ("average", "ema", "trend") else "ema"
        self.forecast_type_auto = None
        if self.enabled("auto_forecast_type"):
            self.forecast_type_auto = self.auto_forecast_type(self.forecast_type_manual)
        elif self.analysis_db.pop("forecast_auto", None) is not None:
            # off: the next time it is turned on, it starts at the selected type again
            self.mark_dirty("analysis")
        self.forecast_type = self.forecast_type_auto or self.forecast_type_manual
        return self.forecast_type

    def get_forecast_value(self, data: list | None = None, decimals: int = 2) -> float:
        """Forecast from a history list (newest first) using the selected forecast type."""
        if not data or not isinstance(data, list):
            return 0.0
        values = get_list_values(data)
        if self.forecast_type == "average":
            return round(average(values), decimals)
        if self.forecast_type == "trend":
            return round(calculate_trend(reverse_list(values)), decimals)
        return round(calculate_ema(reverse_list(values)), decimals)

    # ------------------------------------------------------------------ #
    # Battery math
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Prices
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Skip unchanged plans
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Overview helpers
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Current action
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Debug info
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Power value cache
    # ------------------------------------------------------------------ #

    def _prune_power_cache(self, now: datetime.datetime) -> None:
        settled = now - POWER_CACHE_SETTLED
        oldest = now - POWER_CACHE_MAX_AGE
        self._power_cache = {key: value for key, value in self._power_cache.items() if oldest <= key[1] <= settled}
