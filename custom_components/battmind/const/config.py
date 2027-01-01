from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from ..utils.helpers import get_dict_value_with_path, set_dict_value_with_path
from ..utils.storm_gusts import GUST_DEFAULT_LIMIT

# Sidebar icon of the generated dashboard: "<set>:<name>", e.g. mdi:home-battery
DEFAULT_DASHBOARD_ICON = "mdi:home-battery"
DASHBOARD_ICON_RE = re.compile(r"^[a-z0-9_-]+:[a-z0-9_-]+$")


def dashboard_icon(value: Any) -> str:
    """The sidebar icon to use: value when it is a valid icon name, otherwise the default."""
    icon = value.strip() if isinstance(value, str) else ""
    return icon if DASHBOARD_ICON_RE.match(icon) else DEFAULT_DASHBOARD_ICON


# Same nested layout as <prefix>_config.yaml in the PyScript version, so the ported
# algorithm reads CONFIG["solar"]["powerwall_battery_size"] etc. unchanged. Values that
# the dashboard changes at runtime are entities (see the *_SETTINGS dicts below).
DEFAULT_CONFIG: dict[str, Any] = {
    "cron_interval": 5,
    "database": {
        # 8 weeks: the consumption forecast reads the same weekday's rows of an hour once there are enough (utils/consumption_history.py)
        "power_values_db_data_to_save": 56,
        "solar_available_db_data_to_save": 10,
        "kwh_avg_prices_db_data_to_save": 15,
        "charging_history_db_data_to_save": 12,
    },
    "enable_diagnostic_file_log": False,
    # number of days (incl. today) the charging plan covers
    "days_to_predict": 7,
    # show the generated BattMind dashboard in the sidebar
    "dashboard": True,
    # sidebar icon of the dashboard (mdi:... or another icon set known to the frontend)
    "dashboard_icon": DEFAULT_DASHBOARD_ICON,
    "forecast": {
        "entity_ids": {
            "hourly_service_entity_id": "",
            "daily_service_entity_id": "",
        }
    },
    "home": {
        "entity_ids": {
            "power_consumption_entity_id": "",
            "powerwall_watt_flow_entity_id": "",
            "powerwall_battery_level_entity_id": "",
            "battery_temperature_entity_id": "",
            "ignore_consumption_from_entity_ids": [],
            # a storm warning (MeteoAlarm's binary sensor): the battery is kept charged for it. "" = off, and then the
            # function, its sensor and its number are not made (engine/storm.py)
            "storm_warning_entity_id": "",
            # a weather entity whose hourly forecast has wind gusts: gusts at or above storm_gust_limit are a storm too, alone or next
            # to the warning. "" = off (utils/storm_gusts.py)
            "storm_gust_entity_id": "",
        },
        # the lowest MeteoAlarm awareness level that counts as a storm: 2 yellow, 3 orange, 4 red
        "storm_min_level": 3,
        # always in m/s, whatever unit the weather entity has (the page shows it in the entity's own)
        "storm_gust_limit": GUST_DEFAULT_LIMIT,
        "power_consumption_entity_id_include_powerwall_charging": False,
        "power_consumption_entity_id_include_powerwall_discharging": False,
        "invert_powerwall_watt_flow_entity_id": False,
        # also leave out the power of the chargers of Cable Juice Planner (found at start, see utils/cjp.py)
        "ignore_cjp_chargers": True,
        # the chargers added by it (set by the coordinator, not an option)
        "auto_ignored_entity_ids": [],
        # all the chargers of Cable Juice Planner, also when they are not added automatically (set by the coordinator, not an option):
        # the only ignored sensors that are checked for a hung reading (engine/energy/energy.py)
        "charger_entity_ids": [],
        # the chargers that are on their own meter (not in the house consumption): read for the hindsight score only (set by the coordinator)
        "own_meter_charger_entity_ids": [],
        # battery actions the inverter can't run (CONTROLLABLE_ACTIONS); their rules are off
        "unsupported_actions": [],
    },
    "language": "da",
    # push notifications (management/notifier.py): the notify services and notify entities the user chose ("notify.<name>"), none =
    # nothing is sent; what is sent: problems, a storm, what was learned, and a daily summary of tomorrow's plan from this hour
    "notify_list": [],
    "notify_problems": True,
    "notify_storm": True,
    "notify_learning": True,
    "notify_summary": True,
    "notify_summary_hour": 20,
    # one live notification (iPhone Live Activity / Android Live Update) for the grid charging or the sale going on; on by default (user
    # decision). Only the mobile_app_* services of notify_list get it
    "notify_live_status": True,
    "prices": {
        "entity_ids": {
            "energidataservice_buy_entity_id": "",
            "energidataservice_sell_entity_id": "",
            "energypriceforecast_buy_entity_id": "",
            "energypriceforecast_sell_entity_id": "",
            "spotforecast_buy_entity_id": "",
            "elprognos_buy_entity_id": "",
            "wattcast_buy_entity_id": "",
            "wattcast_forecast_entity_id": "",
            "epexspot_buy_entity_id": "",
            "epexspot_sell_entity_id": "",
            "gespot_buy_entity_id": "",
            "octopus_buy_entity_id": "",
            "octopus_buy_next_day_entity_id": "",
            "octopus_sell_entity_id": "",
            "octopus_sell_next_day_entity_id": "",
            "nordpool_buy_entity_id": "",
            "nordpool_sell_entity_id": "",
            "stromligning_buy_current_price": "",
            "stromligning_buy_tomorrow_available": "",
            "stromligning_buy_forecasts": "",
            "stromligning_sell_current_price": "",
            "stromligning_sell_tomorrow_available": "",
            "stromligning_sell_forecasts": "",
            "stromligning_sell_distribution": "",
            "stromligning_sell_electricity_tax": "",
            "stromligning_sell_nettariff": "",
            "stromligning_sell_systemtariff": "",
            "stromligning_sell_surcharge": "",
        },
        "refund": 0.0,
        "sell_fee": 0.03,
        # the VAT (%) and the surcharge per kWh (grid fee, taxes, margin) added to the wholesale price of the spot forecast providers:
        # none by default, a buy price without them would be too low, so they must be set
        "spot_vat": None,
        "spot_surcharge": None,
        "country": "DK",  # ISO 3166-1 alpha-2: the country of the prices (the country page of the flow and General); Denmark for entries from before it
        # not a page of the flow: set when the entry is made from the unit of the price sensors (const/base.py price_scale)
        "price_scale": 1.0,
    },
    "solar": {
        "entity_ids": {
            "production_entity_id": "",
            "forecast_entity_id": "",
        },
        # fixed sell price for solar surplus, -1 = use the hourly sell price
        "production_price": -1.0,
        # the inverter limits the export (zero export or a cap) and can cut the sun: the solar forecast correction then leaves
        # out the hours in which that may have happened (utils/solar_correction.py)
        "export_limited": False,
        "powerwall_battery_size": 10.0,
        "inverter_discharging_power_limit": 5000.0,
        "powerwall_charging_power_limit": 5000.0,
        "powerwall_discharging_power": 5000.0,
        "powerwall_battery_level_min": 5.0,
        "powerwall_battery_level_max": 100.0,
        "battery_temperature_min": 0.0,
        "battery_temperature_max": 50.0,
        "powerwall_charge_discharge_loss": 0.1,
        "use_charge_discharge_loss_from_history": True,
        "battery_charging_efficiency_curve": {},
        "battery_discharging_efficiency_curve": {},
        "powerwall_wear_cost_per_kwh": 0.1,
    },
    # this battery behind the main fuse (utils/grid_limit.py, coordinator/grid_limit.py). The fuse, the margin, the voltage
    # and the phase sensors are the site entry's (const/site.py), shared by every battery; without a site that protects the
    # fuse the sensor grid_charge_limit shows the charge power
    "grid": {
        # the grid phases the battery charges on: three (the same current on each) or one of l1, l2, l3
        "battery_phases": "three",
        # the least power worth charging from the grid with (W): below it the limit is 0 and the automation does not charge
        "min_power": 500.0,
    },
}

