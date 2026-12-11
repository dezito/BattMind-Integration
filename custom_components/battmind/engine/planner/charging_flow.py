"""Prediction of the battery level flow."""
from __future__ import annotations

import datetime
import logging

from ...utils.helpers import days_between, hour_in, hours_between, start_of_day
from ..optimizer import standby_curve_share

_LOGGER = logging.getLogger(__name__)


class ChargingFlow:
    """Prediction of the battery level flow."""

    def battery_level_flow_prediction(self, charging_plan, config, efficiency, forecast_type, get_battery_level, kwh_to_percentage, max_kwh_charging, max_kwh_discharging, now, day, from_hour, reset_hour=False):
        min_level = config["solar"]["powerwall_battery_level_min"]
        max_level = config["solar"]["powerwall_battery_level_max"]
        if reset_hour:
            from_hour = max(from_hour - 1, 0)
        # a recalculation from a later hour of the day (a charge added later, add_charging_to_days) starts where the hour
        # before it ends; only the first hour of the plan (the hour now, midnight of a later day) starts at the level now
        # or at the end of the day before. Starting a later hour at the level now forgot everything planned before it.
        first_hour = now.hour if day == 0 else 0
        # the battery system's standby use, taken from the battery every hour down to the minimum (0.0 unless the switch
        # standby_drain_in_plan counts on it: engine/battery.py standby_in_plan())
        standby_percentage = kwh_to_percentage(self.standby_drain_kwh())
        # a measured efficiency curve in use holds the standby use of the part of an hour that charges (discharges) with it
        # (engine/optimizer.py standby_curve_share(), as step_hour())
        skip_charge, skip_discharge = self.standby_curve_skips() if standby_percentage > 0.0 else (False, False)
        charge_curve = self.charging_efficiency_curve() if skip_charge else ()
        discharge_curve = self.discharging_efficiency_curve() if skip_discharge else ()
        per_kwh = kwh_to_percentage(1.0) if standby_percentage > 0.0 else 0.0
        continued = (
            from_hour > first_hour
            and bool(charging_plan[day]["battery_level_flow"].get(from_hour - 1))
            and bool(charging_plan[day]["battery_level_flow_without_solar"].get(from_hour - 1))
        )

        for hour in range(from_hour, 24):
            if reset_hour:
                charging_plan[day]["battery_level_flow"][hour] = []
                charging_plan[day]["battery_level_flow_without_solar"][hour] = []

            if hour == from_hour and not continued:
                battery_level = get_battery_level() if day == 0 else sum(charging_plan[day - 1]["battery_level_flow"][23])
                battery_level_without_solar = (
                    get_battery_level() if day == 0 else sum(charging_plan[day - 1]["battery_level_flow_without_solar"][23])
                )
                if reset_hour:
                    charging_plan[day]["battery_level_start_of_day"] = []
                charging_plan[day]["battery_level_start_of_day"].append(battery_level)
            else:
                if hour == 0 and day > 0:
                    battery_level = sum(charging_plan[day - 1]["battery_level_flow"][23])
                    battery_level_without_solar = sum(charging_plan[day - 1]["battery_level_flow_without_solar"][23])
                elif hour - 1 in charging_plan[day]["battery_level_flow"]:
                    battery_level = sum(charging_plan[day]["battery_level_flow"][hour - 1])
                    battery_level_without_solar = sum(charging_plan[day]["battery_level_flow_without_solar"][hour - 1])
                else:
                    _LOGGER.debug("Missing battery level flow for day:%s hour:%s", day, hour - 1)
                    continue

                if hour == 23:
                    if reset_hour:
                        charging_plan[day]["battery_level_end_of_day"] = []
                    charging_plan[day]["battery_level_end_of_day"].append(battery_level)

            if hour not in charging_plan[day]["battery_level_flow"]:
                continue

            charging_plan[day]["battery_level_flow"][hour].append(min(max(battery_level, min_level), max_level))
            charging_plan[day]["battery_level_flow_without_solar"][hour].append(min(max(battery_level_without_solar, min_level), max_level))

            timestamp = start_of_day(now) + datetime.timedelta(days=day, hours=hour)
            # with 15 min prices the hour has a charge session per price period
            grid_added = sum(
                session.get("battery_level", 0.0) for session_timestamp, session in charging_plan[day]["charging_sessions"].items()
                if session_timestamp.hour == timestamp.hour
            )
            solar_added = 0.0
            solar_surplus = 0.0
            solar_taken = 0.0  # kWh of the surplus the battery takes

            if self.enabled("solar_charging"):
                solar = charging_plan[day]["solar_kwh_prediction"]
                solar_surplus = solar[hour] if hour < len(solar) else 0.0
                if not hour_in(timestamp, charging_plan[day]["blocked_solar_charge_timestamps"]):
                    # the sun charges at the battery's own pace: less than the charge rate where it tapers
                    solar_taken = min(solar_surplus, self.charge_rate_kwh(battery_level, max_kwh_charging))
                    solar_added = kwh_to_percentage(solar_taken) * efficiency

            if hour not in charging_plan[day]["hour_cost_prediction"][forecast_type]:
                continue

            percentage_sold = 0.0
            prediction = charging_plan[day]["hour_cost_prediction"][forecast_type][hour]
            # without the sun the house uses all of it (gross: an hour of extra consumption plans only what the sun leaves)
            percentage_used_without_solar = prediction.get("gross_percentage", prediction["percentage"]) / efficiency * -1
            percentage_used = prediction["percentage"] / efficiency * -1
            if day == 0 and hour == now.hour:
                # the flow starts at the battery level now: only the rest of the hour is still used
                percentage_used_without_solar *= 1.0 - now.minute / 60.0
                percentage_used *= 1.0 - now.minute / 60.0
            # the solar prediction is the surplus after the consumption, so the sun covers the house in that hour
            if solar_surplus > 0.0:
                percentage_used = 0.0

            if not hour_in(timestamp, charging_plan[day]["discharge_timestamps"]):
                percentage_used = 0.0
                percentage_used_without_solar = 0.0

            # the battery can't charge and discharge in the same hour - same priority as charge_if_needed():
            # grid charging, then force discharge (no solar charging while selling)
            if grid_added <= 0.0:
                for ts, sale in charging_plan[day]["force_discharge_timestamps"].items():
                    if ts.hour == timestamp.hour:
                        percentage_sold -= kwh_to_percentage(sale["kwh"]) / efficiency
            if percentage_sold < 0.0:
                solar_added = 0.0
                solar_taken = 0.0
                # less at a low level where the battery tapers (utils/discharge_taper.py)
                discharge_limit_percentage = kwh_to_percentage(self.discharge_rate_kwh(battery_level, max_kwh_discharging)) / efficiency
                # house + grid together within the discharge rate
                percentage_sold = max(percentage_sold, min(-discharge_limit_percentage - percentage_used, 0.0))
            if grid_added > 0.0:
                percentage_used = 0.0
                percentage_used_without_solar = 0.0
            percentage_added = grid_added + solar_added

            # only the rest of the hour going on, like its consumption; nothing in the hour before it (a recalculation starts
            # there), nor in a grid charge hour, which buys it with the charge. The sun the battery does not take covers it
            # first (as engine/optimizer.py step_hour(); without solar charging the plan knows no sun, nor does the optimiser)
            standby_used = 0.0 if day == 0 and hour < now.hour else standby_percentage * (1.0 - now.minute / 60.0 if day == 0 and hour == now.hour else 1.0)
            if grid_added > 0.0:
                standby_used = 0.0
            # each line leaves out the part of the hour that charges or discharges with a measured curve
            standby_solar_line = standby_used
            if standby_used > 0.0 and (charge_curve or discharge_curve):
                hours_left = 1.0 - now.minute / 60.0 if day == 0 and hour == now.hour else 1.0
                sold_kwh = max(-percentage_sold, 0.0) * efficiency / per_kwh
                rate_kwh = self.discharge_rate_kwh(battery_level, max_kwh_discharging, hours_left)

                def held(house_percentage: float, solar_kwh: float) -> float:
                    # the line clamps at the minimum and maximum: the energy is the one wanted
                    share = standby_curve_share(charge_curve, solar_kwh, solar_kwh, 0.0, 0.0, hours_left)
                    house_kwh = max(-house_percentage, 0.0) * efficiency / per_kwh
                    return max(share, standby_curve_share(discharge_curve, house_kwh, house_kwh, sold_kwh, rate_kwh, hours_left))

                standby_solar_line *= 1.0 - held(percentage_used, solar_taken)
                standby_used *= 1.0 - held(percentage_used_without_solar, 0.0)  # the line without the sun
            standby_without_sun = max(standby_solar_line - kwh_to_percentage(max(solar_surplus - solar_taken, 0.0)), 0.0)
            power_balance = percentage_used + percentage_added + percentage_sold - standby_without_sun
            power_balance_without_solar = percentage_used_without_solar + grid_added + percentage_sold - standby_used

            if (battery_level + power_balance) <= min_level:
                charging_plan[day]["battery_level_flow"][hour] = [min_level]
                power_balance = 0.0
            elif (battery_level + power_balance) >= max_level:
                charging_plan[day]["battery_level_flow"][hour] = [max_level]
                power_balance = 0.0

            if (battery_level + power_balance_without_solar) <= min_level:
                charging_plan[day]["battery_level_flow_without_solar"][hour] = [min_level]
                power_balance_without_solar = 0.0
            elif (battery_level + power_balance_without_solar) >= max_level:
                charging_plan[day]["battery_level_flow_without_solar"][hour] = [max_level]
                power_balance_without_solar = 0.0

            charging_plan[day]["battery_level_flow"][hour].append(power_balance)
            charging_plan[day]["battery_level_flow_without_solar"][hour].append(power_balance_without_solar)

            if sum(charging_plan[day]["battery_level_flow"][hour]) > max_level:
                charging_plan[day]["battery_level_flow"][hour] = [max_level]
            if sum(charging_plan[day]["battery_level_flow_without_solar"][hour]) > max_level:
                charging_plan[day]["battery_level_flow_without_solar"][hour] = [max_level]
            if sum(charging_plan[day]["battery_level_flow"][hour]) < min_level:
                charging_plan[day]["battery_level_flow"][hour] = [min_level]
            if sum(charging_plan[day]["battery_level_flow_without_solar"][hour]) < min_level:
                charging_plan[day]["battery_level_flow_without_solar"][hour] = [min_level]

    def battery_level_flow_prediction_recalc(self, amount_of_days, charging_plan, config, current_hour, efficiency, forecast_type, get_battery_level, kwh_to_percentage, max_kwh_charging, max_kwh_discharging, now, final_recalc=False):
        for day in range(amount_of_days):
            self.battery_level_flow_prediction(charging_plan, config, efficiency, forecast_type, get_battery_level, kwh_to_percentage, max_kwh_charging, max_kwh_discharging, now, day, now.hour if day == 0 else 0, reset_hour=True)

        if not final_recalc:
            return

        hours = 24 - now.hour
        current_battery_level = get_battery_level()
        lowest_timestamp = charging_plan[0]["end_of_day"]
        lowest_battery_level = sum(charging_plan[0]["battery_level_end_of_day"])

        if not self.enabled("use_midnight_battery_level") and 1 in charging_plan:
            tolerance = 3.0
            nextday_lowest_timestamp = lowest_timestamp
            nextday_lowest_battery_level = lowest_battery_level

            for hour in range(24):
                timestamp = charging_plan[1]["start_of_day"] + datetime.timedelta(hours=hour)
                what_day = days_between(current_hour, timestamp)
                loop_hour = timestamp.hour
                if what_day not in charging_plan or loop_hour not in charging_plan[what_day]["battery_level_flow"]:
                    continue
                battery_level = sum(charging_plan[what_day]["battery_level_flow"].get(loop_hour, [0.0]))

                if battery_level > nextday_lowest_battery_level or battery_level <= config["solar"]["powerwall_battery_level_min"]:
                    no_remaining_battery_level_found = False
                    for remaining_hour in range(hour, hour + 3):
                        remaining_timestamp = charging_plan[1]["start_of_day"] + datetime.timedelta(hours=remaining_hour)
                        remaining_what_day = days_between(current_hour, remaining_timestamp)
                        remaining_loop_hour = remaining_timestamp.hour
                        if (
                            remaining_what_day in charging_plan
                            and remaining_loop_hour in charging_plan[remaining_what_day]["battery_level_flow"]
                        ):
                            remaining_battery_level = sum(
                                charging_plan[remaining_what_day]["battery_level_flow"].get(remaining_loop_hour, [0.0])
                            )
                            if remaining_battery_level - nextday_lowest_battery_level > tolerance:
                                no_remaining_battery_level_found = True
                                break
                            if remaining_battery_level < nextday_lowest_battery_level:
                                nextday_lowest_timestamp = remaining_timestamp
                                nextday_lowest_battery_level = remaining_battery_level
                    if no_remaining_battery_level_found:
                        break

                if battery_level < nextday_lowest_battery_level:
                    nextday_lowest_timestamp = timestamp
                    nextday_lowest_battery_level = battery_level

            hours = hours_between(current_hour, nextday_lowest_timestamp) + 1

        battery_level_dict = {now: f"{int(round(current_battery_level, 0))} %"}
        for hour in range(hours):
            timestamp = current_hour.replace(minute=59, second=59, microsecond=0) + datetime.timedelta(hours=hour)
            what_day = days_between(current_hour, timestamp)
            loop_hour = timestamp.hour
            if what_day not in charging_plan or loop_hour not in charging_plan[what_day]["battery_level_flow"]:
                continue
            battery_level = sum(charging_plan[what_day]["battery_level_flow"].get(loop_hour, [0.0]))
            battery_level_dict[timestamp] = f"{int(round(battery_level, 0))} %"
            if battery_level < lowest_battery_level:
                lowest_battery_level = battery_level
                lowest_timestamp = timestamp

        items = list(battery_level_dict.items())
        if not self.enabled("use_midnight_battery_level"):
            while len(items) > 1 and items[-1][1] == items[-2][1]:
                items.pop()
        battery_level_dict = dict(items)

        needed = max(min(lowest_battery_level, config["solar"]["powerwall_battery_level_max"]), config["solar"]["powerwall_battery_level_min"])
        needed = (config["solar"]["powerwall_battery_level_max"] - needed) + config["solar"]["powerwall_battery_level_min"]
        self.set_state("battery_level_needed", int(round(needed, 0)))
        self.set_attr("battery_level_needed", "battery_level_flow_prediction", battery_level_dict)
