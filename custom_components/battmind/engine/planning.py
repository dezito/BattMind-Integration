"""The current plan: what the battery should do right now."""
from __future__ import annotations

import datetime
import hashlib
import logging

from ..const import (
    ACTION_VALID_INTERVALS, ACTION_VALID_MIN_MINUTES, BATTERY_IDLE_W, CHARGING_TYPES, CONTROLLABLE_ACTIONS, EMOJI_DESCRIPTION_GROUPS, LEARNING_MIN_DAYS,
    LIVE_SETTINGS,
)
from .planner.future.optimizer import SALE_RULES
from ..utils.formatting import active_charging_rules, emoji_parse, emoji_rules
from ..utils.helpers import float_or_none, limit_dict_size, reset_time_to_hour, start_of_day

_LOGGER = logging.getLogger(__name__)

FORCED_ACTION_FAILURES = 2  # failed calculations in a row before a forced mode is ended


class Planning:
    """The current plan: what the battery should do right now."""

    def plan_inputs_hash(self) -> str:
        """Hash of everything the plan depends on. The plan is skipped when it is unchanged."""
        cache = self.grid_price_cache
        settings = self._snap.settings if self._snap else {}
        ev_charging = self._snap.ev_charging if self._snap else []
        data = (
            reset_time_to_hour(self.now()),
            # the price period going on: a session runs in its own period, so a new period can book what an ended one left
            self.price_provider.current_price_timestamp(self.now()) if self.price_provider else None,
            self.price_provider.current_price_timestamp(self.now(), sell_prices=True) if self.price_provider else None,
            self.forecast_type,
            cache.get("using_offline_prices"),
            tuple(cache.get("prices", {}).items()),
            tuple(self.sell_price_cache.get("prices", {}).items()),
            self.get_battery_level(),
            tuple(self.battery_expenses.items()),
            # not the settings of the values for other consumers (LIVE_SETTINGS): they never change the plan
            tuple(sorted((key, value) for key, value in settings.items() if key not in LIVE_SETTINGS)),
            ev_charging,  # only shown in the overview (🚗 cars), but it has to follow the cars' plans
            self.storm_hash(),  # a warning that starts, ends or changes level changes the plan, and so does a storm of the gust forecast
            self.charge_taper(),  # a new measurement can change what the battery takes
            self.discharge_taper(),  # ... and what it gives at a low level
            self.battery_size_used(),  # the measured capacity the plan counts on (switch learn_battery_capacity)
            self.standby_drain_kwh(),  # the standby use the plan counts on (switch standby_drain_in_plan): a new measurement
            self.full_charge_hash(),  # a full charge that becomes due or is done
            self.level_target_hash(),  # the time of the battery level target has passed, or a day got its prices
            self.grid_hours_hash(),  # a quiet hour or a chosen hour is over, chosen or removed
            self.reserve_hash(),  # a new measurement of the forecast error changes the reserve (switch forecast_error_reserve)
            self.solar_correction_hash(),  # a new factor changes the solar forecast (switch solar_forecast_correction)
        )
        return hashlib.blake2b(repr(data).encode(), digest_size=16).hexdigest()

    def append_overview_output(self, title: str) -> None:
        key = f"{self.now().strftime('%Y-%m-%d %H:%M')} {title}"
        if key not in self.overview_history:
            self.overview_history[key] = [self.last_overview]
            self.overview_history = limit_dict_size(self.overview_history, 10)

    def emoji_description(self) -> None:
        lines = [f"## {self.t('ui.emoji_description.header')} ##"]
        for group in EMOJI_DESCRIPTION_GROUPS:
            entries = sorted(((key, entry) for key, entry in CHARGING_TYPES.items() if entry["group"] == group), key=lambda kv: kv[1]["priority"])
            items = [f"**{entry['emoji']} {self.t(f'charging_type.{key}.description', default='No description')}**" for key, entry in entries]
            if items:
                lines.append(f"### {self.t(f'ui.emoji_description.groups.{group}')}")
                lines.extend(f"* {item}" for item in items)
        self.set_state("emoji_description", self.t("ui.emoji_description.markdown_hint", name=self.name))
        self.set_attr("emoji_description", "description", "\n".join(lines))

    def set_default_entity_states(self) -> None:
        self.set_state("overview", self.t("ui.set_default_entity_states.markdown_guide", name=self.name))
        if not self.last_overview:
            self.last_overview = f"<center>\n\n**{self.t('ui.set_default_entity_states.no_overview')}**\n\n</center>"
            self.set_attr("overview", "overview", self.last_overview)

    def _plan_today(self) -> dict:
        today = self.plan.get(0, {})
        return today if today.get("start_of_day") == start_of_day(self.now()) else {}

    def _current_hour_in(self, key: str):
        """Timestamp in today's plan[key] with the current hour, else None."""
        current_hour = self.now().hour
        for timestamp in self._plan_today().get(key, ()):
            if timestamp.hour == current_hour:
                return timestamp
        return None

    def current_hour_in_charge_hours(self):
        """The charge session whose buy price period is going on now, else None.

        A session is for its price period: with 15 minute prices one at 03:30 charges from 03:30 to 03:45, not from
        03:00. An hour with one price period (hourly prices, an hour filled from the price history) is charged the
        whole hour; without a price provider the hour is the period."""
        now = self.now().replace(tzinfo=None)
        current_hour = reset_time_to_hour(now)
        for timestamp in self.charge_hours:
            if not isinstance(timestamp, datetime.datetime) or reset_time_to_hour(timestamp) != current_hour:
                continue
            if self.price_provider is None or timestamp <= now < self.price_provider.buy_period_end(timestamp):
                # the plan never has a session in a closed hour, but an old plan can (the hour was closed since, and no new plan
                # could be made): the same decision is asked again here (engine/grid_hours.py)
                return timestamp if self.grid_charge_allowed_now() else None
        return None

    def solar_block_released(self) -> bool:
        """The battery ran something else than blocked_solar_charge earlier in the current hour.

        Solar charging is then not blocked again before the next hour, so the battery can switch from
        blocked to charging once an hour, but not back and forth every few minutes.
        """
        return self.unblocked_hour == reset_time_to_hour(self.now())

    def current_period_in_force_discharge(self):
        now = self.now()
        periods = self.price_provider.sell_periods_in_hour(now) if self.price_provider else 1
        period_length = datetime.timedelta(minutes=60 / periods)
        for timestamp in self._plan_today().get("force_discharge_timestamps", {}):
            if timestamp <= now < timestamp + period_length:
                return timestamp
        return None

    def stamp_action(self) -> None:
        """When the published action was calculated (updated) and until when it counts (valid_until).

        The blueprint's fail-safe ends a forced mode that is not renewed, so only a calculation that succeeded stamps it:
        three planning intervals, at least ACTION_VALID_MIN_MINUTES (a long job may delay a run)."""
        if self._snap is None:
            return
        tz = self._snap.tz
        calculated = self.now().replace(tzinfo=tz)  # fold is kept, so the repeated hour in the autumn is the right one
        minutes = max(ACTION_VALID_INTERVALS * int(self.config["cron_interval"]), ACTION_VALID_MIN_MINUTES)
        # added in UTC: adding to a local time counts wall clock time across the summer time changes
        valid_until = (calculated.astimezone(datetime.timezone.utc) + datetime.timedelta(minutes=minutes)).astimezone(tz)
        self.set_attr("powerwall_action", "updated", calculated.isoformat(timespec="seconds"))
        self.set_attr("powerwall_action", "valid_until", valid_until.isoformat(timespec="seconds"))

    def battery_temperature_state(self) -> tuple[str, float | None, bool]:
        """(the temperature sensor, "" without one; its value in °C, None when unknown; whether the battery must stop)."""
        entity_id = self.config["home"]["entity_ids"].get("battery_temperature_entity_id", "")
        temperature = float_or_none(self.entity_state(entity_id)) if entity_id else None
        if temperature is not None and self._snap:
            unit = self._snap.units.get(entity_id)
            if unit in ("°F", "F"):
                temperature = (temperature - 32.0) * 5.0 / 9.0
            elif unit in ("K", "kelvin"):
                temperature -= 273.15
        minimum, maximum = self.config["solar"]["battery_temperature_min"], self.config["solar"]["battery_temperature_max"]
        stop = bool(entity_id) and (temperature is None or not minimum <= temperature <= maximum)
        return entity_id, temperature, stop

    def end_forced_action(self, start_failed: bool = False) -> None:
        """After a calculation that keeps failing: normal operation instead of a forced mode, one of the modes that keep
        the inverter away from it, the same ones the blueprint's fail-safe ends (the temperature stop where the
        temperature asks for it). Nothing else is changed, and the action is not renewed (stamp_action).

        Grid charging is ended at the first failure when the hour going on is one the grid may not charge in (a quiet hour, or an hour
        the user has closed) and the last plan did not release it (engine/grid_hours.py closed_hour_now()).

        Until a calculation has succeeded the forced mode is the one from before the restart or reload (restored_action).
        start_failed: no calculation will run at all, so it does not wait for failures.

        A stop the automation test held when the restart came is ended too (the test is over); a real stop never is."""
        forced = self.last_powerwall_action or self.restored_action
        test_stop = not self.last_powerwall_action and self.restored_test and forced == "battery_stopped"
        closed = forced == "grid_charging" and self._automation_hold is None and self.closed_hour_now()
        if (
            (not start_failed and self.error_count < FORCED_ACTION_FAILURES and not closed)
            or self._automation_hold is not None
            or not (forced in CONTROLLABLE_ACTIONS or test_stop)
        ):
            return
        action = "battery_stopped" if self.battery_temperature_state()[2] else "discharge_allowed"
        _LOGGER.warning(
            "%s: %s is ended with %s",
            "BattMind could not start" if start_failed
            else "The calculation failed, and the grid may not charge in this hour" if closed else "The calculation keeps failing",
            forced, action,
        )
        self.set_state("powerwall_action", action)
        self.last_powerwall_action = self._published_action = action
        self.live_status_clear()
        self.plan_check_note(action)
        self.unblocked_hour = reset_time_to_hour(self.now())

    def end_action_after_failed_start(self) -> None:
        """The job of a start that failed before the calculations were scheduled. It touches no database."""
        self.end_forced_action(start_failed=True)

    def calculation_failed(self, error: Exception | str) -> str:
        """The job for a calculation whose data could not be collected: it counts like a calculation that fails, but never
        reloads. A reload can't bring the data back, and a start that fails on it would leave BattMind stopped."""
        self._calculation_failed(error, reload=False)
        self.publish_appliance_advice()  # no advice on the plan from before (engine/appliance_advice.py)
        return self.last_powerwall_action

    def _calculation_failed(self, err: Exception | str, reload: bool = True) -> None:
        """A calculation that did not get through: tell, count, reload after the third (reload), and end a forced mode."""
        t = self.t
        detail = f"{err} {type(err)}" if isinstance(err, Exception) else err
        count = f"{self.error_count + 1}/3 before reload" if reload else f"{self.error_count + 1} in a row"
        self.notify(
            f"Error running charge_if_needed() ({count}): {detail}",
            title=f"{self.title} error",
            notification_id=f"{self.name}_charge_if_needed_restart_count_error",
        )
        # for the AI tools (llm_tools.py): this calculation did not get through, whatever the plan said before
        self.set_attr("powerwall_action", "calculation_ok", False)
        try:
            self.value_not_known("unknown")  # 💎 the value of a kWh now (plan_value.py) is not that of the last plan
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The value of a kWh in the battery could not be cleared")
        self.error_count += 1
        if self.error_count >= 3 and self._out is not None:
            self._out.request_reload = reload
            self.notice("job_failing", True, error=f"{err}"[:300])  # (pushed once: a reload loop that keeps failing is one problem)
        error_rule = f"{emoji_parse({'error': True})}{t('ui.charge_if_needed.calculation_error', error=err)}"
        self.set_charging_rule(error_rule)
        try:
            # an expired or dropped test action must not stay on the sensor because this calculation failed
            if self._automation_hold is not None and self.now() >= self._automation_hold["until"]:
                self._automation_hold, self._automation_abort = None, "expired"
            # a hold for another consumer is a forced mode too: it ends with the forced modes, after FORCED_ACTION_FAILURES
            if self.error_count >= FORCED_ACTION_FAILURES and self._source_holds:
                _LOGGER.warning("The calculation keeps failing: the holds of other consumers end")
                self._source_holds.clear()
                self._set_battery_hold_attributes(False)
            self.end_forced_action()
            self.automation_test_settle()
            hold = self._automation_hold
            if hold is not None and self._published_action == hold["action"]:
                # the held action is still on the sensor: the rule still says that the test runs, with the error under it
                test_rule = t("ui.automation_test.rule", action=t(f"ui.automation_test.action.{hold['action']}"))
                self.set_charging_rule(f"🧪{test_rule}\n{error_rule}")
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not put the real action back after a failed calculation")

    def charge_if_needed(self, force_recalculate: bool = False) -> str:
        """Update the plan and decide what the battery should do right now."""
        t = self.t
        current_rules: dict = {}
        reason_code = "not_planned"  # why the action is what it is (llm_tools.py reads it; codes, no text)
        old_energy_hour = False  # the max. age rule's discharge hour: a battery hold does not keep old energy in the battery
        try:
            self.full_charge_check()  # before the plan: a full battery ends a due full charge
            # the hours a period of extra consumption has covered so far: kept out of the history and the correction
            self.remember_extra_consumption_hours()
            # the holiday periods the switch made (engine/holiday.py): kept out of the history and the correction from now on
            self.remember_holiday_hours()
            level_entity = self.config["home"]["entity_ids"]["powerwall_battery_level_entity_id"]
            if level_entity:
                # push notification: no level for BATTERY_LEVEL_MAX_AGE, so the plan runs on the fail-safe 100 % (get_battery_level)
                self.notice("battery_level_lost", self.get_battery_level_or_none() is None, entity=level_entity)
            self.cheap_grid_charge_hours(force_recalculate=force_recalculate)
            # for the problem sensor (no push): no price source has given prices for 2 hours, so the plan guesses from earlier ones
            buy_missing = self.grid_price_cache.get("using_offline_prices") is True
            self.notice("prices_missing", buy_missing)
            # the same for the sell prices, where they matter: a sensor for them is chosen, and there is sun or a sale rule to sell with
            # (without buy prices either it is one problem, not two)
            sells = self.price_provider is not None and self.price_provider.sell_sensor_chosen() and (
                self.is_solar_configured() or any(self.enabled(rule) for rule in SALE_RULES)
            )
            self.notice("sell_prices_missing", sells and not buy_missing and self.sell_price_cache.get("using_offline_prices") is True)
            try:
                self.extra_consumption_publish()  # every run: a period starts and ends between two plans too
            except Exception:  # noqa: BLE001 - the table of the extra consumption never fails the plan
                _LOGGER.exception("The extra consumption could not be published")

            # push notification: the battery is stopped because of its temperature (unavailable is a stop too: nothing is known)
            temperature_entity, temperature, stopped_by_temperature = self.battery_temperature_state()
            if temperature_entity and temperature is None:
                action = "battery_stopped"
                reason_code = "temperature_unknown"
                rule = t("ui.charge_if_needed.temperature_unavailable")
            elif stopped_by_temperature:
                action = "battery_stopped"
                reason_code = "temperature_stop"
                rule = t(
                    "ui.charge_if_needed.temperature_safety_stop",
                    temperature=f"{temperature:.1f}",
                    minimum=f"{self.config['solar']['battery_temperature_min']:.1f}",
                    maximum=f"{self.config['solar']['battery_temperature_max']:.1f}",
                )
            elif (charge_hour := self.current_hour_in_charge_hours()) is not None:
                action = "grid_charging"
                reason_code = "planned_charging"
                current_rules.update(active_charging_rules(self.charge_hours[charge_hour]))
                rule = t("ui.charge_if_needed.planned_charging", emoji=emoji_parse(self.charge_hours[charge_hour]))
            elif (sale_period := self.current_period_in_force_discharge()) is not None:
                # a storm warning keeps its level: nothing is exported under it, whatever the plan lists for the hour. The same for
                # the level a battery level target can still be reached from
                usage_floor = max(
                    self.config["solar"]["powerwall_battery_level_min"], self.usage_reserve_level(), self.storm_floor_now(),
                    self.level_target_floor_now(),
                )
                # a sale only on a real level: never on the 100 % fail-safe of a lost sensor
                level = self.get_battery_level_or_none()
                if level is not None and level > usage_floor:
                    action = "force_discharge"
                    reason_code = "force_discharge"
                    current_rules["force_discharge"] = True
                    # the rule that sells (most profit, old energy, ...) for the analysis per rule
                    current_rules.update(emoji_rules(self._plan_today()["force_discharge_timestamps"][sale_period].get("emoji", "")))
                    rule = t("ui.charge_if_needed.force_discharge")
                else:
                    # The export reserve is still available to normal house consumption.
                    action = "discharge_allowed"
                    # no level (the sensor is lost) or the level at the reserve: the same action, a different reason
                    reason_code = "battery_level_unknown" if level is None else "export_reserve"
                    rule = t("ui.charge_if_needed.discharge_allowed")
            elif self._current_hour_in("discharge_timestamps") is not None:
                action = "discharge_allowed"
                reason_code = "planned_discharge"
                rule = t("ui.charge_if_needed.discharge_allowed")
            elif self._current_hour_in("force_powerwall_max_hours_old_discharge_timestamps") is not None:
                action = "discharge_allowed"
                reason_code = "max_hours_old_discharge"
                current_rules["force_powerwall_max_hours_old_discharge"] = True
                rule = t("ui.charge_if_needed.force_powerwall_max_hours_old_discharge")
            elif self._current_hour_in("blocked_solar_charge_timestamps") is not None:
                action = "blocked_solar_charge"
                reason_code = "blocked_solar"
                rule = t("ui.charge_if_needed.blocked_solar_charge")
            else:
                action = "force_solar_only_charging"
                reason_code = "not_planned"
                rule = t("ui.charge_if_needed.not_charging")

            if temperature_entity:
                self.notice("temperature_stop", stopped_by_temperature, detail=rule.split("\n")[0] if stopped_by_temperature else "")

            # the max. age hour is marked on its own: the branch above is not reached when the hour is also a normal discharge
            # hour (discharge_timestamps), so the flag comes from the timestamps, not from the branch
            old_energy_hour = action == "discharge_allowed" and self._current_hour_in("force_powerwall_max_hours_old_discharge_timestamps") is not None
            if (supported := self.supported_action(action)) != action:
                # the rules don't plan an action the inverter can't run, this only catches leftovers
                _LOGGER.debug("Battery action %s is not supported by the inverter, running %s", action, supported)
                current_rules.clear()
                action = supported
                reason_code = "not_supported"
                rule = t(f"ui.charge_if_needed.{'discharge_allowed' if action == 'discharge_allowed' else 'not_charging'}")

            if (float_or_none(self.entity_state(self.config["solar"]["entity_ids"]["production_entity_id"])) or 0.0) > 0:
                current_rules["solar"] = True

            if self.is_learning():
                rule += f"\n📚{t('ui.charge_if_needed.learning', days=self.consumption_days_known(), needed=LEARNING_MIN_DAYS)}"

            to_timestamp = self.now()
            from_timestamp = to_timestamp - datetime.timedelta(minutes=self.config["cron_interval"])
            watt_flow = int(self._wc.average(self.config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"], from_timestamp, to_timestamp))
            if watt_flow != 0:
                # normalised: + = charging, - = discharging; below BATTERY_IDLE_W it is the battery's own standby use
                charging = (watt_flow if self.config["home"]["invert_powerwall_watt_flow_entity_id"] else -watt_flow) > 0
                key = "idle_watt" if abs(watt_flow) < BATTERY_IDLE_W else "charging_watt" if charging else "discharging_watt"
                rule += f"\n{emoji_parse(current_rules)}{t(f'ui.charge_if_needed.{key}', watt=watt_flow)}{emoji_parse({'average': True})}"
            # the test of the user's automation (engine/automation_test.py) publishes another action for a while: the plan, the
            # rules of the planner and the unblocked hour stay what the plan decided, only the published action is held
            held = self.automation_hold_action(action)
            # a hold for another consumer (engine/battery_hold.py) only changes what is published: the plan and its rule stay
            hold = None if held is not None else self.battery_hold_action(action, old_energy_hour)
            if held is None:
                self.session_rules.update(current_rules)
                self.set_charging_rule(rule if hold is None else f"{self.battery_hold_text()}\n{rule}")
            else:
                self.set_charging_rule(f"🧪{t('ui.automation_test.rule', action=t(f'ui.automation_test.action.{held}'))}")
            published = held or hold or action
            self.set_state("powerwall_action", published)
            # the rules that made the action, as codes (llm_tools.py reads them; their texts are charging_type.<code>.description)
            # the test of the user's automation is not the plan: it carries none of the plan's rules
            self.set_attr("powerwall_action", "automation_test", held is not None)
            self.set_attr("powerwall_action", "reason_code", reason_code if held is None else "automation_test")
            self.set_attr("powerwall_action", "rules_now", [] if held is not None else sorted(
                key for key, value in current_rules.items() if value is True))
            self._set_battery_hold_attributes(hold is not None)
            self.live_status_update(action, held is not None)
            if self._out is not None:
                self._out.held = held is not None
            self._published_action = published
            self._plan_rule, self._plan_old_energy = rule, old_energy_hour
            self.plan_check_note("test" if held or hold else action)
            if action != "blocked_solar_charge":
                self.unblocked_hour = reset_time_to_hour(self.now())
            if action != self.last_powerwall_action:
                _LOGGER.info("Battery action: %s (%s)", action, rule.split("\n")[0])
            self.last_powerwall_action = action
            self.error_count = 0
            self.notice("job_failing", False)
            self.stamp_action()  # last: only a calculation that got all the way through renews the action
            self.set_attr("powerwall_action", "calculation_ok", True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Error running charge_if_needed()")
            self._calculation_failed(err)
        # the values for the user's other consumers, also after a failed plan (each in its own try, engine/live_values.py)
        self.publish_live_values()
        self.publish_appliance_advice()  # start an appliance now or wait (engine/appliance_advice.py), also in its own try
        self.month_bill_publish()  # only the first plan, a new day and another fixed amount are news (engine/analysis/month_bill.py)
        return self.last_powerwall_action