# Config flow option key -> path in DEFAULT_CONFIG
OPTION_PATHS: dict[str, str] = {
    # general
    "language": "language",
    "notify_list": "notify_list",
    "notify_problems": "notify_problems",
    "notify_storm": "notify_storm",
    "notify_learning": "notify_learning",
    "notify_summary": "notify_summary",
    "notify_summary_hour": "notify_summary_hour",
    "notify_live_status": "notify_live_status",
    # battery / home
    "powerwall_battery_level_entity_id": "home.entity_ids.powerwall_battery_level_entity_id",
    "powerwall_watt_flow_entity_id": "home.entity_ids.powerwall_watt_flow_entity_id",
    "battery_temperature_entity_id": "home.entity_ids.battery_temperature_entity_id",
    "invert_powerwall_watt_flow_entity_id": "home.invert_powerwall_watt_flow_entity_id",
    "power_consumption_entity_id": "home.entity_ids.power_consumption_entity_id",
    "power_consumption_entity_id_include_powerwall_charging": "home.power_consumption_entity_id_include_powerwall_charging",
    "power_consumption_entity_id_include_powerwall_discharging": "home.power_consumption_entity_id_include_powerwall_discharging",
    "ignore_consumption_from_entity_ids": "home.entity_ids.ignore_consumption_from_entity_ids",
    "ignore_cjp_chargers": "home.ignore_cjp_chargers",
    "powerwall_battery_size": "solar.powerwall_battery_size",
    "powerwall_battery_level_min": "solar.powerwall_battery_level_min",
    "powerwall_battery_level_max": "solar.powerwall_battery_level_max",
    "battery_temperature_min": "solar.battery_temperature_min",
    "battery_temperature_max": "solar.battery_temperature_max",
    "powerwall_charging_power_limit": "solar.powerwall_charging_power_limit",
    "powerwall_discharging_power": "solar.powerwall_discharging_power",
    "powerwall_charge_discharge_loss": "solar.powerwall_charge_discharge_loss",
    "use_charge_discharge_loss_from_history": "solar.use_charge_discharge_loss_from_history",
    "battery_charging_efficiency_curve": "solar.battery_charging_efficiency_curve",
    "battery_discharging_efficiency_curve": "solar.battery_discharging_efficiency_curve",
    "powerwall_wear_cost_per_kwh": "solar.powerwall_wear_cost_per_kwh",
    "unsupported_actions": "home.unsupported_actions",
    "storm_warning_entity_id": "home.entity_ids.storm_warning_entity_id",
    "storm_min_level": "home.storm_min_level",
    "storm_gust_entity_id": "home.entity_ids.storm_gust_entity_id",
    "storm_gust_limit": "home.storm_gust_limit",
    # this battery behind the main fuse (the fuse itself is the site entry's)
    "grid_battery_phases": "grid.battery_phases",
    "grid_min_power": "grid.min_power",
    # prices
    "energidataservice_buy_entity_id": "prices.entity_ids.energidataservice_buy_entity_id",
    "energidataservice_sell_entity_id": "prices.entity_ids.energidataservice_sell_entity_id",
    "energypriceforecast_buy_entity_id": "prices.entity_ids.energypriceforecast_buy_entity_id",
    "energypriceforecast_sell_entity_id": "prices.entity_ids.energypriceforecast_sell_entity_id",
    "spotforecast_buy_entity_id": "prices.entity_ids.spotforecast_buy_entity_id",
    "elprognos_buy_entity_id": "prices.entity_ids.elprognos_buy_entity_id",
    "wattcast_buy_entity_id": "prices.entity_ids.wattcast_buy_entity_id",
    "wattcast_forecast_entity_id": "prices.entity_ids.wattcast_forecast_entity_id",
    "epexspot_buy_entity_id": "prices.entity_ids.epexspot_buy_entity_id",
    "epexspot_sell_entity_id": "prices.entity_ids.epexspot_sell_entity_id",
    "gespot_buy_entity_id": "prices.entity_ids.gespot_buy_entity_id",
    "octopus_buy_entity_id": "prices.entity_ids.octopus_buy_entity_id",
    "octopus_buy_next_day_entity_id": "prices.entity_ids.octopus_buy_next_day_entity_id",
    "octopus_sell_entity_id": "prices.entity_ids.octopus_sell_entity_id",
    "octopus_sell_next_day_entity_id": "prices.entity_ids.octopus_sell_next_day_entity_id",
    "nordpool_buy_entity_id": "prices.entity_ids.nordpool_buy_entity_id",
    "nordpool_sell_entity_id": "prices.entity_ids.nordpool_sell_entity_id",
    "stromligning_buy_current_price": "prices.entity_ids.stromligning_buy_current_price",
    "stromligning_buy_tomorrow_available": "prices.entity_ids.stromligning_buy_tomorrow_available",
    "stromligning_buy_forecasts": "prices.entity_ids.stromligning_buy_forecasts",
    "stromligning_sell_current_price": "prices.entity_ids.stromligning_sell_current_price",
    "stromligning_sell_tomorrow_available": "prices.entity_ids.stromligning_sell_tomorrow_available",
    "stromligning_sell_forecasts": "prices.entity_ids.stromligning_sell_forecasts",
    "stromligning_sell_distribution": "prices.entity_ids.stromligning_sell_distribution",
    "stromligning_sell_electricity_tax": "prices.entity_ids.stromligning_sell_electricity_tax",
    "stromligning_sell_nettariff": "prices.entity_ids.stromligning_sell_nettariff",
    "stromligning_sell_systemtariff": "prices.entity_ids.stromligning_sell_systemtariff",
    "stromligning_sell_surcharge": "prices.entity_ids.stromligning_sell_surcharge",
    "refund": "prices.refund",
    "spot_vat": "prices.spot_vat",
    "spot_surcharge": "prices.spot_surcharge",
    "sell_fee": "prices.sell_fee",
    "price_country": "prices.country",
    "price_scale": "prices.price_scale",
    # solar / forecast
    "production_entity_id": "solar.entity_ids.production_entity_id",
    "forecast_entity_id": "solar.entity_ids.forecast_entity_id",
    "inverter_discharging_power_limit": "solar.inverter_discharging_power_limit",
    "production_price": "solar.production_price",
    "solar_export_limited": "solar.export_limited",
    "hourly_service_entity_id": "forecast.entity_ids.hourly_service_entity_id",
    "daily_service_entity_id": "forecast.entity_ids.daily_service_entity_id",
    # advanced
    "cron_interval": "cron_interval",
    "power_values_db_data_to_save": "database.power_values_db_data_to_save",
    "solar_available_db_data_to_save": "database.solar_available_db_data_to_save",
    "kwh_avg_prices_db_data_to_save": "database.kwh_avg_prices_db_data_to_save",
    "charging_history_db_data_to_save": "database.charging_history_db_data_to_save",
    "enable_diagnostic_file_log": "enable_diagnostic_file_log",
    "days_to_predict": "days_to_predict",
    "dashboard": "dashboard",
    "dashboard_icon": "dashboard_icon",
}

