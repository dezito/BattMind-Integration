"""The analysis (engine/analysis): hourly recording, the day summary and the monthly sensor."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.engine.analysis.helpers import (
    ANALYSIS_BACKFILL_VERSION,
    FLOWS_VERSION,
    grid_cost,
    loss_days,
    measured_loss,
    rules_of_entries,
    split_flows,
    summarize_day,
)
from custom_components.battmind.engine.analysis.score import SCORE_VERSION, day_money, hindsight_cost
from custom_components.battmind.engine.analysis.forecast_errors import evaluate_price_day

from custom_components.battmind.utils.power import merge_rows

from .test_efficiency import _battery
from .engine_helpers import DAY, TZ, _price_rows, snapshot, started_engine

CHARGE_HOURS = (1, 2, 3)
DISCHARGE_HOURS = (17, 18, 19, 20)


def _level(hour: int) -> float:
    """Battery level at the end of hour (10 kWh battery: 3 kW charging, 1.5 kW discharging)."""
    level = 20.0
    for h in range(hour + 1):
        level += 30.0 if h in CHARGE_HOURS else -15.0 if h in DISCHARGE_HOURS else 0.0
    return level


def _buffers() -> dict:
    """600 W in the house all day; the battery charges at night and discharges in the evening
    (sensor.battery_power: + = discharging)."""
    start = datetime.datetime.combine(DAY, datetime.time(0), tzinfo=TZ)
    consumption, flow, level = [], [], []
    for hour in range(-1, 24):
        ts = (start + datetime.timedelta(hours=hour)).timestamp()
        consumption.append((ts, 600.0 + len(consumption) % 2 / 100))  # (a meter that moves: one that stands still is stuck)
        flow.append((ts, -3000.0 if hour in CHARGE_HOURS else 1500.0 if hour in DISCHARGE_HOURS else 0.0))
        level.append((ts + 3599, _level(hour) if hour >= 0 else 20.0))
    return {"sensor.consumption": consumption, "sensor.battery_power": flow, "sensor.battery_level": level}


def _run_day(engine) -> None:
    buffers = _buffers()
    # the day before ended where this one starts (a day is only scored from a measured start level)
    engine.analysis_db["days"].setdefault((DAY - datetime.timedelta(days=1)).isoformat(), {"final": True, "soc_end": 20.0, "soc_exact": True})
    for hour in range(24):
        now = datetime.datetime.combine(DAY, datetime.time(hour, 59))
        snap = snapshot(now, _level(hour))
        snap.buffers = buffers
        result = engine.run_job(snap, engine.charge_if_needed, False)
        assert result.error is None, result.error
        result = engine.run_job(snap, engine.hour_end, now.replace(minute=0))
        assert result.error is None, result.error
    return result


def test_split_flows_solar_first() -> None:
    flows = split_flows(home=2.0, solar=3.0, charge=0.5, discharge=0.0)
    assert flows["solar_home"] == 2.0
    assert flows["solar_battery"] == 0.5
    assert flows["export_solar"] == pytest.approx(0.5)
    assert flows["grid_home"] == 0.0
    flows = split_flows(home=2.0, solar=0.5, charge=0.0, discharge=1.0)
    assert (flows["solar_home"], flows["battery_home"], flows["grid_home"]) == (0.5, 1.0, 0.5)


def _hindsight(rows, efficiency=lambda _: 1.0, discharge=None, **kwargs):
    return hindsight_cost(
        rows, start=1.0, end=1.0, low=1.0, high=9.0, max_charge=3.0, max_discharge=3.0,
        charge_efficiency=efficiency, discharge_efficiency=discharge or efficiency, **{"wear": 0.0, **kwargs},
    )


def test_hindsight_moves_energy_to_the_expensive_hours() -> None:
    rows = [{"load": 1.0, "buy": 1.0, "sell": 0.5}] * 4 + [{"load": 1.0, "buy": 3.0, "sell": 0.5}] * 4
    no_battery = sum(grid_cost(r["load"], r["buy"], r["sell"]) for r in rows)
    optimal = _hindsight(rows)
    # 4 kWh moved from 1.00 to 3.00 price hours (within a step of the 60 battery levels)
    assert optimal == pytest.approx(no_battery - 8.0, abs=0.15)
    lossy = _hindsight(rows, efficiency=lambda _: 0.9, wear=0.1)
    assert optimal < lossy < no_battery


def test_hindsight_uses_the_efficiency_at_the_hours_power() -> None:
    """The house uses 0.5 kWh an hour: the battery discharges at 500 W, where it is far less efficient
    than at full power. A spread that pays at full power efficiency does not pay at 500 W."""
    rows = [{"load": 0.5, "buy": 2.5, "sell": 0.0}] * 4 + [{"load": 0.5, "buy": 3.2, "sell": 0.0}] * 4
    no_battery = sum(grid_cost(r["load"], r["buy"], r["sell"]) for r in rows)

    def low_power(kwh: float) -> float:
        return 0.75 if kwh < 1.0 else 0.95

    # 2.5 / 0.95 / 0.95 = 2.77 < 3.2: worth it at full power efficiency
    assert _hindsight(rows, efficiency=lambda _: 0.95) < no_battery - 0.5
    # charged at full power, delivered at 500 W: 2.5 / 0.95 / 0.75 = 3.51 > 3.2
    assert _hindsight(rows, efficiency=lambda _: 0.95, discharge=low_power) == pytest.approx(no_battery)


def test_hindsight_respects_the_profit_requirements() -> None:
    rows = [{"load": 1.0, "buy": 1.0, "sell": 0.0}] * 4 + [{"load": 1.0, "buy": 1.15, "sell": 0.0}] * 4
    no_battery = sum(grid_cost(r["load"], r["buy"], r["sell"]) for r in rows)
    assert _hindsight(rows) < no_battery - 0.4
    # 0.15 a kWh is below min_profit_per_kwh: not a saving BattMind may make; the result stays real money
    assert _hindsight(rows, min_profit_per_kwh=0.2) == pytest.approx(no_battery)
    # min_total_profit is only for sales to the grid: charging for the house is not limited by it
    assert _hindsight(rows, min_total_profit=100.0) == pytest.approx(_hindsight(rows))


def test_hindsight_min_total_profit_limits_sales_only() -> None:
    # 2 kWh sold at 1.6 after charging at 1.0: 1.2 earned in one sale hour
    rows = [{"load": 0.0, "buy": 1.0, "sell": 0.0}] * 2 + [{"load": 0.0, "buy": 2.0, "sell": 1.6}]
    assert _hindsight(rows, min_sell_kwh=0.1) < -1.0
    assert _hindsight(rows, min_sell_kwh=0.1, min_total_profit=100.0) == pytest.approx(0.0)


def test_measured_loss_counts_the_level_change_as_charged_ac() -> None:
    """75 % round trip (0.96 x 0.78125): a day that empties the battery and a day that fills it give the same loss."""
    charge, discharge = 0.96, 0.78125
    # 4 kWh AC charged, 7 kWh taken from the battery: 3.24 kWh less in it
    drained = measured_loss(4.0, 7.0 * discharge, 4.0 * charge - 7.0, charge)
    # 10 kWh AC charged, 2 kWh taken from the battery: 7.6 kWh more in it
    filled = measured_loss(10.0, 2.0 * discharge, 10.0 * charge - 2.0, charge)
    assert drained == pytest.approx(0.25, abs=0.001)
    assert filled == pytest.approx(0.25, abs=0.001)
    # nothing charged that is not still in the battery
    assert measured_loss(1.0, 0.0, 1.0, 1.0) is None


def test_loss_days_leave_out_outliers() -> None:
    days = {f"2026-10-{day:02d}": {"charged": 10.0, "discharged": 7.5 + (day % 3) * 0.1, "soc_start": 50.0, "soc_end": 50.0} for day in range(1, 16)}
    days["2026-10-20"] = {"charged": 10.0, "discharged": 2.0, "soc_start": 50.0, "soc_end": 50.0}  # a jump of the level
    days["2026-10-21"] = {"charged": 1.0, "discharged": 0.0, "soc_start": 50.0, "soc_end": 50.0}  # hardly charged
    days["2026-10-22"] = {"charged": 10.0, "discharged": 7.5, "soc_start": None, "soc_end": 50.0}
    values, outliers = loss_days(days, 0.1, 1.0, 2.0)
    assert set(values) == {*(f"2026-10-{day:02d}" for day in range(1, 16)), "2026-10-20"}
    assert outliers == {"2026-10-20"}
    # too few days to tell an outlier
    assert loss_days(dict(list(days.items())[:5]) | {"2026-10-20": days["2026-10-20"]}, 0.1, 1.0, 2.0)[1] == set()


def test_rules_split_grid_and_solar_charging() -> None:
    entries = [
        {"rules": {"cheapest_hour_fill_planner": True, "solar": True},
         "prices": {"buy_price": 1.0, "sell_price": 0.5},
         "charged": {"kWh": 3.0, "kWh_from_local_energy": 1.0, "cost": 2.5}},
        {"rules": {"force_discharge": True, "most_profit": True},
         "discharged": {"kWh": 2.0, "cost": 1.0, "savings": 3.0}},
        {"rules": {}, "discharged": {"kWh": 1.0, "cost": 0.5, "savings": 1.0}},
    ]
    rules = rules_of_entries(entries)
    assert rules["solar"]["c"] == 1.0
    assert rules["solar"]["cc"] == pytest.approx(0.5)  # 1 kWh at 0.5 against 2 kWh at 1.0
    assert rules["cheapest_hour_fill_planner"] == {"c": 2.0, "cc": 2.0, "d": 0.0, "v": 0.0, "s": 0.0}
    assert rules["most_profit"]["s"] == 3.0
    assert rules["most_profit"]["v"] == 4.0
    assert rules["discharging"]["d"] == 1.0


def test_expensive_hours_with_an_empty_battery() -> None:
    rows = [{"home": 1.0, "solar": 0.0, "charge": 0.0, "discharge": 0.0, "soc": 5.0, "buy": float(hour)} for hour in range(24)]
    day = summarize_day(rows, soc_start=5.0, minimum=5.0)
    assert day["expensive"]["hours"] == 4
    assert day["expensive"]["cost"] == pytest.approx(20 + 21 + 22 + 23)
    rows = [{**row, "soc": 50.0} for row in rows]
    assert summarize_day(rows, soc_start=50.0, minimum=5.0)["expensive"]["hours"] == 0


def test_a_day_is_recorded_and_published() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    result = _run_day(engine)

    day = engine.analysis_db["days"][DAY.isoformat()]
    assert day["final"] is True
    assert day["hours"] == 24
    assert day["charged"] == pytest.approx(9.0, abs=0.1)
    assert day["discharged"] == pytest.approx(6.0, abs=0.1)
    assert day["battery_home"] == pytest.approx(6.0, abs=0.1)
    assert day["soc_end"] == _level(23)
    assert set(day["forecast"]) == {"hours", "use", "ema", "trend", "average"}
    score = day["score"]
    assert score["optimal_neutral"] <= score["no_battery"] and score["noise"] > 0
    # tomorrow's plan is saved at 23
    assert (DAY + datetime.timedelta(days=1)).isoformat() in engine.analysis_db["plans"]

    attributes = result.attributes["analysis"]
    month = attributes["months"][-1]
    assert month["month"] == DAY.strftime("%Y-%m")
    assert month["charged"] == pytest.approx(9.0, abs=0.1)
    assert month["self_sufficiency"] == pytest.approx(day["battery_home"] / day["home"], abs=0.01)
    assert {rule["rule"] for rule in attributes["rules"]} >= {"discharging"}


def test_efficiency_curves_are_published_for_the_analysis_chart() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 50.0)
    engine.config["solar"].update(
        battery_charging_efficiency_curve={"5000": 96, "1000": 80},
        battery_discharging_efficiency_curve={"500": 82, "3000": 94},
    )

    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(0, 5)), 50.0), engine.publish_analysis)

    assert result.attributes["analysis"]["efficiency_curves"] == {
        "enabled": True,
        "charging": [{"power": 1000, "efficiency": 80.0}, {"power": 5000, "efficiency": 96.0}],
        "discharging": [{"power": 500, "efficiency": 82.0}, {"power": 3000, "efficiency": 94.0}],
        "source": {"charging": "configured", "discharging": "configured"},
        "measured": {"charging": [], "discharging": []},
        "taper": {"enabled": True, "bands": [], "caps": []},
        "discharge_taper": {"enabled": True, "bands": [], "caps": []},
        "max_power": round(max(abs(engine.max_kwh_charging), abs(engine.max_kwh_discharging)) * 1000),
    }


def test_efficiency_chart_axis_ends_at_the_battery_power_or_a_higher_measured_step() -> None:
    """The power axis of the chart: never beyond what the battery may charge or discharge with, unless a step was measured
    higher; a configured curve point beyond both does not widen it."""
    engine, now, _, _ = _measured_engine()  # measured steps: charging 3250 W, discharging 2250 W
    engine.config["solar"]["battery_charging_efficiency_curve"] = {"1000": 80, "9000": 96}

    def max_power():
        result = engine.run_job(snapshot(now, 50.0), engine.publish_analysis)
        assert result.error is None, result.error
        return result.attributes["analysis"]["efficiency_curves"]["max_power"]

    engine.max_kwh_charging, engine.max_kwh_discharging = 5.0, 4.0
    assert max_power() == 5000
    engine.max_kwh_charging, engine.max_kwh_discharging = 2.0, -4.5  # the sign of the discharging power does not count
    assert max_power() == 4500
    engine.max_kwh_charging, engine.max_kwh_discharging = 2.0, 1.5
    assert max_power() == 3250
    engine.max_kwh_charging = float("nan")  # a limit that is no number is left out, never the axis end
    assert max_power() == 3250
    engine.analysis_db["efficiency"]["charging"] = {}  # the measured discharging step (2250 W) is the highest now
    engine.max_kwh_charging, engine.max_kwh_discharging = 1.0, 1.5
    assert max_power() == 2250
    engine.max_kwh_charging, engine.max_kwh_discharging = 0.0, 0.0
    engine.analysis_db["efficiency"] = {}
    assert max_power() is None  # the chart keeps its own range


def _measured_engine():
    """Engine after an hour end with a night of charging at 3 kW (90 %) and discharging at 2 kW (95 %)
    in the buffers (sensor.battery_power: + = discharging)."""
    start = datetime.datetime.combine(DAY, datetime.time(1, 0), tzinfo=TZ).timestamp()
    flow, levels = _battery([(3 * 3600, 3000, 0.9), (600, 0, 1.0), (3 * 3600, -2000, 0.95)], level=10.0, sign=-1.0, start=start)
    now = datetime.datetime.combine(DAY, datetime.time(8, 59))
    engine = started_engine(now, levels[-1][1])
    snap = snapshot(now, levels[-1][1])
    snap.buffers = {"sensor.battery_power": flow, "sensor.battery_level": levels}
    snap.units["sensor.battery_level"] = "%"
    result = engine.run_job(snap, engine.hour_end, now.replace(minute=0))
    assert result.error is None, result.error
    return engine, now, result, snap.buffers


def test_the_charging_power_per_battery_level_is_measured_in_the_same_hour_end() -> None:
    """The taper is published with the efficiency curves. These charges were not planned as grid charging, so they teach nothing."""
    engine, now, result, buffers = _measured_engine()
    taper = result.attributes["analysis"]["efficiency_curves"]["taper"]
    assert taper == {"enabled": True, "bands": [], "caps": []}


def test_efficiency_is_measured_every_hour_and_used_without_a_configured_curve() -> None:
    engine, now, result, buffers = _measured_engine()

    curves = result.attributes["analysis"]["efficiency_curves"]
    assert curves["source"] == {"charging": "measured", "discharging": "measured"}
    assert curves["charging"] == [{"power": 3250, "efficiency": 90.0}]
    assert curves["discharging"] == [{"power": 2250, "efficiency": 95.0}]
    assert curves["measured"]["charging"][0]["used"] is True
    assert engine.analysis_db["efficiency"]["until"] > 0
    snap = snapshot(now, 50)
    assert engine.run_job(snap, engine.charging_efficiency, 1.0).value == pytest.approx(0.9, abs=1e-4)
    assert engine.run_job(snap, engine.discharging_efficiency, 5.0).value == pytest.approx(0.95, abs=1e-4)

    # the next hour continues where the last one stopped: nothing is counted twice
    before = {direction: dict(engine.analysis_db["efficiency"][direction]) for direction in ("charging", "discharging")}
    later = now.replace(hour=9)
    snap = snapshot(later, 50)
    snap.buffers = buffers
    assert engine.run_job(snap, engine._analysis_record_efficiency).error is None
    assert {direction: engine.analysis_db["efficiency"][direction] for direction in before} == before


def test_configured_curve_takes_precedence_over_the_measured_one() -> None:
    engine, now, _, _ = _measured_engine()
    engine.config["solar"]["battery_charging_efficiency_curve"] = {"1000": 80, "5000": 96}
    snap = snapshot(now, 50)

    assert engine.run_job(snap, engine.charging_efficiency, 1.0).value == pytest.approx(0.8)
    assert engine.run_job(snap, engine.discharging_efficiency, 5.0).value == pytest.approx(0.95, abs=1e-4)
    snap.settings["enhance_battery_efficiency"] = False
    assert engine.run_job(snap, engine.discharging_efficiency, 5.0).value == pytest.approx(0.9**0.5)


def test_what_if_uses_the_measured_curves_as_configured() -> None:
    engine, now, _, _ = _measured_engine()

    config, _settings = engine.run_job(snapshot(now, 50), engine._what_if_setup, {}).value

    assert config["solar"]["battery_charging_efficiency_curve"] == {"3250": 90.0}
    assert config["solar"]["battery_discharging_efficiency_curve"] == {"2250": 95.0}
    assert engine.config["solar"]["battery_charging_efficiency_curve"] == {}


def _history(day: datetime.date) -> tuple[list, list]:
    """The recorder's battery power and level of the same night as _measured_engine() on day."""
    start = datetime.datetime.combine(day, datetime.time(1, 0), tzinfo=TZ).timestamp()
    return _battery([(3 * 3600, 3000, 0.9), (600, 0, 1.0), (3 * 3600, -2000, 0.95)], level=10.0, sign=-1.0, start=start)


