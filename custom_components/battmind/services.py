"""The BattMind services: their schemas and handlers, and the notification of a what-if simulation."""
from __future__ import annotations

import asyncio
import logging

import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_HOLD_MAX_MINUTES,
    DOMAIN,
    SERVICE_CHOOSE_HOURS,
    SERVICE_DEBUG_INFO,
    SERVICE_ENFORCE_PLANNING,
    SERVICE_HOLD_BATTERY,
    SERVICE_EXPORT_DEBUG,
    SERVICE_EXPORT_DATA,
    SERVICE_EXPORT_HISTORY,
    SERVICE_IMPORT_DATA,
    SERVICE_IMPORT_HISTORY,
    SERVICE_RECALC_HISTORY_TODAY,
    SERVICE_CHEAPEST_START,
    SERVICE_WHAT_IF,
    WHAT_IF_SWITCHES,
    is_battery_entry,
)
from .llm_tools import MAX_RUN_HOURS, MAX_RUN_KWH, MAX_WITHIN_HOURS, MIN_RUN_KWH, async_cheapest_start_answer, cheapest_start_request
from .management.backup import BACKUP_DIR, async_export, async_import
from .coordinator import BattMindCoordinator
from .coordinator.grid_hours import MAX_HOURS
from .management.debug_export import DEBUG_DIR, DebugDownloadView, async_export_debug, async_notify_debug, install_log_buffer
from .management.history_files import (
    HISTORY_DIR,
    HistoryDownloadView,
    async_export_history,
    async_import_history,
    notify_import,
)
from .management.what_if_request import (
    WHAT_IF_SCHEMA,
    what_if_module_options as _what_if_module_options,
    what_if_range_values as _what_if_range_values,
    what_if_solar_options as _what_if_solar_options,
)
from .engine.whatif.replay import WhatIfCancelled
from .utils.grid_hours import CHOICES

_LOGGER = logging.getLogger(__name__)

_WHAT_IF_SETTINGS = (
    ("battery_size", "battery_size", "kWh"),
    ("solar_production", "solar_production", "%"),
    ("minimum_level", "minimum_level", "%"),
    ("maximum_level", "maximum_level", "%"),
    ("starting_level", "starting_level", "%"),
    ("max_charging_power", "max_charging_power", "W"),
    ("max_discharging_power", "max_discharging_power", "W"),
    ("round_trip_loss", "round_trip_loss", "%"),
    ("wear_cost_per_kwh", "wear_cost_per_kwh", "{valuta}/kWh"),
    ("usage_reserve", "usage_reserve", "%"),
    ("min_profit_per_kwh", "min_profit_per_kwh", "{valuta}/kWh"),
    ("min_total_profit", "min_total_profit", "{valuta}"),
    ("min_sell_kwh", "min_sell_kwh", "kWh"),
    ("cheap_price_periods", "cheap_price_periods", ""),
    ("cheapest_price_rise_threshold", "cheapest_price_rise_threshold", "{valuta}/kWh"),
    ("cheap_price_period_rise_threshold", "cheap_price_period_rise_threshold", "{valuta}/kWh"),
    ("powerwall_max_hours_old", "powerwall_max_hours_old", "h"),
)
# switches without a charging_type description (labelled with ui.what_if.<key>)
_WHAT_IF_SETTING_SWITCHES = (
    "optimizer_control",
    "use_midnight_battery_level",
    "solar_charging",
    "enhance_battery_efficiency",
    "cheapest_hour_fill_up",
)


def _format_what_if_number(value: float, decimals: int | None = None) -> str:
    formatted = f"{value:.{decimals}f}" if decimals is not None else f"{value:g}"
    return formatted.replace(".", ",")


