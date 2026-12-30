"""Battery level, charging loss and efficiency."""
from __future__ import annotations

import datetime
import logging
import math

from ..utils.capacity import capacity_summary, used_capacity
from ..utils.efficiency import EfficiencyCurve, efficiency_at_power, learned_efficiency_curve, parse_efficiency_curve
from ..utils.helpers import float_or_none
from ..utils.level_guard import LEVEL_HOLD_SECONDS, LevelLimits, LevelState, live_level
from ..utils.discharge_taper import DischargeCaps, discharge_caps, discharge_energy_kwh
from ..utils.standby import clean_standby, standby_power
from ..utils.taper import TaperCaps, charge_energy_kwh, taper_caps
from .analysis.helpers import LOSS_DAY_MIN_CHARGED, loss_days, period_loss

_LOGGER = logging.getLogger(__name__)

# How long ago a battery level sensor may have stopped giving numbers for its last recorded number to still be used
BATTERY_LEVEL_MAX_AGE = datetime.timedelta(hours=2)
# full charges (kWh charged = this many battery sizes) the history must hold before the measured loss is used
LOSS_MEASURE_MIN_CYCLES = 6


class Battery:
    """Battery level, charging loss and efficiency."""

    def level_limits(self) -> LevelLimits:
        """The battery size and the largest charge or discharge power the battery level can change by (utils/level_guard.py)."""
        solar = self.config.get("solar") or {}
        size = float_or_none(solar.get("powerwall_battery_size")) or 0.0
        power = max(abs(getattr(self, "max_kwh_charging", 0.0) or 0.0), abs(getattr(self, "max_kwh_discharging", 0.0) or 0.0))
        return LevelLimits(size, power)

    def get_battery_level_or_none(self, stale_ok: bool = True) -> float | None:
        """The battery level from a real sample (the sensor, or with stale_ok its last believed level if it was lost less
        than BATTERY_LEVEL_MAX_AGE ago), None when there is none: never the fail-safe level of get_battery_level().

        A reading the battery cannot have reached is not believed (utils/level_guard.py): while it is held the believed
        level is returned with stale_ok and None without it, as for a lost sensor. Readings outside -2..102 % are no level."""
        entity_id = self.config["home"]["entity_ids"]["powerwall_battery_level_entity_id"]
        value = float_or_none(self.entity_state(entity_id))
        if value is not None and not math.isfinite(value):
            value = None  # "nan" and "inf" are not a battery level: handled like an unavailable sensor
        limits = self.level_limits()
        if value is not None:
            level, held, lost_ts = self._judged_level(entity_id, value, limits)
            if held:
                if not stale_ok:
                    return None
                # the believed level was lost longer ago than a sale may rest on: no number (the fail-safe), not the old level
                if lost_ts is not None and self._wc._ts(self.now()) - lost_ts > BATTERY_LEVEL_MAX_AGE.total_seconds():
                    return None
                return level
            if level is not None:
                return level
        if stale_ok and self._wc is not None:
            return self._wc.last_numeric(entity_id, self.now() - BATTERY_LEVEL_MAX_AGE, limits)
        return None

    def _judged_level(self, entity_id: str, value: float, limits: LevelLimits) -> tuple[float | None, bool, float | None]:
        """(level, held, the time the believed level was lost) for the sensor's reading now, judged after its history; cached
        per job and reading."""
        now_ts = self._wc._ts(self.now()) if self._wc is not None else 0.0
        key = ("battery_level", value, now_ts)
        if key not in self._job_cache:
            state = self._wc.level_scan(entity_id, limits)[1] if self._wc is not None else LevelState()
            level, held, lost_ts = live_level(state, value, now_ts, limits)
            if held:
                _LOGGER.warning(
                    "Battery level %s reads %s %%, which the battery cannot have reached: it is not believed, the last believed "
                    "level, %s %%, is used until the reading has been shown for %d minutes",
                    entity_id, value, level, int(LEVEL_HOLD_SECONDS // 60),
                )
            self._job_cache[key] = (level, held, lost_ts)
        return self._job_cache[key]

    def get_battery_level(self) -> float:
        value = self.get_battery_level_or_none()
        if value is None:
            entity_id = self.config["home"]["entity_ids"]["powerwall_battery_level_entity_id"]
            _LOGGER.warning("Cant get the battery level from %s (no number for the last %s minutes), using 100", entity_id, int(BATTERY_LEVEL_MAX_AGE.total_seconds() // 60))
            return 100.0
        return value

    def charge_taper(self) -> TaperCaps:
        """The battery level bands where the battery takes less than its charge rate ((band start %, cap kW), ...), () when it
        doesn't taper, has too few measurements or the switch learn_charge_taper is off."""
        if "charge_taper" not in self._job_cache:
            self._job_cache["charge_taper"] = (
                taper_caps(self.analysis_db.get("taper"), self.max_kwh_charging) if self.enabled("learn_charge_taper") else ()
            )
        return self._job_cache["charge_taper"]

    def discharge_taper(self) -> DischargeCaps:
        """The battery level bands where the battery gives less than its discharge power ((band start %, cap kW), ...), measured or
        estimated below the measured bands; () when it doesn't taper, has too few measurements or learn_discharge_taper is off."""
        if "discharge_taper" not in self._job_cache:
            self._job_cache["discharge_taper"] = (
                discharge_caps(self.analysis_db.get("taper"), abs(self.max_kwh_discharging)) if self.enabled("learn_discharge_taper") else ()
            )
        return self._job_cache["discharge_taper"]

    def discharge_rate_kwh(self, level: float | None, max_kwh: float | None = None, hours: float = 1.0) -> float:
        """kWh (AC) the battery can give in `hours` (an hour by default) that start at this battery level: the discharge power, or
        less where the battery tapers (the time is walked down through the bands). Without a taper the discharge power; without
        a level the slowest band (an unknown level never promises the full power, as in discharge_rate_at)."""
        max_kwh = abs(self.max_kwh_discharging) if max_kwh is None else abs(max_kwh)
        caps = self.discharge_taper()
        if not caps:
            return max_kwh * hours
        if level is None:
            return min(max_kwh, *(cap for _band, cap in caps)) * hours
        return discharge_energy_kwh(caps, level, hours, max_kwh, self.percentage_to_kwh(1.0), self.battery_efficiency())

    def charge_rate_kwh(self, level: float | None, max_kwh: float | None = None) -> float:
        """kWh (AC) the battery can take in an hour that starts at this battery level: the charge rate, or less where the battery
        tapers (the hour is walked through the bands). Without a level, or a taper, the charge rate."""
        max_kwh = self.max_kwh_charging if max_kwh is None else max_kwh
        caps = self.charge_taper()
        if not caps or level is None:
            return max_kwh
        return charge_energy_kwh(caps, level, 1.0, max_kwh, self.percentage_to_kwh(1.0), self.battery_efficiency())

    def measured_efficiency_in_use(self) -> bool:
        """The plan uses a measured efficiency curve (for a direction without a configured one): it was measured with the configured
        battery size, so it already takes a size that is too big into account (utils/efficiency.py)."""
        return any(self.learned_curve_in_use(direction) for direction in ("charging", "discharging"))

    def learned_curve_in_use(self, direction: str) -> bool:
        """The plan uses the measured efficiency curve of this direction ("charging"/"discharging"): no configured one."""
        if not self.enabled("enhance_battery_efficiency"):
            return False
        return not parse_efficiency_curve(self.config["solar"].get(f"battery_{direction}_efficiency_curve")) and bool(self.learned_efficiency_curve(direction))

    def standby_curve_skips(self) -> tuple[bool, bool]:
        """(charging, discharging): the measured efficiency curve of that direction is in use. It is measured as energy against
        the level while the battery charges or discharges, so it already holds the standby use of those hours: the plan takes
        no standby drain in the part of an hour that charges (discharges) with it (user decision, optimizer.py standby_curve_share())."""
        return self.learned_curve_in_use("charging"), self.learned_curve_in_use("discharging")

    def battery_size_used(self) -> tuple[float, str]:
        """(kWh per 100 % of the battery level the plan counts on, where it comes from).

        The configured size ("configured"), except with the switch learn_battery_capacity on, when the measured capacity is clearly
        below it (utils/capacity.used_capacity: the charging bound, rounded down, never above the configured size): then that
        ("measured"). With a measured efficiency curve in use the configured size stays ("efficiency"): that curve was measured with
        it and already absorbs the difference, so changing the size too would correct twice. The measuring itself, the efficiency
        and the taper measurements, and the what-if (no measurements of its own) always use the configured size.

        It must never call charging_efficiency(), discharging_efficiency() or get_charging_loss(): get_charging_loss() calls
        this (measured_efficiency_in_use() only looks at the curves, never at the loss)."""
        if "battery_size" not in self._job_cache:
            configured = float(self.config["solar"]["powerwall_battery_size"])
            size, source = configured, "configured"
            if self.enabled("learn_battery_capacity"):
                database = getattr(self, "analysis_db", None) or {}
                learned = used_capacity(capacity_summary(database.get("capacity"), configured), configured)
                if learned is not None:
                    size, source = (configured, "efficiency") if self.measured_efficiency_in_use() else (learned, "measured")
            self._job_cache["battery_size"] = (size, source)
        return self._job_cache["battery_size"]

    def kwh_to_percentage(self, kwh: float) -> float:
        return kwh / self.battery_size_used()[0] * 100

    def percentage_to_kwh(self, percentage: float) -> float:
        return percentage * self.battery_size_used()[0] / 100

    def kwh_needed_for_charging(self, target_level=None, battery=None) -> float:
        target_level = self.config["solar"]["powerwall_battery_level_min"] if target_level is None else target_level
        battery = self.get_battery_level() if battery is None else battery
        return max(round(self.percentage_to_kwh(target_level - battery), 2), 0.0)

    def measured_loss_days(self) -> tuple[dict[str, tuple[float, float, float]], set[str], float]:
        """loss_days() of the closed analysis days, what the analysis page and the plan measure the loss from, and the charge
        efficiency their change of the battery level is counted with: without a curve the one of the configured loss, never of
        the loss in use, which comes from these days (get_charging_loss() would call itself)."""
        solar = self.config["solar"]
        efficiency = math.sqrt(1.0 - min(abs(solar["powerwall_charge_discharge_loss"]), 0.9))
        days = (getattr(self, "analysis_db", None) or {}).get("days")
        if not days:
            return {}, set(), efficiency
        efficiency = efficiency_at_power(self.charging_efficiency_curve(), self.max_kwh_charging * 1000.0, efficiency)
        today = self.now().date().isoformat()
        size = self.battery_size_used()[0]
        # (a restored or imported database can hold anything: this runs in every calculation)
        closed = {date: day for date, day in days.items() if isinstance(date, str) and date < today and isinstance(day, dict)}
        values, outliers = loss_days(closed, size / 100, efficiency, size * LOSS_DAY_MIN_CHARGED)
        return values, outliers, efficiency

    def get_charging_loss(self) -> float:
        """Round trip loss: configured, or the one the analysis page measures (measured_loss_days()) once the days it counts
        have charged LOSS_MEASURE_MIN_CYCLES full cycles.

        The configured one also when it can't be measured: without such days, or when more came out than went in (a
        negative loss)."""
        if "charging_loss" in self._job_cache:
            return self._job_cache["charging_loss"]
        measured = self.measured_charging_loss()
        loss = self.config["solar"]["powerwall_charge_discharge_loss"] if measured is None else measured
        self._job_cache["charging_loss"] = loss
        return loss

    def measured_charging_loss(self) -> float | None:
        """The measured round trip loss when the plan uses it (get_charging_loss()), else None: the switch
        use_charge_discharge_loss_from_history is off, the days have not charged enough cycles, or the loss is negative."""
        solar = self.config["solar"]
        if not solar["use_charge_discharge_loss_from_history"]:
            return None
        values, outliers, efficiency = self.measured_loss_days()
        measured = period_loss(values, outliers, efficiency, LOSS_MEASURE_MIN_CYCLES * solar["powerwall_battery_size"])
        return measured if measured is not None and measured >= 0.0 else None

    def standby_in_plan(self) -> dict:
        """What the plan counts on of the measured standby use (utils/standby.py): {"enabled": the switch standby_drain_in_plan,
        "kwh": kWh taken from the battery an hour (0.0 when not used), "reason": None when used, else why not}.

        Only with the switch on (off by default: a battery system that takes its standby use from the grid would lose energy
        in the plan that it keeps), a judged measurement, flowing into the battery system (out of it it is already part of
        the house consumption) and without the measured round trip loss in use (the days it is measured on hold the standby
        use already). With efficiency curves in both directions that loss is not used (only their fallback is), so it
        does not stop it."""
        if "standby_in_plan" in self._job_cache:
            return self._job_cache["standby_in_plan"]
        enabled = bool(self.enabled("standby_drain_in_plan"))
        measured = standby_power(clean_standby(self.analysis_db.get("standby")))
        if not enabled:
            reason = "off"
        elif not measured["judged"] or measured["w"] is None:
            reason = "too_few"
        elif measured["direction"] != "in":
            reason = "out"
        elif self.measured_charging_loss() is not None and not (self.charging_efficiency_curve() and self.discharging_efficiency_curve()):
            reason = "measured_loss"
        else:
            reason = None
        kwh = abs(measured["w"]) / 1000.0 if reason is None else 0.0
        self._job_cache["standby_in_plan"] = {"enabled": enabled, "kwh": kwh, "reason": reason}
        return self._job_cache["standby_in_plan"]

    def standby_drain_kwh(self) -> float:
        """kWh (battery side) the plan takes from the battery every hour for the battery system's standby use (standby_in_plan())."""
        return self.standby_in_plan()["kwh"]

    def _fallback_efficiency(self) -> float:
        return math.sqrt(1.0 - min(abs(self.get_charging_loss()), 0.9))

    def learned_efficiency_curve(self, direction: str) -> EfficiencyCurve:
        """The curve measured by the analysis ("charging"/"discharging"), empty until there are enough measurements."""
        key = f"learned_efficiency_{direction}"
        if key not in self._job_cache:
            database = getattr(self, "analysis_db", None) or {}
            steps = (database.get("efficiency") or {}).get(direction)
            self._job_cache[key] = learned_efficiency_curve(steps, direction == "charging")
        return self._job_cache[key]

    def efficiency_curve(self, direction: str) -> EfficiencyCurve:
        """The configured curve, else the measured one; none while enhanced efficiency is disabled."""
        if not self.enabled("enhance_battery_efficiency"):
            return ()
        return parse_efficiency_curve(self.config["solar"].get(f"battery_{direction}_efficiency_curve")) or self.learned_efficiency_curve(direction)

    def charging_efficiency_curve(self) -> EfficiencyCurve:
        return self.efficiency_curve("charging")

    def discharging_efficiency_curve(self) -> EfficiencyCurve:
        return self.efficiency_curve("discharging")

    def charging_efficiency(self, power_kw: float | None = None) -> float:
        """Charging efficiency at AC power, falling back to half the round-trip loss."""
        power_kw = self.max_kwh_charging if power_kw is None else power_kw
        return efficiency_at_power(self.charging_efficiency_curve(), power_kw * 1000.0, self._fallback_efficiency())

    def discharging_efficiency(self, power_kw: float | None = None) -> float:
        """Discharging efficiency at AC power, falling back to half the round-trip loss."""
        power_kw = abs(self.max_kwh_discharging) if power_kw is None else power_kw
        return efficiency_at_power(self.discharging_efficiency_curve(), power_kw * 1000.0, self._fallback_efficiency())

    def battery_efficiency(self) -> float:
        """Equivalent one-way efficiency used by the legacy rule planner."""
        return math.sqrt(1.0 - self.effective_round_trip_loss())

    def effective_round_trip_loss(self) -> float:
        """Round-trip loss at configured maximum power, including optional curves."""
        return 1.0 - self.charging_efficiency() * self.discharging_efficiency()

    def calc_battery_loss_cost(self, price: float) -> float:
        """Loss part of the price of 1 kWh out of the battery: it costs price / (1 - round trip loss)."""
        loss = self.effective_round_trip_loss()
        return price * loss / (1.0 - loss)
