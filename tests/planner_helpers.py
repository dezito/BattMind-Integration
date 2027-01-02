"""What the planner, optimiser and what-if engine tests share: the prices, the rule settings, the optimiser's config, the sales of a plan, the what-if data,
the snapshot with sell prices (`realistic_snapshot()`) and a plan made with it (`planned()`)."""
from __future__ import annotations

import datetime

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine, Snapshot
from custom_components.battmind.engine.optimizer import OptimizerConfig

from .engine_helpers import DAY, OPTIONS, SOLAR_SURPLUS, TEXTS, TZ, _power_values_db, snapshot

NEGATIVE_HOURS = (1, 2, 3, 12, 13)
OFF = {
    "optimizer_control": False,
    "cheapest_hour_fill_planner": False,
    "needed_before_max_level_planner": False,
    "only_discharge_on_profit": False,
}


def realistic_snapshot(
    now: datetime.datetime, battery_level: float, settings: dict | None = None, negative: bool = False, price_fn=None, quarters: bool = False,
    features_off: bool = True,
) -> Snapshot:
    """Sell price = buy - 0.9; negative: buy -0.4 (sell -0.9) in NEGATIVE_HOURS today.

    price_fn(hour timestamp) -> buy price replaces the default price shape of every known day.
    quarters: every hour is four price periods of 15 minutes with the price of the hour.
    features_off: the switches that are on by default are pinned off (see snapshot() in engine_helpers.py)."""
    snap = snapshot(now, battery_level, settings, features_off=features_off)
    buy = snap.price_data["attributes"]["sensor.price"]
    if price_fn is not None:
        for rows in (buy["raw_today"], buy["raw_tomorrow"], buy["forecast"]):
            for row in rows:
                row["price"] = price_fn(datetime.datetime.fromisoformat(row["hour"]))
    if negative:
        for row in buy["raw_today"]:
            if datetime.datetime.fromisoformat(row["hour"]).hour in NEGATIVE_HOURS:
                row["price"] = -0.4
    snap.price_data["attributes"]["sensor.sell"] = {
        key: [{**row, "price": round(row["price"] - (0.9 if row["price"] > 0 else 0.5), 3)} for row in rows] if isinstance(rows, list) else rows
        for key, rows in buy.items()
    }
    snap.entity_states["sensor.sell"] = "0.3"
    if quarters:
        for entity in ("sensor.price", "sensor.sell"):
            attributes = snap.price_data["attributes"][entity]
            for key, rows in list(attributes.items()):
                if isinstance(rows, list) and rows and "hour" in rows[0]:
                    attributes[key] = [
                        {**row, "hour": (datetime.datetime.fromisoformat(row["hour"]) + datetime.timedelta(minutes=15 * quarter)).isoformat()}
                        for row in rows
                        for quarter in range(4)
                    ]
    return snap


def planned(
    hour: int, battery_level: float, settings: dict, solar: bool | list | dict = False, negative: bool = False, days: int | None = None, price_fn=None,
    options: dict | None = None, quarters: bool = False,
) -> tuple[BattMindEngine, object]:
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", **(options or {})}
    if days:
        options["days_to_predict"] = days
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(
        realistic_snapshot(now, battery_level, negative=negative, price_fn=price_fn, quarters=quarters), engine.startup, {"power_values": _power_values_db()}
    ).error is None
    if solar:
        # solar=True: default surplus; list: every day; dict: explicit surplus by plan day
        surplus_by_day = solar if isinstance(solar, dict) else {day: SOLAR_SURPLUS if solar is True else solar for day in range(9)}
        engine.solar_prediction_db = {
            day: {"total": surplus, "total_sell": [0.5] * 24} for day, surplus in surplus_by_day.items()
        }
    result = engine.run_job(
        realistic_snapshot(now, battery_level, settings, negative=negative, price_fn=price_fn, quarters=quarters), engine.charge_if_needed, True
    )
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()]
    return engine, result


def sales(engine: BattMindEngine) -> dict:
    return {ts: sale for day in engine.plan if isinstance(day, int) for ts, sale in engine.plan[day]["force_discharge_timestamps"].items()}


def _only(rule: str) -> dict:
    return {key: False for key in RULES_BESIDES_MOST_PROFIT} | {"optimizer_control": False, "most_profit": False, rule: True}


RULES_BESIDES_MOST_PROFIT = (
    "cheapest_hour_fill_planner", "cheapest_hour_fill_up", "most_expensive_planner", "needed_before_max_level_planner",
    "only_discharge_on_profit", "prioritize_discharge_hours_by_energy_cost", "sell_excess_kwh_available",
    "negative_price_planner", "grid_charge_to_sell", "discharge_before_solar", "force_powerwall_max_hours_old_discharge",
    "optimize_solar_charging", "use_midnight_battery_level",
)

CFG = OptimizerConfig(battery_size=10.0, level_min=5.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.95, wear=0.1)


def _what_if_data(engine: BattMindEngine, days: int = 2) -> dict:
    """Hourly history: cheap nights, expensive days with a profitable sell price and midday sun."""
    ids = engine.config["home"]["entity_ids"]
    solar_id = engine.config["solar"]["entity_ids"]["production_entity_id"]
    start = datetime.datetime.combine(DAY - datetime.timedelta(days=days), datetime.time(), tzinfo=TZ)
    hours = [start + datetime.timedelta(hours=hour) for hour in range(24 * days)]
    return {
        "buy_entity_id": "sensor.historical_buy",
        "sell_entity_id": "sensor.historical_sell",
        "stats": {
            ids["power_consumption_entity_id"]: [(hour.timestamp(), 1000.0) for hour in hours],
            ids["powerwall_watt_flow_entity_id"]: [(hour.timestamp(), 0.0) for hour in hours],
            solar_id: [(hour.timestamp(), 2500.0 if 10 <= hour.hour <= 14 else 0.0) for hour in hours],
            "sensor.historical_buy": [(hour.timestamp(), 0.5 if hour.hour < 6 else 2.5) for hour in hours],
            "sensor.historical_sell": [(hour.timestamp(), 0.3 if hour.hour < 6 else 3.0) for hour in hours],
        },
    }


def _requested_period(days_before: int, days: int) -> dict:
    """A requested period ending with the history of _what_if_data() and starting days_before days earlier."""
    end = datetime.datetime.combine(DAY, datetime.time(), tzinfo=TZ)
    return {"start": (end - datetime.timedelta(days=days_before)).timestamp(), "end": end.timestamp(), "days": days}


def _plan_figures(engine) -> dict:
    """What the plan does: the sales and the charge sessions of each day, as text (the reason of a day is not part of it)."""
    return {
        day: (sorted(str(ts) for ts in engine.plan[day]["force_discharge_timestamps"]),
              sorted(str(ts) for ts in engine.plan[day]["charging_sessions"]))
        for day in (0, 1)
    }
