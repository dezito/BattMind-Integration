"""The what-if simulator in the engine without Home Assistant: the replay beside the active plan, the prices of the past, the period and the months."""
from __future__ import annotations

import datetime
from copy import deepcopy

import pytest

from custom_components.battmind.engine.optimizer import OptimizerHour, step_hour
from custom_components.battmind.engine.whatif.replay import _known_until, _next_planning
from custom_components.battmind.engine.whatif import annual as what_if_annual, engine_part as what_if_module
from custom_components.battmind.engine.whatif.engine_part import MAX_TARIFF_DISTANCE_DAYS, _nearest_eds_tariffs, _same_hour_value
from custom_components.battmind.prices.base import calculate_sell_price

from .engine_helpers import DAY
from .planner_helpers import CFG, _requested_period, _what_if_data, planned, realistic_snapshot


def test_what_if_uses_nearest_historical_eds_tariff_and_live_sell_formula() -> None:
    history = [
        (
            100.0,
            {
                "additional_tariffs": {
                    "transmissions_nettarif": 0.1,
                    "systemtarif": 0.1,
                    "elafgift": 0.5,
                },
                "tariffs": {"12": 0.2},
            },
        ),
        (
            300.0,
            {
                "additional_tariffs": {
                    "transmissions_nettarif": 0.1,
                    "systemtarif": 0.1,
                    "elafgift": 0.8,
                },
                "tariffs": {"12": 0.3},
            },
        ),
    ]

    nearest = _nearest_eds_tariffs(history, 200.0, 12)

    assert nearest is not None
    assert nearest == (
        {
            "transmissions_nettarif": 0.1,
            "systemtarif": 0.1,
            "elafgift": 0.5,
            "tariffs": 0.2,
            "surcharge": 0.0,
        },
        False,
    )
    assert calculate_sell_price(0.8, nearest[0], 0.03) == pytest.approx(-0.33)


def test_eds_tariff_schedule_beyond_the_distance_limit_is_not_used() -> None:
    schedule = {"additional_tariffs": {"transmissions_nettarif": 0.1, "systemtarif": 0.1, "elafgift": 0.5}, "tariffs": {"12": 0.2}}
    day = 86400.0
    assert _nearest_eds_tariffs([(0.0, schedule)], MAX_TARIFF_DISTANCE_DAYS * day, 12) is not None
    assert _nearest_eds_tariffs([(0.0, schedule)], MAX_TARIFF_DISTANCE_DAYS * day + 1, 12) is None


def test_tariff_of_another_hour_of_the_day_is_never_used() -> None:
    """A tariff sensor that only has recent history gives older hours the tariff of the same time of day, not the first value."""
    import zoneinfo

    tz = zoneinfo.ZoneInfo("Europe/Copenhagen")
    day = 86400.0
    start = datetime.datetime(2026, 1, 10, tzinfo=tz).timestamp()  # local midnight
    # recorded from 10 January: night 0.15 (hour 0) and peak 0.60 (hour 18) only
    values = {start: 0.15, start + 18 * 3600: 0.60}
    # 15 days earlier, the peak hour: the peak tariff (not the night value that is nearest in time)
    assert _same_hour_value(values, start - 15 * day + 18 * 3600, tz) == (0.60, False)
    assert _same_hour_value(values, start - 15 * day, tz) == (0.15, False)
    # the exact hour is exact
    assert _same_hour_value(values, start + 18 * 3600, tz) == (0.60, True)
    # an hour of the day without any sample is unknown, never the value of another hour
    assert _same_hour_value(values, start - 15 * day + 12 * 3600, tz) is None
    # exactly at the limit is used, one day further away is unknown
    assert _same_hour_value(values, start - MAX_TARIFF_DISTANCE_DAYS * day + 18 * 3600, tz) == (0.60, False)
    assert _same_hour_value(values, start - (MAX_TARIFF_DISTANCE_DAYS + 1) * day + 18 * 3600, tz) is None
    # the earlier day wins a tie
    both = {start - day: 1.0, start + day: 2.0}
    assert _same_hour_value(both, start, tz) == (1.0, False)
    # across the change to summer time (29 March 2026) the same local hour is found
    summer = datetime.datetime(2026, 3, 30, 18, tzinfo=tz).timestamp()
    winter = datetime.datetime(2026, 3, 28, 18, tzinfo=tz).timestamp()
    assert _same_hour_value({winter: 0.7}, summer, tz) == (0.7, False)
    # across the change back to winter time (25 October 2026): 18:00 the day before and the day after
    after = datetime.datetime(2026, 10, 26, 18, tzinfo=tz).timestamp()
    before = datetime.datetime(2026, 10, 24, 18, tzinfo=tz).timestamp()
    assert _same_hour_value({before: 0.8}, after, tz) == (0.8, False)
    # the doubled 02:00 of that day: each of the two real hours finds a 02:00 sample of another day
    second_two = datetime.datetime(2026, 10, 25, 2, fold=1, tzinfo=tz).timestamp()
    assert datetime.datetime.fromtimestamp(second_two, tz).hour == 2
    day_before = datetime.datetime(2026, 10, 24, 2, tzinfo=tz).timestamp()
    assert _same_hour_value({day_before: 0.4}, second_two, tz) == (0.4, False)
    # 02:00 does not exist on the day the clocks go forward (29 March 2026): the sample two days later is used
    target = datetime.datetime(2026, 3, 28, 2, tzinfo=tz).timestamp()
    two_days_later = datetime.datetime(2026, 3, 30, 2, tzinfo=tz).timestamp()
    assert _same_hour_value({two_days_later: 0.9}, target, tz) == (0.9, False)
    # without a time zone the local time of the machine is used
    assert _same_hour_value({1000.0: 1.0}, 1000.0, None) == (1.0, True)


