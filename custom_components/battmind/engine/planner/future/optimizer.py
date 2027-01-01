"""The shadow plan and the optimizer plan."""
from __future__ import annotations

import datetime
import logging
import math
from collections import defaultdict
from dataclasses import replace

from ...optimizer import (
    CHOSEN_HOUR_RULE,
    LEVEL_TARGET_RULE,
    MIN_GRID_CHARGE_KWH,
    RULE_SWITCHES,
    OptimizerConfig,
    OptimizerHour,
    breakdown,
    discharge_taper_cuts,
    enforce_max_age,
    enforce_storm_floor,
    grid_costs,
    optimize_chosen,
    taper_cuts,
    optimize_per_day,
    optimize_with_rules,
    requirement_cost,
    sale_use_prices,
    simulate,
    storm_holds_not_needed,
    without_solar_and_battery,
)
from ....const import price_decimals, price_scale
from ...plan_value import PlanRun
from ...storm import STORM_RULE
from ....utils.formatting import emoji_parse
from ....utils.helpers import average, days_between, float_or_none, reset_time_to_hour
from .._helpers import _running_battery_price

_LOGGER = logging.getLogger(__name__)
# the rules that let the optimiser sell from the battery (engine/optimizer.py RULE_SWITCHES): with all of them off it never sells
SALE_RULES = tuple(dict.fromkeys((*RULE_SWITCHES["most_profit"], *RULE_SWITCHES["discharge_before_solar"], *RULE_SWITCHES["grid_charge_to_sell"])))


