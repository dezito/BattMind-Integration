"""Helpers the future-charging rules share: prices, profit, headroom and room in the battery."""
from __future__ import annotations

import datetime

from ....const import MIN_GAIN_PER_KWH, price_decimals, scaled
from ....utils.helpers import average, days_between, hour_in, in_between, reset_time_to_hour
from .._helpers import _running_battery_price


class FutureSupport:
    """Price, profit and battery helpers used by the rules."""

    def add_charging_session_to_day(self, ctx, timestamp, what_day, reason="unknown"):
        ctx.charging_plan[what_day]["charging_sessions"][timestamp] = ctx.charge_hours[timestamp]
        ctx.charging_plan[what_day]["charging_sessions"][timestamp]["reason"] = reason
        # an hour that charges the battery doesn't discharge it in its other periods either: the session is for its own price
        # period (planning.py), and the level forecast and the valuation count no battery use in a charge hour
        discharging = ctx.charging_plan[what_day]["discharge_timestamps"]
        for discharge_timestamp in [item for item in discharging if reset_time_to_hour(item) == reset_time_to_hour(timestamp)]:
            discharging.remove(discharge_timestamp)
        # an hour that charges the battery doesn't also hold discharging back (Profit only / Prioritise by energy cost
        # held it before the charge was planned): the hold's reason and levels would be stale
        held = ctx.charging_plan[what_day]["blocked_discharge_timestamps"]
        for held_timestamp in [item for item in held if item.hour == timestamp.hour]:
            del held[held_timestamp]
        # nor uses old energy or blocks solar charging in its other periods (the storm's charge hours do the same)
        for key in ("force_powerwall_max_hours_old_discharge_timestamps", "blocked_solar_charge_timestamps"):
            entries = ctx.charging_plan[what_day][key]
            for entry in [item for item in entries if reset_time_to_hour(item) == reset_time_to_hour(timestamp)]:
                del entries[entry]

    def apply_taper_to_rules(self, ctx) -> bool:
        """The rules control the battery: the charge hours that ask more than the battery takes (shadow_plan found them with the
        same model as the optimiser) are cut to what it takes, and the plan says so. Returns True when the plan changed.

        Rules add their charge hours in the order of the prices, so an hour can have been planned at a level that a charge before it,
        planned later, has since raised. What is cut is not planned elsewhere: the plan is made again every interval from the real level.
        """
        changed = False
        for hour, allowed in sorted((getattr(self, "rule_taper", None) or {}).items()):
            group = [ts for ts, session in ctx.charge_hours.items() if isinstance(ts, datetime.datetime) and isinstance(session, dict) and reset_time_to_hour(ts) == hour]
            total = sum(ctx.charge_hours[ts]["kWh"] for ts in group)
            if not group or total <= allowed + 0.005:
                continue
            factor = allowed / total
            plan_day = ctx.charging_plan.get(days_between(ctx.current_hour, hour))
            delta_cost = delta_kwh = 0.0
            for ts in group:
                session = ctx.charge_hours[ts]
                kwh = round(session["kWh"] * factor, 2)
                if kwh < 0.1:  # a few Wh is not worth a charge hour: all of it goes
                    delta_cost += session["Cost"] or 0.0  # (None: the hour has no price)
                    delta_kwh += session["kWh"]
                    self._scale_paired_charges(ts, 0.0)
                    del ctx.charge_hours[ts]
                    if plan_day is not None:
                        plan_day["charging_sessions"].pop(ts, None)
                    continue
                if session["Cost"] is not None:
                    cost = round(session["Cost"] * factor, price_decimals(self.config))
                    delta_cost += session["Cost"] - cost
                    session["Cost"] = cost
                delta_kwh += session["kWh"] - kwh
                self._scale_paired_charges(ts, factor)
                session["battery_level"] = round(session["battery_level"] * factor, 2)
                session["kWh"] = kwh
                if isinstance(session.get("reason"), str) and "</details>" in session["reason"]:
                    session["reason"] = session["reason"].replace("</details>", f"<br>{ctx.r('taper_limited', kwh=f'{kwh:.2f}')}</details>", 1)
            if plan_day is not None:
                plan_day["total_cost"] -= delta_cost  # negative at negative prices: never clamped
            ctx.totals[:] = round(ctx.totals[0] - delta_cost, price_decimals(self.config)), round(ctx.totals[1] - delta_kwh, 2)
            changed = True
        return changed

    def apply_discharge_taper_to_rules(self, ctx) -> bool:
        """The rules control the battery: the sale hours that sell more than the battery gives at its level (it discharges more
        slowly when it is nearly empty; shadow_plan found them with the same model as the optimiser) are cut to what it gives,
        and the plan says so. Returns True when the plan changed.

        A rule sizes a sale on the level forecast of when it was planned; a sale planned after it in an earlier hour lowers that
        level. A later hour's sale periods are scaled together to the kWh the battery gives, and no period sells more than its
        share of what the battery gives in the hour (like the optimiser's sale periods); the current hour's periods still to
        come are scaled by the share the battery gives (they may have been sized for more of the hour than is left, which is
        no taper's doing). A period left under min. kWh per sale (per sell period, as the rules check it) is not sold and does
        what the rest of its hour does; an hour with no sale left supplies the house. Min. total profit is not checked again
        (the profit per kWh does not change), except for a sale of buy to sell (user decision): one left under it is not
        sold either. A charge the rule buy to sell bought for the sale is cut by what is no longer
        sold; held hours stay planned. It is one pass: the cut charge starts the sale a little lower again, which the next
        plan (every interval, from the real level) takes into account."""
        changed = False
        for hour, (allowed, share, capacity) in sorted((getattr(self, "rule_discharge_taper", None) or {}).items()):
            plan_day = ctx.charging_plan.get(days_between(ctx.current_hour, hour))
            if plan_day is None:
                continue
            sales = plan_day["force_discharge_timestamps"]
            # only the sale periods still to come
            running = getattr(ctx, "current_sell_price_timestamp", None)
            periods = [ts for ts in sales if reset_time_to_hour(ts) == hour and (running is None or ts >= running)]
            total = sum(sales[ts]["kwh"] for ts in periods)
            if not periods or total <= 0.0:
                continue
            current = hour <= ctx.current_hour
            factor = min(max(share, 0.0), 1.0) if current else min(max(allowed, 0.0) / total, 1.0)
            hour_changed = False
            for ts in periods:
                sale = sales[ts]
                parts = self.price_provider.sell_periods_in_hour(ts) if getattr(self, "price_provider", None) else 1
                kwh = sale["kwh"] * factor if current else min(sale["kwh"] * factor, capacity / parts)
                if kwh >= sale["kwh"] - 0.005:
                    continue
                hour_changed = True
                sold_before = sale["kwh"]
                sale["profit"] *= kwh / sale["kwh"]
                sale["kwh"] = round(kwh, 2)
                # a sale of buy to sell is checked against min. total profit again (user decision): its period is sized on
                # what the battery gives in that period, so in a taper band the cut is the rule, not the exception
                bought = (getattr(self, "rule_paired_charges", None) or {}).get(ts)
                under_profit = bought is not None and bought[2] is sale and sale["profit"] < self.get_min_total_profit() / parts
                if under_profit or sale["kwh"] < max(self.number("min_sell_kwh") / parts, 0.01):
                    del sales[ts]
                    if getattr(self, "rule_paired_charges", None):
                        self._cut_paired_charge(ctx, ts, sale, sold_before, 0.0)
                    continue
                if getattr(self, "rule_paired_charges", None):
                    self._cut_paired_charge(ctx, ts, sale, sold_before, sale["kwh"])
                if isinstance(sale.get("reason"), str) and "</details>" in sale["reason"]:
                    text = ctx.r("discharge_taper_limited", kwh=f"{sale['kwh']:.2f}")
                    sale["reason"] = sale["reason"].replace("</details>", f"<br>{text}</details>", 1)
            if not hour_changed:
                continue
            if not any(reset_time_to_hour(ts) == hour for ts in sales) and hour not in plan_day["discharge_timestamps"]:
                plan_day["discharge_timestamps"].append(hour)
            changed = True
        return changed

    def _scale_paired_charges(self, buy_timestamp, factor: float) -> None:
        """The charge taper scaled a charge session: the part of it bought for a sale scales with it (0.0: the session went)."""
        paired = getattr(self, "rule_paired_charges", None)
        for sell_timestamp, (buy, charged, sale, session) in list((paired or {}).items()):
            if buy == buy_timestamp:
                paired[sell_timestamp] = (buy, round(charged * factor, 2), sale, session)

    def _cut_paired_charge(self, ctx, timestamp, sale, sold_before: float, sold_after: float) -> None:
        """A sale of the rule buy to sell was cut: the charge bought for it is cut by what is no longer sold (the kWh it would
        have delivered, at the loss of a round trip). Another rule's share of the same charge session stays; a session left
        under 0.1 kWh goes, like apply_taper_to_rules, unless a battery level target needs it. Only the session the charge was
        bought in: one that another rule put in its place (a storm charge) is left alone."""
        paired = (getattr(self, "rule_paired_charges", None) or {}).get(timestamp)
        if paired is None or paired[2] is not sale:
            return
        buy_timestamp, charged, _, bought_in = paired
        session = ctx.charge_hours.get(buy_timestamp)
        if session is not bought_in or not isinstance(session, dict) or session.get("kWh", 0.0) <= 0.0:
            return
        cut = min(max(sold_before - sold_after, 0.0) / ctx.efficiency**2, charged, session["kWh"])
        # a battery level target after the charge keeps what it needs of it
        target = bool(getattr(self, "level_target_plan", None))
        spare = self.level_target_spare(ctx, buy_timestamp) if target else float("inf")
        cut = min(cut, spare)
        if cut < 0.005:
            return
        decimals = price_decimals(self.config)
        plan_day = ctx.charging_plan.get(days_between(ctx.current_hour, buy_timestamp))
        kwh = round(session["kWh"] - cut, 2)
        if kwh < 0.1 and session["kWh"] <= spare + 0.005:  # a few Wh is not worth a charge period: all of it goes
            delta_cost, delta_kwh = session["Cost"], session["kWh"]
            del ctx.charge_hours[buy_timestamp]
            if plan_day is not None:
                plan_day["charging_sessions"].pop(buy_timestamp, None)
        else:
            factor = kwh / session["kWh"]
            cost = round(session["Cost"] * factor, decimals)
            delta_cost, delta_kwh = session["Cost"] - cost, session["kWh"] - kwh
            session["battery_level"] = round(session["battery_level"] * factor, 2)
            session["Cost"] = cost
            session["kWh"] = kwh
            if isinstance(session.get("reason"), str) and "</details>" in session["reason"]:
                text = ctx.r("paired_charge_cut", kwh=f"{kwh:.2f}")
                session["reason"] = session["reason"].replace("</details>", f"<br>{text}</details>", 1)
        if target:
            self.level_target_lost(ctx, buy_timestamp, delta_kwh)
        if plan_day is not None:
            plan_day["total_cost"] -= delta_cost  # negative at negative prices: never clamped
        ctx.totals[:] = round(ctx.totals[0] - delta_cost, decimals), round(ctx.totals[1] - delta_kwh, 2)
        self.rule_paired_charges[timestamp] = (buy_timestamp, charged - cut, sale, bought_in)

    def add_charging_to_days(self, ctx, timestamp):
        days = days_between(ctx.now, timestamp)
        for day in range(days, ctx.amount_of_days):
            self.battery_level_flow_prediction(ctx.charging_plan, ctx.config, ctx.efficiency, ctx.forecast_type, ctx.get_battery_level, ctx.kwh_to_percentage, ctx.max_kwh_charging, ctx.max_kwh_discharging, ctx.now, day, timestamp.hour if day == days else 0, reset_hour=True)

    def _get_predicted_battery_cost(self, ctx, day, hour=None):
        """(kWh price, loss, kWh price incl. loss and wear) of the energy in the battery at the end of the hour.

        A running average from now through the planned flow: grid charged kWh come in at the
        charge price, solar at what the surplus would have been sold for, and used/sold kWh
        leave at the average price (the price of what is left doesn't change).
        """
        target = ctx.charging_plan[day]["start_of_day"].replace(hour=23 if hour is None else hour)
        unit = ctx.battery_expenses.get("unit")
        if not isinstance(unit, (int, float)):
            unit = self.battery_unit_price()
        # amounts as kWh charged (AC), like the charging history's unit price
        steps = []
        timestamp = ctx.current_hour
        while timestamp <= target:
            data = ctx.charging_plan.get(days_between(ctx.current_hour, timestamp))
            if data is None:
                break
            flow = data["battery_level_flow"].get(timestamp.hour)
            if flow:
                sessions = [session for ts, session in data["charging_sessions"].items() if reset_time_to_hour(ts) == timestamp]
                grid_kwh = sum(session["kWh"] for session in sessions)
                steps.append((
                    ctx.percentage_to_kwh(sum(flow) - flow[0]) / ctx.efficiency,
                    grid_kwh,
                    # None: a chosen hour without a price (its kWh are then left out of the price of the energy, never free)
                    None if any(session["Cost"] is None for session in sessions)
                    else sum(session["Cost"] for session in sessions) / grid_kwh if grid_kwh > 0.0 else 0.0,
                    self.sell_price_in_hour(ctx, timestamp),
                ))
            timestamp += datetime.timedelta(hours=1)
        start_kwh = ctx.percentage_to_kwh(max(ctx.get_battery_level() - ctx.config["solar"]["powerwall_battery_level_min"], 0.0)) / ctx.efficiency
        raw = _running_battery_price(start_kwh, unit, steps)
        loss_cost = ctx.calc_battery_loss_cost(raw)
        return raw, loss_cost, raw + loss_cost + abs(ctx.config["solar"]["powerwall_wear_cost_per_kwh"])

    def sell_price_in_hour(self, ctx, timestamp):
        """Sell price of the hour (average of its periods), else the predicted solar sell price."""
        hour_timestamp = reset_time_to_hour(timestamp)
        prices, _, _ = self.sell_prices_for_window(ctx, hour_timestamp, hour_timestamp + datetime.timedelta(hours=1))
        if prices:
            return average(list(prices.values()))
        data = ctx.charging_plan.get(days_between(ctx.current_hour, hour_timestamp))
        predicted = data["solar_cost_prediction"] if data else []
        return float(predicted[hour_timestamp.hour]) if hour_timestamp.hour < len(predicted) else 0.0

    def grid_headroom_kwh(self, ctx, timestamp, price=None, until=None):
        """Grid kWh that can be charged at timestamp without pushing solar surplus out of the battery.

        Grid energy stays in the battery until it runs down to min level, so the highest
        predicted level (incl. solar) from the charge hour until then must stay below max.
        With price: solar first is soft - when the solar surplus that would be pushed out is
        sold for more than the grid kWh costs (e.g. negative buy prices), it may be pushed out.
        until (the full charge's deadline hour): the levels after that hour don't count.
        """
        minimum = ctx.config["solar"]["powerwall_battery_level_min"]
        maximum = ctx.config["solar"]["powerwall_battery_level_max"]
        highest = minimum
        loop_timestamp = reset_time_to_hour(timestamp)
        while (data := ctx.charging_plan.get(days_between(ctx.current_hour, loop_timestamp))) is not None:
            if until is not None and loop_timestamp > until:
                break
            flow = data["battery_level_flow"].get(loop_timestamp.hour)
            if flow:
                level = sum(flow)
                if (
                    price is not None and loop_timestamp > timestamp and level >= maximum - 0.01
                    and self.solar_surplus_in_hour(ctx.charging_plan, ctx.current_hour, loop_timestamp) > 0.0
                    and self.sell_price_in_hour(ctx, loop_timestamp) - price >= max(ctx.get_min_profit_per_kwh(), scaled(ctx.config, MIN_GAIN_PER_KWH))
                ):
                    # the battery is full of solar from here on anyway, the pushed out solar is sold well
                    break
                highest = max(highest, level, flow[0])
                if loop_timestamp > timestamp and level <= minimum + 0.01:
                    break
            loop_timestamp += datetime.timedelta(hours=1)
        return ctx.percentage_to_kwh(max(maximum - highest, 0.0)) / ctx.efficiency

    def charge_kwh_profit(self, ctx, charge_price, use_price):
        """Profit per kWh charged at charge_price and used/sold at use_price, after loss and wear."""
        return use_price - (charge_price + ctx.calc_battery_loss_cost(charge_price) + abs(ctx.config["solar"]["powerwall_wear_cost_per_kwh"]))

    def is_profitable(self, ctx, kwh_profit, kwh, periods_in_hour=1, sale=False):
        """min_profit_per_kwh, and for a sale to the grid also min_total_profit (per hour, split over the price periods)."""
        if kwh_profit < ctx.get_min_profit_per_kwh():
            return False
        return not sale or kwh_profit * kwh >= self.get_min_total_profit() / periods_in_hour

    def allow_discharge(self, ctx, timestamp):
        """The battery has to be allowed to discharge in this hour (the charged kWh are used in it, or it sells).

        With 15 min prices the timestamp can be a period of the hour: the hour is what counts."""
        data = ctx.charging_plan.get(days_between(ctx.current_hour, timestamp))
        if data is None or hour_in(timestamp, data["charging_sessions"]):
            return
        held = data["blocked_discharge_timestamps"]
        for held_timestamp in [item for item in held if item.hour == timestamp.hour]:
            del held[held_timestamp]
        if not hour_in(timestamp, data["discharge_timestamps"]):
            data["discharge_timestamps"].append(reset_time_to_hour(timestamp))

    def sale_blocked_by_hold(self, ctx, data, timestamp):
        """With a reserve for the house a sale rule leaves an hour alone that holds the battery back.

        The level forecast has no house use in a held hour, and a sale there would make the hour a discharge hour
        afterwards (the house uses the battery): the battery would end under the reserve. Without a reserve the sale
        wins over the hold (its energy is worth more than saving it). The reserve counts above the minimum level, like
        everywhere else (max(level_min, reserve))."""
        reserve = self.usage_reserve_level() > ctx.config["solar"]["powerwall_battery_level_min"]
        return reserve and hour_in(timestamp, data["blocked_discharge_timestamps"])

    def uncovered_kwh(self, ctx, day, hour):
        """Grid kWh to charge (incl. loss) for the consumption the battery/solar doesn't cover in the current plan."""
        minimum = ctx.config["solar"]["powerwall_battery_level_min"]
        flow = ctx.charging_plan[day]["battery_level_flow"].get(hour)
        prediction = ctx.charging_plan[day]["hour_cost_prediction"][ctx.forecast_type].get(hour)
        if not flow or prediction is None:
            return 0.0
        timestamp = ctx.charging_plan[day]["start_of_day"].replace(hour=hour)
        discharging = timestamp in ctx.charging_plan[day]["discharge_timestamps"]
        if self.solar_surplus_in_hour(ctx.charging_plan, ctx.current_hour, timestamp) > 0.0 or (discharging and sum(flow) > minimum + 0.01):
            return 0.0
        covered = ctx.percentage_to_kwh(max(flow[0] - minimum, 0.0)) * ctx.efficiency if discharging else 0.0
        return max(prediction["kwh"] - covered, 0.0) / ctx.efficiency**2

    def charging_window(self, ctx, day):
        from_timestamp = ctx.charging_plan[day]["start_of_day"] - datetime.timedelta(hours=6) if day > 0 else ctx.charging_plan[day]["start_of_day"]
        return from_timestamp, ctx.charging_plan[day]["end_of_day"]

    def other_day_text(self, ctx, day, what_day):
        if what_day != day:
            return f"<br><center>**({ctx.charging_plan[day]['start_of_day'].date().strftime('%d/%m')})**</center>"
        return ""

    def lowest_battery_level_until_next_charge(self, ctx, day):
        """Lowest level from the end of the day until the battery is empty or full again.

        Scans every following day of the plan (days_to_predict): with a big battery or a low
        consumption the energy lasts longer than one day. Once the battery is full again
        (solar/grid), energy sold before that is refilled, so the scan stops there.
        """
        minimum = ctx.config["solar"]["powerwall_battery_level_min"]
        maximum = ctx.config["solar"]["powerwall_battery_level_max"]
        lowest_timestamp = ctx.charging_plan[day]["end_of_day"]
        lowest_battery_level = sum(ctx.charging_plan[day]["battery_level_end_of_day"])
        using_next_day = False
        if not self.enabled("use_midnight_battery_level"):
            for next_day in range(day + 1, ctx.amount_of_days):
                for hour in range(24):
                    battery_level = ctx.charging_plan[next_day]["battery_level_flow"].get(hour)
                    if not battery_level:
                        continue
                    battery_level = sum(battery_level)
                    if battery_level >= maximum - 0.01:
                        return lowest_timestamp, lowest_battery_level, using_next_day
                    if battery_level < lowest_battery_level:
                        using_next_day = True
                        lowest_battery_level = battery_level
                        lowest_timestamp = ctx.charging_plan[next_day]["start_of_day"].replace(hour=hour)
                    if lowest_battery_level <= minimum + 0.01:
                        return lowest_timestamp, lowest_battery_level, using_next_day
        return lowest_timestamp, lowest_battery_level, using_next_day

    def sell_prices_for_window(self, ctx, from_timestamp, to_timestamp):
        """What a sold kWh is worth per sell period (see sell_value - can be negative with a fixed price)."""
        sell_price = ctx.config["solar"]["production_price"]
        using_grid_sell_price = sell_price == -1.0
        prices = {
            ts: price if using_grid_sell_price else round(self.sell_value(price), price_decimals(ctx.config))
            for ts, price in ctx.grid_sell_prices.items() if in_between(ts, from_timestamp, to_timestamp)
        }
        return prices, sell_price, using_grid_sell_price

    def room_until(self, ctx, from_timestamp, to_timestamp):
        """Grid kWh that fit in the battery from from_timestamp until (excl.) to_timestamp."""
        highest = ctx.config["solar"]["powerwall_battery_level_min"]
        loop_timestamp = reset_time_to_hour(from_timestamp)
        while loop_timestamp < to_timestamp:
            data = ctx.charging_plan.get(days_between(ctx.current_hour, loop_timestamp))
            flow = data["battery_level_flow"].get(loop_timestamp.hour) if data else None
            if flow:
                highest = max(highest, sum(flow), flow[0])
            loop_timestamp += datetime.timedelta(hours=1)
        return ctx.percentage_to_kwh(max(ctx.config["solar"]["powerwall_battery_level_max"] - highest, 0.0)) / ctx.efficiency
