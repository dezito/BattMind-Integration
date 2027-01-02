"""Charging planner (engine part) - port of cheap_grid_charge_hours()."""
from __future__ import annotations

import datetime
import logging
import math

from ...const import LEARNING_MIN_DAYS
from ...utils.consumption_history import weekday_rows
from ...utils.flexible_overview import without_marker
from ..extra_consumption import extra_kwh
from ...utils.formatting import emoji_parse, get_list_values
from ...prices.intervals import hourly_price_averages
from ...utils.helpers import (
    average,
    calculate_ema,
    calculate_trend,
    check_next_24_hours_diff,
    date_to_string,
    day_of_week_text,
    days_between,
    end_of_day,
    reset_time_to_hour,
    reverse_list,
    start_of_day,
)
from .charging import ChargingHours
from .charging_flow import ChargingFlow
from .overview import Overview
from ..whatif.engine_part import WhatIf
from .future import FutureCharging

_LOGGER = logging.getLogger(__name__)
FUNC_NAME = "cheap_grid_charge_hours"

# The 48 hour consumption correction stays inside these limits (user decision). A house that stands empty or fills up again
# moves the whole forecast of the plan, so the factor is capped: the lower limit keeps the plan from selling energy the house
# still needs, the upper one from holding back far more than the house can use.
CONSUMPTION_CORRECTION_MIN = 0.5
CONSUMPTION_CORRECTION_MAX = 3.0


def consumption_correction_factor(pairs: list[tuple[float, float]]) -> float:
    """What the house used over what the forecast said, for the (measured, forecast) pairs of the past hours that have a forecast.

    The sums are compared, so an hour with a small forecast and a big measurement counts by its energy and not as a ratio of
    its own. A pair with a number that is not finite is left out (a bad reading is no hour to compare, the others still count).
    1.0 without any pair (nothing to correct, also never a guess); never outside CONSUMPTION_CORRECTION_MIN..MAX."""
    pairs = [(measured, forecast) for measured, forecast in pairs if math.isfinite(measured) and math.isfinite(forecast)]
    forecast = sum(forecast for _, forecast in pairs)
    if not pairs or forecast <= 0.0:
        return 1.0
    factor = sum(measured for measured, _ in pairs) / forecast
    return min(max(factor, CONSUMPTION_CORRECTION_MIN), CONSUMPTION_CORRECTION_MAX)


