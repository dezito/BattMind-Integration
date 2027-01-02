"""A reserve for the house that follows how far the consumption forecast is off (switch forecast_error_reserve).

Decided with the user:
 * Off by default. With the switch off the reserve is exactly the user's number usage_reserve and nothing here runs.
 * It only holds back sales, as usage_reserve does: the plan never buys power to fill it, and the house may always use the energy.
 * It covers the next RESERVE_HOURS hours of house use: the forecast kWh of those hours that the sun does not cover, times how far
   the forecast was off (the storm warning's buffer: the relative error of the forecast type in use over the last days, at least
   STORM_MIN_BUFFER, at most STORM_MAX_BUFFER; an error that is not known is never taken as none).
 * It is one level for the whole plan, worked out when the plan is made (reserve_setup()) from the first hours of the forecast. A
   sale later in the plan keeps the level of now, not of its own hours: the plan is made again every time the hour or the
   measurements change.
 * The effective reserve is the larger of the user's number and the lowest battery level plus the extra, at most the highest level.
 * The score keeps the user's own number (engine/analysis/recording.py), so it shows what the extra safety cost. The what-if
   replay has no measurements and keeps the user's number too (ReplayInputs).
"""
from __future__ import annotations

import datetime

from ..utils.helpers import days_between

RESERVE_HOURS = 12  # hours of house use the extra reserve covers


def extra_reserve_percent(need_kwh: float, buffer: float, efficiency: float, battery_size: float) -> float:
    """The battery level (%) to hold back for a forecast that is off: the buffer's part of the need.

    need_kwh: forecast house use the battery has to cover; buffer: how far the forecast was off, as a part of the use; the battery
    gives 1/efficiency kWh for every kWh it delivers. No need, buffer, efficiency or battery gives 0.
    """
    if need_kwh <= 0.0 or buffer <= 0.0 or efficiency <= 0.0 or battery_size <= 0.0:
        return 0.0
    return need_kwh * buffer / efficiency / battery_size * 100.0


def reserve_floor(extra_percent: float, level_min: float, level_max: float) -> float:
    """The level (%) the extra reserve keeps: the lowest level plus the extra, never more than the highest level."""
    return min(level_min + extra_percent, level_max)


