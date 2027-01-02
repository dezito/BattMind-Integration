"""The what-if simulator in the engine without Home Assistant: with and without solar panels and battery, more solar production, the standby use."""
from __future__ import annotations

import datetime
from copy import deepcopy

import pytest

from custom_components.battmind.engine.optimizer import OptimizerHour
from custom_components.battmind.engine.whatif import engine_part as what_if_module

from .engine_helpers import DAY
from .planner_helpers import _what_if_data, planned, realistic_snapshot


def test_what_if_gives_the_bill_with_and_without_solar_and_battery() -> None:
    """A day, 1 kWh an hour in the house, 2.5 kWh of sun at 10-14; bought at 0.5 (0-5) and 2.5, sold at 3.0 at midday."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    data = _what_if_data(engine, days=1)

    def run(overrides: dict, **kwargs):
        return engine.run_job(
            realistic_snapshot(now, 40, {"optimizer_control": True}), engine.what_if, deepcopy(data), overrides, **kwargs
        )

    plain = run({}).value
    sun = plain["solar_battery"]["current"]
    assert plain["solar_battery"]["scenario"] == sun  # nothing is changed
    assert sun["neither"] == pytest.approx(6 * 0.5 + 18 * 2.5)
    # the sun covers 5 * 1 kWh bought at 2.5 and 5 * 1.5 kWh is sold at 3.0
    assert sun["solar_only"] == pytest.approx(48.0 - 12.5 - 7.5 * 3.0) and sun["both"] == plain["current"]["with"]["bill"]
    assert sun["solar_only"] < sun["neither"] and sun["both"] < sun["battery_only"] < sun["neither"]
    assert plain["assumptions"]["solar_production"] == plain["current_assumptions"]["solar_production"] == 100.0

    # twice the sun in the scenario: 2.5 kWh more is sold in each of the 5 midday hours, Current is as before
    more = run({"solar_production": 200.0}, capacity_range=[0.0, 10.0], without_solar=True, standby_power=100.0,
               module_comparison={"module_capacity": 2.5, "module_price": 1000.0, "module_count": 1}).value
    assert more["assumptions"]["solar_production"] == 200.0
    assert more["solar_battery"]["current"]["solar_only"] == sun["solar_only"]
    scenario = more["solar_battery"]["scenario"]
    assert scenario["neither"] == sun["neither"]
    assert scenario["solar_only"] == pytest.approx(48.0 - 12.5 - 20.0 * 3.0)  # 5 * 4 kWh is sold
    assert more["standby"]["scenario_cost"] == more["scenario"]["with"]["standby_cost"]

    # every size against neither: with the sun and, asked for, without it; no battery saves nothing without the sun
    empty, ten = more["range"]
    assert empty["saved_total"] == pytest.approx(scenario["neither"] - scenario["solar_only"], abs=0.011)
    assert empty["battery_only_bill"] == scenario["neither"] and empty["battery_only_saved"] == 0.0
    assert ten["saved_total"] == pytest.approx(scenario["neither"] - ten["bill"], abs=0.011)
    assert 0 < ten["battery_only_saved"] < ten["saved_total"]
    for row in more["module_comparison"]["rows"]:
        assert row["battery_only_saved"] > 0 and row["saved_total"] > row["battery_only_saved"]
    # not asked for: only the figure that needs no extra simulation
    assert "battery_only_saved" not in run({}, capacity_range=[0.0]).value["range"][0]


def test_what_if_battery_alone_never_charges_from_the_sun_and_no_sun_is_the_same_case() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {}, solar=True)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    data = _what_if_data(engine)
    steps = []
    result = engine.run_job(realistic_snapshot(now, 40, {}), engine.what_if, data, {"solar_production": 0.0}, progress=steps.append).value
    assert result["scenario"]["charged_solar_kwh"] == 0.0 and result["scenario"]["with"]["sold_kwh"] >= 0.0
    four = result["solar_battery"]
    assert four["scenario"]["solar_only"] == four["scenario"]["neither"] and four["scenario"]["both"] == four["scenario"]["battery_only"]
    assert four["current"]["battery_only"] == four["scenario"]["battery_only"]
    assert steps[0]["steps"] == 2  # the same case is simulated once


@pytest.mark.parametrize("production", [-1.0, float("nan")])
def test_what_if_refuses_an_invalid_solar_production(production: float) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {}, solar=True)
    result = engine.run_job(realistic_snapshot(now, 40, {}), engine.what_if, _what_if_data(engine), {"solar_production": production})
    assert isinstance(result.error, ValueError) and "Invalid solar production" in str(result.error)


def test_what_if_without_a_production_sensor_has_no_solar_cases() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {}, solar=True)
    data = _what_if_data(engine)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = ""

    def run(overrides: dict):
        return engine.run_job(
            realistic_snapshot(now, 40, {}), engine.what_if, deepcopy(data), overrides, capacity_range=[0.0], without_solar=True
        )

    result = run({}).value
    assert result["solar_battery"] is None and "saved_total" not in result["range"][0]
    # more of an unknown production is not the same as no change
    assert "solar production sensor" in str(run({"solar_production": 150.0}).error)


def test_what_if_compares_more_solar_production_with_the_scenarios_battery() -> None:
    """The day of the four cases: the sun as measured gives 13 without a battery, and every 100 % more sells 5 * 2.5 kWh at 3.0."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    data = _what_if_data(engine, days=1)
    options = {"step": 100.0, "price": 1000.0, "count": 2}

    def run(overrides: dict, **kwargs):
        return engine.run_job(
            realistic_snapshot(now, 40, {"optimizer_control": True}), engine.what_if, deepcopy(data), overrides, **kwargs
        )

    empty = run({"battery_size": 0.0}, solar_comparison=options).value["solar_comparison"]
    assert empty["battery_size"] == 0.0 and [row["solar_production"] for row in empty["rows"]] == [100.0, 200.0, 300.0]
    assert [row["bill"] for row in empty["rows"]] == pytest.approx([13.0, -24.5, -62.0])
    assert [row["saved"] for row in empty["rows"]] == pytest.approx([0.0, 37.5, 75.0])
    assert sum(empty["rows"][2]["months"].values()) == pytest.approx(75.0, abs=0.011)
    # a day is no year: nothing is scaled up and there is no payback
    assert empty["annual"]["method"] == "unavailable"
    assert empty["annual"]["rows"][1]["cumulative_vs_baseline"]["payback_years"] is None

    # with a battery the rows are the net bills of the scenario; the first is as measured whatever the scenario's production,
    # and a production that is simulated already is not simulated again
    steps: list[dict] = []
    result = run({"solar_production": 200.0, "battery_size": 15.0}, solar_comparison=options, progress=steps.append,
                 standby_power=100.0).value
    rows = result["solar_comparison"]["rows"]
    assert rows[1]["bill"] == result["scenario"]["with"]["bill"]
    assert rows[1]["saved"] == pytest.approx(rows[0]["bill"] - rows[1]["bill"], abs=0.011) and rows[1]["saved"] > 0
    without = run({"solar_production": 200.0, "battery_size": 15.0}, progress=(plain := []).append, standby_power=100.0).value
    assert "solar_comparison" not in without and without["scenario"] == result["scenario"]
    assert steps[0]["steps"] == plain[0]["steps"] + 2  # 100 % and 300 %


