"""The expected electricity bill of the month (sensor.<prefix>_month_bill).

Recorded with the day in analysis_db["days"] (day["bill"], every hour end) and published at the hour end, after the first plan, and when
the fixed amount or the day changes. It only reads: the planner never sees it, and nothing here is in plan_inputs_hash.

Where the bill of a day comes from, the first that has one: the hours BattMind recorded; its money (day_money()), for a day from before the
bill was recorded; the hourly statistics of Home Assistant (month_bill_backfill(), "statistics" in the bill). The statistics' bill of a day
the analysis does not have (after a restored backup) is kept apart, in analysis_db["bill_days"].
"""
from __future__ import annotations

import datetime
import logging

from ...const import MONTH_BILL_SENSOR_KEY, MONTH_FIXED_COST_KEY
from ...utils.helpers import reset_time_to_hour
from ...utils.month_bill import OTHER_BATTERIES, USUAL_DAYS, USUAL_MIN_DAYS, clean_bill, day_bill, month_bill, number
from ...utils.power import unique_entity_ids, unit_factor_to_w
from ..energy.energy import derive_power_values
from .helpers import BILL_BACKFILL_KEY, BILL_BACKFILL_VERSION, BILL_DAYS_KEY, _r
from .score import SCORE_VERSION

_LOGGER = logging.getLogger(__name__)

HOUR = datetime.timedelta(hours=1)