def _counts(engine) -> dict:
    return {direction: sum(step["n"] for step in engine.analysis_db["efficiency"][direction].values()) for direction in ("charging", "discharging")}


def test_efficiency_backfill_reads_the_recorder_history_the_first_time() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(8, 59))
    engine = started_engine(now, 50.0)
    assert not engine.efficiency_backfilled()
    flow, levels = _history(DAY - datetime.timedelta(days=3))

    result = engine.run_job(snapshot(now, 50.0), engine.analysis_efficiency_backfill, {"flow": flow, "level": levels})

    assert result.error is None, result.error
    assert engine.efficiency_backfilled()
    curves = result.attributes["analysis"]["efficiency_curves"]
    assert curves["source"] == {"charging": "measured", "discharging": "measured"}
    assert curves["charging"] == [{"power": 3250, "efficiency": 90.0}]
    assert engine.analysis_db["efficiency"]["until"] == levels[-1][0]
    # the hourly measuring continues after the history
    counts = _counts(engine)
    snap = snapshot(now, 50.0)
    snap.buffers = {"sensor.battery_power": flow, "sensor.battery_level": levels}
    assert engine.run_job(snap, engine._analysis_record_efficiency).error is None
    assert _counts(engine) == counts


def test_efficiency_backfill_only_adds_the_history_before_the_hourly_measuring() -> None:
    engine, now, _, buffers = _measured_engine()
    live = _counts(engine)
    old_flow, old_levels = _history(DAY - datetime.timedelta(days=3))
    flow = merge_rows(old_flow, buffers["sensor.battery_power"])
    levels = merge_rows(old_levels, buffers["sensor.battery_level"])

    result = engine.run_job(snapshot(now, 50.0), engine.analysis_efficiency_backfill, {"flow": flow, "level": levels})

    assert result.error is None, result.error
    assert _counts(engine) == {direction: 2 * count for direction, count in live.items()}


