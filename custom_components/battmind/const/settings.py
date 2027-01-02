from __future__ import annotations

from typing import Any
from .base import CHARGING_HISTORY_COMBINE_AFTER, MAX_MONEY_AMOUNT, MAX_PRICE_PER_KWH

# --------------------------------------------------------------------------- #
# Settings entities (dashboard "Indstillinger")
# --------------------------------------------------------------------------- #
# The values are restored on restart and migrated once from input_*.<legacy prefix>_<key>.
SWITCH_SETTINGS: dict[str, dict[str, Any]] = {
    "solar_charging": {"default": True},
    "cheapest_hour_fill_planner": {"default": True},
    "cheapest_hour_fill_up": {"default": True},
    "most_expensive_planner": {"default": True},
    "needed_before_max_level_planner": {"default": True},
    "only_discharge_on_profit": {"default": True},
    "prioritize_discharge_hours_by_energy_cost": {"default": True},
    "sell_excess_kwh_available": {"default": True},
    "use_midnight_battery_level": {"default": False},
    "most_profit": {"default": True},
    "force_powerwall_max_hours_old_discharge": {"default": True},
    "optimize_solar_charging": {"default": True},
    "negative_price_planner": {"default": True},
    "grid_charge_to_sell": {"default": True},
    "discharge_before_solar": {"default": True},
    "optimizer_control": {"default": True},
    # use the configured power-dependent charging/discharging efficiency curves
    "enhance_battery_efficiency": {"default": True},
    # correct the price forecast with its measured bias (engine/analysis)
    "price_forecast_correction": {"default": True},
    # correct the integration's solar forecast with the production that was measured (engine/solar_correction.py): the measuring always
    # runs, this decides if the plan counts on it. On by default; it changes how much sun the plan expects. Not a what-if setting:
    # the simulator has no measurements of its own
    "solar_forecast_correction": {"default": True},
    # count on less sun than the solar forecast says, the further ahead the less (engine/solar_caution.py). Off by default: it costs money
    # when the sun comes anyway. Not a what-if setting: the simulator knows the sun of every hour
    "solar_forecast_caution": {"default": False},
    # use the measured charging power per battery level (utils/taper.py): the learning always runs, this decides if the plan counts on it.
    # Not a what-if setting: the simulator has no measurements of its own and does not simulate the taper
    "learn_charge_taper": {"default": True},
    # use the measured discharging power at a low battery level (utils/discharge_taper.py): the learning always runs, this decides if
    # the plan counts on it. Not a what-if setting, like learn_charge_taper
    "learn_discharge_taper": {"default": True},
    # count on the measured usable battery capacity (utils/capacity.py, engine/battery.py battery_size_used()) when it is clearly below
    # the configured one: the measuring always runs, this decides if the plan counts on it. On by default; it changes what the plan
    # thinks the battery holds. Not a what-if setting: the simulator has no measurements of its own
    "learn_battery_capacity": {"default": True},
    # take the measured standby use of the battery system (utils/standby.py) from the battery every hour of the plan (engine/battery.py
    # standby_in_plan()): the measuring always runs, this decides if the plan counts on it. Off by default: a battery system that takes
    # its standby use from the grid (above the minimum level too) would lose energy in the plan that it keeps. Not a what-if setting:
    # the simulator counts its own standby power
    "standby_drain_in_plan": {"default": False},
    # keep a larger reserve for the house when the consumption forecast is usually off (engine/reserve.py): it only holds back sales, for the
    # next 12 hours of house use. Off by default: it changes how much the plan sells. Not a what-if setting: the simulator has no measurements
    "forecast_error_reserve": {"default": False},
    # use the consumption forecast type that hit best the last 30 days (engine/analysis)
    "auto_forecast_type": {"default": True},
    # flexible_surplus (engine/live_values.py): the home battery takes the solar surplus before the user's other consumers
    "surplus_battery_first": {"default": True},
    # export_stop (engine/export_stop.py): the binary sensor asks to stop the export while the real sell price is below the threshold.
    # On by default, also for an entry, a backup or a PyScript import from before it (a missing setting is its default)
    "export_stop_enabled": {"default": True},
    # holiday mode (engine/holiday.py): the house is empty, so its hours are kept out of the learned consumption while the switch is on
    # and the period is kept; the 48 hour correction follows the low use only while it is on. Off by default: nothing changes
    "holiday_mode": {"default": False},
    # the battery has at least level_target_percent at level_target_time every day (engine/level_target.py). Off by default: it forces
    # the plan and normally makes it dearer. Not a what-if setting: the simulator has the target off
    "level_target": {"default": False},
    # no charging from the grid from quiet_hours_start to quiet_hours_end (engine/grid_hours.py); the second lets a battery level target
    # have the quiet hours it can't do without. Not what-if settings: the simulator has no quiet hours
    "quiet_hours": {"default": False},
    "quiet_hours_charge_when_needed": {"default": True},
}