_WHAT_IF_METRICS = (
    ("house_kwh", "house_kwh", "kWh", False),
    ("house_cost", "house_cost", "{valuta}", False),
    ("battery_kwh", "battery_kwh", "kWh", False),
    ("battery_cost", "battery_cost", "{valuta}", False),
    ("solar_kwh", "solar_kwh", "kWh", False),
    ("solar_income", "solar_income", "{valuta}", True),
    ("charged_solar_kwh", "charged_solar_kwh", "kWh", False),
    ("sold_kwh", "sold_kwh", "kWh", False),
    ("sold_income", "sold_income", "{valuta}", True),
    ("wear", "wear", "{valuta}", False),
    ("standby_kwh", "standby_kwh", "kWh", False),
    ("standby_cost", "standby_cost", "{valuta}", False),
    ("paid", "paid", "{valuta}", False),
    ("earned", "earned", "{valuta}", True),
    ("bill", "bill", "{valuta}", False),
)


def _what_if_notification(coordinator: BattMindCoordinator, simulation: dict, overrides: dict) -> str:
    current = simulation["current_assumptions"]
    scenario = simulation["assumptions"]
    setting_rows = []
    for key, label_key, unit in _WHAT_IF_SETTINGS:
        if key not in overrides or current[key] == scenario[key]:
            continue
        translated_unit = unit.replace("{valuta}", coordinator.t("ui.common.valuta"))
        decimals = 1 if unit == "kWh" else 2 if unit.startswith("{valuta}") else None
        setting_rows.append(
            "| **{label}** | {current} | {scenario} |".format(
                label=coordinator.t(f"ui.what_if.{label_key}"),
                current=f"{_format_what_if_number(current[key], decimals)} {translated_unit}".rstrip(),
                scenario=f"{_format_what_if_number(scenario[key], decimals)} {translated_unit}".rstrip(),
            )
        )
    if "exclude_sell_hours" in overrides and current["exclude_sell_hours"] != scenario["exclude_sell_hours"]:
        setting_rows.append(
            "| **{label}** | {current} | {scenario} |".format(
                label=coordinator.t("ui.what_if.exclude_sell_hours"),
                current=current["exclude_sell_hours"] or "-",
                scenario=scenario["exclude_sell_hours"] or "-",
            )
        )
    for key in WHAT_IF_SWITCHES:
        current_enabled = simulation["current_assumptions"]["rules"][key]
        scenario_enabled = simulation["assumptions"]["rules"][key]
        if current_enabled == scenario_enabled:
            continue
        setting_rows.append(
            "| **{label}** | {current} | {scenario} |".format(
                label=coordinator.t(
                    f"ui.what_if.{key}" if key in _WHAT_IF_SETTING_SWITCHES else f"charging_type.{key}.description"
                ),
                current=coordinator.t("ui.what_if.enabled" if current_enabled else "ui.what_if.disabled"),
                scenario=coordinator.t("ui.what_if.enabled" if scenario_enabled else "ui.what_if.disabled"),
            )
        )

    currency = coordinator.t("ui.common.valuta")
    current_summary = simulation["current"]["with"]
    scenario_summary = simulation["scenario"]["with"]
    metric_rows = []
    for key, label_key, unit, income in _WHAT_IF_METRICS:
        if key.startswith("standby") and not simulation.get("standby"):
            continue
        current_value = current_summary[key] if key in current_summary else simulation["current"][key]
        scenario_value = scenario_summary[key] if key in scenario_summary else simulation["scenario"][key]
        if income:
            # 0.0 - value: no income is shown as 0,00 and not -0,00
            current_value = 0.0 - current_value
            scenario_value = 0.0 - scenario_value
        translated_unit = currency if unit == "{valuta}" else unit
        metric_rows.append(
            "| **{label}** | {current} | {scenario} | {unit} |".format(
                label=coordinator.t(f"ui.what_if.{label_key}"),
                current=_format_what_if_number(current_value, 1 if unit == "kWh" else 2),
                scenario=_format_what_if_number(scenario_value, 1 if unit == "kWh" else 2),
                unit=translated_unit,
            )
        )

    period = coordinator.t(
        "ui.what_if.period",
        days=simulation["period"]["days"],
        hours=simulation["period"]["hours"],
    )
    price_provider = simulation.get("price_provider")
    price_provider_hours = simulation.get("price_provider_hours") or {}
    if len(price_provider_hours) > 1:
        price_provider = ", ".join(
            coordinator.t("ui.what_if.price_provider_hours", provider=name, hours=hours)
            for name, hours in price_provider_hours.items()
        )
    tariff_estimated_hours = simulation.get("tariff_estimated_hours", 0)
    tariff_unavailable_hours = simulation.get("tariff_unavailable_hours", 0)
    control_mode = coordinator.t(
        "ui.what_if.control_mode",
        mode=coordinator.t(
            "ui.what_if.optimizer_mode"
            if simulation["current_assumptions"]["control_mode"] == "optimizer"
            else "ui.what_if.rules_mode"
        ),
    )
    heading = (
        f"| | **{coordinator.t('ui.what_if.current')}** "
        f"| **{coordinator.t('ui.what_if.scenario')}** |"
    )
    result_heading = (
        f"| | **{coordinator.t('ui.what_if.current')}** "
        f"| **{coordinator.t('ui.what_if.scenario')}** "
        "| |"
    )
    lines = [period]
    coverage = simulation.get("coverage")
    if coverage:
        lines.append(
            coordinator.t(
                "ui.what_if.missing_data",
                missing=_format_what_if_number(coverage["missing_hours"] / 24.0, 1),
                requested=coverage["requested_days"],
            )
        )
        if coverage.get("limited_by"):
            lines.append(
                coordinator.t(
                    "ui.what_if.limited_by",
                    entity=coverage["limited_by"]["entity_id"],
                    date=coverage["limited_by"]["first"][:10],
                )
            )
        if coverage.get("gap_hours"):
            lines.append(coordinator.t("ui.what_if.gap_hours", hours=coverage["gap_hours"]))
    if price_provider:
        lines.append(coordinator.t("ui.what_if.price_provider", provider=price_provider))
    if tariff_estimated_hours:
        lines.append(coordinator.t("ui.what_if.tariff_estimated", hours=tariff_estimated_hours))
    if tariff_unavailable_hours:
        lines.append(coordinator.t("ui.what_if.tariff_unavailable", hours=tariff_unavailable_hours))
    if simulation.get("sell_cost_unknown_hours"):
        lines.append(coordinator.t("ui.what_if.sell_cost_unknown", hours=simulation["sell_cost_unknown_hours"]))
    if scenario.get("fixed_sell_price") and scenario.get("sell_history_missing_hours"):
        lines.append(coordinator.t("ui.what_if.sell_history_fixed", hours=scenario["sell_history_missing_hours"]))
    lines.extend((control_mode, ""))
    lines.extend((coordinator.t("dashboard.what_if_baseline_note"), ""))
    if setting_rows:
        lines.extend((f"**{coordinator.t('ui.what_if.changed_settings')}**", heading, "|---|---|---|", *setting_rows, ""))
    lines.extend(
        (
            f"**{coordinator.t('ui.what_if.results')}**",
            result_heading,
            "|---|---|---|---|",
            *metric_rows,
        )
    )
    profit_difference = round(simulation["difference"]["profit"], 2)
    bill_improvement = round(-simulation["difference"]["bill"], 2)
    lines.extend(
        (
            "",
            "**{label}:** {profit} {currency}".format(
                label=coordinator.t("ui.what_if.profit_difference"),
                profit=_format_what_if_number(profit_difference, 2),
                currency=currency,
            ),
        )
    )
    if bill_improvement != profit_difference:
        lines.append(
            "**{label}:** {bill} {currency}".format(
                label=coordinator.t("ui.what_if.bill_difference"),
                bill=_format_what_if_number(bill_improvement, 2),
                currency=currency,
            )
        )
    if coverage:
        lines.extend(("", *_what_if_estimate_lines(coordinator, simulation, coverage, result_heading)))
    lines.extend(("", coordinator.t("ui.what_if.note")))
    return "\n".join(lines)