def test_efficiency_backfill_measures_again_without_a_known_start() -> None:
    engine, now, _, buffers = _measured_engine()
    live = _counts(engine)
    del engine.analysis_db["efficiency"]["from"]

    data = {"flow": buffers["sensor.battery_power"], "level": buffers["sensor.battery_level"]}
    assert engine.run_job(snapshot(now, 50.0), engine.analysis_efficiency_backfill, data).error is None

    assert _counts(engine) == live


def test_efficiency_backfill_without_history_is_done() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(8, 59))
    engine = started_engine(now, 50.0)

    result = engine.run_job(snapshot(now, 50.0), engine.analysis_efficiency_backfill, {"flow": [], "level": []})

    assert result.error is None, result.error
    assert engine.efficiency_backfilled()
    assert result.attributes["analysis"]["efficiency_curves"]["source"] == {"charging": "none", "discharging": "none"}




def test_backfill_from_the_statistics() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    engine = started_engine(now, 50.0)
    first = datetime.datetime.combine(DAY - datetime.timedelta(days=10), datetime.time(0), tzinfo=TZ)
    hours = [(first + datetime.timedelta(hours=h)).timestamp() for h in range(10 * 24 + 12)]
    stats = {
        "sensor.consumption": [(ts, 500.0) for ts in hours],
        "sensor.battery_power": [(ts, 1000.0 if datetime.datetime.fromtimestamp(ts, TZ).hour == 18 else 0.0) for ts in hours],
        "sensor.battery_level": [(ts, 50.0) for ts in hours],
        "sensor.price": [(ts, 1.5) for ts in hours],
    }
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": stats})
    assert result.error is None, result.error
    assert engine.analysis_backfilled()
    old = engine.analysis_db["days"][(DAY - datetime.timedelta(days=5)).isoformat()]
    assert old["statistics"] is True
    assert old["discharged"] == pytest.approx(1.0)
    assert old["price_hours"] == 24
    # the last two days are kept per hour, today is not finished
    assert any(key.startswith(DAY.isoformat()) for key in engine.analysis_db["hours"])
    assert not engine.analysis_db["days"][DAY.isoformat()].get("final")
    months = result.attributes["analysis"]["months"]
    assert months[-1]["avg_price"] == pytest.approx(1.5)

    # an older backfill (without prices) is read again and replaces the days from the statistics
    engine.analysis_db["backfilled"] = True
    assert not engine.analysis_backfilled()
    stats["sensor.price"] = [(ts, 2.0) for ts in hours]
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": stats})
    assert result.error is None, result.error
    assert engine.analysis_backfilled()
    assert engine.analysis_db["days"][(DAY - datetime.timedelta(days=5)).isoformat()]["price_sum"] == pytest.approx(48.0)


def _flow_statistics(days: int = 10, skip=()) -> dict:
    """Statistics of the last `days` days: 500 W in the house, 1 kWh charged in hour 2 and 1 kWh discharged in hour 18
    (sensor.battery_power: + = discharging); the dates in skip have no battery power statistics."""
    first = datetime.datetime.combine(DAY - datetime.timedelta(days=days), datetime.time(0), tzinfo=TZ)
    hours = [(first + datetime.timedelta(hours=h)).timestamp() for h in range(days * 24 + 12)]
    local = lambda ts: datetime.datetime.fromtimestamp(ts, TZ)  # noqa: E731
    return {
        "sensor.consumption": [(ts, 500.0) for ts in hours],
        "sensor.battery_power": [
            (ts, -1000.0 if local(ts).hour == 2 else 1000.0 if local(ts).hour == 18 else 0.0)
            for ts in hours if local(ts).date().isoformat() not in skip
        ],
        "sensor.battery_level": [(ts, 50.0) for ts in hours],
        "sensor.price": [(ts, 1.5) for ts in hours],
    }


def _recorded_day(charged: float, **extra) -> dict:
    """A day as the hourly recording wrote it before the battery power was held between the changes."""
    return {
        "final": True, "hours": 24, "home": 12.0, "ignored": 0.0, "solar": 0.0, "charged": charged, "discharged": 1.0,
        "soc_start": 50.0, "soc_end": 50.0, "price_hours": 24, "price_sum": 36.0,
        "forecast": {"hours": 24, "use": 12.0, "ema": [1.0, 0.5], "trend": [1.0, 0.5], "average": [1.0, 0.5]},
        "expensive": {"hours": 1, "kwh": 0.5, "cost": 1.0},
        "score": {"actual": 20.0, "no_battery": 18.0, "optimal": 15.0, "optimal_neutral": 15.0, "v": SCORE_VERSION},
        **extra,
    }


