"""The history as rows for a CSV file, and the hours of the charging history imported from one.

Imported hours are kept apart from the recorded ones, in analysis_db["imported_history"] ({naive local hour: entry}), and never in
charging_history_db: the price and the age of the energy in the battery, the hours measured again, the money per month and rule of the
analysis, and with them the plan, all read charging_history_db. So an import can not change any of them, also not in an older BattMind,
which does not know the key and leaves it alone. Only the history table (history.py) and the CSV export read the imported hours.

An amount the file did not have is None and is never read as 0. Like the recorded hours the older ones are combined per day.
"""
from __future__ import annotations

import datetime
import logging
import math
from collections.abc import Iterable

from ...const import CHARGING_HISTORY_COMBINE_AFTER, CHARGING_TYPES
from ...utils.helpers import months_between
from ...utils.history_csv import offset_text, utc_offsets

_LOGGER = logging.getLogger(__name__)

DB_KEY = "imported_history"
# (name of the figure, part of the entry, key): what an imported entry may leave unknown
OPTIONAL_FIGURES = (
    ("charge_cost", "charged", "cost"),
    ("source", "charged", "kWh_from_local_energy"),
    ("discharge_cost", "discharged", "cost"),
    ("savings", "discharged", "savings"),
    ("home", "energy_summary", "home_consumption_kwh"),
    ("use", "energy_summary", "use_kwh"),
    ("solar", "energy_summary", "solar_production_kwh"),
)


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _part(entry: dict, name: str) -> dict:
    return entry[name] if isinstance(entry.get(name), dict) else {}


def unknown_figures(entry: dict) -> set[str]:
    """The figures an imported entry does not have (None: the file had no value)."""
    return {name for name, part, key in OPTIONAL_FIGURES if _number(_part(entry, part).get(key)) is None}


def merge_hours(first: dict, second: dict) -> dict:
    """The two hours of a local time that comes twice as one entry, as the history holds it. What one of them does not have is unknown."""
    def add(part: str, key: str) -> float | None:
        a, b = _number(_part(first, part).get(key)), _number(_part(second, part).get(key))
        return None if a is None or b is None else a + b

    merged = {
        "energy_summary": {key: add("energy_summary", key) for key in first["energy_summary"]},
        "prices": {key: None if (total := add("prices", key)) is None else total / 2 for key in first["prices"]},
        "charged": {key: add("charged", key) for key in ("kWh", "kWh_from_grid", "kWh_from_local_energy", "cost")},
        "discharged": {key: add("discharged", key) for key in ("kWh", "cost", "savings")},
        "rules": {**first["rules"], **second["rules"]},
    }
    for part in ("charged", "discharged"):
        kwh, cost = merged[part]["kWh"], merged[part]["cost"]
        merged[part]["price"] = cost / kwh if kwh and cost is not None else None
    return merged


def clean_imported_history(value) -> dict:
    """The stored imported hours; anything that is not one is dropped."""
    if not isinstance(value, dict):
        return {}
    return {
        key: entry for key, entry in value.items()
        if isinstance(key, datetime.datetime) and key.tzinfo is None and isinstance(entry, dict)
        and all(_number(_part(entry, part).get("kWh")) is not None for part in ("charged", "discharged"))
    }


