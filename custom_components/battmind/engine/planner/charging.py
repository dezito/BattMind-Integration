"""Helpers of the charging plan: solar, available kWh and adding charge hours."""
from __future__ import annotations

import datetime
import logging

from ...const import price_decimals
from ...utils.grid_hours import CLOSED
from ...utils.helpers import days_between, hour_in, reset_time_to_hour

_LOGGER = logging.getLogger(__name__)

# the smallest charge a whole hour's kWh is split into (split_hour_charge): a charge of a few Wh would switch the battery
# to grid charging for a whole planning interval
SPLIT_MIN_KWH = 0.1


class ChargingHours:
    """Helpers of the charging plan: solar, available kWh and adding charge hours."""

    def solar_surplus_in_hour(self, charging_plan, current_hour, timestamp):
        """Predicted solar surplus (after the house consumption) in this hour, also when it is sold."""
        if not self.enabled("solar_charging"):
            return 0.0
        data = charging_plan.get(days_between(current_hour, timestamp))
        if data is None:
            return 0.0
        solar = data["solar_kwh_prediction"]
        return solar[timestamp.hour] if timestamp.hour < len(solar) else 0.0

    def taper_rate_at(self, charging_plan, current_hour, timestamp, max_kwh_charging):
        """kWh per hour the battery takes in the hour of timestamp: the charge rate, or less where the battery tapers (utils/taper.py)
        at the battery level the plan has when the hour starts (the level now for the hour that is going on)."""
        if not self.charge_taper():
            return max_kwh_charging
        hour = reset_time_to_hour(timestamp)
        if hour <= current_hour:
            level = self.get_battery_level()
        else:
            before = hour - datetime.timedelta(hours=1)
            data = charging_plan.get(days_between(current_hour, before))
            flow = data["battery_level_flow"].get(before.hour) if data else None
            level = sum(flow) if flow else None
        return self.charge_rate_kwh(level, max_kwh_charging)

    def discharge_rate_at(self, charging_plan, current_hour, timestamp, max_kwh_discharging, added_level=0.0, hours=1.0):
        """kWh the battery gives in the first `hours` (the whole hour by default) of the hour of timestamp: the discharge power, or
        less where it tapers at a low level (utils/discharge_taper.py), from the level the plan has when the hour starts (the level
        now for the hour that is going on). Without a known level the slowest band counts: an unknown level never promises the
        full power.

        added_level: % the caller adds before the hour itself (a charge paired with the sale is not in the plan's level yet).
        hours: a part of the hour (one price period of 15-minute prices) is walked down through the bands for that time only,
        not taken as a share of the whole hour, which would count the lower bands the rest of the hour reaches."""
        caps = self.discharge_taper()
        if not caps:
            return abs(max_kwh_discharging) * hours
        hour = reset_time_to_hour(timestamp)
        if hour <= current_hour:
            level = self.get_battery_level_or_none()
        else:
            before = hour - datetime.timedelta(hours=1)
            data = charging_plan.get(days_between(current_hour, before))
            flow = data["battery_level_flow"].get(before.hour) if data else None
            level = sum(flow) if flow else None
        if level is None:
            return min(abs(max_kwh_discharging), *(cap for _, cap in caps)) * hours
        return self.discharge_rate_kwh(level + added_level, max_kwh_discharging, hours)

    def slowest_charge_kwh(self, max_kwh_charging):
        """The least the battery takes in an hour anywhere in its range (the lowest cap of the bands that taper)."""
        # not below a tenth of the rate: a cap that low would make the rules look for hours without end
        return max(min([max_kwh_charging, *(cap for _, cap in self.charge_taper())]), 0.1 * max_kwh_charging)

    def solar_kwh_in_hour(self, charging_plan, current_hour, max_kwh_charging, timestamp):
        """Predicted solar surplus charging the battery in this hour (0 when blocked/disabled)."""
        data = charging_plan.get(days_between(current_hour, timestamp))
        if data is None or hour_in(timestamp, data["blocked_solar_charge_timestamps"]):
            return 0.0
        return min(self.solar_surplus_in_hour(charging_plan, current_hour, timestamp), self.taper_rate_at(charging_plan, current_hour, timestamp, max_kwh_charging))

    def period_has_ended(self, timestamp) -> bool:
        """The buy price period starting at timestamp is over: nothing can be charged in it any more (the quarters of the
        hour going on that have passed). Without a price provider the hour is the period, as before."""
        if self.price_provider is None:
            return False
        now = self.now().replace(tzinfo=None)
        if timestamp >= reset_time_to_hour(now) + datetime.timedelta(hours=1):
            return False
        return self.price_provider.buy_period_end(timestamp) <= now

    def period_share_left(self, timestamp) -> float:
        """The part of the buy price period starting at timestamp that is still to come: 1.0 for a period that has not begun,
        0.0 for one that is over, the minutes left of the period going on (an hour on hourly prices, a quarter on 15 minute
        prices). The period going on can only take that part of what a whole period takes. Without a price provider 1.0."""
        if self.price_provider is None:
            return 1.0
        now = self.now().replace(tzinfo=None)
        if timestamp >= now:
            return 1.0
        end = self.price_provider.buy_period_end(timestamp)
        if end <= now:
            return 0.0
        return (end - now) / (end - timestamp)

    def hour_share_left(self, timestamp) -> float:
        """The part of the hour of timestamp that is still to come (1.0 for a later hour). The solar surplus of the hour going
        on is already only that of its minutes left, so a period's capacity takes off its share of it: the rate times the time
        left less the solar left, like the optimiser (max charge x fraction - solar)."""
        if self.price_provider is None:
            return 1.0
        now = self.now().replace(tzinfo=None)
        hour = reset_time_to_hour(timestamp)
        if hour >= now:
            return 1.0
        end = hour + datetime.timedelta(hours=1)
        return max((end - now) / (end - hour), 0.0)

    def _solar_per_period_hour(self, solar: float, timestamp) -> float:
        """The solar surplus of the hour as if the whole hour were left (what a whole period's share of it is)."""
        left = self.hour_share_left(timestamp)
        return solar / left if left > 0.0 else 0.0

    def periods_of_hour_by_price(self, ctx, timestamp):
        """The price periods of the hour of timestamp that have not ended, cheapest first (the earlier one on the same
        price). One period on hourly prices; an hourly price repeated over the periods of its hour gives all of them."""
        hour = reset_time_to_hour(timestamp)
        periods = [
            (price, other) for other, price in ctx.grid_prices.items()
            # a period that is over can no longer be charged in
            if hour <= other < hour + datetime.timedelta(hours=1) and not self.period_has_ended(other)
        ]
        return [other for _price, other in sorted(periods)]

    def split_hour_charge(self, ctx, hour, kwh: float, hour_price: float) -> list[tuple[datetime.datetime, float, float]]:
        """The grid kWh planned for a whole hour, put in the cheapest price periods of the hour that have not ended:
        [(period, kWh, price of the period)]. A period takes its share of what the hour takes (the charge rate where the
        battery tapers, less the solar surplus), like kwh_available_in_hour; what is left when every period is full is
        spread over them in proportion to what each takes (the hour got more than its periods take, e.g. the part of the
        hour that is over). The period going on takes only the part of it that is left (period_share_left).
        A remainder of less than SPLIT_MIN_KWH goes to the period before it, so no period gets a charge of a few Wh; a
        period that takes less than that itself is filled with what it takes (where the battery tapers).

        An hour with one price period (hourly prices, an hour filled from the price history) stays one entry at the
        hour's price, and so does an hour without prices of its own."""
        periods = self.periods_of_hour_by_price(ctx, hour)
        count = self.charge_periods_in_hour(hour)
        if not periods or (count == 1 and periods == [hour]):
            return [(hour, kwh, hour_price)]
        rate = self.taper_rate_at(ctx.charging_plan, ctx.current_hour, hour, ctx.max_kwh_charging)
        solar = self._solar_per_period_hour(self.solar_kwh_in_hour(ctx.charging_plan, ctx.current_hour, ctx.max_kwh_charging, hour), hour)
        capacity = max(rate - solar, 0.0) / count
        capacities = {period: capacity * self.period_share_left(period) for period in periods}
        slots = [(period, capacities[period]) for period in periods]
        # the time of a battery level target inside the hour: what the target needs goes in the periods before it (cheapest first),
        # the rest in the cheapest of what is left. A rest too small for a charge of its own is charged before the time too
        until, needed = self.level_target_split(hour) or (None, 0.0)
        if until is not None:
            first = []
            missing = needed if kwh - needed >= SPLIT_MIN_KWH else kwh
            for period in periods:
                part = min(capacities[period] * self._share_before(period, until), missing)
                first.append((period, part))
                missing -= part
            slots = first + [(period, capacities[period] - part) for period, part in first]
        parts: dict = {}
        left = kwh
        for period, room in slots:
            if left <= 1e-9:
                break
            if room <= (0.0 if until is None else 1e-9):
                continue
            part = min(room, left)
            if part < SPLIT_MIN_KWH and part < room - 1e-9 and parts and until is None:
                break  # the remainder goes to the period before it
            parts[period] = parts.get(period, 0.0) + part
            left -= part
        if left > 1e-9:
            if parts and left < SPLIT_MIN_KWH:
                last = next(reversed(parts))
                parts[last] += left
            else:
                total = sum(capacities.values())
                for period in periods:
                    share = capacities[period] / total if total > 0.0 else 1.0 / len(periods)
                    parts[period] = parts.get(period, 0.0) + left * share
        return [(period, part, ctx.grid_prices[period]) for period, part in sorted(parts.items())]

    def _share_before(self, period, until) -> float:
        """The part of what is left of a price period that comes before a time."""
        start = max(period, self.now().replace(tzinfo=None))
        end = self.price_provider.buy_period_end(period) if self.price_provider else period + datetime.timedelta(hours=1)
        return min(max((until - start) / (end - start), 0.0), 1.0) if end > start else 0.0

    def charge_periods_in_hour(self, timestamp) -> int:
        """Price periods in the hour of timestamp (4 with 15 min prices): each takes its share of the charge power."""
        return max(self.price_provider.buy_periods_in_hour(timestamp), 1) if self.price_provider else 1

    def kwh_available_in_hour(self, charge_hours, charging_plan, current_hour, max_kwh_charging, hour):
        """Grid charging capacity left in the price period starting at hour - solar surplus charges first.

        A period of 15 minutes takes a quarter of what the hour takes at the charge power, so the periods of
        an hour together never plan more than the charge power allows."""
        if self.grid_hour_decision(hour) in CLOSED:
            return True, 0.0  # a quiet hour, or one the user has closed (engine/grid_hours.py): full, like an hour the sun fills
        hour_in_charge_hours = False
        kwh_available = max_kwh_charging
        try:
            periods = self.charge_periods_in_hour(hour)
            # where the battery tapers, the hour takes less than the charge rate (the periods share what it takes)
            kwh = self.taper_rate_at(charging_plan, current_hour, hour, max_kwh_charging) / periods
            solar = self._solar_per_period_hour(self.solar_kwh_in_hour(charging_plan, current_hour, max_kwh_charging, hour), hour)
            kwh_available = max(kwh - solar / periods, 0.0)
            if self.period_has_ended(hour):
                # a quarter of the hour going on that is over: it is full, like an hour the sun fills
                return True, 0.0
            # the period going on has only its minutes left
            kwh_available *= self.period_share_left(hour)
            data = charging_plan.get(days_between(current_hour, hour))
            if data is not None and hour_in(hour, data["force_discharge_timestamps"]) and hour not in charge_hours:
                # selling in this hour - the battery can't charge at the same time
                kwh_available = 0.0
            if hour in charge_hours:
                hour_in_charge_hours = True
                kwh_available -= charge_hours[hour]["kWh"]
            elif kwh_available <= 0.0:
                # the sun uses the whole charge rate, treat it like a full charge hour
                hour_in_charge_hours = True
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("kwh_available_in_hour(%s): %s", hour, err)
        return hour_in_charge_hours, kwh_available

    def add_to_charge_hours(self, charge_hours, config, efficiency, kwh_to_percentage, max_kwh_charging, name, percentage_to_kwh, valuta_kwh, kwh_needed, total_cost, total_kwh, hour, price, kwh_available, battery_level=None, rules=None):
        rules = list(rules or [])
        min_charging_kwh_cron = 0.0
        min_charging_kwh_ev = 0.0
        try:
            min_charging_kwh_cron = config["cron_interval"] / 60 * max_kwh_charging / 2
        except Exception:  # noqa: BLE001
            pass
        try:
            min_charging_kwh_ev = self.battery_size_used()[0] / 100 / 2
        except Exception:  # noqa: BLE001
            pass

        battery_level_added = False
        cost = 0.0
        try:
            periods = self.charge_periods_in_hour(hour)  # 4 with 15 min prices: a period takes its share of the hour
            kwh = max_kwh_charging / periods
            min_charging_kwh = max(min(min_charging_kwh_cron, min_charging_kwh_ev), 0.2) / periods
            # the period going on takes only what is left of it, and so does the least worth a session: a session planned for it
            # is kept until the period ends instead of being dropped for its last minutes
            min_charging_kwh *= self.period_share_left(hour)
            price = float(price)
            kwh_needed = float(kwh_needed)

            if battery_level:
                battery_level_diff = round(
                    config["solar"]["powerwall_battery_level_max"] - (battery_level + kwh_to_percentage(kwh) * efficiency), 2
                )
                kwh_diff = round(percentage_to_kwh(battery_level_diff) / efficiency, 2)
                if kwh_diff < 0.0:
                    kwh = max(kwh + kwh_diff, 0.0)

            kwh = min(kwh, kwh_available)

            if kwh > min_charging_kwh:
                if hour not in charge_hours:
                    charge_hours[hour] = {"Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "Price": round(price, price_decimals(config))}

                if (kwh_needed - kwh) < 0.0:
                    kwh = kwh_needed
                    kwh_needed = 0.0
                else:
                    kwh_needed = round(kwh_needed - kwh, 2)

                cost = kwh * price
                total_cost = total_cost + cost
                battery_level_added = kwh_to_percentage(kwh) * efficiency

                charge_hours[hour]["Cost"] = round(charge_hours[hour]["Cost"] + cost, price_decimals(config))
                charge_hours[hour]["kWh"] = round(charge_hours[hour]["kWh"] + kwh, 2)
                charge_hours[hour]["battery_level"] = round(charge_hours[hour]["battery_level"] + battery_level_added, 2)
                total_kwh = round(total_kwh + kwh, 2)

                if not rules:
                    rules.append("no_rule")
                for rule in rules:
                    if rule not in charge_hours[hour]:
                        charge_hours[hour][rule] = True
                _LOGGER.debug(
                    "Adding %s %s %s %s%% %skWh with keys %s",
                    hour, price, valuta_kwh, charge_hours[hour]["battery_level"], charge_hours[hour]["kWh"], rules,
                )
        except Exception as err:  # noqa: BLE001
            message = (
                f"Error adding to charge hours kwh_needed:{kwh_needed} total_cost:{total_cost} total_kwh:{total_kwh} "
                f"hour:{hour} price:{price} kwh_available:{kwh_available} battery_level:{battery_level} rules:{rules} error:{err}"
            )
            _LOGGER.error(message)
            self.notify(message, title=f"{self.title} error", notification_id=f"{name}_add_to_charge_hours_error_{hour}")

        return kwh_needed, total_cost, total_kwh, battery_level_added, cost