def test_backfill_corrects_the_energy_of_the_days_recorded_with_lines_between_the_rows() -> None:
    """Recorded days get their charged / discharged from the statistics (the hourly mean is the time weighted mean)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    engine = started_engine(now, 50.0)
    day = lambda back: (DAY - datetime.timedelta(days=back)).isoformat()  # noqa: E731
    days = engine.analysis_db["days"]
    days[day(3)] = _recorded_day(charged=6.0)  # a battery that blinked on a full battery: 5 kWh too much
    days[day(4)] = _recorded_day(charged=1.1)  # right within the tolerance: its score is still valid
    days[day(5)] = _recorded_day(charged=6.0)  # no battery power statistics for the day: left as recorded
    days[day(6)] = _recorded_day(charged=6.0, flows=FLOWS_VERSION)  # recorded the right way: never replaced
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": _flow_statistics(skip={day(5)})})
    assert result.error is None, result.error

    fixed = days[day(3)]
    assert (fixed["charged"], fixed["discharged"]) == (pytest.approx(1.0), pytest.approx(1.0))
    assert fixed["grid_battery"] == pytest.approx(1.0)  # the sources of the energy follow
    assert fixed["flows"] == FLOWS_VERSION
    assert "score" not in fixed  # not comparable: its hours are gone and the statistics have no sell prices
    # what the statistics do not know stays as recorded
    assert fixed["forecast"]["ema"] == [1.0, 0.5] and fixed["expensive"]["kwh"] == 0.5
    assert (fixed["soc_start"], fixed["soc_end"], fixed["final"]) == (50.0, 50.0, True)

    # within the tolerance the day stays exactly as recorded (the statistics are net per hour, the recording gross)
    assert days[day(4)]["charged"] == 1.1
    assert days[day(4)]["score"]["actual"] == 20.0 and days[day(4)]["flows"] == FLOWS_VERSION

    assert days[day(5)]["charged"] == 6.0 and "flows" not in days[day(5)] and "score" in days[day(5)]
    assert days[day(6)]["charged"] == 6.0 and days[day(6)]["score"]["actual"] == 20.0

    # the published analysis follows: the loss and the score of the days are from the corrected days
    scores = {row["date"] for row in result.attributes["analysis"]["scores"]}
    assert day(3) not in scores and day(4) in scores


def test_backfill_corrects_the_hours_that_are_still_kept_and_scores_the_day_again() -> None:
    """Yesterday's hours are kept: the hours that recorded charging that never happened get the statistics' values."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    engine = started_engine(now, 50.0)
    yesterday = DAY - datetime.timedelta(days=1)
    for hour in range(24):
        engine.analysis_db["hours"][f"{yesterday.isoformat()}T{hour:02d}"] = {
            "home": 0.5, "ignored": 0.0, "use": 0.5, "solar": 0.0, "soc": 50.0, "buy": 1.5, "sell": 1.0, "pred": {}, "sv": SCORE_VERSION,
            "charge": 3.0 if hour == 2 else 0.0, "discharge": 1.0 if hour == 18 else 0.0,
        }
    # the night that never charged; home and use were calculated from the charging (consumption that includes it)
    engine.analysis_db["hours"][f"{yesterday.isoformat()}T05"].update(charge=2.3, home=-1.8, use=0.0)
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": _flow_statistics()})
    assert result.error is None, result.error
    hours = engine.analysis_db["hours"]
    assert hours[f"{yesterday.isoformat()}T05"]["charge"] == 0.0
    assert hours[f"{yesterday.isoformat()}T05"]["home"] == pytest.approx(0.5)
    assert hours[f"{yesterday.isoformat()}T05"]["use"] == pytest.approx(0.5)
    assert hours[f"{yesterday.isoformat()}T02"]["charge"] == pytest.approx(1.0)
    assert hours[f"{yesterday.isoformat()}T18"]["discharge"] == pytest.approx(1.0)
    assert all(row["flows"] == FLOWS_VERSION for key, row in hours.items() if key.startswith(yesterday.isoformat()))
    day = engine.analysis_db["days"][yesterday.isoformat()]
    assert day["charged"] == pytest.approx(1.0) and day["discharged"] == pytest.approx(1.0)
    assert day["flows"] == FLOWS_VERSION
    assert day["score"]["v"] == SCORE_VERSION  # scored again from the corrected hours (they have sell prices)


def _statistics_of_a_local_day(date: datetime.date, battery_hour: int = 1, missing_battery_hour: int | None = None) -> dict:
    """Hourly statistics of one local day (absolute hours: 23 on the day summer time starts): 1 kWh charged at battery_hour."""
    start = datetime.datetime.combine(date, datetime.time(0), tzinfo=TZ).timestamp()
    end = datetime.datetime.combine(date + datetime.timedelta(days=1), datetime.time(0), tzinfo=TZ).timestamp()
    hours = [start + 3600 * k for k in range(round((end - start) / 3600))]
    local = lambda ts: datetime.datetime.fromtimestamp(ts, TZ)  # noqa: E731
    return {
        "sensor.consumption": [(ts, 500.0) for ts in hours],
        "sensor.battery_power": [
            (ts, -1000.0 if local(ts).hour == battery_hour else 0.0) for ts in hours if local(ts).hour != missing_battery_hour
        ],
        "sensor.battery_level": [(ts, 50.0) for ts in hours],
        "sensor.price": [(ts, 1.5) for ts in hours],
    }


def test_backfill_corrects_a_day_with_23_hours_and_leaves_a_day_missing_an_hour() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    engine = started_engine(now, 50.0)
    summer_time = datetime.date(2026, 3, 29)  # the clocks went forward: 23 hours
    ordinary = datetime.date(2026, 3, 30)
    stats = _statistics_of_a_local_day(summer_time)
    for key, rows in _statistics_of_a_local_day(ordinary, missing_battery_hour=1).items():
        stats[key] = stats[key] + rows
    days = engine.analysis_db["days"]
    days[summer_time.isoformat()] = _recorded_day(charged=6.0)
    days[ordinary.isoformat()] = _recorded_day(charged=6.0)  # one hour without battery power: it would be read as 0 W
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": stats})
    assert result.error is None, result.error
    assert days[summer_time.isoformat()]["charged"] == pytest.approx(1.0)
    assert days[summer_time.isoformat()]["flows"] == FLOWS_VERSION
    assert days[ordinary.isoformat()]["charged"] == 6.0 and "flows" not in days[ordinary.isoformat()]


def test_a_second_backfill_changes_nothing() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    engine = started_engine(now, 50.0)
    day = (DAY - datetime.timedelta(days=3)).isoformat()
    engine.analysis_db["days"][day] = _recorded_day(charged=6.0)
    stats = _flow_statistics()
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": stats})
    assert result.error is None, result.error
    first = {key: dict(value) for key, value in engine.analysis_db["days"].items()}
    first_hours = {key: dict(value) for key, value in engine.analysis_db["hours"].items()}
    assert first[day]["charged"] == pytest.approx(1.0) and first[day]["flows"] == FLOWS_VERSION  # the first run did correct it
    # a later version of the backfill reads the statistics again: the corrected day and the hours kept are left alone
    engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION - 1
    stats["sensor.battery_power"] = [(ts, 2000.0) for ts, _ in stats["sensor.battery_power"]]  # the statistics would now give something else
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": stats})
    assert result.error is None, result.error
    assert engine.analysis_db["days"][day] == first[day]
    assert engine.analysis_db["hours"] == first_hours


