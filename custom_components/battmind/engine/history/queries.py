"""Charging history queries and the cost of the energy in the battery."""
from __future__ import annotations

import logging

from ...prices.intervals import hourly_price_averages
from ...utils.helpers import reset_time_to_hour
from ...utils.power import charge_shares

_LOGGER = logging.getLogger(__name__)


# what the price intervals of an hour add up
FLOW_SUMS = (
    "home_consumption_kwh", "solar_production_kwh", "home_consumption_without_solar_kwh", "grid_consumption_kwh",
    "charge_kwh", "solar_charge_kwh", "discharge_kwh", "charge_cost", "discharge_cost", "savings", "cost_without_all", "use_kwh",
)


def hour_flows(data: dict, hours: float, buy_price: float, sell_price: float, battery_price: float) -> dict:
    """The energy (kWh) and money of a window of `hours` hours from its average power (W), at one buy and sell price."""
    home_consumption_kwh = data["power_consumption"] / 1000.0 * hours
    charge_kwh = data["powerwall_charging_consumption"] / 1000.0 * hours
    discharge_kwh = data["powerwall_discharging_consumption"] / 1000.0 * hours
    solar_production_kwh = data["solar_production"] / 1000.0 * hours

    home_consumption_without_solar_kwh = max(home_consumption_kwh - solar_production_kwh, 0.0)
    # the use of the house itself: the house meter less the ignored consumers (a car, a heat pump the user left out), like the score
    use_kwh = max(home_consumption_kwh - max(float(data.get("ignored_consumption") or 0.0), 0.0) / 1000.0 * hours, 0.0)
    grid_consumption_kwh = home_consumption_kwh - (discharge_kwh + solar_production_kwh)

    charge_grid_share_pct, solar_charge_share_pct = charge_shares(data)
    charge_price = buy_price * charge_grid_share_pct + sell_price * solar_charge_share_pct
    # every kWh out of the battery costs what the energy in it cost (user decision: not a part of it at the sell price)
    discharge_price = battery_price if discharge_kwh > 0.0 else 0.0
    # without the battery: what it delivered to the house would have been bought, what went beyond the house was sold
    used_in_house_kwh = min(discharge_kwh, home_consumption_without_solar_kwh)
    home_consumption_cost = used_in_house_kwh * buy_price
    sell_consumption_revenue = (discharge_kwh - used_in_house_kwh) * sell_price
    return {
        "home_consumption_kwh": home_consumption_kwh,
        "solar_production_kwh": solar_production_kwh,
        "home_consumption_without_solar_kwh": home_consumption_without_solar_kwh,
        "grid_consumption_kwh": grid_consumption_kwh,
        "charge_kwh": charge_kwh,
        "solar_charge_kwh": charge_kwh * solar_charge_share_pct,
        "discharge_kwh": discharge_kwh,
        "charge_price": charge_price,
        "discharge_price": discharge_price,
        "charge_cost": charge_price * charge_kwh,
        "discharge_cost": discharge_price * discharge_kwh,
        "savings": (home_consumption_cost + sell_consumption_revenue) - (discharge_kwh * discharge_price),
        # what the house's use (the meter of the house without the ignored consumers) would have cost with neither solar panels nor
        # battery: all of it bought at the buy price. Not "home_consumption_without_solar_kwh": that still has the sun's surplus
        "use_kwh": use_kwh,
        "cost_without_all": use_kwh * buy_price,
    }


