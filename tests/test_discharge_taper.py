"""The discharging power that falls at a low battery level (utils/discharge_taper.py): measurements, the EMA per band, the
judgement against the best band, the trend below the measured bands and the energy of an hour."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from custom_components.battmind.utils.discharge_taper import (
    DISCHARGE_MIN_SHARE,
    add_discharge_measurement,
    discharge_band_powers,
    discharge_bands,
    discharge_caps,
    discharge_energy_kwh,
)


def _db(powers: dict[int, list[float]], days: int = 3) -> dict:
    """Measurements in the middle of each band: every power on each of `days` days (W)."""
    database: dict = {}
    for band, values in powers.items():
        for day in range(days):
            for power in values:
                # a measurement of an hour at that power: ac_kwh = W / 1000
                add_discharge_measurement(database, band + 6, band + 4, power / 1000.0, 3600.0, 1000 + day)
    return database


def test_measurements_go_to_the_band_of_their_middle_level_and_bad_ones_are_dropped() -> None:
    database: dict = {}
    add_discharge_measurement(database, 26.0, 24.0, 1.5, 1800.0, 7)
    add_discharge_measurement(database, 26.0, 24.0, 0.0, 1800.0, 7)
    add_discharge_measurement(database, 26.0, 24.0, 1.0, 0.0, 7)
    add_discharge_measurement(database, float("nan"), 24.0, 1.0, 60.0, 7)
    assert database == {"discharging": {"20": [[3000, 7]]}}


def test_a_band_is_judged_after_enough_measurements_on_enough_days() -> None:
    assert not discharge_band_powers(_db({50: [3000.0, 3000.0, 3000.0]}, days=2))[50]["judged"]
    row = discharge_band_powers(_db({50: [3000.0, 3000.0]}, days=3))[50]
    assert row["judged"] and row["n"] == 6 and row["days"] == 3


def test_the_power_of_a_band_is_an_ema_of_one_robust_value_per_day() -> None:
    database: dict = {"discharging": {"20": []}}
    rows = database["discharging"]["20"]
    # day 1: 3000 W, plus one limited sale that day (500 W): the day's 90th percentile is near 3000, not the mean
    rows += [[3000, 1]] * 5 + [[500, 1]]
    rows += [[2000, 2]] * 3
    power = discharge_band_powers(database)[20]["power"]
    # the first day's value is its 90th percentile (3000: the limited sale does not pull it down), the second day moves it
    assert discharge_band_powers({"discharging": {"20": [[3000, 1]] * 5 + [[500, 1]]}})[20]["power"] == pytest.approx(3000.0)
    assert power == pytest.approx(0.3 * 2000 + 0.7 * 3000)


def test_a_lone_low_measurement_on_a_day_does_not_make_a_cap() -> None:
    """One sale that the house or the end of the sale held back is one measurement on its day: that is no day of the band,
    not on a later day and not on the first one (which would start the moving average); two weigh two thirds of a day."""
    database = _db({60: [5000.0, 5000.0], 20: [5000.0, 5000.0]})
    database["discharging"]["20"].append([600, 2000])  # a later day
    database["discharging"]["20"].insert(0, [600, 1])  # the first day
    row = discharge_band_powers(database)[20]
    assert row["power"] == pytest.approx(5000.0) and row["days"] == 3 and row["n"] == 8
    assert discharge_caps(database, 5.0) == ()
    database["discharging"]["20"] += [[600, 2001], [600, 2001]]
    assert discharge_band_powers(database)[20]["power"] == pytest.approx(0.2 * 600 + 0.8 * 5000)


def test_a_constant_limit_is_never_a_taper() -> None:
    """An export or inverter limit lowers every band alike: nothing is below 90 % of the best band."""
    assert discharge_caps(_db({band: [2500.0, 2500.0] for band in range(0, 100, 10)}), 5.0) == ()


def test_low_bands_that_are_clearly_slower_taper() -> None:
    database = _db({60: [5000.0, 5000.0], 40: [5000.0, 5000.0], 20: [3000.0, 3000.0], 10: [2000.0, 2000.0]})
    assert discharge_bands(database, 5.0) == [
        {"band": 0, "cap": pytest.approx(1.0, abs=0.01), "estimated": True},
        {"band": 10, "cap": 2.0, "estimated": False},
        {"band": 20, "cap": 3.0, "estimated": False},
    ]


def test_the_trend_estimates_only_below_the_lowest_measured_band_and_never_faster_than_the_band_above() -> None:
    database = _db({60: [5000.0, 5000.0], 30: [3500.0, 3500.0], 20: [3400.0, 3400.0]})
    bands = discharge_bands(database, 5.0)
    estimated = [row for row in bands if row["estimated"]]
    assert [row["band"] for row in estimated] == [0, 10]
    caps = {row["band"]: row["cap"] for row in bands}
    assert caps[10] <= caps[20] and caps[0] <= caps[10]
    assert all(row["cap"] >= DISCHARGE_MIN_SHARE * 5.0 for row in bands)


def test_no_estimate_from_a_single_tapering_band_or_when_the_lowest_band_is_fast() -> None:
    single = discharge_bands(_db({60: [5000.0, 5000.0], 20: [3000.0, 3000.0]}), 5.0)
    assert single == [{"band": 20, "cap": 3.0, "estimated": False}]
    fast_below = discharge_bands(_db({60: [5000.0, 5000.0], 40: [3000.0, 3000.0], 30: [3500.0, 3500.0], 20: [5000.0, 5000.0]}), 5.0)
    assert not any(row["estimated"] for row in fast_below)


def test_own_measurements_replace_the_estimate() -> None:
    base = {60: [5000.0, 5000.0], 30: [3500.0, 3500.0], 20: [3000.0, 3000.0]}
    estimated = {row["band"]: row for row in discharge_bands(_db(base), 5.0)}
    assert estimated[10]["estimated"]
    measured = {row["band"]: row for row in discharge_bands(_db({**base, 10: [2800.0, 2800.0]}), 5.0)}
    assert measured[10] == {"band": 10, "cap": 2.8, "estimated": False}


def test_nothing_is_learned_from_too_little() -> None:
    assert discharge_caps({}, 5.0) == ()
    assert discharge_caps(None, 5.0) == ()
    assert discharge_caps({"discharging": {"x": [[1, 2]], "20": [["bad"]]}}, 5.0) == ()
    assert discharge_caps(_db({20: [3000.0, 3000.0]}), 5.0) == ()  # one band: nothing to compare with


def test_the_energy_of_an_hour_walks_down_through_the_bands() -> None:
    # 10 kWh battery: 0.1 kWh per %; efficiency 1.0 for easy numbers
    assert discharge_energy_kwh((), 50.0, 1.0, 5.0, 0.1, 1.0) == 5.0
    assert discharge_energy_kwh((), 50.0, 0.5, 5.0, 0.1, 1.0) == 2.5
    caps = ((10, 1.0), (20, 2.0))
    # from 35 %: 0.5 kWh at full power (0.1 h), the 20-30 % band 1 kWh at 2 kW (0.5 h), then 0.4 h at 1 kW in the 10-20 % band
    assert discharge_energy_kwh(caps, 35.0, 1.0, 5.0, 0.1, 1.0) == pytest.approx(0.5 + 1.0 + 0.4)
    # the level reaches 0: no more energy than the battery has
    assert discharge_energy_kwh(caps, 15.0, 5.0, 5.0, 0.1, 1.0) == pytest.approx(1.5)
    # never above the configured power
    assert discharge_energy_kwh(((10, 9.0),), 15.0, 1.0, 5.0, 0.1, 1.0) <= 5.0


# --- the optimiser and the engine ---------------------------------------------------------------------------------

import datetime  # noqa: E402

from custom_components.battmind.const import build_config  # noqa: E402
from custom_components.battmind.engine import BattMindEngine  # noqa: E402
from custom_components.battmind.engine.optimizer import OptimizerConfig, OptimizerHour, discharge_taper_cuts, simulate, step_hour  # noqa: E402
from custom_components.battmind.utils.taper import band_of  # noqa: E402

from .test_engine import DAY, OPTIONS, TEXTS, TZ, _power_values_db, snapshot  # noqa: E402
from .test_planner_rules import realistic_snapshot, sales  # noqa: E402

# W the battery gives in each band when it is force discharged
TAPERING = {60: 5000.0, 50: 5000.0, 40: 5000.0, 30: 3500.0, 20: 2500.0, 10: 2000.0}


def _cfg(**kwargs) -> OptimizerConfig:
    return OptimizerConfig(battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=1.0, wear=0.0, **kwargs)


def test_a_sale_from_a_low_level_gives_less_than_the_discharge_power() -> None:
    hour = OptimizerHour(timestamp=datetime.datetime(2026, 10, 22, 19), buy=2.0, sell=1.5, consumption=0.0, solar=0.0)
    plain = step_hour(hour, 60.0, "force_discharge", _cfg())
    tapered = step_hour(hour, 60.0, "force_discharge", _cfg(discharge_taper=((10, 1.0), (20, 2.0), (30, 3.0))))
    assert plain[2] == pytest.approx(5.0)
    assert tapered[2] < plain[2]
    # high up nothing changes
    assert step_hour(hour, 100.0, "force_discharge", _cfg(discharge_taper=((10, 1.0),)))[2] == pytest.approx(5.0)
    # without a taper the step is what it was
    assert step_hour(hour, 30.0, "force_discharge", _cfg(discharge_taper=())) == step_hour(hour, 30.0, "force_discharge", _cfg())


def session(day: int, powers: dict[int, float], hour: int = 19) -> tuple[list, list, float, list[str]]:
    """A forced discharge from 70 to 10 %, 2 % every few minutes at the power of the band (positive = discharging), `day` days
    before DAY. Returns the rows, the time it ended and the plan check keys of the hours it ran in."""
    ts = datetime.datetime.combine(DAY - datetime.timedelta(days=day), datetime.time(hour), tzinfo=TZ).timestamp()
    first = ts
    flow, levels, level = [], [(ts, 70.0)], 70.0
    while level > 10.0:
        power = powers[band_of(level - 1e-9)]
        flow.append((ts, power))
        ts += 0.2 * 3600.0 / (power / 1000.0)  # 2 % of 10 kWh = 0.2 kWh at that power
        level -= 2.0
        levels.append((ts, level))
    flow.append((ts, 0.0))
    keys = sorted({datetime.datetime.fromtimestamp(t, TZ).strftime("%Y-%m-%dT%H") for t in (first, ts - 1.0)})
    keys = sorted({datetime.datetime.fromtimestamp(first + step * 600.0, TZ).strftime("%Y-%m-%dT%H") for step in range(int((ts - first) // 600) + 1)} | set(keys))
    return flow, levels, ts, keys


def started(options: dict | None = None) -> BattMindEngine:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    engine = BattMindEngine(build_config({**OPTIONS, **(options or {}), "powerwall_battery_size": 10.0}), "test", TEXTS)
    assert engine.run_job(snapshot(now, 50.0), engine.startup, {"power_values": _power_values_db()}).error is None
    return engine


def measured(engine: BattMindEngine, days: int, powers: dict[int, float], action: str = "force_discharge") -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    snap = snapshot(now, 50.0)
    for day in range(1, days + 1):
        flow, levels, end, keys = session(day, powers)
        for key in keys:
            engine.analysis_db.setdefault("plan_check", {})[key] = {"a": action, "ok": True if action != "discharge_allowed" else None}
        assert engine.run_job(snap, engine._taper_measure, flow, levels, flow[0][0], end + 60.0).error is None


def test_proven_sale_hours_teach_where_the_battery_tapers() -> None:
    engine = started()
    measured(engine, 4, TAPERING)
    powers = discharge_band_powers(engine.analysis_db["taper"])
    assert powers[50]["power"] == pytest.approx(5000.0, rel=0.05) and powers[20]["power"] == pytest.approx(2500.0, rel=0.05)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(10, 30)), 50.0)
    caps = dict(engine.run_job(snap, engine.discharge_taper).value)
    assert caps[20] == pytest.approx(2.5, rel=0.05) and caps[30] == pytest.approx(3.5, rel=0.05) and 50 not in caps
    assert engine.run_job(snap, engine.discharge_rate_kwh, 100.0).value == pytest.approx(5.0)  # 100 -> 50 % is the hour
    assert engine.run_job(snap, engine.discharge_rate_kwh, 25.0).value < 3.0
    # the charging taper learns nothing from it
    assert "charging" not in engine.analysis_db["taper"]


def test_normal_hours_teach_nothing() -> None:
    """In a normal hour the battery gives what the house uses: no taper is learned from it."""
    engine = started()
    measured(engine, 4, TAPERING, action="discharge_allowed")
    assert "discharging" not in engine.analysis_db.get("taper", {})


def test_the_switch_the_hash_and_the_replay() -> None:
    engine = started()
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    snap = snapshot(now, 50.0)
    before = engine.run_job(snap, engine.plan_inputs_hash).value
    measured(engine, 4, TAPERING)
    assert engine.run_job(snap, engine.plan_inputs_hash).value != before
    assert engine.run_job(snapshot(now, 50.0, {"learn_discharge_taper": False}), engine.discharge_taper).value == ()
    assert engine.analysis_db["taper"]["discharging"]  # the learning goes on
    assert engine.run_job(snap, lambda: engine.optimizer_config(5.0, 5.0, 0.95).discharge_taper).value
    # a replay engine (what-if) has empty databases: no taper
    replay = started()
    assert replay.run_job(snap, lambda: replay.optimizer_config(5.0, 5.0, 0.95).discharge_taper).value == ()


def test_a_sale_paired_with_its_own_charge_is_sized_on_the_level_that_charge_gives() -> None:
    """Buy to sell: the sale starts higher than the plan's level by what its own charge adds (charge_rules.py passes it as
    added_level). An empty battery that is charged to sell again sells at the power of the level it is charged to, not at
    the slowest band's."""
    engine = started()
    measured(engine, 4, TAPERING)
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    snap = snapshot(now, 12.0)

    def rate(added: float) -> float:
        return engine.run_job(snap, engine.discharge_rate_at, engine.plan, now.replace(minute=0), now, engine.max_kwh_discharging, added).value

    assert rate(0.0) == pytest.approx(engine.run_job(snap, engine.discharge_rate_kwh, 12.0).value)
    assert rate(30.0) == pytest.approx(engine.run_job(snap, engine.discharge_rate_kwh, 42.0).value)
    assert rate(30.0) > rate(0.0)