def test_backfill_never_reads_a_sensor_without_statistics_as_0() -> None:
    """A solar sensor or an ignored consumer without long-term statistics: its recorded energy stays, the day is left."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    engine = started_engine(
        now, 50.0, options={"production_entity_id": "sensor.solar", "ignore_consumption_from_entity_ids": ["sensor.ignored"]},
    )
    yesterday = DAY - datetime.timedelta(days=1)
    old_day = (DAY - datetime.timedelta(days=3)).isoformat()
    engine.analysis_db["days"][old_day] = _recorded_day(charged=6.0, solar=4.0, ignored=2.0)
    for hour in range(24):
        engine.analysis_db["hours"][f"{yesterday.isoformat()}T{hour:02d}"] = {
            "home": 0.5, "ignored": 0.2, "use": 0.9, "solar": 0.4, "soc": 50.0, "buy": 1.5, "sell": 1.0, "pred": {},
            "charge": 3.0 if hour == 2 else 0.0, "discharge": 0.0,
        }
    stats = _flow_statistics()  # consumption, battery power, level and price; no solar and no ignored consumer
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": stats})
    assert result.error is None, result.error
    left = engine.analysis_db["days"][old_day]
    assert (left["charged"], left["solar"], left["ignored"]) == (6.0, 4.0, 2.0) and "flows" not in left and "score" in left
    hour = engine.analysis_db["hours"][f"{yesterday.isoformat()}T02"]
    assert hour["charge"] == pytest.approx(1.0)  # the battery power has statistics
    assert (hour["solar"], hour["ignored"]) == (0.4, 0.2)  # these have none: as recorded
    assert hour["use"] == pytest.approx(0.3)  # use is the new home minus the recorded ignored

    # with statistics of them all the day is corrected and the solar and the ignored energy are the measured ones
    engine.analysis_db["backfilled"] = ANALYSIS_BACKFILL_VERSION - 1
    stats["sensor.solar"] = [(ts, 0.0) for ts, _ in stats["sensor.consumption"]]
    stats["sensor.ignored"] = [(ts, 100.0) for ts, _ in stats["sensor.consumption"]]
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": stats})
    assert result.error is None, result.error
    fixed = engine.analysis_db["days"][old_day]
    assert fixed["charged"] == pytest.approx(1.0) and fixed["solar"] == 0.0 and fixed["ignored"] == pytest.approx(2.4)


def test_a_day_with_an_hour_recorded_the_old_way_is_not_marked() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    engine = started_engine(now, 50.0)
    yesterday = DAY - datetime.timedelta(days=1)
    for hour in range(24):
        engine.analysis_db["hours"][f"{yesterday.isoformat()}T{hour:02d}"] = {
            "home": 0.5, "ignored": 0.0, "use": 0.5, "solar": 0.0, "soc": 50.0, "buy": 1.5, "sell": 1.0, "pred": {},
            "charge": 0.0, "discharge": 0.0, "flows": FLOWS_VERSION,
        }
    del engine.analysis_db["hours"][f"{yesterday.isoformat()}T07"]["flows"]
    engine._analysis_day(yesterday, final=True)
    assert "flows" not in engine.analysis_db["days"][yesterday.isoformat()]
    engine.analysis_db["hours"][f"{yesterday.isoformat()}T07"]["flows"] = FLOWS_VERSION
    engine._analysis_day(yesterday, final=True)
    assert engine.analysis_db["days"][yesterday.isoformat()]["flows"] == FLOWS_VERSION


def test_hours_recorded_now_are_marked_so_a_later_backfill_leaves_them() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    engine = started_engine(now, 50.0)
    _run_day(engine)
    assert all(row["flows"] == FLOWS_VERSION for row in engine.analysis_db["hours"].values())
    assert engine.analysis_db["days"][DAY.isoformat()]["flows"] == FLOWS_VERSION


def test_backfill_prefers_stromligning_per_hour() -> None:
    """Strømligning first (PRICE_PROVIDER_PRIORITY), Energi Data Service for the hours without it."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 5))
    # Energi Data Service is sensor.price
    engine = started_engine(now, 50.0, options={"stromligning_buy_current_price": "sensor.stromligning"})
    first = datetime.datetime.combine(DAY - datetime.timedelta(days=10), datetime.time(0), tzinfo=TZ)
    hours = [(first + datetime.timedelta(hours=h)).timestamp() for h in range(10 * 24 + 12)]
    sl_day = DAY - datetime.timedelta(days=5)
    stats = {
        "sensor.consumption": [(ts, 500.0) for ts in hours],
        "sensor.battery_power": [(ts, 0.0) for ts in hours],
        "sensor.battery_level": [(ts, 50.0) for ts in hours],
        "sensor.stromligning": [(ts, 1.0) for ts in hours if datetime.datetime.fromtimestamp(ts, TZ).date() == sl_day],
        "sensor.price": [(ts, 3.0) for ts in hours],
    }
    result = engine.run_job(snapshot(now, 50.0), engine.analysis_update, {"stats": stats})
    assert result.error is None, result.error
    days = engine.analysis_db["days"]
    assert days[sl_day.isoformat()]["price_sum"] == pytest.approx(24.0)
    assert days[(DAY - datetime.timedelta(days=6)).isoformat()]["price_sum"] == pytest.approx(72.0)


def test_price_day_is_judged_per_days_ahead() -> None:
    rows = [{"real": hour / 10, "1": hour / 10 + 0.1, "2": (23 - hour) / 10, **({"3": 1.0} if hour < 10 else {})} for hour in range(24)]
    day = evaluate_price_day(rows)
    # 1 day ahead: 0.1 too high but the same order
    assert day["1"]["n"] == 24
    assert day["1"]["abs"] / 24 == pytest.approx(0.1)
    assert day["1"]["bias"] / 24 == pytest.approx(0.1)
    assert (day["1"]["cheap"], day["1"]["cheap_miss"], day["1"]["dear"], day["1"]["dear_miss"]) == (4, 0.0, 4, 0.0)
    # 2 days ahead: the order turned around, the "cheap" hours were the 4 most expensive
    assert day["2"]["cheap"] == 0
    assert day["2"]["cheap_miss"] == pytest.approx(2.0)
    assert day["2"]["dear_miss"] == pytest.approx(2.0)
    # 3 days ahead: too few hours
    assert "3" not in day


def test_price_forecast_is_compared_with_the_real_prices() -> None:
    tomorrow = DAY + datetime.timedelta(days=1)
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 50.0)

    def run(now: datetime.datetime, snap):
        assert engine.run_job(snap, engine.update_grid_prices).error is None
        result = engine.run_job(snap, engine.charge_if_needed, False)
        assert result.error is None, result.error
        result = engine.run_job(snap, engine.hour_end, now.replace(minute=0))
        assert result.error is None, result.error
        return result

    # the morning: tomorrow is only a forecast (0.1 above the real prices that come at 13)
    morning = datetime.datetime.combine(DAY, datetime.time(10, 59))
    snap = snapshot(morning, 50.0)
    snap.price_data["attributes"]["sensor.price"].update(
        raw_tomorrow=[], tomorrow_valid=False,
        forecast=_price_rows(tomorrow, 0.9) + _price_rows(tomorrow + datetime.timedelta(days=1), 1.1),
    )
    run(morning, snap)
    hours = engine.analysis_db["price_hours"]
    forecast = {row["hour"][11:13]: row["price"] for row in _price_rows(tomorrow, 0.9)}
    # without the daily adder of the providers
    assert hours[f"{tomorrow.isoformat()}T05"]["1"] == pytest.approx(forecast["05"], abs=0.006)
    assert "2" in hours[f"{(tomorrow + datetime.timedelta(days=1)).isoformat()}T05"]
    assert "real" not in hours[f"{tomorrow.isoformat()}T05"]
    assert not engine.analysis_db["price_days"].get(tomorrow.isoformat())

    # 13: the real prices of tomorrow are known
    afternoon = datetime.datetime.combine(DAY, datetime.time(13, 59))
    result = run(afternoon, snapshot(afternoon, 50.0))
    judged = engine.analysis_db["price_days"][tomorrow.isoformat()]["1"]
    assert judged["n"] == 24
    assert judged["bias"] / 24 == pytest.approx(0.1, abs=0.006)
    assert (judged["cheap"], judged["dear"]) == (4, 4)

    published = result.attributes["analysis"]["price_forecast"]
    assert published["last_30"][0]["lead"] == 1
    assert published["last_30"][0]["mae"] == pytest.approx(0.1, abs=0.006)
    assert published["days"][-1]["date"] == tomorrow.isoformat()
    row = next(row for row in published["hours"] if row["t"] == f"{tomorrow.isoformat()}T05")
    assert row["real"] is not None and row["d1"] is not None


def test_price_forecast_correction_is_capped_in_the_currency_of_the_prices() -> None:
    """The cap is 0.5 kroner; with prices worth a fifth of that (price_scale 0.2) it is 0.1."""
    now = datetime.datetime.combine(DAY, datetime.time(10, 5))
    engine = started_engine(now, 50.0, options={"price_scale": 0.2})
    for back in range(1, 8):
        engine.analysis_db["price_days"][(DAY - datetime.timedelta(days=back)).isoformat()] = {
            "1": {"n": 24, "abs": 4.8, "bias": 4.8},  # 0.2 too high a day ahead: more than the cap
            "3": {"n": 24, "abs": 0.48, "bias": -0.48},  # 0.02 too low: below the cap, the same number in every currency
        }
    assert engine.run_job(snapshot(now, 50.0), engine.price_forecast_corrections).value == {1: -0.1, 3: 0.02}


