"""The analysis published as entity states."""
from __future__ import annotations

import datetime
import logging
import math

from ...const import CHARGING_TYPES, price_decimals, scaled
from ...utils.base_load import PRICE_DAYS, USE, base_load, mean_price, night_figures
from ...utils.capacity import capacity_summary
from ...utils.efficiency import learned_efficiency_curve, measured_efficiency_steps, parse_efficiency_curve
from ...utils.discharge_taper import discharge_band_powers, discharge_bands
from ...utils.formatting import short_month
from ...utils.standby import clean_standby, standby_power
from ...utils.taper import band_powers
from .helpers import (
    ANALYSIS_LIST_DAYS, ANALYSIS_MONTHS, ANALYSIS_SCORE_DAYS, ANALYSIS_TABLE_DAYS, DAY_SUMS, FORECAST_TYPES,
    FORECAST_WEEKDAY_DAYS, MONTH_NAMES, _is_num, _num, period_loss,
)
from .forecast_errors import (
    FORECAST_AUTO_MIN_DAYS, forecast_errors_by_weekday, PRICE_CHART_DAYS, PRICE_CHART_LEADS, PRICE_CORRECTION_DAYS,
    PRICE_CORRECTION_MIN_DAYS, PRICE_FORECAST_DAYS, PRICE_RANK_HOURS, forecast_errors,
)
from .score import MONEY_KEYS, SCORE_MIN_POSSIBLE, SCORE_VERSION, old_score_figures, score_figures
from .reasons import REASON_MAX, REASON_NEAR_SCORE


_LOGGER = logging.getLogger(__name__)


def _calendar_days(month: str, today: datetime.date) -> int:
    """The days of a month ("2026-12") that should have money: all of them, for the current month up to yesterday (today is not
    counted: it has its first figures when its first hour has been recorded, and its hours are told by "of")."""
    first = datetime.date.fromisoformat(f"{month}-01")
    last = (first.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)
    return max((min(last, today - datetime.timedelta(days=1)) - first).days + 1, 0)


def _self_use_days(days: dict[str, dict], today: datetime.date, first: datetime.date) -> tuple[list[dict], dict[str, int]]:
    """The closed days from `first` compared with plain self-use, and the days left out per reason. A day that was never recorded
    is left out too ("hours"), but not the days before the first one BattMind knows."""
    rows: list[dict] = []
    missing: dict[str, int] = {}
    known = min(days, default=today.isoformat())
    for offset in range((today - first).days):
        date = (first + datetime.timedelta(days=offset)).isoformat()
        if date < known:
            continue
        entry = days.get(date, {"no_self_use": "hours"})
        figures = entry.get("self_use")
        if isinstance(figures, dict) and _is_num(figures.get("saved")):
            rows.append({"date": date, **{key: figures.get(key) for key in ("saved", "cost", "actual")}})
        else:
            reason = entry.get("no_self_use") or "history"
            missing[reason] = missing.get(reason, 0) + 1
    return rows, missing