def test_a_sale_period_is_sized_on_what_the_battery_gives_in_that_period() -> None:
    """Buy to sell sizes one sell period on what the battery gives in that period from its level, not on the hour walked
    down through the bands and divided by the periods: from 28 % a quarter stays in the 2.5 kW band (about 0.625 kWh),
    while a whole hour from 28 % runs into the 2 kW band below 20 %. Without a taper it is the discharge power's share of
    the hour, as before."""
    engine = started()
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    later = now.replace(hour=12, minute=0)
    snap = snapshot(now, 15.0)

    def period(added: float, hours: float) -> float:
        return engine.run_job(snap, engine.discharge_rate_at, {}, now.replace(minute=0), later, engine.max_kwh_discharging, added, hours).value

    assert period(13.0, 0.25) == abs(engine.max_kwh_discharging) / 4  # no taper measured
    measured(engine, 4, TAPERING)
    snap = snapshot(now, 15.0 + 13.0)  # the hour going on starts at the level now: 15 % plus what the paired charge adds

    def at_level_now(hours: float) -> float:
        return engine.run_job(snap, engine.discharge_rate_at, {}, now.replace(minute=0), now, engine.max_kwh_discharging, 0.0, hours).value

    quarter, hour = at_level_now(0.25), at_level_now(1.0)
    assert quarter == pytest.approx(0.625, abs=0.03)  # about 2.5 kW for a quarter
    assert quarter > hour / 4 + 0.05  # the hour divided by four was the size before


