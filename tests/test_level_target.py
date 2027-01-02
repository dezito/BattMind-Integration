"""Battery level target (switch level_target): the whole plan has the level in time, the battery really follows it, the overview says
what to expect and what it costs extra, and with the switch off nothing changes. The optimiser itself: test_level_target_optimizer.py."""
from __future__ import annotations

import datetime
import json
from dataclasses import replace
from unittest.mock import patch

import pytest
import yaml
from homeassistant.core import HomeAssistant

from custom_components.battmind.const import DOMAIN, build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine import level_target as level_target_module
from custom_components.battmind.engine.level_target import parse_clock, target_time
from custom_components.battmind.engine.optimizer import GRID_CHARGE_SWITCHES, OptimizerConfig, OptimizerHour, optimize_with_rules
from custom_components.battmind.engine.whatif.replay import ReplayInputs

from .conftest import PREFIX, async_join_workers
from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, _power_values_db
from .planner_helpers import planned, realistic_snapshot
from .test_storm_plan import ENTITY, _rules_with_old_energy, meteoalarm

NOW = datetime.datetime.combine(DAY, datetime.time(18, 30))
TOMORROW = DAY + datetime.timedelta(days=1)
SELL_OPTIONS = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell"}


def target(level: float = 80, clock: str = "06:50", **settings) -> dict:
    return {"level_target": True, "level_target_percent": level, "level_target_time": clock, **settings}


def engine_at(now=NOW, level: float = 30.0, options: dict | None = None, **kwargs) -> BattMindEngine:
    engine = BattMindEngine(build_config({**SELL_OPTIONS, **(options or {})}), "test", TEXTS)
    assert engine.run_job(realistic_snapshot(now, level, **kwargs), engine.startup, {"power_values": _power_values_db()}).error is None
    return engine


def plan(settings: dict | None = None, now=NOW, level: float = 30.0, options: dict | None = None, snap=None, engine=None, **kwargs):
    engine = engine or engine_at(now, level, options, **kwargs)
    result = engine.run_job(snap or realistic_snapshot(now, level, settings, **kwargs), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()]
    return engine, result


def flat(ts: datetime.datetime) -> float:
    """Nearly the same price all day: nothing pays to charge for, so the battery is just used."""
    return 1.0 + ts.hour / 1000


def summary(result) -> dict:
    return result.attributes["powerwall_action"]["level_target"]


def overview(engine: BattMindEngine) -> str:
    return engine.last_overview


def at(clock: str, day: datetime.date = TOMORROW) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time.fromisoformat(clock))


def sessions(engine: BattMindEngine, rule: str | None = None) -> dict:
    return {
        ts: session for ts, session in engine.charge_hours.items()
        if isinstance(ts, datetime.datetime) and (rule is None or session.get(rule))
    }


def level_after(engine: BattMindEngine, hour: int, day: int = 1) -> float:
    return sum(engine.plan[day]["battery_level_flow"][hour])


# --------------------------------------------------------------------------- #
# The time
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("value", ["", "unknown", None, "25:00", "7", "12:61", 7])
def test_a_time_that_is_none_is_none(value) -> None:
    assert parse_clock(value) is None


def test_a_time_is_read_with_and_without_seconds() -> None:
    assert parse_clock("06:50") == parse_clock("06:50:00") == parse_clock(datetime.time(6, 50, 12)) == datetime.time(6, 50)


def test_a_time_on_the_hour_is_the_end_of_the_hour_before() -> None:
    result = target_time(DAY, datetime.time(7), TZ)
    assert (result.hour, result.share) == (at("06:00", DAY), 1.0)
    assert target_time(DAY, datetime.time(0), TZ).hour == at("23:00", DAY - datetime.timedelta(days=1))
    inside = target_time(DAY, datetime.time(6, 45), TZ)
    assert (inside.hour, inside.share) == (at("06:00", DAY), 0.75)


SPRING = datetime.date(2027, 3, 28)  # 02:00-03:00 does not exist
AUTUMN = datetime.date(2026, 10, 25)  # 02:00-03:00 happens twice


@pytest.mark.parametrize("clock", ["02:00", "02:30", "03:00"])
def test_a_time_in_the_missing_hour_is_due_when_the_hour_would_begin(clock: str) -> None:
    result = target_time(SPRING, datetime.time.fromisoformat(clock), TZ)
    assert (result.hour, result.share) == (at("01:00", SPRING), 1.0)
    assert result.moment == datetime.datetime(2027, 3, 28, 1, 0, tzinfo=datetime.timezone.utc).timestamp()


def test_a_time_in_the_repeated_hour_is_the_first_one() -> None:
    result = target_time(AUTUMN, datetime.time(2, 30), TZ)
    assert result.moment == datetime.datetime(2026, 10, 25, 0, 30, tzinfo=datetime.timezone.utc).timestamp()
    # on the hour after the repeated one: both have passed by then
    assert target_time(AUTUMN, datetime.time(3), TZ).moment == datetime.datetime(2026, 10, 25, 2, 0, tzinfo=datetime.timezone.utc).timestamp()