class AnalysisPublishing:
    """The analysis published as entity states."""

    def _base_load(self, recent: list[dict]) -> dict:
        """The constant use of the house and what it costs at the mean buy price of the recent days (utils/base_load.py)."""
        # (learned_rows: without holiday hours and a meter that stood still, but with the nights of one that is often steady)
        learned = {hour: {**values, USE: self.learned_rows(values.get(USE))} for hour, values in self.power_values_db.items()}
        nights = night_figures(learned, self.now(), bool(self.config["home"]["power_consumption_entity_id_include_powerwall_charging"]))
        return base_load(nights, *mean_price(recent), price_decimals(self.config))

    def _month_label(self, month: str) -> str:
        name = MONTH_NAMES[int(month[5:7]) - 1]
        return f"{short_month(self.t(f'ui.calendar.month_names.{name}', default=name.capitalize()))} {month[2:4]}"

    def _efficiency_curves(self) -> dict:
        """Per direction the curve BattMind uses (configured, else measured), where it comes from and every measured power step."""
        result: dict = {"enabled": self.enabled("enhance_battery_efficiency"), "source": {}, "measured": {}}
        measured_db = self.analysis_db.get("efficiency") or {}
        for direction in ("charging", "discharging"):
            configured = parse_efficiency_curve(self.config["solar"].get(f"battery_{direction}_efficiency_curve"))
            measured = measured_efficiency_steps(measured_db.get(direction), direction == "charging")
            # fresh, the hour's measurements may be newer than the job's cache
            curve = configured or learned_efficiency_curve(measured_db.get(direction), direction == "charging")
            result[direction] = [{"power": round(power), "efficiency": round(efficiency * 100, 2)} for power, efficiency in curve]
            result["source"][direction] = "configured" if configured else "measured" if curve else "none"
            result["measured"][direction] = [
                {**row, "power": round(row["power"]), "efficiency": round(row["efficiency"] * 100, 2), "kwh": round(row["kwh"], 2)}
                for row in measured
            ]
        # where the chart's power axis ends (W): the highest power the battery may charge or discharge, or a higher measured step
        # (a configured curve point above that is beyond what the battery does). None: the chart keeps its own range
        powers = [abs(_num(self.max_kwh_charging)) * 1000.0, abs(_num(self.max_kwh_discharging)) * 1000.0]
        powers += [row["power"] for direction in ("charging", "discharging") for row in result["measured"][direction]]
        highest = max((power for power in powers if math.isfinite(power)), default=0.0)
        result["max_power"] = round(highest) if highest > 0 else None
        # the charging power per battery level band: what is measured, and the caps the plan counts on
        result["taper"] = {
            "enabled": self.enabled("learn_charge_taper"),
            "bands": [
                {"band": band, "power": round(row["power"]), "measurements": row["n"], "days": row["days"], "judged": row["judged"]}
                for band, row in sorted(band_powers(self.analysis_db.get("taper")).items())
            ],
            "caps": [{"band": band, "power": round(cap * 1000), "estimated": False} for band, cap in self.charge_taper()],  # the caps the plan counts on (all measured)
        }
        # the discharging power at a low battery level: what is measured, and the caps the plan counts on (estimated: from the trend
        # of the bands above, until the band has measurements enough of its own)
        result["discharge_taper"] = {
            "enabled": self.enabled("learn_discharge_taper"),
            "bands": [
                {"band": band, "power": round(row["power"]), "measurements": row["n"], "days": row["days"], "judged": row["judged"]}
                for band, row in sorted(discharge_band_powers(self.analysis_db.get("taper")).items())
            ],
            "caps": [
                {"band": row["band"], "power": round(row["cap"] * 1000), "estimated": row["estimated"]}
                for row in (discharge_bands(self.analysis_db.get("taper"), abs(self.max_kwh_discharging)) if self.enabled("learn_discharge_taper") else [])
            ],
        }
        return result

    def publish_analysis(self) -> None:
        try:
            self._analysis_rule_days()
            self._analysis_prune()
            self._publish_analysis()
            self.set_attr("powerwall_action", "plan_check", self.plan_check_summary())
            self.set_attr("powerwall_action", "holiday_check", self.holiday_check())
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Publishing the analysis failed")

    def _publish_analysis(self) -> None:
        solar_cfg = self.config["solar"]
        size = self.battery_size_used()[0] or 1.0  # (the size the plan counts on)
        wear = abs(solar_cfg["powerwall_wear_cost_per_kwh"])
        today = self.now().date()
        days = self.analysis_db["days"]
        closed = {date: day for date, day in days.items() if date < today.isoformat()}

        # economy per month from the charging history ------------------------
        economy: dict[str, dict[str, float]] = {}
        for timestamp, entry in self.charging_history_db.items():
            if not isinstance(timestamp, datetime.datetime) or not isinstance(entry, dict):
                continue
            charged = entry.get("charged") if isinstance(entry.get("charged"), dict) else {}
            discharged = entry.get("discharged") if isinstance(entry.get("discharged"), dict) else {}
            month = economy.setdefault(timestamp.strftime("%Y-%m"), dict.fromkeys(("c", "cl", "cc", "d", "dc", "s"), 0.0))
            c_kwh = _num(charged.get("kWh"))
            month["c"] += c_kwh
            month["cl"] += min(_num(charged.get("kWh_from_local_energy")), c_kwh)
            month["cc"] += _num(charged.get("cost"))
            month["d"] += _num(discharged.get("kWh"))
            month["dc"] += _num(discharged.get("cost"))
            month["s"] += _num(discharged.get("savings"))

        # energy per month from the days -------------------------------------
        energy: dict[str, dict] = {}
        for date in sorted(days):
            day = days[date]
            month = energy.setdefault(date[:7], {**dict.fromkeys(DAY_SUMS, 0.0), "price_sum": 0.0, "price_hours": 0, "days": 0})
            for key in (*DAY_SUMS, "price_sum", "price_hours"):
                month[key] += _num(day.get(key))
            month["days"] += 1

        # what the months cost without solar panels and battery, with the sun alone and as they were: the days that have it
        # (day["money"], recorded from the hours with real prices). A day without it adds nothing and is told by savings_partial
        money: dict[str, dict[str, float]] = {}
        for date in sorted(days):
            entry = days[date].get("money")
            if isinstance(entry, dict):
                month = money.setdefault(date[:7], {**dict.fromkeys(MONEY_KEYS, 0.0), "n": 0.0, "of": 0.0, "days": 0.0})
                for key in (*MONEY_KEYS, "n", "of"):
                    month[key] += _num(entry.get(key))
                month["days"] += date < today.isoformat()  # (the days before today: today has to be added hour by hour)

        # measured round trip loss of the closed days, outliers left out --------
        loss_values, loss_outliers, charge_efficiency = self.measured_loss_days()

        def loss_of(first: str = "", last: str = "9999") -> float | None:
            return period_loss(loss_values, loss_outliers, charge_efficiency, size, first, last)

        def outliers_of(first: str = "", last: str = "9999") -> int:
            return sum(1 for date in loss_outliers if first <= date <= last)

        months = []
        for key in sorted(set(economy) | set(energy))[-ANALYSIS_MONTHS:]:
            e = economy.get(key, dict.fromkeys(("c", "cl", "cc", "d", "dc", "s"), 0.0))
            f = energy.get(key)
            value = e["s"] + e["dc"]
            row = {
                "month": key,
                "label": self._month_label(key),
                "charged": round(e["c"], 1),
                "charged_grid": round(e["c"] - e["cl"], 1),
                "charged_solar": round(e["cl"], 1),
                "charged_cost": round(e["cc"], 2),
                "charge_unit": round(e["cc"] / e["c"], 3) if e["c"] > 0.05 else None,
                "discharged": round(e["d"], 1),
                "value_unit": round(value / e["d"], 3) if e["d"] > 0.05 else None,
                "savings": round(e["s"], 2),
                "savings_unit": round(e["s"] / e["d"], 3) if e["d"] > 0.05 else None,
                "cycles": round(e["d"] / size, 1),
                "wear": round(e["c"] * wear, 2),
                "savings_per_cycle": round(e["s"] / (e["d"] / size), 2) if e["d"] >= size else None,
            }
            row["spread"] = round(row["value_unit"] - row["charge_unit"], 3) if row["value_unit"] is not None and row["charge_unit"] is not None else None
            # the bills of the month without solar and battery, with the sun alone and as it was, and what each step saved (the
            # battery's in cash: loss included, wear not, so it is not the "savings" above); None without a day that has them
            g = money.get(key)
            if g and g["n"] > 0:
                row.update(
                    bill_without_all=round(g["bare"], 2),
                    bill_solar_only=round(g["solar_only"], 2),
                    bill_actual=round(g["actual"], 2),
                    saved_solar=round(g["bare"] - g["solar_only"], 2),
                    saved_battery=round(g["solar_only"] - g["actual"], 2),
                    saved_total=round(g["bare"] - g["actual"], 2),
                    # a part of the month: an hour without a real price or never recorded, or a day recorded before the figures existed
                    # or not at all (a calendar day of the month up to today has none)
                    savings_partial=g["n"] < g["of"] or g["days"] < _calendar_days(key, today),
                )
            else:
                row.update(
                    bill_without_all=None, bill_solar_only=None, bill_actual=None, saved_solar=None, saved_battery=None, saved_total=None,
                    savings_partial=None,
                )
            if f:
                home = f["home"]
                row.update(
                    avg_price=round(f["price_sum"] / f["price_hours"], 3) if f["price_hours"] else None,
                    home=round(home, 1),
                    solar=round(f["solar"], 1),
                    solar_home=round(f["solar_home"], 1),
                    battery_home=round(f["battery_home"], 1),
                    grid_home=round(f["grid_home"], 1),
                    export=round(f["export_solar"] + f["export_battery"], 1),
                    self_sufficiency=round((f["solar_home"] + f["battery_home"]) / home, 3) if home > 0 else None,
                    solar_share=round(f["solar_home"] / home, 3) if home > 0 else None,
                    battery_share=round(f["battery_home"] / home, 3) if home > 0 else None,
                    measured_charged=round(f["charged"], 1),
                    measured_discharged=round(f["discharged"], 1),
                    loss=loss_of(f"{key}-01", f"{key}-31"),
                    loss_outliers=outliers_of(f"{key}-01", f"{key}-31"),
                )
            row["savings_estimated"] = False
            if row["saved_total"] is None and f and self.is_solar_configured() and row.get("avg_price") is not None:
                # no hour of the month was recorded with prices (read from the statistics): estimated from what the month has: the use
                # of the house at the month's average buy price, the sun's own use in the house (the production less the surplus, which
                # is against the use without the ignored consumers) at the same price, without sales, and the battery's saving in cash
                # (the savings above plus the wear of the kWh it discharged, which they are after). An approximation, not a bound: the
                # mean of the hourly prices is not weighted by the use. The savings still count what the battery gave the ignored consumers.
                bill = max(f["home"] - f["ignored"], 0.0) * row["avg_price"]
                solar_saving = max(f["solar"] - f["solar_surplus"], 0.0) * row["avg_price"]
                battery_saving = row["savings"] + e["d"] * wear
                row.update(
                    bill_without_all=round(bill, 2),
                    bill_solar_only=round(bill - solar_saving, 2),
                    bill_actual=round(bill - solar_saving - battery_saving, 2),
                    saved_solar=round(solar_saving, 2),
                    saved_battery=round(battery_saving, 2),
                    saved_total=round(solar_saving + battery_saving, 2),
                    savings_partial=False,
                    savings_estimated=True,
                )
            months.append(row)

        # against plain self-use (self_use.py): the sum of the days that have the figure, and how many have not. A month from before
        # the figure existed has none (None, not 0)
        self_use_rows, self_use_missing = _self_use_days(days, today, today - datetime.timedelta(days=ANALYSIS_SCORE_DAYS))
        for row in months:
            first = datetime.date.fromisoformat(f"{row['month']}-01")
            following = (first + datetime.timedelta(days=32)).replace(day=1)
            compared, left_out = _self_use_days(days, min(today, following), first)
            tried = any("self_use" in day or "no_self_use" in day for date, day in days.items() if date[:7] == row["month"])
            row["saved_self_use"] = round(sum(entry["saved"] for entry in compared), 2) if compared else None
            row["self_use_days"] = len(compared) if tried else None
            row["self_use_missing"] = sum(left_out.values()) if tried else None

        def window(first: datetime.date) -> list[dict]:
            return [closed[date] for date in sorted(closed) if date >= first.isoformat()]

        last_30 = window(today - datetime.timedelta(days=30))
        last_7 = window(today - datetime.timedelta(days=7))
        all_days = window(datetime.date.min)

        def sufficiency(selected: list[dict]) -> float | None:
            home = sum(_num(day.get("home")) for day in selected)
            return round(sum(_num(day.get("solar_home")) + _num(day.get("battery_home")) for day in selected) / home, 3) if home > 0 else None

        # rules over the last 12 months ---------------------------------------
        first_rule_day = (today - datetime.timedelta(days=365)).isoformat()
        totals: dict[str, dict[str, float]] = {}
        sale_kinds: dict[str, dict[str, float]] = {}
        for date, rules in self.analysis_db["rule_days"].items():
            for rule, bucket in rules.items():
                if date >= first_rule_day:
                    total = totals.setdefault(rule, dict.fromkeys(("c", "cc", "d", "v", "s"), 0.0))
                    for key in total:
                        total[key] += _num(bucket.get(key))
                if _num(bucket.get("d")) > 0:
                    kind = sale_kinds.setdefault(date[:7], {"home": 0.0, "sale": 0.0})
                    kind["home" if rule == "discharging" else "sale"] += _num(bucket.get("s"))
        discharged = sum(total["d"] for total in totals.values())
        value_unit = sum(total["v"] for total in totals.values()) / discharged if discharged > 0.05 else None
        efficiency_loss = self.effective_round_trip_loss()
        rules = []
        for rule, total in totals.items():
            entry = {
                "rule": rule,
                "emoji": CHARGING_TYPES.get(rule, {}).get("emoji", ""),
                "name": self.t(f"charging_type.{rule}.description", default=rule),
                "charged": round(total["c"], 1),
                "charged_cost": round(total["cc"], 2),
                "charge_unit": round(total["cc"] / total["c"], 3) if total["c"] > 0.05 else None,
                "discharged": round(total["d"], 1),
                "savings": round(total["s"], 2) if total["d"] > 0 else None,
                # what the charged kWh are worth when used like the battery's discharges on average
                "estimated": round(total["c"] * (1 - efficiency_loss) * value_unit - total["cc"] - total["c"] * wear, 2)
                if total["c"] > 0.05 and value_unit is not None else None,
            }
            rules.append(entry)
        rules.sort(key=lambda entry: (entry["discharged"] > 0, -(entry["charged"] + entry["discharged"])))
        for row in months:
            row["savings_home"] = round(sale_kinds.get(row["month"], {}).get("home", 0.0), 2)
            row["savings_sale"] = round(sale_kinds.get(row["month"], {}).get("sale", 0.0), 2)

        # consumption forecast per type ----------------------------------------
        forecast_30 = forecast_errors(last_30)
        auto = bool(self.enabled("auto_forecast_type"))
        backtest = self.analysis_db.get("forecast_backtest")
        forecast = {
            # the type the plan uses: with auto_forecast_type on the automatic choice, else the select's
            "selected": self.get_forecast_type(),
            "manual": self.forecast_type_manual,
            "auto": auto,
            "auto_waiting": auto and not self.forecast_type_auto,
            "auto_min_days": FORECAST_AUTO_MIN_DAYS,
            "last_7": forecast_errors(last_7),
            "last_30": forecast_30,
            "best": min(FORECAST_TYPES, key=lambda kind: forecast_30[kind]["mae"]) if forecast_30 else None,
            "days": [
                {"date": date, **{kind: round(day["forecast"][kind][0] / day["forecast"]["hours"], 3) for kind in FORECAST_TYPES}}
                for date, day in sorted(closed.items())[-ANALYSIS_LIST_DAYS:]
                if day.get("forecast", {}).get("hours")
            ],
            # the same per weekday, the last 8 weeks (the plan forecasts an hour from the same weekday)
            "weekday_days": FORECAST_WEEKDAY_DAYS,
            "weekdays": forecast_errors_by_weekday(closed, today - datetime.timedelta(days=FORECAST_WEEKDAY_DAYS)),
            # the pure forecast (no 48 hour factor) measured on the history, once a day: skill and RMSE against naive baselines
            "backtest": None if not backtest else {**backtest["result"], "label": "pure", "date": backtest["date"]},
        }

        self.published_forecast_state = self.forecast_state()

        # plans against actual -------------------------------------------------
        plans = []
        for date, plan in sorted(self.analysis_db["plans"].items()):
            day = closed.get(date)
            if day is None:
                continue
            plans.append({
                "date": date,
                "plan_grid": plan.get("grid"),
                "grid": round(_num(day.get("grid_battery")), 2),
                "plan_sale": plan.get("sale"),
                "sale": round(_num(day.get("export_battery")), 2),
                "plan_solar": plan.get("solar"),
                "solar_database": plan.get("solar_database"),
                "solar_forecast": plan.get("solar_forecast"),
                "solar": round(_num(day.get("solar_surplus")), 2),
            })
        plans = plans[-ANALYSIS_LIST_DAYS:]

        def solar_errors(key: str) -> dict | None:
            pairs = [(row[key], row["solar"]) for row in plans if _is_num(row.get(key))]
            if not pairs:
                return None
            return {
                "days": len(pairs),
                "mae": round(sum(abs(p - a) for p, a in pairs) / len(pairs), 2),
                "bias": round(sum(p - a for p, a in pairs) / len(pairs), 2),
            }

        # price forecast against the real prices ---------------------------------
        def price_errors(first: datetime.date) -> list[dict]:
            selected = [day for date, day in self.analysis_db["price_days"].items() if date >= first.isoformat()]
            result = []
            for lead in range(1, PRICE_FORECAST_DAYS + 1):
                entries = [day[str(lead)] for day in selected if isinstance(day.get(str(lead)), dict)]
                hours = sum(_num(entry.get("n")) for entry in entries)
                if not hours:
                    continue
                ranked = len(entries) * PRICE_RANK_HOURS
                result.append({
                    "lead": lead,
                    "days": len(entries),
                    "mae": round(sum(_num(entry.get("abs")) for entry in entries) / hours, 3),
                    "bias": round(sum(_num(entry.get("bias")) for entry in entries) / hours, 3),
                    "max": round(max(_num(entry.get("max")) for entry in entries), 3),
                    "cheap": round(sum(_num(entry.get("cheap")) for entry in entries) / ranked, 3),
                    "cheap_miss": round(sum(_num(entry.get("cheap_miss")) for entry in entries) / len(entries), 3),
                    "dear": round(sum(_num(entry.get("dear")) for entry in entries) / ranked, 3),
                    "dear_miss": round(sum(_num(entry.get("dear_miss")) for entry in entries) / len(entries), 3),
                })
            return result

        chart_first = (today - datetime.timedelta(days=PRICE_CHART_DAYS)).isoformat()
        corrections = self.price_forecast_corrections()
        price_last_30 = price_errors(today - datetime.timedelta(days=PRICE_CORRECTION_DAYS))
        for entry in price_last_30:
            entry["correction"] = corrections.get(entry["lead"])

        def corrected(key: str, row: dict) -> float | None:
            """The newest forecast of a coming hour as the plan uses it (with the correction)."""
            lead = (datetime.date.fromisoformat(key[:10]) - today).days
            if not corrections or _is_num(row.get("real")) or not _is_num(row.get(str(lead))):
                return None
            return round(row[str(lead)] + corrections.get(lead, 0.0), 3)

        price_forecast = {
            "rank_hours": PRICE_RANK_HOURS,
            "correction_on": bool(self.enabled("price_forecast_correction")),
            "correction_min_days": PRICE_CORRECTION_MIN_DAYS,
            "last_7": price_errors(today - datetime.timedelta(days=7)),
            "last_30": price_last_30,
            "days": [
                {"date": date, **{f"d{lead}": round(day[str(lead)]["abs"] / day[str(lead)]["n"], 3) for lead in PRICE_CHART_LEADS if str(lead) in day}}
                for date, day in sorted(self.analysis_db["price_days"].items())[-ANALYSIS_LIST_DAYS:]
                if day
            ],
            "hours": [
                {"t": key, "real": row.get("real"), "corrected": corrected(key, row), **{f"d{lead}": row.get(str(lead)) for lead in PRICE_CHART_LEADS}}
                for key, row in sorted(self.analysis_db["price_hours"].items())
                if key[:10] >= chart_first
            ],
        }

        # hindsight score --------------------------------------------------------
        scores = []
        min_possible = scaled(self.config, SCORE_MIN_POSSIBLE)
        score_missing: dict[str, int] = {}  # the closed days of the last 30 without a score, per reason
        recent_first = (today - datetime.timedelta(days=ANALYSIS_SCORE_DAYS)).isoformat()
        for date, day in sorted(closed.items()):
            score = day.get("score")
            current = isinstance(score, dict) and score.get("v") == SCORE_VERSION
            # a score of an older hindsight model is shown by the formula of its version (old_score_figures), marked "old": it
            # is not comparable, so it is left out of the 30 day figure
            if current:
                figures = score_figures(score) if _is_num(score.get("optimal_neutral")) else None
            else:
                figures = old_score_figures(score)
            if figures is None:
                if date >= recent_first:
                    reason = "version" if isinstance(score, dict) else day.get("no_score") or "history"
                    score_missing[reason] = score_missing.get(reason, 0) + 1
                continue
            saved, possible = figures
            row = {
                "date": date,
                "saved": round(saved, price_decimals(self.config)),
                "possible": round(possible, price_decimals(self.config)),
                "score": round(min(max(saved / possible, -1.0), 1.0), 3) if possible > max(_num(score.get("noise")), min_possible) else None,
            }
            if row["score"] is not None:
                if saved >= possible:  # 100 % before any rounding
                    row["perfect"] = True
                elif current and score.get("why"):
                    # a near optimal day shows one reason at most, another day two (user decision)
                    row["why"] = score["why"][:1 if row["score"] >= REASON_NEAR_SCORE else REASON_MAX]
            if not current:
                row["old"] = True
            scores.append(row)
        recent_scores = [row for row in scores if row["date"] >= recent_first and not row.get("old")]
        possible_30 = sum(row["possible"] for row in recent_scores)

        # expensive hours with an empty battery ----------------------------------
        expensive = [
            {"date": date, **day["expensive"]} for date, day in sorted(closed.items()) if isinstance(day.get("expensive"), dict)
        ]
        expensive_30 = [row for row in expensive if row["date"] >= (today - datetime.timedelta(days=30)).isoformat()]

        this_month = next((row for row in months if row["month"] == today.strftime("%Y-%m")), {})
        self.set_state("analysis", this_month.get("savings", 0.0))
        attributes = {
            "battery_size": size,
            "months": months,
            "total": {
                "savings": round(sum(row["savings"] for row in months), 2),
                "cycles": round(sum(row["cycles"] for row in months), 1),
                "charged": round(sum(row["charged"] for row in months), 1),
                "discharged": round(sum(row["discharged"] for row in months), 1),
                "wear": round(sum(row["wear"] for row in months), 2),
                # the months that have them (None without one), estimated for a month that has none recorded (savings_estimated)
                "savings_estimated": any(row["savings_estimated"] for row in months),
                "self_use_days": sum(row["self_use_days"] or 0 for row in months),
                "self_use_missing": sum(row["self_use_missing"] or 0 for row in months),
                **{
                    key: round(sum(row[key] for row in months if row[key] is not None), 2) if any(row[key] is not None for row in months) else None
                    for key in ("bill_without_all", "bill_solar_only", "bill_actual", "saved_solar", "saved_battery", "saved_total", "saved_self_use")
                },
            },
            "rules": rules,
            "loss": {
                "configured": round(solar_cfg["powerwall_charge_discharge_loss"], 3),
                "used": round(self.effective_round_trip_loss(), 3),
                "last_30": loss_of((today - datetime.timedelta(days=30)).isoformat()),
                "all": loss_of(),
            },
            "self_sufficiency": {"last_7": sufficiency(last_7), "last_30": sufficiency(last_30), "all": sufficiency(all_days)},
            "forecast": forecast,
            "efficiency_curves": self._efficiency_curves(),
            "battery_capacity": {
                **capacity_summary(self.analysis_db.get("capacity"), solar_cfg["powerwall_battery_size"]),
                # what the plan counts on: the switch, the kWh per 100 % and where it comes from (configured, measured, or
                # efficiency: configured because a measured efficiency curve already takes the difference into account)
                "enabled": bool(self.enabled("learn_battery_capacity")),
                "used": {"kwh": round(self.battery_size_used()[0], 2), "source": self.battery_size_used()[1]},
            },
            # the battery system's own use, measured at rest at the minimum level, and what the plan counts on of it (switch
            # standby_drain_in_plan, engine/battery.py standby_in_plan())
            "standby": {**standby_power(clean_standby(self.analysis_db.get("standby"))), "plan": self.standby_in_plan()},
            # the constant use of the house at night and what it costs: display only
            "base_load": self._base_load(window(today - datetime.timedelta(days=PRICE_DAYS))),
            "plans": plans,
            "price_forecast": price_forecast,
            "solar_forecast": {key: solar_errors(source) for key, source in (("plan", "plan_solar"), ("database", "solar_database"), ("forecast", "solar_forecast"))},
            "scores": [row for row in scores if row["date"] >= recent_first],
            "score_30": round(sum(row["saved"] for row in recent_scores) / possible_30, 3) if possible_30 > min_possible else None,
            "score_days": len(recent_scores),
            "score_missing": score_missing,
            # what every day of the last 30 saved against plain self-use, the inverter's own control (an estimate), and the days left out
            "self_use": [{key: value if key == "date" else round(_num(value), price_decimals(self.config)) for key, value in row.items()} for row in self_use_rows],
            "self_use_missing": self_use_missing,
            "expensive": expensive[-ANALYSIS_TABLE_DAYS:],
            "expensive_30": {
                "days": len(expensive_30),
                "days_empty": sum(1 for row in expensive_30 if row["hours"]),
                "hours": sum(row["hours"] for row in expensive_30),
                "kwh": round(sum(row["kwh"] for row in expensive_30), 1),
                "cost": round(sum(row["cost"] for row in expensive_30), 2),
            },
        }
        for key, value in attributes.items():
            self.set_attr("analysis", key, value)