def test_the_cut_of_the_current_hour_is_the_taper_s_share_not_the_time_that_has_passed() -> None:
    """Half the current hour is left and the rules' sale was sized for a whole hour: the share is what the taper takes from
    the same half hour, so a sale is not cut for the time that has passed."""
    caps = ((10, 1.0), (20, 2.0), (30, 3.0), (40, 3.0))
    hours = [
        OptimizerHour(timestamp=datetime.datetime(2026, 10, 22, 19), buy=2.0, sell=1.5, consumption=0.0, solar=0.0, fraction=0.5),
        OptimizerHour(timestamp=datetime.datetime(2026, 10, 22, 20), buy=2.0, sell=1.5, consumption=0.0, solar=0.0),
    ]
    cfg = _cfg(discharge_taper=caps)
    actions, limits = ["force_discharge", "force_discharge"], [3.5, 1.0]
    result = simulate(hours, 45.0, cfg, actions, 0.0, limits)
    cuts = discharge_taper_cuts(hours, 45.0, cfg, actions, limits, result)
    tapered: dict = {}
    full: dict = {}
    step_hour(hours[0], 45.0, "force_discharge", cfg, 3.5, tapered)
    step_hour(hours[0], 45.0, "force_discharge", _cfg(), 3.5, full)
    assert full["sold"] == pytest.approx(2.5)  # half an hour at 5 kW
    assert tapered["sold"] == pytest.approx(1.5)  # half an hour at 3 kW
    assert cuts[0] == (pytest.approx(1.5), pytest.approx(0.6), pytest.approx(1.5))


