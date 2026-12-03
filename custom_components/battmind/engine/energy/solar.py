"""Local (solar) energy and the solar database."""
from __future__ import annotations

from copy import deepcopy

from ...const import WEATHER_CONDITION_DICT
from ...utils.helpers import get_closest_key, same_clock_hour
from ...utils.power import charge_shares
from .forecast import SOLAR_SCORES


class EnergySolar:
    """Local (solar) energy and the solar database."""

    def _local_energy(self, from_timestamp, to_timestamp, without_all_exclusion: bool):
        """(local energy surplus W, solar only surplus W, solar W, local energy W) in a window."""
        values = self.power_values(from_timestamp, to_timestamp)
        # never below zero: an ignored consumer that reads above the house sensor would otherwise count as extra surplus
        house = max(values["power_consumption_without_all_exclusion" if without_all_exclusion else "power_consumption_without_ignored"], 0.0)
        solar = values["solar_production"]
        local = solar + values["powerwall_discharging_consumption"]
        surplus = round(min(max(local - house, 0.0), self.config["solar"]["inverter_discharging_power_limit"]), 2)
        return surplus, max(solar - house, 0.0), solar, local

    def local_energy_available(self, period=None, from_timestamp=None, to_timestamp=None, solar_only=False,
                               without_all_exclusion=False) -> float:
        """Power (W) available from solar (+ battery unless solar_only) after the house consumption."""
        if period is not None:
            period = max(period, self.config["cron_interval"])
        from_timestamp, to_timestamp = self._window(from_timestamp, to_timestamp, period)
        surplus, solar_surplus, _, _ = self._local_energy(from_timestamp, to_timestamp, without_all_exclusion)
        return solar_surplus if solar_only else surplus

    def kwh_charged_by_solar(self) -> None:
        """Add the solar energy charged into the battery the last hour to the kWh sensor."""
        if not self.is_solar_configured():
            return
        data = self.power_values(period=60)
        _, solar_share = charge_shares(data)
        solar_watt = data["powerwall_charging_consumption"] * solar_share
        if solar_watt and self._out is not None:
            self._out.solar_kwh_increment += round(solar_watt / 1000, 3)

    def _power_consumption_available(self) -> bool:
        entity_id = self.config["home"]["entity_ids"]["power_consumption_entity_id"]
        return not entity_id or self.is_entity_available(entity_id)

    def inverter_available(self) -> bool:
        return self.is_solar_configured() and self._power_consumption_available()

    def load_solar_available_db(self, database) -> None:
        database = deepcopy(database) if isinstance(database, dict) else {}
        database.pop("version", None)
        for hour in range(24):
            scores = database.setdefault(hour, {})
            for score in SOLAR_SCORES:
                scores.setdefault(score, [])
        self.solar_available_db = database

    def solar_available_append_to_db(self, power: float) -> None:
        if not self.inverter_available():
            return
        if not self.solar_available_db:
            self.load_solar_available_db({})
        hour = self.now().hour
        forecast = self.get_forecast(self.now())
        if forecast is not None:
            score = get_closest_key(self.forecast_score(forecast), self.solar_available_db[hour], return_key=True)
        else:
            weather = self.config["forecast"]["entity_ids"]
            condition = self.entity_state(weather["hourly_service_entity_id"]) or self.entity_state(weather["daily_service_entity_id"])
            score = WEATHER_CONDITION_DICT.get(condition, 50.0)
            score = get_closest_key(score, self.solar_available_db[hour], return_key=True)
        keep = self.config["database"]["solar_available_db_data_to_save"]
        scores = self.solar_available_db[hour]
        now = self.now()
        # one row per hour: a retried hour end replaces its own row, which another forecast may have put in another score
        for key, rows in scores.items():
            scores[key] = [row for row in rows if not same_clock_hour(row[0], now)]
        scores[score] = [[now, power], *scores.get(score, [])][:keep]
        self.mark_dirty("solar_available")