def test_what_if_epf_without_a_sell_sensor_sells_at_the_buy_sensor_but_gives_no_payback() -> None:
    """Like the live prices: the history of the buy sensor less the fee is the sell price. It is higher than a sale pays, so
    the result says so (sell_price_from_buy_sensor) and the module payback is refused (missing_sell_price)."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    snap = realistic_snapshot(now, 40, {"optimizer_control": True})
    ids = engine.config["home"]["entity_ids"]
    solar_id = engine.config["solar"]["entity_ids"]["production_entity_id"]
    buy_id, sell_id = "sensor.historical_buy", "sensor.historical_sell"
    start = datetime.datetime.combine(DAY - datetime.timedelta(days=1), datetime.time())
    timestamps = [(start + datetime.timedelta(hours=hour)).timestamp() for hour in range(48)]
    stats = {
        ids["power_consumption_entity_id"]: [(ts, 1000.0) for ts in timestamps],
        ids["powerwall_watt_flow_entity_id"]: [(ts, 0.0) for ts in timestamps],
        solar_id: [(ts, 1500.0 if 9 <= datetime.datetime.fromtimestamp(ts).hour <= 15 else 0.0) for ts in timestamps],
        buy_id: [(ts, 0.5 if datetime.datetime.fromtimestamp(ts).hour < 6 else 2.0) for ts in timestamps],
        sell_id: [(ts, 0.4 if datetime.datetime.fromtimestamp(ts).hour < 6 else 1.5) for ts in timestamps],
    }

    def run(provider: dict):
        return engine.run_job(snap, engine.what_if, {"buy_entity_id": buy_id, "sell_entity_id": sell_id, "price_providers": [provider], "stats": stats}, {})

    from_buy = run({"name": "Energy Price Forecast", "buy_entity_id": buy_id, "sell_entity_id": buy_id, "sell_fee": 0.05})
    assert from_buy.error is None, from_buy.error
    assert from_buy.value["assumptions"]["sell_price_history_available"] is True
    assert from_buy.value["assumptions"]["sell_price_from_buy_sensor"] is True
    assert from_buy.value["current"]["without"]["solar_income"] != 0.0  # the solar is priced at the buy price less the fee, not at 0
    own = run({"name": "Energy Price Forecast", "buy_entity_id": buy_id, "sell_entity_id": sell_id, "sell_fee": 0.05})
    assert own.error is None, own.error
    assert own.value["assumptions"]["sell_price_from_buy_sensor"] is False
    assert own.value["current"]["without"]["solar_income"] != from_buy.value["current"]["without"]["solar_income"]


@pytest.mark.parametrize("production_price", [1.5, -1.0], ids=["fixed solar sell price", "hourly sell price"])
def test_what_if_counts_the_hours_sold_without_sell_history(production_price: float) -> None:
    """Without sell history a sale is valued at 0, or at the fixed price (too high: the spot price is unknown). The result
    counts those hours, whatever the fixed price is, and the scenario cannot change the fixed price."""
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    engine.config["solar"]["production_price"] = production_price
    data = _what_if_data(engine)
    data["sell_price_history_available"] = False
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    result = engine.run_job(snap, engine.what_if, deepcopy(data), {})
    assert result.error is None, result.error
    assumptions = result.value["assumptions"]
    assert assumptions["sell_price_history_available"] is False
    assert assumptions["fixed_sell_price"] is (production_price != -1.0)
    assert assumptions["sell_history_missing_hours"] == result.value["period"]["hours"] == 48
    assert engine._what_if_setup({"production_price": 9.0})[0]["solar"]["production_price"] == production_price


def test_what_if_counts_only_the_hours_of_a_source_without_sell_history() -> None:
    """Two providers on one buy sensor: the first has sell prices for the first day only, the second none. Only the
    second day is counted, and the sales of the first day are not flagged."""
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    engine.config["solar"]["production_price"] = 1.5
    data = _what_if_data(engine)
    buy_id, sell_id = "sensor.historical_buy", "sensor.historical_sell"
    data["stats"][sell_id] = data["stats"][sell_id][:24]
    data["price_providers"] = [
        {"name": "", "buy_entity_id": buy_id, "sell_entity_id": sell_id, "sell_fee": 0.0},
        {"name": "", "buy_entity_id": buy_id, "sell_entity_id": None, "sell_fee": 0.0},
    ]
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    result = engine.run_job(snap, engine.what_if, data, {})
    assert result.error is None, result.error
    assert result.value["period"]["hours"] == 48
    assert result.value["assumptions"]["sell_price_history_available"] is False
    assert result.value["assumptions"]["sell_history_missing_hours"] == 24
    assert result.value["assumptions"]["fixed_sell_price"] is True


def test_what_if_with_sell_history_has_no_hours_without_it() -> None:
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    engine.config["solar"]["production_price"] = 1.5
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})
    result = engine.run_job(snap, engine.what_if, _what_if_data(engine), {})
    assert result.error is None, result.error
    assert result.value["assumptions"]["sell_price_history_available"] is True
    assert result.value["assumptions"]["sell_history_missing_hours"] == 0
    assert result.value["assumptions"]["fixed_sell_price"] is True


def test_what_if_simulator_does_not_change_the_active_plan() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    active_plan = engine.optimizer_shadow
    snap = realistic_snapshot(now, 40, {"optimizer_control": True})
    ids = engine.config["home"]["entity_ids"]
    solar_id = engine.config["solar"]["entity_ids"]["production_entity_id"]
    buy_id, sell_id = "sensor.historical_buy", "sensor.historical_sell"
    start = datetime.datetime.combine(DAY - datetime.timedelta(days=1), datetime.time())
    timestamps = [(start + datetime.timedelta(hours=hour)).timestamp() for hour in range(48)]
    data = {
        "buy_entity_id": buy_id,
        "sell_entity_id": sell_id,
        "stats": {
            ids["power_consumption_entity_id"]: [(ts, 1000.0) for ts in timestamps],
            ids["powerwall_watt_flow_entity_id"]: [(ts, 0.0) for ts in timestamps],
            solar_id: [
                (ts, 1500.0 if 9 <= datetime.datetime.fromtimestamp(ts).hour <= 15 else 0.0)
                for ts in timestamps
            ],
            buy_id: [(ts, 0.5 if datetime.datetime.fromtimestamp(ts).hour < 6 else 2.0) for ts in timestamps],
            sell_id: [(ts, 0.4 if datetime.datetime.fromtimestamp(ts).hour < 6 else 1.5) for ts in timestamps],
        },
    }
    result = engine.run_job(
        snap,
        engine.what_if,
        data,
        {
            "battery_size": 20,
            "max_charging_power": 8000,
            "round_trip_loss": 5,
            "wear_cost_per_kwh": 0,
        },
    )

    assert result.error is None, result.error
    simulation = result.value
    assert simulation["assumptions"]["battery_size"] == 20
    assert simulation["assumptions"]["max_charging_power"] == 8000
    assert simulation["assumptions"]["round_trip_loss"] == pytest.approx(5)
    assert simulation["scenario"]["start"] == simulation["current"]["start"]
    assert simulation["period"]["hours"] == 48
    assert simulation["period"]["days"] == 2.0
    assert simulation["data_sources"]["long_term_statistics_samples"] > 0
    assert simulation["data_sources"]["recorder_history_fallback_samples"] == 0
    assert "plan" not in simulation
    assert engine.optimizer_shadow is active_plan

    unchanged = engine.run_job(snap, engine.what_if, data, {})
    assert unchanged.error is None, unchanged.error
    assert unchanged.value["difference"] == {"profit": 0.0, "bill": 0.0}

    no_sell_history = engine.run_job(
        snap,
        engine.what_if,
        {**data, "sell_price_history_available": False},
        {},
    )
    assert no_sell_history.error is None, no_sell_history.error
    assert no_sell_history.value["assumptions"]["sell_price_history_available"] is False
    assert no_sell_history.value["current"]["without"]["solar_income"] == 0.0

    changed_rules = engine.run_job(
        snap,
        engine.what_if,
        data,
        {"most_profit": False, "min_profit_per_kwh": 0.25},
    )
    assert changed_rules.error is None, changed_rules.error
    assert (
        changed_rules.value["current_assumptions"]["rules"]["most_profit"]
        == engine.enabled("most_profit")
    )
    assert changed_rules.value["assumptions"]["rules"]["most_profit"] is False
    assert changed_rules.value["assumptions"]["min_profit_per_kwh"] == pytest.approx(0.25)

    profitable_sell_data = {
        **data,
        "stats": {
            **data["stats"],
            sell_id: [
                (ts, 3.0 if datetime.datetime.fromtimestamp(ts).hour >= 6 else 0.4)
                for ts in timestamps
            ],
        },
    }
    no_sales = engine.run_job(
        snap,
        engine.what_if,
        profitable_sell_data,
        {
            "most_profit": False,
            "sell_excess_kwh_available": False,
            "force_powerwall_max_hours_old_discharge": False,
            "discharge_before_solar": False,
            "grid_charge_to_sell": False,
        },
    )
    assert no_sales.error is None, no_sales.error
    assert no_sales.value["scenario"]["profit"] < no_sales.value["current"]["profit"]

    eds_buy_id, eds_sell_id = "sensor.eds_buy", "sensor.eds_sell"
    provider_stats = {
        **data["stats"],
        buy_id: [(ts, value) for ts, value in data["stats"][buy_id] if ts >= timestamps[24]],
        sell_id: [(ts, value) for ts, value in data["stats"][sell_id] if ts >= timestamps[24]],
        eds_buy_id: [(ts, 1.0) for ts in timestamps],
        eds_sell_id: [(ts, 0.8) for ts in timestamps],
    }
    eds_provider = {
        "name": "Energi Data Service",
        "buy_entity_id": eds_buy_id,
        "sell_entity_id": eds_sell_id,
        "sell_fee": 0.03,
        "sell_tariff_history": [
            (
                timestamps[0],
                {
                    "additional_tariffs": {
                        "transmissions_nettarif": 0.1,
                        "systemtarif": 0.1,
                        "elafgift": 0.5,
                    },
                    "tariffs": {str(hour): 0.2 for hour in range(24)},
                },
            ),
            (
                timestamps[24],
                {
                    "additional_tariffs": {
                        "transmissions_nettarif": 0.1,
                        "systemtarif": 0.1,
                        "elafgift": 0.8,
                    },
                    "tariffs": {str(hour): 0.3 for hour in range(24)},
                },
            ),
        ],
    }
    providers = [
        {"name": "Strømligning", "buy_entity_id": buy_id, "sell_entity_id": sell_id},
        eds_provider,
    ]
    provider_data = {**data, "stats": provider_stats, "price_providers": providers}
    # Strømligning has priority; Energi Data Service only fills the hours it lacks.
    fallback_result = engine.run_job(snap, engine.what_if, provider_data, {})
    assert fallback_result.error is None, fallback_result.error
    assert fallback_result.value["price_provider"] == "Strømligning, Energi Data Service"
    assert fallback_result.value["price_provider_hours"] == {
        "Strømligning": len(timestamps) - 24,
        "Energi Data Service": 24,
    }
    assert fallback_result.value["period"]["hours"] == len(timestamps)
    assert fallback_result.value["tariff_estimated_hours"] == 23
    assert fallback_result.value["tariff_unavailable_hours"] == 0
    priority_result = engine.run_job(
        snap,
        engine.what_if,
        {**provider_data, "stats": {**provider_stats, buy_id: data["stats"][buy_id], sell_id: data["stats"][sell_id]}},
        {},
    )
    assert priority_result.error is None, priority_result.error
    assert priority_result.value["price_provider_hours"] == {"Strømligning": len(timestamps)}

    eds_data = {**provider_data, "price_providers": [eds_provider]}
    provider_result = engine.run_job(snap, engine.what_if, eds_data, {})
    assert provider_result.error is None, provider_result.error
    assert provider_result.value["price_provider"] == "Energi Data Service"
    assert provider_result.value["period"]["hours"] == len(timestamps)
    assert provider_result.value["tariff_estimated_hours"] == len(timestamps) - 2
    assert provider_result.value["tariff_unavailable_hours"] == 0
    # Hours without known tariffs are left out entirely (no purchases without the matching sales).
    no_eds_tariffs = {**eds_provider, "sell_tariff_history": []}
    missing_tariffs = engine.run_job(
        snap,
        engine.what_if,
        {**provider_data, "price_providers": [providers[0], no_eds_tariffs]},
        {},
    )
    assert missing_tariffs.error is None, missing_tariffs.error
    assert missing_tariffs.value["tariff_unavailable_hours"] == 24
    assert missing_tariffs.value["period"]["hours"] == len(timestamps) - 24
    assert missing_tariffs.value["price_provider_hours"] == {"Strømligning": len(timestamps) - 24}
    only_missing = engine.run_job(
        snap, engine.what_if, {**eds_data, "price_providers": [no_eds_tariffs]}, {}
    )
    assert only_missing.error is not None
    # A raw Energi Data Service price (tariffs disabled) needs no tariff history.
    raw_eds = engine.run_job(
        snap,
        engine.what_if,
        {**eds_data, "price_providers": [{**no_eds_tariffs, "sell_includes_tariffs": False}]},
        {},
    )
    assert raw_eds.error is None, raw_eds.error
    assert raw_eds.value["period"]["hours"] == len(timestamps)
    assert raw_eds.value["tariff_unavailable_hours"] == 0
    assert raw_eds.value["tariff_estimated_hours"] == 0
    assert raw_eds.value["current"]["without"]["solar_income"] != 0.0
    # unknown selling costs are reported in the main result (not only for the modules), known ones are not
    assert raw_eds.value["sell_cost_unknown_hours"] == len(timestamps)
    known_costs = engine.run_job(
        snap,
        engine.what_if,
        {
            **eds_data,
            "price_providers": [{
                **no_eds_tariffs,
                "sell_includes_tariffs": False,
                "sell_costs": {"transmissions_nettarif": 0.1, "systemtarif": 0.1},
            }],
        },
        {},
    )
    assert known_costs.error is None, known_costs.error
    assert known_costs.value["sell_cost_unknown_hours"] == 0
    # A provider whose tariff sensors have no history falls back to the next provider.
    no_stromligning_tariffs = engine.run_job(
        snap,
        engine.what_if,
        {
            **provider_data,
            "price_providers": [
                {**providers[0], "sell_tariff_entity_ids": {"elafgift": "sensor.no_tax_history"}},
                eds_provider,
            ],
        },
        {},
    )
    assert no_stromligning_tariffs.error is None, no_stromligning_tariffs.error
    assert no_stromligning_tariffs.value["price_provider_hours"] == {"Energi Data Service": len(timestamps)}
    assert no_stromligning_tariffs.value["tariff_unavailable_hours"] == 0

    missing_indices = (12, 35)
    incomplete_stats = dict(data["stats"])
    for entity_id, gap_index in zip(
        (buy_id, ids["powerwall_watt_flow_entity_id"]), missing_indices
    ):
        incomplete_stats[entity_id] = [
            row for row in incomplete_stats[entity_id] if row[0] != timestamps[gap_index]
        ]
    incomplete = engine.run_job(
        snap, engine.what_if, {**data, "stats": incomplete_stats}, {}
    )
    assert incomplete.error is None, incomplete.error
    assert incomplete.value["period"]["hours"] == len(timestamps) - len(missing_indices)
    assert incomplete.value["period"]["start"] == datetime.datetime.fromtimestamp(
        timestamps[0], snap.tz
    ).replace(tzinfo=None).isoformat()
    assert incomplete.value["period"]["end"] == datetime.datetime.fromtimestamp(
        timestamps[-1], snap.tz
    ).replace(tzinfo=None).isoformat()
    statistics_per_hour = (
        unchanged.value["data_sources"]["long_term_statistics_samples"] // len(timestamps)
    )
    assert incomplete.value["data_sources"]["long_term_statistics_samples"] == (
        unchanged.value["data_sources"]["long_term_statistics_samples"]
        - statistics_per_hour * len(missing_indices)
    )


def test_start_energy_is_a_cost_of_the_bill_with_the_battery_in_the_what_if() -> None:
    """start_energy_as_cost: the energy at the start is not free in the bill with the battery; the profit is the same."""
    from custom_components.battmind.engine.optimizer import breakdown

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 2.0, 0.0), OptimizerHour(2, 1.0, 0.5, 0.0, 3.0)]
    actions = ["grid_charging", "force_discharge", "discharge_allowed"]
    plain = breakdown(hours, 50.0, CFG, actions, 1.0)
    cost = breakdown(hours, 50.0, CFG, actions, 1.0, start_energy_as_cost=True)
    start_value = (50.0 - CFG.level_min) * CFG.battery_size / 100.0 * 1.0

    assert cost["profit"] == pytest.approx(plain["profit"], abs=0.02)
    assert cost["without"]["energy_value"] == 0.0
    assert cost["without"]["bill"] == pytest.approx(cost["without"]["house_cost"] + cost["without"]["earned"], abs=0.02)
    assert cost["with"]["start_value"] == pytest.approx(start_value, abs=0.01)
    assert cost["with"]["bill"] == pytest.approx(plain["with"]["bill"] + start_value, abs=0.02)
    for column in (cost["without"], cost["with"]):
        total = column["paid"] + column["earned"] + column["wear"] + column["energy_value"] + column["start_value"]
        assert total == pytest.approx(column["bill"], abs=0.03)
    # the live overview is unchanged: no start_value item
    assert "start_value" not in plain["with"]

    # a bigger battery that starts full does not get its extra start energy for free
    big = breakdown(hours, 100.0, CFG, ["discharge_allowed"] * 3, 1.0, start_energy_as_cost=True)
    small = breakdown(hours, CFG.level_min, CFG, ["discharge_allowed"] * 3, 1.0, start_energy_as_cost=True)
    assert big["with"]["start_value"] > small["with"]["start_value"] == 0.0


@pytest.mark.parametrize(("car", "from_sun"), [(0.0, True), (3000.0, False)], ids=["the house alone", "with an ignored car"])
def test_what_if_gives_the_sun_to_the_whole_house_before_the_battery(car: float, from_sun: bool) -> None:
    """The house always takes first: with 1000 W in the house 1500 W of the 2500 W midday sun is left for the battery, but
    not when an ignored consumer of 3000 W is behind the meter too."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {}, solar=True)
    data = _what_if_data(engine)
    consumption = engine.config["home"]["entity_ids"]["power_consumption_entity_id"]
    sell = [(ts, 0.1) for ts, _price in data["stats"]["sensor.historical_sell"]]  # not worth selling: the battery stores the sun
    data["stats"]["sensor.historical_sell"] = sell
    data["stats"]["sensor.historical_buy"] = [(ts, 2.5) for ts, _price in data["stats"]["sensor.historical_buy"]]
    engine.config["home"]["entity_ids"]["ignore_consumption_from_entity_ids"] = ["sensor.car"]
    data["stats"][consumption] = [(ts, 1000.0 + car) for ts, _watt in data["stats"][consumption]]
    data["stats"]["sensor.car"] = [(ts, car) for ts, _watt in data["stats"][consumption]]
    result = engine.run_job(realistic_snapshot(now, 40, {}), engine.what_if, data, {})
    assert result.error is None, result.error
    assert (result.value["scenario"]["charged_solar_kwh"] > 0.5) is from_sun, result.value["scenario"]["charged_solar_kwh"]