# the most cheap or dear hours a day (number price_hours_per_day): 11 of each never meet in the 23 hours of the shortest day
PRICE_HOURS_MAX = 11

# a run of an appliance the user starts by hand (sensor appliance_advice, engine/appliance_advice.py): how long it takes, the energy it uses
# and how long it may be until it is finished. The user gives them: no appliance's use is guessed, so the energy is 0 (no advice) until then
APPLIANCE_HOURS_KEY = "appliance_run_hours"
APPLIANCE_KWH_KEY = "appliance_energy"
APPLIANCE_WITHIN_KEY = "appliance_within_hours"

NUMBER_SETTINGS: dict[str, dict[str, Any]] = {
    APPLIANCE_HOURS_KEY: {"min": 0.25, "max": 24, "step": 0.25, "mode": "box", "unit": "h", "default": 2},
    APPLIANCE_KWH_KEY: {"min": 0, "max": 50, "step": 0.1, "mode": "box", "unit": "kWh", "default": 0},
    APPLIANCE_WITHIN_KEY: {"min": 1, "max": 48, "step": 1, "mode": "box", "unit": "h", "default": 24},
    # the x cheapest and x dearest hours of a day (binary sensors cheap_now / expensive_now, engine/live_values.py); 0 is off. At most
    # PRICE_HOURS_MAX
    "price_hours_per_day": {
        "min": 0,
        "max": PRICE_HOURS_MAX,
        "step": 1,
        "mode": "slider",
        "unit": None,
        "default": 3,
    },
    "cheap_price_periods": {
        "min": 1,
        "max": 10,
        "step": 1,
        "mode": "slider",
        "unit": None,
        "default": 2,
    },
    "cheapest_price_rise_threshold": {
        "min": 0.0,
        "max": MAX_PRICE_PER_KWH,
        "step": 0.01,
        "mode": "box",
        "unit": "{valuta_kwh}",
        "default": 0.5,
    },
    "cheap_price_period_rise_threshold": {
        "min": 0.0,
        "max": MAX_PRICE_PER_KWH,
        "step": 0.01,
        "mode": "box",
        "unit": "{valuta_kwh}",
        "default": 0.1,
    },
    "min_profit_per_kwh": {
        "min": 0.0,
        "max": MAX_PRICE_PER_KWH,
        "step": 0.01,
        "mode": "box",
        "unit": "{valuta_kwh}",
        "default": 0.0,
    },
    "min_total_profit": {
        "min": 0.0,
        "max": MAX_MONEY_AMOUNT,
        "step": 0.01,
        "mode": "box",
        "unit": "{valuta}",
        "default": 0.0,
    },
    "min_sell_kwh": {
        "min": 0.2,
        "max": 1.0,
        "step": 0.1,
        "mode": "box",
        "unit": "kWh",
        "default": 0.2,
    },
    "usage_reserve": {
        "min": 0.0,
        "max": 100.0,
        "step": 1.0,
        "mode": "slider",
        "unit": "%",
        "default": 0.0,
    },
    "powerwall_max_hours_old": {
        # a shorter limit makes no sense: energy is not "old" after a few hours (decided with the user 2026-11-08)
        "min": 12,
        "max": CHARGING_HISTORY_COMBINE_AFTER,
        "step": 1,
        "mode": "box",
        "unit": "h",
        "default": 48,
    },
    # a full charge every this many days (battery management system calibration of some LFP batteries), 0 = off. No
    # switch: the number turns it on. Not a what-if setting: the replay has the full charge off (engine/full_charge.py)
    "full_charge_recommended": {
        "min": 0,
        "max": 60,
        "step": 1,
        "mode": "box",
        "unit": "d",
        "default": 0,
    },
    # the battery level (%) to have at the time level_target_time (switch level_target, engine/level_target.py)
    "level_target_percent": {
        "min": 1,
        "max": 100,
        "step": 1,
        "mode": "slider",
        "unit": "%",
        "default": 80,
    },
    # the export is stopped while the real sell price of the period is below this (binary sensor export_stop, engine/export_stop.py).
    # The user's own amount in the price currency: never scaled with price_scale (flow/entry.py _scale_money_defaults leaves it)
    "export_stop_threshold": {
        "min": -MAX_PRICE_PER_KWH,
        "max": MAX_PRICE_PER_KWH,
        "step": 0.01,
        "mode": "box",
        "unit": "{valuta_kwh}",
        "default": 0.0,
    },
    # what the electricity costs a month besides the kWh (a subscription), added to the expected bill of the month
    # (engine/analysis/month_bill.py). The user's own amount in the price currency: never scaled with price_scale
    "month_fixed_cost": {
        "min": 0.0,
        "max": 100000.0,
        "step": 0.01,
        "mode": "box",
        "unit": "{valuta}",
        "default": 0.0,
    },
}
MONTH_FIXED_COST_KEY = "month_fixed_cost"