class Planner(WhatIf, Overview, ChargingHours, ChargingFlow, FutureCharging):
    """The charging / discharging planner."""

    def consumption_forecast_values(self, timestamp: datetime.datetime) -> list[float]:
        """W of the hour of the day (oldest first) the consumption forecast is made from: the same weekday's once there are
        enough of them, else every day's (utils/consumption_history.py)."""
        return reverse_list(get_list_values(
            weekday_rows(self.learned_rows(self.power_values_db.get(timestamp.hour, {}).get("power_consumption_without_all_exclusion", [0.0])), timestamp)
        ))

    def consumption_forecast_kwh(
        self, timestamp: datetime.datetime, forecast_type: str, correction_factor: float, with_extra: bool = True
    ) -> float:
        """The forecast house kWh of the hour of timestamp, the figure of the plan's hour_cost_prediction (0.0: no history for the
        hour), with a period of extra consumption (engine/extra_consumption.py) unless with_extra is False."""
        values = self.consumption_forecast_values(timestamp)
        if forecast_type == "average":
            value = average(values)
        elif forecast_type == "trend":
            # a falling trend over few rows (4 of a weekday) can reach below 0: a house never gives power back
            value = max(calculate_trend(values), 0.0) if values else 0.0
        else:
            value = calculate_ema(values)
        kwh = value / 1000 * correction_factor
        return kwh + self.extra_consumption_kwh(reset_time_to_hour(timestamp), kwh) if with_extra else kwh

    def cheap_grid_charge_hours(self, force_recalculate: bool = False):  # noqa: C901
        config = self.config
        t = self.t
        name = self.name

        if self.price_provider is None or not self.price_provider.buy_prices_available():
            if not self.grid_price_cache.get("prices"):
                entity = self.price_provider.buy_price_entity_id() if self.price_provider else "-"
                _LOGGER.error("%s not available", entity)
                self.notify(
                    t("ui.cheap_grid_charge_hours.entity_not_in_domain", entity=entity),
                    title=f"{self.title} warning",
                    notification_id=f"{name}_cheap_grid_charge_hours_real_prices_not_found",
                )
                self.value_not_known("no_prices")  # 💎 what a kWh is worth now: not that of a plan that is not made again
                return None

        self.get_forecast_type()
        self.republish_forecast_if_changed()
        self.current_battery_level_expenses()
        self.local_energy_prediction()

        inputs_hash = self.plan_inputs_hash()
        if inputs_hash == self.last_plan_hash and not force_recalculate:
            _LOGGER.debug("Plan inputs unchanged, keeping the current plan")
            self.value_known_again()
            return None

        forecast_type = self.forecast_type
        max_kwh_charging = self.max_kwh_charging
        max_kwh_discharging = self.max_kwh_discharging
        kwh_to_percentage = self.kwh_to_percentage
        percentage_to_kwh = self.percentage_to_kwh
        calc_battery_loss_cost = self.calc_battery_loss_cost
        get_battery_level = self.get_battery_level
        get_min_profit_per_kwh = self.get_min_profit_per_kwh
        # one way efficiency: x kWh charged adds x * efficiency, y kWh used/sold takes y / efficiency
        efficiency = self.battery_efficiency()
        valuta_kwh = t("ui.common.valuta_kwh")
        valuta = t("ui.common.valuta")

        def r(key: str, **fmt) -> str:
            """Planner explanation text (ui.reason.<key> of texts/<language>.json)."""
            return t(f"ui.reason.{key}", **fmt)

        amount_of_days = int(config["days_to_predict"])

        # read-only below
        grid_prices = {timestamp: self.buy_value(price) for timestamp, price in self.get_grid_prices().items()}  # what a kWh costs
        grid_sell_prices = self.get_sell_prices()
        # the use of the house is known per hour: a kWh of it costs the average of the hour's price intervals
        grid_hour_prices = hourly_price_averages(grid_prices)
        battery_expenses = self.battery_expenses
        sorted_by_cheapest_price = sorted(grid_prices.items(), key=lambda kv: (kv[1], kv[0]))
        battery_expenses_keys = sorted(key for key in battery_expenses if isinstance(key, datetime.datetime))

        now = self.now()
        current_hour = reset_time_to_hour(now)
        current_sell_price_timestamp = self.price_provider.current_price_timestamp(now, sell_prices=True) if self.price_provider else None
        if current_sell_price_timestamp is None:
            current_sell_price_timestamp = current_hour

        charge_hours: dict = {}
        total_cost = 0.0
        total_kwh = 0.0
        solar_over_production: dict = {}
        charging_plan: dict = {}

        # ------------------------------------------------------------------ #
        # Build the base plan
        # ------------------------------------------------------------------ #
        diff_pairs: list[tuple[float, float]] = []  # (measured, forecast) of each past hour the correction is made from
        diff_all_days: list[tuple[float, float]] = []  # the same for the forecast from every day, shown beside it on the dashboard (never planned with)
        for hour in range(48):
            dt = current_hour - datetime.timedelta(hours=hour + 1)
            # a holiday hour (engine/holiday.py) with the switch off counts as neutral: measured = forecast, so it neither pulls
            # the factor down nor up, and the factor starts at 1.0 and moves only with the hours at home. Without a forecast
            # (no history, or 0 W) it is left out, as any hour without one.
            if self.holiday_hour(dt) and not self.holiday_correction_counts():
                raw_rows = self.unfrozen_rows(self.power_values_db.get(dt.hour, {}).get("power_consumption_without_all_exclusion"), LEARNING_MIN_DAYS)
                if (neutral_all := self.get_forecast_value(raw_rows)) > 0.0:
                    diff_all_days.append((neutral_all, neutral_all))
                if (neutral := self.get_forecast_value(weekday_rows(raw_rows, dt))) > 0.0:
                    diff_pairs.append((neutral, neutral))
                continue
            consumption = self.power_values(from_timestamp=dt, to_timestamp=dt + datetime.timedelta(hours=1))[
                "power_consumption_without_all_exclusion"
            ]
            if consumption <= 0.0:
                continue
            # an hour with extra consumption (engine/extra_consumption.py) measured more than a normal hour: the extra is
            # already in the forecast of its own period, it must not raise every other hour too
            if self.extra_consumption_hour(dt):
                continue
            # a sensor that stood still measured nothing to compare with (engine/frozen_consumption.py)
            if self.frozen_hour(dt):
                continue
            # an hour of the day without history has no forecast to correct (counting it as 0 pulled
            # the factor towards 0 on a new installation); an hour without history also reads 0 W, so a forecast of 0 W
            # is left out too: it cannot tell a real 0 from no history
            # the forecast that hour had: of its own weekday's rows when there are enough (utils/consumption_history.py)
            rows = self.learned_rows(self.power_values_db.get(dt.hour, {}).get("power_consumption_without_all_exclusion"))
            if (forecast_all_days := self.get_forecast_value(rows)) > 0.0:
                diff_all_days.append((consumption, forecast_all_days))
            forecast = self.get_forecast_value(weekday_rows(rows, dt))
            if forecast <= 0.0:
                continue
            diff_pairs.append((consumption, forecast))
        # the sum of the measured hours over the sum of their forecasts, kept within the limits above (never a mean of the hours'
        # own ratios: one hour with a small forecast would pull every hour of the plan up)
        correction_factor = consumption_correction_factor(diff_pairs)
        correction_all_days = consumption_correction_factor(diff_all_days)

        extra_period = self.extra_consumption_period()
        # hour start -> (extra kWh of the plan's forecast type, solar surplus before the extra took it): the optimiser plans these
        # hours a second time without the extra for the price difference (engine/extra_consumption.py extra_consumption_compare)
        self.extra_consumption_plan = {}
        self.extra_consumption_cost = None

        def extra_consumption_kwh(hour_start: datetime.datetime, base_kwh: float) -> float:
            return extra_kwh(extra_period, hour_start, base_kwh, now)

        for day in range(amount_of_days):
            start_of_day_datetime = start_of_day(now) + datetime.timedelta(days=day)
            end_of_day_datetime = end_of_day(now) + datetime.timedelta(days=day)
            from_hour = now.hour if day == 0 else 0

            charging_plan[day] = {
                "start_of_day": start_of_day_datetime,
                "end_of_day": end_of_day_datetime,
                "day_text": day_of_week_text(end_of_day_datetime),
                "hour_cost_prediction": {"ema": {}, "trend": {}, "average": {}},
                # kWh per hour of the selected forecast type from every day's rows (not the same weekday's), with its own
                # 48 hour correction: only shown on the dashboard beside the plan's forecast, never planned with
                "all_days_prediction": {},
                "sorted_hour_cost_prediction": {"ema": [], "trend": [], "average": []},
                "grouped_hour_cost_prediction": {"ema": {}, "trend": {}, "average": {}},
                "grouped_sorted_hour_cost_prediction": {"ema": [], "trend": [], "average": []},
                "charging_sessions": {},
                "solar_kwh_prediction": [],
                "solar_cost_prediction": [],
                "solar_known_hours": 0,  # hours of solar_kwh_prediction with a value (the others are 0.0: no known sun)
                "solar_prediction_corrected": False,
                "battery_level_start_of_day": [],
                "battery_level_end_of_day": [],
                "battery_level_flow": {},
                "battery_level_flow_without_solar": {},
                "total_cost": 0.0,
                "discharge_kwh": 0.0,
                "discharge_timestamps": [],
                "force_discharge_timestamps": {},
                "blocked_discharge_timestamps": {},
                # dict (the PyScript version started with a list, which broke when
                # optimize_solar_charging was disabled)
                "blocked_solar_charge_timestamps": {},
                "force_powerwall_max_hours_old_discharge_timestamps": {},
            }
            charging_plan[day]["hour_cost_prediction"]["correction_factor"] = correction_factor
            extra_by_hour: dict[int, float] = {}  # the extra kWh of the plan's forecast type per hour (a period of extra consumption)
            extra_by_kind: dict[int, dict[str, float]] = {}  # the extra kWh of every forecast type per hour

            for hour in range(from_hour, 24):
                dt = start_of_day_datetime + datetime.timedelta(hours=hour)
                values = self.consumption_forecast_values(dt)
                ema = calculate_ema(values) / 1000 * correction_factor
                trend = max(calculate_trend(values), 0.0) / 1000 * correction_factor if values else 0.0  # never below 0 (consumption_forecast_kwh)
                avg = average(values) / 1000 * correction_factor
                # a period of extra consumption (engine/extra_consumption.py): kW for the part of the hour it covers, or a share of
                # each forecast type's own figure
                extra = {"ema": extra_consumption_kwh(dt, ema), "trend": extra_consumption_kwh(dt, trend), "average": extra_consumption_kwh(dt, avg)}
                extra_by_hour[hour] = extra[forecast_type] if forecast_type in extra else extra["ema"]
                extra_by_kind[hour] = extra
                ema += extra["ema"]
                trend += extra["trend"]
                avg += extra["average"]
                price = grid_hour_prices.get(dt)  # None: no price at all; the consumption is real, the cost unknown (never 0)
                for key, value in (("ema", ema), ("trend", trend), ("average", avg)):
                    charging_plan[day]["hour_cost_prediction"][key][hour] = {
                        "percentage": kwh_to_percentage(value),
                        "kwh": value,
                        "price": price,
                        "cost": None if price is None else price * value,
                    }
                all_days = self.get_forecast_value(self.learned_rows(self.power_values_db.get(dt.hour, {}).get("power_consumption_without_all_exclusion", [0.0])))
                all_days_kwh = max(all_days, 0.0) / 1000 * correction_all_days
                # the same extra as the plan's forecast beside it
                charging_plan[day]["all_days_prediction"][hour] = all_days_kwh + extra_consumption_kwh(dt, all_days_kwh)
                charging_plan[day]["discharge_timestamps"].append(start_of_day_datetime.replace(hour=hour))
                charging_plan[day]["battery_level_flow"][hour] = []
                charging_plan[day]["battery_level_flow_without_solar"][hour] = []

            # the solar surplus is what is left after the normal use: the extra of a period takes it first
            # (solar_after_extra_consumption() below). Where the extra uses it up, the plan counts the hour's use from the battery or
            # the grid, and that use is the part of the extra the sun leaves, not the normal use too, which the sun still covers.
            # The surplus of the hour going on is for the part of it that is left, the forecast for a whole hour.
            def plan_less(kind: str, hour: int, net: float) -> None:
                """The hour's use the plan counts from the battery or the grid, where the sun covers a part of it. The house's whole use
                stays for what needs the use without the sun (the storm warning, the line without the sun) and for the published
                forecast."""
                prediction = charging_plan[day]["hour_cost_prediction"][kind][hour]
                prediction.update({"gross_kwh": prediction["kwh"], "gross_percentage": prediction["percentage"]})
                prediction.update({
                    "percentage": kwh_to_percentage(net),
                    "kwh": net,
                    "cost": None if prediction["price"] is None else prediction["price"] * net,
                })

            solar_before = list(self.solar_prediction_db.get(day, {}).get("total", [])) if self.enabled("solar_charging") else []
            for hour, kwh in extra_by_hour.items():
                if kwh <= 0.0:
                    continue
                surplus = solar_before[hour] if hour < len(solar_before) else 0.0
                self.extra_consumption_plan[start_of_day_datetime + datetime.timedelta(hours=hour)] = (kwh, surplus)
                left = 1.0 - now.minute / 60.0 if day == 0 and hour == now.hour else 1.0
                if surplus <= 0.0 or kwh * left < surplus:
                    continue  # no surplus (the whole use is planned already), or one left after the extra (the sun covers the house)
                for kind in ("ema", "trend", "average"):
                    plan_less(kind, hour, max(extra_by_kind[hour][kind] - surplus / left, 0.0))
            # the same where the caution with the solar forecast took the whole surplus (never an hour of the loop above, which has
            # one): the cautious sun still covers a part of the normal use, and none of the extra (engine/solar_caution.py)
            for hour, part in self.solar_house_left(day).items():
                if hour not in extra_by_kind:
                    continue  # an hour of today that is over
                for kind in ("ema", "trend", "average"):
                    prediction, extra = charging_plan[day]["hour_cost_prediction"][kind][hour], extra_by_kind[hour][kind]
                    plan_less(kind, hour, (prediction["kwh"] - extra) * part + extra)
                    prediction["sun_covers"] = 1.0 - part  # (an hour of 0 kWh is one the sun covers, not one without a forecast)

            for kind in ("ema", "trend", "average"):
                dict_sorted = sorted(
                    charging_plan[day]["hour_cost_prediction"][kind].items(),
                    key=lambda kv: (kv[1]["cost"] is not None, kv[1]["cost"] or 0.0, kv[0]),  # without a price: last
                    reverse=True,
                )
                charging_plan[day]["sorted_hour_cost_prediction"][kind] = [s[0] for s in dict_sorted]

                grouped_dict: dict = {}
                last_hour = -2
                last_priced = True
                dict_key = 0
                for sorted_hour in charging_plan[day]["sorted_hour_cost_prediction"][kind]:
                    priced = charging_plan[day]["hour_cost_prediction"][kind][sorted_hour]["price"] is not None
                    if sorted_hour != last_hour + 1 or priced != last_priced:
                        dict_key = sorted_hour
                        grouped_dict[dict_key] = {"hours": [], "kwh": [], "price": [], "cost": [], "avg_price": 0.0, "total_cost": 0.0, "total_kwh": 0.0}
                    prediction = charging_plan[day]["hour_cost_prediction"][kind][sorted_hour]
                    grouped_dict[dict_key]["hours"].append(sorted_hour)
                    grouped_dict[dict_key]["kwh"].append(prediction["kwh"])
                    grouped_dict[dict_key]["price"].append(prediction["price"])
                    grouped_dict[dict_key]["cost"].append(prediction["cost"])
                    last_hour = sorted_hour
                    last_priced = priced
                for group in grouped_dict.values():
                    priced = group["price"][0] is not None  # a group is all priced or all without a price
                    group["avg_price"] = average(group["price"]) if priced else None
                    group["total_cost"] = sum(group["cost"]) if priced else None
                    group["total_kwh"] = sum(group["kwh"])
                charging_plan[day]["grouped_hour_cost_prediction"][kind] = grouped_dict
                charging_plan[day]["grouped_sorted_hour_cost_prediction"][kind] = [
                    s[0] for s in sorted(
                        grouped_dict.items(), key=lambda kv: (kv[1]["total_cost"] is not None, kv[1]["total_cost"] or 0.0, kv[0]), reverse=True
                    )
                ]

            if self.enabled("solar_charging"):
                prediction = self.solar_prediction_db.get(day, {})
                charging_plan[day]["solar_kwh_prediction"] = prediction.get("total", [])
                charging_plan[day]["solar_cost_prediction"] = prediction.get("total_sell", [])
                charging_plan[day]["solar_known_hours"] = prediction.get("known_hours", len(prediction.get("total", [])))
                if any(kwh > 0.0 for kwh in extra_by_hour.values()):
                    charging_plan[day]["solar_kwh_prediction"] = self.solar_after_extra_consumption(
                        charging_plan[day]["solar_kwh_prediction"], extra_by_hour, day == 0
                    )
            solar_kwh_sum = sum(charging_plan[day]["solar_kwh_prediction"])
            max_charging_kwh = percentage_to_kwh(
                config["solar"]["powerwall_battery_level_max"] - config["solar"]["powerwall_battery_level_min"]
            )
            if solar_kwh_sum > max_charging_kwh:
                charging_plan[day]["solar_prediction_corrected"] = True
                solar_kwh_sum = min(solar_kwh_sum, max_charging_kwh)

            solar_percentage_sum = kwh_to_percentage(solar_kwh_sum) if charging_plan[day]["solar_kwh_prediction"] else 0.0
            solar_percentage_sum = min(
                solar_percentage_sum, config["solar"]["powerwall_battery_level_max"] - config["solar"]["powerwall_battery_level_min"]
            )

            sun_events = self.get_sun_events(charging_plan[day]["start_of_day"])
            sunrise_text = f"{emoji_parse({'sunrise': True})}{date_to_string(sun_events['sunrise'], '%H:%M')}"
            sunset_text = f"{emoji_parse({'sunset': True})}{date_to_string(sun_events['sunset'], '%H:%M')}"
            solar_over_production[day] = {
                "day": t(f"ui.calendar.weekday_names.{day_of_week_text(charging_plan[day]['start_of_day'])}"),
                "date": date_to_string(charging_plan[day]["start_of_day"], "%d/%m"),
                "when": f"{sunrise_text}-{sunset_text}",
                "emoji": emoji_parse({"solar": True}),
                "percentage": solar_percentage_sum,
                "kWh": solar_kwh_sum,
                "corrected": charging_plan[day]["solar_prediction_corrected"],
            }

            self.battery_level_flow_prediction(charging_plan, config, efficiency, forecast_type, get_battery_level, kwh_to_percentage, max_kwh_charging, max_kwh_discharging, now, day, from_hour)

        sorted_by_cheapest_price = [
            (timestamp, price) for timestamp, price in sorted_by_cheapest_price if days_between(current_hour, timestamp) < amount_of_days
        ]

        total_cost, total_kwh = self.future_charging(amount_of_days, battery_expenses, battery_expenses_keys, calc_battery_loss_cost, charge_hours, charging_plan, config, current_hour, current_sell_price_timestamp, efficiency, forecast_type, get_battery_level, get_min_profit_per_kwh, grid_prices, grid_sell_prices, kwh_to_percentage, max_kwh_charging, max_kwh_discharging, name, now, percentage_to_kwh, sorted_by_cheapest_price, t, valuta, valuta_kwh, total_cost, total_kwh)

        self.grid_hours_done = self.grid_hours_plan  # the plan is made: the live control asks this one what a closed hour was released for
        try:
            self.grid_hours_finish(charge_hours, charging_plan)
        except Exception:  # noqa: BLE001 - only what the user is told about the chosen hours, never the plan
            _LOGGER.exception("What became of the chosen hours could not be found")

        charge_hours["total_cost"] = total_cost
        charge_hours["total_kwh"] = total_kwh
        # a chosen hour without a price: total_cost is that of the others, and how many kWh it leaves out is said next to it
        priced = [session["Cost"] is not None for session in charge_hours.values() if isinstance(session, dict)]
        if not all(priced):
            charge_hours["kwh_without_price"] = round(
                sum(session["kWh"] for session in charge_hours.values() if isinstance(session, dict) and session["Cost"] is None), 2
            )
            if not any(priced):
                charge_hours["total_cost"] = None
        charge_hours["total_procent"] = round(kwh_to_percentage(total_kwh), 2)

        # ------------------------------------------------------------------ #
        # Publish attributes
        # ------------------------------------------------------------------ #
        battery_level_flow_sum = []
        for day in sorted(k for k in charging_plan if isinstance(k, int)):
            for hour in range(24):
                if hour not in charging_plan[day]["battery_level_flow"]:
                    continue
                timestamp = charging_plan[day]["start_of_day"] + datetime.timedelta(hours=hour)
                battery_level = round(sum(charging_plan[day]["battery_level_flow"][hour]), 1)
                battery_level_flow_sum.append({"hour": timestamp, "battery_level": battery_level})
        self.set_attr("powerwall_action", "battery_level_flow", battery_level_flow_sum)
        shadow = self.optimizer_shadow or {}
        self.set_attr("powerwall_action", "optimizer_shadow_summary", {key: value for key, value in shadow.items() if not key.startswith(("hours", "summary"))})
        if self.stored_value is not None:  # (the what-if replay has none)
            self.set_attr("powerwall_action", "stored_kwh_value", self.stored_value)
        reserve = self.reserve_summary()
        if reserve is not None or self.reserve_published:  # an engine that never had the extra reserve publishes nothing
            self.set_attr("powerwall_action", "usage_reserve", reserve)
        self.reserve_published = reserve is not None
        correction = self.solar_correction_summary()
        if correction is not None or self.solar_correction_published:  # an engine that never had the correction publishes nothing
            self.set_attr("powerwall_action", "solar_correction", correction)
        self.solar_correction_published = correction is not None
        try:  # text and figures only: a failure never takes the plan away
            caution = self.solar_caution_summary()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The caution with the solar forecast could not be shown")
            caution = None
        if caution is not None or self.solar_caution_published:  # an engine that never had the caution publishes nothing
            self.set_attr("powerwall_action", "solar_caution", caution)
        self.solar_caution_published = caution is not None
        level_target = self.level_target_summary()
        if level_target is not None or self.level_target_published:  # an engine that never had the target publishes nothing
            self.set_attr("powerwall_action", "level_target", level_target)
        self.level_target_published = level_target is not None
        grid_hours = self.grid_hours_summary()
        if grid_hours is not None or self.grid_hours_published:  # an engine that never had quiet or chosen hours publishes nothing
            self.set_attr("powerwall_action", "grid_hours", grid_hours)
        self.grid_hours_published = grid_hours is not None

        # timestamps per action for automations (attributes on sensor.<prefix>_powerwall_action)
        actions = {
            "charge_timestamps": "charging_sessions",
            "discharge_timestamps": "discharge_timestamps",
            "force_discharge_timestamps": "force_discharge_timestamps",
            "blocked_solar_charge_timestamps": "blocked_solar_charge_timestamps",
            "force_powerwall_max_hours_old_discharge_timestamps": "force_powerwall_max_hours_old_discharge_timestamps",
        }
        timestamps: dict[str, set] = {attribute: set() for attribute in actions}
        planned_hours: list = []
        for day in sorted(k for k in charging_plan if isinstance(k, int)):
            for attribute, plan_key in actions.items():
                timestamps[attribute].update(charging_plan[day][plan_key])
            planned_hours += [charging_plan[day]["start_of_day"].replace(hour=hour) for hour in charging_plan[day]["battery_level_flow"]]
        with_action = set().union(*timestamps.values())
        without_action = {ts for ts in planned_hours if ts not in with_action}
        if self.supported_action("force_solar_only_charging") == "force_solar_only_charging":
            timestamps["force_solar_only_charging_timestamps"] = without_action
        else:
            # the inverter can't run it, so BattMind runs what it runs instead (discharge_allowed): the hours are
            # listed there, and the unsupported action is never announced to the automations
            timestamps["force_solar_only_charging_timestamps"] = set()
            timestamps["discharge_timestamps"] |= without_action
        for attribute, values in timestamps.items():
            self.set_attr("powerwall_action", attribute, sorted(values))
        # each charge session and sale with the end of its own price period, as they are run (planning.py): for the price chart,
        # which marks a quarter's session as a quarter, not its whole hour
        provider = self.price_provider
        self.set_attr("powerwall_action", "charge_periods", [
            {"start": ts, "end": provider.buy_period_end(ts) if provider else reset_time_to_hour(ts) + datetime.timedelta(hours=1)}
            for ts in sorted(timestamps["charge_timestamps"])
        ])
        self.set_attr("powerwall_action", "force_discharge_periods", [
            {"start": ts, "end": ts + datetime.timedelta(minutes=60 / (provider.sell_periods_in_hour(ts) if provider else 1))}
            for ts in sorted(timestamps["force_discharge_timestamps"])
        ])

        # the level the plan's battery level starts from, as measured now (for the AI tools, llm_tools/): percent None when the
        # sensor shows no number; the plan then starts from the fail-safe level, which is no measurement. While a reading is held
        # (the battery cannot have reached it) it is no measurement either: the plan starts from the believed level instead
        measured = self.get_battery_level_or_none(stale_ok=False)
        measured_at = self.now()
        if self._snap is not None and self._snap.tz is not None:
            measured_at = measured_at.replace(tzinfo=self._snap.tz)
        self.set_attr("powerwall_action", "battery_level_measured", {
            "percent": None if measured is None else round(measured, 1),
            "read_at": measured_at.isoformat(timespec="seconds"),
        })
        # the time of this plan's own calculation: the moment the plan above was made (llm_tools/ reads it as plan_calculated)
        self.set_attr("powerwall_action", "plan_calculated", measured_at.isoformat(timespec="seconds"))

        prediction_dicts = {key: {} for key in ("avg", "ema", "trend", "sum_avg", "sum_ema", "sum_trend", "all_days")}
        for day in sorted(k for k in charging_plan if isinstance(k, int)):
            hour_cost_prediction = charging_plan[day]["hour_cost_prediction"]
            for hour, value in charging_plan[day].get("all_days_prediction", {}).items():
                prediction_dicts["all_days"][charging_plan[day]["start_of_day"] + datetime.timedelta(hours=hour)] = round(value, 2)
            sums = {"avg": 0.0, "ema": 0.0, "trend": 0.0}
            for hour in hour_cost_prediction["average"].keys():
                timestamp = charging_plan[day]["start_of_day"] + datetime.timedelta(hours=hour)
                # the house's use (gross_kwh: an hour of extra consumption whose solar surplus the extra used up plans less)
                values = {
                    key: hour_cost_prediction[kind][hour].get("gross_kwh", hour_cost_prediction[kind][hour]["kwh"])
                    for key, kind in (("avg", "average"), ("ema", "ema"), ("trend", "trend"))
                }
                for key, value in values.items():
                    sums[key] += value
                    prediction_dicts[key][timestamp] = round(value, 2)
                    prediction_dicts[f"sum_{key}"][timestamp] = round(sums[key], 2)
        for key, value in prediction_dicts.items():
            self.set_attr("powerwall_action", f"hour_cost_prediction_{key}", value)
        # the 48 hour correction of the plan's forecast (not of all_days, which has its own), shown on the analysis page
        self.set_attr("powerwall_action", "hour_cost_prediction_correction_factor", round(correction_factor, 3))

        old_charge_hours = self.charge_hours
        self.plan = charging_plan
        self.charge_hours = charge_hours
        self._log_plan_summary(charging_plan, charge_hours)

        if old_charge_hours and check_next_24_hours_diff(old_charge_hours, charge_hours, now):
            self.append_overview_output("Charging plan changed, next 24 hours updated")

        overview = self._build_overview(charging_plan, charge_hours, battery_expenses, solar_over_production)
        overview_text = self.overview_text = "\n".join(overview) if overview else self.t("ui.reason.no_data")
        self.last_overview = without_marker(overview_text)  # the history keeps the plan itself: the flexible section is added on the loop
        self.set_attr("overview", "overview", overview_text)

        self.stored_value_of_plan = self.stored_value
        self.last_plan_hash = inputs_hash
        return charge_hours

    # ------------------------------------------------------------------ #
    # Overview markdown
    # ------------------------------------------------------------------ #


# ---------------------------------------------------------------------- #
# Hour rules overview: consecutive hours with the same rule in one row
# ---------------------------------------------------------------------- #