def test_price_forecast_is_corrected_with_its_bias() -> None:
    tomorrow = DAY + datetime.timedelta(days=1)
    now = datetime.datetime.combine(DAY, datetime.time(10, 5))
    engine = started_engine(now, 50.0)
    days = engine.analysis_db["price_days"]
    for back in range(1, 8):
        days[(DAY - datetime.timedelta(days=back)).isoformat()] = {
            # 1 day ahead 0.2 too high; 3 days ahead 2.00 too low (capped at 0.5)
            "1": {"n": 24, "abs": 4.8, "bias": 4.8},
            "3": {"n": 24, "abs": 48.0, "bias": -48.0},
            # 2 days ahead: too few days
            **({"2": {"n": 24, "abs": 2.4, "bias": 2.4}} if back <= 3 else {}),
        }
    # inside a job, so that the 30-day window follows the test's clock and not today's date
    snap = snapshot(now, 50.0)
    assert engine.run_job(snap, engine.price_forecast_corrections).value == {1: -0.2, 3: 0.5}

    snap.price_data["attributes"]["sensor.price"].update(
        raw_tomorrow=[], tomorrow_valid=False,
        forecast=_price_rows(tomorrow, 0.9) + _price_rows(tomorrow + datetime.timedelta(days=1), 1.1),
    )
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    provider = engine.price_provider.buy_prices
    prices = engine.run_job(snap, engine.get_grid_prices).value
    hour = datetime.datetime.combine(tomorrow, datetime.time(5))
    later = hour + datetime.timedelta(days=1)
    today = datetime.datetime.combine(DAY, datetime.time(15))
    assert prices[hour] == pytest.approx(provider[hour] - 0.2)
    assert prices[later] == provider[later]
    assert prices[today] == provider[today]  # real prices are never corrected

    result = engine.run_job(snap, engine.hour_end, now.replace(minute=0))
    published = result.attributes["analysis"]["price_forecast"]
    assert {entry["lead"]: entry["correction"] for entry in published["last_30"]} == {1: -0.2, 2: None, 3: 0.5}
    row = next(row for row in published["hours"] if row["t"] == f"{tomorrow.isoformat()}T05")
    assert row["corrected"] == pytest.approx(row["d1"] - 0.2)

    # the switch off: the cached prices are recalculated without a new price update
    snap.settings["price_forecast_correction"] = False
    assert engine.run_job(snap, engine.hour_end, now.replace(minute=0)).error is None
    assert engine.run_job(snap, engine.price_forecast_corrections).value == {}
    assert engine.run_job(snap, engine.get_grid_prices).value[hour] == provider[hour]


def _forecast_days(engine, count: int, errors: dict[str, float]) -> None:
    """count closed days before DAY with 24 forecast hours of 0.5 kWh and the error per hour of each type."""
    for back in range(1, count + 1):
        engine.analysis_db["days"][(DAY - datetime.timedelta(days=back)).isoformat()] = {
            "forecast": {"hours": 24, "use": 12.0, **{kind: [24 * error, 24 * error] for kind, error in errors.items()}},
        }


def test_forecast_type_is_chosen_automatically() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 5))
    engine = started_engine(now, 50.0)
    _forecast_days(engine, 7, {"ema": 0.2, "trend": 0.1, "average": 0.3})

    # off (default): the selected type
    assert engine.run_job(snapshot(now, 50.0), engine.get_forecast_type).value == "ema"
    assert "forecast_auto" not in engine.analysis_db

    # turned on: the planning uses the automatic type and publishes the analysis again, before the next hour end
    result = engine.run_job(snapshot(now, 50.0, {"auto_forecast_type": True}), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert result.attributes["analysis"]["forecast"]["selected"] == "trend"
    assert engine.forecast_type == "trend"

    snap = snapshot(now, 50.0, {"auto_forecast_type": True, "forecast_type": "EMA (Exponential Moving Average)"})
    assert engine.run_job(snap, engine.get_forecast_type).value == "trend"
    assert engine.analysis_db["forecast_auto"] == "trend"
    published = engine.run_job(snap, engine.hour_end, now.replace(minute=0)).attributes["analysis"]["forecast"]
    assert (published["selected"], published["manual"], published["auto"], published["auto_waiting"]) == ("trend", "ema", True, False)
    assert published["best"] == "trend"

    # less than FORECAST_AUTO_MARGIN better: the choice stays, so near-equal types don't swap
    _forecast_days(engine, 7, {"ema": 0.2, "trend": 0.1, "average": 0.097})
    assert engine.run_job(snap, engine.get_forecast_type).value == "trend"
    _forecast_days(engine, 7, {"ema": 0.2, "trend": 0.1, "average": 0.09})
    assert engine.run_job(snap, engine.get_forecast_type).value == "average"

    # off again: the select's type, and the next time it starts at the selected type again
    assert engine.run_job(snapshot(now, 50.0), engine.get_forecast_type).value == "ema"
    assert "forecast_auto" not in engine.analysis_db


def test_automatic_forecast_type_waits_for_measurements() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 5))
    engine = started_engine(now, 50.0)
    _forecast_days(engine, 6, {"ema": 0.2, "trend": 0.1, "average": 0.3})
    # today's open day does not count
    engine.analysis_db["days"][DAY.isoformat()] = {"forecast": {"hours": 10, "use": 5.0, "ema": [2, 2], "trend": [1, 1], "average": [3, 3]}}
    snap = snapshot(now, 50.0, {"auto_forecast_type": True, "forecast_type": "Average"})
    assert engine.run_job(snap, engine.get_forecast_type).value == "average"
    assert "forecast_auto" not in engine.analysis_db
    published = engine.run_job(snap, engine.hour_end, now.replace(minute=0)).attributes["analysis"]["forecast"]
    assert (published["selected"], published["manual"], published["auto_waiting"]) == ("average", "average", True)


def test_forecast_error_is_published_per_weekday_monday_first() -> None:
    """The forecast table and chart per weekday: always 7 entries, Monday first, from the closed days of the last
    FORECAST_WEEKDAY_DAYS days; best is the type with the smallest error that weekday, a weekday without a recorded
    forecast has days 0 only, and today's open day and older days do not count."""
    from custom_components.battmind.engine.analysis.helpers import FORECAST_WEEKDAY_DAYS

    now = datetime.datetime.combine(DAY, datetime.time(10, 5))
    engine = started_engine(now, 50.0)
    days = engine.analysis_db["days"]
    days.clear()
    for back in range(1, FORECAST_WEEKDAY_DAYS + 1):
        date = DAY - datetime.timedelta(days=back)
        if date.weekday() == 2:
            continue  # no Wednesday recorded
        if date.weekday() >= 5:
            errors = {"ema": 0.3, "trend": 0.2, "average": 0.1}  # the weekend: average is best
        else:
            errors = {"ema": 0.1, "trend": 0.2, "average": 0.3}
        days[date.isoformat()] = {"forecast": {"hours": 24, "use": 12.0, **{kind: [24 * error, 24 * error] for kind, error in errors.items()}}}
    # too old, and today's open day: neither counts
    days[(DAY - datetime.timedelta(days=FORECAST_WEEKDAY_DAYS + 1)).isoformat()] = {"forecast": {"hours": 24, "use": 12.0, "ema": [99, 99], "trend": [99, 99], "average": [99, 99]}}
    days[DAY.isoformat()] = {"forecast": {"hours": 10, "use": 5.0, "ema": [99, 99], "trend": [99, 99], "average": [99, 99]}}
    # a key that is no date (an imported database) is left out, never the whole analysis
    days[(DAY - datetime.timedelta(days=3)).isoformat() + "x"] = {"forecast": {"hours": 24, "use": 12.0, "ema": [99, 99], "trend": [99, 99], "average": [99, 99]}}

    result = engine.run_job(snapshot(now, 50.0), engine.hour_end, now.replace(minute=0))
    assert result.error is None, result.error
    published = result.attributes["analysis"]["forecast"]
    assert published["weekday_days"] == FORECAST_WEEKDAY_DAYS == 56
    weekdays = published["weekdays"]
    assert [entry["weekday"] for entry in weekdays] == list(range(7))
    assert weekdays[2] == {"weekday": 2, "days": 0}
    for entry in weekdays[:2] + weekdays[3:5]:
        assert (entry["days"], entry["best"], entry["ema"]["mae"], entry["average"]["mae"]) == (8, "ema", 0.1, 0.3)
    for entry in weekdays[5:]:
        assert (entry["days"], entry["best"], entry["average"]["mae"]) == (8, "average", 0.1)
    assert weekdays[5]["actual"] == 0.5


