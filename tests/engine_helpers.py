"""The hand made Snapshot of the engine tests (test_engine*.py and others) and what they share: the options, the prices, a planning run."""
from __future__ import annotations

import datetime
import json
import zoneinfo
from copy import deepcopy
from pathlib import Path

from custom_components.battmind.const import build_config, default_options
from custom_components.battmind.engine import BattMindEngine, Snapshot
from custom_components.battmind.engine.energy.energy import POWER_VALUE_KEYS

TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")
DAY = datetime.date(2026, 10, 22)
EXPENSIVE_HOURS = set(range(17, 21))

OPTIONS = {
    **default_options(),
    "powerwall_battery_level_entity_id": "sensor.battery_level",
    "powerwall_watt_flow_entity_id": "sensor.battery_power",
    "power_consumption_entity_id": "sensor.consumption",
    "energidataservice_buy_entity_id": "sensor.price",
}


def _texts() -> dict[str, str]:
    """The Danish runtime texts, flattened like the coordinator does."""
    path = Path(__file__).parents[1] / "custom_components" / "battmind" / "texts" / "da.json"
    texts: dict[str, str] = {}

    def flatten(data: dict, prefix: str = "") -> None:
        for key, value in data.items():
            if isinstance(value, dict):
                flatten(value, f"{prefix}{key}.")
            else:
                texts[f"{prefix}{key}"] = value

    flatten(json.loads(path.read_text(encoding="utf-8")))
    return texts


TEXTS = _texts()


def _price_rows(day: datetime.date, base: float) -> list[dict]:
    rows = []
    for hour in range(24):
        price = base + (1.5 if hour in EXPENSIVE_HOURS else 0.6 if 7 <= hour <= 16 else 0.0) + hour / 100
        rows.append({"hour": datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ).isoformat(), "price": round(price, 3)})
    return rows


def _power_values_db() -> dict:
    """10 days of history: 600 W, 1500 W in the evening."""
    database = {}
    for hour in range(24):
        watt = 1500.0 if 17 <= hour <= 21 else 600.0
        stamps = [datetime.datetime.combine(DAY - datetime.timedelta(days=day + 1), datetime.time(hour, 59)) for day in range(10)]
        values = {
            "power_consumption": watt,
            "ignored_consumption": 0.0,
            "powerwall_charging_consumption": 0.0,
            "powerwall_discharging_consumption": 0.0,
            "solar_production": 0.0,
            "power_consumption_without_ignored": watt,
            "power_consumption_without_all_exclusion": watt,
        }
        database[hour] = {key: [[stamp, value] for stamp in stamps] for key, value in values.items()}
    return database


# The switches whose default was changed to on (other switches that were always on are not pinned). The helper pins them off under the settings of a test, so a test that does not
# set them still plans and measures as the plan did before they were on by default; a test of one of them sets it, and
# the tests of the defaults ask for features_off=False.
DEFAULT_ON_SWITCHES = (
    "solar_forecast_correction", "learn_battery_capacity", "auto_forecast_type", "export_stop_enabled",
)


def snapshot(now: datetime.datetime, battery_level: float, settings: dict | None = None, *, features_off: bool = True) -> Snapshot:
    tomorrow = now.date() + datetime.timedelta(days=1)
    price_attributes = {
        "raw_today": _price_rows(now.date(), 1.0),
        "raw_tomorrow": _price_rows(tomorrow, 0.8),
        "tomorrow_valid": True,
        "forecast": _price_rows(tomorrow + datetime.timedelta(days=1), 0.9) + _price_rows(tomorrow + datetime.timedelta(days=2), 1.1),
    }
    return Snapshot(
        now=now,
        tz=TZ,
        settings={**dict.fromkeys(DEFAULT_ON_SWITCHES, False), **(settings or {})} if features_off else dict(settings or {}),
        entity_states={"sensor.battery_level": str(battery_level), "sensor.battery_power": "0", "sensor.consumption": "650", "sensor.price": "1.2"},
        units={"sensor.battery_power": "W", "sensor.consumption": "W"},
        price_data={"attributes": {"sensor.price": price_attributes}, "values": {}},
    )


def started_engine(now: datetime.datetime, battery_level: float, with_history: bool = True, options: dict | None = None) -> BattMindEngine:
    engine = BattMindEngine(build_config({**OPTIONS, **(options or {})}), "test", TEXTS)
    databases = {"power_values": _power_values_db()} if with_history else {}
    result = engine.run_job(snapshot(now, battery_level), engine.startup, databases)
    assert result.error is None, result.error
    return engine


def plan(engine: BattMindEngine, now: datetime.datetime, battery_level: float, settings: dict | None = None):
    result = engine.run_job(snapshot(now, battery_level, settings), engine.charge_if_needed, True)
    assert result.error is None, result.error
    return result


def charge_hours(engine: BattMindEngine) -> list[datetime.datetime]:
    return sorted(ts for ts in engine.charge_hours if isinstance(ts, datetime.datetime))