class ForecastReserve:
    """The engine part: the reserve of the plan, and what the rules, the optimiser and the battery read."""

    def forecast_error_buffer(self) -> tuple[float, str]:
        """(buffer, source): how far the consumption forecast of the type in use was off over the last days (engine/storm.py)."""
        return self.storm_buffer()

    def reserve_setup(self, ctx) -> None:
        """Work out the reserve of this plan before the rules run (None without the switch, a battery or a battery range)."""
        self.reserve_state = None
        if not self.enabled("forecast_error_reserve"):
            return
        solar = self.config["solar"]
        minimum, maximum = solar["powerwall_battery_level_min"], solar["powerwall_battery_level_max"]
        size = self.battery_size_used()[0]
        if size <= 0.0 or ctx.efficiency <= 0.0 or maximum <= minimum:
            return
        need, complete = 0.0, True
        left = max(1.0 - ctx.now.minute / 60.0, 0.05)  # the part of the current hour that is left (as in the plan's hours)
        correction = ctx.charging_plan[0]["hour_cost_prediction"].get("correction_factor", 1.0)
        for step in range(RESERVE_HOURS + 1):
            # the window is RESERVE_HOURS from now: what is left of this hour, whole hours, and the part of the last one that makes up the rest
            weight = left if step == 0 else (ctx.now.minute / 60.0 if step == RESERVE_HOURS else 1.0)
            if weight <= 0.0:
                continue
            timestamp = ctx.current_hour + datetime.timedelta(hours=step)
            data = ctx.charging_plan.get(days_between(ctx.current_hour, timestamp))
            if data:
                prediction = data["hour_cost_prediction"][ctx.forecast_type].get(timestamp.hour)
                kwh = prediction["kwh"] if prediction else None
            else:  # past the planned days (days_to_predict 1 late in the day): the same forecast of that hour of the day
                prediction = None
                kwh = self.consumption_forecast_kwh(timestamp, ctx.forecast_type, correction)
                # the caution with the solar forecast took the surplus of the hour, but the sun still covers a part (as in the plan)
                part = self.solar_house_left(days_between(ctx.current_hour, timestamp)).get(timestamp.hour)
                if part is not None:
                    normal = self.consumption_forecast_kwh(timestamp, ctx.forecast_type, correction, with_extra=False)
                    prediction, kwh = {"sun_covers": 1.0 - part, "gross_kwh": kwh}, kwh - normal * (1.0 - part)
            # a forecast of 0 kWh is no forecast (the planner gives 0 to an hour it has no history for): the need is then at least this much
            covered = prediction is not None and prediction.get("sun_covers") and prediction["gross_kwh"] > 0.0
            if (kwh is None or kwh <= 0.0) and not covered:
                complete = False
                continue
            if self.sun_covers_the_house(ctx, timestamp):
                continue  # the sun covers the house: the battery is not used
            need += kwh * weight
        buffer, source = self.forecast_error_buffer()
        extra = extra_reserve_percent(need, buffer, ctx.efficiency, size)
        self.reserve_state = {
            "floor": reserve_floor(extra, minimum, maximum),
            "extra_percent": extra,
            "need_kwh": need,
            "buffer": buffer,
            "buffer_from": source,
            "complete": complete,
        }

    def sun_covers_the_house(self, ctx, timestamp: datetime.datetime) -> bool:
        """The solar prediction has a surplus in the hour: the house uses the sun, not the battery.

        An hour past the planned days (days_to_predict 1 late in the day) is not in the plan, but the prediction is made for one day more.
        """
        day = days_between(ctx.current_hour, timestamp)
        if day in ctx.charging_plan:
            return self.solar_surplus_in_hour(ctx.charging_plan, ctx.current_hour, timestamp) > 0.0
        if not self.enabled("solar_charging"):
            return False
        solar = self.solar_prediction_db.get(day, {}).get("total", [])
        if timestamp.hour >= len(solar) or solar[timestamp.hour] <= 0.0:
            return False
        # a period of extra consumption takes the surplus first (as in the plan: engine/extra_consumption.py)
        correction = ctx.charging_plan[0]["hour_cost_prediction"].get("correction_factor", 1.0) if ctx.charging_plan.get(0) else 1.0
        extra = (
            self.consumption_forecast_kwh(timestamp, ctx.forecast_type, correction)
            - self.consumption_forecast_kwh(timestamp, ctx.forecast_type, correction, with_extra=False)
        )
        return solar[timestamp.hour] > extra

    def usage_reserve_level(self) -> float:
        """The reserve (%) the plan and the battery keep for the house: the user's number, or the extra reserve when it is higher.

        Every reader of usage_reserve in the plan and in what the battery runs goes through this one method, so the plan sells to the
        level the battery stops at. Without the switch, or before the first plan has made the reserve, it is the user's number.
        """
        number = self.number("usage_reserve")
        state = self.reserve_state
        if not self.enabled("forecast_error_reserve") or not state:
            return number
        return max(number, state["floor"])

    def reserve_hash(self):
        """What the reserve depends on that the plan inputs do not hold already: the measured error (only with the switch on)."""
        return self.forecast_error_buffer() if self.enabled("forecast_error_reserve") else None

    def reserve_summary(self) -> dict | None:
        """The attribute usage_reserve of the action sensor: the reserve the plan keeps and where it comes from. None without the extra."""
        state = self.reserve_state
        if not state or not self.enabled("forecast_error_reserve"):
            return None
        return {
            "level": round(self.usage_reserve_level(), 1),
            "extra_percent": round(state["extra_percent"], 1),
            "buffer_percent": round(state["buffer"] * 100.0),
            "buffer_from": state["buffer_from"],
            "need_kwh": round(state["need_kwh"], 2),
            "hours": RESERVE_HOURS,
            "complete": state["complete"],  # False: an hour of the 12 has no forecast, so the need is at least this much
        }
