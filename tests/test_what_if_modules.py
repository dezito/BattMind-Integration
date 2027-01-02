"""The what-if simulator in the engine without Home Assistant: several capacities, and battery modules compared."""
from __future__ import annotations

import datetime
from copy import deepcopy

import pytest

from custom_components.battmind.engine.whatif import engine_part as what_if_module
from custom_components.battmind.engine.whatif.annual import _module_payback

from .engine_helpers import DAY, TZ
from .planner_helpers import _requested_period, _what_if_data, planned, realistic_snapshot


@pytest.mark.parametrize("optimizer_control", [True, False])
def test_what_if_capacity_interval_replays_each_capacity_independently(
    optimizer_control: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": optimizer_control}
    engine, _ = planned(3, 40, settings, solar=True)
    capacity = engine.config["solar"]["powerwall_battery_size"]
    assert capacity > 0
    data = _what_if_data(engine)
    data["requested_period"] = _requested_period(3, 3)
    overrides = {"starting_level": 40}
    snapshot = realistic_snapshot(now, 40, settings)
    live = deepcopy((engine.plan, engine.charge_hours, engine.optimizer_shadow, engine.shadow_plan_actions))
    history = deepcopy(engine.charging_history_db)
    monkeypatch.setattr(what_if_module, "PROGRESS_INTERVAL", 0.0)
    reports = []

    baseline = engine.run_job(snapshot, engine.what_if, deepcopy(data), overrides)
    ranged = engine.run_job(
        snapshot,
        engine.what_if,
        deepcopy(data),
        overrides,
        capacity_range=[0.0, capacity],
        progress=reports.append,
    )

    assert baseline.error is None, baseline.error
    assert ranged.error is None, ranged.error
    assert "range" not in baseline.value
    assert [set(item) for item in ranged.value["range"]] == [
        {"battery_size", "profit", "bill", "difference_profit", "difference_bill", "months"}
    ] * 2
    for key in ("current", "scenario", "difference", "coverage", "estimate"):
        assert ranged.value[key] == baseline.value[key]
    assert ranged.value["coverage"] is not None

    for result in ranged.value["range"]:
        independent = engine.run_job(
            snapshot,
            engine.what_if,
            deepcopy(data),
            {**overrides, "battery_size": result["battery_size"]},
        )
        assert independent.error is None, independent.error
        scenario = independent.value["scenario"]
        assert result["profit"] == scenario["profit"]
        assert result["bill"] == scenario["with"]["bill"]
        assert result["difference_profit"] == independent.value["difference"]["profit"]
        assert result["difference_bill"] == independent.value["difference"]["bill"]
        assert result["months"] == {
            key: month["profit"] for key, month in independent.value["scenario"]["months"].items()
        }
        assert round(sum(result["months"].values()), 2) == result["profit"]

    assert ranged.value["range"][0]["battery_size"] == 0
    assert reports[-1] == {"percent": 100, "step": 2, "steps": 2, "hours": 48, "total_hours": 48}
    assert (engine.plan, engine.charge_hours, engine.optimizer_shadow, engine.shadow_plan_actions) == live
    assert engine.charging_history_db == history


def test_what_if_module_comparison_uses_same_assumptions_and_avoids_partial_year_payback() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    overrides = {"starting_level": 40, "round_trip_loss": 8}
    base_capacity = engine.config["solar"]["powerwall_battery_size"]
    options = {"module_capacity": 2.5, "module_price": 0.0, "module_count": 2}

    compared = engine.run_job(
        realistic_snapshot(now, 40, {"optimizer_control": True}),
        engine.what_if,
        deepcopy(data),
        overrides,
        module_comparison=options,
    )
    baseline = engine.run_job(
        realistic_snapshot(now, 40, {"optimizer_control": True}),
        engine.what_if,
        deepcopy(data),
        {**overrides, "battery_size": base_capacity},
    )

    assert compared.error is None, compared.error
    assert baseline.error is None, baseline.error
    module = compared.value["module_comparison"]
    assert module["base_capacity"] == base_capacity
    assert [row["added_modules"] for row in module["rows"]] == [0, 1, 2]
    assert [row["battery_size"] for row in module["rows"]] == pytest.approx(
        [base_capacity, base_capacity + 2.5, base_capacity + 5.0]
    )
    assert module["rows"][0]["profit"] == baseline.value["scenario"]["profit"]
    assert module["rows"][0]["gain_vs_current_capacity"] == 0
    assert module["rows"][1]["gain_vs_current_capacity"] == pytest.approx(
        module["rows"][1]["profit"] - module["rows"][0]["profit"]
    )
    assert module["rows"][1]["module_price"] == 0
    assert module["rows"][1]["cumulative_module_cost"] == 0
    assert module["annualization"]["available"] is False
    assert module["annualization"]["reason"] == "missing_requested_period"
    assert all(row["annualized_incremental_gain"] is None for row in module["rows"])
    assert all(row["payback_years"] is None for row in module["rows"])
    assert "module_comparison" not in baseline.value
    assert "current_battery_cost" not in module

    priced = engine.run_job(
        realistic_snapshot(now, 40, {"optimizer_control": True}),
        engine.what_if,
        deepcopy(data),
        overrides,
        module_comparison={**options, "current_battery_cost": 30000.0},
    )
    assert priced.error is None, priced.error
    # the price is only carried to the result: the simulation itself is the same
    assert priced.value["module_comparison"]["current_battery_cost"] == 30000.0
    assert priced.value["module_comparison"]["rows"] == module["rows"]


@pytest.mark.parametrize("production_price", [-1.0, 1.5])
def test_module_missing_sell_price_blocks_payback_without_changing_replay(production_price: float) -> None:
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    engine.config["solar"]["production_price"] = production_price
    data = _what_if_data(engine)
    end = datetime.datetime.combine(DAY, datetime.time(), tzinfo=TZ).timestamp()
    data["requested_period"] = {"start": end - 365 * 86400, "end": end}
    data["sell_price_history_available"] = False
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    options = {"module_capacity": 2.5, "module_price": 1000, "module_count": 1}
    with_module = engine.run_job(snap, engine.what_if, deepcopy(data), {}, module_comparison=options)
    without_module = engine.run_job(snap, engine.what_if, deepcopy(data), {})
    assert with_module.error is None, with_module.error
    assert without_module.error is None, without_module.error
    for key in ("current", "scenario", "difference"):
        assert with_module.value[key] == without_module.value[key]
    comparison = with_module.value["module_comparison"]
    assert comparison["annualization"]["reason"] == "missing_sell_price"
    assert comparison["rows"][1]["annualized_incremental_gain"] is None
    assert comparison["rows"][1]["payback_years"] is None


@pytest.mark.parametrize("pricing", ["ordinary", "estimated", "known_zero_cost", "unknown_cost"])
def test_module_full_year_annualization_uses_matched_utc_hours(
    monkeypatch: pytest.MonkeyPatch, pricing: str,
) -> None:
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    end = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
    start = end - 365 * 86400
    data["requested_period"] = {"start": start, "end": end}
    for key, series in data["stats"].items():
        data["stats"][key] = [(start + i * 3600, series[i % len(series)][1]) for i in range(365 * 24)]
    if pricing != "ordinary":
        provider = {
            "name": "Energi Data Service" if pricing != "estimated" else "historical",
            "buy_entity_id": data["buy_entity_id"],
            "sell_entity_id": data["sell_entity_id"],
        }
        if pricing == "estimated":
            provider["sell_tariff_entity_ids"] = {"systemtarif": "sensor.tariff"}
            # every hour but the first has a sample: the first takes the same time of day from the next day
            data["stats"]["sensor.tariff"] = [(start + i * 3600, 0.1) for i in range(1, 365 * 24)]
        else:
            provider["sell_includes_tariffs"] = False
            provider["sell_costs"] = {"systemtarif": 0.0, "transmissions_nettarif": 0.0} if pricing == "known_zero_cost" else None
        data["price_providers"] = [provider]
    real_replay = what_if_module.replay_history

    def short_replay(engine_class, config, prefix, texts, settings, tz, hours, sell, level, progress, cancel_check):
        # Exercise the real calculation but limit the expensive replay, not the eligibility inputs.
        assert len(hours) == 8760
        return real_replay(engine_class, config, prefix, texts, settings, tz, hours[:48], sell, level, progress, cancel_check)

    monkeypatch.setattr(what_if_module, "replay_history", short_replay)
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    result = engine.run_job(
        snap, engine.what_if, data, {},
        module_comparison={"module_capacity": 2.5, "module_price": 1000, "module_count": 1},
    )
    assert result.error is None, result.error
    module = result.value["module_comparison"]
    assert module["annualization"]["available"] is (pricing != "unknown_cost")
    assert module["annualization"]["matched_hours"] == 8760
    assert module["warnings"]["dst_replay_resets"] == 2
    if pricing == "unknown_cost":
        assert module["annualization"]["reason"] == "missing_sell_cost"
        assert module["warnings"]["raw_unknown_sell_cost_hours"] == 8760
        assert module["rows"][1]["annualized_incremental_gain"] is None
        assert module["rows"][1]["payback_years"] is None
    else:
        assert module["annualization"]["reason"] is None
        assert module["rows"][1]["annualized_incremental_gain"] == module["rows"][1]["incremental_gain"]
        assert module["rows"][1]["payback_years"] == _module_payback(1000, module["rows"][1]["incremental_gain"])
    if pricing == "estimated":
        assert module["warnings"]["tariff_estimated_hours"] == 1


@pytest.mark.parametrize("sell_costs,expected_current,expected_unknown", [
    ({"systemtarif": 0.1, "transmissions_nettarif": 0.0}, 48, 0),
    (None, 0, 48), ({}, 0, 48), ({"systemtarif": 0.1}, 0, 48),
])
def test_module_warnings_report_raw_sell_cost_provenance(sell_costs, expected_current, expected_unknown) -> None:
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    provider = {
        "name": "Energi Data Service",
        "buy_entity_id": data["buy_entity_id"],
        "sell_entity_id": data["sell_entity_id"],
        "sell_includes_tariffs": False,
        "sell_costs": sell_costs,
    }
    data["price_providers"] = [provider]
    end = datetime.datetime.combine(DAY, datetime.time(), tzinfo=TZ).timestamp()
    data["requested_period"] = {"start": end - 365 * 86400, "end": end}
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    result = engine.run_job(
        snap, engine.what_if, data, {},
        module_comparison={"module_capacity": 2.5, "module_price": 1000, "module_count": 1},
    )
    assert result.error is None, result.error
    warnings = result.value["module_comparison"]["warnings"]
    assert warnings["raw_current_sell_cost_hours"] == expected_current
    assert warnings["raw_unknown_sell_cost_hours"] == expected_unknown
    assert warnings["tariff_estimated_hours"] == 0
    assert result.value["module_comparison"]["annualization"]["reason"] == (
        "missing_sell_cost" if expected_unknown else "insufficient_monthly_coverage"
    )


@pytest.mark.parametrize("fallback,expected_reason,unknown_hours", [
    ("missing_sell", "missing_sell_price", 0),
    ("raw_unknown", "missing_sell_cost", 24),
    ("unused_raw_unknown", "insufficient_monthly_coverage", 0),
])
def test_module_mixed_provider_sell_data_gates(fallback, expected_reason, unknown_hours) -> None:
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    buy, sell = data["buy_entity_id"], data["sell_entity_id"]
    data["stats"]["sensor.fallback_buy"] = data["stats"][buy][:]
    data["stats"]["sensor.fallback_sell"] = data["stats"][sell][:]
    if fallback != "unused_raw_unknown":
        data["stats"][buy] = data["stats"][buy][:24]
        data["stats"][sell] = data["stats"][sell][:24]
    primary = {"name": "primary", "buy_entity_id": buy, "sell_entity_id": sell}
    secondary = {
        "name": "Energi Data Service",
        "buy_entity_id": "sensor.fallback_buy",
        "sell_entity_id": None if fallback == "missing_sell" else "sensor.fallback_sell",
        "sell_includes_tariffs": False,
    }
    data["price_providers"] = [primary, secondary]
    end = datetime.datetime.combine(DAY, datetime.time(), tzinfo=TZ).timestamp()
    data["requested_period"] = {"start": end - 365 * 86400, "end": end}
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    options = {"module_capacity": 2.5, "module_price": 1000, "module_count": 1}
    result = engine.run_job(snap, engine.what_if, deepcopy(data), {}, module_comparison=options)
    baseline = engine.run_job(snap, engine.what_if, deepcopy(data), {})
    assert result.error is None, result.error
    assert baseline.error is None, baseline.error
    for key in ("current", "scenario", "difference"):
        assert result.value[key] == baseline.value[key]
    module = result.value["module_comparison"]
    assert module["annualization"]["reason"] == expected_reason
    assert module["warnings"]["raw_unknown_sell_cost_hours"] == unknown_hours
    assert module["rows"][1]["annualized_incremental_gain"] is None
    assert module["rows"][1]["payback_years"] is None


def test_module_warnings_report_estimated_tariffs() -> None:
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    # the tariff sensor lacks the first hour only: it takes the same time of day from the next day
    data["stats"]["sensor.tariff"] = [(ts, 0.1) for ts, _ in data["stats"][data["buy_entity_id"]][1:]]
    data["price_providers"] = [{
        "name": "historical",
        "buy_entity_id": data["buy_entity_id"],
        "sell_entity_id": data["sell_entity_id"],
        "sell_tariff_entity_ids": {"systemtarif": "sensor.tariff"},
    }]
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    result = engine.run_job(
        snap, engine.what_if, data, {},
        module_comparison={"module_capacity": 2.5, "module_price": 1000, "module_count": 1},
    )
    assert result.error is None, result.error
    assert result.value["module_comparison"]["warnings"]["tariff_estimated_hours"] == 1
    assert result.value["tariff_estimated_hours"] == 1
    assert result.value["tariff_unavailable_hours"] == 0

    # a tariff sensor that only has the first hour: the other hours of the day have no tariff of their own and are
    # left out instead of taking the value of another time of day
    data["stats"]["sensor.tariff"] = [(data["stats"][data["buy_entity_id"]][0][0], 0.1)]
    sparse = engine.run_job(snap, engine.what_if, data, {})
    assert sparse.error is None, sparse.error
    assert sparse.value["tariff_estimated_hours"] == 1
    assert sparse.value["tariff_unavailable_hours"] == 46
    assert sparse.value["period"]["hours"] == 2