ALL_RULES = {
    key: True
    for key in (
        "cheapest_hour_fill_planner", "most_expensive_planner", "needed_before_max_level_planner", "only_discharge_on_profit",
        "prioritize_discharge_hours_by_energy_cost", "sell_excess_kwh_available", "most_profit",
        "force_powerwall_max_hours_old_discharge", "optimize_solar_charging",
    )
}
SOLAR_SURPLUS = [0.0] * 9 + [3.0] * 7 + [0.0] * 8  # 3 kWh/h 09-15 fills the battery on its own


def solar_engine(
    now: datetime.datetime, battery_level: float, solar: bool, extra_options: dict | None = None
) -> tuple[BattMindEngine, Snapshot]:
    """Engine with a sell price entity (buy - 0.9) and optionally a solar surplus prediction."""
    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", **(extra_options or {})}
    engine = BattMindEngine(build_config(options), "test", TEXTS)

    def with_sell_prices(snap: Snapshot) -> Snapshot:
        buy = snap.price_data["attributes"]["sensor.price"]
        snap.price_data["attributes"]["sensor.sell"] = {
            key: [{**row, "price": round(max(row["price"] - 0.9, 0.1), 3)} for row in rows] if isinstance(rows, list) else rows
            for key, rows in buy.items()
        }
        snap.entity_states["sensor.sell"] = "0.3"
        return snap

    assert engine.run_job(with_sell_prices(snapshot(now, battery_level)), engine.startup, {"power_values": _power_values_db()}).error is None
    if solar:
        engine.solar_prediction_db = {day: {"total": SOLAR_SURPLUS, "total_sell": [0.5] * 24} for day in range(8)}
    return engine, with_sell_prices(snapshot(now, battery_level, ALL_RULES))


def _price_history() -> dict:
    """Price history where the price tells the weekday: 2.<weekday> in every hour."""
    history = {hour: {dow: [2.0 + dow / 10] * 3 for dow in range(7)} for hour in range(24)}
    return {"history": history, "history_sell": deepcopy(history)}


def _measured_consumption(now: datetime.datetime, watt: float) -> dict:
    """Buffers with a constant measured house consumption for the last days."""
    return {"sensor.consumption": [(now.replace(tzinfo=TZ).timestamp() - 3 * 86400, watt)]}


def _weekday_history(days: int) -> dict:
    """days of history of 600 W, but on Thursdays (the weekday of DAY) 3000 W at 18:00 and 2000 W at 12:00."""
    database = {}
    for hour in range(24):
        rows = []
        for day in range(days):
            date = DAY - datetime.timedelta(days=day + 1)
            watt = {18: 3000.0, 12: 2000.0}.get(hour, 600.0) if date.weekday() == DAY.weekday() else 600.0
            rows.append((datetime.datetime.combine(date, datetime.time(hour, 59)), watt))
        consumption = ("power_consumption", "power_consumption_without_ignored", "power_consumption_without_all_exclusion")
        database[hour] = {key: [[stamp, watt if key in consumption else 0.0] for stamp, watt in rows] for key in POWER_VALUE_KEYS}
    return database


def _hourly_statistics(now: datetime.datetime, days: int, watt: float) -> list[tuple[float, float]]:
    """Hourly means from days before now until the hour before the current one."""
    start = datetime.datetime.combine(now.date() - datetime.timedelta(days=days), datetime.time(0))
    hours = int((now.replace(minute=0) - start).total_seconds() // 3600)
    return [((start + datetime.timedelta(hours=hour)).replace(tzinfo=TZ).timestamp(), watt) for hour in range(hours)]


NO_SELLING = {
    key: False
    for key in ("discharge_before_solar", "most_profit", "sell_excess_kwh_available", "grid_charge_to_sell", "force_powerwall_max_hours_old_discharge")
}

SOLAR_OPTIONS = {
    "production_entity_id": "sensor.solar",
    "forecast_entity_id": "sensor.solcast_today",
    "hourly_service_entity_id": "weather.home",
}


def _solar_kw(day: int, hour: int) -> float:
    """A sunny day: 0 at night, up to 4.2 kW at noon, a little less every day."""
    return round(max(0.0, 4.2 - abs(hour - 12) * 0.7) * (1 - 0.1 * day), 3) if 6 <= hour <= 18 else 0.0


def _solcast_rows() -> dict[str, list]:
    """The detailedHourly rows of Solcast's day sensors (period_start: a datetime with the local offset)."""
    rows = {}
    for day, ending in enumerate(("today", "tomorrow", "day_3")):
        date = DAY + datetime.timedelta(days=day)
        rows[f"sensor.solcast_{ending}"] = [
            {
                "period_start": datetime.datetime.combine(date, datetime.time(hour), tzinfo=TZ),
                "pv_estimate": _solar_kw(day, hour),
                "pv_estimate10": round(_solar_kw(day, hour) * 0.7, 3),
                "pv_estimate90": round(_solar_kw(day, hour) * 1.2, 3),
            }
            for hour in range(24)
        ]
    return rows