def test_published_loss_leaves_out_outliers_and_old_scores() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 50.0)
    engine.config["solar"]["powerwall_battery_size"] = 10.0
    engine.config["solar"]["battery_charging_efficiency_curve"] = {"1000": 100, "5000": 100}
    days = engine.analysis_db["days"]
    for back in range(1, 13):
        date = (DAY - datetime.timedelta(days=back)).isoformat()
        days[date] = {"charged": 10.0, "discharged": 7.5, "soc_start": 50.0, "soc_end": 50.0, "final": True}
    # the battery level jumped: a loss of 80 % that day
    jumped = (DAY - datetime.timedelta(days=13)).isoformat()
    days[jumped] = {"charged": 10.0, "discharged": 2.0, "soc_start": 50.0, "soc_end": 50.0, "final": True}
    days[(DAY - datetime.timedelta(days=1)).isoformat()]["score"] = {"actual": 1.0, "no_battery": 3.0, "optimal": 0.0, "optimal_neutral": 0.0, "v": SCORE_VERSION}
    days[(DAY - datetime.timedelta(days=2)).isoformat()]["score"] = {"actual": 3.0, "no_battery": 3.0, "optimal": 0.0}

    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(0, 5)), 50.0), engine.publish_analysis)

    analysis = result.attributes["analysis"]
    assert analysis["loss"]["last_30"] == pytest.approx(0.25)
    month = next(row for row in analysis["months"] if row["month"] == jumped[:7])
    assert month["loss_outliers"] == 1
    # the score of an older hindsight model is shown marked, only the current one counts in the 30 days
    old, current = analysis["scores"]
    assert (old["date"], old.get("old"), current["date"], current.get("old")) == (
        (DAY - datetime.timedelta(days=2)).isoformat(), True, (DAY - datetime.timedelta(days=1)).isoformat(), None,
    )
    assert analysis["score_30"] == pytest.approx(2 / 3, abs=0.001)


def test_a_score_of_an_older_model_is_calculated_again_while_the_hours_are_kept() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    _run_day(engine)
    day = engine.analysis_db["days"][DAY.isoformat()]
    assert day["score"]["v"] == SCORE_VERSION
    day["score"] = {"actual": 9.0, "no_battery": 9.0, "optimal": 9.0}

    now = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(0, 59))
    snap = snapshot(now, _level(23))
    snap.buffers = _buffers()
    assert engine.run_job(snap, engine.hour_end, now.replace(minute=0)).error is None

    score = engine.analysis_db["days"][DAY.isoformat()]["score"]
    assert score["v"] == SCORE_VERSION
    assert score["optimal"] <= score["actual"] != 9.0


def test_a_score_of_an_older_model_is_kept_when_its_hours_are_of_an_older_version() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    _run_day(engine)
    old = {"actual": 7.0, "no_battery": 9.0, "optimal": 5.0, "v": 2}
    engine.analysis_db["days"][DAY.isoformat()]["score"] = dict(old)
    for key, row in engine.analysis_db["hours"].items():
        if key.startswith(DAY.isoformat()):
            row["sv"] = 2  # recorded by the older version: the day can not be scored again

    now = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(0, 59))
    snap = snapshot(now, _level(23))
    snap.buffers = _buffers()
    result = engine.run_job(snap, engine.hour_end, now.replace(minute=0))
    assert result.error is None

    day = engine.analysis_db["days"][DAY.isoformat()]
    assert day["score"] == old and "no_score" not in day
    row = next(row for row in result.attributes["analysis"]["scores"] if row["date"] == DAY.isoformat())
    assert row == {"date": DAY.isoformat(), "saved": 2.0, "possible": 4.0, "score": 0.5, "old": True}


# what a day cost without solar panels and battery, with the sun alone and as it was ----------------------------------------------


def _money_row(home, solar, charge, discharge, buy, sell, **extra) -> dict:
    return {"home": home, "solar": solar, "charge": charge, "discharge": discharge, "buy": buy, "sell": sell, "sv": SCORE_VERSION, **extra}


def test_a_day_costs_three_bills_without_solar_and_battery_with_the_sun_alone_and_as_it_was() -> None:
    rows = [
        _money_row(2.0, 3.0, 0.0, 0.0, 2.0, 1.0),  # 1 kWh surplus sold: the sun saves 4 (use) + 1 (sale)
        _money_row(1.0, 0.0, 0.0, 0.5, 3.0, 1.0),  # the battery gives half of the use: it saves 1.5
        _money_row(0.5, 0.0, 1.0, 0.0, 1.0, 0.5),  # a charge from the grid: costs 1.5 kWh x 1.0
    ]
    money = day_money(rows, lambda price: price, lambda price: price)
    assert money == {"n": 3, "of": 3, "bare": 4.0 + 3.0 + 0.5, "solar_only": -1.0 + 3.0 + 0.5, "actual": -1.0 + 1.5 + 1.5}
    saved_solar, saved_battery = money["bare"] - money["solar_only"], money["solar_only"] - money["actual"]
    assert saved_solar == pytest.approx(5.0)
    assert saved_battery == pytest.approx(1.5 - 1.0)  # the discharge saves 1.5, the charge costs 1.0 (cash, before wear)
    assert saved_solar + saved_battery == pytest.approx(money["bare"] - money["actual"])


def test_the_money_of_a_day_uses_what_a_bought_and_a_sold_kwh_are_worth() -> None:
    """buy_value() takes the refund off the published buy price, sell_value() is the fixed price less the published sell price."""
    rows = [_money_row(2.0, 3.0, 0.0, 0.0, 2.0, 1.0)]
    money = day_money(rows, lambda price: price - 0.5, lambda price: 4.0 - price)
    assert money["bare"] == pytest.approx(2.0 * 1.5)
    assert money["solar_only"] == pytest.approx(-1.0 * 3.0)  # 1 kWh sold at 4.0 - 1.0


def test_an_hour_with_differing_prices_is_money_interval_by_interval() -> None:
    slots = [
        {"h": 0.5, "home": 1.0, "solar": 0.0, "charge": 0.0, "discharge": 0.0, "buy": 1.0, "sell": 0.5},
        {"h": 0.5, "home": 1.0, "solar": 0.0, "charge": 0.0, "discharge": 0.0, "buy": 5.0, "sell": 0.5},
    ]
    row = _money_row(2.0, 0.0, 0.0, 0.0, 2.0, 0.5, slots=slots)  # the hour's own price would give 4.0
    assert day_money([row], lambda price: price, lambda price: price)["bare"] == pytest.approx(6.0)


@pytest.mark.parametrize(
    "change",
    [{"buy": None}, {"sell": None}, {"gap": True}, {"sv": SCORE_VERSION - 1}],
    ids=["no buy price", "no sell price", "a lost sensor", "recorded by an older model"],
)
def test_an_hour_without_a_real_price_or_a_sensor_is_left_out_never_counted_as_0(change: dict) -> None:
    rows = [_money_row(1.0, 0.0, 0.0, 0.0, 2.0, 1.0), {**_money_row(1.0, 0.0, 0.0, 0.0, 2.0, 1.0), **change}]
    money = day_money(rows, lambda price: price, lambda price: price)
    assert (money["n"], money["of"], money["bare"]) == (1, 2, 2.0)
    assert day_money(rows[1:], lambda price: price, lambda price: price) is None


def test_a_day_without_solar_panels_has_no_money() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    _run_day(engine)
    assert "money" not in engine.analysis_db["days"][DAY.isoformat()]
    month = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59)), 20.0), engine.publish_analysis).attributes["analysis"]["months"][-1]
    assert month["saved_total"] is None and month["saved_solar"] is None and month["bill_without_all"] is None
    assert month["savings_partial"] is None