FORECAST_TYPE_OPTIONS = ["Average", "EMA (Exponential Moving Average)", "Trend"]
SELECT_SETTINGS: dict[str, dict[str, Any]] = {
    "forecast_type": {
        "options": FORECAST_TYPE_OPTIONS,
        "default": "EMA (Exponential Moving Average)",
    },
}

TEXT_SETTINGS: dict[str, dict[str, Any]] = {
    "exclude_sell_hours": {
        "pattern": r"^(unknown|unavailable|([0-9]|1[0-9]|2[0-3])(,([0-9]|1[0-9]|2[0-3]))*)?$",
        "default": "",
    },
}

# a time of day, kept as "HH:MM" (time.py)
TIME_SETTINGS: dict[str, dict[str, Any]] = {
    # when the battery has level_target_percent (switch level_target)
    "level_target_time": {"default": "07:00"},
    # the quiet hours (switch quiet_hours): no grid charging from the first to the second (utils/grid_hours.py)
    "quiet_hours_start": {"default": "17:00"},
    "quiet_hours_end": {"default": "21:00"},
}

# Settings the what-if simulator can change for its scenario (the rest is planning only:
# the forecast type and the price forecast correction, as the history is known)
WHAT_IF_SWITCHES = (
    "optimizer_control",
    "use_midnight_battery_level",
    "solar_charging",
    "enhance_battery_efficiency",
    "cheapest_hour_fill_planner",
    "cheapest_hour_fill_up",
    "most_expensive_planner",
    "needed_before_max_level_planner",
    "negative_price_planner",
    "grid_charge_to_sell",
    "most_profit",
    "sell_excess_kwh_available",
    "force_powerwall_max_hours_old_discharge",
    "discharge_before_solar",
    "only_discharge_on_profit",
    "prioritize_discharge_hours_by_energy_cost",
    "optimize_solar_charging",
)
WHAT_IF_NUMBERS = (
    "usage_reserve",
    "min_profit_per_kwh",
    "min_total_profit",
    "min_sell_kwh",
    "cheap_price_periods",
    "cheapest_price_rise_threshold",
    "cheap_price_period_rise_threshold",
    "powerwall_max_hours_old",
)
WHAT_IF_TEXTS = ("exclude_sell_hours",)