# Config/options flow pages: step id -> option keys shown on that page
FLOW_STEPS: dict[str, list[str]] = {
    "general": ["language", "price_country", "dashboard_icon"],
    "battery_entities": [
        "powerwall_battery_level_entity_id",
        "powerwall_watt_flow_entity_id",
        "battery_temperature_entity_id",
    ],
    "battery_specs": [
        "powerwall_battery_size",
        "powerwall_battery_level_min",
        "powerwall_battery_level_max",
        "battery_temperature_min",
        "battery_temperature_max",
        "powerwall_charging_power_limit",
        "powerwall_discharging_power",
        "powerwall_charge_discharge_loss",
        "use_charge_discharge_loss_from_history",
        "battery_charging_efficiency_curve",
        "battery_discharging_efficiency_curve",
    ],
    "battery_actions": ["unsupported_actions"],
    # the battery behind the main fuse (the fuse, the margin and the phase sensors are on the site entry)
    "grid_fuse": ["grid_battery_phases", "grid_min_power"],
    "consumption": [
        "power_consumption_entity_id",
        "ignore_consumption_from_entity_ids",
        "ignore_cjp_chargers",
    ],
    # suggested from the recorder after the battery and the consumption sensors were chosen (flow/detection.py)
    "detection_review": [
        "invert_powerwall_watt_flow_entity_id",
        "power_consumption_entity_id_include_powerwall_charging",
        "power_consumption_entity_id_include_powerwall_discharging",
    ],
    "prices_energidataservice": [
        "energidataservice_buy_entity_id",
        "energidataservice_sell_entity_id",
    ],
    "prices_energypriceforecast": [
        "energypriceforecast_buy_entity_id",
        "energypriceforecast_sell_entity_id",
    ],
    "prices_spotforecast": ["spotforecast_buy_entity_id"],
    "prices_elprognos": ["elprognos_buy_entity_id"],
    "prices_wattcast": ["wattcast_buy_entity_id", "wattcast_forecast_entity_id"],
    "prices_epexspot": ["epexspot_buy_entity_id", "epexspot_sell_entity_id"],
    "prices_gespot": ["gespot_buy_entity_id"],
    "prices_octopus": ["octopus_buy_entity_id", "octopus_buy_next_day_entity_id", "octopus_sell_entity_id", "octopus_sell_next_day_entity_id"],
    "prices_nordpool": ["nordpool_buy_entity_id", "nordpool_sell_entity_id"],
    "prices_stromligning": [
        "stromligning_buy_current_price",
        "stromligning_buy_tomorrow_available",
        "stromligning_buy_forecasts",
        "stromligning_sell_current_price",
        "stromligning_sell_tomorrow_available",
        "stromligning_sell_forecasts",
    ],
    "prices_stromligning_tariffs": [
        "stromligning_sell_distribution",
        "stromligning_sell_electricity_tax",
        "stromligning_sell_nettariff",
        "stromligning_sell_systemtariff",
        "stromligning_sell_surcharge",
    ],
    # the wear cost is an amount in the price currency: on the page after the price pages, where it is known
    "price_fees": ["refund", "sell_fee", "powerwall_wear_cost_per_kwh"],
    "solar": [
        "production_entity_id",
        "inverter_discharging_power_limit",
        "production_price",
        "solar_export_limited",
        "forecast_entity_id",
    ],
    "weather": ["hourly_service_entity_id", "daily_service_entity_id"],
    "storm": ["storm_warning_entity_id", "storm_min_level", "storm_gust_entity_id"],
    # only with a weather entity chosen on the page before: the limit is shown in its unit
    "storm_gusts": ["storm_gust_limit"],
    "notifications": ["notify_list", "notify_problems", "notify_storm", "notify_learning", "notify_summary", "notify_summary_hour", "notify_live_status"],
    "advanced": [
        "days_to_predict",
        "cron_interval",
        "dashboard",
        "enable_diagnostic_file_log",
    ],
    "database": [
        "power_values_db_data_to_save",
        "solar_available_db_data_to_save",
        "kwh_avg_prices_db_data_to_save",
        "charging_history_db_data_to_save",
    ],
}

