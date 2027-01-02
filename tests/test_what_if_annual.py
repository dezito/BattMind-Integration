"""The yearly figures of the what-if simulator (engine/whatif/annual.py): months without data, when a year counts, the payback."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.engine.optimizer import OptimizerHour
from custom_components.battmind.engine.whatif.replay import _segments
from custom_components.battmind.engine.whatif import engine_part as what_if_module
from custom_components.battmind.engine.whatif.annual import (
    _annualized_module_gain,
    _module_annual_estimate,
    _module_annualization,
    _module_dst_resets,
    _module_payback,
    _reference_months,
)

from .engine_helpers import TZ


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