@pytest.mark.parametrize("optimizer_control", [True, False])
def test_what_if_zero_battery_is_no_storage(optimizer_control: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": optimizer_control}
    engine, _ = planned(3, 40, settings, solar=True)
    live = deepcopy((engine.plan, engine.charge_hours, engine.optimizer_shadow, engine.shadow_plan_actions))
    data = _what_if_data(engine)
    for series in data["stats"].values():
        del series[5]
    reports = []
    monkeypatch.setattr(what_if_module, "PROGRESS_INTERVAL", 0.0)
    result = engine.run_job(
        realistic_snapshot(now, 40, settings),
        engine.what_if,
        data,
        {"battery_size": 0, "starting_level": 40, "wear_cost_per_kwh": 0.5},
        progress=reports.append,
    )

    assert result.error is None, result.error
    simulation = result.value
    scenario = simulation["scenario"]
    assert simulation["assumptions"]["battery_size"] == 0
    assert simulation["assumptions"]["starting_level"] == scenario["end_level"] == 0
    assert scenario["with"] == scenario["without"]
    assert scenario["with"]["house_kwh"] > 0
    assert scenario["with"]["solar_kwh"] > 0
    assert scenario["with"]["solar_income"] < 0
    assert scenario["profit"] == scenario["profit_per_kwh"] == 0
    assert scenario["charged_grid_kwh"] == scenario["charged_solar_kwh"] == scenario["delivered_house_kwh"] == 0
    assert scenario["with"]["sold_kwh"] == scenario["with"]["wear"] == scenario["with"]["energy_value"] == 0
    assert sum(month["hours"] for month in scenario["months"].values()) == 47
    assert sum(month["bill"] for month in scenario["months"].values()) == pytest.approx(scenario["with"]["bill"], abs=0.02)
    assert sum(month["profit"] for month in scenario["months"].values()) == 0
    assert simulation["difference"]["profit"] == pytest.approx(-simulation["current"]["profit"])
    assert simulation["difference"]["bill"] == pytest.approx(
        scenario["with"]["bill"] - simulation["current"]["with"]["bill"], abs=0.01
    )
    assert reports[-1]["percent"] == 100
    assert (engine.plan, engine.charge_hours, engine.optimizer_shadow, engine.shadow_plan_actions) == live


def test_what_if_without_solar_charging_never_charges_from_the_solar_surplus() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": True}
    engine, _ = planned(3, 40, settings, solar=True)
    data = _what_if_data(engine)
    # a low sell price: storing the midday sun for the expensive evening pays
    data["stats"]["sensor.historical_sell"] = [(ts, 0.3) for ts, _ in data["stats"]["sensor.historical_sell"]]
    result = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {"solar_charging": False})
    assert result.error is None, result.error
    simulation = result.value
    # the current setup charges from the midday sun, the scenario sells all of the surplus
    assert simulation["current"]["charged_solar_kwh"] > 0
    assert simulation["scenario"]["charged_solar_kwh"] == 0
    assert simulation["scenario"]["with"]["solar_kwh"] == simulation["scenario"]["without"]["solar_kwh"]
    assert simulation["scenario"]["with"]["solar_income"] == simulation["scenario"]["without"]["solar_income"]