def test_what_if_solar_payback_is_the_price_by_the_lower_yearly_net_bill(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    data = _what_if_data(engine)
    end = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
    start = end - 365 * 86400
    data["requested_period"] = {"start": start, "end": end}
    for key, series in data["stats"].items():
        data["stats"][key] = [(start + i * 3600, series[i % len(series)][1]) for i in range(365 * 24)]
    real_replay = what_if_module.replay_history

    def short_replay(engine_class, config, prefix, texts, settings, tz, hours, *args):
        return real_replay(engine_class, config, prefix, texts, settings, tz, hours[:48], *args)

    monkeypatch.setattr(what_if_module, "replay_history", short_replay)
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    job = engine.run_job(
        snap, engine.what_if, deepcopy(data), {"wear_cost_per_kwh": 0.05}, solar_comparison={"step": 50.0, "price": 1000.0, "count": 2}
    )
    assert job.error is None, job.error
    solar = job.value["solar_comparison"]
    assert solar["annual"]["method"] == "strict"
    for row, annual in zip(solar["rows"][1:], solar["annual"]["rows"][1:]):
        total = annual["cumulative_vs_baseline"]
        # the net bill after wear: the price of solar panels does not pay for the wear of the battery
        assert total["annual_gain"] == row["saved"] > 0 and annual["annual_wear"] is None
        assert total["payback_years"] == round(1000.0 * row["steps"] / row["saved"], 2)
        assert annual["annual_bill"]["with"] == pytest.approx(row["bill"], abs=0.05)
    step = solar["annual"]["rows"][2]["marginal_vs_previous"]
    assert step["annual_gain"] == pytest.approx(solar["rows"][2]["saved"] - solar["rows"][1]["saved"], abs=0.011)

    # a price of 0 is not entered: the savings are the same, but never a payback of 0 years
    job = engine.run_job(
        snap, engine.what_if, deepcopy(data), {"wear_cost_per_kwh": 0.05}, solar_comparison={"step": 50.0, "price": 0.0, "count": 2}
    )
    free = job.value["solar_comparison"]
    assert free["rows"] == solar["rows"]
    for row in free["annual"]["rows"][1:]:
        assert row["cumulative_cost"] is None and row["cumulative_vs_baseline"]["annual_gain"] > 0
        assert row["cumulative_vs_baseline"]["payback_years"] is None and row["marginal_vs_previous"]["payback_years"] is None

    # sales valued from the buy price would make the panels look too good: no payback then
    data["price_providers"] = [{
        "name": "Energy Price Forecast", "buy_entity_id": "sensor.historical_buy", "sell_entity_id": "sensor.historical_buy", "sell_fee": 0.0,
    }]
    job = engine.run_job(snap, engine.what_if, deepcopy(data), {}, solar_comparison={"step": 50.0, "price": 1000.0, "count": 1})
    assert job.error is None, job.error
    assert job.value["solar_comparison"]["annual"]["status_reason"] == "missing_sell_price"


@pytest.mark.parametrize(
    ("sensor", "options", "message"),
    [
        ("sensor.solar_production", {"step": 0.0, "price": 1.0, "count": 1}, "Invalid solar production comparison"),
        ("sensor.solar_production", {"step": float("nan"), "price": 1.0, "count": 1}, "Invalid solar production comparison"),
        ("sensor.solar_production", {"step": 25.0, "price": -1.0, "count": 1}, "Invalid solar production comparison"),
        ("sensor.solar_production", {"step": 100.0, "price": 1.0, "count": 10}, "Invalid solar production comparison"),
        ("", {"step": 25.0, "price": 1.0, "count": 1}, "solar production sensor"),
    ],
)
def test_what_if_refuses_an_invalid_solar_comparison(sensor: str, options: dict, message: str) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {}, solar=True)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"
    data = _what_if_data(engine)
    engine.config["solar"]["entity_ids"]["production_entity_id"] = sensor
    result = engine.run_job(realistic_snapshot(now, 40, {}), engine.what_if, data, {}, solar_comparison=options)
    assert isinstance(result.error, ValueError) and message in str(result.error)