# Price provider -> option keys belonging to it (cleared when the provider is deselected)
PRICE_PROVIDER_KEYS: dict[str, list[str]] = {
    "energidataservice": FLOW_STEPS["prices_energidataservice"],
    "energypriceforecast": FLOW_STEPS["prices_energypriceforecast"],
    "spotforecast": FLOW_STEPS["prices_spotforecast"],
    "elprognos": FLOW_STEPS["prices_elprognos"],
    "wattcast": FLOW_STEPS["prices_wattcast"],
    "epexspot": FLOW_STEPS["prices_epexspot"],
    "gespot": FLOW_STEPS["prices_gespot"],
    "octopus": FLOW_STEPS["prices_octopus"],
    "nordpool": FLOW_STEPS["prices_nordpool"],
    "stromligning": FLOW_STEPS["prices_stromligning"]
    + FLOW_STEPS["prices_stromligning_tariffs"],
}

# Options flow menu -> pages walked through in order
OPTIONS_MENU: dict[str, list[str]] = {
    "general": ["general"],
    "battery": ["battery_entities", "battery_specs", "battery_actions", "detection_review"],
    # the battery behind the main fuse (also a page of the first setup)
    "grid_fuse": ["grid_fuse"],
    "consumption": ["consumption", "detection_review"],
    "prices": [
        "price_provider",
        "prices_energidataservice",
        "prices_energypriceforecast",
        "prices_spotforecast",
        "prices_elprognos",
        "prices_wattcast",
        "prices_epexspot",
        "prices_gespot",
        "prices_octopus",
        "prices_nordpool",
        "prices_stromligning",
        "prices_stromligning_tariffs",
        "price_fees",
    ],
    "solar": ["solar_forecast_source", "solar", "weather", "storm", "storm_gusts"],
    "notifications": ["notifications"],
    "advanced": ["advanced", "database"],
}