class HistoryQueries:
    """Charging history queries and the cost of the energy in the battery."""

    def charging_history(self, timestamp=None, save_db=True, rules=None, battery_kwh_price=None, recorded_prices=None) -> dict:
        """The charging history of the hour of timestamp (rules: the rules of the hour, battery_kwh_price: the price of the
        battery energy then, recorded_prices: the "prices" of the recorded hour (buy and sell price); they default to the
        ones of now, a recalculation of an old hour passes the recorded ones)."""
        if not self.battery_expenses or save_db:
            self.current_battery_level_expenses()

        start = reset_time_to_hour(timestamp if timestamp is not None else self.now())
        end = start.replace(minute=59, second=59, microsecond=0)
        _LOGGER.debug("Calculating charging history for period: %s-%s", start, end.strftime("%H:%M:%S"))

        powerwall_kwh_price = battery_kwh_price if isinstance(battery_kwh_price, (int, float)) else self.battery_expenses.get("unit_with_loss_and_wear")
        recorded = isinstance(recorded_prices, dict) and all(isinstance(recorded_prices.get(key), (int, float)) for key in ("buy_price", "sell_price"))
        try:
            buy_list, sell_list = self.get_grid_prices(), self.get_sell_prices()
        except Exception:  # noqa: BLE001
            if not recorded:
                raise
            buy_list, sell_list = {}, {}
        slots = self.price_slots(start, buy_list, sell_list)
        if recorded and slots and any(slot[3] is None or slot[4] is None for slot in slots):
            slots = None  # the interval prices of the hour are gone: the recorded figures of the hour stand

        buy_price, sell_price = hourly_price_averages(buy_list).get(start), hourly_price_averages(sell_list).get(start)
        if recorded and not slots:
            # the prices of the hour as recorded (the price lists only hold today and later); the recorded sell price is
            # already what a sold kWh is worth (sell_value), so it is not converted again
            buy_price, sell_price = recorded_prices["buy_price"], recorded_prices["sell_price"]
        elif buy_price is None or sell_price is None:
            raise ValueError(f"Buy or sell price not found for timestamp {start}. buy_price: {buy_price}, sell_price: {sell_price}")
        else:
            buy_price, sell_price = self.buy_value(buy_price), self.sell_value(sell_price)  # (the figures of the hour)
        if not isinstance(powerwall_kwh_price, (int, float)):
            powerwall_kwh_price = self.get_powerwall_kwh_price()

        # the prices differ within the hour: the energy of every interval at the price of that interval
        flows = self._flows_by_interval(slots, powerwall_kwh_price) if slots else None
        if flows is None:  # else the hour as a whole, also when an interval the battery was active in has no price
            flows = hour_flows(self.power_values(start, end), 1.0, buy_price, sell_price, powerwall_kwh_price)
        home_consumption_kwh = flows["home_consumption_kwh"]
        solar_production_kwh = flows["solar_production_kwh"]
        home_consumption_without_solar_kwh = flows["home_consumption_without_solar_kwh"]
        grid_consumption_kwh = flows["grid_consumption_kwh"]
        charge_kwh, discharge_kwh = flows["charge_kwh"], flows["discharge_kwh"]
        charge_price, discharge_price = flows["charge_price"], flows["discharge_price"]
        charge_cost, discharge_cost = flows["charge_cost"], flows["discharge_cost"]
        savings = flows["savings"]
        kwh_savings = savings / discharge_kwh if discharge_kwh != 0 else None

        kwh_from_local_energy = min(flows["solar_charge_kwh"], charge_kwh)  # the part of the charge that came from the sun

        def _r(value, decimals=3):
            return round(value, decimals) if isinstance(value, (int, float)) else None

        session_dict = {
            "rules": dict(self.session_rules if rules is None else rules),
            "energy_summary": {
                "home_consumption_kwh": _r(home_consumption_kwh),
                "solar_production_kwh": _r(solar_production_kwh),
                "home_consumption_without_solar_kwh": _r(home_consumption_without_solar_kwh),
                "grid_consumption_kwh": _r(grid_consumption_kwh),
                # None: an interval of the hour had no buy price (never stored as 0)
                "cost_without_solar_battery": _r(flows["cost_without_all"]),
                "use_kwh": _r(flows["use_kwh"]),  # what that cost is for: the use of the house without the ignored consumers
            },
            "prices": {
                "buy_price": _r(buy_price),
                "sell_price": _r(sell_price),
                "powerwall_kwh_price": _r(powerwall_kwh_price),
                "kwh_savings": _r(kwh_savings),
                "charge_price": _r(charge_price),
                "discharge_price": _r(discharge_price),
            },
            "charged": {
                "percentage": round(self.kwh_to_percentage(charge_kwh), 1),
                "kWh": round(charge_kwh, 3),
                "kWh_from_grid": round(max(charge_kwh - kwh_from_local_energy, 0.0), 3),
                "kWh_from_local_energy": round(kwh_from_local_energy, 3),
                "cost": _r(charge_cost),
                "price": _r(charge_price),
            },
            "discharged": {
                "percentage": round(self.kwh_to_percentage(discharge_kwh), 1),
                "kWh": round(discharge_kwh, 3),
                "cost": _r(discharge_cost),
                "price": _r(discharge_price),
                "savings": _r(savings),
            },
        }

        if charge_kwh > 0.0 or discharge_kwh > 0.0:
            _LOGGER.info(
                "Charging history %s: charged %.3f kWh, discharged %.3f kWh, charge cost %.2f, discharge cost %.2f",
                start, charge_kwh, discharge_kwh, charge_cost, discharge_cost,
            )
            self.charging_history_db[start] = session_dict
            self.mark_dirty("charging_history")

        if not save_db:
            return session_dict

        self.session_rules = {}
        try:
            self.charging_history_combine_and_set()
            self.save_charging_history()
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error combining and setting charging history: %s", err)
            self.notify(
                f"Charging history failed to combine and set after adding new session: {err} {type(err)}",
                f"{self.title} failed",
                f"{self.name}_charging_history_combine_and_set_failed",
            )
        return session_dict

    def _flows_by_interval(self, slots: list[tuple], battery_price: float) -> dict | None:
        """hour_flows() of an hour whose price intervals differ: every interval with its own readings and prices, added up.
        The prices per kWh are the cost per kWh. An interval in which the battery did something needs both its prices:
        None without them, and the hour is booked as a whole at its average (user decision)."""
        totals = dict.fromkeys(FLOW_SUMS, 0.0)
        bare_known = True  # the cost without solar and battery needs the buy price of every interval the house used energy in
        for start, end, hours, bought, sold in slots:
            data = self.interval_power_values(start, end)
            active = data["powerwall_charging_consumption"] > 0.0 or data["powerwall_discharging_consumption"] > 0.0
            if active and (bought is None or sold is None):
                return None
            if bought is None and data["power_consumption"] - float(data.get("ignored_consumption") or 0.0) > 0.0:
                bare_known = False  # never a price of 0 for an interval that has none
            flows = hour_flows(
                data, hours,
                0.0 if bought is None else self.buy_value(bought), 0.0 if sold is None else self.sell_value(sold), battery_price,
            )
            for key in FLOW_SUMS:
                totals[key] += flows[key]
        for kind in ("charge", "discharge"):
            kwh = totals[f"{kind}_kwh"]
            totals[f"{kind}_price"] = totals[f"{kind}_cost"] / kwh if kwh > 0.0 else 0.0
        if not bare_known:
            totals["cost_without_all"] = None
        return totals

    def _add_uncovered_energy(self, expenses: dict, level: float) -> None:
        """What the battery holds beyond what the charging history covers (a new installation) at its own price, with loss
        and wear like a charge (user decision). Only in the sums: without a time it is never energy of a known age. It stays
        as it is without a measured battery level (never the 100 % fail-safe) or without any price for the rest."""
        if round(expenses["percentage"]) >= round(level) or self.get_battery_level_or_none() is None:
            return
        kwh = self.percentage_to_kwh(level) - expenses["kwh"]
        if kwh <= 0.0:
            return
        booked = frozenset(reset_time_to_hour(key) for key in self.charging_history_db)
        found = self.uncovered_energy_price(booked, kwh)
        if found is None:
            return
        price, solar_share = found
        cost = price * kwh
        cost_loss = self.calc_battery_loss_cost(cost)
        cost_wear = abs(self.config["solar"]["powerwall_wear_cost_per_kwh"]) * kwh
        expenses["kwh"] += kwh
        expenses["percentage"] += self.kwh_to_percentage(kwh)
        expenses["solar_percentage"] += self.kwh_to_percentage(kwh * solar_share)
        expenses["cost"] += cost
        expenses["cost_loss"] += cost_loss
        expenses["cost_wear"] += cost_wear
        expenses["cost_with_loss_and_wear"] += cost + cost_loss + cost_wear

    def current_battery_level_expenses(self) -> dict:
        cfg = self.config
        self.battery_expenses = expenses = {
            "kwh": 0.0,
            "percentage": 0.0,
            "solar_percentage": 0.0,
            "cost": 0.0,
            "unit": None,
            "cost_loss": 0.0,
            "cost_wear": 0.0,
            "cost_with_loss_and_wear": 0.0,
            "unit_with_loss_and_wear": None,
            "loss_percentage": self.effective_round_trip_loss(),
        }
        try:
            current_battery_level = self.get_battery_level()
            if self.charging_history_db:
                for key in sorted(self.charging_history_db.keys(), reverse=True):
                    if round(expenses["percentage"]) >= round(current_battery_level):
                        break
                    charged = self.charging_history_db[key].get("charged", {})
                    if any(k not in charged for k in ("price", "cost", "kWh", "kWh_from_local_energy")):
                        continue
                    if not isinstance(charged["price"], (int, float)):
                        continue
                    cost = charged["cost"] or 0.0
                    kwh = charged["kWh"]
                    # the level the energy is worth NOW: the stored percentage is the level at the size of the time it was written
                    # (the configured one, or the measured one the plan counted on), the kWh do not change with it
                    percentage = self.kwh_to_percentage(kwh)
                    solar_percentage = self.kwh_to_percentage(charged["kWh_from_local_energy"])
                    cost_loss = self.calc_battery_loss_cost(cost)
                    total_cost = (cost + cost_loss) + abs(cfg["solar"]["powerwall_wear_cost_per_kwh"]) * kwh  # wear is per kWh

                    new_battery_level = percentage + expenses["percentage"]
                    if new_battery_level > current_battery_level and percentage > 0.0:
                        diff = (percentage - (new_battery_level - current_battery_level)) / percentage
                        cost *= diff
                        cost_loss *= diff
                        total_cost *= diff
                        kwh *= diff
                        percentage *= diff
                        solar_percentage *= diff

                    expenses[key] = charged
                    expenses["kwh"] += kwh
                    expenses["percentage"] += percentage
                    expenses["solar_percentage"] += solar_percentage
                    expenses["cost"] += cost
                    expenses["cost_loss"] += cost_loss
                    expenses["cost_wear"] += abs(cfg["solar"]["powerwall_wear_cost_per_kwh"]) * kwh
                    expenses["cost_with_loss_and_wear"] += total_cost

                if expenses["kwh"] > 0.0:  # a history without a priced charge has no price: the readers take battery_unit_price()
                    self._add_uncovered_energy(expenses, current_battery_level)
                expenses["kwh"] = round(expenses["kwh"], 3)
                expenses["percentage"] = round(expenses["percentage"], 1)
                expenses["solar_percentage"] = round(expenses["solar_percentage"], 1)
                expenses["cost"] = round(expenses["cost"], 3)
                expenses["cost_with_loss_and_wear"] = round(expenses["cost_with_loss_and_wear"], 3)
                if expenses["kwh"] > 0.0:
                    expenses["unit"] = round(expenses["cost"] / expenses["kwh"], 3)
                    expenses["unit_with_loss_and_wear"] = round(expenses["cost_with_loss_and_wear"] / expenses["kwh"], 3)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Error in battery level cost calculation: %s", err)
        return expenses