def test_buy_to_sell_from_an_empty_battery_still_sells_in_the_dearest_hour() -> None:
    """The rule buy to sell from a battery at its minimum level, 15 minute prices: with the taper the dearest hour still sells.
    Each sell period is sized on what the battery gives in that period from the level its own charge gives; the cut pass
    then holds the hour's periods to what the battery gives in the hour walked down through the bands, a little under half
    of what the hour sells without the taper here (0.47; the house takes its share of the slower rate too). Sized on the
    level before its own charge (the slowest band) or on the whole hour divided by four, a period came out under min. kWh
    for export and the hour sold nothing."""
    from .test_engine import OPTIONS, _power_values_db
    from .test_planner_rules import OFF

    from custom_components.battmind.const import build_config
    from custom_components.battmind.engine import BattMindEngine

    now = datetime.datetime.combine(DAY, datetime.time(0, 30))

    def bought_to_sell(taper: bool) -> dict:
        options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "powerwall_battery_size": 10.0}
        engine = BattMindEngine(build_config(options), "test", TEXTS)
        assert engine.run_job(realistic_snapshot(now, 10.0, quarters=True), engine.startup, {"power_values": _power_values_db()}).error is None
        if taper:
            measured(engine, 4, TAPERING)
        # only buy to sell: the other charging rules would fill the battery before the evening and leave the sale nothing to buy
        settings = {**OFF, "grid_charge_to_sell": True, "optimizer_control": False, "most_expensive_planner": False, "most_profit": False}
        assert engine.run_job(realistic_snapshot(now, 10.0, settings, quarters=True), engine.charge_if_needed, True).error is None
        title = "Sælger strøm købt billigt"  # (the Danish texts of the tests)
        result: dict = {}
        for timestamp, sale in sales(engine).items():
            if sale["title"] == title:
                result[timestamp.replace(minute=0)] = result.get(timestamp.replace(minute=0), 0.0) + float(sale["kwh"])
        return result

    plain = bought_to_sell(False)
    tapered = bought_to_sell(True)
    dearest = max(plain, key=plain.get)
    assert tapered.get(dearest, 0.0) >= 0.4 * plain[dearest], (dearest, plain, tapered)