@pytest.mark.parametrize("action", ["grid_charging", "force_discharge", "discharge_allowed"])
@pytest.mark.parametrize("sell,expected", [(1.0, 4.0), (-1.0, 8.0)])
def test_what_if_zero_battery_hour_uses_actual_prices(action: str, sell: float, expected: float) -> None:
    cfg = deepcopy(CFG)
    cfg.battery_size = 0.0
    details = {}
    result = step_hour(OptimizerHour(0, 3.0, sell, 2.0, 2.0), 50.0, action, cfg, details=details)

    assert result == (0.0, expected, 0.0, 0.0)
    assert details == {"solar_in": 0.0, "house": 0.0, "sold": 0.0, "grid": 0.0, "delivered": 0.0}


@pytest.mark.parametrize("optimizer_control", [True, False])
def test_what_if_replays_the_planner_without_touching_the_live_engine(optimizer_control: bool) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": optimizer_control}
    engine, _ = planned(3, 40, settings, solar=True)
    live = deepcopy((engine.plan, engine.charge_hours, engine.optimizer_shadow, engine.shadow_plan_actions))
    history = deepcopy(engine.charging_history_db)
    result = engine.run_job(
        realistic_snapshot(now, 40, settings), engine.what_if, _what_if_data(engine), {"optimizer_control": not optimizer_control}
    )

    assert result.error is None, result.error
    simulation = result.value
    current_mode, scenario_mode = ("optimizer", "rules") if optimizer_control else ("rules", "optimizer")
    assert simulation["current_assumptions"]["control_mode"] == current_mode
    assert simulation["assumptions"]["control_mode"] == scenario_mode
    assert simulation["assumptions"]["rules"]["optimizer_control"] is not optimizer_control
    for column in ("current", "scenario"):
        # the cheap nights are used for the expensive days
        assert simulation[column]["charged_grid_kwh"] > 0.0
        assert simulation[column]["profit"] > 0.0
    assert (engine.plan, engine.charge_hours, engine.optimizer_shadow, engine.shadow_plan_actions) == live
    assert engine.charging_history_db == history