def _what_if_estimate_lines(
    coordinator: BattMindCoordinator, simulation: dict, coverage: dict, heading: str
) -> list[str]:
    """The estimate of the whole requested period, kept apart from the simulated results."""
    estimate = simulation.get("estimate")
    if not estimate:
        return [coordinator.t("ui.what_if.estimate_unavailable", days=coverage["requested_days"])]
    currency = coordinator.t("ui.common.valuta")
    rows = (
        ("bill", "estimate_safe", {"days": simulation["period"]["days"]}),
        ("estimated", "estimate_missing", {"days": _format_what_if_number(estimate["estimated_hours"] / 24.0, 1)}),
        ("total", "estimate_total", {"days": estimate["days"]}),
    )
    lines = [
        f"**{coordinator.t('ui.what_if.estimate_title', days=estimate['days'])}**",
        heading,
        "|---|---|---|---|",
        *(
            "| **{label}** | {current} | {scenario} | {unit} |".format(
                label=coordinator.t(f"ui.what_if.{label_key}", **values),
                current=_format_what_if_number(estimate["current"][key], 2),
                scenario=_format_what_if_number(estimate["scenario"][key], 2),
                unit=currency,
            )
            for key, label_key, values in rows
        ),
        "",
        # like bill_difference: a lower bill in the scenario is an improvement
        "**{label}:** {bill} {currency}".format(
            label=coordinator.t("ui.what_if.estimate_difference"),
            bill=_format_what_if_number(0.0 - estimate["difference"], 2),
            currency=currency,
        ),
    ]
    if estimate["estimated_from_other_months"]:
        lines.append(
            coordinator.t(
                "ui.what_if.estimate_other_months", months=", ".join(estimate["estimated_from_other_months"])
            )
        )
    lines.append(coordinator.t("ui.what_if.estimate_note"))
    return lines