# --------------------------------------------------------------------------- #
# What-if inputs (dashboard "What-if" view)
# --------------------------------------------------------------------------- #
# They only feed a simulation. They are not planner settings: they are not part of NUMBER_SETTINGS or
# SWITCH_SETTINGS (initial settings, backups, the planner) and changing one never triggers a planning run.
WHAT_IF_INPUT_NUMBERS: dict[str, dict[str, Any]] = {
    "what_if_history_days": {
        "min": 1,
        "max": 365,
        "step": 1,
        "mode": "box",
        "unit": "d",
        "default": 365,
    },
    "what_if_battery_size": {
        "min": 0,
        "max": 1000,
        "step": 0.1,
        "mode": "box",
        "unit": "kWh",
        "default": 20,
    },
    # the scenario's solar production in % of the measured one: 100 is not a change, 0 is no solar panels
    "what_if_solar_production": {
        "min": 0,
        "max": 1000,
        "step": 1,
        "mode": "box",
        "unit": "%",
        "default": 100,
    },
    # the comparison of more solar panels: extra production per step (% of the measured one), the price of a step (0 means not
    # entered) and the number of steps
    "what_if_solar_step": {
        "min": 1,
        "max": 900,
        "step": 1,
        "mode": "box",
        "unit": "%",
        "default": 25,
    },
    "what_if_solar_step_price": {
        "min": 0,
        "max": 1000000000,
        "step": 1,
        "mode": "box",
        "unit": "{valuta}",
        "default": 0,
    },
    "what_if_solar_step_count": {
        "min": 1,
        "max": 12,
        "step": 1,
        "mode": "box",
        "unit": None,
        "default": 4,
    },
    # the constant draw of a battery system, added to the bill of every setup with a battery. 0 means not included
    "what_if_standby_power": {
        "min": 0,
        "max": 2000,
        "step": 1,
        "mode": "box",
        "unit": "W",
        "default": 0,
    },
    # the share of the simulated gain expected in practice, only shown next to the result. 0 means not entered
    "what_if_practice_share": {
        "min": 0,
        "max": 100,
        "step": 1,
        "mode": "box",
        "unit": "%",
        "default": 0,
    },
    # a capacity interval: start, end and step (the action takes finer values than the 0.1 kWh of these entities)
    "what_if_range_start": {
        "min": 0,
        "max": 1000,
        "step": 0.1,
        "mode": "box",
        "unit": "kWh",
        "default": 0,
    },
    "what_if_range_end": {
        "min": 0,
        "max": 1000,
        "step": 0.1,
        "mode": "box",
        "unit": "kWh",
        "default": 30,
    },
    "what_if_range_step": {
        "min": 0.1,
        "max": 1000,
        "step": 0.1,
        "mode": "box",
        "unit": "kWh",
        "default": 5,
    },
    # the module comparison
    "what_if_module_capacity": {
        "min": 0.1,
        "max": 1000,
        "step": 0.1,
        "mode": "box",
        "unit": "kWh",
        "default": 5,
    },
    "what_if_module_price": {
        "min": 0,
        "max": 1000000000,
        "step": 1,
        "mode": "box",
        "unit": "{valuta}",
        "default": 0,
    },
    # optional: 0 means not entered (the current battery is priced like the modules), never that it was free
    "what_if_current_battery_cost": {
        "min": 0,
        "max": 1000000000,
        "step": 1,
        "mode": "box",
        "unit": "{valuta}",
        "default": 0,
    },
    "what_if_module_count": {
        "min": 1,
        "max": 12,
        "step": 1,
        "mode": "box",
        "unit": None,
        "default": 5,
    },
}
# the optional groups of the form (a capacity interval, the module comparison and more solar panels), and whether the
# battery sizes are simulated without solar panels too (about twice the time)
WHAT_IF_INPUT_SWITCHES: dict[str, dict[str, Any]] = {
    "what_if_range": {"default": False},
    "what_if_modules": {"default": False},
    "what_if_solar_steps": {"default": False},
    "what_if_without_solar": {"default": False},
}
# the inputs that need a solar production sensor: without one they are not on the dashboard and not used
WHAT_IF_SOLAR_INPUTS = (
    "number.battmind_what_if_solar_production", "switch.battmind_what_if_without_solar", "switch.battmind_what_if_solar_steps",
    "number.battmind_what_if_solar_step", "number.battmind_what_if_solar_step_price", "number.battmind_what_if_solar_step_count",
)
# A scenario value that stays "current" (no override) until the user chooses one. The scenario rules and settings are
# overrides: only a changed value is sent to the simulation, Current always uses the live settings.
WHAT_IF_OVERRIDE_CURRENT = "current"
WHAT_IF_RULE_OPTIONS = (WHAT_IF_OVERRIDE_CURRENT, "on", "off")
WHAT_IF_RULE_SELECTS: dict[str, str] = {
    f"what_if_{key}": key for key in WHAT_IF_SWITCHES
}
# unknown (no override) until a value is entered; the button reset_what_if_settings clears them again
WHAT_IF_OVERRIDE_NUMBERS: dict[str, str] = {
    f"what_if_{key}": key for key in WHAT_IF_NUMBERS
}
WHAT_IF_OVERRIDE_TEXTS: dict[str, str] = {
    f"what_if_{key}": key for key in WHAT_IF_TEXTS
}
# the entities of the what-if inputs that are not overrides (their state is always a value)
WHAT_IF_INPUT_KEYS = (*WHAT_IF_INPUT_NUMBERS, *WHAT_IF_INPUT_SWITCHES)
# the switch that runs (on) and stops (off) a simulation, and the button that clears the scenario
WHAT_IF_RUN_SWITCH = "what_if_run"
# the test of the user's automation: the switch that runs it and the status of the last run
AUTOMATION_TEST_RUN_SWITCH = "automation_test_run"
AUTOMATION_TEST_STATUSES = ("idle", "running", "done", "stopped", "failed")
WHAT_IF_BUTTON_KEYS = ("reset_what_if_settings",)
# binary sensors: which parts the last what-if result has (the dashboard shows only the parts that exist)
WHAT_IF_FLAGS = {
    "what_if_has_months": "months",
    "what_if_has_range": "range",
    "what_if_has_modules": "module",
    "what_if_has_solar": "solar",
}
# the state of the what_if_status sensor
WHAT_IF_STATUSES = ("idle", "running", "stopping", "stopped", "failed")