@pytest.mark.parametrize("optimizer_control", [True, False])
def test_what_if_excluded_sell_hours_stop_the_sales(optimizer_control: bool) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": optimizer_control}
    engine, _ = planned(3, 40, settings, solar=True)
    result = engine.run_job(
        realistic_snapshot(now, 40, settings),
        engine.what_if,
        _what_if_data(engine),
        {"exclude_sell_hours": ",".join(str(hour) for hour in range(24))},
    )

    assert result.error is None, result.error
    simulation = result.value
    assert simulation["current"]["with"]["sold_kwh"] > 0.0
    assert simulation["scenario"]["with"]["sold_kwh"] == 0.0
    assert simulation["assumptions"]["exclude_sell_hours"] == ",".join(str(hour) for hour in range(24))



def test_what_if_reports_the_progress_at_most_every_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": False}
    engine, _ = planned(3, 40, settings, solar=True)
    data = _what_if_data(engine)

    reports: list[dict] = []
    monkeypatch.setattr(what_if_module, "PROGRESS_INTERVAL", 0.0)
    result = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {"most_profit": False}, progress=reports.append)
    assert result.error is None, result.error
    assert reports and {report["steps"] for report in reports} == {2}
    assert [report["percent"] for report in reports] == sorted(report["percent"] for report in reports)
    assert reports[-1] == {"percent": 100, "step": 2, "steps": 2, "hours": 48, "total_hours": 48}

    reports.clear()
    monkeypatch.setattr(what_if_module, "PROGRESS_INTERVAL", 3600.0)
    result = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {}, progress=reports.append)
    assert result.error is None, result.error
    # only the first plan: the simulation has started
    assert len(reports) == 1 and reports[0]["step"] == 1 and reports[0]["steps"] == 1