class FutureOptimizer:
    """Runs the optimizer next to the rules and applies its plan."""

    def shadow_optimize(self, hours: list[OptimizerHour], start_level: float, cfg: OptimizerConfig, end_value: float):
        """The optimal plan of the hours: (OptimizerResult, explanation per hour)."""
        # the rule switches decide which actions the optimiser may use;
        # use_midnight_battery_level: every day is optimised on its own until midnight
        optimize = optimize_per_day if self.enabled("use_midnight_battery_level") else optimize_with_rules
        return optimize_chosen(optimize, hours, start_level, cfg, end_value, self.enabled)  # (it is optimize() without chosen hours)

    def optimizer_config(self, max_kwh_charging: float, max_kwh_discharging: float, efficiency: float) -> OptimizerConfig:
        """The battery model of the optimizer from the configuration and the current settings."""
        solar = self.config["solar"]
        return OptimizerConfig(
            battery_size=self.battery_size_used()[0],  # the configured size, or the measured one (battery.py)
            level_min=solar["powerwall_battery_level_min"],
            level_max=solar["powerwall_battery_level_max"],
            max_charge=max_kwh_charging,
            max_discharge=abs(max_kwh_discharging),
            efficiency=efficiency,
            wear=abs(solar["powerwall_wear_cost_per_kwh"]),
            charge_efficiency_curve=self.charging_efficiency_curve(),
            discharge_efficiency_curve=self.discharging_efficiency_curve(),
            curve_fallback_efficiency=self._fallback_efficiency(),
            min_profit_per_kwh=self.get_min_profit_per_kwh(),
            min_sell_kwh=self.number("min_sell_kwh"),
            min_total_profit=self.get_min_total_profit(),
            price_scale=price_scale(self.config),
            usage_reserve=self.usage_reserve_level(),
            charge_taper=self.charge_taper(),
            discharge_taper=self.discharge_taper(),
            unsupported=self.unsupported_actions(),
        )

    def age_limits(self, ctx, start_level: float) -> dict:
        """The OptimizerConfig fields for max. age of kWh (powerwall_max_hours_old), {} with the rule switched off.

        The charging history is walked from the newest charge back until it fills the battery level (as
        current_battery_level_expenses() does): those charges are the energy in the battery now, the same
        in the what-if replay of a past day. What the history can't place has an unknown age and is never
        treated as old. The charges of the plan itself are added by the optimiser.
        """
        if not self.enabled("force_powerwall_max_hours_old_discharge"):
            return {}
        remaining = start_level
        charged_before = []
        for key in sorted((key for key in ctx.battery_expenses if isinstance(key, datetime.datetime)), reverse=True):
            entry = ctx.battery_expenses[key]
            # the history counts the kWh charged from the grid/sun, the battery level what got into the battery; the level comes from
            # the stored kWh at the size in use now (the stored percentage is on the scale of the time it was written)
            percentage = ctx.kwh_to_percentage(float_or_none(entry.get("kWh") if isinstance(entry, dict) else None) or 0.0) * ctx.efficiency
            taken = min(max(percentage, 0.0), max(remaining, 0.0))
            if taken > 0.0:
                charged_before.append((reset_time_to_hour(key), taken))
            remaining -= taken
        # the unusable minimum is the oldest energy, so only what is left above it can be in the way
        unknown = max(remaining - ctx.config["solar"]["powerwall_battery_level_min"], 0.0)
        return {"max_age_hours": float(self.number("powerwall_max_hours_old")), "charged_before": tuple(charged_before), "unaged": unknown}

    def shadow_plan(self, ctx, days):
        """Whole horizon optimisation next to the rules (compared in the overview).

        Returns (hours, optimal result, explanations, use price per sale hour) for apply_optimizer_plan(), None without prices.
        """
        buy_by_hour = defaultdict(list)
        for timestamp, price in ctx.grid_prices.items():
            buy_by_hour[reset_time_to_hour(timestamp)].append(price)
        # the planned kWh per charge hour - charge_if_needed() stops when they are in the battery
        charge_hour_kwh = defaultdict(float)
        for ts, session in ctx.charge_hours.items():
            if isinstance(ts, datetime.datetime):
                charge_hour_kwh[reset_time_to_hour(ts)] += session["kWh"]
        exclude_hours = self.get_exclude_sell_hours()
        hours, rule_actions, rule_limits = [], [], []
        gross_kwh = {}  # the forecast house kWh of each hour with no solar (what a storm warning needs)
        for day in days:
            data = ctx.charging_plan[day]
            # the planned kWh per sell hour - force discharge only runs in the planned sell periods
            force_hours = defaultdict(float)
            for ts, sale in data["force_discharge_timestamps"].items():
                force_hours[reset_time_to_hour(ts)] += sale["kwh"]
            blocked_solar_hours = {ts.hour for ts in data["blocked_solar_charge_timestamps"]}
            for hour in sorted(data["battery_level_flow"]):
                timestamp = data["start_of_day"].replace(hour=hour)
                prediction = data["hour_cost_prediction"][ctx.forecast_type].get(hour)
                if prediction is not None:
                    # also an hour without a price: a storm warning needs the whole window (the part of the current hour that is left)
                    gross_kwh[timestamp] = prediction.get("gross_kwh", prediction["kwh"]) * (max(1.0 - ctx.now.minute / 60.0, 0.05) if timestamp == ctx.current_hour else 1.0)
                # (an hour without a price is planned only when the user has chosen to charge in it: engine/grid_hours.py)
                priced = bool(buy_by_hour.get(timestamp))
                if prediction is None or not (priced or self.grid_hours_unpriced(timestamp)):
                    continue
                solar = self.solar_surplus_in_hour(ctx.charging_plan, ctx.current_hour, timestamp)
                # the current hour only has the minutes left (the solar prediction is already scaled)
                fraction = max(1.0 - ctx.now.minute / 60.0, 0.05) if timestamp == ctx.current_hour else 1.0
                hours.append(OptimizerHour(
                    timestamp, average(buy_by_hour[timestamp]) if priced else 0.0, self.sell_price_in_hour(ctx, timestamp),
                    0.0 if solar > 0.0 else prediction["kwh"] * fraction, solar,
                    can_sell=hour not in exclude_hours, fraction=fraction,
                    # an hour where solar charging was released isn't blocked again before the next hour
                    block_allowed=not (timestamp == ctx.current_hour and self.solar_block_released()), priced=priced,
                ))
                # same priority as charge_if_needed()
                limit = None
                if timestamp in charge_hour_kwh:
                    action, limit = "grid_charging", charge_hour_kwh[timestamp]
                elif timestamp in force_hours:
                    action, limit = "force_discharge", force_hours[timestamp]
                elif timestamp in data["discharge_timestamps"] or timestamp in data["force_powerwall_max_hours_old_discharge_timestamps"]:
                    action = "discharge_allowed"
                elif hour in blocked_solar_hours:
                    action = "blocked_solar_charge"
                else:
                    action = "force_solar_only_charging"
                # what charge_if_needed() runs when the inverter can't run the action
                action = self.supported_action(action)
                if action not in ("grid_charging", "force_discharge"):
                    limit = None
                rule_actions.append(action)
                rule_limits.append(limit)
        if not any(hour.priced for hour in hours):
            self.storm_setup([], gross_kwh, ctx.efficiency, 0.5)  # no prices: the status says what the warning is, nothing is planned
            return None
        planned_actions = list(rule_actions)
        self.grid_hours_mark(hours, rule_actions, rule_limits)  # 🤫👆 what the user has decided for the hours (engine/grid_hours.py)
        wear = abs(ctx.config["solar"]["powerwall_wear_cost_per_kwh"])
        start_level = ctx.get_battery_level()
        # the battery system's standby use (switch standby_drain_in_plan): never in optimizer_config(), the what-if replay
        # counts its own standby power
        optimizer_config = replace(
            self.optimizer_config(ctx.max_kwh_charging, ctx.max_kwh_discharging, ctx.efficiency), **self.age_limits(ctx, start_level),
            standby_drain=self.standby_drain_kwh(),
            **dict(zip(("standby_skip_charge", "standby_skip_discharge"), self.standby_curve_skips())),
        )
        # 💯 full charge: from the engine's state (never in optimizer_config(), which the what-if replay uses too)
        full_charge = getattr(self, "full_charge_plan", None)
        if full_charge:
            optimizer_config = replace(optimizer_config, full_deadline=full_charge["deadline"], full_level=full_charge["full_level"])
        # 🌪️ storm warning (engine/storm_warning.py): the level to keep at the end of each hour, None without the option
        storm = self.storm_setup(hours, gross_kwh, ctx.efficiency, optimizer_config.step)
        self.grid_hours_for_storm(hours, start_level, optimizer_config)
        # the rules don't know the age of the energy they charge themselves: they may not hold it back either
        # (the optimiser enforces it in its own plan)
        self.rule_old_energy = {}
        if optimizer_config.max_age_hours is not None:
            fixed, rule_limits, old_levels = enforce_max_age(hours, start_level, optimizer_config, rule_actions, rule_limits)
            self.rule_old_energy = {
                hour.timestamp: (old, hour.buy) for hour, before, after, old in zip(hours, rule_actions, fixed, old_levels) if before != after
            }
            rule_actions = fixed
        # a kWh left in the battery at the end saves the average buy price later (after wear and
        # the min. profit, else buying just to hold the energy at the end would pay)
        end_value = ctx.efficiency * max(average([hour.buy for hour in hours]) - wear - ctx.get_min_profit_per_kwh(), 0.0)
        self.grid_hours_sales(hours, start_level, optimizer_config, end_value, rule_actions, rule_limits)
        storm_changes = {}
        self.rule_storm_old = set()
        if storm is not None and storm.floors:
            # the rules' plan keeps the level too: it charges in the cheapest hours before it is missed and cancels sales under it
            rule_actions, rule_limits, storm_changes = enforce_storm_floor(hours, start_level, optimizer_config, rule_actions, rule_limits)
            # the hours it holds without needing to: energy older than the max. age may still be used there
            self.rule_storm_old = {
                hours[index].timestamp
                for index in storm_holds_not_needed(hours, start_level, optimizer_config, rule_actions, rule_limits, storm_changes)
            }
        # ⏰ battery level target (engine/level_target.py): the hours get the level to have in time, False without one
        # (a failure in the target never takes the storm level or the plan with it: each step has its own try)
        target_changes = {}
        try:
            level_target = self.level_target_hours(hours, optimizer_config)
            if level_target:
                self.grid_hours_for_target(hours, start_level, optimizer_config)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The battery level target could not be planned")
            level_target = False
            for hour in hours:
                hour.target, hour.target_share, hour.target_need = None, 1.0, None
        if level_target:
            # an hour the storm holds without needing to (rule_storm_old) uses its energy older than the max. age all the same: with a
            # target its hour is planned like that, so the level of the target counts what the battery really does
            for index, hour in enumerate(hours):
                if hour.timestamp in self.rule_storm_old and self._old_energy_listed(ctx, hour.timestamp):
                    rule_actions[index] = "discharge_allowed"
                    if storm_changes[index][0] == "force_discharge":
                        storm_changes[index] = ("force_discharge", "discharge_allowed")
                    else:
                        del storm_changes[index]
            try:
                rule_actions, rule_limits, target_changes = self.level_target_rules(
                    ctx, hours, start_level, optimizer_config, end_value, rule_actions, rule_limits
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("The battery level target of the rules could not be planned")
        # known before the optimiser runs: if it fails, the rules still keep the level and the pace of the battery (future_charging())
        early = (
            simulate(hours, start_level, optimizer_config, rule_actions, end_value, rule_limits)
            if storm_changes or target_changes or optimizer_config.charge_taper or optimizer_config.discharge_taper or self.grid_hours_plan else None
        )
        self.grid_hours_changes(hours, charge_hour_kwh, planned_actions, rule_actions, early)
        self.rule_target = {
            hours[index].timestamp: (before, after, early.grid_kwh[index] if after == "grid_charging" else 0.0, hours[index].buy)
            for index, (before, after) in target_changes.items()
        }
        self.rule_storm = {
            hours[index].timestamp: (
                before, after, early.grid_kwh[index] if after == "grid_charging" else rule_limits[index] or 0.0, hours[index].buy
            )
            for index, (before, after) in storm_changes.items()
        }
        self.rule_taper = (
            {hours[index].timestamp: kwh for index, kwh in taper_cuts(hours, start_level, optimizer_config, rule_actions, rule_limits, early).items()}
            if optimizer_config.charge_taper else {}
        )
        self.rule_discharge_taper = (
            {
                hours[index].timestamp: cut
                for index, cut in discharge_taper_cuts(hours, start_level, optimizer_config, rule_actions, rule_limits, early).items()
            }
            if optimizer_config.discharge_taper else {}
        )
        if level_target:
            optimal, explanations = self.level_target_optimize(hours, start_level, optimizer_config, end_value, ctx)
        else:
            optimal, explanations = self.shadow_optimize(hours, start_level, optimizer_config, end_value)
        rules = simulate(hours, start_level, optimizer_config, rule_actions, end_value, rule_limits)
        if storm is not None:
            controls = self.enabled("optimizer_control") and optimal.converged
            self.storm_outcome(hours, optimal.levels if controls else rules.levels, "optimal" if controls else "rules")
            self.storm_finish(storm, hours)
        if level_target:
            self.level_target_controls(self.enabled("optimizer_control") and optimal.converged)
        self_consumption = simulate(hours, start_level, optimizer_config, ["discharge_allowed"] * len(hours), end_value)
        optimal_limits = [
            grid if action == "grid_charging" else sold if action == "force_discharge" else None
            for action, grid, sold in zip(optimal.actions, optimal.grid_kwh, optimal.sold_kwh)
        ]
        # a period of extra consumption: what the plan would cost if it had been made for the normal use (engine/extra_consumption.py);
        # only text in the table, so a failure must not hand the battery to the rules
        try:
            self.extra_consumption_cost = self.extra_consumption_compare(hours, start_level, optimizer_config, end_value, optimal, optimal_limits)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The price difference of the extra consumption could not be calculated")
            self.extra_consumption_cost = None
        # the action and kWh limit per hour of both plans (the what-if replay executes one of them)
        self.shadow_plan_actions = {
            "rules": {hour.timestamp: (action, limit) for hour, action, limit in zip(hours, rule_actions, rule_limits)},
            "optimal": {hour.timestamp: (action, limit) for hour, action, limit in zip(hours, optimal.actions, optimal_limits)},
        }
        self.plan_grid_costs = self.grid_costs_of_plans(
            hours, start_level, optimizer_config, {"rules": (rule_actions, rule_limits), "optimal": (optimal.actions, optimal_limits)}, ctx,
        )
        self.optimizer_shadow = {
            # totals of the plan for the overview (the one that controls the battery is shown)
            "summary_rules": breakdown(hours, start_level, optimizer_config, rule_actions, end_value, rule_limits),
            "summary_optimal": breakdown(hours, start_level, optimizer_config, optimal.actions, end_value, optimal_limits),
            # the bill of the same period with neither solar panels nor battery (the same for both plans); None without the sun in the
            # plan (no solar panels, or solar charging off: it would only repeat the column without the battery) or with the use of
            # fewer than half of the hours (an hour without it is estimated at the average of the others: "estimated")
            "without_all": (
                without_solar_and_battery(hours, gross_kwh) if self.is_solar_configured() and self.enabled("solar_charging") else None
            ),
            "rules": round(rules.total, 2),
            "optimal": round(optimal.total, 2),
            "self_consumption": round(self_consumption.total, 2),
            # False: the optimal plan still has actions of switched off rules, so the rules control the battery
            "converged": optimal.converged,
            # the kWh bought in hours without a price (chosen by the user), which the totals above count at the average of the others
            **({} if all(hour.priced for hour in hours) else {
                "kwh_without_price": {
                    "optimal": breakdown(hours, start_level, optimizer_config, optimal.actions, end_value, optimal_limits).get("kwh_without_price", 0.0),
                    "rules": breakdown(hours, start_level, optimizer_config, rule_actions, end_value, rule_limits).get("kwh_without_price", 0.0),
                },
            }),
            # 💯 the full charge of the optimal plan: when it gets full, or why the requirement was dropped (None: none due)
            "full_charge": None if not full_charge else {
                "deadline": full_charge["deadline"],
                "reached": hours[optimal.full_reached].timestamp if optimal.full_reached is not None else None,
                "dropped": optimal.full_dropped,
            },
            # the totals above are real money. The optimisation also adds the profit requirements (min. profit
            # per kWh, min. total profit) to the cost of an action as a steering figure: not money, but the
            # reason why an optimal plan can cost more than plain self consumption
            "requirements": {
                "optimal": requirement_cost(hours, start_level, optimizer_config, optimal.actions, optimal_limits),
                "rules": requirement_cost(hours, start_level, optimizer_config, rule_actions, rule_limits),
                "self_consumption": requirement_cost(hours, start_level, optimizer_config, ["discharge_allowed"] * len(hours)),
            },
            "hours": [
                {
                    "hour": hour.timestamp,
                    "action": action,
                    "battery_level": level,
                    "rules_action": rule_action,
                    "rules_battery_level": rule_level,
                    "grid_kwh": grid_kwh,
                    "sold_kwh": sold_kwh,
                    "rules_grid_kwh": rule_kwh,
                    "buy": round(hour.buy, 2) if hour.priced else None,
                    "sell": round(hour.sell, 2),
                }
                for hour, action, level, grid_kwh, sold_kwh, rule_action, rule_level, rule_kwh in zip(
                    hours, optimal.actions, optimal.levels, optimal.grid_kwh, optimal.sold_kwh, rules.actions, rules.levels, rules.grid_kwh
                )
            ],
        }
        if full_charge:
            full_charge["optimal_reached"] = self.optimizer_shadow["full_charge"]["reached"]
            full_charge["optimal_dropped"] = optimal.full_dropped
        _LOGGER.debug(
            "Whole period optimisation over %s hours: optimal %.2f, rules %.2f, self consumption %.2f",
            len(hours), optimal.total, rules.total, self_consumption.total,
        )
        # what the plan is explained with when it is done (engine/plan_value.py explain_plan())
        self.plan_run = PlanRun(hours, start_level, optimizer_config, optimal, rule_actions, rule_limits)
        if not optimal.converged:
            # the plan still has actions of rules that are switched off: it may be compared, but not control the battery
            _LOGGER.warning(
                "Whole period optimisation didn't settle on a plan that follows the rule switches within its rounds, "
                "the rules control the battery"
            )
            return None
        # what a sold kWh would be worth used in the house instead: only text in the sale rows, so a failure must not hand the
        # battery to the rules
        try:
            sale_use = sale_use_prices(hours, start_level, optimizer_config, optimal.actions, optimal_limits)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The worth of the sales used instead could not be calculated")
            sale_use = {}
        return hours, optimal, explanations, sale_use

    def grid_costs_of_plans(self, hours, start_level: float, cfg: OptimizerConfig, plans: dict, ctx) -> dict | None:
        """What each hour of both plans costs on the grid bill. Only the expected bill of the month reads it (engine/analysis/month_bill.py),
        so a failure must not hand the battery to the rules."""
        try:
            unpriced = {hour.timestamp for hour in hours if not self.has_sell_price(ctx, hour.timestamp)}
            return {name: grid_costs(hours, start_level, cfg, actions, limits, unpriced) for name, (actions, limits) in plans.items()}
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The grid cost of the plan's hours could not be calculated")
            return None

    def optimal_battery_steps(self, ctx, hours, optimal) -> list[tuple[float, float, float | None, float]]:
        """The content of the battery per hour of the optimal plan, for the price of the energy in it.

        (change of the content in kWh, grid kWh charged, grid price, solar price) per hour, the steps
        _running_battery_price() takes (the rules use the same for the plan they are building).
        """
        steps = []
        previous = ctx.get_battery_level()
        for hour, level, grid_kwh in zip(hours, optimal.levels, optimal.grid_kwh):
            steps.append((ctx.percentage_to_kwh(level - previous) / ctx.efficiency, grid_kwh, hour.buy if hour.priced else None, hour.sell))
            previous = level
        return steps

    def optimal_battery_kwh_cost(self, ctx, steps, index: int) -> float:
        """kWh price incl. loss and wear of the energy in the battery at the end of hour index of the optimal plan."""
        unit = ctx.battery_expenses.get("unit")
        if not isinstance(unit, (int, float)):
            unit = self.battery_unit_price()
        minimum = ctx.config["solar"]["powerwall_battery_level_min"]
        start_kwh = ctx.percentage_to_kwh(max(ctx.get_battery_level() - minimum, 0.0)) / ctx.efficiency
        raw = _running_battery_price(start_kwh, unit, steps[: index + 1])
        return raw + ctx.calc_battery_loss_cost(raw) + abs(ctx.config["solar"]["powerwall_wear_cost_per_kwh"])

    def has_sell_price(self, ctx, timestamp) -> bool:
        """True when the hour has a sell price of its own (a sell period); the solar price fallback of sell_price_in_hour is not one."""
        prices, _, _ = self.sell_prices_for_window(ctx, timestamp, timestamp + datetime.timedelta(hours=1))
        return bool(prices)

    def optimal_no_sale_reason(self, ctx, hours, optimal, steps, day: int) -> str:
        """Why the optimal plan sells nothing on day (0 = today): its best sell price of the hours it may sell in against what
        the energy in the battery costs at that hour, with loss and wear (optimal_battery_kwh_cost). "" when the reason does not
        apply: no sale rule on, a sale the battery can not make, no hour that may be sold in, or no hour with a sell price.

        For today only the rest of the day is judged, and the texts say so and do not claim that nothing was sold today.
        Only the two comparisons the optimiser makes are stated: a sell price below the cost of the energy, or a price above it
        that the optimiser's plan still did not sell at. Nothing else (the rules' limits do not apply to this plan)."""
        if not any(self.enabled(rule) for rule in SALE_RULES) or self.supported_action("force_discharge") != "force_discharge":
            return ""
        today = day == 0
        indices = [
            i for i, hour in enumerate(hours)
            if days_between(ctx.current_hour, hour.timestamp) == day and (not today or hour.timestamp >= ctx.current_hour)
        ]
        candidates = [i for i in indices if hours[i].can_sell and self.has_sell_price(ctx, hours[i].timestamp)]
        if not candidates:
            return ""
        best = max(candidates, key=lambda i: (hours[i].sell, -i))
        sell = hours[best].sell
        keep = self.optimal_battery_kwh_cost(ctx, steps, best)
        decimals = price_decimals(self.config)  # per kWh: 3 decimals in a currency like the euro
        sell_text, keep_text = f"{sell:.{decimals}f}", f"{keep:.{decimals}f}"
        if sell_text == keep_text:
            # two equal figures would read "0.50 is below 0.50": show more decimals
            sell_text, keep_text = f"{sell:.{decimals + 2}f}", f"{keep:.{decimals + 2}f}"
        figures = {"sell": sell_text, "keep": keep_text, "valuta": ctx.valuta_kwh}
        if sell <= keep:
            return ctx.r("rest_of_day_keeps_energy" if today else "optimizer_keeps_energy", **figures)
        return ctx.r("rest_of_day_no_sale" if today else "optimizer_no_sale", **figures)

    def old_energy_entry(self, ctx, buy: float, old: float, level_text: str = "") -> dict:
        """The plan entry of an hour that uses energy older than the max. age (old: % level)."""
        battery_cost = ctx.battery_expenses.get("unit_with_loss_and_wear")
        known = isinstance(battery_cost, (int, float))
        profit = buy - battery_cost if known else 0.0
        profit_text = f" ({profit:.2f})" if known else ""
        cost_text = f"**{ctx.r('battery_cost_total')}**: **{battery_cost:.2f} {ctx.valuta_kwh}**<br>" if known else ""
        return {
            "kwh": ctx.percentage_to_kwh(old) * ctx.efficiency,
            "profit": profit,
            "reason": (
                f"<details><summary>{emoji_parse({'force_powerwall_max_hours_old_discharge': True})}{ctx.r('title.old_energy_used')}{profit_text}</summary>"
                f"{cost_text}{ctx.r('grid_buy_price')}: **{buy:.2f} {ctx.valuta_kwh}**<br>{level_text}"
                "</details>"
            ),
        }

    def _old_energy_listed(self, ctx, timestamp) -> bool:
        """True when the rules' plan uses energy older than the max. age in the hour (listed by its rule or found by shadow_plan)."""
        day = ctx.charging_plan.get(days_between(ctx.current_hour, timestamp)) or {}
        return timestamp in self.rule_old_energy or timestamp in day.get("force_powerwall_max_hours_old_discharge_timestamps", ())

    def apply_max_age_to_rules(self, ctx) -> bool:
        """The rules control the battery: hours that held back old energy use the battery instead (shadow_plan found them).

        Returns True when the plan changed.
        """
        changed = False
        for timestamp, (old, buy) in sorted((getattr(self, "rule_old_energy", None) or {}).items()):
            plan_day = ctx.charging_plan.get(days_between(ctx.current_hour, timestamp))
            if plan_day is None:
                continue
            plan_day["blocked_discharge_timestamps"].pop(timestamp, None)
            if timestamp not in plan_day["discharge_timestamps"]:
                plan_day["discharge_timestamps"].append(timestamp)
            plan_day["force_powerwall_max_hours_old_discharge_timestamps"][timestamp] = self.old_energy_entry(ctx, buy, old)
            changed = True
        return changed

    def apply_optimizer_plan(self, ctx, days, hours, optimal, explanations, sale_use=None):
        """The optimiser controls the battery: its action per hour replaces the rule based plan.

        Every action is explained as the rule it corresponds to (same titles/emojis as the
        rules) with the hour it is for. Everything is built first and swapped in at the end,
        so a failure leaves the rule plan. The kWh of a charge hour are put in the cheapest
        buy periods of the hour (split_hour_charge: one session per period, at its own price),
        a partial charge stops at its kWh (replanned every cron interval), and a sale uses the
        most expensive sell periods of the hour.
        sale_use: what a sold kWh would be worth used in the house instead, per hour index
        (sale_use_prices()); a sale instead of using and a sale of energy bought cheaply show it
        with the gain compared with using the energy.
        """
        charge_titles = {
            "cheapest_hour_fill_planner": ctx.r("title.cheapest_hours"),
            "most_expensive_planner": ctx.r("title.most_expensive_hours"),
            "needed_before_max_level_planner": ctx.r("title.needed"),
            "negative_price_planner": ctx.r("title.negative_price"),
            "grid_charge_to_sell": ctx.r("title.buy_to_sell"),
            STORM_RULE: ctx.r("title.storm"),
            LEVEL_TARGET_RULE: ctx.r("title.level_target"),
            "full_charge_planner": ctx.r("title.full_charge"),
            CHOSEN_HOUR_RULE: ctx.r("title.chosen_hour"),
        }
        sale_titles = {
            "grid_charge_to_sell": ctx.r("title.sell_bought_cheap"),
            "discharge_before_solar": ctx.r("title.sell_before_solar"),
            "most_profit": ctx.r("title.sell_instead_of_use"),
            "force_powerwall_max_hours_old_discharge": ctx.r("title.old_energy_sold"),
        }

        def when(index):
            return hours[index].timestamp.strftime("%d/%m %H:%M")

        def clock(index, timestamp):
            """The target's time in a title, with the date when it is another day than the hour."""
            target = hours[index].timestamp
            return target.strftime("%H:%M") if target.date() == timestamp.date() else when(index)

        new_charge_hours = {}
        new_plan = {
            day: {
                "charging_sessions": {},
                "discharge_timestamps": [],
                "force_discharge_timestamps": {},
                "blocked_discharge_timestamps": {},
                "blocked_solar_charge_timestamps": {},
                "force_powerwall_max_hours_old_discharge_timestamps": {},
            }
            for day in days
        }
        new_total_cost = new_total_kwh = 0.0
        old_energy = optimal.old or [0.0] * len(hours)  # % level older than max. age at the start of each hour
        battery_steps = self.optimal_battery_steps(ctx, hours, optimal)
        rows = zip(hours, optimal.actions, optimal.levels, optimal.grid_kwh, optimal.sold_kwh, explanations, old_energy)
        for index, (hour, action, level, grid_kwh, sold_kwh, explanation, old) in enumerate(rows):
            timestamp = hour.timestamp
            plan_day = new_plan[days_between(ctx.current_hour, timestamp)]
            rule = explanation["rule"] if explanation else None
            target = explanation["target"] if explanation else None
            level_text = f"{ctx.r('level_after_hour')}: **{level:.0f}%**<br>"
            if action == "grid_charging" and grid_kwh >= MIN_GRID_CHARGE_KWH:  # a few Wh is not worth a charge hour
                if rule == "full_charge_planner":
                    # the hour the plan gets full, and the days since the battery was last full
                    elapsed = (getattr(self, "full_charge_plan", None) or {}).get("elapsed_days")
                    target_text = (
                        f"{ctx.r('full_charge_due')}: **{f'{elapsed:.0f}' if isinstance(elapsed, (int, float)) else '–'}**<br>"
                        + (f"{ctx.r('highest_level_time')}: **{when(target)}**<br>" if target is not None else "")
                    )
                elif rule == CHOSEN_HOUR_RULE:
                    target_text = f"{ctx.r('chosen_hour')}<br>"
                elif rule == LEVEL_TARGET_RULE:
                    target_text = f"{self.level_target_reason(ctx, timestamp)}<br>"
                elif target is None:
                    target_text = ""
                elif rule == STORM_RULE:
                    target_text = f"{self.storm_reason(ctx, self.storm_state['plan'], timestamp)}<br>"
                else:
                    target_text = None  # the profit with the price of each period (below)
                for period, kwh, price in self.split_hour_charge(ctx, timestamp, grid_kwh, hour.buy if hour.priced else None):
                    percentage = ctx.kwh_to_percentage(kwh) * ctx.efficiency
                    known = price is not None  # an hour the user has chosen can be without a price: its cost is not known, and never 0
                    price_text = f"{price:.2f}" if known else "?"
                    session = {
                        "Cost": round(kwh * price, price_decimals(self.config)) if known else None,
                        "kWh": round(kwh, 2),
                        "battery_level": round(percentage, 2),
                        "Price": round(price, price_decimals(self.config)) if known else None,
                        rule: True,
                    }
                    if target_text is not None:
                        period_text = target_text
                    elif rule == "grid_charge_to_sell":
                        period_text = (
                            f"{ctx.r('sold_at', time=when(target), price=f'{hours[target].sell:.2f} {ctx.valuta_kwh}')} · "
                            f"{ctx.r('profit_per_kwh')}: **{self.charge_kwh_profit(ctx, price, hours[target].sell):.2f} {ctx.valuta_kwh}**<br>"
                        )
                    else:
                        period_text = (
                            f"{ctx.r('used_at', time=when(target), price=f'{hours[target].buy:.2f} {ctx.valuta_kwh}')} · "
                            f"{ctx.r('profit_per_kwh')}: **{self.charge_kwh_profit(ctx, price, hours[target].buy):.2f} {ctx.valuta_kwh}**<br>"
                        )
                    new_charge_hours[period] = session
                    plan_day["charging_sessions"][period] = {
                        **session,
                        "reason": (
                            f"<details><summary>{emoji_parse({rule: True})}{charge_titles[rule]} ({price_text}/{percentage:.0f}%)</summary>"
                            f"{ctx.r('charging_at', kwh=f'{kwh:.2f} kWh', price=f'{price_text} {ctx.valuta_kwh}')}<br>"
                            f"{period_text}{level_text}"
                            "</details>"
                        ),
                    }
                    new_total_cost += kwh * price if known else 0.0
                    new_total_kwh += kwh
            elif action == "force_discharge" and sold_kwh > 0.01:
                title = sale_titles[rule]
                if rule == "grid_charge_to_sell" and explanation.get("kind") == "recharged":
                    title = ctx.r("title.sell_before_cheap_charge")
                    detail = f"{ctx.r('recharged_at', time=when(target), price=f'{hours[target].buy:.2f} {ctx.valuta_kwh}')}<br>"
                elif rule == "grid_charge_to_sell" and target is not None:
                    detail = f"{ctx.r('bought_at', time=when(target), price=f'{hours[target].buy:.2f} {ctx.valuta_kwh}')}<br>"
                elif rule == "discharge_before_solar" and target is not None:
                    detail = f"{ctx.r('solar_refills_at', time=when(target), price=f'{hours[target].sell:.2f} {ctx.valuta_kwh}')}<br>"
                else:
                    detail = f"{ctx.r('worth_more_sold_now')}<br>"
                # what the kWh would be worth used in the house instead: shown for a sale instead of using and a sale of energy
                # bought cheaply (the others name their alternative; the max. age compares with using by its own rule)
                use_price = (sale_use or {}).get(index)
                compare_use = use_price is not None and (
                    rule == "most_profit" or (rule == "grid_charge_to_sell" and explanation.get("kind") == "bought")
                )
                if compare_use and rule == "most_profit":
                    detail = ""  # the comparison below says it with numbers
                emoji = emoji_parse({rule: True})
                periods, _, _ = self.sell_prices_for_window(ctx, timestamp, timestamp + datetime.timedelta(hours=1))
                periods = periods or {timestamp: hour.sell}
                # the rate of the hour from the level it starts at (walked down through the bands, as the optimiser valued it):
                # where the battery tapers, at least as many periods as it takes
                start = optimal.levels[index - 1] if index else self.get_battery_level_or_none()
                period_kwh = self.discharge_rate_kwh(level if start is None else start, ctx.max_kwh_discharging) / len(periods)
                count = min(len(periods), max(1, math.ceil(sold_kwh / period_kwh - 0.01)))
                battery_kwh_cost = self.optimal_battery_kwh_cost(ctx, battery_steps, index)
                for period, price in sorted(periods.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)[:count]:
                    use_text = ""
                    if compare_use:
                        used = sold_kwh / count * use_price
                        use_text = (
                            f"{ctx.r('worth_used_instead')}: **{used:.2f} {ctx.valuta}** · "
                            f"{ctx.r('gain_vs_use')}: **{sold_kwh / count * price - used:.2f} {ctx.valuta}**<br>"
                        )
                    plan_day["force_discharge_timestamps"][period] = {
                        "title": title,
                        "emoji": emoji,
                        "kwh": sold_kwh / count,
                        # like the rules: what the sale earns after what the kWh cost in the battery (incl. loss and wear)
                        "profit": sold_kwh / count * (price - battery_kwh_cost),
                        "reason": (
                            f"<details><summary>{emoji}{title}<br>({sold_kwh / count:.1f} kWh / {price:.2f} {ctx.valuta_kwh})</summary>"
                            f"{ctx.r('sell_price')}: **{price:.2f} {ctx.valuta_kwh}** · {detail}{use_text}{level_text}"
                            "</details>"
                        ),
                    }
                # the battery also covers the house in the rest of the hour
                plan_day["discharge_timestamps"].append(timestamp)
            elif action == "discharge_allowed":
                plan_day["discharge_timestamps"].append(timestamp)
            elif action == "blocked_solar_charge":
                later = f"{ctx.r('charged_instead_at', time=when(target))}<br>" if target is not None else ""
                charged_at = f" ({clock(target, timestamp)})" if target is not None else ""
                plan_day["blocked_solar_charge_timestamps"][timestamp] = {
                    "reason": (
                        f"<details><summary>{emoji_parse({'blocked_solar_charge': True})}{ctx.r('title.blocked_solar')}{charged_at}</summary>"
                        f"{ctx.r('solar_sold_for')}: **{hour.sell:.2f} {ctx.valuta_kwh}**{' · ' + later if later else '<br>'}{level_text}"
                        "</details>"
                    )
                }
            elif rule == CHOSEN_HOUR_RULE:
                # chosen for charging, but there is no room: the battery keeps its energy in the hour
                plan_day["blocked_discharge_timestamps"][timestamp] = (
                    f"<details><summary>{emoji_parse({CHOSEN_HOUR_RULE: True})}{ctx.r('title.chosen_hour_hold')}</summary>"
                    f"{ctx.r('chosen_hour')}<br>{level_text}"
                    "</details>"
                )
            elif rule == STORM_RULE:
                # held for the storm warning: the battery keeps its energy
                plan_day["blocked_discharge_timestamps"][timestamp] = (
                    f"<details><summary>{emoji_parse({STORM_RULE: True})}{ctx.r('title.storm_hold')}</summary>"
                    f"{self.storm_reason(ctx, self.storm_state['plan'], timestamp)}<br>{level_text}"
                    "</details>"
                )
            elif rule == LEVEL_TARGET_RULE:
                # held for the battery level target: the battery keeps its energy until the time
                plan_day["blocked_discharge_timestamps"][timestamp] = (
                    f"<details><summary>{emoji_parse({LEVEL_TARGET_RULE: True})}{ctx.r('title.level_target_hold')}</summary>"
                    f"{self.level_target_reason(ctx, timestamp)}<br>{level_text}"
                    "</details>"
                )
            elif rule == "only_discharge_on_profit":
                # held back without a later, more expensive use: the energy is worth more kept
                plan_day["blocked_discharge_timestamps"][timestamp] = (
                    f"<details><summary>{emoji_parse({'only_discharge_on_profit': True})}{ctx.r('title.no_profit')}</summary>"
                    f"{ctx.r('price_now')}: **{hour.buy:.2f} {ctx.valuta_kwh}** · {ctx.r('worth_more_later')}<br>{level_text}"
                    "</details>"
                )
            elif rule == "prioritize_discharge_hours_by_energy_cost":
                later = (
                    f"{ctx.r('used_instead_at', time=when(target), price=f'{hours[target].buy:.2f} {ctx.valuta_kwh}')}<br>"
                    if target is not None else f"{ctx.r('worth_more_later')}<br>"
                )
                title = ctx.r("title.most_expensive_prioritized") + (f" ({clock(target, timestamp)})" if target is not None else "")
                plan_day["blocked_discharge_timestamps"][timestamp] = (
                    f"<details><summary>{emoji_parse({'prioritize_discharge_hours_by_energy_cost': True})}{title}</summary>"
                    f"{ctx.r('price_now')}: **{hour.buy:.2f} {ctx.valuta_kwh}** · {later}{level_text}"
                    "</details>"
                )
            if old > 0.0 and action == "discharge_allowed":
                # like the rule: the battery is used in the hours where it holds energy older than the max. age
                plan_day["force_powerwall_max_hours_old_discharge_timestamps"][timestamp] = self.old_energy_entry(ctx, hour.buy, old, level_text)

        # the reasons are built before anything is swapped: a failing text leaves the plan without that reason, never half swapped
        no_sale_reasons = {}
        try:
            for day in days:
                if not new_plan[day]["force_discharge_timestamps"]:
                    no_sale_reasons[day] = self.optimal_no_sale_reason(ctx, hours, optimal, battery_steps, day)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The reason for no sale of the optimiser could not be written")
            no_sale_reasons = {}
        ctx.charge_hours.clear()
        ctx.charge_hours.update(new_charge_hours)
        for day in days:
            # the reason for no sale comes from the optimiser's own numbers (optimal_no_sale_reason), never the rules' one
            ctx.charging_plan[day].pop("force_discharge_timestamps_empty", None)
            if no_sale_reasons.get(day):
                new_plan[day]["force_discharge_timestamps_empty"] = no_sale_reasons[day]
            ctx.charging_plan[day].update(new_plan[day])
            ctx.charging_plan[day]["total_cost"] = sum(
                session["Cost"] or 0.0 for ts, session in new_charge_hours.items() if days_between(ctx.current_hour, ts) == day
            )
        return round(new_total_cost, 2), round(new_total_kwh, 2)