def test_what_if_standby_buys_what_the_solar_surplus_does_not_cover() -> None:
    start = datetime.datetime.combine(DAY, datetime.time(10))
    hours = [
        OptimizerHour(start, 2.0, 0.5, 1.0, 0.0),  # no surplus: bought
        OptimizerHour(start + datetime.timedelta(hours=1), 2.0, 0.5, 0.0, 1.0),  # surplus: a sale less
        OptimizerHour(start + datetime.timedelta(hours=2), 2.0, 0.5, 0.0, 0.04),  # part of each
        OptimizerHour(start + datetime.timedelta(hours=3), 2.0, 0.0, 0.0, 1.0, can_sell=False),  # never free
    ]

    kwh, cost, months = what_if_module._standby_use(hours, 100.0)

    assert kwh == pytest.approx(0.4)
    assert cost == pytest.approx(0.2 + 0.05 + (0.04 * 0.5 + 0.06 * 2.0) + 0.2)
    assert months == {start.strftime("%Y-%m"): pytest.approx(cost)}


def test_what_if_standby_is_added_to_every_setup_with_a_battery_outside_the_plan() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    base_capacity = engine.config["solar"]["powerwall_battery_size"]
    options = {"module_capacity": 2.5, "module_price": 1000.0, "module_count": 1}

    def run(overrides: dict, **kwargs) -> dict:
        result = engine.run_job(
            realistic_snapshot(now, 40, {"optimizer_control": True}),
            engine.what_if, deepcopy(data), overrides, **kwargs,
        )
        assert result.error is None, result.error
        return result.value

    plain = run({}, module_comparison=options)
    assert plain == run({}, module_comparison=options, standby_power=0.0)
    assert plain["standby"] is None
    assert plain["current"]["with"]["standby_cost"] == 0.0

    standby = run({}, module_comparison=options, standby_power=100.0)
    used = standby["standby"]
    assert used["power"] == 100.0
    assert used["kwh"] == pytest.approx(standby["period"]["hours"] * 0.1)
    assert used["cost"] > 0
    for side in ("current", "scenario"):
        column, before = standby[side], plain[side]
        assert column["without"]["bill"] == before["without"]["bill"]
        assert column["without"]["standby_cost"] == 0.0
        assert column["with"]["standby_cost"] == used["cost"]
        assert column["with"]["bill"] == pytest.approx(before["with"]["bill"] + used["cost"], abs=0.011)
        assert column["profit"] == pytest.approx(before["profit"] - used["cost"], abs=0.011)
        # the plan and its flows are the same
        assert column["charged_grid_kwh"] == before["charged_grid_kwh"]
        assert sum(month["profit"] for month in column["months"].values()) == pytest.approx(column["profit"], abs=0.05)
        assert sum(month["bill"] for month in column["months"].values()) == pytest.approx(column["with"]["bill"], abs=0.05)
    # once per battery, not per module
    rows = standby["module_comparison"]["rows"]
    assert rows[1]["incremental_gain"] == pytest.approx(
        plain["module_comparison"]["rows"][1]["incremental_gain"], abs=0.011
    )

    invalid = engine.run_job(
        realistic_snapshot(now, 40, {}), engine.what_if, deepcopy(data), {}, standby_power=-1.0
    )
    assert isinstance(invalid.error, ValueError)
    assert "Invalid standby power" in str(invalid.error)

    none = run({"battery_size": 0}, standby_power=100.0)
    assert none["current_assumptions"]["battery_size"] == base_capacity
    assert none["current"]["with"]["standby_cost"] == used["cost"]
    assert none["scenario"]["with"]["standby_cost"] == 0.0
    assert none["scenario"]["with"]["standby_kwh"] == 0.0
    assert none["scenario"]["profit"] == 0.0