@pytest.mark.parametrize("quarters", [False, True], ids=["hourly", "quarters"])
def test_buy_to_sell_records_each_sale_with_the_charge_bought_for_it(quarters: bool) -> None:
    """The rule buy to sell remembers, per sale, the charge it bought for it (rule_paired_charges): the cut pass cuts that
    charge with the sale. Each entry is the sale in the plan and the charge session in charge_hours themselves (the cut
    pass checks them by identity), and the kWh bought for the sale are no more than the session holds."""
    from .test_planner_rules import OFF

    now = datetime.datetime.combine(DAY, datetime.time(0, 30))
    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "powerwall_battery_size": 10.0}
    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(realistic_snapshot(now, 10.0, quarters=quarters), engine.startup, {"power_values": _power_values_db()}).error is None
    settings = {**OFF, "grid_charge_to_sell": True, "optimizer_control": False, "most_expensive_planner": False, "most_profit": False}
    assert engine.run_job(realistic_snapshot(now, 10.0, settings, quarters=quarters), engine.charge_if_needed, True).error is None
    paired = engine.rule_paired_charges
    assert paired, "the scenario buys to sell"
    planned_sales = {timestamp: sale for day in engine.plan if isinstance(day, int) for timestamp, sale in engine.plan[day]["force_discharge_timestamps"].items()}
    for sell_timestamp, (buy_timestamp, charged, sale, session) in paired.items():
        assert buy_timestamp < sell_timestamp
        assert sale is planned_sales[sell_timestamp]
        assert session is engine.charge_hours[buy_timestamp]
        assert 0.0 < charged <= session["kWh"] + 1e-6
        assert sale["kwh"] <= charged + 1e-6  # what is sold is what was bought, less the loss


@pytest.mark.parametrize(("controls", "quarters"), [(True, False), (False, False), (False, True)], ids=["optimiser", "rules", "rules-quarters"])
def test_no_planned_sale_period_is_more_than_the_battery_gives_at_its_level(controls: bool, quarters: bool) -> None:
    """The evening with a low battery: with the taper, no sale period asks more than its share of what the battery gives
    in that band; without measurements the plan is exactly what it was.

    Two parts are guards: they also pass without the fix they keep (this evening does not reach those cases), and the unit
    tests prove the fixes. The optimiser's count of sell periods per hour (the walked rate decides it) and the
    rules-quarters case (no sell period over its share of the hour) are kept so a change that breaks them shows here too."""
    now = datetime.datetime.combine(DAY, datetime.time(16, 30))
    settings = {"optimizer_control": controls}
    plain = started()
    assert plain.run_job(realistic_snapshot(now, 45.0, settings, quarters=quarters), plain.charge_if_needed, True).error is None
    engine = started()
    measured(engine, 4, TAPERING)
    off = started()
    measured(off, 4, TAPERING)
    assert off.run_job(realistic_snapshot(now, 45.0, {**settings, "learn_discharge_taper": False}, quarters=quarters), off.charge_if_needed, True).error is None
    assert sales(off) == sales(plain)
    snap = realistic_snapshot(now, 45.0, settings, quarters=quarters)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert sales(engine) != sales(plain)  # the taper changes the plan
    hours = engine.optimizer_shadow["hours"]
    level_min = engine.config["solar"]["powerwall_battery_level_min"]
    if not controls:  # the rules' sales were cut, and their reasons say so
        assert engine.rule_discharge_taper
        texts = Path(__file__).parents[1] / "custom_components" / "battmind" / "texts"
        endings = [
            json.loads(path.read_text(encoding="utf-8"))["ui"]["reason"]["discharge_taper_limited"].split("{kwh}")[1]
            for path in texts.glob("*.json")
        ]
        cut = [sale for sale in sales(engine).values() if any(ending in sale["reason"] for ending in endings)]
        assert cut
    start_levels = {str(later["hour"]): earlier.get("battery_level" if controls else "rules_battery_level") for earlier, later in zip(hours, hours[1:])}
    checked = 0
    end_levels = {str(row["hour"]): row.get("battery_level" if controls else "rules_battery_level") for row in hours}
    for timestamp, sale in sales(engine).items():
        periods = engine.price_provider.sell_periods_in_hour(timestamp)
        level = start_levels.get(str(timestamp.replace(minute=0).isoformat())) or start_levels.get(str(timestamp.replace(minute=0)))
        end_level = end_levels.get(str(timestamp.replace(minute=0)))
        if level is None or (not controls and end_level is not None and end_level <= level_min + 0.05):
            # a rules' hour that ends at the minimum level: the energy is the limit, not the taper. A rule may have sized such
            # a sale on an older level forecast (the same without the taper; the battery stops at the minimum level)
            continue
        rate = engine.run_job(snap, engine.discharge_rate_kwh, level).value
        # the rules size a sale on the level forecast of when they planned it; the cut pass (apply_discharge_taper_to_rules)
        # cuts the sale hours to what the battery gives on the walked level, like the optimiser plans them
        slack = 0.01
        assert float(sale["kwh"]) <= rate / periods + slack, (timestamp, sale["kwh"], rate)
        checked += 1
    assert checked  # not only hours at the minimum level
    if controls:  # a sale takes no more of the hour's sell periods than the rate from the level the hour starts at needs
        by_hour: dict = {}
        for timestamp, sale in sales(engine).items():
            by_hour.setdefault(timestamp.replace(minute=0), []).append(float(sale["kwh"]))
        for hour, sold in by_hour.items():
            level = start_levels.get(str(hour))
            if level is None:
                continue
            periods = engine.price_provider.sell_periods_in_hour(hour)
            period_kwh = engine.run_job(snap, engine.discharge_rate_kwh, level).value / periods
            assert len(sold) == min(periods, max(1, math.ceil(sum(sold) / period_kwh - 0.01))), (hour, sold, level)