SERVICE_SCHEMA = vol.Schema({vol.Optional("config_entry_id"): cv.string})
# the same ranges as the AI tool battmind_cheapest_start (llm_tools/); the checks that need the time are done by cheapest_start_request
CHEAPEST_START_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Required("run_hours"): vol.All(vol.Coerce(float), vol.Range(min=0.25, max=MAX_RUN_HOURS)),
        vol.Optional("energy_kwh"): vol.All(vol.Coerce(float), vol.Range(min=MIN_RUN_KWH, max=MAX_RUN_KWH)),
        vol.Optional("within_hours"): vol.All(vol.Coerce(float), vol.Range(min=0.25, max=MAX_WITHIN_HOURS)),
        vol.Optional("latest_finish"): cv.string,
    }
)
# the error codes of cheapest_start_request and their translated errors (strings.json, exceptions)
CHEAPEST_START_ERRORS = {
    "invalid_run_hours": "cheapest_start_run_hours",
    "give_within_hours_or_latest_finish_not_both": "cheapest_start_both_limits",
    "invalid_within_hours": "cheapest_start_within_hours",
    "invalid_latest_finish": "cheapest_start_latest_finish",
    "invalid_energy_kwh": "cheapest_start_energy",
}
CHOOSE_HOURS_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        # without a start (only with "automatic") every choice is taken away
        vol.Optional("start"): cv.datetime,
        vol.Optional("hours", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_HOURS)),
        vol.Required("choice"): vol.In(CHOICES),
    }
)
HOLD_BATTERY_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("minutes"): vol.All(vol.Coerce(int), vol.Range(min=0, max=BATTERY_HOLD_MAX_MINUTES)),
        vol.Required("source"): vol.All(cv.string, vol.Length(min=1, max=100)),
    }
)
IMPORT_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("file"): cv.string,
        vol.Optional("restore_configuration", default=False): cv.boolean,
    }
)
IMPORT_HISTORY_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("file"): cv.string,
        vol.Optional("dry_run", default=True): cv.boolean,
        # an empty or cut value must not turn the check off
        vol.Optional("file_hash"): vol.All(cv.string, vol.Match(r"[0-9A-Fa-f]{64}\Z", msg="file_hash is not the file_hash of a dry run (64 characters)")),
    }
)