def test_what_if_estimates_the_requested_period_apart_from_the_simulated_result() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": False}
    engine, _ = planned(3, 40, settings, solar=True)
    data = _what_if_data(engine)  # 2 days of history
    complete = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {"battery_size": 20}).value

    # the whole requested period has data: nothing is missing, nothing is estimated
    data["requested_period"] = _requested_period(2, 2)
    result = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {"battery_size": 20})
    assert result.error is None, result.error
    assert result.value["coverage"] is None and result.value["estimate"] is None

    data["requested_period"] = _requested_period(3, 3)
    result = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {"battery_size": 20})
    assert result.error is None, result.error
    simulation = result.value
    # the simulated (reliable) results don't change
    for column in ("current", "scenario"):
        assert simulation[column] == complete[column]
        # the months add up to the profit and the bill with the battery
        assert simulation[column]["months"] == {
            "2026-10": {
                "hours": 48,
                "profit": pytest.approx(simulation[column]["profit"], abs=0.02),
                "bill": pytest.approx(simulation[column]["with"]["bill"], abs=0.02),
                "wear": pytest.approx(simulation[column]["with"]["wear"], abs=0.02),
            }
        }
    coverage = simulation["coverage"]
    assert coverage["requested_days"] == 3 and coverage["requested_hours"] == 72
    assert coverage["missing_hours"] == 24 and coverage["missing_before_hours"] == 24 and coverage["gap_hours"] == 0
    assert coverage["limited_by"]["first"] == "2026-10-20T00:00:00"
    assert coverage["months"] == {"2026-10": {"requested_hours": 72, "simulated_hours": 48}}
    estimate = simulation["estimate"]
    assert estimate["estimated_hours"] == 24 and estimate["estimated_from_other_months"] == []
    for column in ("current", "scenario"):
        bill = simulation[column]["with"]["bill"]
        assert estimate[column]["bill"] == bill
        # the missing day gets the average bill per hour of the same month
        assert estimate[column]["estimated"] == pytest.approx(simulation[column]["months"]["2026-10"]["bill"] / 2, abs=0.01)
        assert estimate[column]["total"] == pytest.approx(bill + estimate[column]["estimated"], abs=0.01)
    assert estimate["difference"] == pytest.approx(estimate["scenario"]["total"] - estimate["current"]["total"], abs=0.01)

    # less than half of the requested hours: the missing data is reported but not estimated
    data["requested_period"] = _requested_period(5, 5)
    simulation = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {}).value
    assert simulation["coverage"]["missing_hours"] == 72
    assert simulation["estimate"] is None