def test_the_rules_cut_pass_scales_the_periods_still_to_come_and_drops_a_sale_with_nothing_left() -> None:
    """apply_discharge_taper_to_rules on a hand-made plan: an hour's sale periods still to come are scaled by the share the
    battery gives (the reason says so), an ended period of the current hour is left alone, what is left must still meet the
    min. kWh per sale, a later hour's periods are capped at their share of the hour, and an hour with nothing left to sell
    only supplies the house."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.support import FutureSupport

    hour = datetime.datetime(2026, 10, 22, 19, 0)
    later = hour + datetime.timedelta(hours=1)

    def sale(kwh: float, profit: float | None = None, title: str = "Sale") -> dict:
        return {"kwh": kwh, "profit": kwh * 2.0 if profit is None else profit, "title": title,
                "reason": "<details><summary>Sale</summary>why</details>"}

    sales_ = {
        hour: sale(1.0),  # ended: the current sell period is 19:30
        hour.replace(minute=30): sale(1.0),
        hour.replace(minute=45): sale(1.0),
        later: sale(0.5),
    }
    plan = {0: {"force_discharge_timestamps": sales_, "discharge_timestamps": []}}
    ctx = SimpleNamespace(
        charging_plan=plan, current_hour=hour, current_sell_price_timestamp=hour.replace(minute=30),
        r=lambda key, **values: f"[{key} {values['kwh']}]" if values else f"[{key}]",
    )

    def planner(cuts: dict, min_sell_kwh: float = 0.0, min_total_profit: float = 0.0) -> SimpleNamespace:
        return SimpleNamespace(
            rule_discharge_taper=cuts, number=lambda key: {"min_sell_kwh": min_sell_kwh}[key],
            get_min_total_profit=lambda: min_total_profit, price_provider=SimpleNamespace(sell_periods_in_hour=lambda ts: 4),
        )

    def reset(entries: dict) -> None:
        plan[0]["force_discharge_timestamps"] = entries
        plan[0]["discharge_timestamps"] = []

    assert FutureSupport.apply_discharge_taper_to_rules(planner({hour: (9.9, 0.75, 99.0), later: (0.0, 0.0, 0.0)}), ctx) is True
    assert sales_[hour]["kwh"] == 1.0 and "discharge_taper_limited" not in sales_[hour]["reason"]
    for minute in (30, 45):
        entry = sales_[hour.replace(minute=minute)]
        assert entry["kwh"] == 0.75 and entry["profit"] == pytest.approx(1.5)
        assert entry["reason"].endswith("<br>[discharge_taper_limited 0.75]</details>")
    assert later not in sales_ and plan[0]["discharge_timestamps"] == [later]
    # the battery gives all of it: unchanged
    assert FutureSupport.apply_discharge_taper_to_rules(planner({hour: (9.9, 1.0, 99.0)}), ctx) is False
    # what is left of a sale must still meet min. kWh per sale (per sell period, as when it was planned: 0.25 kWh); min.
    # total profit is not checked again (the profit per kWh is the same)
    reset({hour.replace(minute=30): sale(1.0), hour.replace(minute=45): sale(0.4)})
    assert FutureSupport.apply_discharge_taper_to_rules(planner({hour: (9.9, 0.5, 99.0)}, min_sell_kwh=1.0, min_total_profit=5.0), ctx) is True
    assert list(plan[0]["force_discharge_timestamps"]) == [hour.replace(minute=30)] and plan[0]["discharge_timestamps"] == []
    # nothing left in the hour: it only supplies the house
    assert FutureSupport.apply_discharge_taper_to_rules(planner({hour: (9.9, 0.2, 99.0)}, min_sell_kwh=1.0), ctx) is True
    assert plan[0]["force_discharge_timestamps"] == {} and plan[0]["discharge_timestamps"] == [hour]
    # a later hour is cut to the kWh the battery gives (a rule may have sized it for more than even the plain battery gives
    # at its level); the current hour above by the share, as its periods may have been sized for more of the hour
    reset({later: sale(2.0)})
    assert FutureSupport.apply_discharge_taper_to_rules(planner({later: (1.5, 0.9, 99.0)}), ctx) is True
    assert plan[0]["force_discharge_timestamps"][later]["kwh"] == 1.5
    # and no sell period of a later hour sells more than its share of what the battery gives in the hour: a sale in one
    # quarter fits in the hour, but not in its quarter
    reset({later.replace(minute=15): sale(0.73)})
    assert FutureSupport.apply_discharge_taper_to_rules(planner({later: (0.73, 1.0, 1.0)}), ctx) is True
    entry = plan[0]["force_discharge_timestamps"][later.replace(minute=15)]
    assert entry["kwh"] == 0.25 and entry["profit"] == pytest.approx(0.5)


# the dashboard card -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("published", ["with", "without"])
async def test_the_taper_table_renders_strictly_with_caps_in_both_directions(hass, published: str) -> None:
    """The markdown card renders in strict mode: a key a cap does not have (charging caps are never estimated) or an
    analysis sensor from before the tapers were published must not break it."""
    import yaml
    from homeassistant.helpers.template import Template

    from custom_components.battmind.const import default_options
    from custom_components.battmind.management.dashboard_build import render_dashboard

    dashboard = yaml.safe_load(render_dashboard(build_config({**default_options(), "language": "en"}), "mine"))
    cards = [card for view in dashboard["views"] for part in view.get("sections", []) for card in part.get("cards", [])]
    cards += [inner for card in list(cards) for inner in card.get("cards", [])]
    (card,) = [card["content"] for card in cards if "bands(e.get('taper'))" in card.get("content", "")]
    curves = {
        "taper": {"enabled": True, "bands": [{"band": 50, "power": 3000, "judged": True}, {"band": 90, "power": 1200, "judged": False}],
                  "caps": [{"band": 90, "power": 1200}]},
        "discharge_taper": {"enabled": True, "bands": [{"band": 20, "power": 2000, "judged": True}],
                            "caps": [{"band": 10, "power": 1500, "estimated": True}, {"band": 20, "power": 2000, "estimated": False}]},
    }
    hass.states.async_set("sensor.mine_analysis", "0", {"efficiency_curves": curves if published == "with" else {}})
    shown = Template(card, hass).async_render(parse_result=False, strict=True)
    rows = [[cell.strip() for cell in line.split("|")[1:-1]] for line in shown.splitlines() if line.startswith("| **")]
    if published == "with":
        assert rows == [["**Charging**", "2 (1 judged)", "1"], ["**Discharging**", "1 (1 judged)", "2 (1 estimated)"]], shown
    else:
        assert rows == [["**Charging**", "0 (0 judged)", "0"], ["**Discharging**", "0 (0 judged)", "0"]], shown


def test_an_unknown_level_never_promises_the_full_discharge_power() -> None:
    """discharge_rate_kwh without a level: the slowest band, like discharge_rate_at (it gave the full discharge power)."""
    engine = started()
    measured(engine, 4, TAPERING)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(10, 30)), 50.0)
    slowest = min(cap for _band, cap in engine.run_job(snap, engine.discharge_taper).value)
    assert engine.run_job(snap, engine.discharge_rate_kwh, None).value == pytest.approx(slowest)
    assert slowest < abs(engine.max_kwh_discharging)


def test_the_cut_pass_cuts_the_charge_bought_for_a_sale_with_the_sale() -> None:
    """Buy to sell sizes its sale as if its own charge filled a whole slot; where the battery gives less, the cut pass cuts
    the sale, and now the charge bought for it too, by what is no longer sold (at the loss of a round trip): no kWh are
    bought only to be held. Another rule's share of the same charge session stays; a sale that is dropped takes its whole
    charge with it, and a session left under 0.1 kWh goes."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.support import FutureSupport

    hour = datetime.datetime(2026, 10, 22, 19, 0)
    buy = datetime.datetime(2026, 10, 22, 3, 0)
    efficiency = 0.9

    class Planner(FutureSupport):
        pass

    def setup(sale_kwh: float, charged: float, other: float = 0.0, min_sell_kwh: float = 0.0, min_total_profit: float = 0.0):
        planner = Planner.__new__(Planner)
        planner.get_min_total_profit = lambda: min_total_profit
        sale = {"kwh": sale_kwh, "profit": sale_kwh, "title": "Sale", "reason": "<details><summary>Sale</summary>why</details>"}
        session = {"kWh": round(charged + other, 2), "Cost": round((charged + other) * 0.5, 2), "battery_level": round((charged + other) * 9.0, 2), "Price": 0.5,
                   "reason": "<details><summary>Buy</summary>why</details>"}
        plan = {0: {"force_discharge_timestamps": {hour: sale}, "discharge_timestamps": [], "charging_sessions": {buy: session}, "total_cost": session["Cost"]}}
        ctx = SimpleNamespace(
            charging_plan=plan, current_hour=datetime.datetime(2026, 10, 22, 0, 0), current_sell_price_timestamp=datetime.datetime(2026, 10, 22, 0, 0),
            charge_hours={buy: session}, efficiency=efficiency, totals=[session["Cost"], session["kWh"]],
            r=lambda key, **values: f"[{key}]",
        )
        planner.config = build_config(OPTIONS)
        planner.number = lambda key: {"min_sell_kwh": min_sell_kwh}[key]
        planner.price_provider = SimpleNamespace(sell_periods_in_hour=lambda ts: 1)
        planner.rule_paired_charges = {hour: (buy, charged, sale, session)}
        return planner, ctx, plan, session

    # the sale is cut from 1.62 to 0.81 kWh: 0.81 / 0.9**2 = 1.0 kWh less is bought (of the 2.0 bought for it)
    planner, ctx, plan, session = setup(1.62, 2.0)
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert plan[0]["force_discharge_timestamps"][hour]["kwh"] == 0.81
    assert session["kWh"] == pytest.approx(1.0) and session["Cost"] == pytest.approx(0.5) and session["battery_level"] == pytest.approx(9.0)
    assert session["reason"].endswith("<br>[paired_charge_cut]</details>")  # the charge's reason says so
    assert ctx.totals == [pytest.approx(0.5), pytest.approx(1.0)] and plan[0]["total_cost"] == pytest.approx(0.5)
    # another rule's 1.5 kWh in the same session stay when the sale is dropped (under min. kWh per sale)
    planner, ctx, plan, session = setup(1.62, 2.0, other=1.5, min_sell_kwh=1.0)
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert plan[0]["force_discharge_timestamps"] == {} and session["kWh"] == pytest.approx(1.5)
    # nothing else in the session: it goes
    planner, ctx, plan, session = setup(1.62, 2.0, min_sell_kwh=1.0)
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert buy not in ctx.charge_hours and buy not in plan[0]["charging_sessions"] and ctx.totals == [0.0, 0.0]
    # a sale another rule put there later (not the one the charge was bought for) leaves the charge alone
    planner, ctx, plan, session = setup(1.62, 2.0)
    plan[0]["force_discharge_timestamps"][hour] = {**plan[0]["force_discharge_timestamps"][hour]}
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert session["kWh"] == pytest.approx(2.0)
    # a storm charge put in the place of the session (apply_storm_to_rules runs first) is left alone
    planner, ctx, plan, session = setup(1.62, 2.0)
    storm = ctx.charge_hours[buy] = {"kWh": 5.0, "Cost": 2.5, "battery_level": 45.0, "Price": 0.5}
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert storm["kWh"] == 5.0 and ctx.totals == [pytest.approx(1.0), pytest.approx(2.0)]
    # the charge taper cut the session first (5.0 -> 3.0 kWh): the part bought for the sale is 1.2 kWh now, and only
    # that goes with the dropped sale (another rule's 1.8 kWh stay)
    planner, ctx, plan, session = setup(1.62, 2.0, other=3.0, min_sell_kwh=1.0)
    planner.rule_taper = {buy: 3.0}
    assert planner.apply_taper_to_rules(ctx) is True and session["kWh"] == pytest.approx(3.0)
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert session["kWh"] == pytest.approx(1.8)
    # min. total profit is checked again after the cut (user decision, buy to sell only): the sale earned 1.62 and keeps
    # 0.81 of it, under 1.0, so it is dropped and its whole charge with it; with 0.5 it stays
    planner, ctx, plan, session = setup(1.62, 2.0, min_total_profit=1.0)
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert plan[0]["force_discharge_timestamps"] == {} and buy not in ctx.charge_hours and ctx.totals == [0.0, 0.0]
    planner, ctx, plan, session = setup(1.62, 2.0, min_total_profit=0.5)
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert plan[0]["force_discharge_timestamps"][hour]["kwh"] == 0.81 and session["kWh"] == pytest.approx(1.0)
    # another rule's sale keeps the old decision: after a cut only min. kWh per sale is checked
    planner, ctx, plan, session = setup(1.62, 2.0, min_total_profit=1.0)
    plan[0]["force_discharge_timestamps"][hour] = {**plan[0]["force_discharge_timestamps"][hour]}
    planner.rule_discharge_taper = {hour: (0.81, 0.5, 9.9)}
    assert planner.apply_discharge_taper_to_rules(ctx) is True
    assert plan[0]["force_discharge_timestamps"][hour]["kwh"] == 0.81