def _validation_error(err: HomeAssistantError | str) -> ServiceValidationError:
    """A translated ServiceValidationError for an error from a service action."""
    if isinstance(err, HomeAssistantError) and err.translation_domain == DOMAIN and err.translation_key:
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=err.translation_key,
            translation_placeholders=err.translation_placeholders,
        )
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key="action_failed", translation_placeholders={"error": str(err)}
    )


def _coordinators(hass: HomeAssistant, call: ServiceCall) -> list[BattMindCoordinator]:
    entry_id = call.data.get("config_entry_id")
    # the main fuse (site entry) and a flexible load have no battery to act on
    entries = [entry for entry in hass.config_entries.async_loaded_entries(DOMAIN) if is_battery_entry(entry)]
    if entry_id:
        if (named := hass.config_entries.async_get_entry(entry_id)) is not None and named.domain == DOMAIN and not is_battery_entry(named):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="not_an_entry", translation_placeholders={"entry_id": entry_id}
            )
        entries = [entry for entry in entries if entry.entry_id == entry_id]
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="entry_not_loaded", translation_placeholders={"entry_id": entry_id}
            )
    return [entry.runtime_data for entry in entries]


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the services, with the log buffer and the download views of the exports."""

    async def _debug_info(call: ServiceCall) -> ServiceResponse:
        output = {}
        for coordinator in _coordinators(hass, call):
            output[coordinator.prefix] = await coordinator.async_debug_info()
        return {"debug_info": output} if call.return_response else None

    async def _export_debug(call: ServiceCall) -> ServiceResponse:
        files = {}
        for coordinator in _coordinators(hass, call):
            name = await async_export_debug(hass, coordinator)
            await async_notify_debug(hass, coordinator, name)
            files[coordinator.prefix] = f"{DEBUG_DIR}/{name}"
        return {"files": files} if call.return_response else None

    async def _recalc_history(call: ServiceCall) -> None:
        for coordinator in _coordinators(hass, call):
            await coordinator.async_recalc_charging_history_today()

    async def _enforce_planning(call: ServiceCall) -> None:
        for coordinator in _coordinators(hass, call):
            coordinator.async_request_charge(force=True)

    async def _hold_battery(call: ServiceCall) -> ServiceResponse:
        # config_entry_id is required: _coordinators() gives exactly that entry or raises a translated error
        coordinator = _coordinators(hass, call)[0]
        return await coordinator.async_hold_battery(call.data["source"], call.data["minutes"])

    async def _choose_hours(call: ServiceCall) -> ServiceResponse:
        coordinators = _coordinators(hass, call)
        if len(coordinators) != 1:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="choose_instance")
        return await coordinators[0].async_choose_hours(call.data.get("start"), call.data["hours"], call.data["choice"])

    async def _what_if_job(call: ServiceCall, coordinator: BattMindCoordinator) -> ServiceResponse:
        history_days = call.data["history_days"]
        capacity_range = _what_if_range_values(call.data)
        module_comparison = _what_if_module_options(call.data)
        solar_comparison = _what_if_solar_options(call.data)
        range_keys = {
            "range_start", "range_end", "range_step", "module_capacity", "module_price", "module_count",
            "current_battery_cost", "standby_power", "practice_share", "without_solar",
            "solar_step", "solar_step_price", "solar_step_count",
        }
        overrides = {
            key: value
            for key, value in call.data.items()
            if key not in ("config_entry_id", "history_days", *range_keys)
        }
        output = {}
        saved = {}
        for coordinator in (coordinator,):
            notification_id = f"{coordinator.prefix}_what_if"
            title = coordinator.t("ui.what_if.title", prefix=coordinator.prefix)
            persistent_notification.async_create(
                hass,
                coordinator.t("ui.what_if.started", days=history_days),
                title=title,
                notification_id=notification_id,
            )

            @callback
            def _progress(info: dict, coordinator: BattMindCoordinator = coordinator, title: str = title) -> None:
                # the same notification is updated, at most every PROGRESS_INTERVAL seconds
                if "phase" in info:
                    # the history is loaded before the simulation starts
                    message = coordinator.t(
                        "ui.what_if.loading",
                        days=history_days,
                        phase=coordinator.t(f"ui.what_if.phase_{info['phase']}"),
                        seconds=info["seconds"],
                    )
                else:
                    message = coordinator.t(
                        "ui.what_if.progress",
                        percent=info["percent"],
                        step=info["step"],
                        steps=info["steps"],
                        days=round(info["hours"] / 24.0),
                        total=round(info["total_hours"] / 24.0),
                    )
                persistent_notification.async_create(
                    hass, message, title=title, notification_id=f"{coordinator.prefix}_what_if"
                )

            try:
                kwargs = {}
                if capacity_range is not None:
                    kwargs["capacity_range"] = capacity_range
                if module_comparison is not None:
                    kwargs["module_comparison"] = module_comparison
                if solar_comparison is not None:
                    kwargs["solar_comparison"] = solar_comparison
                if call.data.get("standby_power"):
                    kwargs["standby_power"] = call.data["standby_power"]
                if call.data.get("without_solar"):
                    kwargs["without_solar"] = True
                if module_comparison is None and call.data.get("current_battery_cost"):
                    kwargs["current_battery_cost"] = float(call.data["current_battery_cost"])
                if kwargs:
                    result = await coordinator.async_what_if(
                        overrides, history_days, _progress, **kwargs
                    )
                else:
                    result = await coordinator.async_what_if(overrides, history_days, _progress)
            except HomeAssistantError as err:
                persistent_notification.async_create(
                    hass,
                    coordinator.t("ui.what_if.failed", error=err),
                    title=title,
                    notification_id=notification_id,
                )
                raise _validation_error(err) from err
            except WhatIfCancelled as err:
                # Home Assistant is stopping: nothing to show, nothing is saved
                raise _validation_error("The what-if simulation was stopped") from err
            except Exception as err:
                _LOGGER.exception("Unexpected error while running the BattMind what-if simulation")
                persistent_notification.async_create(
                    hass,
                    coordinator.t("ui.what_if.failed", error=err),
                    title=title,
                    notification_id=notification_id,
                )
                raise
            if result.error:
                persistent_notification.async_create(
                    hass,
                    coordinator.t("ui.what_if.failed", error=result.error),
                    title=title,
                    notification_id=notification_id,
                )
                raise _validation_error(result.error)
            record = {
                "completed_at": dt_util.utcnow().isoformat(),
                "inputs": {key: value for key, value in call.data.items() if key != "config_entry_id"},
                "simulation": result.value,
            }
            try:
                await coordinator.what_if_store.save(record)
            except Exception as err:
                persistent_notification.async_create(
                    hass, coordinator.t("ui.what_if.failed", error="Could not save result"),
                    title=title, notification_id=notification_id,
                )
                raise _validation_error("Could not save the what-if result") from err
            # the what-if view shows it too
            coordinator.async_set_what_if_record(record)
            output[coordinator.prefix] = result.value
            saved[coordinator.prefix] = record
            persistent_notification.async_create(
                hass,
                _what_if_notification(coordinator, result.value, overrides),
                title=title,
                notification_id=notification_id,
            )
        return {"simulations": output, "saved_results": saved}

    async def _what_if(call: ServiceCall) -> ServiceResponse:
        # Validate before launching any entry jobs.
        _what_if_range_values(call.data)
        output: dict = {"simulations": {}, "saved_results": {}}
        for coordinator in _coordinators(hass, call):
            entry = coordinator.entry
            store = coordinator.what_if_store
            if store.closed:
                raise _validation_error("BattMind entry is unloading")
            task = entry.async_create_task(hass, _what_if_job(call, coordinator), name="battmind_what_if")
            store.track(task)
            result = await asyncio.shield(task)
            output["simulations"].update(result["simulations"])
            output["saved_results"].update(result["saved_results"])
        return output

    async def _cheapest_start(call: ServiceCall) -> ServiceResponse:
        # read only: the cheapest run in the buy prices of the plan, the same answer as the AI tool battmind_cheapest_start
        now = dt_util.now().replace(microsecond=0)
        tz = dt_util.get_default_time_zone()
        args = {key: call.data[key] for key in ("run_hours", "within_hours", "latest_finish", "energy_kwh") if call.data.get(key) is not None}
        request, error = cheapest_start_request(args, now, tz)
        if error is not None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key=CHEAPEST_START_ERRORS.get(error, "cheapest_start_run_hours")
            )
        entries = [coordinator.entry for coordinator in _coordinators(hass, call)]
        if not entries:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="cheapest_start_no_battery")
        return await async_cheapest_start_answer(hass, entries, request, now, tz)

    async def _export_data(call: ServiceCall) -> ServiceResponse:
        files = {}
        for coordinator in _coordinators(hass, call):
            files[coordinator.prefix] = f"{BACKUP_DIR}/{await async_export(hass, coordinator.entry)}"
        return {"files": files} if call.return_response else None

    async def _import_data(call: ServiceCall) -> None:
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if entry is None or entry.domain != DOMAIN or not is_battery_entry(entry):
            # the main fuse and a flexible load have no data to import; an id that is no BattMind entry at all is answered like
            # the other actions do (_coordinators())
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_loaded" if entry is None or entry.domain != DOMAIN else "not_an_entry",
                translation_placeholders={"entry_id": call.data["config_entry_id"]},
            )
        try:
            await async_import(hass, entry, call.data["file"].split("/")[-1], call.data["restore_configuration"])
        except HomeAssistantError as err:
            raise _validation_error(err) from err

    async def _export_history(call: ServiceCall) -> ServiceResponse:
        files = {}
        for coordinator in _coordinators(hass, call):
            try:
                written = await async_export_history(hass, coordinator, bool(call.context.user_id))
            except HomeAssistantError as err:
                raise _validation_error(err) from err
            files[coordinator.prefix] = [{"file": f"{HISTORY_DIR}/{name}", "rows": rows} for name, rows in written.items()]
        return {"files": files} if call.return_response else None

    async def _import_history(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinators(hass, call)[0]  # (config_entry_id is required: exactly that entry, or an error)
        try:
            report = await async_import_history(hass, coordinator, call.data["file"], call.data["dry_run"], call.data.get("file_hash"))
        except HomeAssistantError as err:
            raise _validation_error(err) from err
        notify_import(hass, coordinator, report)
        return report if call.return_response else None

    # they write or show the data of the home, or replace it: administrators only
    for service, handler in (
        (SERVICE_EXPORT_DATA, _export_data),
        (SERVICE_DEBUG_INFO, _debug_info),
        (SERVICE_EXPORT_DEBUG, _export_debug),
        (SERVICE_EXPORT_HISTORY, _export_history),
    ):
        async_register_admin_service(hass, DOMAIN, service, handler, schema=SERVICE_SCHEMA, supports_response=SupportsResponse.OPTIONAL)
    # replaces the databases and can rewrite the entry options
    async_register_admin_service(hass, DOMAIN, SERVICE_IMPORT_DATA, _import_data, schema=IMPORT_SCHEMA)
    async_register_admin_service(
        hass, DOMAIN, SERVICE_IMPORT_HISTORY, _import_history, schema=IMPORT_HISTORY_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    install_log_buffer()
    if getattr(hass, "http", None) is not None:
        hass.http.register_view(DebugDownloadView())
        hass.http.register_view(HistoryDownloadView())
    async_register_admin_service(hass, DOMAIN, SERVICE_RECALC_HISTORY_TODAY, _recalc_history, schema=SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_ENFORCE_PLANNING, _enforce_planning, schema=SERVICE_SCHEMA)
    # changes what the battery does, like enforce_planning: open to every user, also called by integrations without a user
    hass.services.async_register(
        DOMAIN,
        SERVICE_HOLD_BATTERY,
        _hold_battery,
        schema=HOLD_BATTERY_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(  # open to every user, for the same reason
        DOMAIN,
        SERVICE_CHOOSE_HOURS,
        _choose_hours,
        schema=CHOOSE_HOURS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_WHAT_IF,
        _what_if,
        schema=WHAT_IF_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CHEAPEST_START,
        _cheapest_start,
        schema=CHEAPEST_START_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
