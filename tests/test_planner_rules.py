"""The newer planner rules and the whole horizon optimiser (shadow plan)."""
from __future__ import annotations

import datetime
import math
import re
import sys
from copy import deepcopy

import pytest

from custom_components.battmind.const import CHARGING_TYPES, build_config
from custom_components.battmind.engine import BattMindEngine, Snapshot
from custom_components.battmind.engine.optimizer import (
    RULE_SWITCHES,
    OptimizerConfig,
    OptimizerHour,
    OptimizerResult,
    explain,
    optimize,
    sale_use_prices,
    simulate,
    step_hour,
)
from custom_components.battmind.engine.planner.replay import _known_until, _next_planning, _segments
from custom_components.battmind.engine.planner import what_if as what_if_module
from custom_components.battmind.engine.planner.what_if import (
    _annualized_module_gain,
    _module_annual_estimate,
    _module_annualization,
    _module_dst_resets,
    _module_payback,
    MAX_TARIFF_DISTANCE_DAYS,
    _nearest_eds_tariffs,
    _reference_months,
    _same_hour_value,
)
from custom_components.battmind.prices.base import calculate_sell_price

from .test_engine import DAY, OPTIONS, SOLAR_SURPLUS, TEXTS, TZ, _power_values_db, charge_hours, snapshot

NEGATIVE_HOURS = (1, 2, 3, 12, 13)
OFF = {
    "optimizer_control": False,
    "cheapest_hour_fill_planner": False,
    "needed_before_max_level_planner": False,
    "only_discharge_on_profit": False,
}


def test_module_annualization_requires_monthly_utc_coverage() -> None:
    start = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
    full_year = [start + hour * 3600 for hour in range(365 * 24)]
    period = {"start": start, "end": start + 365 * 86400}
    annualization = _module_annualization(full_year, period, datetime.timezone.utc)
    assert annualization["minimum_matched_hours"] == 7887
    assert annualization["available"] is True
    assert annualization["matched_hours"] == 8760
    assert annualization["represented_months"] == list(range(1, 13))


def _annual_estimate_fixture(hours: int):
    start = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
    period = {"start": start, "end": start + 365 * 86400}
    timestamps = [start + hour * 3600 for hour in range(hours)]
    monthly_hours: dict[str, int] = {}
    for timestamp in timestamps:
        key = datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).strftime("%Y-%m")
        monthly_hours[key] = monthly_hours.get(key, 0) + 1
    return period, timestamps, monthly_hours


def _annual_estimate_cases(monthly_hours: dict[str, int], rates: list[float]):
    cases = []
    for module_count, rate in enumerate(rates):
        months = {
            key: {"hours": count, "profit": count * rate, "bill": 0.0}
            for key, count in monthly_hours.items()
        }
        cases.append((module_count, float(module_count), months, sum(item["profit"] for item in months.values())))
    return cases


def _annual_estimate(period, timestamps, monthly_hours, rates, module_price=100.0):
    annualization = _module_annualization(
        timestamps, period, datetime.timezone.utc
    )
    return _module_annual_estimate(
        period,
        datetime.timezone.utc,
        timestamps,
        _annual_estimate_cases(monthly_hours, rates),
        annualization,
        module_price,
        missing_sell_price=False,
        missing_sell_cost=False,
    )