def _status(now: datetime.datetime, settings: dict) -> dict:
    engine = engine_at(now)
    result = engine.run_job(realistic_snapshot(now, 30.0, settings), engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine.level_target_plan


def test_the_second_of_the_repeated_hours_does_not_wait_for_a_time_that_has_passed() -> None:
    first = _status(datetime.datetime(2026, 10, 25, 2, 10), target(clock="02:30"))
    assert first["targets"][0].at == at("02:30", AUTUMN)
    second = _status(datetime.datetime(2026, 10, 25, 2, 10, fold=1), target(clock="02:30"))
    assert second["targets"][0].at == at("02:30", AUTUMN + datetime.timedelta(days=1))


def test_a_time_that_has_passed_today_is_planned_for_tomorrow() -> None:
    before = _status(datetime.datetime.combine(DAY, datetime.time(6, 40)), target())
    assert before["targets"][0].at == at("06:50", DAY)
    after = _status(datetime.datetime.combine(DAY, datetime.time(6, 50)), target())
    assert after["targets"][0].at == at("06:50", TOMORROW)


@pytest.mark.parametrize("day", [SPRING, AUTUMN])
@pytest.mark.parametrize("clock", ["02:30", "06:50"])
@pytest.mark.parametrize("control", [True, False])
def test_the_level_is_there_on_the_days_the_clock_changes(day: datetime.date, clock: str, control: bool) -> None:
    now = datetime.datetime.combine(day - datetime.timedelta(days=1), datetime.time(18, 30))
    engine, result = plan(target(70, clock, optimizer_control=control), now=now, level=20.0)
    first = summary(result)["targets"][0]
    assert first["at"] == at(clock, day) and first["reached"] is True and first["expected_percent"] >= 69.9


# --------------------------------------------------------------------------- #
# The plan
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("quarters", [False, True])
@pytest.mark.parametrize("clock", ["06:50", "07:00", "05:20"])
@pytest.mark.parametrize("control", [True, False])
def test_the_level_is_reached_before_the_time_every_day(quarters: bool, clock: str, control: bool) -> None:
    without, _ = plan({"optimizer_control": control}, quarters=quarters, price_fn=flat)
    hour = target_time(TOMORROW, datetime.time.fromisoformat(clock), TZ).hour.hour
    assert level_after(without, hour) < 80.0  # the plan without it is not that high
    # from half past midnight the plan has the time on two days with a real price: today and tomorrow
    now = datetime.datetime.combine(DAY, datetime.time(0, 30))
    engine, result = plan(target(85, clock, optimizer_control=control), now=now, quarters=quarters, price_fn=flat)
    info = summary(result)
    assert [item["at"] for item in info["targets"]] == [at(clock, DAY), at(clock)]
    assert all(item["reached"] and item["expected_percent"] >= 84.9 for item in info["targets"]), info
    # the plan the battery runs says the same: the level at the end of the hour before, and what its sessions give until the time
    size, efficiency = engine.battery_size_used()[0], engine.battery_efficiency()
    for day in (0, 1):
        if clock == "07:00":
            assert level_after(engine, hour, day) >= 84.4
            continue
        until, start = at(clock, DAY + datetime.timedelta(days=day)), at(f"{hour:02d}:00", DAY + datetime.timedelta(days=day))
        length = 0.25 if quarters else 1.0
        charged = sum(
            min(session["kWh"], engine.max_kwh_charging * min((until - ts).total_seconds() / 3600.0, length))
            for ts, session in sessions(engine).items() if start <= ts < until
        )
        assert level_after(engine, hour - 1, day) + charged * efficiency / size * 100.0 >= 84.4
    assert sessions(engine, "level_target")


def test_it_is_charged_in_the_cheapest_hours_before_the_time() -> None:
    def price(ts):
        return 0.5 if ts.hour in (2, 3) else 1.5 if ts.hour in (17, 18, 19, 20) else 1.0 + ts.hour / 1000

    engine, _ = plan(target(90, "06:50"), price_fn=price)
    assert {ts.hour for ts in sessions(engine) if ts.date() == TOMORROW and ts.hour < 7} <= {2, 3}


def test_a_quarter_after_the_time_is_never_used_for_the_level() -> None:
    """06:20 with 15 minute prices where 06:30 and 06:45 are the cheapest of an hour that is dearer than the ones after it: it
    charges only what the target needs, and that goes before the time, not in the cheapest quarters."""
    snap = realistic_snapshot(at("05:30"), 60.0, target(80, "06:20"), quarters=True)
    for entity in ("sensor.price", "sensor.sell"):
        for rows in snap.price_data["attributes"][entity].values():
            for row in rows if isinstance(rows, list) else ():
                ts = datetime.datetime.fromisoformat(row["hour"])
                row["price"] = {0: 1.6, 15: 1.5, 30: 1.3, 45: 1.2}[ts.minute] if ts.hour == 6 else 3.5 if ts.hour < 6 else 0.3
    engine = BattMindEngine(build_config(SELL_OPTIONS), "test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None  # (it keeps the prices it knows)
    engine, result = plan(snap=snap, engine=engine)
    assert engine.charge_periods_in_hour(at("06:00")) == 4
    assert summary(result)["targets"][0]["reached"] is True
    size, efficiency = engine.battery_size_used()[0], engine.battery_efficiency()
    before = sum(session["kWh"] for ts, session in sessions(engine).items() if ts < at("06:15"))
    before += sum(session["kWh"] for ts, session in sessions(engine).items() if ts == at("06:15"))
    assert 60.0 + before * efficiency / size * 100.0 >= 79.0
    # after the time only what is left of the quarter the time is in
    assert sum(session["kWh"] for ts, session in sessions(engine).items() if at("06:30") <= ts < at("07:00")) < 0.1


def _quarter_plan(level: float, clock: str, prices: dict, control: bool, later: float = 3.5, sun: float = 0.0, **settings) -> tuple:
    """Planned at 06:00 for the day, with 15 minute prices: `prices` for the quarters of 06, 3.5 after it (so the rules fill the
    battery at 06)."""
    snap = realistic_snapshot(at("06:00"), level, target(80, clock, optimizer_control=control, **settings), quarters=True)
    for entity in ("sensor.price", "sensor.sell"):
        for rows in snap.price_data["attributes"][entity].values():
            for row in rows if isinstance(rows, list) else ():
                ts = datetime.datetime.fromisoformat(row["hour"])
                row["price"] = prices[ts.minute] if ts.hour == 6 else later
                row["price"] -= 0.9 if entity == "sensor.sell" else 0.0
    engine = BattMindEngine(build_config({**SELL_OPTIONS, "days_to_predict": 1}), "test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None
    if sun:
        engine.solar_prediction_db = {day: {"total": [0.0] * 6 + [sun] + [0.0] * 17, "total_sell": [0.5] * 24} for day in range(9)}
    return plan(snap=snap, engine=engine)


def _level_at(engine: BattMindEngine, level: float, until: datetime.datetime) -> float:
    """The level the sessions of the plan give at a time in the hour (each runs from the start of its quarter at the full rate)."""
    size, efficiency = engine.battery_size_used()[0], engine.battery_efficiency()
    charged = sum(
        min(session["kWh"], engine.max_kwh_charging * min((until - ts).total_seconds() / 3600.0, 0.25))
        for ts, session in sessions(engine).items() if at("06:00") <= ts < until
    )
    return level + charged * efficiency / size * 100.0


@pytest.mark.parametrize("control", [False, True])
def test_a_rule_that_charges_in_the_quarters_after_the_time_is_moved_before_it(control: bool) -> None:
    """70 % at 06:00, 80 % wanted at 06:20, and the cheapest quarters are 06:30 and 06:45. Counted per hour the rule's charge gives
    more than 80 %, but the battery would have 70 % at 06:20 with nobody told."""
    engine, result = _quarter_plan(70.0, "06:20", {0: 1.6, 15: 1.5, 30: 1.1, 45: 1.0}, control)
    assert summary(result)["targets"][0]["reached"] is True
    assert _level_at(engine, 70.0, at("06:20")) >= 79.4
    assert summary(result)["targets"][0]["expected_percent"] == pytest.approx(_level_at(engine, 70.0, at("06:20")), abs=0.3)
    assert summary(result)["extra_cost"] > 0.2 and summary(result)["met_without"] is False  # what the dearer quarters cost
    assert "Planen når niveauet af sig selv" not in overview(engine)
    # only what the target needs is moved, the rest stays in the cheapest quarters
    after = sum(session["kWh"] for ts, session in sessions(engine).items() if at("06:30") <= ts < at("07:00"))
    assert after >= 0.5


@pytest.mark.parametrize("control", [False, True])
def test_a_level_that_is_there_already_leaves_the_charge_in_the_cheapest_quarters(control: bool) -> None:
    engine, result = _quarter_plan(81.0, "06:20", {0: 1.6, 15: 1.5, 30: 1.1, 45: 1.0}, control)
    charged = {ts for ts in sessions(engine) if at("06:00") <= ts < at("07:00")}
    assert charged and charged <= {at("06:30"), at("06:45")}
    assert summary(result)["targets"][0]["reached"] is True and at("06:00") not in engine.level_target_plan["split"]
    # the level that is shown is the one at 06:20, not the one after the charge
    assert summary(result)["targets"][0]["expected_percent"] == pytest.approx(81.0, abs=0.2)


@pytest.mark.parametrize("control", [False, True])
def test_the_sun_before_the_time_leaves_the_charge_in_the_cheapest_quarters(control: bool) -> None:
    """79 % at 06:00 and the sun of the hour gives the rest of the 80 % before 06:20: nothing is moved to the dearer quarters."""
    engine, result = _quarter_plan(79.0, "06:20", {0: 1.6, 15: 1.5, 30: 1.1, 45: 1.0}, control, sun=1.5)
    assert engine.solar_surplus_in_hour(engine.plan, at("06:00"), at("06:00")) / 3 * engine.battery_efficiency() > 0.1  # 1 % is 0.1 kWh
    charged = {ts for ts in sessions(engine) if at("06:00") <= ts < at("07:00")}
    assert charged and charged <= {at("06:30"), at("06:45")}
    assert summary(result)["targets"][0]["reached"] is True and summary(result)["extra_cost"] == 0.0


SHAPE = {0: 1.6, 15: 1.5, 30: 1.1, 45: 1.0}  # 1.3 on average


def _hour_cost(engine: BattMindEngine, prices: dict) -> float:
    return sum(session["kWh"] * prices[ts.minute] for ts, session in sessions(engine).items() if at("06:00") <= ts < at("07:00"))


@pytest.mark.parametrize("control", [False, True])
def test_the_extra_cost_of_a_new_charge_is_what_its_quarters_cost(control: bool) -> None:
    """Every hour costs 1.30, so nothing is charged without the target. The plans are made of whole hours, so the plan is the same
    with quarters that differ inside the hour: what it costs more then is what the quarters it charges in cost more than 1.30 each
    (not what they cost more than the cheapest quarters, which nobody would have charged in)."""
    off = {} if control else dict.fromkeys(GRID_CHARGE_SWITCHES, False)  # (the rules charge by the quarter: never without the target)
    even, result = _quarter_plan(70.0, "06:20", dict.fromkeys(SHAPE, 1.3), control, later=1.3, **off)
    base = summary(result)["extra_cost"]
    engine, result = _quarter_plan(70.0, "06:20", SHAPE, control, later=1.3, **off)
    kwh = _hour_cost(engine, dict.fromkeys(SHAPE, 1.0))
    assert kwh > 0.9 and kwh == pytest.approx(_hour_cost(even, dict.fromkeys(SHAPE, 1.0)), abs=0.011)
    dearer = _hour_cost(engine, SHAPE) - kwh * 1.3
    assert dearer > 0.2 * kwh and summary(result)["met_without"] is False
    assert summary(result)["extra_cost"] == pytest.approx(base + dearer, abs=0.03)


@pytest.mark.parametrize("control", [False, True])
def test_the_extra_cost_of_a_charge_that_is_moved_is_the_difference_of_the_quarters(control: bool) -> None:
    """3.50 after the hour: it is charged full in it without the target too. The same kWh in the cheapest quarters is the plan it is
    measured against."""
    engine, result = _quarter_plan(70.0, "06:20", SHAPE, control)
    free, _ = _quarter_plan(70.0, "06:20", SHAPE, control, level_target=False)
    kwh = _hour_cost(engine, dict.fromkeys(SHAPE, 1.0))
    assert kwh == pytest.approx(_hour_cost(free, dict.fromkeys(SHAPE, 1.0)), abs=0.03)
    assert summary(result)["extra_cost"] == pytest.approx(_hour_cost(engine, SHAPE) - _hour_cost(free, SHAPE), abs=0.03)
    assert summary(result)["extra_cost"] > 0.2


@pytest.mark.parametrize("quarters", [False, True])
@pytest.mark.parametrize(("control", "power"), [(True, 1.0), (False, 1.0), (True, 0.5)])
def test_the_battery_really_is_at_the_level_when_the_actions_are_run(quarters: bool, control: bool, power: float) -> None:
    """Every action BattMind publishes in a night is run on a battery. power 0.5: the main fuse lets the battery take only half of
    its charge power, which the plan can't know. It is made again from the level the battery really has, so the rest is charged in
    the next cheapest hours, when there are any left before the time (see the test after this one)."""
    level, _ = run_the_night(quarters, control, power)
    assert level >= 79.4  # (the sensor shows whole percents)


@pytest.mark.parametrize("quarters", [False, True])
def test_a_held_back_charge_in_the_last_hours_is_short_and_says_so(quarters: bool) -> None:
    """The known limit (docs/rules/charging.md): the rules charge in the last cheap hours, so when the main fuse halves the power
    there is no time left to catch up. From when the plan sees it, the battery charges all the time and the plan says it isn't reached."""
    level, steps = run_the_night(quarters, control=False, power=0.5)
    assert level < 79.4
    first = next(index for index, (_, _, shown) in enumerate(steps) if shown["reached"] is False)
    assert steps[first][0] > at("05:00")  # nothing to see before the fuse holds the charging back
    assert all(action == "grid_charging" and shown["reached"] is False for _, action, shown in steps[first:])
    assert steps[-1][2]["expected_percent"] < 80


def run_the_night(quarters: bool, control: bool, power: float) -> tuple[float, list]:
    """21:00 to 06:50 in steps of 10 minutes, with whole percents on the sensor: (the level at the end, [(time, action, target)])."""
    steps, shown = [], None
    now, level = datetime.datetime.combine(DAY, datetime.time(21, 0)), 25.0
    engine = engine_at(now, level, {"cron_interval": 10}, quarters=quarters)
    size, efficiency = engine.battery_size_used()[0], engine.battery_efficiency()
    settings = target(80, "06:50", optimizer_control=control)
    while now < at("06:50"):
        result = engine.run_job(realistic_snapshot(now, round(level), settings, quarters=quarters), engine.charge_if_needed, False)
        assert result.error is None, result.error
        action = result.states["powerwall_action"]
        if "level_target" in result.attributes.get("powerwall_action", {}):  # (published only when the plan was made again)
            shown = summary(result)["targets"][0]
        steps.append((now, action, shown))
        house = (1.5 if 17 <= now.hour <= 21 else 0.6) / 6
        if action == "grid_charging":
            level += power * engine.max_kwh_charging / 6 * efficiency / size * 100.0
        elif action == "force_discharge":
            level -= abs(engine.max_kwh_discharging) / 6 / efficiency / size * 100.0
        elif action == "discharge_allowed":
            level -= house / efficiency / size * 100.0
        level = min(max(level, 5.0), 100.0)
        now += datetime.timedelta(minutes=10)
    return level, steps


def test_enough_sun_before_the_time_buys_nothing_for_it() -> None:
    surplus = [0.0] * 9 + [6.0] * 6 + [0.0] * 9
    engine, result = planned(8, 40, target(80, "16:00"), solar=surplus, days=1)
    assert summary(result)["targets"][0]["reached"] is True
    assert not sessions(engine, "level_target")


def test_a_target_and_a_full_charge_on_the_same_day_keep_their_own_time() -> None:
    settings = target(60, "06:50", full_charge_recommended=7)
    engine = engine_at()
    engine.analysis_db["full_charge"] = {"last": datetime.datetime.combine(DAY, datetime.time(), tzinfo=TZ) - datetime.timedelta(days=7, hours=2)}
    engine, result = plan(settings, engine=engine)
    assert engine.full_charge_plan is not None and engine.full_charge_plan["deadline"] == at("23:00")
    assert summary(result)["targets"][0]["reached"] is True
    assert engine.full_charge_plan["optimal_reached"] is not None and engine.full_charge_plan["optimal_dropped"] is None


@pytest.mark.parametrize("control", [True, False])
def test_a_sale_the_sun_and_a_full_charge_with_a_target(control: bool) -> None:
    """A dear evening (sold), a cheap night (bought back for 06:50), sun in the day, and a full charge due by the end of it."""
    def price(ts):
        return 8.0 if ts.date() == DAY and ts.hour in (19, 20) else 0.3 if ts.hour < 6 else 1.5

    engine = engine_at(level=95.0, price_fn=price)
    engine.solar_prediction_db = {day: {"total": [0.0] * 9 + [2.0] * 5 + [0.0] * 10, "total_sell": [0.5] * 24} for day in range(9)}
    engine.analysis_db["full_charge"] = {"last": datetime.datetime.combine(DAY, datetime.time(), tzinfo=TZ) - datetime.timedelta(days=7, hours=2)}
    settings = target(70, "06:50", optimizer_control=control, full_charge_recommended=7)
    engine, result = plan(settings, level=95.0, engine=engine, price_fn=price)
    assert {ts.hour for ts in engine.plan[0]["force_discharge_timestamps"]} & {19, 20}
    assert level_after(engine, 21, 0) < 70.0
    assert any(engine.solar_surplus_in_hour(engine.plan, NOW.replace(minute=0), at(f"{hour:02d}:00")) > 0.0 for hour in range(9, 14))
    assert summary(result)["targets"][0]["reached"] is True
    assert level_after(engine, 6) >= 69.0
    assert engine.full_charge_plan is not None and engine.full_charge_plan["deadline"].date() == TOMORROW
    assert max(level_after(engine, hour) for hour in range(7, 24)) >= 98.5


def test_a_charge_the_target_counts_on_is_not_cut_with_its_sale() -> None:
    """Buy to sell bought 3 kWh for a sale that the battery can only give a part of. The target after the charge has 1 % to spare
    (0.1 kWh in the battery): only that may go, and the level that is shown follows."""
    engine, result = plan(target(80, "06:50", optimizer_control=False), price_fn=flat)
    buy, sale_at = at("03:00"), at("19:00")

    def job(level: float) -> tuple[float, float]:
        from types import SimpleNamespace

        session, sale = {"kWh": 3.0, "Cost": 3.0, "battery_level": 28.0, "Price": 1.0}, {"kwh": 2.0, "profit": 1.0}
        ctx = SimpleNamespace(
            charging_plan={1: {"charging_sessions": {buy: session}, "total_cost": 3.0}}, charge_hours={buy: session}, totals=[3.0, 3.0],
            current_hour=NOW.replace(minute=0), efficiency=0.9, kwh_to_percentage=lambda kwh: kwh * 10.0, r=lambda key, **values: key,
        )
        engine.level_target_plan["outcome"] = {**engine.level_target_plan["outcome"], "levels": {at("06:50"): level}}
        engine.rule_paired_charges = {sale_at: (buy, 3.0, sale, session)}
        engine._cut_paired_charge(ctx, sale_at, sale, 2.0, 0.0)
        return session["kWh"], engine.level_target_plan["outcome"]["levels"][at("06:50")]

    snap = realistic_snapshot(NOW, 30.0, target(80, "06:50", optimizer_control=False), price_fn=flat)
    kept, shown = engine.run_job(snap, job, 81.0).value
    assert kept == pytest.approx(3.0 - 0.1 / 0.9, abs=0.011) and shown == pytest.approx(80.0, abs=0.05)
    assert engine.run_job(snap, job, 79.0).value == (3.0, 79.0)  # nothing to spare
    kept, shown = engine.run_job(snap, job, 100.0).value
    assert kept == pytest.approx(3.0 - 20.0 / 9.0, abs=0.02) and shown >= 80.0


@pytest.mark.parametrize(("bought_at", "kept", "shown"), [("06:45", 2.9, 80.0), ("06:55", 0.8, 81.0)])
def test_a_charge_after_the_time_in_its_hour_is_nothing_the_target_needs(bought_at: str, kept: float, shown: float) -> None:
    """The time is 06:50 with 1 % to spare. A charge that begins before it may lose 0.1 kWh in the battery; one that begins after it
    is cut by all of 2.0 / 0.9^2 kWh (up to the 2.2 bought for the sale), and the level at the time stays what it was."""
    engine, _ = plan(target(80, "06:50", optimizer_control=False), price_fn=flat)
    buy, sale_at = at(bought_at), at("19:00")

    def job() -> tuple[float, float]:
        from types import SimpleNamespace

        session, sale = {"kWh": 3.0, "Cost": 3.0, "battery_level": 28.0, "Price": 1.0}, {"kwh": 2.0, "profit": 1.0}
        ctx = SimpleNamespace(
            charging_plan={1: {"charging_sessions": {buy: session}, "total_cost": 3.0}}, charge_hours={buy: session}, totals=[3.0, 3.0],
            current_hour=NOW.replace(minute=0), efficiency=0.9, kwh_to_percentage=lambda kwh: kwh * 10.0, r=lambda key, **values: key,
        )
        engine.level_target_plan["outcome"] = {**engine.level_target_plan["outcome"], "levels": {at("06:50"): 81.0}}
        engine.rule_paired_charges = {sale_at: (buy, 2.2, sale, session)}
        engine._cut_paired_charge(ctx, sale_at, sale, 2.0, 0.0)
        return session["kWh"], engine.level_target_plan["outcome"]["levels"][at("06:50")]

    snap = realistic_snapshot(NOW, 30.0, target(80, "06:50", optimizer_control=False), price_fn=flat)
    result = engine.run_job(snap, job).value
    assert result == (pytest.approx(kept, abs=0.02), pytest.approx(shown, abs=0.05))


def test_a_rest_of_a_cut_charge_stays_when_the_target_needs_it() -> None:
    """A rest under 0.1 kWh of a charge is dropped, but not when the target counts on it; the level that is shown follows what went."""
    engine, _ = plan(target(80, "06:50", optimizer_control=False), price_fn=flat)
    buy, sale_at = at("03:00"), at("19:00")

    def job(level: float) -> tuple[float, float]:
        from types import SimpleNamespace

        session, sale = {"kWh": 1.0, "Cost": 1.0, "battery_level": 9.0, "Price": 1.0}, {"kwh": 0.76, "profit": 1.0}
        ctx = SimpleNamespace(
            charging_plan={1: {"charging_sessions": {buy: session}, "total_cost": 1.0}}, charge_hours={buy: session}, totals=[1.0, 1.0],
            current_hour=NOW.replace(minute=0), efficiency=0.9, kwh_to_percentage=lambda kwh: kwh * 10.0, r=lambda key, **values: key,
        )
        engine.level_target_plan["outcome"] = {**engine.level_target_plan["outcome"], "levels": {at("06:50"): level}}
        engine.rule_paired_charges = {sale_at: (buy, 0.94, sale, session)}
        engine._cut_paired_charge(ctx, sale_at, sale, 0.76, 0.0)  # 0.94 kWh bought for it: 0.06 kWh of another rule are left
        return ctx.charge_hours.get(buy, {"kWh": 0.0})["kWh"], engine.level_target_plan["outcome"]["levels"][at("06:50")]

    snap = realistic_snapshot(NOW, 30.0, target(80, "06:50", optimizer_control=False), price_fn=flat)
    # 88.5 %: 8.5 % to spare are 0.944 kWh, the cut and no more
    kept, shown = engine.run_job(snap, job, 88.5).value
    assert kept == pytest.approx(0.06, abs=0.011) and shown == pytest.approx(80.0, abs=0.11)
    # 95 %: the rest is not needed and goes too: 1 kWh is 9 %
    assert engine.run_job(snap, job, 95.0).value == (0.0, 86.0)


def test_old_energy_the_storm_lets_go_is_counted_by_the_target() -> None:
    """15:30, 95 %, the storm holds the hours up to 18:00. In 16 it does not need to, and the max. age rule uses the battery there:
    the level of the target counts that use, and the target holds the hour itself when it needs the energy."""
    engine, run = _rules_with_old_energy(95.0, 15, target(60, "19:00"), days=1)
    assert at("16:00", DAY) in engine.plan[0]["force_powerwall_max_hours_old_discharge_timestamps"]
    assert at("16:00", DAY) not in engine.plan[0]["blocked_discharge_timestamps"]
    shown = engine.level_target_plan["outcome"]["levels"][at("19:00", DAY)]
    rows = {row["hour"]: row["rules_battery_level"] for row in engine.optimizer_shadow["hours"]}
    assert 86.0 < rows[at("16:00", DAY)] < 91.0 and rows[at("16:00", DAY)] == pytest.approx(level_after(engine, 16, 0), abs=0.1)
    assert shown == pytest.approx(level_after(engine, 18, 0), abs=0.1) and shown == rows[at("18:00", DAY)]
    engine, run = _rules_with_old_energy(95.0, 15, target(85, "19:00"), days=1)
    assert at("16:00", DAY) not in engine.plan[0]["force_powerwall_max_hours_old_discharge_timestamps"]
    assert at("16:00", DAY) in engine.plan[0]["blocked_discharge_timestamps"]
    assert engine.level_target_plan["outcome"]["levels"][at("19:00", DAY)] >= 85.0
    with patch.object(BattMindEngine, "cheap_grid_charge_hours", lambda self, **kwargs: None):  # the hour comes before a new plan
        assert run(at("16:05", DAY), False).states["powerwall_action"] == "force_solar_only_charging"


def test_a_failure_in_the_target_never_takes_the_storm_level_with_it() -> None:
    off = dict.fromkeys(("cheapest_hour_fill_planner", "cheapest_hour_fill_up", "most_expensive_planner", "needed_before_max_level_planner",
                         "negative_price_planner", "grid_charge_to_sell"), False)  # nothing but the storm charges
    snap = realistic_snapshot(NOW, 10.0, target(70, "06:50", optimizer_control=False, **off))
    snap.storm_alert = {"entity_id": ENTITY, "state": "on", "attributes": meteoalarm(at("02:00"), at("15:00"), tz=snap.tz)}
    for name in ("level_target_rules", "level_target_hours"):
        with patch.object(BattMindEngine, name, side_effect=RuntimeError("boom")):
            engine, result = plan(snap=snap, level=10.0, options={"storm_warning_entity_id": ENTITY})
        assert engine.rule_storm and sessions(engine, "storm_warning"), name
        assert result.attributes["storm_warning"]["short_percent"] == 0.0 and engine.optimizer_shadow is not None
        assert summary(result)["extra_cost"] is None


def test_a_storm_and_a_target_are_both_kept() -> None:
    snap = realistic_snapshot(NOW, 30.0, target(70, "06:50"))
    snap.storm_alert = {"entity_id": ENTITY, "state": "on", "attributes": meteoalarm(at("02:00"), at("05:00"), tz=snap.tz)}
    engine, result = plan(snap=snap, options={"storm_warning_entity_id": ENTITY})
    assert result.attributes["storm_warning"]["short_percent"] == 0.0
    assert summary(result)["targets"][0]["reached"] is True


@pytest.mark.parametrize("control", [True, False])
def test_a_level_that_cannot_be_reached_is_planned_as_high_as_possible_and_said(control: bool) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(6, 20))
    engine, result = plan(target(95, "06:50", optimizer_control=control), now=now, level=20.0)
    first = summary(result)["targets"][0]
    assert first["at"] == at("06:50", DAY) and first["reached"] is False
    size, efficiency = engine.battery_size_used()[0], engine.battery_efficiency()
    assert first["expected_percent"] == pytest.approx(20.0 + engine.max_kwh_charging / 2 * efficiency / size * 100.0, abs=1.0)
    assert f"95 % kan ikke nås til {DAY:%d/%m} 06:50" in overview(engine) and f"ca. {first['expected_percent']:g} %" in overview(engine)
    assert result.states["powerwall_action"] == "grid_charging"


def test_a_battery_that_cannot_charge_from_the_grid_keeps_its_energy() -> None:
    options = {"unsupported_actions": ["grid_charging"]}

    def price(ts):  # dear until the time, cheap after it: the energy is best used in the night
        return 3.0 if ts.replace(tzinfo=None) < at("07:00") else 1.0

    without, _ = plan({}, level=70.0, options=options, price_fn=price)
    assert level_after(without, 5) < 50.0
    engine, result = plan(target(70, "06:50"), level=70.0, options=options, price_fn=price)
    assert not sessions(engine)
    assert summary(result)["targets"][0]["expected_percent"] >= 69.0 and summary(result)["extra_cost"] > 0.0


def test_a_lower_charge_power_starts_earlier() -> None:
    """A small charge power (as with a main fuse limit in the configuration) needs more hours, and gets them."""
    options = {"powerwall_charging_power_limit": 1000}
    engine, result = plan(target(90, "06:50"), options=options)
    first = summary(result)["targets"][0]
    assert engine.max_kwh_charging == 1.0
    hours = [ts for ts in sessions(engine) if ts < at("06:50")]
    assert len(hours) >= 8 and first["expected_percent"] > 30.0


@pytest.mark.parametrize("control", [True, False])
def test_the_battery_is_sold_from_before_the_time_when_it_pays(control: bool) -> None:
    """A dear evening before a cheap night: sold in the evening, bought back before 06:50."""
    def price(ts):
        return 8.0 if ts.hour in (19, 20) else 0.3 if ts.hour < 6 else 1.0

    engine, result = plan(target(80, "06:50", optimizer_control=control), level=95.0, price_fn=price)
    sold = [ts for ts in engine.plan[0]["force_discharge_timestamps"]]
    assert {ts.hour for ts in sold} <= {19, 20} and sold
    assert summary(result)["targets"][0]["reached"] is True


def test_the_hour_going_on_is_not_sold_under_what_the_level_needs() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(6, 10))
    engine, _ = plan(target(80, "06:50"), now=now, level=85.0)
    assert engine.run_job(realistic_snapshot(now, 85.0, target(80, "06:50")), engine.level_target_floor_now).value == 80.0
    later = datetime.datetime.combine(DAY, datetime.time(6, 55))
    engine.run_job(realistic_snapshot(later, 85.0, target(80, "06:50")), engine.charge_if_needed, False)
    assert engine.run_job(realistic_snapshot(later, 85.0, target(80, "06:50")), engine.level_target_floor_now).value == 0.0


def test_the_plan_is_made_again_when_the_time_has_passed() -> None:
    engine = engine_at()
    def key(clock: str, settings: dict) -> str:
        return engine.run_job(realistic_snapshot(at(clock, DAY), 50.0, settings), engine.plan_inputs_hash).value

    assert key("06:45", target()) != key("06:50", target())
    assert key("06:45", target()) == key("06:49", target())


# --------------------------------------------------------------------------- #
# Prices
# --------------------------------------------------------------------------- #


def test_a_day_without_real_prices_waits_and_says_so() -> None:
    snap = realistic_snapshot(NOW, 30.0, target())
    for entity in ("sensor.price", "sensor.sell"):
        attributes = snap.price_data["attributes"][entity]
        attributes["raw_tomorrow"], attributes["tomorrow_valid"] = [], False
    engine = BattMindEngine(build_config(SELL_OPTIONS), "test", TEXTS)  # one that never saw the prices of tomorrow
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None
    engine, result = plan(snap=snap, engine=engine)
    info = summary(result)
    assert info["targets"] == [] and info["waiting_for_prices"] == at("06:50") and info["extra_cost"] is None
    assert f"{TOMORROW:%d/%m} 06:50 har ikke en rigtig elpris endnu" in overview(engine)
    assert not sessions(engine, "level_target")


def test_a_price_that_is_only_a_forecast_does_not_count() -> None:
    _, result = plan(target())
    # today and tomorrow have prices, the days after are a forecast
    assert [item["at"].date() for item in summary(result)["targets"]] == [TOMORROW]
    assert summary(result)["waiting_for_prices"] == at("06:50", TOMORROW + datetime.timedelta(days=1))


# --------------------------------------------------------------------------- #
# Levels that change nothing, or are limited
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("settings", "reason", "text"),
    [
        (target(5), "minimum", "ikke over batteriets laveste niveau"),
        (target(80, "unknown"), "no_time", "tidspunktet mangler"),
    ],
)
def test_a_target_that_changes_nothing_says_why(settings: dict, reason: str, text: str) -> None:
    off = {key: value for key, value in settings.items() if key != "level_target"}
    without, _ = plan(off)
    engine, result = plan(settings)
    assert summary(result)["no_effect"] == reason and text in overview(engine)
    assert engine.charge_hours == without.charge_hours
    assert engine.optimizer_shadow["hours"] == without.optimizer_shadow["hours"]