class ImportedHistory:
    """The CSV rows of the history, and the imported hours."""

    # the imported hours -------------------------------------------------- #

    def imported_history(self) -> dict:
        return self.analysis_db.get(DB_KEY) or {}

    def store_imported_history(self, entries: dict) -> None:
        if entries:
            self.analysis_db[DB_KEY] = entries
        else:
            self.analysis_db.pop(DB_KEY, None)
        self.mark_dirty("analysis")

    def _history_too_old(self, when: datetime.datetime) -> bool:
        return months_between(when, self.now()) > self.config["database"]["charging_history_db_data_to_save"] + 1

    def prune_imported_history(self) -> None:
        """The imported hours are kept as long as the recorded ones."""
        entries = self.imported_history()
        kept = {when: entry for when, entry in entries.items() if not self._history_too_old(when)}
        if len(kept) != len(entries):
            self.store_imported_history(kept)

    @staticmethod
    def imported_entry(combined: dict, unknown: set[str], whole_day: bool) -> dict:
        """A row of the history table as it is stored for imported hours: with None for what is not known."""
        entry = {part: dict(values) for part, values in combined.items()}
        for name, part, key in OPTIONAL_FIGURES:
            if name in unknown:
                entry[part][key] = None
        if "source" in unknown:
            entry["charged"]["kWh_from_grid"] = None
        for part, name in (("charged", "charge_cost"), ("discharged", "discharge_cost")):
            if name in unknown:
                entry[part]["price"] = None
        if whole_day:
            entry["period"] = "day"
        return entry

    def import_history(self, *, rows: Iterable[tuple[datetime.datetime, dict]] = (), write: bool = False) -> dict:
        """Add the rows of a checked file (utils/history_csv.py) that are not in the history yet: {"added", "skipped": {reason: rows},
        "unknown": {figure: rows}, "mixed_days": days with both a row of the day and rows of its hours, "totals": what the added rows add
        up to}. Nothing is changed without write.

        A day with any recorded or already imported hour is left as it is: older hours are combined per day, and an hour the
        battery did nothing in is not stored, so it can't be told which hours of that day are missing."""
        today = self.now().date()
        imported = self.imported_history()
        taken = {when.date() for when in (*self.charging_history_db, *imported) if isinstance(when, datetime.datetime)}
        added: dict[datetime.datetime, dict] = {}
        added_rows = 0
        grouped: dict[datetime.datetime, tuple[dict, int]] = {}
        for when, entry in rows:
            grouped[when] = (merge_hours(grouped[when][0], entry), 2) if when in grouped else (entry, 1)
        skipped: dict[str, int] = {}
        unknown: dict[str, int] = {}
        for when, (entry, count) in grouped.items():
            if when.date() >= today:
                reason = "today"
            elif self._history_too_old(when):
                reason = "too_old"
            elif when.date() in taken:
                reason = "exists"
            elif entry["charged"]["kWh"] <= 0.0 and entry["discharged"]["kWh"] <= 0.0:
                reason = "idle"
            else:
                added[when] = entry
                added_rows += count
                for name in unknown_figures(entry) & {"charge_cost", "discharge_cost", "savings", "source"}:
                    unknown[name] = unknown.get(name, 0) + count
                continue
            skipped[reason] = skipped.get(reason, 0) + count
        if write and added:
            self.store_imported_history({**imported, **added})
            try:
                self._show_imported_history()
            except Exception:
                self.store_imported_history(imported)
                raise
        whole_days = {when.date() for when, entry in added.items() if entry.get("period") == "day"}
        with_hours = {when.date() for when, entry in added.items() if entry.get("period") != "day"}
        return {
            "added": added_rows, "skipped": skipped, "unknown": unknown, "mixed_days": len(whole_days & with_hours),
            "totals": self._import_totals(added),
        }

    def _show_imported_history(self) -> None:
        """The history table after the imported hours changed. As at the start the first pass only measures the totals table at the
        bottom, so the rows above it leave room for new months (a state attribute may hold 16 KB)."""
        self.charging_history_combine_and_set(get_ending_byte_size=True)
        self.charging_history_combine_and_set()

    def restore_imported_history(self, entries: dict) -> None:
        """Take an import back that could not be saved. entries: imported_history() from before it."""
        self.store_imported_history(entries)
        self._show_imported_history()

    @staticmethod
    def _import_totals(entries: dict[datetime.datetime, dict]) -> dict | None:
        """What a person can judge a file on (its unit, its period): the days, the kWh, and the amounts of the rows that have one (None:
        no row has) with their average per kWh."""
        if not entries:
            return None
        totals: dict = {"from": min(entries).date().isoformat(), "to": max(entries).date().isoformat()}
        for part in ("charged", "discharged"):
            totals[f"{part}_kwh"] = round(sum(entry[part]["kWh"] for entry in entries.values()), 3)
        for name, part, key, price in (
            ("charge_cost", "charged", "cost", "charge_price"), ("discharge_cost", "discharged", "cost", "discharge_price"),
            ("savings", "discharged", "savings", None),
        ):
            rows = [(entry[part]["kWh"], entry[part][key]) for entry in entries.values() if entry[part]["kWh"] > 0.0]
            known = [(kwh, amount) for kwh, amount in rows if amount is not None]
            amount = sum(amount for _, amount in known)
            totals[name] = round(amount, 3) if known or not rows else None
            if price:
                totals[price] = round(amount / sum(kwh for kwh, _ in known), 3) if known else None
        without = [_number(_part(entry, "energy_summary").get("cost_without_solar_battery")) for entry in entries.values()]
        known = [amount for amount in without if amount is not None]
        totals["cost_without"] = round(sum(known), 3) if known else None
        totals["cost_without_missing"] = len(without) - len(known)
        return totals

    # the rows of the CSV files (utils/history_csv.py) --------------------- #

    def history_csv_rows(self) -> dict[str, list[dict]]:
        """The history for the CSV files, oldest first, as new values: {"hours": the charging history, "days": the days of the
        analysis}. A figure that is not known is None."""
        return {"hours": self._csv_hours(), "days": self._csv_days()}

    def _csv_hours(self) -> list[dict]:
        rows = []
        tz = self._snap.tz if self._snap else None
        own = sorted((when for when in self.charging_history_db if isinstance(when, datetime.datetime)), reverse=True)
        # the newest entries are hours, the older ones a day each (charging_history_combine_and_set())
        entries = [(when, self.charging_history_db[when], index >= CHARGING_HISTORY_COMBINE_AFTER) for index, when in enumerate(own)]
        entries += [(when, entry, entry.get("period") == "day") for when, entry in self.imported_history().items()]
        for when, entry, whole_day in sorted(entries, key=lambda item: item[0]):
            if not isinstance(entry, dict):
                continue
            charged, discharged, prices, house = (_part(entry, name) for name in ("charged", "discharged", "prices", "energy_summary"))
            home, use, sun = (_number(house.get(key)) for key in ("home_consumption_kwh", "use_kwh", "solar_production_kwh"))
            if use is None and not home and not sun:
                home = sun = None  # an entry from before the house was stored: the combining wrote 0 for what was not known
            cost_without, buy = _number(house.get("cost_without_solar_battery")), _number(prices.get("buy_price"))
            needed = use if use is not None else home
            estimate = max(needed, 0.0) * buy if cost_without is None and needed is not None and buy is not None else None
            rules = [key for key, value in _part(entry, "rules").items() if value is True and key in CHARGING_TYPES]
            rows.append({
                "start": when,
                "utc_offset": offset_text(utc_offsets(when, tz)) if tz is not None else None,
                "period": "day" if whole_day else "hour",
                "charged_kwh": _number(charged.get("kWh")),
                "charged_grid_kwh": _number(charged.get("kWh_from_grid")),
                "charged_solar_kwh": _number(charged.get("kWh_from_local_energy")),
                "charged_percent": self._csv_percent(charged),
                "charge_cost": _number(charged.get("cost")),
                "charge_price": _number(charged.get("price")) if _number(charged.get("kWh")) else None,
                "discharged_kwh": _number(discharged.get("kWh")),
                "discharged_percent": self._csv_percent(discharged),
                "discharge_cost": _number(discharged.get("cost")),
                "discharge_price": _number(discharged.get("price")) if _number(discharged.get("kWh")) else None,
                "savings": _number(discharged.get("savings")),
                "home_kwh": home,
                "use_kwh": use,
                "solar_kwh": sun,
                "cost_without": cost_without,
                "cost_without_estimate": estimate,
                "buy_price": buy,
                "sell_price": _number(prices.get("sell_price")),
                "rules": " + ".join(self.t(f"charging_type.{key}.description", default=key) for key in rules) or None,
                "rule_keys": "+".join(rules) or None,
            })
        return rows

    def _csv_percent(self, block: dict) -> float | None:
        """What the kWh are worth in % of the battery, at the size in use now, as the history table shows it."""
        kwh = _number(block.get("kWh"))
        if kwh:
            try:
                return self.kwh_to_percentage(kwh)
            except ZeroDivisionError:
                pass
        return _number(block.get("percentage"))

    def _csv_days(self) -> list[dict]:
        """Every day from the first of the analysis to yesterday; a day that was not recorded, and a figure a day does not have
        (its money, the comparison with plain self-use), is None."""
        days = self.analysis_db.get("days") or {}
        today = self.now().date()
        known = sorted(date for date in days if date < today.isoformat())
        if not known:
            return []
        rows = []
        date = datetime.date.fromisoformat(known[0])
        while date < today:
            day = days.get(date.isoformat())
            day = day if isinstance(day, dict) else {}
            money, self_use = _part(day, "money"), _part(day, "self_use")
            bare, solar_only, actual = (_number(money.get(key)) for key in ("bare", "solar_only", "actual"))
            price_sum, price_hours = _number(day.get("price_sum")), _number(day.get("price_hours"))
            rows.append({
                "date": date,
                "hours": _number(day.get("hours")),
                **{f"{key}_kwh": _number(day.get(key)) for key in (
                    "home", "ignored", "solar", "charged", "discharged", "solar_home", "battery_home", "grid_home",
                    "solar_battery", "grid_battery", "export_solar", "export_battery",
                )},
                "level_start": _number(day.get("soc_start")),
                "level_end": _number(day.get("soc_end")),
                "average_buy_price": price_sum / price_hours if price_sum is not None and price_hours else None,
                "cost_hours": _number(money.get("n")),
                "cost_without_all": bare,
                "cost_solar_only": solar_only,
                "cost_actual": actual,
                "saved_solar": bare - solar_only if bare is not None and solar_only is not None else None,
                "saved_battery": solar_only - actual if solar_only is not None and actual is not None else None,
                "self_use_cost": _number(self_use.get("cost")),
                "self_use_actual": _number(self_use.get("actual")),
                "self_use_saved": _number(self_use.get("saved")),
            })
            date += datetime.timedelta(days=1)
        return rows