def test_a_month_publishes_the_three_bills_and_what_the_sun_and_the_battery_saved() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    _run_day(engine)
    day = engine.analysis_db["days"][DAY.isoformat()]
    money = day["money"]
    assert (money["n"], money["of"]) == (24, 24)
    # every day of the month up to today has money (the day before is the one _run_day() made up to score the day)
    for number in range(1, DAY.day):
        engine.analysis_db["days"][DAY.replace(day=number).isoformat()] = _recorded_day(charged=1.0, money=dict(money))
    attributes = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59)), 20.0), engine.publish_analysis).attributes["analysis"]
    month = attributes["months"][-1]
    assert month["bill_without_all"] == pytest.approx(money["bare"] * DAY.day, abs=0.05)  # (the same day on every day of the month so far)
    assert month["saved_total"] == pytest.approx(month["saved_solar"] + month["saved_battery"], abs=0.02)
    assert month["saved_total"] == pytest.approx(month["bill_without_all"] - month["bill_actual"], abs=0.02)
    assert month["saved_solar"] == pytest.approx(0.0, abs=0.01)  # no sun in this setup
    assert month["saved_battery"] > 0.0  # the battery charges at night and discharges in the evening
    assert month["savings_partial"] is False
    assert attributes["total"]["saved_total"] == month["saved_total"]
    # a month before, estimated from its sums: every column is added up
    earlier = DAY.replace(day=1) - datetime.timedelta(days=1)
    engine.analysis_db["days"][earlier.isoformat()] = _recorded_day(charged=1.0, solar=6.0, solar_surplus=2.0)
    attributes = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59)), 20.0), engine.publish_analysis).attributes["analysis"]
    months = [row for row in attributes["months"] if row["saved_total"] is not None]
    assert len(months) == 2
    for key in ("bill_without_all", "bill_solar_only", "bill_actual", "saved_solar", "saved_battery", "saved_total"):
        assert attributes["total"][key] == pytest.approx(sum(row[key] for row in months), abs=0.001), key


def test_a_month_with_a_day_that_has_no_money_is_marked_as_a_part() -> None:
    """A day from the statistics (or recorded before the figures existed) adds nothing, and the month says so."""
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    _run_day(engine)
    engine.analysis_db["days"][(DAY - datetime.timedelta(days=1)).isoformat()] = _recorded_day(charged=1.0)
    month = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59)), 20.0), engine.publish_analysis).attributes["analysis"]["months"][-1]
    assert month["savings_partial"] is True
    assert month["saved_total"] is not None


def test_a_day_with_an_hour_that_was_never_recorded_is_partial() -> None:
    rows = [_money_row(1.0, 0.0, 0.0, 0.0, 2.0, 1.0) for _ in range(18)]  # a restart: 6 hours are missing
    money = day_money(rows, lambda price: price, lambda price: price, expected_hours=24)
    assert (money["n"], money["of"]) == (18, 24)
    assert day_money(rows, lambda price: price, lambda price: price, expected_hours=25)["of"] == 25  # the day the clocks go back


def test_energy_to_a_charger_on_its_own_meter_is_not_a_saving_of_the_sun_or_the_battery() -> None:
    """The house used 1 kWh and the sun gave 1 kWh: the house first. The car (not in the house meter) got the battery's 1 kWh, so
    the battery sold nothing and saved nothing; without the car the same discharge would have been sold."""
    row = _money_row(1.0, 1.0, 0.0, 1.0, 2.0, 1.0, own=2.0)
    money = day_money([row], lambda price: price, lambda price: price)
    assert money["bare"] == pytest.approx(2.0)
    assert money["solar_only"] == pytest.approx(0.0)  # the sun covered the house
    assert money["actual"] == pytest.approx(0.0)  # the battery went to the car
    plain = day_money([_money_row(1.0, 1.0, 0.0, 1.0, 2.0, 1.0)], lambda price: price, lambda price: price)
    assert plain["solar_only"] == pytest.approx(0.0) and plain["actual"] == pytest.approx(-1.0)  # sold at 1.0
    # a car that is fed before the house is not what happens: with a house that the sun does not cover, the house comes first
    short = day_money([_money_row(2.0, 1.0, 0.0, 0.0, 2.0, 1.0, own=1.0)], lambda price: price, lambda price: price)
    assert short["solar_only"] == pytest.approx(1.0 * 2.0)  # the sun covers half of the house, the car gets none of it


def test_a_month_with_a_day_that_was_never_recorded_is_marked_as_a_part() -> None:
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    _run_day(engine)
    money = engine.analysis_db["days"][DAY.isoformat()]["money"]
    for number in range(1, DAY.day):
        engine.analysis_db["days"][DAY.replace(day=number).isoformat()] = _recorded_day(charged=1.0, money=dict(money))
    del engine.analysis_db["days"][DAY.replace(day=1).isoformat()]  # HA was down all that day
    month = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59)), 20.0), engine.publish_analysis).attributes["analysis"]["months"][-1]
    assert month["savings_partial"] is True


def test_the_current_month_is_not_a_part_before_the_first_hour_of_today_is_recorded() -> None:
    """At 00:30 today has no figures yet: the days up to yesterday are all the month should have."""
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    _run_day(engine)
    money = engine.analysis_db["days"][DAY.isoformat()]["money"]
    for number in range(1, DAY.day):
        engine.analysis_db["days"][DAY.replace(day=number).isoformat()] = _recorded_day(charged=1.0, money=dict(money))
    del engine.analysis_db["days"][DAY.isoformat()]
    month = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(0, 30)), 20.0), engine.publish_analysis).attributes["analysis"]["months"][-1]
    assert month["savings_partial"] is False
    del engine.analysis_db["days"][(DAY - datetime.timedelta(days=1)).isoformat()]  # and a day missing before today still counts
    month = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(0, 30)), 20.0), engine.publish_analysis).attributes["analysis"]["months"][-1]
    assert month["savings_partial"] is True


def test_an_ignored_consumer_is_no_use_of_the_house_and_no_saving_of_the_sun_or_the_battery() -> None:
    """The meter has 2 kWh, 1 kWh of it a car the user ignores. The sun (1 kWh) covers the house, the car gets the battery."""
    row = _money_row(2.0, 1.0, 0.0, 0.5, 2.0, 1.0, ignored=1.0)
    money = day_money([row], lambda price: price, lambda price: price)
    assert money["bare"] == pytest.approx(1.0 * 2.0)  # the house itself: 1 kWh
    assert money["solar_only"] == pytest.approx(0.0)  # the sun covered it
    assert money["actual"] == pytest.approx(0.0)  # and the battery went to the car: no sale, no saving of the house
    # the sun covers the car and 1 kWh more: that part is the house's saving
    row = _money_row(2.0, 2.0, 0.0, 0.0, 2.0, 1.0, ignored=1.0)
    money = day_money([row], lambda price: price, lambda price: price)
    assert money["bare"] == pytest.approx(2.0) and money["solar_only"] == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("month", "today", "expected"),
    [
        ("2026-02", datetime.date(2026, 3, 5), 28), ("2028-02", datetime.date(2028, 3, 5), 29), ("2026-12", datetime.date(2027, 1, 3), 31),
        ("2026-10", datetime.date(2026, 10, 22), 21), ("2026-10", datetime.date(2026, 10, 1), 0), ("2026-11", datetime.date(2026, 10, 31), 0),
    ],
)
def test_the_days_a_month_should_have_money_for_end_at_yesterday(month: str, today: datetime.date, expected: int) -> None:
    from custom_components.battmind.engine.analysis.publishing import _calendar_days

    assert _calendar_days(month, today) == expected


def test_a_month_without_hours_recorded_with_prices_is_estimated_from_its_sums() -> None:
    """A month read from the statistics has no money: the use at the average buy price, the sun's own use at the same price (a
    minimum: no sales) and the battery's savings plus wear, marked as estimated."""
    engine = started_engine(datetime.datetime.combine(DAY, datetime.time(0, 5)), 20.0)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    engine.analysis_db["days"] = {(DAY - datetime.timedelta(days=1)).isoformat(): _recorded_day(charged=1.0, solar=6.0, solar_surplus=2.0, ignored=2.0)}
    attributes = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)), 20.0), engine.publish_analysis).attributes["analysis"]
    month = attributes["months"][-1]
    assert month["savings_estimated"] is True and month["avg_price"] == pytest.approx(1.5)
    assert month["bill_without_all"] == pytest.approx((12.0 - 2.0) * 1.5)  # (the use without the ignored consumers)
    assert month["saved_solar"] == pytest.approx((6.0 - 2.0) * 1.5)  # the production less the surplus: what the house itself used
    assert month["saved_battery"] == pytest.approx(0.0)  # (no discharge in the charging history of this month)
    assert month["saved_total"] == pytest.approx(month["saved_solar"] + month["saved_battery"], abs=0.02)
    assert month["bill_actual"] == pytest.approx(month["bill_without_all"] - month["saved_total"], abs=0.02)
    assert attributes["total"]["savings_estimated"] is True
    # without a solar production sensor nothing of it is estimated
    engine.config["solar"]["entity_ids"]["production_entity_id"] = ""
    month = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)), 20.0), engine.publish_analysis).attributes["analysis"]["months"][-1]
    assert month["savings_estimated"] is False and month["saved_total"] is None