@pytest.mark.parametrize("control", [True, False])
def test_a_target_below_the_reserve_for_the_house_still_counts(control: bool) -> None:
    """The reserve only holds sales back: the house can use the battery below it, so the level is not there by itself."""
    settings = {"usage_reserve": 60.0, "optimizer_control": control}
    without, _ = plan(settings, level=40.0, price_fn=flat)
    assert level_after(without, 5) < 45.0
    _, result = plan(target(50, "06:50", **settings), level=40.0, price_fn=flat)
    info = summary(result)
    assert info["no_effect"] is None and info["targets"][0]["reached"] is True and info["targets"][0]["expected_percent"] >= 49.9


def test_a_target_over_the_highest_level_is_the_highest_level_and_said() -> None:
    engine, result = plan(target(100), options={"powerwall_battery_level_max": 90})
    assert summary(result)["level"] == 90.0 and summary(result)["targets"][0]["reached"] is True
    assert "100 % er over batteriets højeste niveau, så der planlægges efter 90 %" in overview(engine)


# --------------------------------------------------------------------------- #
# Off
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("scenario", [
    {}, {"optimizer_control": False}, {"use_midnight_battery_level": True}, {"full_charge_recommended": 7}, {"usage_reserve": 30.0},
])
@pytest.mark.parametrize("quarters", [False, True])
def test_off_is_the_same_plan_whatever_the_level_and_the_time_say(scenario: dict, quarters: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    expected, before = plan(dict(scenario), quarters=quarters)
    monkeypatch.setattr(level_target_module, "enforce_level_target", None)  # a call would fail
    monkeypatch.setattr(level_target_module, "target_levels", None)
    engine, result = plan({**scenario, "level_target": False, "level_target_percent": 100, "level_target_time": "06:50"}, quarters=quarters)
    assert engine.charge_hours == expected.charge_hours and engine.plan == expected.plan
    assert engine.optimizer_shadow == expected.optimizer_shadow
    assert overview(engine) == overview(expected)
    assert "level_target" not in result.attributes["powerwall_action"]
    assert result.states["powerwall_action"] == before.states["powerwall_action"]


def test_the_attribute_is_emptied_once_when_the_target_is_turned_off() -> None:
    engine, _ = plan(target())
    _, result = plan({}, engine=engine)
    assert result.attributes["powerwall_action"]["level_target"] is None
    _, result = plan({}, engine=engine)
    assert "level_target" not in result.attributes["powerwall_action"]


# --------------------------------------------------------------------------- #
# What it costs extra
# --------------------------------------------------------------------------- #


def _cost_hours() -> list[OptimizerHour]:
    first = datetime.datetime.combine(DAY, datetime.time(0))
    return [OptimizerHour(first + datetime.timedelta(hours=index), price, 0.2, 0.0, 0.0) for index, price in enumerate([1.0, 2.0, 2.0])]


def _optimised(engine: BattMindEngine, hours, level: float, end_value: float, wanted: float | None):
    cfg = OptimizerConfig(battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.9, wear=0.1)
    clock = datetime.time(3)
    engine.level_target_plan = {
        "percent": wanted, "level": wanted, "clock": clock, "effect": None, "waiting": [], "needs": {}, "level_known": True, "outcome": None,
        "targets": [target_time(DAY, clock, TZ)],
    }

    def job():
        assert engine.level_target_hours(hours, cfg)
        result, _ = engine.level_target_optimize(hours, level, cfg, end_value)
        engine.level_target_controls(True)
        return result

    now = datetime.datetime.combine(DAY, datetime.time(0))
    outcome = engine.run_job(realistic_snapshot(now, level, target(80)), job)
    assert outcome.error is None, outcome.error
    return outcome.value, engine.level_target_plan["outcome"]


def test_the_extra_cost_is_the_hand_calculated_difference() -> None:
    """10 kWh, no consumption, 28 % at the start, 55 % wanted at 03:00, one way efficiency 90 %.

    Without the target nothing is bought: a kWh costs 1.00 / 0.9 = 1.11 in the battery and is worth 0.60 at the end.
    With it 27 % = 2.7 kWh in the battery: 3.0 kWh from the grid at 1.00 = 3.00, and the 2.7 kWh are worth 1.62 at the end.
    Extra: 3.00 - 1.62 = 1.38. Without the value of what is left it would say 3.00."""
    engine = engine_at()
    result, outcome = _optimised(engine, _cost_hours(), 28.0, 0.6, 55.0)
    assert result.grid_kwh == [pytest.approx(3.0, abs=0.011), 0.0, 0.0]
    assert outcome["extra"] == pytest.approx(1.38, abs=0.01) and outcome["met"] is False


def test_the_extra_cost_counts_the_sale_the_wear_and_the_losses_it_prevents() -> None:
    """55 % at the start and 55 % wanted. Without the target 4.5 kWh leave the battery and 4.05 kWh are sold for 2.00 in the first
    hour with a wear of 0.10: 7.695 earned. With it nothing is sold (it can't be bought back cheaper than 5.00 / 0.9)."""
    hours = [replace(hour, buy=5.0, sell=2.0 if index == 0 else 0.2) for index, hour in enumerate(_cost_hours())]
    engine = engine_at()
    result, outcome = _optimised(engine, hours, 55.0, 0.0, 55.0)
    assert sum(result.sold_kwh) == 0.0 and sum(result.grid_kwh) == 0.0
    assert outcome["extra"] == pytest.approx(4.05 * 1.9, abs=0.02)


def test_a_target_the_plan_has_anyway_is_the_same_plan_and_costs_nothing() -> None:
    without, _ = plan({})
    lowest = min(level_after(without, 5), level_after(without, 6))
    assert lowest > 6.0
    engine, result = plan(target(max(int(lowest) - 1, 6), "06:50"))
    assert summary(result)["met_without"] is True and summary(result)["extra_cost"] == 0.0
    assert "Planen når niveauet af sig selv" in overview(engine)
    assert engine.optimizer_shadow["hours"] == without.optimizer_shadow["hours"] and engine.charge_hours == without.charge_hours


@pytest.mark.parametrize("control", [True, False])
def test_the_overview_says_that_the_target_is_on_and_what_it_costs(control: bool) -> None:
    def price(ts):  # dear all night, cheap in the day: the level in the morning has to be bought dear
        return 0.3 if 10 <= ts.hour <= 15 else 3.0

    without, _ = plan({"optimizer_control": control}, price_fn=price)
    engine, result = plan(target(90, "06:50", optimizer_control=control), price_fn=price)
    info = summary(result)
    assert "Ønsket batteriniveau er slået til: mindst 90 % senest kl. 06:50 hver dag." in overview(engine)
    assert info["extra_cost"] > 1.0 and f"Det koster ca. {info['extra_cost']:.2f} " in overview(engine)
    key = "optimal" if control else "rules"
    assert info["extra_cost"] == pytest.approx(engine.optimizer_shadow[key] - without.optimizer_shadow[key], abs=0.05)


def test_an_extra_cost_under_nothing_is_not_shown_as_a_saving() -> None:
    from custom_components.battmind.llm_tools import _level_target

    engine, result = plan(target(85), price_fn=flat)
    engine.level_target_plan["outcome"] = {**engine.level_target_plan["outcome"], "extra": -0.42, "met": False}
    shown = engine.level_target_summary()
    assert shown["extra_cost"] == 0.0 and str(shown["extra_cost"]) == "0.0"
    assert _level_target({"level_target": shown}, TZ, 2)["extra_cost"] == 0.0
    lines = engine.run_job(realistic_snapshot(NOW, 30.0, target(85)), engine.level_target_lines).value
    assert "Det koster stort set ikke noget ekstra lige nu." in lines


def test_an_extra_cost_that_is_not_known_is_never_nothing() -> None:
    """The plan for the comparison fails: the target is still planned, the cost is said to be unknown."""
    original = BattMindEngine.shadow_optimize

    def failing(self, hours, *args):
        if not any(hour.target for hour in hours):
            raise RuntimeError("no plan to compare with")
        return original(self, hours, *args)

    with patch.object(BattMindEngine, "shadow_optimize", failing):
        engine, result = plan(target(85))
    assert summary(result)["targets"][0]["reached"] is True and summary(result)["extra_cost"] is None
    assert "Det kan ikke beregnes lige nu, hvad det koster ekstra." in overview(engine) and "Det koster" not in overview(engine)


def test_a_lost_battery_level_makes_no_claim() -> None:
    """Without a level the plan starts from the fail-safe 100 %: the target would look met."""
    snap = realistic_snapshot(NOW, 30.0, target())
    snap.entity_states["sensor.battery_level"] = "unavailable"
    engine = BattMindEngine(build_config(SELL_OPTIONS), "test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"power_values": _power_values_db()}).error is None
    engine, result = plan(snap=snap, engine=engine)
    info = summary(result)
    assert info["targets"] and all(item["reached"] is None and item["expected_percent"] is None for item in info["targets"])
    assert info["extra_cost"] is None and info["met_without"] is None
    assert "Planen når niveauet af sig selv" not in overview(engine) and "Det kan ikke beregnes lige nu" in overview(engine)


def test_the_rules_have_the_level_when_the_optimiser_fails() -> None:
    engine = engine_at(price_fn=flat)
    with patch.object(BattMindEngine, "apply_optimizer_plan", side_effect=RuntimeError("boom")):
        engine, result = plan(target(85, "07:00"), engine=engine, price_fn=flat)
    assert level_after(engine, 6) >= 84.4 and sessions(engine, "level_target")
    # what is said is the rules' plan: the same as when they control the battery
    _, rules = plan(target(85, "07:00", optimizer_control=False), price_fn=flat)
    _, optimal = plan(target(85, "07:00"), price_fn=flat)
    assert summary(result)["extra_cost"] == summary(rules)["extra_cost"] != summary(optimal)["extra_cost"]
    assert summary(result)["targets"] == summary(rules)["targets"]


def test_every_charge_rule_off_still_reaches_the_level() -> None:
    off = dict.fromkeys(("cheapest_hour_fill_planner", "cheapest_hour_fill_up", "most_expensive_planner", "needed_before_max_level_planner",
                         "negative_price_planner", "grid_charge_to_sell"), False)
    engine, result = plan(target(75, **off))
    assert summary(result)["targets"][0]["expected_percent"] == pytest.approx(75.0, abs=1.0)
    assert set(sessions(engine)) == set(sessions(engine, "level_target"))


# --------------------------------------------------------------------------- #
# What-if, dashboard, entities
# --------------------------------------------------------------------------- #


def test_the_replay_never_has_the_target() -> None:
    assert ReplayInputs.level_target_status(None) is None


def test_the_warning_is_visible_without_opening_read_more() -> None:
    from .dashboard_helpers import rendered

    for language, words in (("da", "normalt dyrere"), ("en", "normally makes it more expensive")):
        view = yaml.safe_load(rendered(language))["views"][1]
        section = next(section for section in view["sections"] if "switch.battmind_level_target" in str(section))
        texts = [card["content"] for card in section["cards"] if "content" in card]
        assert any(words in text and "<details>" not in text for text in texts)
        assert any(words in text and "<details>" in text for text in texts)


async def test_the_time_is_an_entity_that_keeps_its_value(hass: HomeAssistant, loaded_entry) -> None:
    entity = f"time.{PREFIX}_level_target_time"
    assert hass.states.get(entity).state == "07:00:00"
    await hass.services.async_call("time", "set_value", {"entity_id": entity, "time": "06:50:30"}, blocking=True)
    assert hass.states.get(entity).state == "06:50:00"
    assert loaded_entry.runtime_data.settings["level_target_time"] == "06:50"
    assert hass.states.get(f"switch.{PREFIX}_level_target").state == "off"


async def test_the_three_settings_are_in_a_backup(hass: HomeAssistant, tmp_path, loaded_entry, hass_storage) -> None:
    """Exported, changed, and imported again: the entities and the settings the plan reads are those of the backup."""
    hass.config.config_dir = str(tmp_path)
    switch, number, clock = f"switch.{PREFIX}_level_target", f"number.{PREFIX}_level_target_percent", f"time.{PREFIX}_level_target_time"

    async def choose(on: bool, level: int, ready_by: str) -> None:
        await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": switch}, blocking=True)
        await hass.services.async_call("number", "set_value", {"entity_id": number, "value": level}, blocking=True)
        await hass.services.async_call("time", "set_value", {"entity_id": clock, "time": ready_by}, blocking=True)

    await choose(True, 65, "05:15:00")
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    file = response["files"][PREFIX]
    saved = json.loads((tmp_path / file).read_text(encoding="utf-8"))["settings"]
    assert saved["switch.level_target"] == "on" and float(saved["number.level_target_percent"]) == 65 and saved["time.level_target_time"] == "05:15:00"
    await choose(False, 90, "08:00:00")
    old = loaded_entry.runtime_data
    await hass.services.async_call(DOMAIN, "import_data", {"config_entry_id": loaded_entry.entry_id, "file": file}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_join_workers(hass, old)
    assert hass.states.get(switch).state == "on" and float(hass.states.get(number).state) == 65 and hass.states.get(clock).state == "05:15:00"
    settings = loaded_entry.runtime_data.settings
    assert loaded_entry.runtime_data is not old
    assert (settings["level_target"], settings["level_target_percent"], settings["level_target_time"]) == (True, 65, "05:15")


def test_the_ai_status_says_what_the_target_costs_and_an_unknown_cost_is_null() -> None:
    from custom_components.battmind.llm_tools import _level_target

    assert _level_target({}, TZ, 2) is None and _level_target({"level_target": None}, TZ, 2) is None
    _, result = plan(target(85), price_fn=flat)
    attributes = result.attributes["powerwall_action"]
    answer = _level_target(attributes, TZ, 2)
    assert answer["level_percent"] == 85.0 and answer["ready_by"] == "06:50" and answer["extra_cost"] == attributes["level_target"]["extra_cost"]
    assert answer["days"][0]["ready_by"].startswith(f"{TOMORROW}T06:50") and answer["days"][0]["reached"] is True
    unknown = _level_target({"level_target": {**attributes["level_target"], "extra_cost": None}}, TZ, 2)
    assert unknown["extra_cost"] is None


def test_the_switches_of_the_rules_are_followed_with_a_target() -> None:
    """A converged plan with a target never has an action of a rule that is off."""
    hours = _cost_hours()
    hours[2].target = 60.0
    cfg = OptimizerConfig(battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.9, wear=0.1)
    result, explanations = optimize_with_rules(hours, 80.0, cfg, 0.0, lambda switch: False)
    assert result.converged and "force_discharge" not in result.actions
