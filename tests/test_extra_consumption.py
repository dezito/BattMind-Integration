"""A period of extra consumption (engine/extra_consumption.py, coordinator/extra_consumption.py): the plan, the history, the
table and the entities."""
from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from homeassistant.core import HomeAssistant

from custom_components.battmind.const import DOMAIN, build_config
from custom_components.battmind.coordinator.extra_consumption import fill_period
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.extra_consumption import (
    ExtraPeriod, clean_hours, elapsed_hours, extra_kwh, extra_period,
)
from custom_components.battmind.management.backup import BACKUP_DIR
from custom_components.battmind.utils.codec import decode

from .conftest import PREFIX
from .engine_helpers import (
    DAY, OPTIONS, SOLAR_OPTIONS, TEXTS, TZ, _hourly_statistics, _measured_consumption, plan, snapshot,
    started_engine,
)

KW, PERCENT, START, END = "extra_consumption_kw", "extra_consumption_percent", "extra_consumption_start", "extra_consumption_end"


def at(hour: int, minute: int = 0, days: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(DAY + datetime.timedelta(days=days), datetime.time(hour, minute))


def settings(kw: float = 0.0, percent: float = 0.0, start=None, end=None) -> dict:
    return {KW: kw, PERCENT: percent, START: start, END: end}


# --------------------------------------------------------------------------- #
# The period
# --------------------------------------------------------------------------- #


def test_no_amount_or_no_valid_window_is_no_period() -> None:
    now = at(10)
    assert extra_period(0, 0, at(12), at(14), now) is None
    assert extra_period(None, "unknown", at(12), at(14), now) is None
    assert extra_period(-5, float("nan"), at(12), at(14), now) is None
    assert extra_period(5, 0, at(14), at(12), now) is None  # the end before the start
    assert extra_period(5, 0, at(14), at(14), now) is None


def test_a_period_without_start_starts_now_and_without_end_ends_at_midnight() -> None:
    now = at(10, 20)
    assert extra_period(5, 0, None, None, now) == ExtraPeriod(now, at(0, days=1), 5.0, 0.0)
    assert extra_period(0, 50, at(12), None, now) == ExtraPeriod(at(12), at(0, days=1), 0.0, 50.0)


def test_the_extra_follows_the_part_of_the_hour_the_period_covers() -> None:
    period = ExtraPeriod(at(14, 30), at(16, 15), 4.0, 0.0)
    assert extra_kwh(period, at(13), 1.0) == 0.0
    assert extra_kwh(period, at(14), 1.0) == pytest.approx(2.0)  # half an hour of 4 kW
    assert extra_kwh(period, at(15), 1.0) == pytest.approx(4.0)
    assert extra_kwh(period, at(16), 1.0) == pytest.approx(1.0)
    assert extra_kwh(period, at(17), 1.0) == 0.0
    share = ExtraPeriod(at(14, 30), at(16), 0.0, 50.0)
    assert extra_kwh(share, at(14), 2.0) == pytest.approx(0.5)  # 50 % of 2 kWh for half the hour
    assert extra_kwh(share, at(15), 2.0) == pytest.approx(1.0)
    assert extra_kwh(share, at(15), float("nan")) == 0.0  # an unknown forecast gives no share
    assert extra_kwh(None, at(15), 2.0) == 0.0


def test_the_hour_going_on_is_a_whole_hour_figure_of_the_minutes_left() -> None:
    """The plan scales the hour going on by the part that is left: the extra of that hour is the period's part of what is left,
    so the plan's scaling gives the kWh of the minutes left (not the part of the whole hour scaled a second time)."""
    period = ExtraPeriod(at(14, 20), at(16), 4.0, 0.0)
    assert extra_kwh(period, at(14), 1.0) == pytest.approx(4.0 * 40 / 60)  # a later plan: the part of the whole hour
    now = at(14, 20).replace(second=30)
    assert extra_kwh(period, at(14), 1.0, now) == pytest.approx(4.0)  # 40 minutes left, all in the period
    assert extra_kwh(period, at(14), 1.0, now) * (1 - now.minute / 60) == pytest.approx(4.0 * 40 / 60)
    ending = ExtraPeriod(at(13), at(14, 45), 4.0, 0.0)
    assert extra_kwh(ending, at(14), 1.0, at(14, 30)) == pytest.approx(2.0)  # 15 of the 30 minutes left
    assert extra_kwh(ending, at(15), 1.0, at(14, 30)) == 0.0
    assert extra_kwh(period, at(15), 1.0, now) == pytest.approx(4.0)  # a later hour is a whole hour


def test_the_hours_covered_so_far() -> None:
    period = ExtraPeriod(at(14, 30), at(17), 4.0, 0.0)
    assert elapsed_hours(period, at(14, 10), at(0)) == []  # not started
    assert elapsed_hours(period, at(15, 5), at(0)) == [at(14), at(15)]
    assert elapsed_hours(period, at(20), at(0)) == [at(14), at(15), at(16)]
    assert elapsed_hours(period, at(20), at(16)) == [at(16)]  # older than the history are forgotten
    assert clean_hours([at(16), at(14), at(14), "x", at(15, 30), at(12).replace(tzinfo=TZ)]) == [at(14), at(16)]
    assert clean_hours(None) == []


def test_a_period_over_the_spring_change_adds_the_extra_to_every_hour_of_the_plan() -> None:
    """Naive local hours like the plan's: the hour the clock skips is one hour of the plan too, nothing breaks."""
    day = datetime.date(2027, 3, 28)  # Europe: 02:00 -> 03:00
    start, end = datetime.datetime.combine(day, datetime.time(0)), datetime.datetime.combine(day, datetime.time(6))
    period = ExtraPeriod(start, end, 2.0, 0.0)
    assert [extra_kwh(period, start + datetime.timedelta(hours=hour), 0.5) for hour in range(7)] == [2.0] * 6 + [0.0]


# --------------------------------------------------------------------------- #
# Filling in the fields (like a trip in Cable Juice Planner)
# --------------------------------------------------------------------------- #


def test_a_value_alone_is_today_from_now() -> None:
    values = fill_period({**settings(), KW: 5.0}, KW, at(10, 20))
    assert values == settings(kw=5.0, start=at(10, 20), end=at(0, days=1))


def test_kw_and_percent_exclude_each_other() -> None:
    values = fill_period({**settings(percent=50.0, start=at(12), end=at(14)), KW: 3.0}, KW, at(10))
    assert values == settings(kw=3.0, start=at(12), end=at(14))
    values = fill_period({**values, PERCENT: 25.0}, PERCENT, at(10))
    assert values == settings(percent=25.0, start=at(12), end=at(14))
    # 0 clears nothing
    assert fill_period({**values, KW: 0.0}, KW, at(10))[PERCENT] == 25.0


def test_a_start_without_a_valid_end_ends_at_midnight() -> None:
    assert fill_period({**settings(kw=2.0), START: at(18, days=1)}, START, at(10))[END] == at(0, days=2)
    assert fill_period({**settings(kw=2.0, end=at(12)), START: at(13)}, START, at(10))[END] == at(0, days=1)
    assert fill_period({**settings(kw=2.0, end=at(15)), START: at(13)}, START, at(10))[END] == at(15)  # a valid end is kept


def test_a_start_is_now_or_later() -> None:
    """A period is planned from now on: a start set back in time starts now, so nothing already measured is changed."""
    values = fill_period({**settings(kw=2.0), START: at(8, days=-5)}, START, at(10, 15))
    assert values[START] == at(10, 15) and values[END] == at(0, days=1)
    assert fill_period({**settings(kw=2.0), START: at(9)}, START, at(10, 15))[START] == at(10, 15)
    assert fill_period({**settings(kw=2.0), START: at(11)}, START, at(10, 15))[START] == at(11)
    # a period going on keeps its start when another field changes
    assert fill_period({**settings(kw=2.0, start=at(9), end=at(20)), KW: 3.0}, KW, at(10, 15))[START] == at(9)


def test_an_end_moves_a_start_that_is_not_before_it() -> None:
    assert fill_period({**settings(kw=2.0), END: at(15)}, END, at(10))[START] == at(10)  # from now
    assert fill_period({**settings(kw=2.0, start=at(16)), END: at(15)}, END, at(10))[START] == at(14)
    assert fill_period({**settings(kw=2.0, start=at(12)), END: at(15)}, END, at(10))[START] == at(12)
    assert fill_period({**settings(kw=2.0, start=at(12)), END: at(10, 30)}, END, at(10))[START] == at(10)  # not before now
    # an end in the past leaves no period (it is cleared at the next plan)
    values = fill_period({**settings(kw=2.0), END: at(9)}, END, at(10))
    assert extra_period(values[KW], values[PERCENT], values[START], values[END], at(10)) is None


# --------------------------------------------------------------------------- #
# The plan
# --------------------------------------------------------------------------- #


def test_the_plan_adds_the_extra_to_the_hours_of_the_period() -> None:
    now = at(3, 30)
    engine = started_engine(now, 50)
    plan(engine, now, 50)
    normal = {kind: dict(engine.plan[0]["hour_cost_prediction"][kind]) for kind in ("ema", "trend", "average")}

    plan(engine, now, 50, settings(kw=5.0, start=at(10, 30), end=at(12)))
    prediction = engine.plan[0]["hour_cost_prediction"]
    for kind in ("ema", "trend", "average"):
        assert prediction[kind][9]["kwh"] == pytest.approx(normal[kind][9]["kwh"])
        assert prediction[kind][10]["kwh"] == pytest.approx(normal[kind][10]["kwh"] + 2.5)
        assert prediction[kind][11]["kwh"] == pytest.approx(normal[kind][11]["kwh"] + 5.0)
        assert prediction[kind][12]["kwh"] == pytest.approx(normal[kind][12]["kwh"])
        assert prediction[kind][11]["cost"] == pytest.approx(prediction[kind][11]["price"] * prediction[kind][11]["kwh"])
    assert engine.plan[1]["hour_cost_prediction"]["ema"][11]["kwh"] == pytest.approx(0.6)  # tomorrow is normal

    plan(engine, now, 50, settings(percent=50.0, start=at(18), end=at(20)))
    assert engine.plan[0]["hour_cost_prediction"]["ema"][18]["kwh"] == pytest.approx(1.5 * 1.5)
    assert engine.plan[0]["hour_cost_prediction"]["ema"][20]["kwh"] == pytest.approx(1.5)
    # the reserve reads the same figure
    snap = snapshot(now, 50, settings(percent=50.0, start=at(18), end=at(20)))
    assert engine.run_job(snap, engine.consumption_forecast_kwh, at(18), "ema", 1.0).value == pytest.approx(2.25)
    assert engine.run_job(snap, engine.consumption_forecast_kwh, at(18), "ema", 1.0, False).value == pytest.approx(1.5)


def test_a_new_period_makes_a_new_plan() -> None:
    """The settings are part of the plan's inputs: a period that is set or changed is planned at once."""
    now = at(3, 30)
    engine = started_engine(now, 50)
    plan(engine, now, 50)
    hashes = [engine.run_job(snapshot(now, 50, values), engine.plan_inputs_hash).value for values in (
        {}, settings(kw=5.0, start=at(10), end=at(12)), settings(kw=6.0, start=at(10), end=at(12)),
        settings(kw=6.0, start=at(10), end=at(13)),
    )]
    assert len(set(hashes)) == 4


def test_the_extra_takes_the_solar_surplus_first() -> None:
    """The prediction is the surplus after the normal consumption: 3 kW of extra in an hour with 4 kWh of surplus leaves 1."""
    now = at(3, 30)
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    noon = at(12)
    snap = snapshot(now, 50, settings(kw=3.0, start=at(11), end=at(14)))
    snap.solcast = {"sensor.solcast_today": [
        {"period_start": (noon + datetime.timedelta(hours=hour)).replace(tzinfo=TZ), "pv_estimate": kwh} for hour, kwh in ((0, 4.6), (1, 2.6))
    ]}
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None
    solar = engine.plan[0]["solar_kwh_prediction"]
    assert solar[12] == pytest.approx(4.0 - 3.0)  # 4.6 kWh - 0.6 kWh of the house - 3 kWh extra
    assert solar[13] == 0.0  # 2 kWh of surplus is used up
    prediction = engine.plan[0]["hour_cost_prediction"]
    for kind in ("ema", "trend", "average"):
        # the sun still covers the normal use: the plan counts the 1 kWh of the extra the surplus leaves, not 0.6 + 3 kWh
        assert prediction[kind][13]["kwh"] == pytest.approx(3.0 - 2.0)
        assert prediction[kind][13]["cost"] == pytest.approx(prediction[kind][13]["price"] * 1.0)
        # the house's whole use stays for the storm warning, the line without the sun and the published forecast
        assert prediction[kind][13]["gross_kwh"] == pytest.approx(0.6 + 3.0)
        assert "gross_kwh" not in prediction[kind][12]
        assert prediction[kind][12]["kwh"] == pytest.approx(0.6 + 3.0)  # a surplus left: the sun covers the house
        assert prediction[kind][11]["kwh"] == pytest.approx(0.6 + 3.0)  # no surplus: the whole use
    published = result.attributes["powerwall_action"]["hour_cost_prediction_ema"]
    assert published[at(13)] == pytest.approx(3.6)
    # the table shows the house's use with the extra, and the sun where a surplus is left
    rows = {row["hour"]: row for row in result.attributes["extra_consumption"]["hours"]}
    assert rows[at(13).isoformat()]["normal_kwh"] == pytest.approx(0.6) and rows[at(13).isoformat()]["kwh"] == pytest.approx(3.6)
    assert rows[at(12).isoformat()]["plan"] == "sun"


def test_the_storm_warning_and_the_line_without_the_sun_get_the_whole_use_of_a_netted_hour(monkeypatch) -> None:
    """A safety level must not count the sun twice: the storm warning needs the house's use with no sun (0.6 + 3 kWh), not
    the 1 kWh the plan buys or takes from the battery with the 2 kWh of surplus."""
    seen = {}
    engine = started_engine(at(3, 30), 50, options=SOLAR_OPTIONS)
    original = engine.storm_setup

    def spy(hours, gross_kwh, efficiency, step):
        seen.update(gross_kwh)
        return original(hours, gross_kwh, efficiency, step)

    monkeypatch.setattr(engine, "storm_setup", spy)
    # flat prices and the rules: nothing is held for a dearer hour, so 13:00 may use the battery
    snap = flat_prices(snapshot(at(3, 30), 50, {"optimizer_control": False, **settings(kw=3.0, start=at(9), end=at(12))}))
    snap.solcast = {"sensor.solcast_today": [
        {"period_start": (at(10) + datetime.timedelta(hours=hour)).replace(tzinfo=TZ), "pv_estimate": kwh} for hour, kwh in ((0, 4.6), (1, 2.6))
    ]}
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert engine.plan[0]["hour_cost_prediction"]["ema"][11]["kwh"] == pytest.approx(1.0)  # the netted hour
    assert seen[at(11)] == pytest.approx(3.6)  # gross, not the netted 1.0
    assert seen[at(9)] == pytest.approx(3.6)
    # the line without the sun takes the whole use, the planned line the netted part: with the hour allowed to use the battery
    # (the rules keep the battery for dearer hours here) the flow is made again
    def flow_with_the_hour_discharging():
        charging_plan = engine.plan
        charging_plan[0]["discharge_timestamps"].append(at(11))
        days = len([day for day in charging_plan if isinstance(day, int)])
        engine.battery_level_flow_prediction_recalc(
            days, charging_plan, engine.config, at(3), engine.battery_efficiency(), engine.forecast_type, engine.get_battery_level,
            engine.kwh_to_percentage, engine.max_kwh_charging, engine.max_kwh_discharging, at(3, 30), final_recalc=True,
        )
        return [engine.kwh_to_percentage(kwh) / engine.battery_efficiency() for kwh in (3.6, 1.0)]

    result = engine.run_job(snap, flow_with_the_hour_discharging)
    assert result.error is None, result.error
    gross, net = result.value
    with_sun, without = engine.plan[0]["battery_level_flow"][11], engine.plan[0]["battery_level_flow_without_solar"][11]
    assert without[-1] == pytest.approx(-gross, abs=0.2)
    assert with_sun[-1] == pytest.approx(-net, abs=0.2)


def test_the_current_hour_with_a_surplus_nets_on_the_minutes_left() -> None:
    """At 13:30 the solar surplus of the hour is the half that is left: the extra takes it from the same half."""
    now = at(13, 30)
    engine = started_engine(now, 50, options=SOLAR_OPTIONS)
    snap = snapshot(now, 50, settings(kw=3.0, start=at(11), end=at(14)))
    snap.solcast = {"sensor.solcast_today": [
        {"period_start": at(13).replace(tzinfo=TZ), "pv_estimate": 2.6},
    ]}
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    surplus = engine.solar_prediction_db[0]["total"][13]
    assert 0.0 < surplus < 1.5 * 1.0  # the part of the hour left
    extra, before = engine.extra_consumption_plan[at(13)]
    assert extra == pytest.approx(3.0) and before == pytest.approx(surplus)
    assert engine.plan[0]["solar_kwh_prediction"][13] == 0.0
    # (3 kWh - the surplus of the half hour scaled to a whole hour): the plan's scaling gives 1.5 kWh - the surplus
    assert engine.plan[0]["hour_cost_prediction"]["ema"][13]["kwh"] == pytest.approx(max(3.0 - surplus / 0.5, 0.0))


def test_the_table_says_what_the_plan_does_in_the_period() -> None:
    now = at(14, 30)
    engine = started_engine(now, 80)
    result = plan(engine, now, 80, settings(kw=2.0, start=at(17), end=at(19)))
    assert result.states["extra_consumption"] == "planned"
    attributes = result.attributes["extra_consumption"]
    assert attributes["start"] == at(17).isoformat() and attributes["end"] == at(19).isoformat()
    assert [row["hour"] for row in attributes["hours"]] == [at(17).isoformat(), at(18).isoformat()]
    assert [row["normal_kwh"] for row in attributes["hours"]] == [1.5, 1.5]
    assert [row["kwh"] for row in attributes["hours"]] == [3.5, 3.5]
    assert attributes["normal_kwh"] == 3.0 and attributes["kwh"] == 7.0
    assert all(row["plan"] in ("battery", "grid", "charge", "sell", "sun") for row in attributes["hours"])
    table = attributes["table"]
    assert "| 22/10 17:00 | 1.50 | 3.50 |" in table
    assert TEXTS["ui.extra_consumption.header_with_extra"] in table

    assert attributes["ready_level"] is not None  # planned: the level the plan has when it starts
    # enough for the 7 kWh of the period: an hour from the grid is no battery too small
    assert attributes["ready_kwh"] >= attributes["kwh"]
    assert TEXTS["ui.extra_consumption.summary_too_small"] not in table

    result = plan(engine, at(17, 30), 80, settings(kw=2.0, start=at(17), end=at(19)))
    assert result.states["extra_consumption"] == "active"
    assert result.attributes["extra_consumption"]["ready_level"] is None  # started: nothing to be ready for
    assert [row["hour"] for row in result.attributes["extra_consumption"]["hours"]] == [at(17).isoformat(), at(18).isoformat()]
    # the table is set for every period that is not none (the card reads it while the state is not none)
    assert TEXTS["ui.extra_consumption.header_with_extra"] in result.attributes["extra_consumption"]["table"]

    result = plan(engine, at(19, 5), 80, settings(kw=2.0, start=at(17), end=at(19)))
    assert result.states["extra_consumption"] == "none"
    assert result.attributes["extra_consumption"]["hours"] == []
    assert result.attributes["extra_consumption"]["table"] == TEXTS["ui.extra_consumption.none"]


def test_the_table_says_when_the_battery_is_not_used_for_the_period() -> None:
    """A battery at its minimum in the afternoon: the plan keeps what it charges for the dear evening, the house buys the extra
    from the grid, and the text says the battery is not used for the period (not that there is no plan)."""
    now = at(14, 30)
    engine = started_engine(now, 5)
    result = plan(engine, now, 5, settings(kw=2.0, start=at(15), end=at(16)))
    attributes = result.attributes["extra_consumption"]
    assert [row["plan"] for row in attributes["hours"]] in (["grid"], ["charge"])
    assert attributes["battery_kwh"] == 0.0
    assert TEXTS["ui.extra_consumption.summary_no_battery"] in attributes["table"]
    assert TEXTS["ui.extra_consumption.summary_no_plan"] not in attributes["table"]
    # an empty battery at the start is not called ready
    assert attributes["ready_level"] is not None
    if attributes["ready_kwh"] < 0.05:
        assert TEXTS["ui.extra_consumption.summary_ready"].split("{")[0] not in attributes["table"]

    # a period that starts in the hour going on: the level now (an unknown level gives no line at all)
    result = plan(engine, at(14, 30), 5, settings(kw=2.0, start=at(14, 45), end=at(16)))
    assert result.attributes["extra_consumption"]["ready_level"] == pytest.approx(5.0)
    assert result.attributes["extra_consumption"]["ready_kwh"] == pytest.approx(0.0)
    assert TEXTS["ui.extra_consumption.summary_ready"].split("{")[0] not in result.attributes["extra_consumption"]["table"]


def test_the_table_shows_what_the_battery_gives_the_house() -> None:
    """A full battery in the dear evening: the plan uses it in the period, with the kWh per hour in the table. A sale hour
    covers the house first: that is battery for the period too."""
    now = at(14, 30)
    engine = started_engine(now, 80)
    result = plan(engine, now, 80, settings(kw=2.0, start=at(17), end=at(19)))
    attributes = result.attributes["extra_consumption"]
    used = [row for row in attributes["hours"] if row["plan"] in ("battery", "sell") and row["battery_kwh"]]
    assert used and all(isinstance(row["battery_kwh"], float) and 0.0 < row["battery_kwh"] <= row["kwh"] for row in used)
    assert attributes["battery_kwh"] == pytest.approx(sum(row["battery_kwh"] for row in attributes["hours"]), abs=0.02)
    assert TEXTS["ui.extra_consumption.summary_battery"].split("{")[0] in attributes["table"]
    row = used[0]
    label = (
        TEXTS["ui.extra_consumption.plan_sell_kwh"].format(kwh=f"{row['battery_kwh']:.1f}") if row["plan"] == "sell"
        else TEXTS["ui.extra_consumption.plan_kwh"].format(plan=TEXTS["ui.extra_consumption.plan_battery"], kwh=f"{row['battery_kwh']:.1f}")
    )
    assert label in attributes["table"]


# --------------------------------------------------------------------------- #
# The price difference
# --------------------------------------------------------------------------- #


def flat_prices(snap):
    """Every price of the snapshot the same: charging for later never pays (the losses and the wear)."""
    for key, rows in snap.price_data["attributes"]["sensor.price"].items():
        if isinstance(rows, list):
            for row in rows:
                row["price"] = 1.5
    return snap


def grid_charge(engine) -> float:
    return sum(row["grid_kwh"] or 0.0 for row in engine.optimizer_shadow["hours"])


def test_the_price_difference_of_a_period_before_which_charging_pays() -> None:
    """Cheap night, dear evening, no sales: the plan that knows 4 kW in the evening keeps the energy for it, the plan for the
    normal use does not, and the evening bought from the grid without the function costs more."""
    now = at(3, 30)
    no_sale = {"grid_charge_to_sell": False, "most_profit": False, "most_expensive_planner": False}
    engine = started_engine(now, 5)
    result = plan(engine, now, 5, {**no_sale, **settings(kw=4.0, start=at(17), end=at(20))})
    cost = result.attributes["extra_consumption"]["cost"]
    assert cost == engine.extra_consumption_cost
    assert cost["difference"] > 0.0
    assert cost["difference"] == pytest.approx(cost["without"] - cost["with"], abs=0.011)
    # the plan that knows the extra is the optimiser's own plan
    assert cost["with"] == pytest.approx(engine.optimizer_shadow["optimal"], abs=0.011)
    texts = result.attributes["extra_consumption"]["table"]
    assert TEXTS["ui.extra_consumption.summary_cost"].split("{")[0] in texts
    # the battery is charged at night and full before the period starts; 10 kWh is too little for 16.5 kWh: the dearest hours
    attributes = result.attributes["extra_consumption"]
    assert attributes["ready_level"] >= 99.0 and attributes["ready_kwh"] > 8.0
    assert attributes["grid_charge_kwh"] > 0.0 and attributes["grid_charge_during_kwh"] == 0.0
    assert TEXTS["ui.extra_consumption.summary_ready"].split("{")[0] in texts
    assert TEXTS["ui.extra_consumption.summary_too_small"] in texts
    assert TEXTS["ui.extra_consumption.summary_grid_charge_during"].split("{kwh}")[1] not in texts
    assert f"{cost['difference']:.2f} {TEXTS['ui.common.valuta']}" in texts


def test_with_sale_prices_as_buy_prices_the_function_changes_nothing_worth_money() -> None:
    """Without a sell price entity a kWh sold is worth what a kWh used saves: the plan for the normal use sells what the other
    keeps for the house, at the same value."""
    now = at(3, 30)
    engine = started_engine(now, 5)
    result = plan(engine, now, 5, settings(kw=4.0, start=at(17), end=at(20)))
    assert result.attributes["extra_consumption"]["cost"]["difference"] == pytest.approx(0.0, abs=0.05)


def test_flat_prices_charge_nothing_for_the_period_and_cost_nothing_more() -> None:
    now = at(3, 30)
    engine = started_engine(now, 5)
    assert engine.run_job(flat_prices(snapshot(now, 5)), engine.charge_if_needed, True).error is None
    without_period = grid_charge(engine)
    result = engine.run_job(flat_prices(snapshot(now, 5, settings(kw=4.0, start=at(17), end=at(20)))), engine.charge_if_needed, True)
    assert result.error is None
    assert grid_charge(engine) == pytest.approx(without_period)
    cost = result.attributes["extra_consumption"]["cost"]
    assert cost["difference"] == pytest.approx(0.0, abs=0.05)
    assert TEXTS["ui.extra_consumption.summary_cost_none"] in result.attributes["extra_consumption"]["table"]


def test_the_min_profit_stops_charging_for_the_period() -> None:
    """A min. profit per kWh above the price spread: nothing is charged for the period, so there is no difference either."""
    now = at(3, 30)
    values = {"min_profit_per_kwh": 5.0}
    normal = started_engine(now, 5)
    plan(normal, now, 5, values)
    engine = started_engine(now, 5)
    result = plan(engine, now, 5, {**values, **settings(kw=4.0, start=at(17), end=at(20))})
    assert grid_charge(engine) == pytest.approx(grid_charge(normal))
    assert result.attributes["extra_consumption"]["cost"]["difference"] == pytest.approx(0.0, abs=0.05)


def test_no_price_difference_without_a_period_or_with_the_rules_in_control() -> None:
    now = at(3, 30)
    engine = started_engine(now, 5)
    result = plan(engine, now, 5)
    assert engine.extra_consumption_cost is None and engine.extra_consumption_plan == {}
    assert result.attributes["extra_consumption"]["cost"] is None

    result = plan(engine, now, 5, {"optimizer_control": False, **settings(kw=4.0, start=at(17), end=at(20))})
    assert engine.extra_consumption_cost is None
    attributes = result.attributes["extra_consumption"]
    assert attributes["cost"] is None
    assert TEXTS["ui.extra_consumption.summary_cost_rules"] in attributes["table"]


def test_a_negative_price_difference_is_shown_as_one(monkeypatch) -> None:
    """The optimiser weighs the min. profit too: in money alone its plan can cost more than the plan for the normal use."""
    from custom_components.battmind.engine.extra_consumption import ExtraConsumption

    monkeypatch.setattr(ExtraConsumption, "extra_consumption_compare", lambda self, *args: {"with": 10.0, "without": 9.0, "difference": -1.0})
    now = at(3, 30)
    engine = started_engine(now, 5)
    table = plan(engine, now, 5, settings(kw=4.0, start=at(17), end=at(20))).attributes["extra_consumption"]["table"]
    assert TEXTS["ui.extra_consumption.summary_cost_negative"].format(
        difference="1.00", amount="10.00", without="9.00", valuta=TEXTS["ui.common.valuta"]
    ) in table
    assert TEXTS["ui.extra_consumption.summary_cost_none"] not in table


def test_no_price_difference_when_the_plan_for_the_normal_use_does_not_settle(monkeypatch) -> None:
    from custom_components.battmind.engine.planner.future.optimizer import FutureOptimizer

    real = FutureOptimizer.shadow_optimize
    calls = []

    def second_unsettled(self, hours, start_level, cfg, end_value):
        result, explanations = real(self, hours, start_level, cfg, end_value)
        calls.append(len(hours))
        if len(calls) == 2:  # the plan for the normal use
            result.converged = False
        return result, explanations

    monkeypatch.setattr(FutureOptimizer, "shadow_optimize", second_unsettled)
    now = at(3, 30)
    engine = started_engine(now, 5)
    plan(engine, now, 5, settings(kw=4.0, start=at(17), end=at(20)))
    assert len(calls) == 2
    assert engine.extra_consumption_cost is None
    assert engine.optimizer_shadow["controls"] is True  # the optimiser's own plan still controls the battery


def test_the_hour_going_on_shows_the_kwh_of_the_minutes_left() -> None:
    now = at(17, 30)
    engine = started_engine(now, 80)
    result = plan(engine, now, 80, settings(kw=2.0, start=at(17), end=at(19)))
    rows = result.attributes["extra_consumption"]["hours"]
    assert rows[0]["hour"] == at(17).isoformat()
    assert rows[0]["normal_kwh"] == pytest.approx(0.75) and rows[0]["kwh"] == pytest.approx(1.75)  # half an hour
    assert rows[1]["normal_kwh"] == pytest.approx(1.5) and rows[1]["kwh"] == pytest.approx(3.5)
    assert rows[0]["battery_kwh"] is None or rows[0]["battery_kwh"] <= rows[0]["kwh"] + 0.01


def test_a_failing_price_difference_keeps_the_optimiser_in_control(monkeypatch) -> None:
    from custom_components.battmind.engine.extra_consumption import ExtraConsumption

    def broken(*args, **kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(ExtraConsumption, "extra_consumption_compare", broken)
    now = at(3, 30)
    engine = started_engine(now, 5)
    result = plan(engine, now, 5, settings(kw=4.0, start=at(17), end=at(20)))
    assert engine.optimizer_shadow["controls"] is True
    assert engine.extra_consumption_cost is None
    assert TEXTS["ui.extra_consumption.summary_cost_unknown"] in result.attributes["extra_consumption"]["table"]


# --------------------------------------------------------------------------- #
# The history
# --------------------------------------------------------------------------- #


def test_an_hour_with_extra_consumption_stays_out_of_the_history() -> None:
    now = at(12, 59)
    engine = started_engine(now, 50)
    period = settings(kw=3.0, start=at(12, 15), end=at(13, 30))
    result = engine.run_job(snapshot(now, 50, period), engine.hour_end, at(12))
    assert result.error is None, result.error
    assert "power_values" not in result.db_saves
    assert engine.power_values_db[12]["power_consumption"][0][0] != now
    assert decode(result.db_saves["analysis"])["extra_consumption"] == [at(12)]

    # the next hour without a period is stored again, the remembered hour stays
    later = at(14, 59)
    result = engine.run_job(snapshot(later, 50), engine.hour_end, at(14))
    assert decode(result.db_saves["power_values"])[14]["power_consumption"][0][0] == later
    assert engine.analysis_db["extra_consumption"] == [at(12)]


def test_the_analysis_does_not_score_the_forecast_of_an_hour_with_extra_consumption() -> None:
    period = settings(kw=3.0, start=at(12), end=at(13))
    engine = started_engine(at(11, 30), 50)
    plan(engine, at(11, 30), 50, period)
    assert engine.run_job(snapshot(at(12, 59), 50, period), engine.hour_end, at(12)).error is None
    assert engine.analysis_db["hours"]["2026-10-22T12"]["pred"] == {}
    plan(engine, at(13, 30), 50, period)
    assert engine.run_job(snapshot(at(13, 59), 50, period), engine.hour_end, at(13)).error is None
    assert engine.analysis_db["hours"]["2026-10-22T13"]["pred"]  # a normal hour again


def test_remembering_the_hours_never_changes_the_histories() -> None:
    """A start is never set back in time: the hours of a period are kept out when they end, nothing measured is removed."""
    now = at(12, 30)
    engine = started_engine(now, 50)
    result = engine.run_job(snapshot(now, 50, settings(kw=2.0, start=at(9, days=-1), end=at(11, days=-1))), engine.record_extra_consumption_hours)
    assert result.error is None, result.error
    assert engine.analysis_db["extra_consumption"] == [at(9, days=-1), at(10, days=-1)]
    assert at(9, 59, days=-1) in [row[0] for row in engine.power_values_db[9]["power_consumption"]]
    assert "power_values" not in result.db_saves and "solar_available" not in result.db_saves


def test_a_failure_to_remember_the_hours_stops_neither_the_plan_nor_the_hour(monkeypatch) -> None:
    from custom_components.battmind.engine.extra_consumption import ExtraConsumption

    def broken(self, period=None):
        raise RuntimeError("broken")

    monkeypatch.setattr(ExtraConsumption, "record_extra_consumption_hours", broken)
    now = at(12, 30)
    engine = started_engine(now, 50)
    result = plan(engine, now, 50, settings(kw=2.0, start=at(12), end=at(14)))
    assert result.states["extra_consumption"] == "active"
    result = engine.run_job(snapshot(at(12, 59), 50, settings(kw=2.0, start=at(12), end=at(14))), engine.hour_end, at(12))
    assert result.error is None
    assert "power_values" not in result.db_saves  # the hour of the period going on is still kept out


def test_the_remembered_hours_survive_a_restart_and_are_forgotten_with_the_history() -> None:
    now = at(12, 30)
    engine = started_engine(now, 50)
    old = at(12, days=-60)
    engine.analysis_db["extra_consumption"] = [old, at(10)]
    assert engine.run_job(snapshot(now, 50), engine.record_extra_consumption_hours).error is None
    assert engine.analysis_db["extra_consumption"] == [at(10)]  # 60 days is older than the 56 days of history

    restarted = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
    assert restarted.run_job(snapshot(now, 50), restarted.startup, {"analysis": {"extra_consumption": [at(10), "junk"]}}).error is None
    assert restarted.analysis_db["extra_consumption"] == [at(10)]


def test_the_backfill_leaves_the_hours_with_extra_consumption_out() -> None:
    now = at(12, 30)
    engine = started_engine(now, 50, with_history=False)
    engine.analysis_db["extra_consumption"] = [at(9, days=-1)]
    statistics = {"sensor.consumption": _hourly_statistics(now, 2, 700.0), "sensor.battery_power": _hourly_statistics(now, 2, 0.0)}
    result = engine.run_job(snapshot(now, 50), engine.power_values_backfill, statistics)
    assert result.error is None, result.error
    stamps = [row[0] for row in engine.power_values_db[9]["power_consumption_without_all_exclusion"]]
    assert at(9, 59, days=-1) not in stamps
    assert at(9, 59, days=-2) in stamps


def test_the_correction_leaves_the_hours_with_extra_consumption_out() -> None:
    """Yesterday 02-05 the house used 5600 W in a period of extra consumption: the forecast of the other hours stays."""
    now = at(12, 30)
    base = _measured_consumption(now, 600.0)["sensor.consumption"][0][0]
    yesterday = at(2, days=-1).replace(tzinfo=TZ).timestamp()

    def correction(buffer: list, remembered: list | None = None) -> float:
        engine = started_engine(now, 50)  # its own engine: the measured hours are cached between the jobs of one
        engine.analysis_db["extra_consumption"] = remembered or []
        snap = snapshot(now, 50)
        snap.buffers = {"sensor.consumption": buffer}
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        return engine.plan[0]["hour_cost_prediction"]["correction_factor"]

    normal = correction([(base, 600.0)])
    spike = [(base, 600.0), (yesterday, 5600.0), (yesterday + 3 * 3600, 600.0)]
    assert correction(spike) > normal + 0.1

    without = correction(spike, [at(hour, days=-1) for hour in (2, 3, 4)])
    # the three hours are left out: the factor is the mean of the other hours, as without the spike (less three normal hours)
    assert without == pytest.approx(normal, abs=0.02)
    assert without < normal + 0.1


def test_the_what_if_replay_never_has_a_period() -> None:
    from custom_components.battmind.engine.whatif.replay import ReplayInputs

    assert ReplayInputs.extra_consumption_period(object()) is None
    assert ReplayInputs.extra_consumption_hour(object(), at(12)) is False


# --------------------------------------------------------------------------- #
# The entities
# --------------------------------------------------------------------------- #


async def test_the_entities_fill_in_the_period_and_the_button_clears_it(hass: HomeAssistant, loaded_entry) -> None:
    kw, percent = f"number.{PREFIX}_extra_consumption_kw", f"number.{PREFIX}_extra_consumption_percent"
    start, end = f"datetime.{PREFIX}_extra_consumption_start", f"datetime.{PREFIX}_extra_consumption_end"
    assert hass.states.get(kw).state == "0.0"
    assert hass.states.get(start).state == "unknown"
    assert hass.states.get(f"sensor.{PREFIX}_extra_consumption") is not None

    await hass.services.async_call("number", "set_value", {"entity_id": percent, "value": 40}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": kw, "value": 5}, blocking=True)
    await hass.async_block_till_done()
    assert float(hass.states.get(kw).state) == 5.0
    assert float(hass.states.get(percent).state) == 0.0
    assert hass.states.get(start).state not in ("unknown", "unavailable")
    assert hass.states.get(end).state not in ("unknown", "unavailable")
    coordinator = loaded_entry.runtime_data
    assert coordinator.settings["extra_consumption_end"] == coordinator.settings["extra_consumption_start"].replace(
        hour=0, minute=0, second=0
    ) + datetime.timedelta(days=1)

    await hass.services.async_call("button", "press", {"entity_id": f"button.{PREFIX}_extra_consumption_reset"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(hass.states.get(kw).state) == 0.0
    assert hass.states.get(start).state == "unknown"
    assert hass.states.get(end).state == "unknown"


async def test_a_period_whose_end_has_passed_is_cleared(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    now = coordinator._local_now()
    # a period that was set before and has run (restored like this after a restart)
    coordinator.async_set_setting(KW, 2.0)
    coordinator.async_set_setting(START, now - datetime.timedelta(hours=3))
    coordinator.async_set_setting(END, now - datetime.timedelta(hours=1))
    await coordinator.async_expire_extra_consumption()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.settings[KW] == 0.0 and coordinator.settings[START] is None and coordinator.settings[END] is None
    # the hours it covered are remembered
    first = (now - datetime.timedelta(hours=3)).replace(minute=0, second=0)
    assert first in coordinator.engine.analysis_db["extra_consumption"]


async def test_a_start_set_in_the_past_on_the_entity_starts_now(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    before = coordinator._local_now().replace(second=0, microsecond=0)
    yesterday = (before - datetime.timedelta(days=1)).replace(tzinfo=None)
    await hass.services.async_call("datetime", "set_value", {
        "entity_id": f"datetime.{PREFIX}_extra_consumption_start", "datetime": yesterday.isoformat(),
    }, blocking=True)
    await hass.async_block_till_done()
    start = coordinator.settings[START]
    assert start.replace(second=0, microsecond=0) >= before  # now, not yesterday
    assert coordinator.settings[END] > start


async def test_an_amount_restored_without_its_dates_gets_them(hass: HomeAssistant, loaded_entry) -> None:
    """Else the engine's fallback (now until the next midnight) would move along with the time and never end."""
    coordinator = loaded_entry.runtime_data
    coordinator.async_set_setting(PERCENT, 30.0)  # as restored: no start, no end
    assert coordinator.settings[START] is None
    await coordinator.async_expire_extra_consumption()
    await hass.async_block_till_done(wait_background_tasks=True)
    start, end = coordinator.settings[START], coordinator.settings[END]
    assert isinstance(start, datetime.datetime) and end == start.replace(hour=0, minute=0, second=0) + datetime.timedelta(days=1)
    assert coordinator.settings[PERCENT] == 30.0
    assert hass.states.get(f"datetime.{PREFIX}_extra_consumption_end").state not in ("unknown", "unavailable")


async def test_a_period_is_not_part_of_a_backup(hass: HomeAssistant, loaded_entry, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)
    await hass.services.async_call("number", "set_value", {"entity_id": f"number.{PREFIX}_extra_consumption_kw", "value": 3}, blocking=True)
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    backup = json.loads((tmp_path / response["files"][PREFIX]).read_text(encoding="utf-8"))
    assert not [key for key in backup["settings"] if "extra_consumption" in key]
    assert (tmp_path / BACKUP_DIR).is_dir()