# Option keys holding a single entity id ("" when not configured)
ENTITY_OPTION_KEYS = {
    key for key, path in OPTION_PATHS.items() if ".entity_ids." in path
} - {"ignore_consumption_from_entity_ids"}


def default_options() -> dict[str, Any]:
    """Flat option dict with the default value for every config flow key."""
    return {
        key: deepcopy(get_dict_value_with_path(DEFAULT_CONFIG, path))
        for key, path in OPTION_PATHS.items()
    }


# Options that no longer exist; old backups and stored options may still hold them
REMOVED_OPTION_KEYS = ("testing_mode",)


def strip_removed_options(options: dict[str, Any]) -> dict[str, Any]:
    """The options without the keys of removed settings (they are never read, so they would only linger)."""
    return {key: value for key, value in options.items() if key not in REMOVED_OPTION_KEYS}


# The version of the stored options (config entry minor version, and "options_version" of a backup). 2: the consumption
# history default became 56 days (the forecast reads the same weekday); a stored 15 was the old default and becomes 56 (user
# decision: a 15 chosen on purpose cannot be told from it). An option set after the upgrade is never changed.
OPTIONS_VERSION = 2
OLD_POWER_VALUES_DAYS = 15


def upgrade_options(options: dict[str, Any], version: int) -> dict[str, Any]:
    """Options stored by an older version (version: the options version they were stored with) made current."""
    options = dict(options)
    key = "power_values_db_data_to_save"
    if version < 2 and options.get(key) == OLD_POWER_VALUES_DAYS:
        options[key] = DEFAULT_CONFIG["database"][key]
    return options


def build_config(options: dict[str, Any]) -> dict[str, Any]:
    """Build the nested CONFIG dict from flat config entry options."""
    config = deepcopy(DEFAULT_CONFIG)
    for key, path in OPTION_PATHS.items():
        if key in options and options[key] is not None:
            set_dict_value_with_path(config, path, deepcopy(options[key]))
    return config