def test_what_if_months_add_up_with_a_starting_level_and_a_gap() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": False}
    engine, _ = planned(3, 40, settings, solar=True)
    data = _what_if_data(engine, days=3)
    consumption_id = engine.config["home"]["entity_ids"]["power_consumption_entity_id"]
    # a 4 hour gap: the second run starts again at the minimum level
    data["stats"][consumption_id] = [row for index, row in enumerate(data["stats"][consumption_id]) if not 30 <= index < 34]
    result = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {"starting_level": 60})
    assert result.error is None, result.error
    for column in ("current", "scenario"):
        months = result.value[column]["months"].values()
        assert sum(month["hours"] for month in months) == 68
        assert sum(month["profit"] for month in months) == pytest.approx(result.value[column]["profit"], abs=0.05)
        assert sum(month["bill"] for month in months) == pytest.approx(result.value[column]["with"]["bill"], abs=0.05)
        # the energy at the start is a cost of the bill with the battery, not a credit of the bill without it
        without, with_battery = result.value[column]["without"], result.value[column]["with"]
        assert without["energy_value"] == 0 and without["start_value"] == 0
        assert with_battery["start_value"] > 0
        assert with_battery["bill"] == pytest.approx(
            with_battery["paid"] + with_battery["earned"] + with_battery["wear"]
            + with_battery["energy_value"] + with_battery["start_value"], abs=0.05
        )
        assert result.value[column]["profit"] == pytest.approx(without["bill"] - with_battery["bill"], abs=0.05)