def test_module_annual_estimate_accepts_half_coverage_and_reports_seasonal_references() -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(365 * 24 // 2)

    annual = _annual_estimate(period, timestamps, monthly_hours, [1.0, 2.0])

    assert annual["method"] == "estimated"
    assert annual["status_reason"] is None
    assert annual["coverage"]["matched_hours"] == 4380
    assert annual["coverage"]["ratio"] == 0.5
    assert annual["provenance"]["estimated_hours"] == 4380
    assert annual["uncertainty"]["estimated_share"] == 0.5
    assert annual["provenance"]["reference_months"]["2025-07"] == [6]
    assert "2025-07" in annual["provenance"]["estimated_from_other_months"]
    assert annual["rows"][1]["annual_profit"]["estimated"] - annual["rows"][0]["annual_profit"]["estimated"] == 4380
    assert annual["rows"][1]["cumulative_vs_baseline"]["annual_gain"] == 8760
    assert annual["rows"][0]["annual_bill"] == {"without": 8760.0, "with": 0.0}
    assert annual["rows"][1]["annual_bill"] == {"without": 8760.0, "with": -8760.0}


def test_module_annual_estimate_rejects_less_than_half_coverage() -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(365 * 24 // 2 - 1)

    annual = _annual_estimate(period, timestamps, monthly_hours, [1.0, 2.0])

    assert annual["method"] == "unavailable"
    assert annual["status_reason"] == "insufficient_coverage"
    assert annual["provenance"]["estimated_hours"] == 0
    assert annual["rows"][1]["cumulative_vs_baseline"]["annual_gain"] is None


def test_module_annual_estimate_does_not_extrapolate_a_shorter_period() -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(30 * 24)
    period["end"] = period["start"] + 30 * 86400

    annual = _annual_estimate(period, timestamps, monthly_hours, [1.0, 2.0])

    assert annual["method"] == "unavailable"
    assert annual["status_reason"] == "partial_year"
    assert annual["window"]["expected_hours"] == 0
    assert annual["provenance"]["estimated_hours"] == 0


def test_module_annual_estimate_differences_estimated_scenarios_before_payback() -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(365 * 24 // 2)

    annual = _annual_estimate(period, timestamps, monthly_hours, [3.0, 2.0, 4.0])
    rows = annual["rows"]

    assert [row["module_count"] for row in rows] == [0, 1, 2]
    assert rows[1]["cumulative_vs_baseline"]["annual_gain"] < 0
    assert rows[1]["cumulative_vs_baseline"]["payback_years"] is None
    assert rows[1]["marginal_vs_previous"]["annual_gain"] < 0
    assert rows[1]["marginal_vs_previous"]["payback_years"] is None
    assert rows[2]["cumulative_vs_baseline"]["annual_gain"] > 0
    assert rows[2]["marginal_vs_previous"]["annual_gain"] > 0
    assert rows[2]["cumulative_cost"] == 200.0
    assert rows[2]["cumulative_vs_baseline"]["annual_gain"] == pytest.approx(
        rows[1]["cumulative_vs_baseline"]["annual_gain"]
        + rows[2]["marginal_vs_previous"]["annual_gain"]
    )


def test_module_annual_estimate_zero_increment_has_no_payback() -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(365 * 24 // 2)

    annual = _annual_estimate(period, timestamps, monthly_hours, [1.0, 1.0])

    assert annual["rows"][1]["marginal_vs_previous"]["annual_gain"] == 0
    assert annual["rows"][1]["marginal_vs_previous"]["payback_years"] is None


def test_module_annual_estimate_strict_full_year_uses_existing_annualization() -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(365 * 24)

    annual = _annual_estimate(period, timestamps, monthly_hours, [1.0, 2.0])

    assert annual["method"] == "strict"
    assert annual["provenance"]["estimated_hours"] == 0
    assert annual["uncertainty"]["estimated_share"] == 0
    assert annual["rows"][1]["marginal_vs_previous"]["annual_gain"] == (
        annual["rows"][1]["annual_profit"]["total"] - annual["rows"][0]["annual_profit"]["total"]
    )
    assert annual["rows"][1]["cumulative_vs_baseline"]["annual_gain"] == (
        annual["rows"][1]["marginal_vs_previous"]["annual_gain"]
    )
    assert annual["rows"][1]["marginal_vs_previous"]["payback_years"] == _module_payback(
        100.0, annual["rows"][1]["marginal_vs_previous"]["annual_gain"]
    )


def test_module_annual_estimate_fills_small_monthly_gaps_even_when_strict_coverage_passes() -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(365 * 24)
    missing = {
        timestamp for timestamp in timestamps
        if datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).day == 1
        and datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).hour == 0
    }
    timestamps = [timestamp for timestamp in timestamps if timestamp not in missing]
    monthly_hours: dict[str, int] = {}
    for timestamp in timestamps:
        key = datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).strftime("%Y-%m")
        monthly_hours[key] = monthly_hours.get(key, 0) + 1
    annualization = _module_annualization(timestamps, period, datetime.timezone.utc)
    assert annualization["available"] is True
    cases = _annual_estimate_cases(monthly_hours, [1.0, 2.0])
    annual = _module_annual_estimate(
        period, datetime.timezone.utc, timestamps, cases, annualization, 100.0, False, False,
    )
    assert annual["method"] == "estimated"
    assert annual["provenance"]["estimated_hours"] == 12
    assert annual["rows"][1]["annual_profit"]["estimated"] == 24.0
    assert annual["rows"][1]["marginal_vs_previous"]["annual_gain"] == 8760.0


@pytest.mark.parametrize(
    ("missing_sell_price", "missing_sell_cost", "reason"),
    [(True, False, "missing_sell_price"), (False, True, "missing_sell_cost")],
)
def test_module_annual_estimate_never_fills_missing_sell_valuation(
    missing_sell_price: bool, missing_sell_cost: bool, reason: str,
) -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(365 * 24 // 2)
    annualization = _module_annualization(
        timestamps,
        period,
        datetime.timezone.utc,
        missing_sell_price=missing_sell_price,
        missing_sell_cost=missing_sell_cost,
    )

    annual = _module_annual_estimate(
        period,
        datetime.timezone.utc,
        timestamps,
        _annual_estimate_cases(monthly_hours, [1.0, 2.0]),
        annualization,
        100.0,
        missing_sell_price=missing_sell_price,
        missing_sell_cost=missing_sell_cost,
    )

    assert annual["method"] == "unavailable"
    assert annual["status_reason"] == reason
    assert annual["rows"][1]["annual_profit"]["total"] is None
    assert annual["rows"][1]["cumulative_vs_baseline"]["annual_gain"] is None


def test_module_annualization_strict_eligibility_details() -> None:
    start = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
    full_year = [start + hour * 3600 for hour in range(365 * 24)]
    period = {"start": start, "end": start + 365 * 86400}
    assert _annualized_module_gain(125.0, 8760, True) == 125.0
    assert _annualized_module_gain(125.0, 4380, True) == 250.0
    assert _annualized_module_gain(-25.0, 8760, True) == -25.0
    assert _module_payback(1000, 250) == 4.0
    assert _module_payback(0, 250) == 0.0
    assert _module_payback(1000, 0) is None
    assert _module_payback(1000, -25) is None
    assert _module_payback(1000, None) is None

    hours_without_december = full_year[:334 * 24]
    missing_month = _module_annualization(hours_without_december, period, datetime.timezone.utc)
    assert missing_month["matched_hours"] >= 7884
    assert missing_month["represented_months"] == list(range(1, 12))
    assert missing_month["available"] is False
    assert missing_month["reason"] == "insufficient_monthly_coverage"
    assert _annualized_module_gain(125.0, len(hours_without_december), False) is None
    # January has 744 hours: 670 passes 90%, 669 fails despite > 7884 overall.
    for missing, available in ((74, True), (75, False)):
        result = _module_annualization(full_year[missing:], period, datetime.timezone.utc)
        assert result["available"] is available
        assert result["months"]["2025-01"]["matched_hours"] == 744 - missing
    assert _module_annualization(full_year + [full_year[0]], period, datetime.timezone.utc)["reason"] == "unexpected_timestamps"
    assert _module_annualization(full_year + [start - 3600], period, datetime.timezone.utc)["reason"] == "unexpected_timestamps"
    assert _module_annualization(full_year, None, datetime.timezone.utc)["reason"] == "missing_requested_period"
    assert _module_annualization(full_year, {"start": start, "end": start + 364 * 86400}, datetime.timezone.utc)["reason"] == "partial_year"
    assert _module_annualization(full_year, period, datetime.timezone.utc, True)["reason"] == "missing_sell_price"
    assert _module_annualization(full_year, period, datetime.timezone.utc, missing_sell_cost=True)["reason"] == "missing_sell_cost"
    assert _module_annualization(full_year, period, datetime.timezone.utc, True, True)["reason"] == "missing_sell_price"
    # A ten-hour partial end month makes the exact 90% boundary testable.
    edge = datetime.datetime(2025, 1, 31, 14, tzinfo=datetime.timezone.utc).timestamp()
    edge_period = {"start": edge, "end": edge + 365 * 86400}
    edge_hours = [edge + i * 3600 for i in range(365 * 24)]
    assert _module_annualization(edge_hours[1:], edge_period, datetime.timezone.utc)["available"] is True
    assert _module_annualization(edge_hours[2:], edge_period, datetime.timezone.utc)["reason"] == "insufficient_monthly_coverage"


def test_module_annualization_rolling_leap_year_and_dst() -> None:
    start = datetime.datetime(2024, 3, 1, 12, tzinfo=datetime.timezone.utc).timestamp()
    period = {"start": start, "end": start + 365 * 86400}
    timestamps = [start + i * 3600 for i in range(365 * 24)]
    result = _module_annualization(timestamps, period, TZ)
    assert result["available"] is True
    assert len(result["months"]) == 13
    assert result["months"]["2024-03"]["expected_hours"] == 31 * 24 - 13 - 1
    assert result["months"]["2024-10"]["expected_hours"] == 31 * 24 + 1
    assert result["months"]["2025-02"]["expected_hours"] == 28 * 24
    assert _module_dst_resets(timestamps, TZ) == 2
    assert _module_dst_resets(timestamps, datetime.timezone.utc) == 0
    for transition in ((2024, 3, 31), (2024, 10, 27)):
        ts = datetime.datetime(*transition, tzinfo=datetime.timezone.utc).timestamp()
        local = [datetime.datetime.fromtimestamp(ts + i * 3600, TZ).replace(tzinfo=None) for i in range(2)]
        replay_hours = [OptimizerHour(t, 1, 1, 0, 0) for t in local]
        assert len(_segments(replay_hours)) == 2
        assert _module_dst_resets([ts, ts + 3600], TZ) == 1
    leap_start = datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
    leap_period = {"start": leap_start, "end": leap_start + 365 * 86400}
    leap = [leap_start + i * 3600 for i in range(365 * 24)]
    assert _module_annualization(leap, leap_period, datetime.timezone.utc)["months"]["2024-02"]["expected_hours"] == 29 * 24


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


def test_solar_charging_off_stops_the_solar_charging_of_the_executed_hours() -> None:
    hour = OptimizerHour(0, 1.0, 0.2, 0.0, 3.0)
    on_level, on_cost, _, _ = step_hour(hour, 50.0, "discharge_allowed", CFG)
    off_cfg = OptimizerConfig(**{**CFG.__dict__, "solar_charging": False})
    off_level, off_cost, _, _ = step_hour(hour, 50.0, "discharge_allowed", off_cfg)
    assert on_level > 50.0
    assert off_level == 50.0
    assert off_cost == pytest.approx(-3.0 * 0.2)  # all of the surplus is sold
    assert on_cost > off_cost


def realistic_snapshot(
    now: datetime.datetime, battery_level: float, settings: dict | None = None, negative: bool = False, price_fn=None, quarters: bool = False,
    features_off: bool = True,
) -> Snapshot:
    """Sell price = buy - 0.9; negative: buy -0.4 (sell -0.9) in NEGATIVE_HOURS today.

    price_fn(hour timestamp) -> buy price replaces the default price shape of every known day.
    quarters: every hour is four price periods of 15 minutes with the price of the hour.
    features_off: the switches that are on by default are pinned off (see snapshot() in test_engine.py)."""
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


def test_negative_prices_fill_the_battery() -> None:
    engine, _ = planned(0, 30, {**OFF, "negative_price_planner": True}, negative=True)
    hours = [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("negative_price_planner")]
    assert hours and {ts.hour for ts in hours} <= set(NEGATIVE_HOURS)
    assert max(sum(engine.plan[0]["battery_level_flow"][hour]) for hour in (1, 2, 3)) == pytest.approx(100.0, abs=1.0)


def _charge_tags_at_3(
    price_at_3: float, wear: float, rules_on: list[str], price_scale: float | None = None, base: float = 1.0, optimizer: bool = True
) -> list[list[str]]:
    """Rules that tag the charge hours of the optimiser's plan (optimiser on, prices `base` except `price_at_3` at 03:00)."""
    settings = {key: False for key in RULES_BESIDES_MOST_PROFIT} | {"optimizer_control": optimizer, "most_profit": False} | {rule: True for rule in rules_on}
    engine, _ = planned(
        0, 20, settings, days=1, price_fn=lambda ts: price_at_3 if ts.hour == 3 and ts.date() == DAY else base,
        options={"powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": wear, **({"price_scale": price_scale} if price_scale else {})},
    )
    return [[key for key in engine.charge_hours[ts] if key in RULES_BESIDES_MOST_PROFIT] for ts in charge_hours(engine)]


def test_a_sale_hour_is_not_also_held_back() -> None:
    """A sale hour is a discharge hour: when a selling rule sells in an hour that Profit only / Prioritise / Maximise
    profit held back, the hold is dropped (rule plan; duck prices, 0.50 wear, 30 % loss, 5 kWh)."""
    def duck(ts: datetime.datetime) -> float:
        return 0.2 if 10 <= ts.hour <= 15 else (2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9)

    engine, _ = planned(
        12, 30, {"optimizer_control": False}, solar=True, price_fn=duck,
        options={"powerwall_wear_cost_per_kwh": 0.5, "powerwall_charge_discharge_loss": 0.3, "powerwall_battery_size": 5.0},
    )
    sale_hours = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        plan = engine.plan[day]
        sold = {timestamp.hour for timestamp in plan["force_discharge_timestamps"]}
        sale_hours += len(sold)
        assert not sold & {timestamp.hour for timestamp in plan["blocked_discharge_timestamps"]}
        assert {timestamp.hour for timestamp in plan["discharge_timestamps"]} >= sold  # the battery covers the house in it
    assert sale_hours, "the scenario sells"


def test_with_a_reserve_no_selling_rule_sells_in_a_held_hour() -> None:
    """With a reserve for the house the selling rules leave the hours alone that Profit only / Prioritise hold back:
    the sale would make them discharge hours afterwards and the battery would end under the reserve (rule plan; duck
    prices, 5 kWh, 90 % start level, 50 % reserve)."""
    def duck(ts: datetime.datetime) -> float:
        return 0.2 if 10 <= ts.hour <= 15 else (2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9)

    engine, _ = planned(
        7, 90, {"optimizer_control": False, "usage_reserve": 50, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": True,
                "grid_charge_to_sell": True, "most_profit": True, "sell_excess_kwh_available": True},
        price_fn=duck, days=3, options={"powerwall_battery_size": 5.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.0},
    )
    sold = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        for timestamp in engine.plan[day]["force_discharge_timestamps"]:
            sold += 1
            assert sum(engine.plan[day]["battery_level_flow"][timestamp.hour]) >= 50 - 0.5, (day, timestamp.hour)
    assert sold, "the scenario sells"


@pytest.mark.parametrize("quarters", [False, True], ids=["hourly", "quarters"])
def test_selling_the_excess_keeps_the_reserve_at_every_sale_it_already_planned(quarters: bool) -> None:
    """Sell excess places the dearest periods first, so a sale it adds afterwards can lie before one it already placed:
    the earlier sale lowers the battery in the later hour too, and that hour must still end above the reserve (only Sell
    excess sells; duck prices, 5 kWh, 90 % start level, 50 % reserve)."""
    def duck(ts: datetime.datetime) -> float:
        return 0.2 if 10 <= ts.hour <= 15 else (2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9)

    engine, _ = planned(
        7, 90, {"optimizer_control": False, "usage_reserve": 50, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": True,
                "grid_charge_to_sell": False, "most_profit": False, "sell_excess_kwh_available": True},
        price_fn=duck, days=3, quarters=quarters,
        options={"powerwall_battery_size": 5.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.0},
    )
    sold = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        for timestamp in engine.plan[day]["force_discharge_timestamps"]:
            sold += 1
            assert sum(engine.plan[day]["battery_level_flow"][timestamp.hour]) >= 50 - 0.5, (day, timestamp)
    assert sold, "the scenario sells"


def test_selling_the_excess_keeps_the_reserve_at_a_sale_already_in_the_plan() -> None:
    """A sale of Sell excess also keeps the reserve at the end of every hour up to a sale already in the plan (an earlier
    day's pass or another rule) before the lowest point it sells down to: those hours are all above the reserve, so only
    the sale itself can take them under it. A sale after the lowest point (after the battery is charged again) does not
    hold it back."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.selling import FutureSelling

    start = datetime.datetime(2026, 10, 22)
    plan = {0: {"start_of_day": start, "battery_level_flow": {6: [80.0], 7: [60.0], 8: [70.0], 9: [52.0]},
                "force_discharge_timestamps": {start.replace(hour=7): {"kwh": 1.0}, start.replace(hour=9): {"kwh": 1.0}}}}
    ctx = SimpleNamespace(charging_plan=plan, percentage_to_kwh=lambda percent: percent / 10.0, efficiency=1.0)

    def usable(until: datetime.datetime) -> float:
        return FutureSelling.usable_until_sold(None, ctx, start.replace(hour=6), 50.0, {}, until)

    assert usable(start.replace(hour=8)) == pytest.approx(1.0)  # 60 % at 07:00, the sale already planned there
    assert usable(start.replace(hour=6)) == pytest.approx(3.0)  # the lowest point before 07:00: only its own hour


@pytest.mark.parametrize("quarters", [False, True])
def test_buy_to_sell_in_a_held_hour_shows_only_what_is_exported(quarters: bool) -> None:
    """A held hour (Prioritise) becomes a discharge hour after the rules, and the house takes its share of the discharge
    rate: the sale in the plan is what is left of the rate, not the whole rate (no reserve; prices change every hour)."""
    engine, _ = planned(
        0, 30, {"optimizer_control": False, "usage_reserve": 0, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": False,
                "grid_charge_to_sell": True, "most_profit": False, "sell_excess_kwh_available": False,
                # only buy to sell charges: the charging rules fill the battery in every cheap hour, leaving no room to buy for a sale
                "cheapest_hour_fill_planner": False, "most_expensive_planner": False, "needed_before_max_level_planner": False},
        price_fn=lambda ts: 0.3 if ts.hour % 2 == 0 else 2.2, days=2, quarters=quarters,
        options={"powerwall_battery_size": 10.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.3, "powerwall_discharging_power": 800},
    )
    rate = abs(engine.max_kwh_discharging)
    checked = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        plan = engine.plan[day]
        per_hour = {}
        for timestamp, sale in plan["force_discharge_timestamps"].items():
            per_hour[timestamp.hour] = per_hour.get(timestamp.hour, 0.0) + sale["kwh"]
        for hour, kwh in per_hour.items():
            house = plan["hour_cost_prediction"][engine.forecast_type].get(hour, {}).get("kwh", 0.0)
            assert kwh <= rate - house + 0.011, (day, hour, kwh, house)
            checked += 1
    assert checked, "the scenario sells"


MAXIMISE_PROFIT_PRICES = {
    "peaks": lambda ts: 1.0 + (0.8 if ts.hour in (8, 12, 18) else 0.0) + 0.05 * ts.hour,
    "duck": lambda ts: 0.2 if 10 <= ts.hour <= 15 else (2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9),
}


@pytest.mark.parametrize(("prices", "level", "reserve"), [("peaks", 80, 50), ("peaks", 55, 30), ("duck", 55, 50)])
def test_maximise_profit_does_not_sell_below_the_usage_reserve(prices: str, level: int, reserve: int) -> None:
    """Maximise profit counts the kWh the house has already used under the reserve: a sale hour doesn't end under it,
    and a sale that would is dropped, not made after the last attempt to shrink it (rule plan; 10 kWh, no loss, only
    Maximise profit sells)."""
    engine, _ = planned(
        7, level, {
            "optimizer_control": False, "most_profit": True, "usage_reserve": reserve, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": False,
            "discharge_before_solar": False, "sell_excess_kwh_available": False, "grid_charge_to_sell": False, "force_powerwall_max_hours_old_discharge": False,
            "most_expensive_planner": False,  # its daytime top-ups end the discharge period Maximise profit buys back in
        },
        price_fn=MAXIMISE_PROFIT_PRICES[prices], days=3,
        options={"powerwall_battery_size": 10.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.2},
    )
    sold = 0
    for day in (key for key in engine.plan if isinstance(key, int)):
        for timestamp in engine.plan[day]["force_discharge_timestamps"]:
            sold += 1
            assert sum(engine.plan[day]["battery_level_flow"][timestamp.hour]) >= reserve - 0.5, (day, timestamp.hour)
    assert sold, "Maximise profit sells in the scenario"


def test_allow_discharge_works_on_the_hour_with_15_minute_prices() -> None:
    """The timestamp of a charge or a sale can be a quarter of the hour: the hour decides (a charge in 10:30 stops the
    hour 10 from being allowed; a hold in 11:00 is dropped for a sale at 11:15, and the hour is listed once)."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.support import FutureSupport

    start = datetime.datetime.combine(DAY, datetime.time(0))
    data = {
        "charging_sessions": {start.replace(hour=10, minute=30): {}},
        "discharge_timestamps": [],
        "blocked_discharge_timestamps": {start.replace(hour=10): "hold", start.replace(hour=11): "hold"},
    }
    ctx = SimpleNamespace(charging_plan={0: data}, current_hour=start)
    support = FutureSupport()

    support.allow_discharge(ctx, start.replace(hour=10, minute=15))  # charged in this hour: nothing changes
    assert data["discharge_timestamps"] == [] and start.replace(hour=10) in data["blocked_discharge_timestamps"]

    support.allow_discharge(ctx, start.replace(hour=11, minute=15))
    support.allow_discharge(ctx, start.replace(hour=11, minute=45))
    assert data["discharge_timestamps"] == [start.replace(hour=11)]
    assert list(data["blocked_discharge_timestamps"]) == [start.replace(hour=10)]


@pytest.mark.parametrize(("reserve", "minimum", "held", "blocked"), [
    (50.0, 10.0, True, True),    # a reserve above the minimum level: a held hour is left alone
    (50.0, 10.0, False, False),  # not held
    (0.0, 10.0, True, False),    # no reserve: the sale wins over the hold
    (10.0, 10.0, True, False),   # a reserve at the minimum level is the same limit as none
])
def test_sale_blocked_by_hold_only_with_a_reserve_above_the_minimum_level(reserve: float, minimum: float, held: bool, blocked: bool) -> None:
    """Every selling rule asks this (Maximise profit, Sell excess, Buy to sell, Before the sun, Max. age); a price period
    of the hour (11:15) counts for the hold of the hour (11:00)."""
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.future.support import FutureSupport

    class Support(FutureSupport):
        def usage_reserve_level(self):
            return reserve

    hour = datetime.datetime.combine(DAY, datetime.time(11))
    data = {"blocked_discharge_timestamps": {hour: "hold"} if held else {}}
    ctx = SimpleNamespace(config={"solar": {"powerwall_battery_level_min": minimum}})
    assert Support().sale_blocked_by_hold(ctx, data, hour + datetime.timedelta(minutes=15)) is blocked


def test_a_charge_at_a_price_that_does_not_pay_without_use_is_not_a_negative_price_charge() -> None:
    """Negative prices only pays when price + loss + wear is below -0.01 (the rule's own limit). -0.10 with 0.50 wear
    costs +0.40 per kWh out of the battery: it is a charge for use, not a negative price."""
    # allowed by Cheapest periods: it is shown as that
    assert _charge_tags_at_3(-0.10, 0.50, ["negative_price_planner", "cheapest_hour_fill_planner"]) == [["cheapest_hour_fill_planner"]]
    # only Negative prices on: nothing is charged (it used to be charged and shown as a negative price)
    assert _charge_tags_at_3(-0.10, 0.50, ["negative_price_planner"]) == []
    # -1.0 with 0.10 wear pays on its own: still a negative price charge
    assert _charge_tags_at_3(-1.0, 0.10, ["negative_price_planner"]) == [["negative_price_planner"]]


def test_the_negative_price_limit_follows_the_currency_of_the_prices() -> None:
    """A kWh has to earn 0.01 kroner to be a negative price charge: -0.004 (rounded to 0.00 in kroner) does not, but it does
    in a currency worth a tenth (limit 0.001, prices rounded to 3 decimals)."""
    assert _charge_tags_at_3(-0.004, 0.0, ["negative_price_planner"], base=0.1) == []
    assert _charge_tags_at_3(-0.004, 0.0, ["negative_price_planner"], price_scale=0.1, base=0.1) == [["negative_price_planner"]]
    # the rules themselves (the optimiser off) have the same limit
    assert _charge_tags_at_3(-0.004, 0.0, ["negative_price_planner"], base=0.1, optimizer=False) == []
    assert _charge_tags_at_3(-0.004, 0.0, ["negative_price_planner"], price_scale=0.1, base=0.1, optimizer=False) == [["negative_price_planner"]]


def test_grid_charge_to_sell_buys_cheap_and_sells_expensive() -> None:
    engine, _ = planned(0, 5, {**OFF, "grid_charge_to_sell": True})
    bought = [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("grid_charge_to_sell")]
    sold = {ts: sale for ts, sale in sales(engine).items() if sale["title"] == "Sælger strøm købt billigt"}
    assert bought and sold
    assert all(sale["profit"] > 0.0 for sale in sold.values())
    assert min(sold) > min(bought)


def test_discharge_before_solar_when_the_solar_export_costs_money() -> None:
    """Solar surplus sold at -0.9 at noon: empty the battery in the morning so the sun has room."""
    engine, _ = planned(4, 95, {**OFF, "discharge_before_solar": True}, solar=True, negative=True)
    before_solar = [ts for ts, sale in sales(engine).items() if sale["title"] == "Sælger før solen fylder batteriet"]
    assert {ts.hour for ts in before_solar if ts.date() == DAY} == {9}


def test_discharge_before_solar_can_sell_after_sunrise_before_solar_refills_battery() -> None:
    """A 09:00 sale loses that hour's solar; later solar must refill it without crossing the 50 % reserve."""
    solar = [0.0] * 9 + [2.0, 5.0] + [0.0] * 13

    engine, _ = planned(
        9,
        60,
        {**_only("discharge_before_solar"), "usage_reserve": 50.0},
        solar=solar,
        price_fn=lambda ts: 4.0 if ts.date() == DAY and ts.hour == 9 else 1.0,
        options={
            "powerwall_battery_size": 10.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    before_solar = sales(engine)
    assert {ts.hour for ts in before_solar if ts.date() == DAY} == {9}
    assert next(iter(before_solar.values()))["kwh"] == pytest.approx(1.0)
    assert sum(engine.plan[0]["battery_level_flow"][9]) >= 50.0
    assert sum(engine.plan[0]["battery_level_flow"][10]) == pytest.approx(100.0)


def test_discharge_before_solar_keeps_reserve_until_next_day_refill() -> None:
    """A sale tonight must not spend energy needed to stay above the reserve until tomorrow's solar refill."""
    solar = [0.0] * 8 + [5.0, 5.0] + [0.0] * 14

    engine, _ = planned(
        20,
        100,
        {**_only("discharge_before_solar"), "usage_reserve": 50.0},
        solar=solar,
        days=2,
        price_fn=lambda ts: 4.0 if ts.date() == DAY and ts.hour == 21 else 1.0,
        options={
            "powerwall_battery_size": 15.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    assert not [ts for ts in sales(engine) if ts.date() == DAY]
    levels_before_refill = [sum(engine.plan[0]["battery_level_flow"][hour]) for hour in range(20, 24)]
    levels_before_refill += [sum(engine.plan[1]["battery_level_flow"][hour]) for hour in range(8)]
    assert min(levels_before_refill) == pytest.approx(45.0)
    assert max(sum(engine.plan[1]["battery_level_flow"][hour]) for hour in (8, 9)) == pytest.approx(100.0)


def test_discharge_before_solar_does_not_use_a_later_separate_solar_block() -> None:
    """Solar after a night without surplus cannot refill a sale attributed to today's full battery."""
    solar = [0.0] * 8 + [20.0, 2.0, 6.0] + [0.0] * 13

    engine, _ = planned(
        9,
        60,
        _only("discharge_before_solar"),
        solar=solar,
        days=2,
        price_fn=lambda ts: 4.0 if ts.date() == DAY and ts.hour == 9 else 1.0,
        options={
            "powerwall_battery_size": 20.0,
            "powerwall_charging_power_limit": 20000.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    assert sum(engine.plan[0]["battery_level_flow"][10]) == pytest.approx(100.0)
    assert not [ts for ts in sales(engine) if ts.date() == DAY]


def test_discharge_before_solar_stops_at_an_intermediate_grid_charge_with_quarter_prices() -> None:
    """A grid charge at 10:00 separates the valuable 09:00 sale from the 11:00 solar refill."""
    solar = [0.0] * 11 + [5.0, 5.0] + [0.0] * 11

    def price(timestamp: datetime.datetime) -> float:
        return 4.0 if timestamp.date() == DAY and timestamp.hour == 9 else -1.0 if timestamp.hour == 10 else 1.0

    engine, _ = planned(
        9,
        60,
        {**_only("discharge_before_solar"), "negative_price_planner": True},
        solar=solar,
        price_fn=price,
        quarters=True,
        options={
            "powerwall_battery_size": 10.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    assert any(timestamp.date() == DAY and timestamp.hour == 10 for timestamp in charge_hours(engine))
    assert not [timestamp for timestamp in sales(engine) if timestamp.date() == DAY and timestamp.hour == 9]


@pytest.mark.parametrize(("refill_hour", "expected_sale"), [(9, True), (10, False)])
def test_discharge_before_solar_uses_exact_24_hour_limit_with_quarter_prices(refill_hour: int, expected_sale: bool) -> None:
    """A solar refill exactly 24 hours later is allowed; 25 hours later is not."""
    zero = [0.0] * 24
    next_day = zero.copy()
    next_day[refill_hour] = 50.0
    next_day[refill_hour + 1] = 50.0
    solar_by_day = {day: next_day if day == 1 else zero.copy() for day in range(9)}

    engine, _ = planned(
        9,
        100,
        _only("discharge_before_solar"),
        solar=solar_by_day,
        days=2,
        price_fn=lambda ts: 4.0 if ts.date() == DAY and ts.hour == 9 else 1.0,
        quarters=True,
        options={
            "powerwall_battery_size": 100.0,
            "powerwall_charging_power_limit": 50000.0,
            "powerwall_charge_discharge_loss": 0.0,
            "powerwall_wear_cost_per_kwh": 0.0,
        },
    )

    sold_at_nine = any(timestamp.date() == DAY and timestamp.hour == 9 for timestamp in sales(engine))
    assert sold_at_nine is expected_sale


def _kwh_per_hour(engine: BattMindEngine) -> dict:
    """Planned grid kWh per clock hour (the periods of an hour together)."""
    per_hour: dict = {}
    for timestamp in charge_hours(engine):
        hour = timestamp.replace(minute=0)
        per_hour[hour] = per_hour.get(hour, 0.0) + engine.charge_hours[timestamp]["kWh"]
    return per_hour


def _only(rule: str) -> dict:
    return {key: False for key in RULES_BESIDES_MOST_PROFIT} | {"optimizer_control": False, "most_profit": False, rule: True}


@pytest.mark.parametrize("limit_watt", [2500.0, 3300.0])
def test_planned_charging_never_exceeds_the_charge_power(limit_watt: float) -> None:
    """The kWh left in an hour was rounded to 0.1 kWh, which rounds up (2.51 kWh in an hour at 2.5 kW)."""
    engine, _ = planned(0, 5, _only("most_expensive_planner"), options={"powerwall_charging_power_limit": limit_watt})
    per_hour = _kwh_per_hour(engine)
    assert per_hour
    assert max(per_hour.values()) <= limit_watt / 1000 + 1e-9


@pytest.mark.parametrize("rule", ["most_expensive_planner", "cheapest_hour_fill_planner", "grid_charge_to_sell"])
def test_planned_charging_with_15_minute_prices_stays_within_the_charge_power(rule: str) -> None:
    """Each price period takes its share of the charge power: the four periods of an hour together plan at most
    what the hour takes (a period used to be given what was left of the hour: up to 2.5 times the charge power)."""
    engine, _ = planned(3, 5, _only(rule), options={"powerwall_charging_power_limit": 1000.0}, quarters=True)
    per_hour = _kwh_per_hour(engine)
    assert per_hour and max(per_hour.values()) <= 1.0 + 1e-9
    assert all(engine.charge_hours[timestamp]["kWh"] <= 0.25 + 1e-9 for timestamp in charge_hours(engine))


def test_battery_level_forecast_counts_every_charge_period_of_the_hour() -> None:
    """With 15 minute prices the hour has up to four charge periods: the forecast level adds all of them."""
    engine, _ = planned(3, 5, _only("most_expensive_planner"), options={"powerwall_charging_power_limit": 1000.0}, quarters=True)
    day = engine.plan[0]
    hour = min(timestamp.hour for timestamp in day["charging_sessions"] if timestamp.hour > 3)
    sessions = [session["battery_level"] for timestamp, session in day["charging_sessions"].items() if timestamp.hour == hour]
    assert len(sessions) >= 2
    assert day["battery_level_flow"][hour][-1] == pytest.approx(sum(sessions), abs=0.06)


@pytest.mark.parametrize("reserve", [20.0, 50.0])
def test_buy_to_sell_does_not_export_below_the_reserve_for_the_house(reserve: float) -> None:
    """Reserve for the house: no rule plans an export below it, also not the one that buys the kWh to sell."""
    only_buy_to_sell = {key: False for key in RULES_BESIDES_MOST_PROFIT} | {"optimizer_control": False, "most_profit": False, "grid_charge_to_sell": True}
    free, _ = planned(7, 50, {**only_buy_to_sell, "usage_reserve": 0.0})
    assert [sale for sale in sales(free).values() if sale["emoji"] == BUY_TO_SELL], "without a reserve the scenario sells"
    engine, _ = planned(7, 50, {**only_buy_to_sell, "usage_reserve": reserve})
    for timestamp, sale in sales(engine).items():
        if sale["emoji"] == BUY_TO_SELL:
            level_after = sum(engine.plan[(timestamp.date() - DAY).days]["battery_level_flow"][timestamp.hour])
            assert level_after >= reserve - 1.0, f"{timestamp:%d %H}h ends at {level_after:.1f}% under the reserve {reserve}%"


@pytest.mark.parametrize("optimizer_control", [False, True])
@pytest.mark.parametrize("level", [5, 100])
def test_nothing_is_sold_with_a_reserve_of_100_percent(optimizer_control: bool, level: float) -> None:
    """With every rule on and the whole battery reserved for the house, no plan exports anything."""
    for price_fn in (None, negative_midday_price):
        engine, _ = planned(7, level, {"optimizer_control": optimizer_control, "usage_reserve": 100.0}, solar=True, price_fn=price_fn)
        assert sales(engine) == {}


def inverted_price(ts: datetime.datetime) -> float:
    """Dear at night, cheap in the day, dearest in the evening."""
    return round(2.5 - (1.5 if 17 <= ts.hour <= 20 else 0.6 if 7 <= ts.hour <= 16 else 0.0) + ts.hour / 100, 3)


def test_solar_blocking_does_not_rely_on_a_later_grid_charge_to_refill_the_battery() -> None:
    """Planned at 12:30 with 80 % in a 3 kWh battery, 0.5 kWh of sun per hour until 14:00 and a grid charge in the evening.

    Blocking 13:00 sells the sun, and the evening grid charge would fill the battery again: a bet on the grid, not on
    the later sun (docs/rules/solar.md), so the 80 % margin does not allow it."""
    sun = [0.0] * 10 + [0.5] * 4 + [0.0] * 10
    settings = {"optimizer_control": False, "discharge_before_solar": False, "optimize_solar_charging": True, "solar_charging": True}
    engine, _ = planned(
        12, 80, settings, solar=sun, price_fn=inverted_price,
        options={"powerwall_battery_size": 3.0, "powerwall_charge_discharge_loss": 0.0, "sell_fee": 0.2},
    )
    assert [ts for ts in charge_hours(engine) if ts.date() == DAY and ts.hour > 14], "the scenario charges from the grid in the evening"
    assert not [ts for day in engine.plan if isinstance(day, int) for ts in engine.plan[day]["blocked_solar_charge_timestamps"]]


RULES_BESIDES_MOST_PROFIT = (
    "cheapest_hour_fill_planner", "cheapest_hour_fill_up", "most_expensive_planner", "needed_before_max_level_planner",
    "only_discharge_on_profit", "prioritize_discharge_hours_by_energy_cost", "sell_excess_kwh_available",
    "negative_price_planner", "grid_charge_to_sell", "discharge_before_solar", "force_powerwall_max_hours_old_discharge",
    "optimize_solar_charging", "use_midnight_battery_level",
)
DUCK_BATTERY = {
    "powerwall_battery_level_min": 20.0, "powerwall_battery_level_max": 80.0, "powerwall_charging_power_limit": 1000.0,
    "powerwall_discharging_power": 1000.0, "powerwall_wear_cost_per_kwh": 0.5, "sell_fee": 0.2,
}


def duck_price(ts: datetime.datetime) -> float:
    """Cheap in the middle of the day, dear in the morning and evening."""
    return 0.2 if 10 <= ts.hour <= 15 else 2.2 if 6 <= ts.hour <= 9 or 17 <= ts.hour <= 21 else 0.9


@pytest.mark.parametrize("min_total_profit", [0.5, 2.0])
def test_most_profit_sale_earns_the_min_total_profit_shown_in_the_plan(min_total_profit: float) -> None:
    """The profit of a sale is the sell price minus what the kWh cost in the battery (incl. loss and wear).

    With a high wear the battery kWh costs more than the house would pay for it, so the gain compared with using the
    energy (what was checked before) is bigger than the profit shown, and a sale of 0.04 kr passed 0.50 kr."""
    only_most_profit = {key: False for key in RULES_BESIDES_MOST_PROFIT} | {"optimizer_control": False, "most_profit": True}

    def most_profit_sales(minimum: float) -> list[dict]:
        engine, _ = planned(14, 100, {**only_most_profit, "min_total_profit": minimum}, price_fn=duck_price, options=DUCK_BATTERY)
        return [sale for sale in sales(engine).values() if sale["emoji"] == "🤑"]

    assert most_profit_sales(0.0), "without the limit the scenario sells"
    assert all(sale["profit"] >= min_total_profit - 0.011 for sale in most_profit_sales(min_total_profit))


@pytest.mark.parametrize("optimizer_control", [False, True])
@pytest.mark.parametrize("negative", [False, True])
def test_never_charge_and_sell_in_the_same_hour(negative: bool, optimizer_control: bool) -> None:
    rules = {
        key: True
        for key in (
            "most_expensive_planner", "prioritize_discharge_hours_by_energy_cost", "sell_excess_kwh_available", "most_profit",
            "negative_price_planner", "grid_charge_to_sell", "discharge_before_solar", "optimize_solar_charging",
        )
    }
    engine, _ = planned(0, 30, {**rules, "optimizer_control": optimizer_control}, solar=True, negative=negative)
    charged = {ts.replace(minute=0) for ts in charge_hours(engine)}
    sold = {ts.replace(minute=0) for ts in sales(engine)}
    assert charged and not charged & sold


@pytest.mark.parametrize("days", [2, 5])
def test_shadow_plan_covers_days_to_predict_and_beats_the_rules(days: int) -> None:
    engine, result = planned(3, 30, {"optimizer_control": False, "most_profit": True}, solar=True, days=days)
    shadow = engine.optimizer_shadow
    # prices exist for today + 3 days, the horizon is days_to_predict as far as there are prices
    assert len(shadow["hours"]) == 21 + (min(days, 4) - 1) * 24
    assert shadow["optimal"] <= shadow["rules"] + 0.01
    assert shadow["optimal"] <= shadow["self_consumption"] + 0.01
    summary = result.attributes["powerwall_action"]["optimizer_shadow_summary"]
    assert summary["optimal"] == shadow["optimal"]


def negative_midday_price(ts: datetime.datetime) -> float:
    """The default price shape with negative prices at night and at noon, every day."""
    if ts.hour in NEGATIVE_HOURS:
        return -0.4
    return 1.0 + (1.5 if 17 <= ts.hour <= 20 else 0.6 if 7 <= ts.hour <= 16 else 0.0) + ts.hour / 100


BUY_TO_SELL = CHARGING_TYPES["grid_charge_to_sell"]["emoji"]


def test_optimiser_follows_a_rule_switch_that_needs_many_rounds() -> None:
    """Forbidding a sale moves it to the next best hour, which is forbidden in the next round: with negative prices
    every day it takes more than 6 rounds before no sale is left that belongs to Buy to sell (the limit used to be 6)."""
    engine, _ = planned(18, 50, {"optimizer_control": True, "grid_charge_to_sell": False}, price_fn=negative_midday_price, days=3)
    assert engine.optimizer_shadow["controls"] and engine.optimizer_shadow["converged"]
    assert [ts for ts, sale in sales(engine).items() if sale["emoji"] == BUY_TO_SELL] == []
    # the switch on: the same plan does use Buy to sell (the check above is not trivial)
    on, _ = planned(18, 50, {"optimizer_control": True, "grid_charge_to_sell": True}, price_fn=negative_midday_price, days=3)
    assert [ts for ts, sale in sales(on).items() if sale["emoji"] == BUY_TO_SELL]


def test_rules_control_the_battery_when_the_optimiser_does_not_settle(monkeypatch) -> None:
    """A plan that still has actions of switched off rules after the last round is not used: the rules take over."""
    from custom_components.battmind.engine import optimizer as optimizer_module

    monkeypatch.setattr(optimizer_module.optimize_with_rules, "__defaults__", (1,))
    engine, result = planned(18, 50, {"optimizer_control": True, "grid_charge_to_sell": False}, price_fn=negative_midday_price, days=3)
    shadow = engine.optimizer_shadow
    assert shadow["converged"] is False and not shadow.get("controls")
    assert result.attributes["powerwall_action"]["optimizer_shadow_summary"]["converged"] is False
    assert result.states["powerwall_action"]  # a valid plan from the rules


def _not_finite(value, depth: int = 0) -> list:
    """Paths of NaN / infinity in nested dicts, lists and tuples."""
    found: list = []
    if depth > 8:
        return found
    if isinstance(value, float) and not math.isfinite(value):
        found.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            found += _not_finite(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            found += _not_finite(item, depth + 1)
    return found


@pytest.mark.parametrize("optimizer_control", [False, True])
@pytest.mark.parametrize("bad", [float("nan"), float("inf")], ids=["nan", "inf"])
def test_a_price_that_is_not_a_number_does_not_reach_the_plan(bad: float, optimizer_control: bool) -> None:
    """One broken hour price used to make the totals NaN (or a sale in an hour that earns infinity)."""

    def price(ts: datetime.datetime) -> float:
        return bad if (ts.date() - DAY).days == 1 and ts.hour == 14 else negative_midday_price(ts)

    engine, result = planned(3, 30, {"optimizer_control": optimizer_control}, solar=True, price_fn=price)
    assert _not_finite(result.attributes) == [] and _not_finite(engine.plan) == [] and _not_finite(engine.optimizer_shadow) == []
    assert all(math.isfinite(value) for value in engine.price_provider.get_buy_prices().values())
    assert datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(14)) not in engine.price_provider.get_buy_prices()


UNSUPPORTED_ATTRIBUTES = {
    "grid_charging": "charge_timestamps",
    "force_discharge": "force_discharge_timestamps",
    "force_solar_only_charging": "force_solar_only_charging_timestamps",
    "blocked_solar_charge": "blocked_solar_charge_timestamps",
}


@pytest.mark.parametrize("optimizer_control", [False, True])
@pytest.mark.parametrize("action", sorted(UNSUPPORTED_ATTRIBUTES))
def test_an_unsupported_action_is_not_announced_for_any_hour(action: str, optimizer_control: bool) -> None:
    """BattMind never plans an action the inverter can't run: the hours of the plan are listed under the actions that
    run, for dashboards and automations (the hours without another action run discharge_allowed instead of
    force_solar_only_charging)."""
    engine, result = planned(3, 30, {"optimizer_control": optimizer_control}, solar=True, options={"unsupported_actions": [action]})
    attributes = result.attributes["powerwall_action"]
    assert attributes[UNSUPPORTED_ATTRIBUTES[action]] == []
    assert result.states["powerwall_action"] != action
    # every planned hour is listed under an action that runs (the hours without one run discharge_allowed)
    running = ["discharge_timestamps", *(attribute for name, attribute in UNSUPPORTED_ATTRIBUTES.items() if name != action)]
    announced = set().union(*(set(attributes[name]) for name in running))
    assert {row["hour"] for row in attributes["battery_level_flow"]} <= announced


def spread_price(ts: datetime.datetime) -> float:
    """Cheap at night, dear in the evening, in between a middle price."""
    return 0.3 if ts.hour < 6 else (4.0 if 17 <= ts.hour <= 20 else 1.5)


def test_an_hour_that_charges_the_battery_is_not_also_held_back() -> None:
    """Profit only / Prioritise by energy cost hold discharging back before the charge hours are planned: an hour that
    gets a charge loses its hold (its reason and level would be stale)."""
    now = datetime.datetime.combine(DAY, datetime.time(2, 30))
    engine = BattMindEngine(build_config({**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 1, "powerwall_charge_discharge_loss": 0.0}), "test", TEXTS)
    assert engine.run_job(realistic_snapshot(now, 40, price_fn=spread_price), engine.startup, {"power_values": _power_values_db()}).error is None
    for ago, pct, price in ((129, 50, 0.72), (12, 5, 0.92)):
        engine.charging_history_db[now.replace(minute=0) - datetime.timedelta(hours=ago)] = {
            "charged": {"percentage": float(pct), "kWh": pct / 10, "kWh_from_grid": pct / 10, "kWh_from_local_energy": 0.0, "cost": pct / 10 * price, "price": price}
        }
    settings = {"optimizer_control": False, "only_discharge_on_profit": True, "prioritize_discharge_hours_by_energy_cost": True}
    result = engine.run_job(realistic_snapshot(now, 40, settings, price_fn=spread_price), engine.charge_if_needed, True)
    assert result.error is None, result.error
    day = engine.plan[0]
    held, charged = {ts.hour for ts in day["blocked_discharge_timestamps"]}, {ts.hour for ts in day["charging_sessions"]}
    assert charged, "the scenario charges"
    assert not held & charged


@pytest.mark.parametrize("hour", [0, 12])
def test_profit_of_an_optimised_sale_is_after_what_the_kwh_cost_in_the_battery(hour: int) -> None:
    """The plan shows what a sale earns: sell price minus the cost of the kWh in the battery (not the revenue).

    The default wear is 0.10 kr/kWh, so the profit per kWh is at least that much less than the sell price."""
    engine, _ = planned(hour, 5, {"optimizer_control": True, "grid_charge_to_sell": True, "most_profit": True}, solar=True)
    sell = {row["hour"]: row["sell"] for row in engine.optimizer_shadow["hours"]}
    sold = list(sales(engine).items())
    assert sold, "the scenario has to sell"
    for timestamp, sale in sold:
        revenue = sale["kwh"] * sell[timestamp.replace(minute=0)]
        assert sale["profit"] <= revenue - sale["kwh"] * 0.10 + 0.01


def test_an_optimised_sale_shows_what_it_is_worth_used_instead_and_the_gain() -> None:
    """A sale instead of using and a sale of energy bought cheaply show what their kWh would be worth used in the house
    instead and the gain compared with that (kWh x sell price - worth used); the profit after the battery cost stays."""
    engine, _ = planned(0, 5, {"optimizer_control": True, "grid_charge_to_sell": True, "most_profit": True}, solar=True)
    worth_label = next(value for key, value in TEXTS.items() if key.endswith(".worth_used_instead"))
    gain_label = next(value for key, value in TEXTS.items() if key.endswith(".gain_vs_use"))
    no_numbers = next(value for key, value in TEXTS.items() if key.endswith(".worth_more_sold_now"))
    compared = 0
    for timestamp, sale in sales(engine).items():
        worth = re.search(rf"{re.escape(worth_label)}: \*\*(-?[\d.]+) ", sale["reason"])
        if worth is None:
            continue
        compared += 1
        gain = re.search(rf"{re.escape(gain_label)}: \*\*(-?[\d.]+) ", sale["reason"])
        price = float(re.search(r"kWh / (-?[\d.]+) ", sale["reason"]).group(1))
        assert gain is not None, sale["reason"]
        assert no_numbers not in sale["reason"]  # the numbers replace the sentence
        assert float(gain.group(1)) == pytest.approx(sale["kwh"] * price - float(worth.group(1)), abs=0.02), timestamp
    assert compared, "the scenario has to sell instead of using"


def test_profit_requirements_are_shown_as_a_steering_figure_for_every_plan() -> None:
    """The optimisation adds the profit requirements to the cost of its actions (not money): they are reported next
    to the real totals, calculated the same way for the optimal plan, the rules and plain self consumption."""
    zero_engine, _ = planned(3, 30, {"optimizer_control": True}, solar=True)
    assert zero_engine.optimizer_shadow["requirements"] == {"optimal": 0.0, "rules": 0.0, "self_consumption": 0.0}

    engine, result = planned(3, 30, {"optimizer_control": True, "min_profit_per_kwh": 0.5, "min_total_profit": 1.0}, solar=True)
    requirements = engine.optimizer_shadow["requirements"]
    assert set(requirements) == {"optimal", "rules", "self_consumption"}
    # self consumption delivers the battery's kWh to the house: 0.50 per kWh out, no sales
    assert requirements["self_consumption"] > 0.0
    assert requirements["optimal"] > 0.0 and requirements["rules"] > 0.0
    assert result.attributes["powerwall_action"]["optimizer_shadow_summary"]["requirements"] == requirements
    overview = result.attributes["overview"]["overview"]
    assert f"{requirements['optimal']:.2f}" in overview.split("🎯", 1)[1].splitlines()[0]
    assert "🎯" not in zero_engine.last_overview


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


CFG = OptimizerConfig(battery_size=10.0, level_min=5.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.95, wear=0.1)


def test_optimizer_charges_cheap_for_the_expensive_hour() -> None:
    hours = [OptimizerHour(0, 0.5, 0.0, 1.0, 0.0), OptimizerHour(1, 3.0, 0.0, 3.0, 0.0)]
    result = optimize(hours, 5.0, CFG, end_value_per_kwh=0.0)
    assert result.actions == ["grid_charging", "discharge_allowed"]
    assert result.total < simulate(hours, 5.0, CFG, ["discharge_allowed"] * 2, 0.0).total


def test_optimizer_keeps_energy_worth_more_than_selling_it() -> None:
    hours = [OptimizerHour(0, 1.0, 0.2, 0.0, 0.0)]
    assert optimize(hours, 80.0, CFG, end_value_per_kwh=1.0).actions == ["discharge_allowed"]
    assert optimize(hours, 80.0, CFG, end_value_per_kwh=0.0).actions == ["force_discharge"]


def test_optimizer_respects_min_profit_per_kwh() -> None:
    """A grid charging hour charges at full rate (like charge_if_needed), ~0.13/kWh profit here."""
    hours = [OptimizerHour(0, 1.0, 0.0, 0.0, 0.0), OptimizerHour(1, 1.4, 0.0, 5.0, 0.0)]
    assert optimize(hours, 5.0, CFG, 0.0).actions[0] == "grid_charging"
    strict = OptimizerConfig(**{**CFG.__dict__, "min_profit_per_kwh": 0.5})
    assert optimize(hours, 5.0, strict, 0.0).actions[0] != "grid_charging"


@pytest.mark.parametrize(("later_solar", "blocked"), [(5.5, False), (7.0, True)])
def test_optimizer_blocks_solar_charging_only_with_a_margin(later_solar: float, blocked: bool) -> None:
    """Room 5 kWh: 5.5 kWh later sun fills it only if all of it comes, 7 kWh also with 80 % of it."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "max_charge": 10.0})
    hours = [
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(10)), 2.0, 1.0, 0.0, 5.0),
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(11)), 2.0, 0.1, 0.0, later_solar),
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(18)), 3.0, 0.5, 4.0, 0.0),
    ]
    for hour in hours:
        hour.forbidden = {"force_discharge"}  # selling the battery too would beat both
    assert (optimize(hours, 50.0, cfg, 0.0).actions[0] == "blocked_solar_charge") is blocked


def test_optimizer_blocks_without_margin_when_selling_beats_storing() -> None:
    """Selling at 3.0 beats any later use (buy 2.0): no bet on the later sun, so no margin is needed."""
    hours = [
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(10)), 3.5, 3.0, 0.0, 5.0),
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(18)), 2.0, 0.5, 4.0, 0.0),
    ]
    for hour in hours:
        hour.forbidden = {"force_discharge"}  # selling the battery too would beat both
    assert optimize(hours, 50.0, CFG, 0.0).actions[0] == "blocked_solar_charge"
    hours[0].block_allowed = False
    assert optimize(hours, 50.0, CFG, 0.0).actions[0] != "blocked_solar_charge"


def test_optimizer_never_sells_in_excluded_hours() -> None:
    hours = [OptimizerHour(0, 1.0, 5.0, 0.0, 0.0, can_sell=False)]
    assert optimize(hours, 80.0, CFG, end_value_per_kwh=0.0).actions != ["force_discharge"]


def test_usage_reserve_is_kept_for_house_consumption() -> None:
    """Forced export keeps the reserve, while normal self-consumption may use it."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "usage_reserve": 40.0})
    sale = step_hour(OptimizerHour(0, 1.0, 5.0, 0.0, 0.0), 50.0, "force_discharge", cfg)
    house = step_hour(OptimizerHour(0, 5.0, 0.0, 3.0, 0.0), 50.0, "discharge_allowed", cfg)

    assert sale[0] == pytest.approx(40.0, abs=0.1)
    assert house[0] < 40.0


def test_house_use_has_priority_over_export_reserve() -> None:
    """House use may cross the reserve in a sale hour, but no energy is exported below it."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "usage_reserve": 40.0})
    details = {}
    level, _, _, _ = step_hour(
        OptimizerHour(0, 5.0, 5.0, 2.0, 0.0), 50.0, "force_discharge", cfg, details=details
    )

    assert level < 40.0
    assert details["house"] == pytest.approx(2.0)
    assert details["sold"] == pytest.approx(0.0)


def test_simulated_sale_is_limited_to_the_planned_kwh() -> None:
    """A rule sale of 0.5 kWh in a 15 min period must not be simulated as a full hour of discharging."""
    hours = [OptimizerHour(0, 1.0, 0.5, 0.0, 0.0)]
    full = simulate(hours, 80.0, CFG, ["force_discharge"], 0.0)
    planned = simulate(hours, 80.0, CFG, ["force_discharge"], 0.0, [0.5])
    assert planned.levels[0] == pytest.approx(80.0 - 0.5 / 0.95 / 10.0 * 100.0, abs=0.1)
    assert full.levels[0] < planned.levels[0]


# the level that sells exactly 2 kWh (AC) down to the minimum of CFG
SELLS_2_KWH = CFG.level_min + 2.0 / CFG.efficiency / CFG.battery_size * 100.0


def test_a_sale_is_compared_with_the_most_expensive_later_use_not_the_next_hours() -> None:
    """2 kWh sold, then the house buys 1 kWh at 1.0, at 4.0 and at 3.0: kept, they would have covered 4.0 and 3.0.

    The plan simulated again without the sale would spend them in time order (1.0 and 4.0 = 2.5 per kWh) and make the
    sale look better than it is."""
    hours = [
        OptimizerHour(0, 6.0, 5.0, 0.0, 0.0),
        OptimizerHour(1, 1.0, 0.5, 1.0, 0.0),
        OptimizerHour(2, 4.0, 0.5, 1.0, 0.0),
        OptimizerHour(3, 3.0, 0.5, 1.0, 0.0),
    ]
    actions = ["force_discharge", "discharge_allowed", "discharge_allowed", "discharge_allowed"]
    prices = sale_use_prices(hours, SELLS_2_KWH, CFG, actions, [2.0, None, None, None])
    assert prices == {0: pytest.approx(3.5)}


def test_two_sales_never_count_the_same_later_use() -> None:
    """The cheapest sale (4.0) meets the best use (4.5), the other one the next (2.0): each kWh of use counts once."""
    hours = [
        OptimizerHour(0, 6.0, 5.0, 0.0, 0.0),
        OptimizerHour(1, 6.0, 4.0, 0.0, 0.0),
        OptimizerHour(2, 4.5, 0.5, 1.0, 0.0),
        OptimizerHour(3, 2.0, 0.5, 1.0, 0.0),
    ]
    actions = ["force_discharge", "force_discharge", "discharge_allowed", "discharge_allowed"]
    prices = sale_use_prices(hours, SELLS_2_KWH, CFG, actions, [1.0, 1.0, None, None])
    assert prices == {0: pytest.approx(2.0), 1: pytest.approx(4.5)}


@pytest.mark.parametrize("refill", ["grid", "sun"])
@pytest.mark.parametrize(("used_before", "expected"), [(1.0, None), (2.0, 4.0)])
def test_a_sale_is_compared_only_with_use_before_the_battery_is_refilled(refill: str, used_before: float, expected: float | None) -> None:
    """A grid charge or the sun filling the battery ends the window: a kWh kept until then only makes the charge smaller or
    pushes the sun out, so the expensive hour after it doesn't count. A sale whose kWh don't all find a use gets no price
    (not 0, not the end value)."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "max_charge": 10.0})
    refill_hour = OptimizerHour(2, 1.0, 0.5, 0.0, 10.0 if refill == "sun" else 0.0)
    hours = [OptimizerHour(0, 6.0, 5.0, 0.0, 0.0), OptimizerHour(1, 4.0, 0.5, used_before, 0.0), refill_hour, OptimizerHour(3, 6.0, 0.5, 2.0, 0.0)]
    actions = ["force_discharge", "discharge_allowed", "grid_charging" if refill == "grid" else "discharge_allowed", "discharge_allowed"]
    prices = sale_use_prices(hours, SELLS_2_KWH, cfg, actions, [2.0, None, 3.0 if refill == "grid" else None, None])
    assert prices.get(0) == (None if expected is None else pytest.approx(expected))


@pytest.mark.parametrize(
    ("solar", "used_before", "expected"),
    [
        (8.5, 0.0, None),  # 86 % from the sun + the 21 % kept: full, the hour at 6.0 after it doesn't count
        (8.5, 2.0, 6.0),  # the house could use all of it before the sun: nothing kept to fill it, the window goes on
        (5.0, 0.0, 6.0),  # 53 % + 21 %: not full, the window goes on
    ],
)
def test_the_sun_ends_the_window_only_when_the_kept_energy_fills_the_battery(solar: float, used_before: float, expected: float | None) -> None:
    """The energy still kept at a sun hour is what the house could not use before it, not the whole sale."""
    cfg = OptimizerConfig(**{**CFG.__dict__, "max_charge": 10.0})
    hours = [
        OptimizerHour(0, 6.0, 5.0, 0.0, 0.0),
        OptimizerHour(1, 3.0, 0.5, used_before, 0.0),
        OptimizerHour(2, 1.0, 0.5, 0.0, solar),
        OptimizerHour(3, 6.0, 0.5, 2.0, 0.0),
    ]
    actions = ["force_discharge", "discharge_allowed", "discharge_allowed", "force_solar_only_charging"]
    prices = sale_use_prices(hours, SELLS_2_KWH, cfg, actions, [2.0, None, None, None])
    assert prices.get(0) == (None if expected is None else pytest.approx(expected))


def test_optimizer_interpolates_efficiency_at_the_actual_power() -> None:
    cfg = OptimizerConfig(
        **{
            **CFG.__dict__,
            "charge_efficiency_curve": ((1000.0, 0.8), (5000.0, 0.96)),
            "discharge_efficiency_curve": ((1000.0, 0.75), (5000.0, 0.95)),
        }
    )
    hour = OptimizerHour(0, 1.0, 0.0, 1.0, 0.0)
    charged = step_hour(hour, 5.0, "grid_charging", cfg, limit=1.0)
    discharged = step_hour(hour, 50.0, "discharge_allowed", cfg)

    assert charged[0] == pytest.approx(13.0)
    assert discharged[0] == pytest.approx(50.0 - 1.0 / 0.75 / 10.0 * 100.0)


@pytest.mark.parametrize(
    ("action", "level", "load", "solar", "limit", "power", "expected"),
    [
        # load, solar, limit and power are those of a whole hour (kWh = kW); the part of an hour gets its share of them
        ("discharge_allowed", 30.0, 0.0, 4.0, None, 4.0, 0.80 + 2.0 / 3.0 * 0.16),  # the sun charges
        ("grid_charging", 30.0, 0.0, 0.0, 4.0, 4.0, 0.80 + 2.0 / 3.0 * 0.16),
        ("discharge_allowed", 80.0, 4.0, 0.0, None, 4.0, 0.75 + 2.0 / 3.0 * 0.20),  # the house
        ("force_discharge", 80.0, 1.0, 0.0, 3.0, 4.0, 0.75 + 2.0 / 3.0 * 0.20),
        # without a kWh limit: the full rate, the top of the curves
        ("grid_charging", 30.0, 0.0, 0.0, None, 5.0, 0.96),
        ("force_discharge", 80.0, 1.0, 0.0, None, 5.0, 0.95),
    ],
    ids=["solar_charge", "grid_charge", "house", "sale", "full_rate_charge", "full_rate_sale"],
)
def test_the_rest_of_an_hour_has_the_efficiency_of_its_power(action, level, load, solar, limit, power, expected) -> None:
    """The kWh of the current hour are those of the minutes left: read as the power of a whole hour they looked like a low
    power with a worse efficiency, and the plan held the battery in the hour it was in."""
    cfg = OptimizerConfig(
        **{
            **CFG.__dict__,
            "charge_efficiency_curve": ((2000.0, 0.80), (5000.0, 0.96)),
            "discharge_efficiency_curve": ((2000.0, 0.75), (5000.0, 0.95)),
        }
    )
    for fraction in (1.0, 0.25):
        hour = OptimizerHour(0, 1.0, 1.0, load * fraction, solar * fraction, fraction=fraction)
        new_level = step_hour(hour, level, action, cfg, None if limit is None else limit * fraction)[0]
        battery_kwh = abs(new_level - level) / 100.0 * cfg.battery_size
        ac_kwh = power * fraction
        efficiency = battery_kwh / ac_kwh if new_level > level else ac_kwh / battery_kwh
        assert efficiency == pytest.approx(expected), f"{fraction=}"


def test_the_battery_is_not_held_in_a_dear_hour_because_part_of_it_has_passed() -> None:
    """25 minutes into the dearest hour, with less in the battery than the evening takes: the rest of that hour is used. Read
    as a whole hour's power, the 0.48 kWh left looked less efficient than the next, a little cheaper hour, so it was held.

    A reproduction of that case with a small margin either way; test_the_rest_of_an_hour_has_the_efficiency_of_its_power
    is what pins the behaviour."""
    cfg = OptimizerConfig(
        battery_size=10.0, level_min=5.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.92, wear=0.1,
        discharge_efficiency_curve=((250.0, 0.73), (750.0, 0.81), (1250.0, 0.855), (1750.0, 0.874), (2250.0, 0.916)),
        min_profit_per_kwh=0.2, min_total_profit=0.2, min_sell_kwh=0.2,
    )
    left = 35 / 60
    hours = [OptimizerHour(17, 3.47, 1.54, 0.83 * left, 0.0, fraction=left)]
    for hour, buy, load in ((18, 3.36, 1.02), (19, 3.18, 0.82), (20, 3.06, 0.75), (21, 2.23, 0.89), (22, 2.16, 0.90), (23, 1.94, 0.65)):
        hours.append(OptimizerHour(hour, buy, 1.2, load, 0.0))
    end_value = cfg.efficiency * (sum(hour.buy for hour in hours) / len(hours) - cfg.wear - cfg.min_profit_per_kwh)

    assert optimize(hours, 20.0, cfg, end_value).actions[0] == "discharge_allowed"


def test_min_total_profit_does_not_block_using_the_battery() -> None:
    """min_total_profit is for trades - an hour of house consumption earns less than 1.00 but must not be blocked."""

    def no_profit_blocks(min_total_profit: float) -> set:
        # the rule (the optimiser plans other charges with another min_total_profit)
        # buy to sell off: its trades (which min_total_profit is for) take charge hours, so the house-use blocks are compared alone
        engine, _ = planned(17, 90, {"optimizer_control": False, "only_discharge_on_profit": True, "grid_charge_to_sell": False, "min_total_profit": min_total_profit})
        return {
            ts for day in engine.plan if isinstance(day, int)
            for ts, reason in engine.plan[day]["blocked_discharge_timestamps"].items() if "Ingen fortjeneste" in reason
        }

    assert no_profit_blocks(100.0) == no_profit_blocks(0.0)



@pytest.mark.parametrize("negative", [False, True])
def test_optimizer_controls_the_battery(negative: bool) -> None:
    """The optimiser's actions become the plan charge_if_needed() executes, and its battery levels match the plan."""
    engine, result = planned(0, 30, {}, solar=True, negative=negative)
    shadow = engine.optimizer_shadow
    assert shadow["controls"] is True
    assert shadow["optimal"] <= shadow["rules"] + 0.01
    for row in shadow["hours"]:
        day = engine.plan[(row["hour"].date() - DAY).days]
        if row["action"] == "grid_charging" and row["grid_kwh"] >= 0.1:
            assert any(engine.charge_hours[row["hour"]].get(rule) for rule in RULE_SWITCHES)
            assert engine.charge_hours[row["hour"]]["kWh"] == pytest.approx(row["grid_kwh"], abs=0.01)
        elif row["action"] == "force_discharge" and row["sold_kwh"] > 0.01:
            sold = sum(sale["kwh"] for ts, sale in day["force_discharge_timestamps"].items() if ts.replace(minute=0) == row["hour"])
            assert sold == pytest.approx(row["sold_kwh"], abs=0.01)
        elif row["action"] == "discharge_allowed":
            assert row["hour"] in day["discharge_timestamps"]
        assert sum(day["battery_level_flow"][row["hour"].hour]) == pytest.approx(row["battery_level"], abs=1.0)
    assert result.states["powerwall_action"] in ("grid_charging", "discharge_allowed", "force_solar_only_charging", "force_discharge", "blocked_solar_charge")


def test_optimizer_min_total_profit_limits_sales_only() -> None:
    """min_total_profit is a cost per sale hour: it never blocks charging for the house."""
    strict = OptimizerConfig(**{**CFG.__dict__, "min_total_profit": 5.0})
    use = [OptimizerHour(0, 1.0, 0.0, 0.0, 0.0), OptimizerHour(1, 1.4, 0.0, 5.0, 0.0)]
    assert optimize(use, 5.0, CFG, 0.0).actions[0] == "grid_charging"
    assert optimize(use, 5.0, strict, 0.0).actions[0] == "grid_charging"
    sell = [OptimizerHour(0, 1.0, 0.0, 0.0, 0.0), OptimizerHour(1, 3.0, 2.0, 0.0, 0.0)]
    assert optimize(sell, 5.0, CFG, 0.0).actions == ["grid_charging", "force_discharge"]
    assert "force_discharge" not in optimize(sell, 5.0, strict, 0.0).actions


def test_negative_prices_ignore_min_profit_per_kwh() -> None:
    """min_profit_per_kwh is for kWh out of the battery; a negative price charge pays without them."""
    engine, _ = planned(0, 30, {**OFF, "negative_price_planner": True, "min_profit_per_kwh": 5.0}, negative=True)
    assert [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("negative_price_planner")]



def test_optimizer_respects_switched_off_rules() -> None:
    """With the optimiser in control the rule switches decide which actions it may use."""
    engine, _ = planned(0, 30, {"grid_charge_to_sell": False, "optimize_solar_charging": False}, solar=True, negative=True)
    assert not [ts for ts in charge_hours(engine) if engine.charge_hours[ts].get("grid_charge_to_sell")]
    assert not [sale for sale in sales(engine).values() if sale["title"] in ("Sælger strøm købt billigt", "Sælger før billig opladning")]
    assert not any(engine.plan[day]["blocked_solar_charge_timestamps"] for day in engine.plan if isinstance(day, int))
    # the negative prices are still used for the own consumption
    assert [ts for ts in charge_hours(engine) if ts.date() == DAY and ts.hour in NEGATIVE_HOURS]


@pytest.mark.parametrize(
    ("off", "held"),
    [
        ((), True),
        (("only_discharge_on_profit",), True),
        (("prioritize_discharge_hours_by_energy_cost",), False),
        (("only_discharge_on_profit", "prioritize_discharge_hours_by_energy_cost"), False),
    ],
)
def test_holding_for_a_more_expensive_hour_needs_only_its_own_switch(off: tuple, held: bool) -> None:
    """The battery holds 1 kWh: the house uses it at 4.0 instead of 2.5. Switching "Prioritise by energy
    cost" off forbids holding it, also while "Profit only" is on (before, either switch allowed it)."""
    from custom_components.battmind.engine.optimizer import optimize_with_rules

    cfg = OptimizerConfig(**{**CFG.__dict__, "unsupported": frozenset({"grid_charging"})})  # only hold or use
    hours = [OptimizerHour(0, 2.5, 0.0, 1.0, 0.0), OptimizerHour(1, 4.0, 0.0, 1.0, 0.0)]
    result, explanations = optimize_with_rules(hours, 15.0, cfg, 0.0, lambda switch: switch not in off)
    if held:
        assert result.actions == ["force_solar_only_charging", "discharge_allowed"]
        assert explanations[0] == {"rule": "prioritize_discharge_hours_by_energy_cost", "target": 1}
    else:
        assert result.actions[0] == "discharge_allowed"


@pytest.mark.parametrize("profit_only", [True, False])
def test_holding_without_a_more_expensive_hour_is_profit_only(profit_only: bool) -> None:
    """Using the battery at 1.0 doesn't pay when a kept kWh is worth 3.0: "Profit only" holds it,
    switched off the battery is used (also with "Prioritise by energy cost" on)."""
    from custom_components.battmind.engine.optimizer import optimize_with_rules

    cfg = OptimizerConfig(**{**CFG.__dict__, "unsupported": frozenset({"grid_charging"})})  # only hold or use
    hours = [OptimizerHour(0, 1.0, 0.0, 1.0, 0.0)]
    off = () if profit_only else ("only_discharge_on_profit",)
    result, explanations = optimize_with_rules(hours, 50.0, cfg, 3.0, lambda switch: switch not in off)
    if profit_only:
        assert result.actions == ["force_solar_only_charging"]
        assert explanations[0] == {"rule": "only_discharge_on_profit", "target": None}
    else:
        assert result.actions == ["discharge_allowed"]


def test_optimizer_actions_are_explained_as_rules() -> None:
    engine, _ = planned(0, 30, {}, solar=True, negative=True)
    for ts in charge_hours(engine):
        reason = engine.plan[(ts.date() - DAY).days]["charging_sessions"][ts]["reason"]
        assert any(title in reason for title in ("Billigste timer", "Dyreste timer", "Brug for", "Negativ pris", "Køb for at sælge"))
    titles = {sale["title"] for sale in sales(engine).values()}
    assert titles <= {"Sælger strøm købt billigt", "Sælger før billig opladning", "Sælger før solen fylder batteriet", "Sælger i stedet for at bruge"}


@pytest.mark.parametrize("emptied", [True, False])
def test_a_charge_is_not_explained_by_a_sale_after_the_battery_was_empty(emptied: bool) -> None:
    """Charge at 2.0 used at 3.8, the battery empties, the sun fills it and that energy is sold:
    the sale is not the charge's ("Køb for at sælge" with a loss), unless the charge is still there."""
    hours = [
        OptimizerHour(datetime.datetime.combine(DAY, datetime.time(hour)), buy, sell, consumption, solar)
        for hour, buy, sell, consumption, solar in (
            (12, 2.0, 1.5, 0.5, 0.0),
            (17, 3.8, 2.4, 4.0, 0.0),
            (12, 2.1, 1.6, 0.0, 9.0),
            (18, 3.9, 2.4, 0.5, 0.0),
        )
    ]
    hours[2].timestamp += datetime.timedelta(days=1)
    hours[3].timestamp += datetime.timedelta(days=1)
    result = OptimizerResult(
        actions=["grid_charging", "discharge_allowed", "discharge_allowed", "force_discharge"],
        grid_kwh=[4.8, 0.0, 0.0, 0.0],
        sold_kwh=[0.0, 0.0, 0.0, 1.2],
        levels=[50.0, 5.0 if emptied else 30.0, 100.0 if emptied else 60.0, 80.0 if emptied else 40.0],
    )
    explanation = explain(hours, result, CFG)[0]
    if emptied:
        assert explanation["rule"] in ("cheapest_hour_fill_planner", "most_expensive_planner")
        assert explanation["target"] == 1
    else:
        assert explanation["rule"] == "grid_charge_to_sell"
        assert explanation["target"] == 3


def test_a_target_on_another_day_shows_its_date_in_the_title(monkeypatch: pytest.MonkeyPatch) -> None:
    """"Dyreste timer prioriteret (17:00)" at 21:00 reads as today's (past) 17:00 when it is tomorrow's."""
    original = realistic_snapshot

    def pricier_tomorrow(*args, **kwargs) -> Snapshot:
        # no cheap night to charge in: the battery is kept from this evening for tomorrow
        snap = original(*args, **kwargs)
        for entity_id in ("sensor.price", "sensor.sell"):
            for row in snap.price_data["attributes"][entity_id]["raw_tomorrow"]:
                row["price"] = round(row["price"] + 1.0, 3)
        return snap

    monkeypatch.setattr(sys.modules[__name__], "realistic_snapshot", pricier_tomorrow)
    no_grid_charging = {"cheapest_hour_fill_planner": False, "most_expensive_planner": False, "needed_before_max_level_planner": False, "grid_charge_to_sell": False}
    seen_other_day = False
    for hour in (21, 22):
        engine, _ = planned(hour, 40, no_grid_charging)
        for day in (day for day in engine.plan if isinstance(day, int)):
            for ts, reason in engine.plan[day]["blocked_discharge_timestamps"].items():
                title = re.search(r"<summary>.*?\(([^()]*)\)</summary>", reason)
                target = re.search(r"\*\*(\d{2}/\d{2}) \d{2}:\d{2}\*\*", reason)
                if not title or not target:
                    continue
                if target.group(1) == ts.strftime("%d/%m"):
                    assert re.fullmatch(r"\d{2}:\d{2}", title.group(1)), reason
                else:
                    assert title.group(1).startswith(target.group(1)), reason
                    seen_other_day = True
    assert seen_other_day


def test_hour_rules_group_consecutive_hours_with_the_same_rule() -> None:
    from custom_components.battmind.engine.planner._helpers import _group_hour_rules, _joined_reason

    def hour(h: int) -> datetime.datetime:
        return datetime.datetime.combine(DAY, datetime.time(h))

    def reason(title: str, values: str) -> str:
        return f"<details><summary>⏳{title} ({values})</summary>body {values}<br></details>"

    rows = [
        (hour(1), reason("Dyreste timer", "1.00/10%")),
        (hour(2), reason("Dyreste timer", "2.00/20%")),
        (hour(4), reason("Dyreste timer", "3.00/30%")),  # not consecutive
        (hour(5), reason("Billigste timer", "0.50/5%")),
    ]
    groups = _group_hour_rules(rows)
    assert [len(group) for group in groups] == [2, 1, 1]
    joined = _joined_reason(groups[0])
    assert joined.startswith("<details><summary>📦⏳Dyreste timer (1.50/15%)</summary>")
    assert "<summary>01:00 (1.00/10%)</summary>body 1.00/10%" in joined
    # clock times are kept, not averaged
    same = _joined_reason([(hour(1), reason("Prioriteret", "17:00")), (hour(2), reason("Prioriteret", "17:00"))])
    assert "Prioriteret (17:00)</summary>" in same
    differ = _joined_reason([(hour(1), reason("Prioriteret", "17:00")), (hour(2), reason("Prioriteret", "19:00"))])
    assert "Prioriteret (17:00-19:00)</summary>" in differ


def test_single_sell_period_shows_its_end_time() -> None:
    from custom_components.battmind.engine.planner._helpers import _join_timestamps_by_hour

    timestamp = datetime.datetime.combine(DAY, datetime.time(20))
    reason = "<details><summary>Sælger</summary>body</details>"
    joined = _join_timestamps_by_hour(
        {timestamp: {"title": "Sælger", "emoji": "", "kwh": 0.9, "profit": 2.0, "reason": reason}},
        "kr",
        "I alt",
        lambda _timestamp: 4,
    )

    assert joined[timestamp]["period_end"] == timestamp + datetime.timedelta(minutes=15)


@pytest.mark.parametrize("optimizer_control", [True, False])
def test_overview_has_the_plan_and_its_totals(optimizer_control: bool) -> None:
    engine, _ = planned(0, 30, {"optimizer_control": optimizer_control}, solar=True, negative=True)
    overview = engine.last_overview
    assert "## 📅 Ladnings- og afladningsplan ##" in overview
    assert "Hour rules" not in overview and "📖" not in overview
    summary = engine.optimizer_shadow["summary_optimal" if optimizer_control else "summary_rules"]
    assert f"💰 I alt: {summary['profit']:.2f} kr ({summary['profit_per_kwh']:.2f} kr/kWh)" in overview
    assert f"**{-summary['profit']:.2f}** |" in overview  # the bill row's difference = the title
    without, with_battery = summary["without"], summary["with"]
    # income is shown as a positive amount that is taken off the bill, the difference is of the shown amounts
    earned_without, earned_with = -without["earned"], -with_battery["earned"]
    assert f"| **💵 Tjent på salg** | **{earned_without:.2f} kr** | **{earned_with:.2f} kr** | **{earned_with - earned_without:.2f}** |" in overview
    assert summary["profit"] == pytest.approx(without["bill"] - with_battery["bill"], abs=0.02)
    for column in (without, with_battery):
        # the items add up to the bill
        assert column["paid"] + column["earned"] + column["wear"] + column["energy_value"] == pytest.approx(column["bill"], abs=0.03)
        assert column["house_cost"] + column["battery_cost"] == pytest.approx(column["paid"], abs=0.02)
        assert column["solar_income"] + column["sold_income"] == pytest.approx(column["earned"], abs=0.02)
    assert ("Optimering af hele perioden" if optimizer_control else "Reglerne") in overview


def test_overview_layout_result_first_and_ranges_end_when_the_next_begins() -> None:
    import re

    engine, _ = planned(0, 30, {}, days=4)
    overview = engine.last_overview
    assert overview.index("<summary><b>💰 ") < overview.index("#### I dag · ")  # the result before the schedule
    assert overview.index("#### I dag · ") < overview.index("#### I morgen · ")
    assert not re.search(r"\| \*\*\d\d:\d\d-\d\d:59\*\* \|", overview)  # no "inclusive" ends in the rows
    ranges = re.findall(r"\| \*\*(\d\d):(\d\d)-(\d\d):(\d\d)\*\*", overview)
    assert ranges
    for start_h, start_m, end_h, end_m in ranges:
        start, end = int(start_h) * 60 + int(start_m), int(end_h) * 60 + int(end_m)
        assert (end - start) % (24 * 60) > 0  # a range runs forward (23:00-00:00 wraps midnight)
    assert re.search(r"\*\*(\d\d):00-\1:00\*\*", overview) is None
    assert any(
        (int(end_h) * 60 + int(end_m) - int(start_h) * 60 - int(start_m)) % (24 * 60) == 60 for start_h, start_m, end_h, end_m in ranges
    )  # a single whole hour ends at the next hour, not at HH:59


def test_overview_has_the_key_figures_hour_squares_and_levels() -> None:
    import re

    engine, _ = planned(0, 30, {}, solar=True, negative=True, days=4)
    overview = engine.last_overview
    summary = engine.optimizer_shadow["summary_optimal"]
    assert f"<summary><b>💰 I alt: {summary['profit']:.2f} kr ({summary['profit_per_kwh']:.2f} kr/kWh)</b><br>" in overview  # the key figures, the bill behind them
    assert f"📈 {summary['charged_grid_kwh']:.1f} kWh · 📤 {summary['with']['sold_kwh']:.1f} kWh · ☀️ {summary['charged_solar_kwh']:.1f} kWh</summary>" in overview
    expenses = {"kwh": 5.0, "percentage": 50.0, "solar_percentage": 0.0, "unit": 1.0}
    engine.config["solar"]["entity_ids"]["production_entity_id"] = "sensor.solar_production"  # solar installed
    battery_costs = "\n".join(engine._build_overview(engine.plan, {}, expenses, {}))
    assert "**☀️ Solcelle andel** | **0% 0.0 kWh**" in battery_costs  # also with 0% from solar
    assert re.search(r"Sælges kl\. \*\*[^<]*\*\* · Fortjeneste pr\. kWh: \*\*[^<]*\*\*<br>", overview)  # the target and the profit on one line
    assert "Salgspris: **" in overview and "<br>Fortjeneste pr. kWh" not in overview
    legend = "🟩 Ladning · 🟧 Salg · 🟨 Sol blokeret · 🟦 Holder tilbage · ⬜ Normal drift · ⬛ Forbi"
    assert overview.count(legend) == 1
    strips = re.findall(r"\*\*00:00-11:59\*\* ([🟩🟧🟨🟦⬜⬛]{12})<br>\*\*12:00-23:59\*\* ([🟩🟧🟨🟦⬜⬛]{12})<br>📈 [\d.]+ kWh · 📤 [\d.]+ kWh", overview)
    assert len(strips) == overview.count("\n#### ")  # a strip for each day shown (the later days too)
    # the battery level at the end of each row, from the plan that controls the battery
    rows = re.findall(r"\| \*\*\d\d:\d\d-\d\d:\d\d\*\*\ \| .* \| (\d+%|–) \|\n", overview)
    assert rows and all(level != "–" for level in rows)
    hours = {hour["hour"].replace(tzinfo=None): hour["battery_level"] for hour in engine.optimizer_shadow["hours"]}
    first_row = re.search(r"\| \*\*00:00-(\d\d):00\*\* \| .* \| (\d+)% \|", overview)
    assert first_row
    last_hour = int(first_row.group(1)) - 1  # the row ends at the level after its last hour
    assert int(first_row.group(2)) == round(hours[min(hours) + datetime.timedelta(hours=last_hour)])


def test_day_strip_squares_follow_the_plan_and_the_clock() -> None:
    from custom_components.battmind.engine.planner.overview import _day_strip

    day = datetime.datetime.combine(DAY, datetime.time(0))

    def at(hour: int, minute: int = 0) -> datetime.datetime:
        return day + datetime.timedelta(hours=hour, minutes=minute)

    data = {
        "start_of_day": day,
        "charging_sessions": {at(3): {}, at(5): {}},
        "force_discharge_timestamps": {at(5, 30): {}, at(7, 45).isoformat(): {}},  # a sale in a charge hour: the charge wins
        "blocked_solar_charge_timestamps": {at(9): {}},
        "blocked_discharge_timestamps": {at(9): "x", at(10): "x"},  # held back in a solar block hour: the block wins
    }
    first, second = _day_strip(data, at(2, 10)).split("<br>")
    assert first == "**00:00-11:59** ⬛⬛⬜🟩⬜🟩⬜🟧⬜🟨🟦⬜"  # 00 and 01 have passed, 02 is now
    assert second == "**12:00-23:59** " + "⬜" * 12
    assert _day_strip(data, at(23, 59)).count("⬛") == 23  # the last hour is not over yet
    assert "⬛" not in _day_strip(data, day)


def test_overview_with_the_rule_plan_shows_the_rule_levels() -> None:
    import re

    engine, _ = planned(0, 30, {"optimizer_control": False}, days=4)
    overview = engine.last_overview
    shadow = engine.optimizer_shadow
    assert not shadow.get("controls", False)
    levels = re.findall(r"\| (\d+%|–) \|\n", overview)
    assert levels and "–" not in levels
    first_row = re.search(r"\| \*\*00:00-(\d\d):00\*\* \| .* \| (\d+)% \|", overview)
    hours = {hour["hour"]: hour["rules_battery_level"] for hour in shadow["hours"]}
    assert first_row and int(first_row.group(2)) == round(hours[min(hours) + datetime.timedelta(hours=int(first_row.group(1)) - 1)])


def test_overview_without_a_plan_or_summary_shows_no_key_figures() -> None:
    engine, _ = planned(0, 30, {})
    engine.optimizer_shadow = None
    assert engine._plan_summary_lines("kr", "kr/kWh") == []
    lines: list[str] = []
    engine._plan_overview(lines, {}, [])
    text = "\n".join(lines)
    assert "Ingen" in text and "💰" not in text and "🟩" not in text


def test_overview_folds_the_days_after_tomorrow_into_read_more() -> None:
    engine, _ = planned(0, 30, {}, days=4)
    overview = engine.last_overview
    marker = "<details><summary><b>Se alle dage</b></summary>"
    assert overview.count(marker) <= 1
    if marker in overview:
        before, folded = overview.split(marker, 1)
        folded = folded.split("</details>\n", 1)[0] if "<details>" not in folded.split("</details>")[0] else folded
        assert before.count("#### ") <= 2  # today + tomorrow stay visible
        assert "#### " in folded


def _planned_with_cars(ev_charging) -> tuple[BattMindEngine, dict]:
    """planned(), then planned again with the Cable Juice Planner cars (ev_charging(start, end) of the first plan)."""
    engine, _ = planned(0, 30, {})
    summary = engine.optimizer_shadow["summary_optimal"]
    snap = realistic_snapshot(datetime.datetime.combine(DAY, datetime.time(0, 30)), 30, {})
    snap.ev_charging = ev_charging(summary["start"], summary["end"])
    assert engine.run_job(snap, engine.charge_if_needed).error is None  # replans: the cars are in the plan inputs
    return engine, engine.optimizer_shadow["summary_optimal"]


def test_overview_shows_the_planned_charging_of_the_cars() -> None:
    hour = datetime.timedelta(hours=1)

    def cars(start: datetime.datetime, end: datetime.datetime) -> list[dict]:
        aware = (start + 2 * hour).replace(tzinfo=TZ).astimezone(datetime.UTC).isoformat()
        return [
            {"name": "Tesla", "charge_plan": [
                {"time": (start + hour).isoformat(), "kwh": 10.0, "price": 1.99, "cost": 20.0},
                {"time": aware, "kwh": 2.5, "price": 2.0, "cost": 5.0},  # UTC -> local
                {"time": end.replace(minute=20).isoformat(), "kwh": 2.5, "price": 2.0, "cost": 5.0},  # the last hour
                {"time": (end + hour).isoformat(), "kwh": 50.0, "price": 2.0, "cost": 100.0},  # after the period
            ]},
            {"name": "Zoe", "charge_plan": [{"time": start.isoformat(), "kwh": 5.0, "price": 1.6}]},  # no cost: kwh x price
        ]

    engine, summary = _planned_with_cars(cars)
    overview = engine.last_overview
    assert "**🚗 Elbiler i perioden**" in overview
    assert "| Bil | Ladetimer | kWh | Pris | kr/kWh |" in overview
    assert "| Tesla | 3 | 15.0 | 30.00 kr | 2.00 |" in overview
    assert "| Zoe | 1 | 5.0 | 8.00 kr | 1.60 |" in overview
    assert "| **I alt** | **4** | **20.0** | **38.00 kr** | **1.90** |" in overview
    assert f"| **= Elregning inkl. elbiler** | **{summary['with']['bill'] + 38.0:.2f} kr** |" in overview
    # inside the totals, before their note
    assert overview.index("<summary><b>💰 ") < overview.index("🚗 Elbiler") < overview.index("trækkes fra regningen")


def test_cars_without_planned_charging_are_one_line_without_a_bill() -> None:
    def cars(_start: datetime.datetime, _end: datetime.datetime) -> list[dict]:
        return [{"name": "Tesla", "charge_plan": []}, {"name": "Zoe", "charge_plan": []}]

    overview = _planned_with_cars(cars)[0].last_overview
    assert "**🚗 Elbiler i perioden:** Ingen planlagt ladning" in overview
    assert "| Tesla |" not in overview and "| Zoe |" not in overview and "Elregning inkl. elbiler" not in overview


def test_a_car_without_a_plan_is_not_counted_as_no_charging() -> None:
    def cars(start: datetime.datetime, _end: datetime.datetime) -> list[dict]:
        return [
            {"name": "Tesla", "charge_plan": None},
            {"name": "Zoe", "charge_plan": [{"time": start.isoformat(), "kwh": "unknown", "price": 1.6, "cost": 8.0}]},
            {"name": "Leaf", "charge_plan": []},
        ]

    overview = _planned_with_cars(cars)[0].last_overview
    assert "| Tesla | – | – | ikke tilgængelig | – |" in overview
    assert "| Zoe | – | – | ikke tilgængelig | – |" in overview
    assert "| Leaf |" not in overview  # a car without planned charging adds nothing
    # too low with cars missing
    assert "| **I alt** |" not in overview.split("🚗")[1] and "Elregning inkl. elbiler" not in overview


def test_overview_without_cable_juice_planner_has_no_cars() -> None:
    engine, _ = planned(0, 30, {})
    assert "🚗" not in engine.last_overview and "Elregning inkl. elbiler" not in engine.last_overview


def test_bill_with_the_battery_is_the_simulated_cost() -> None:
    """breakdown()'s bill with the battery is the same as simulate() of the plan, without = no battery at all."""
    from custom_components.battmind.engine.optimizer import breakdown

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 2.0, 0.0), OptimizerHour(2, 1.0, 0.5, 0.0, 3.0)]
    actions = ["grid_charging", "force_discharge", "discharge_allowed"]
    result = breakdown(hours, 50.0, CFG, actions, 1.0)
    assert result["with"]["bill"] == pytest.approx(simulate(hours, 50.0, CFG, actions, 1.0).total, abs=0.01)
    assert result["without"]["bill"] == pytest.approx(simulate(hours, 50.0, CFG, ["blocked_solar_charge"] * 3, 1.0).total, abs=0.01)
    assert result["without"]["house_kwh"] == pytest.approx(3.0)
    assert result["without"]["solar_kwh"] == pytest.approx(3.0)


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


def test_battery_price_is_a_running_average() -> None:
    """Charged kWh come in at their price, used/sold kWh leave at the average (the price of the rest stays)."""
    from custom_components.battmind.engine.planner._helpers import _running_battery_price

    # 5 kWh at 2.00, 5 kWh charged at 1.00 -> 1.50
    assert _running_battery_price(5.0, 2.0, [(5.0, 5.0, 1.0, 0.5)]) == pytest.approx(1.5)
    # using 4 kWh doesn't change the price of the rest
    assert _running_battery_price(5.0, 2.0, [(5.0, 5.0, 1.0, 0.5), (-4.0, 0.0, 0.0, 0.0)]) == pytest.approx(1.5)
    # emptied and refilled with solar (sold for 0.50 otherwise): the old price is gone
    assert _running_battery_price(5.0, 2.0, [(-5.0, 0.0, 0.0, 0.0), (4.0, 0.0, 0.0, 0.5)]) == pytest.approx(0.5)
    # a charge hour with solar on top: the grid part at the grid price, the rest at the solar price
    assert _running_battery_price(0.0, 2.0, [(4.0, 1.0, 1.0, 0.5)]) == pytest.approx((1.0 + 3 * 0.5) / 4)
    # nothing in the battery: the start price
    assert _running_battery_price(0.0, 2.0, []) == 2.0


def test_midnight_battery_level_optimises_every_day_on_its_own() -> None:
    """use_midnight_battery_level: every day of days_to_predict is optimised until midnight (max 24 hours)."""
    from custom_components.battmind.engine.optimizer import optimize_per_day, optimize_with_rules

    engine, _ = planned(18, 60, {"use_midnight_battery_level": True}, solar=True, days=3)
    shadow = engine.optimizer_shadow
    assert shadow["controls"] is True
    assert len({row["hour"].date() for row in shadow["hours"]}) == 3

    # the same as each day optimised alone, starting at the level the day before ends with
    def hour(day: int, h: int, buy: float, sell: float) -> OptimizerHour:
        return OptimizerHour(datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(h)), buy, sell, 1.0, 0.0)

    hours = [hour(0, 22, 0.5, 0.2), hour(0, 23, 3.0, 2.0), hour(1, 0, 0.4, 0.1), hour(1, 1, 2.5, 1.5)]
    merged, explanations = optimize_per_day(hours, 30.0, CFG, 1.0, lambda _switch: True)
    first, _ = optimize_with_rules(hours[:2], 30.0, CFG, 1.0, lambda _switch: True)
    second, _ = optimize_with_rules(hours[2:], first.levels[-1], CFG, 1.0, lambda _switch: True)
    assert merged.actions == first.actions + second.actions
    assert merged.levels == first.levels + second.levels
    assert len(explanations) == 4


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


def _requested_period(days_before: int, days: int) -> dict:
    """A requested period ending with the history of _what_if_data() and starting days_before days earlier."""
    end = datetime.datetime.combine(DAY, datetime.time(), tzinfo=TZ)
    return {"start": (end - datetime.timedelta(days=days_before)).timestamp(), "end": end.timestamp(), "days": days}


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


def test_what_if_estimates_months_without_data_from_the_nearest_month() -> None:
    requested = {"2025-11": 720, "2025-12": 744, "2026-01": 744, "2026-02": 672}
    simulated = {"2025-11": 720, "2026-02": 600}
    references, from_other_months = _reference_months(requested, simulated, 168)
    # December is nearest to November, January to February; February has enough data of its own
    assert references == {"2025-12": [11], "2026-01": [2], "2026-02": [2]}
    assert from_other_months == ["2025-12", "2026-01"]
    # a tie uses both months
    references, _ = _reference_months({"2026-01": 744}, {"2025-11": 720, "2026-03": 744}, 168)
    assert references == {"2026-01": [3, 11]}
    # a month with too little data is no reference
    assert _reference_months({"2026-01": 744}, {"2025-12": 100}, 168) is None


def test_replay_plans_when_the_prices_of_the_next_day_are_published() -> None:
    morning = datetime.datetime(2026, 10, 22, 5)
    assert _known_until(morning) == datetime.datetime(2026, 10, 23)
    assert _next_planning(morning) == datetime.datetime(2026, 10, 22, 13)
    afternoon = datetime.datetime(2026, 10, 22, 13)
    assert _known_until(afternoon) == datetime.datetime(2026, 10, 24)
    assert _next_planning(afternoon) == datetime.datetime(2026, 10, 23, 13)


def test_a_forecast_day_with_quarter_prices_sells_at_most_a_quarter_of_the_rate_per_quarter() -> None:
    """A forecast day with 15-minute rows (Strømligning, Energy Price Forecast) has four sell periods per hour: a rule
    sells at most a quarter of the discharge rate in each, not the rate of a whole hour (rule plan; prices change every
    hour; 20 kWh at 90 %, 3 kW: the rate limits the sale, not the energy)."""
    engine, _ = planned(
        0, 90, {"optimizer_control": False, "usage_reserve": 0, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": False,
                "grid_charge_to_sell": True, "most_profit": False, "sell_excess_kwh_available": False},
        price_fn=lambda ts: 0.3 if ts.hour % 2 == 0 else 2.2, days=4, quarters=True,
        options={"powerwall_battery_size": 20.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.3, "powerwall_discharging_power": 3000},
    )
    quarter = abs(engine.max_kwh_discharging) / 4
    forecast_sales = [
        sale["kwh"] for day in engine.plan if isinstance(day, int) and day >= 2 for sale in engine.plan[day]["force_discharge_timestamps"].values()
    ]
    assert forecast_sales, "the forecast days sell"
    assert max(forecast_sales) <= quarter + 0.011, (max(forecast_sales), quarter)


def test_the_battery_costs_per_kwh_have_the_decimals_of_the_currency() -> None:
    """In euro a per kWh amount of the battery costs has 3 decimals (a wear cost of 0.013 is not shown as 0.01); in
    kroner 2. The totals stay at 2 decimals."""
    for scale, wear, total, shown in ((0.134, 0.013, "0.07", "0.013"), (1.0, 0.1, "0.50", "0.10")):
        engine, _ = planned(0, 30, {}, days=1, options={"price_scale": scale})
        expenses = {"kwh": 5.0, "percentage": 50.0, "solar_percentage": 0.0, "unit": 0.2, "cost_wear": 5.0 * wear, "cost_loss": 0.0}
        battery_costs = "\n".join(engine._build_overview(engine.plan, {}, expenses, {}))
        assert f"**{total} " in battery_costs and f"(**{shown} " in battery_costs, (scale, battery_costs)


def test_a_buy_to_sell_sale_shows_its_prices_per_kwh_with_the_decimals_of_the_currency() -> None:
    """In euro the details of a sale of bought energy show the buy price, the sell price, loss and wear and the profit
    per kWh with 3 decimals (a wear cost of 0.013 is not 0.01)."""
    engine, _ = planned(
        0, 30, {"optimizer_control": False, "usage_reserve": 0, "min_profit_per_kwh": 0.0, "prioritize_discharge_hours_by_energy_cost": True, "only_discharge_on_profit": False,
                "grid_charge_to_sell": True, "most_profit": False, "sell_excess_kwh_available": False},
        price_fn=lambda ts: 0.3 if ts.hour % 2 == 0 else 2.2, days=2,
        options={"price_scale": 0.134, "powerwall_battery_size": 10.0, "powerwall_charge_discharge_loss": 0.0, "powerwall_wear_cost_per_kwh": 0.013, "powerwall_discharging_power": 3000},
    )
    reasons = [
        sale["reason"] for day in engine.plan if isinstance(day, int) for sale in engine.plan[day]["force_discharge_timestamps"].values()
        if sale["title"] == "Sælger strøm købt billigt"
    ]
    assert reasons, "the scenario sells bought energy"
    assert "til **0.300 kr/kWh**" in reasons[0] and "Ladetab + slid pr. kWh: **0.013 kr/kWh**" in reasons[0], reasons[0]


def test_a_price_sensor_that_changes_to_a_subunit_keeps_the_plan_on_the_cached_prices() -> None:
    """Running with prices, then the sensor gives ct/kWh: it gives no prices (never 100 times too high), the plan stays on the
    prices it has, and nothing fails."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": False})
    cached = dict(engine.grid_price_cache["prices"])
    assert cached
    snap = realistic_snapshot(now, 40, {"optimizer_control": False})
    snap.price_data["attributes"]["sensor.price"]["unit_of_measurement"] = "ct/kWh"
    assert engine.run_job(snap, engine.update_grid_prices).error is None  # the hourly price update reads the sensor
    assert engine.price_provider.buy_prices_available() is False
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert not [message for message, title, _ in result.notifications if "error" in title.lower()]
    assert engine.grid_price_cache["prices"] == cached and engine.grid_price_cache["using_offline_prices"] is False  # the last successful prices
def test_hour_rules_group_the_periods_that_follow_each_other() -> None:
    """With 15 minute prices the periods of a rule that follow each other are one window, a gap starts a new one."""
    from custom_components.battmind.engine.planner._helpers import _group_hour_rules

    def at(hour: int, minute: int = 0) -> datetime.datetime:
        return datetime.datetime.combine(DAY, datetime.time(hour, minute))

    def reason(title: str) -> str:
        return f"<details><summary>⏳{title} (1.00/10%)</summary>body<br></details>"

    quarter = datetime.timedelta(minutes=15)
    stamps = [at(3), at(3, 15), at(3, 30), at(3, 45), at(4), at(4, 15), at(5), at(5, 15)]
    rows = [(stamp, reason("Dyreste timer")) for stamp in stamps]
    ends = {stamp: stamp + quarter for stamp in stamps}
    groups = _group_hour_rules(rows, ends)
    assert [(group[0][0], group[-1][0]) for group in groups] == [(at(3), at(4, 15)), (at(5), at(5, 15))]
    # another rule in the middle splits the window
    rows[2] = (at(3, 30), reason("Billigste timer"))
    assert [len(group) for group in _group_hour_rules(rows, ends)] == [2, 1, 3, 2]
    # rows without an end (hours) keep the old rule: the next hour follows
    hours = [(at(1), reason("Dyreste timer")), (at(2), reason("Dyreste timer")), (at(4), reason("Dyreste timer"))]
    assert [len(group) for group in _group_hour_rules(hours)] == [2, 1]


def test_overview_shows_the_charge_periods_that_follow_each_other_as_one_window() -> None:
    import re

    engine, _ = planned(3, 5, _only("most_expensive_planner"), options={"powerwall_charging_power_limit": 1000.0}, quarters=True)
    sessions = sorted(timestamp for timestamp in engine.plan[0]["charging_sessions"] if timestamp.date() == DAY)
    assert len(sessions) >= 8
    runs: list[tuple[datetime.datetime, datetime.datetime]] = []
    for timestamp in sessions:
        if runs and runs[-1][1] == timestamp:
            runs[-1] = (runs[-1][0], timestamp + datetime.timedelta(minutes=15))
        else:
            runs.append((timestamp, timestamp + datetime.timedelta(minutes=15)))
    today = engine.last_overview.split("#### I morgen")[0].split("#### I dag")[1]
    rows = re.findall(r"\| \*\*(\d\d:\d\d)-(\d\d:\d\d)\*\* \| <details><summary>(?:📦)?📈", today)
    assert rows == [(start.strftime("%H:%M"), end.strftime("%H:%M")) for start, end in runs]


def test_an_hourly_provider_is_planned_for_whole_hours_next_to_a_quarter_hour_provider() -> None:
    """The reported case: Strømligning has hourly buy prices (02-05 cheap), Energi Data Service 15 minute prices that are
    dearer. The cheap hours are planned at the cheap price and for the whole hour, not as one dear quarter each."""
    now = datetime.datetime.combine(DAY, datetime.time(0, 30))
    options = {
        **OPTIONS,
        "energidataservice_sell_entity_id": "sensor.sell",
        "stromligning_buy_current_price": "sensor.sl",
        "powerwall_charging_power_limit": 1000.0,
    }

    def with_hourly_provider(settings: dict | None) -> Snapshot:
        snap = realistic_snapshot(now, 5, settings, quarters=True)
        snap.price_data["attributes"]["sensor.sl"] = {
            "prices": [{"start": datetime.datetime.combine(DAY, datetime.time(hour)).isoformat(), "price": 0.1} for hour in range(2, 6)]
        }
        return snap

    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(with_hourly_provider(None), engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(with_hourly_provider({}), engine.charge_if_needed, True)
    assert result.error is None, result.error

    provider = engine.price_provider
    assert provider.buy_periods_in_hour(datetime.datetime.combine(DAY, datetime.time(3))) == 4
    assert provider.get_buy_price(datetime.datetime.combine(DAY, datetime.time(3, 45))) == pytest.approx(0.1)
    cheap = [timestamp for timestamp in charge_hours(engine) if timestamp.date() == DAY and 2 <= timestamp.hour < 6]
    assert {timestamp.hour for timestamp in cheap} == {2, 3, 4, 5}
    assert all(engine.charge_hours[timestamp]["Price"] == pytest.approx(0.1) for timestamp in cheap)
    # every cheap hour is a full hour at the charge power (1 kWh), however many periods it is planned in
    per_hour = _kwh_per_hour(engine)
    assert all(per_hour[datetime.datetime.combine(DAY, datetime.time(hour))] == pytest.approx(1.0, abs=0.02) for hour in (2, 3, 4, 5)), per_hour


def test_overview_of_the_optimiser_shows_its_charge_periods_on_15_minute_prices() -> None:
    """The optimiser plans hours and charges each in the cheapest quarters of the hour (split_hour_charge): the overview
    shows the periods it charges in, from the first one's own start (not from :00)."""
    import re

    engine, _ = planned(3, 5, {}, quarters=True)
    assert engine.optimizer_shadow.get("controls")
    sessions = sorted(timestamp for timestamp in engine.plan[0]["charging_sessions"] if timestamp.date() == DAY)
    assert sessions
    today = engine.last_overview.split("#### I morgen")[0].split("#### I dag")[1]
    ranges = re.findall(r"\| \*\*(\d\d):(\d\d)-(\d\d):(\d\d)\*\*", today)
    first = sessions[0]
    end = engine.price_provider.buy_period_end(first)
    assert any(start_h == f"{first.hour:02d}" and start_m == f"{first.minute:02d}" for start_h, start_m, _end_h, _end_m in ranges), (first, ranges)
    # every row ends where its last period does: the first one at its quarter's end unless the next quarter follows it
    minutes = [(int(sh) * 60 + int(sm), int(eh) * 60 + int(em)) for sh, sm, eh, em in ranges]
    assert all(start < finish or finish == 0 for start, finish in minutes), ranges
    # rows never overlap
    assert all(later[0] >= earlier[1] for earlier, later in zip(minutes, minutes[1:]) if earlier[1] != 0), ranges
    if end not in sessions:
        assert any(start_h == f"{first.hour:02d}" and start_m == f"{first.minute:02d}" and (int(end_h), int(end_m)) == (end.hour, end.minute)
                   for start_h, start_m, end_h, end_m in ranges), (first, end, ranges)


def test_cheapest_hours_rule_books_whole_hours_on_forecast_days_next_to_15_minute_prices() -> None:
    """Energi Data Service alone: 15 minute prices today and tomorrow, an hourly forecast after that. The hourly forecast
    prices are repeated over the periods of their hour, and the rule books every period of the hour it picks (it used to
    book one period of each hour on those days, a quarter of the charge power)."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    options = {**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell", "days_to_predict": 5, "powerwall_charging_power_limit": 1000.0}

    def snap(settings: dict | None) -> Snapshot:
        snapshot_ = realistic_snapshot(now, 5, settings)
        for entity in ("sensor.price", "sensor.sell"):
            attributes = snapshot_.price_data["attributes"][entity]
            for key in ("raw_today", "raw_tomorrow"):
                attributes[key] = [
                    {**row, "hour": (datetime.datetime.fromisoformat(row["hour"]) + datetime.timedelta(minutes=15 * quarter)).isoformat()}
                    for row in attributes[key]
                    for quarter in range(4)
                ]
        return snapshot_

    engine = BattMindEngine(build_config(options), "test", TEXTS)
    assert engine.run_job(snap(None), engine.startup, {"power_values": _power_values_db()}).error is None
    result = engine.run_job(snap(_only("cheapest_hour_fill_planner")), engine.charge_if_needed, True)
    assert result.error is None, result.error

    forecast_hour = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(12))
    assert engine.price_provider.buy_periods_in_hour(forecast_hour) == 4
    booked: dict[datetime.datetime, float] = {}
    for timestamp in charge_hours(engine):
        if timestamp.date() >= DAY + datetime.timedelta(days=2):
            booked[timestamp.replace(minute=0)] = booked.get(timestamp.replace(minute=0), 0.0) + engine.charge_hours[timestamp]["kWh"]
    assert sum(booked.values()) >= 4.0, booked
    # every booked hour is a whole hour at the charge power (1 kWh), except the last one that ends the need
    assert sum(1 for kwh in booked.values() if kwh >= 0.99) >= len(booked) - 1, booked
    # and never more than the charge power in an hour
    assert all(kwh <= 1.0 + 0.01 for kwh in booked.values()), booked


def test_the_periods_of_an_hour_are_booked_cheapest_first_and_never_when_over() -> None:
    from datetime import datetime as dt, timedelta
    from types import SimpleNamespace

    from custom_components.battmind.engine.planner.charging import ChargingHours
    from custom_components.battmind.engine.planner.future.charge_rules import FutureChargeRules

    def at(hour: int, minute: int) -> dt:
        return dt.combine(DAY, datetime.time(hour, minute))

    prices = {at(3, 0): 1.0, at(3, 15): 0.5, at(3, 30): 1.0, at(3, 45): 0.8, at(4, 0): 1.2, at(4, 15): 1.0, at(4, 30): 1.0, at(4, 45): 1.0}
    provider = SimpleNamespace(buy_period_end=lambda ts: min([other for other in prices if ts < other < ts.replace(minute=0) + timedelta(hours=1)] or [ts.replace(minute=0) + timedelta(hours=1)]))
    engine = SimpleNamespace(price_provider=provider, now=lambda: at(3, 20))
    engine.period_has_ended = lambda ts: ChargingHours.period_has_ended(engine, ts)
    ctx = SimpleNamespace(grid_prices=prices, now=at(3, 20), grid_hour_prices={at(3, 0): 0.825, at(4, 0): 1.05})
    # 03:00 is over (03:15 is running): the others cheapest first, the earlier one on the same price
    assert ChargingHours.periods_of_hour_by_price(engine, ctx, at(3, 45)) == [at(3, 15), at(3, 45), at(3, 30)]
    assert ChargingHours.periods_of_hour_by_price(engine, ctx, at(4, 0)) == [at(4, 15), at(4, 30), at(4, 45), at(4, 0)]
    assert ChargingHours.periods_of_hour_by_price(engine, ctx, at(9, 0)) == []
    # the price of an hour is the average of its periods; a price repeated over the whole hour stays exactly that price
    hourly = SimpleNamespace(grid_prices={at(5, 0): 0.1, at(6, 0): 0.3, at(6, 30): 0.3}, grid_hour_prices={at(5, 0): 0.1000000001, at(6, 0): 0.3000000001})
    assert FutureChargeRules.hour_prices(engine, ctx) == {at(3, 0): 0.825, at(4, 0): 1.05}
    assert FutureChargeRules.hour_prices(engine, hourly) == {at(5, 0): 0.1, at(6, 0): 0.3}


def test_a_gap_in_an_hour_gives_periods_that_do_not_overlap() -> None:
    from custom_components.battmind.prices import CombinedPriceProvider
    from custom_components.battmind.const import default_options

    provider = CombinedPriceProvider(build_config(default_options()), [])
    hour = datetime.datetime.combine(DAY, datetime.time(2))
    provider.buy_prices = {hour: 1.0, hour + datetime.timedelta(minutes=30): 1.0, hour + datetime.timedelta(minutes=45): 1.0}
    assert provider.buy_period_end(hour) == hour + datetime.timedelta(minutes=30)
    assert provider.buy_period_end(hour + datetime.timedelta(minutes=30)) == hour + datetime.timedelta(minutes=45)
    assert provider.buy_period_end(hour + datetime.timedelta(minutes=45)) == hour + datetime.timedelta(hours=1)
    # an hour without prices of its own (from the price history) is one period
    assert provider.buy_period_end(hour + datetime.timedelta(hours=3)) == hour + datetime.timedelta(hours=4)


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


@pytest.mark.parametrize("hours", [365 * 24, 365 * 24 // 2])
def test_module_payback_before_wear_adds_the_difference_in_wear_back(hours: int) -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(hours)
    # per hour: the profit after wear of each setup and its wear
    cases = []
    for module_count, (profit, wear) in enumerate([(1.0, 0.25), (1.5, 0.5), (1.25, 1.0)]):
        months = {
            key: {"hours": count, "profit": count * profit, "bill": 0.0, "wear": count * wear}
            for key, count in monthly_hours.items()
        }
        cases.append((module_count, float(module_count), months, sum(item["profit"] for item in months.values())))
    annualization = _module_annualization(timestamps, period, datetime.timezone.utc)

    def estimate(items):
        return _module_annual_estimate(
            period, datetime.timezone.utc, timestamps, items, annualization, 10000.0,
            missing_sell_price=False, missing_sell_cost=False,
        )

    rows = estimate(cases)["rows"]

    assert [row["annual_wear"] for row in rows] == [2190.0, 4380.0, 8760.0]
    first, second = rows[1]["marginal_vs_previous"], rows[2]["marginal_vs_previous"]
    # the gain and its payback keep their meaning: after wear
    assert (first["annual_gain"], first["payback_years"]) == (4380.0, 2.28)
    assert (first["annual_saving_before_wear"], first["payback_before_wear_years"]) == (6570.0, 1.52)
    # a module that does not cover its own wear still saves before wear
    assert (second["annual_gain"], second["payback_years"]) == (-2190.0, None)
    assert (second["annual_saving_before_wear"], second["payback_before_wear_years"]) == (2190.0, 4.57)
    assert rows[2]["cumulative_vs_baseline"]["annual_saving_before_wear"] == 8760.0
    assert rows[0]["marginal_vs_previous"]["annual_saving_before_wear"] is None

    # a missing wear is never treated as 0
    for months in (case[2] for case in cases):
        for month in months.values():
            del month["wear"]
    old = estimate(cases)["rows"]
    assert all(row["annual_wear"] is None for row in old)
    assert old[1]["marginal_vs_previous"]["annual_saving_before_wear"] is None
    assert old[1]["marginal_vs_previous"]["payback_before_wear_years"] is None


def test_what_if_months_carry_the_wear_of_the_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine, _ = planned(3, 40, {"optimizer_control": True}, solar=True)
    data = _what_if_data(engine)
    estimate, seen = what_if_module._module_annual_estimate, []

    def capture(period, tz, timestamps, cases, *args, **kwargs):
        seen.extend(cases)
        return estimate(period, tz, timestamps, cases, *args, **kwargs)

    monkeypatch.setattr(what_if_module, "_module_annual_estimate", capture)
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


@pytest.mark.parametrize(
    "hours, flags, method, reason",
    [
        (365 * 24, {}, "strict", None),
        (365 * 24 // 2, {}, "estimated", None),
        (365 * 24, {"missing_sell_price": True}, "unavailable", "missing_sell_price"),
        (365 * 24, {"missing_sell_cost": True}, "unavailable", "missing_sell_cost"),
        (365 * 24 // 2 - 1, {}, "unavailable", "insufficient_coverage"),
    ],
)
def test_the_current_payback_follows_the_eligibility_of_the_yearly_figures(hours, flags, method, reason) -> None:
    period, timestamps, monthly_hours = _annual_estimate_fixture(hours)
    # per hour: 0.25 gained after wear, 0.05 of wear
    months = {
        key: {"hours": count, "profit": count * 0.25, "bill": count * 1.0, "wear": count * 0.05}
        for key, count in monthly_hours.items()
    }
    current = {"months": months, "profit": sum(month["profit"] for month in months.values())}

    payback = what_if_module._current_payback(
        period, datetime.timezone.utc, timestamps, current, 10.0, 26280.0,
        **{"missing_sell_price": False, "missing_sell_cost": False, **flags},
    )

    assert (payback["method"], payback["status_reason"]) == (method, reason)
    if method == "unavailable":
        values = ("annual_gain", "annual_wear", "annual_saving_before_wear", "payback_before_wear_years")
        assert [payback[key] for key in values] == [None] * 4
    else:
        # a year of 8760 hours: 2190 after wear, 438 of wear, 26280 / 2628 = 10 years
        assert (payback["annual_gain"], payback["annual_wear"]) == (2190.0, 438.0)
        assert (payback["annual_saving_before_wear"], payback["payback_before_wear_years"]) == (2628.0, 10.0)
        assert payback["estimated_hours"] == 8760 - hours


@pytest.mark.parametrize("quarters", [False, True], ids=["hourly", "quarters"])
def test_a_charge_added_later_in_the_day_keeps_the_levels_before_it(quarters: bool, monkeypatch) -> None:
    """add_charging_to_days recomputes the flow from the hour before the charge: that hour starts where the hour before it
    ends, not at the battery level now. From an empty battery that is charged in the first hours, a later charge (buy to
    sell) made the plan forget the earlier charges until the next recalculation, so the rules sized their sales and the
    room in the battery on levels that were wrong. After every added charge the flow is what a recalculation from now
    gives."""
    from custom_components.battmind.engine.planner.future.support import FutureSupport

    original = FutureSupport.add_charging_to_days
    checked: list = []

    def add_charging_to_days(self, ctx, timestamp):
        original(self, ctx, timestamp)
        recalculated = deepcopy(ctx.charging_plan)
        for day in range(ctx.amount_of_days):
            self.battery_level_flow_prediction(
                recalculated, ctx.config, ctx.efficiency, ctx.forecast_type, ctx.get_battery_level, ctx.kwh_to_percentage, ctx.max_kwh_charging,
                ctx.max_kwh_discharging, ctx.now, day, ctx.now.hour if day == 0 else 0, reset_hour=True,
            )
        for day in range(ctx.amount_of_days):
            for hour, flow in ctx.charging_plan[day]["battery_level_flow"].items():
                assert sum(flow) == pytest.approx(sum(recalculated[day]["battery_level_flow"][hour]), abs=1e-6), (timestamp, day, hour)
        checked.append(timestamp)

    monkeypatch.setattr(FutureSupport, "add_charging_to_days", add_charging_to_days)
    planned(0, 10.0, {**OFF, "grid_charge_to_sell": True}, options={"powerwall_battery_size": 10.0}, quarters=quarters)
    # charges after the first hours were added (the case the bug needs)
    assert any(timestamp.hour >= 2 for timestamp in checked) and any(timestamp.hour < 2 for timestamp in checked)
    # also on a later day, where the day starts at the end of the day before
    assert any(timestamp.date() > min(checked).date() and timestamp.hour >= 2 for timestamp in checked), checked


# the bill of the period with neither solar panels nor battery ---------------------------------------------------------------


def test_the_bill_without_solar_and_battery_is_all_the_use_at_the_buy_prices() -> None:
    from custom_components.battmind.engine.optimizer import without_solar_and_battery

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 0.0, 4.0), OptimizerHour(2, 1.0, 0.5, 2.0, 0.0)]
    # the use of an hour with a solar surplus is bought too: that is what the sun saved there
    result = without_solar_and_battery(hours, {0: 1.0, 1: 2.5, 2: 2.0})
    assert result == {"house_kwh": 5.5, "house_cost": 10.0, "paid": 10.0, "bill": 10.0, "estimated": 0}


@pytest.mark.parametrize("use", [None, float("nan"), float("inf"), -0.5, True, "1.0"], ids=repr)
def test_an_hour_without_a_use_is_estimated_at_the_average_of_the_others_never_free(use) -> None:
    """A missing use (or one that is no number) is not 0: the hour is the average of the hours that have one, and it is counted."""
    from custom_components.battmind.engine.optimizer import without_solar_and_battery

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 1.0, 0.0), OptimizerHour(2, 3.0, 2.0, 2.0, 0.0)]
    result = without_solar_and_battery(hours, {0: 1.0, 1: use, 2: 3.0})
    cost = 1.0 * 0.5 + 2.0 * 3.0 + 3.0 * 3.0  # (the hour without a use is the 2.0 average of 1.0 and 3.0, at its own buy price 3.0)
    assert result == {"house_kwh": 6.0, "house_cost": cost, "paid": cost, "bill": cost, "estimated": 1}
    assert without_solar_and_battery(hours, {0: 1.0}) is None  # most of the period would be a guess


def test_a_period_without_any_use_has_no_bill_without_solar_and_battery() -> None:
    from custom_components.battmind.engine.optimizer import without_solar_and_battery

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0)]
    assert without_solar_and_battery(hours, {}) is None and without_solar_and_battery([], {}) is None


def test_breakdown_is_unchanged_by_the_bill_without_solar_and_battery() -> None:
    """The what-if sums the keys of breakdown()'s "without" column: the new bill never goes into it."""
    from custom_components.battmind.engine.optimizer import breakdown

    hours = [OptimizerHour(0, 0.5, 0.2, 1.0, 0.0), OptimizerHour(1, 3.0, 2.0, 2.0, 0.0), OptimizerHour(2, 1.0, 0.5, 0.0, 3.0)]
    result = breakdown(hours, 50.0, CFG, ["grid_charging", "force_discharge", "discharge_allowed"], 1.0)
    assert set(result) == {
        "without", "with", "profit", "profit_per_kwh", "delivered_house_kwh", "charged_grid_kwh", "charged_solar_kwh", "end_level", "start", "end",
    }
    assert set(result["without"]) == {
        "house_kwh", "house_cost", "battery_kwh", "battery_cost", "solar_kwh", "solar_income", "sold_kwh", "sold_income", "wear",
        "energy_value", "paid", "earned", "bill",
    }


SUN_OPTIONS = {"production_entity_id": "sensor.solar_production"}


@pytest.mark.parametrize("optimizer_control", [True, False])
def test_the_plan_total_has_a_column_without_solar_and_battery_and_what_the_sun_saves(optimizer_control: bool, monkeypatch) -> None:
    monkeypatch.setattr(BattMindEngine, "local_energy_prediction", lambda self: None)  # the surplus of the test stays (planned())
    engine, _ = planned(0, 30, {"optimizer_control": optimizer_control, "solar_charging": True}, solar=True, options=SUN_OPTIONS)
    shadow = engine.optimizer_shadow
    bare = shadow["without_all"]
    assert bare is not None and bare["paid"] == bare["bill"] == bare["house_cost"]
    summary = shadow["summary_optimal" if optimizer_control else "summary_rules"]
    without, with_battery = summary["without"], summary["with"]
    # the use of the sun's surplus hours is bought in this column, free (and the surplus sold) in the next one; the use of this
    # setup in those hours is 0 (the unit test above has a use in a surplus hour)
    assert bare["paid"] >= without["paid"] and bare["house_kwh"] >= without["house_kwh"]
    saving = bare["paid"] - without["paid"] - without["earned"]
    assert saving > 0.0
    overview = engine.last_overview
    assert "|  | 🧾 | Uden batteri | Med batteri | Forskel |" in overview  # the head is an emoji (the explanation has it)
    assert "|:---|---:|---:|---:|---:|" in overview
    assert f"| **💸 Betalt for strøm** | **{bare['paid']:.2f} kr** | **{without['paid']:.2f} kr** | **{with_battery['paid']:.2f} kr** |" in overview
    assert f"| **= Elregning for perioden** | **{bare['bill']:.2f} kr** | **{without['bill']:.2f} kr** | **{with_battery['bill']:.2f} kr** |" in overview
    # no income, no battery and no energy in the first column
    assert "| **💵 Tjent på salg** | **–** |" in overview
    assert f"| **☀️ Solcellerne sparer** | {saving:.2f} kr |" in overview
    assert f"| **💰 Solceller og batteri sparer sammen** | {saving + summary['profit']:.2f} kr |" in overview
    assert "Planen tæller kun soloverskuddet" in overview  # the limit of the plan's sun, in the note of the totals
    # the title (the battery's profit) is not changed by the column
    assert f"💰 I alt: {summary['profit']:.2f} kr" in overview


def test_the_plan_total_has_no_column_without_solar_panels_or_with_solar_charging_off(monkeypatch) -> None:
    monkeypatch.setattr(BattMindEngine, "local_energy_prediction", lambda self: None)
    plain = planned(0, 30, {"solar_charging": True}, solar=True)[0]  # no solar panels in the setup
    assert plain.optimizer_shadow["without_all"] is None
    assert "🧾" not in plain.last_overview and "Solcellerne sparer" not in plain.last_overview
    assert "|  | Uden batteri | Med batteri | Forskel |" in plain.last_overview

    off = planned(0, 30, {"solar_charging": False}, solar=True, options=SUN_OPTIONS)[0]
    assert off.optimizer_shadow["without_all"] is None
    assert "🧾" not in off.last_overview


def test_the_plan_total_has_no_column_when_fewer_than_half_of_the_hours_have_a_use(monkeypatch) -> None:
    monkeypatch.setattr(BattMindEngine, "local_energy_prediction", lambda self: None)
    import custom_components.battmind.engine.optimizer as optimizer_module
    import custom_components.battmind.engine.planner.future.optimizer as future

    seen = []

    def wrapped(hours, gross_kwh):
        seen.append(len(gross_kwh))
        return optimizer_module.without_solar_and_battery(hours, {key: value for key, value in gross_kwh.items() if key == hours[0].timestamp})

    monkeypatch.setattr(future, "without_solar_and_battery", wrapped)
    engine, _ = planned(0, 30, {"solar_charging": True}, solar=True, options=SUN_OPTIONS)
    assert seen and engine.optimizer_shadow["without_all"] is None
    assert "🧾" not in engine.last_overview and "Solcellerne sparer" not in engine.last_overview


def test_the_plan_total_marks_an_estimated_column_with_an_approx_sign(monkeypatch) -> None:
    """One hour without a use is the average of the others: the figures of the column and the sun's saving have a ≈ in front."""
    monkeypatch.setattr(BattMindEngine, "local_energy_prediction", lambda self: None)
    import custom_components.battmind.engine.optimizer as optimizer_module
    import custom_components.battmind.engine.planner.future.optimizer as future

    def wrapped(hours, gross_kwh):
        return optimizer_module.without_solar_and_battery(hours, {key: value for key, value in gross_kwh.items() if key != hours[1].timestamp})

    monkeypatch.setattr(future, "without_solar_and_battery", wrapped)
    engine, _ = planned(0, 30, {"solar_charging": True}, solar=True, options=SUN_OPTIONS)
    bare = engine.optimizer_shadow["without_all"]
    assert bare is not None and bare["estimated"] == 1
    assert f"| **💸 Betalt for strøm** | **≈{bare['paid']:.2f} kr** |" in engine.last_overview
    assert "| **☀️ Solcellerne sparer** | ≈" in engine.last_overview and "| **💰 Solceller og batteri sparer sammen** | ≈" in engine.last_overview


def test_overview_says_why_nothing_is_sold_on_a_day() -> None:
    """The reason of the planner's sale check is shown on a day without a sale, and only then (the plan itself is unchanged)."""
    # the excess must cover at least 1000 kWh: no hour can take it, so the day has no sale
    settings = {"optimizer_control": False, "min_sell_kwh": 1000, "most_profit": False, "grid_charge_to_sell": False,
                "force_powerwall_max_hours_old_discharge": False, "discharge_before_solar": False}
    engine, _ = planned(0, 30, settings, days=1)
    assert not sales(engine)
    overview = engine.last_overview
    assert TEXTS["ui.reason.title.no_excess"] in overview
    assert TEXTS["ui.reason.min_kwh_to_sell"] in overview
    assert TEXTS["ui.reason.stopped_by.min_total_profit"] not in overview


def test_overview_names_the_best_hour_when_the_price_pays_but_another_limit_stops_the_sale() -> None:
    """The excess is there, but the minimum total profit of a sale is out of reach: the best hour's numbers are shown."""
    settings = {"optimizer_control": False, "min_total_profit": 100000, "most_profit": False, "grid_charge_to_sell": False,
                "force_powerwall_max_hours_old_discharge": False, "discharge_before_solar": False}
    engine, _ = planned(0, 90, settings, solar=True, days=1)  # a full battery and sun: there is excess to sell
    assert not sales(engine)
    overview = engine.last_overview
    assert TEXTS["ui.reason.title.no_good_sell_time"] in overview
    assert TEXTS["ui.reason.profit_per_kwh"] in overview
    assert TEXTS["ui.reason.stopped_by.min_total_profit"] in overview  # the one limit that stopped the best hour
    assert TEXTS["ui.reason.stopped_by.min_profit_per_kwh"] not in overview


def test_overview_hides_the_reason_on_a_day_with_a_sale() -> None:
    engine, _ = planned(0, 30, {}, days=1, solar=True, negative=True)
    assert sales(engine)
    assert TEXTS["ui.reason.title.no_good_sell_time"] not in engine.last_overview
    assert TEXTS["ui.reason.title.no_excess"] not in engine.last_overview


def _plan_figures(engine) -> dict:
    """What the plan does: the sales and the charge sessions of each day, as text (the reason of a day is not part of it)."""
    return {
        day: (sorted(str(ts) for ts in engine.plan[day]["force_discharge_timestamps"]),
              sorted(str(ts) for ts in engine.plan[day]["charging_sessions"]))
        for day in (0, 1)
    }


def _optimiser_reason_prefixes() -> tuple[str, ...]:
    return tuple(TEXTS[f"ui.reason.{key}"].split("{")[0] for key in (
        "optimizer_keeps_energy", "optimizer_no_sale", "rest_of_day_keeps_energy", "rest_of_day_no_sale"))


def test_the_optimiser_gives_the_reason_of_a_day_without_sale_and_the_plan_is_the_same_without_it(monkeypatch) -> None:
    """With the optimiser in control: the day without a sale names the optimiser's own reason (never a rule title), and the
    plan is the same as without the text."""
    from custom_components.battmind.engine.planner.future.optimizer import FutureOptimizer

    settings = {"optimizer_control": True, "sell_excess_kwh_available": True}
    options = {"powerwall_wear_cost_per_kwh": 5.0}  # no sell price covers the wear, so the optimiser sells nothing
    engine, _ = planned(0, 30, settings, solar=True, days=2, options=options)
    with_text = {day: engine.plan[day].get("force_discharge_timestamps_empty") for day in (0, 1) if not engine.plan[day]["force_discharge_timestamps"]}
    figures = _plan_figures(engine)
    assert any(with_text.values()), "the scenario has a day without a sale that gets a reason"
    for day, text in with_text.items():
        assert text is None or text.startswith(_optimiser_reason_prefixes()), text  # the optimiser's own text, or none
        assert TEXTS["ui.reason.title.no_excess"] not in str(text) and TEXTS["ui.reason.title.no_good_sell_time"] not in str(text)

    monkeypatch.setattr(FutureOptimizer, "optimal_no_sale_reason", lambda self, *args, **kwargs: "")
    engine_plain, _ = planned(0, 30, settings, solar=True, days=2, options=options)
    assert _plan_figures(engine_plain) == figures  # the text changes no plan figure

    monkeypatch.setattr(FutureOptimizer, "optimal_no_sale_reason", lambda self, *args, **kwargs: 1 / 0)  # a failing text
    engine_failing, _ = planned(0, 30, settings, solar=True, days=2, options=options)
    assert _plan_figures(engine_failing) == figures  # the plan is applied in full, without the reason
    assert not any(engine_failing.plan[day].get("force_discharge_timestamps_empty") for day in (0, 1))


def test_with_every_sale_rule_off_the_optimiser_shows_no_reason_and_no_rule_title() -> None:
    from custom_components.battmind.engine.planner.future.optimizer import SALE_RULES

    engine, _ = planned(0, 30, {"optimizer_control": True, **dict.fromkeys(SALE_RULES, False)}, solar=True, days=1)
    assert not engine.plan[0]["force_discharge_timestamps"]  # the optimiser may not sell either
    assert not engine.plan[0].get("force_discharge_timestamps_empty")
    assert TEXTS["ui.reason.title.no_excess"] not in engine.last_overview