# Storm warning (options storm_warning_entity_id and storm_gust_entity_id): the status sensor only exists while one of them is set and
# the number (a warning without an end) while the first one is, so they are not in SENSOR_KEYS and NUMBER_SETTINGS (every entity of those is always made)
STORM_SENSOR_KEY = "storm_warning"
STORM_NUMBER_KEY = "storm_cover_hours"
# hours a warning without an end time covers, counted from its start (engine/storm.py STORM_DEFAULT_HOURS)
STORM_NUMBER: dict[str, Any] = {
    "min": 1,
    "max": 72,
    "step": 1,
    "mode": "box",
    "unit": "h",
    "default": 12,
}
# the state of the status sensor (engine/storm.py STATUS_*)
STORM_STATUSES = (
    "no_warning",
    "entity_unavailable",
    "below_level",
    "other_type",
    "no_start",
    "unreadable",
    "expired",
    "invalid",
    "later",
    "coming",
    "active",
    "no_gusts",
    "forecast_unavailable",
)

# Extra consumption for a period (engine/extra_consumption.py): the house will use more than its forecast, e.g. a sauna or guests.
# One period at a time, like a trip in Cable Juice Planner. Either a constant extra power (kW) or a share of the forecast (%):
# setting one clears the other. A value without a start starts now, a start without an end ends at the next midnight. The
# coordinator clears every field once the end has passed, or with the button. Not NUMBER_SETTINGS: the values are for one
# period, never a backup's or the what-if's setting; changing one replans like any setting.
EXTRA_CONSUMPTION_NUMBERS: dict[str, dict[str, Any]] = {
    "extra_consumption_kw": {
        "min": 0.0,
        "max": 100.0,
        "step": 0.1,
        "mode": "box",
        "unit": "kW",
        "default": 0.0,
    },
    "extra_consumption_percent": {
        "min": 0.0,
        "max": 1000.0,
        "step": 1.0,
        "mode": "box",
        "unit": "%",
        "default": 0.0,
    },
}
EXTRA_CONSUMPTION_DATETIMES = ("extra_consumption_start", "extra_consumption_end")
EXTRA_CONSUMPTION_KEYS = (*EXTRA_CONSUMPTION_NUMBERS, *EXTRA_CONSUMPTION_DATETIMES)
EXTRA_CONSUMPTION_RESET = "extra_consumption_reset"
# the sensor with the status of the period and the table of its hours (engine/extra_consumption.py extra_consumption_publish)
EXTRA_CONSUMPTION_SENSOR_KEY = "extra_consumption"
EXTRA_CONSUMPTION_STATUSES = ("none", "planned", "active")

# Output sensors (icons in icons.json)
SENSOR_KEYS = (
    "current_charging_rule",
    "powerwall_action",
    "overview",
    "charging_history",
    "emoji_description",
    "battery_level_needed",
    "kwh_charged_by_solar",
    "analysis",
    # when the battery last reached its max. level (full charge), stored in the analysis database
    "last_full_charge",
    # what the electricity is expected to cost this month (engine/analysis/month_bill.py)
    "month_bill",
)
MONTH_BILL_SENSOR_KEY = "month_bill"

# sensor: start an appliance now or wait (engine/appliance_advice.py)
APPLIANCE_ADVICE_KEY = "appliance_advice"
APPLIANCE_ADVICE_STATES = ("start_now", "wait", "no_advice")

# The values for the user's other consumers (engine/live_values.py), and the fixed amount of the month's bill. They are not part of the plan: their settings are left out of
# plan_inputs_hash, and the entities enforce how long a value counts themselves (a job that fails never leaves an old value)
LIVE_SETTINGS = (
    APPLIANCE_HOURS_KEY,
    APPLIANCE_KWH_KEY,
    APPLIANCE_WITHIN_KEY,
    "price_hours_per_day",
    "surplus_battery_first",
    "export_stop_enabled",
    "export_stop_threshold",
    MONTH_FIXED_COST_KEY,
)
# binary sensors: on in the x cheapest / dearest hours of the day, from real prices only
PRICE_HOURS_KEYS = ("cheap_now", "expensive_now")
# sensors: the price of the power the house uses now, and the solar surplus a flexible consumer can take (kW)
LIVE_SENSOR_KEYS = ("price_now", "flexible_surplus")
# binary sensor: on while the export should be stopped (the real sell price is below the threshold), engine/export_stop.py
EXPORT_STOP_KEY = "export_stop"
# the binary sensor with everything that needs the user's attention (management/problems.py)
PROBLEM_KEY = "problem"