def test_replay_plans_when_the_prices_of_the_next_day_are_published() -> None:
    morning = datetime.datetime(2026, 10, 22, 5)
    assert _known_until(morning) == datetime.datetime(2026, 10, 23)
    assert _next_planning(morning) == datetime.datetime(2026, 10, 22, 13)
    afternoon = datetime.datetime(2026, 10, 22, 13)
    assert _known_until(afternoon) == datetime.datetime(2026, 10, 24)
    assert _next_planning(afternoon) == datetime.datetime(2026, 10, 23, 13)


def test_what_if_with_the_rules_in_control_builds_the_overview_without_errors(caplog: pytest.LogCaptureFixture) -> None:
    """With the rules in control the overview asks the price provider where a charge period ends (also in a replay)."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"optimizer_control": False}
    engine, _ = planned(3, 40, settings, solar=True)
    data = _what_if_data(engine)
    caplog.clear()

    result = engine.run_job(realistic_snapshot(now, 40, settings), engine.what_if, data, {})

    assert result.error is None, result.error
    assert result.value["current"]["charged_grid_kwh"] > 0  # there are charge hours to show
    assert [record.getMessage() for record in caplog.records if record.levelname == "ERROR"] == []


def test_what_if_months_carry_the_wear_of_the_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    estimate, seen = what_if_module._module_annual_estimate, []

    def capture(period, tz, timestamps, cases, *args, **kwargs):
        seen.extend(cases)
        return estimate(period, tz, timestamps, cases, *args, **kwargs)

    for module in (what_if_module, what_if_annual):
        monkeypatch.setattr(module, "_module_annual_estimate", capture)
    result = engine.run_job(
        realistic_snapshot(now, 40, {"optimizer_control": True}),
        engine.what_if, deepcopy(data), {"wear_cost_per_kwh": 0.05},
        module_comparison={"module_capacity": 2.5, "module_price": 1000.0, "module_count": 1},
    )

    assert result.error is None, result.error
    months = seen[0][2]  # the current capacity with the same settings as the scenario
    assert result.value["scenario"]["with"]["wear"] > 0
    assert sum(month["wear"] for month in months.values()) == pytest.approx(
        result.value["scenario"]["with"]["wear"], abs=0.01 * (len(months) + 1)
    )


def test_what_if_gives_the_payback_of_the_current_battery_without_extra_simulations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    end = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
    start = end - 365 * 86400
    data["requested_period"] = {"start": start, "end": end}
    for key, series in data["stats"].items():
        data["stats"][key] = [(start + i * 3600, series[i % len(series)][1]) for i in range(365 * 24)]
    real_replay, replays = what_if_module.replay_history, []

    def short_replay(engine_class, config, prefix, texts, settings, tz, hours, sell, level, progress, cancel_check):
        replays.append(1)
        return real_replay(engine_class, config, prefix, texts, settings, tz, hours[:48], sell, level, progress, cancel_check)

    monkeypatch.setattr(what_if_module, "replay_history", short_replay)
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(3, 30)), 40, {"optimizer_control": True})

    def run(**kwargs) -> dict:
        replays.clear()
        result = engine.run_job(snap, engine.what_if, deepcopy(data), {"wear_cost_per_kwh": 0.05}, **kwargs)
        assert result.error is None, result.error
        return result.value

    plain = run()
    simulations = len(replays)
    priced = run(current_battery_cost=30000.0)
    assert len(replays) == simulations and "current_payback" not in plain
    assert priced["current"] == plain["current"] and priced["scenario"] == plain["scenario"]
    payback = priced["current_payback"]
    current = priced["current"]
    assert payback["method"] == "strict" and payback["cost"] == 30000.0
    assert payback["annual_wear"] == pytest.approx(current["with"]["wear"], abs=0.1)
    assert payback["annual_saving_before_wear"] == pytest.approx(payback["annual_gain"] + payback["annual_wear"], abs=0.01)
    assert payback["payback_before_wear_years"] == round(30000.0 / payback["annual_saving_before_wear"], 2)
    # with the module comparison its table has the payback
    both = run(
        current_battery_cost=30000.0, module_comparison={"module_capacity": 2.5, "module_price": 1000, "module_count": 1}
    )
    assert "current_payback" not in both

    failed = engine.run_job(snap, engine.what_if, deepcopy(data), {}, current_battery_cost=-1.0)
    assert failed.error is not None