class AnalysisMonthBill:
    """The expected electricity bill of the month."""

    def _analysis_day_bill(self, key: str, keys: list[str], rows: list[dict]) -> dict | None:
        """The grid bill of a day's recorded hours; hours of an older version keep what was known. Never fails the day.

        With another battery on the same house sensor there is none: what that battery gives and takes is not measured here."""
        try:
            if self._snap is not None and self._snap.other_batteries:
                return None
            bill = day_bill(rows, SCORE_VERSION, self.buy_value, self.sell_value)
            if bill is None or not bill["n"]:
                known = self.analysis_db["days"].get(key, {}).get("bill")
                if clean_bill(known):
                    return known
            if bill is not None and self._month_bill_odd(datetime.datetime.strptime(hour, "%Y-%m-%dT%H") for hour in keys):
                bill["odd"] = True
            return bill
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The grid bill of the day %s could not be calculated", key)
            return None

    def _month_bill_odd(self, starts) -> bool:
        """Holiday or extra consumption in one of the hours: real money, but no example of a usual day."""
        return any(self.holiday_hour(start) or self.extra_consumption_hour(start) for start in starts)

    # the hourly statistics of Home Assistant ----------------------------- #

    def month_bill_backfilled(self) -> bool:
        return self.analysis_db.get(BILL_BACKFILL_KEY) == BILL_BACKFILL_VERSION

    @staticmethod
    def month_bill_first_day(today: datetime.date) -> datetime.date:
        """The oldest day the figure of today reads: of the month, or of the usual day."""
        return min(today.replace(day=1), today - datetime.timedelta(days=USUAL_DAYS))

    def month_bill_backfill(self, data: dict) -> int:
        """The grid bill of the days that have none, from the hourly statistics (never their energy).

        data: {"stats": {entity: [(hour start, value)]}, "sun": {date: {"sunrise", "sunset"}}, "polar_night": dates}. Returns how many were
        made. A recorded day is never touched, and today is left to the recording. Raises on a failure: the marker is not set then, and it is
        tried again. Nor is it set when the unit of a sensor is not known (nothing is made then), or while hours that sold lack a sell price
        (they are left out, or what the consumers outside the plan cost in them is not known) and a provider is not read with its tariffs:
        those bills are made again when that gives more hours. A provider that is not ready and that no hour needs (a backup) is not waited
        for."""
        if self._snap is None:
            raise RuntimeError("No snapshot")
        made = 0
        complete = True
        if not self._snap.other_batteries and (unknown := self._month_bill_no_unit()):
            _LOGGER.info("Expected bill: the statistics are read later, the unit is not known of %s", ", ".join(unknown))
            return 0
        if not self._snap.other_batteries:  # (the statistics do not know when the other battery was not there)
            today = self.now().date()
            first = self.month_bill_first_day(today)
            known = self._month_bills()
            unpriced = 0  # the days with hours that may lack a sell price
            apart = self._month_bill_days_apart()
            for key in [key for key in apart if not first.isoformat() <= key < today.isoformat()]:
                del apart[key]
            for date, rows in self._month_bill_rows(data).items():
                if not first <= date < today:
                    continue
                key = date.isoformat()
                day = self.analysis_db["days"].get(key)
                before = day.get("bill") if isinstance(day, dict) else apart.get(key)
                hours = known[date]["n"] if date in known else 0.0
                if hours and not (isinstance(before, dict) and before.get("statistics")):
                    continue
                bill = day_bill(rows, SCORE_VERSION, self.buy_value, self.sell_value)
                if bill is None:
                    continue
                others = bill.get("other_n", bill["n"])
                unpriced += bill.get("unsold", 0) > bill.get("own_lost", 0) or others < bill["n"]
                if hours and (bill["n"], others) <= (hours, known[date]["other_n"]):
                    continue
                # (every hour of the day, also those without a figure, as in the recording)
                if self._month_bill_odd(datetime.datetime.combine(date, datetime.time(hour)) for hour in range(24)):
                    bill["odd"] = True
                bill["statistics"] = True
                if isinstance(day, dict):
                    day["bill"] = bill
                else:
                    apart[key] = bill
                made += 1
            if apart:
                self.analysis_db[BILL_DAYS_KEY] = apart
            else:
                self.analysis_db.pop(BILL_DAYS_KEY, None)
            if unpriced and self.price_provider is not None and not self.price_provider.sell_history_ready():
                complete = False
                _LOGGER.info(
                    "Expected bill: %s days have hours without a known sell price, they are made again later. Not ready: %s",
                    unpriced, ", ".join(self.price_provider.sell_history_waits_for()),
                )
        if complete:
            self.analysis_db[BILL_BACKFILL_KEY] = BILL_BACKFILL_VERSION
        self.mark_dirty("analysis")
        _LOGGER.info("Expected bill: the grid bill of %s days was made from the long-term statistics", made)
        self._month_bill_shown = None
        self.month_bill_publish()
        return made

    def _month_bill_days_apart(self) -> dict[str, dict]:
        """The statistics' bills of the days that are not in the analysis: {date: bill}."""
        bills = self.analysis_db.get(BILL_DAYS_KEY)
        return dict(bills) if isinstance(bills, dict) else {}

    def _month_bill_no_unit(self) -> list[str]:
        """The sensors the bill needs that have no state yet, or are away without a unit: read as W a kW sensor would give 1/1000. (A
        sensor that gives a number and has no unit is in W, as everywhere.)"""
        home = self.config["home"]
        ids = home["entity_ids"]
        auto = {*(home.get("auto_ignored_entity_ids") or []), *(home.get("own_meter_charger_entity_ids") or [])}
        needed = unique_entity_ids([
            ids["power_consumption_entity_id"], ids["powerwall_watt_flow_entity_id"], self.config["solar"]["entity_ids"]["production_entity_id"],
            *ids["ignore_consumption_from_entity_ids"],
        ])
        return [entity_id for entity_id in needed if entity_id not in auto and not self._month_bill_unit_known(entity_id)]

    def _month_bill_unit_known(self, entity_id: str) -> bool:
        state = self._snap.entity_states.get(entity_id)
        return state is not None and (bool(self._snap.units.get(entity_id)) or state not in ("unavailable", "unknown"))

    def _month_bill_rows(self, data: dict) -> dict[datetime.date, list[dict]]:
        """The hours of the statistics as the recording has them, per local date (both of the hour that occurs twice when the clocks go
        back). Only an hour every sensor has a figure for and that has a buy price: a missing one is never 0. A charger BattMind found
        itself (Cable Juice Planner) without any statistics does not stop every hour: the house meter has what it took, only its share
        ("ignored", or "own" on its own meter) is not known."""
        stats = data.get("stats") or {}
        home, tz, now = self.config["home"], self._snap.tz, self.now().replace(tzinfo=None)
        ids = home["entity_ids"]

        def series(entity_id: str, power: bool = True) -> dict[float, float]:
            factor = unit_factor_to_w(self._snap.units.get(entity_id)) if power else 1.0
            return {float(ts): float(value) * factor for ts, value in stats.get(entity_id) or [] if number(value) is not None}

        provider = self.price_provider
        if provider is None:
            return {}
        price_ids = {*provider.buy_price_entity_ids(), *provider.sell_history_entity_ids()}
        prices = {entity_id: series(entity_id, power=False) for entity_id in price_ids}
        buy = {ts: round(price, provider.decimals) for ts, price in provider.combine_history(prices).items()}
        sell = provider.combine_sell_history(prices, buy, now, tz)
        solar_id = self.config["solar"]["entity_ids"]["production_entity_id"]
        ignored_ids = unique_entity_ids(ids["ignore_consumption_from_entity_ids"])
        consumption, flow, solar = (series(entity_id) for entity_id in (
            ids["power_consumption_entity_id"], ids["powerwall_watt_flow_entity_id"], solar_id))
        auto = home.get("auto_ignored_entity_ids") or []

        def charger(entity_id: str) -> dict[float, float]:
            return series(entity_id) if self._month_bill_unit_known(entity_id) else {}

        ignored = [charger(entity_id) for entity_id in ignored_ids]
        own = [charger(entity_id) for entity_id in unique_entity_ids(home.get("own_meter_charger_entity_ids") or []) if entity_id not in ignored_ids]
        ignored_known = all(rows or entity_id not in auto for entity_id, rows in zip(ignored_ids, ignored))
        own_known = all(own)
        ignored = [rows for entity_id, rows in zip(ignored_ids, ignored) if rows or entity_id not in auto]
        own = [rows for rows in own if rows]
        positive_is_charging = home["invert_powerwall_watt_flow_entity_id"]
        days: dict[datetime.date, list[dict]] = {}
        for ts in sorted(consumption.keys() & buy.keys()):
            start = datetime.datetime.fromtimestamp(ts, tz).replace(tzinfo=None)
            if (ids["powerwall_watt_flow_entity_id"] and ts not in flow) or not all(ts in each for each in (*ignored, *own)):
                continue
            if solar_id and ts not in solar and self._month_bill_daylight(start, data):
                continue
            battery = flow.get(ts, 0.0)
            charging, discharging = max(battery, 0.0), max(-battery, 0.0)
            if not positive_is_charging:
                charging, discharging = discharging, charging
            row = self._analysis_row(derive_power_values(
                home, abs(consumption[ts]), sum(abs(each[ts]) for each in ignored), charging, discharging, abs(solar.get(ts, 0.0)),
            ))
            row.update({"sv": SCORE_VERSION, "buy": _r(buy[ts]), "sell": _r(sell.get(ts))})
            if not ignored_known:
                row["ignored"] = None
            if not own_known:
                row["own"] = None
            elif taken := round(sum(abs(each[ts]) for each in own) / 1000, 3):
                row["own"] = taken
            days.setdefault(start.date(), []).append(row)
        return days

    def _month_bill_daylight(self, start: datetime.datetime, data: dict) -> bool:
        """The solar sensor should have a figure in the hour: many inverters are unavailable in the dark (_analysis_sun_known())."""
        if start.date() in (data.get("polar_night") or ()):
            return False
        sun = (data.get("sun") or {}).get(start.date()) or {}
        if not sun.get("sunrise") or not sun.get("sunset"):
            sun = {"sunrise": start.replace(hour=7), "sunset": start.replace(hour=19)}  # (as get_sun_events())
        return self._analysis_daylight(start, start.replace(minute=59, second=59), sun)

    # the figure ----------------------------------------------------------- #

    def _month_bills(self) -> dict[datetime.date, dict]:
        """The known grid bill per day (clean_bill()).

        A day recorded before the bill was has none. Its money (day_money()) is the same figure when every hour and sensor was there
        (self_use is only on such days) and nothing took part that the money leaves out."""
        home = self.config["home"]
        own_meter = bool(unique_entity_ids(home.get("own_meter_charger_entity_ids") or []))
        bills = {}
        for key, day in [*((key, {"bill": bill}) for key, bill in self._month_bill_days_apart().items()), *self.analysis_db["days"].items()]:
            if not isinstance(day, dict):
                continue
            try:
                date = datetime.date.fromisoformat(key)
            except ValueError:
                continue
            bill = clean_bill(day.get("bill"))
            if bill is None and "bill" not in day and not own_meter and isinstance(day.get("self_use"), dict) and number(day.get("ignored")) == 0.0:
                money = day["money"] if isinstance(day.get("money"), dict) else {}
                if (cost := number(money.get("actual"))) is not None and money.get("n") == money.get("of"):
                    bill = clean_bill({"n": money.get("n"), "paid": cost, "earned": 0.0})
                    if bill is not None:
                        bill["odd"] = self._month_bill_odd(datetime.datetime.combine(date, datetime.time(hour)) for hour in range(24))
            if bill is not None:
                bills[date] = bill
        return bills

    def _month_plan_costs(self) -> dict[datetime.datetime, float]:
        """The grid cost per hour of the plan that controls the battery; an hour the plan has no price for is left out."""
        costs = self.plan_grid_costs or {}
        plan = costs.get("optimal" if (self.optimizer_shadow or {}).get("controls") else "rules") or {}
        return {hour: cost for hour, cost in plan.items() if cost is not None}

    def month_bill_publish(self, hour_end: datetime.datetime | None = None) -> None:
        """hour_end: the hour that was recorded now. Without one (after a calculation) it is published only when it would be news: the
        first plan since the start, another fixed amount, another day, or the end of the tries to read the statistics. Never fails its caller."""
        try:
            now = self.now().replace(tzinfo=None)
            fixed = max(number(self.setting(MONTH_FIXED_COST_KEY)) or 0.0, 0.0)
            reading = self.month_bill_retry and not self.month_bill_backfilled()
            shown = (now.date(), fixed, bool(self.plan_grid_costs), reading)
            if hour_end is None and (not self.plan_grid_costs or shown == self._month_bill_shown):
                return
            hour = reset_time_to_hour(hour_end or now)
            if hour_end is not None or hour.strftime("%Y-%m-%dT%H") in self.analysis_db["hours"]:
                hour += HOUR  # this hour is recorded
            tz = self._wc.tz if self._wc is not None else self._snap.tz if self._snap is not None else None
            result = month_bill(
                self._month_bills(), self._month_plan_costs(), hour, lambda date: self._local_day_hours(date.isoformat(), tz), fixed, now.date(),
            )
            if self._snap is not None and self._snap.other_batteries:
                result = {**result, **dict.fromkeys(("cost", "low", "high", "planned", "estimated", "average_price")), "reason": OTHER_BATTERIES}
            self._month_bill_state(result, now.date(), fixed)
            self._month_bill_shown = shown
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The expected bill of the month could not be calculated")

    def _month_bill_state(self, result: dict, today: datetime.date, fixed: float) -> None:
        def money(value: float | None) -> float | None:
            return None if value is None else round(value, 2)

        key = MONTH_BILL_SENSOR_KEY
        days = {name: round(result[f"hours_{name}"] / 24.0, 1) for name in ("known", "planned", "estimated", "missing")}
        self.set_state(key, money(result["cost"]))
        for attr, value in {
            "month": today.strftime("%Y-%m"),
            "month_name": self._month_label(today.strftime("%Y-%m")),
            "reason": result["reason"],
            **{name: money(result[name]) for name in ("so_far", "planned", "estimated")},
            "fixed": money(fixed),
            "low": money(result["low"]),
            "high": money(result["high"]),
            "average_price": None if result["average_price"] is None else round(result["average_price"], 4),
            **{f"days_{name}": value for name, value in days.items()},
            "data_missing": days["missing"] > 0.0,  # (told with the days above, so an hour that rounds to 0.0 days is not)
            "usual_days": result["usual_days"],
            "usual_days_needed": USUAL_MIN_DAYS,
            "reading_history": self.month_bill_retry and not self.month_bill_backfilled(),
            "days_without_sell_price": result["unsold_days"],
        }.items():
            self.set_attr(key, attr, value)
