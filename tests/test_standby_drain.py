"""The measured standby use in the plan (switch standby_drain_in_plan, off by default): a battery system that takes its own
use from the battery loses it every hour above the minimum level, and buys it from the grid at the minimum. Only with the
switch on, a judged measurement that flows into the battery system, and not with the measured round trip loss in use (that
loss already holds the standby use). The what-if simulator counts the standby on its own and never gets the drain."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.engine.optimizer import HOLD, OptimizerConfig, OptimizerHour, optimize, simulate, step_hour
from custom_components.battmind.engine.planner.charging_flow import ChargingFlow

DAY = datetime.date(2026, 10, 22)
START = datetime.datetime.combine(DAY, datetime.time(0, 0))


def _cfg(drain: float = 0.0) -> OptimizerConfig:
    return OptimizerConfig(battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=1.0, wear=0.0, standby_drain=drain)


def _hour(hour: int = 0, buy: float = 1.0, consumption: float = 0.0, fraction: float = 1.0, forbidden: frozenset = frozenset()) -> OptimizerHour:
    return OptimizerHour(
        timestamp=START + datetime.timedelta(hours=hour), buy=buy, sell=0.0, consumption=consumption, solar=0.0, fraction=fraction, forbidden=set(forbidden),
    )


def test_a_held_hour_loses_the_standby_use_above_the_minimum_and_buys_it_at_the_minimum() -> None:
    cfg = _cfg(0.1)  # 0.1 kWh an hour = 1 % of 10 kWh
    level, cost, delivered, grid = step_hour(_hour(), 50.0, HOLD, cfg)
    assert level == pytest.approx(49.0) and cost == pytest.approx(0.0) and delivered == 0.0 and grid == 0.0
    # at the minimum the battery system takes it from the grid: a cost, not a lower level
    level, cost, _, grid = step_hour(_hour(buy=2.0), 10.0, HOLD, cfg)
    assert level == pytest.approx(10.0) and cost == pytest.approx(0.2) and grid == 0.0
    # half of it is still above the minimum
    level, cost, _, _ = step_hour(_hour(buy=2.0), 10.5, HOLD, cfg)
    assert level == pytest.approx(10.0) and cost == pytest.approx(0.1)
    # the part of the hour that is left
    level, _, _, _ = step_hour(_hour(fraction=0.5), 50.0, HOLD, cfg)
    assert level == pytest.approx(49.5)


def test_a_charge_hour_buys_the_standby_use_with_the_charge_and_not_for_the_battery() -> None:
    """A grid charge hour buys the standby use with the charge: the level is that of the charge (a full battery stays
    full), the cost has it, and it is never in the kWh bought for the battery."""
    for level, bought in ((50.0, 5.0), (98.0, 0.2), (100.0, 0.0)):
        new_level, cost, delivered, grid = step_hour(_hour(buy=2.0), level, "grid_charging", _cfg(0.1))
        assert grid == pytest.approx(bought)  # the kWh bought for the battery
        assert new_level == pytest.approx(100.0) and delivered == 0.0
        assert cost == pytest.approx(bought * 2.0 + 0.2)


def test_the_sun_the_battery_did_not_take_covers_the_standby_use_first() -> None:
    """A full battery in a sun hour: the standby use is a sale less, the level stays."""
    sunny = OptimizerHour(timestamp=START, buy=1.0, sell=0.5, consumption=0.0, solar=1.0)
    level, cost, _, _ = step_hour(sunny, 100.0, "discharge_allowed", _cfg(0.1))
    assert level == pytest.approx(100.0) and cost == pytest.approx(-0.45)
    # less sun than the standby use: the rest comes from the battery
    weak = OptimizerHour(timestamp=START, buy=1.0, sell=0.5, consumption=0.0, solar=0.04)
    level, cost, _, _ = step_hour(weak, 100.0, "discharge_allowed", _cfg(0.1))
    assert level == pytest.approx(99.4) and cost == pytest.approx(0.0)


def test_a_sale_leaves_the_standby_use_room_above_the_floor() -> None:
    """A forced sale from 20 % with 1 % of standby an hour sells 0.9 kWh, and the standby use is taken from the battery,
    not bought at the floor."""
    level, cost, delivered, _ = step_hour(OptimizerHour(timestamp=START, buy=1.0, sell=2.0, consumption=0.0, solar=0.0), 20.0, "force_discharge", _cfg(0.1))
    assert delivered == pytest.approx(0.9) and level == pytest.approx(10.0) and cost == pytest.approx(-1.8)
    # in a sun hour only the part the sun does not cover is kept back: 0.05 kWh of sun, 0.95 kWh sold
    level, cost, delivered, _ = step_hour(OptimizerHour(timestamp=START, buy=1.0, sell=2.0, consumption=0.0, solar=0.05), 20.0, "force_discharge", _cfg(0.1))
    assert delivered == pytest.approx(0.95) and level == pytest.approx(10.0) and cost == pytest.approx(-1.9)
    # with a loss: the 1 kWh above the floor gives 0.9 kWh, of which 0.09 is kept for the 0.1 kWh of standby use
    lossy = OptimizerConfig(battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=5.0, max_discharge=5.0, efficiency=0.9, wear=0.0, standby_drain=0.1)
    level, _, delivered, _ = step_hour(OptimizerHour(timestamp=START, buy=1.0, sell=2.0, consumption=0.0, solar=0.0), 20.0, "force_discharge", lossy)
    assert delivered == pytest.approx(0.81) and level == pytest.approx(10.0)


def test_the_use_price_of_a_sale_reads_the_efficiency_without_the_standby_use() -> None:
    """sale_use_prices() ends a sale's window where the sun would fill the battery with the kept energy, at the level the sale
    hour lost per kWh delivered: that is the model's efficiency, not the standby use taken in the same hour. 0.5 kWh of
    standby an hour (5 %): the sale of 1 kWh lost 10 %, so the kept kWh would not fill the battery in the sun hour (88 %
    + 10 %) and the dear house hour after it is still its use. Counting the standby it would be 15 % and end the window."""
    from custom_components.battmind.engine.optimizer import sale_use_prices

    hours = [
        OptimizerHour(timestamp=START, buy=1.0, sell=2.0, consumption=0.0, solar=0.0),
        OptimizerHour(timestamp=START + datetime.timedelta(hours=1), buy=1.0, sell=0.0, consumption=0.0, solar=4.8),
        OptimizerHour(timestamp=START + datetime.timedelta(hours=2), buy=3.0, sell=0.0, consumption=1.0, solar=0.0),
    ]
    actions = ["force_discharge", "discharge_allowed", HOLD]
    assert step_hour(hours[1], 45.0, "discharge_allowed", _cfg(0.5))[0] == pytest.approx(88.0)
    assert sale_use_prices(hours, 60.0, _cfg(0.5), actions, [1.0, None, None]) == pytest.approx({0: 3.0})


def test_a_full_charge_is_reached_with_the_standby_use() -> None:
    """40 W of standby (0.8 % an hour of a 5 kWh battery) does not keep the plan from reaching the full charge
    requirement: the hour that charges to full buys the standby use with it."""
    from dataclasses import replace

    cfg = OptimizerConfig(battery_size=5.0, level_min=10.0, level_max=100.0, max_charge=2.0, max_discharge=2.0, efficiency=0.95, wear=0.0, standby_drain=0.04)
    hours = [OptimizerHour(timestamp=START + datetime.timedelta(hours=hour), buy=1.0, sell=0.1, consumption=0.3, solar=0.0) for hour in range(24)]
    result = optimize(hours, 30.0, replace(cfg, full_deadline=START + datetime.timedelta(hours=12), full_level=99.0), 0.5)
    assert result.full_reached is not None and result.full_dropped is None
    assert result.full_reached <= 12 and result.levels[result.full_reached] >= 99.0 - 1e-6


def test_the_bill_with_the_battery_has_the_standby_use_and_is_the_simulated_cost() -> None:
    """breakdown()'s bill with the battery is simulate()'s total with a standby drain too: the standby use bought from the
    grid is its own item, the one the sun covered is a sale less."""
    from custom_components.battmind.engine.optimizer import breakdown

    cfg = _cfg(0.1)
    hours = [
        OptimizerHour(timestamp=START, buy=0.5, sell=0.2, consumption=1.0, solar=0.0),
        OptimizerHour(timestamp=START + datetime.timedelta(hours=1), buy=3.0, sell=2.0, consumption=2.0, solar=0.0),
        OptimizerHour(timestamp=START + datetime.timedelta(hours=2), buy=1.0, sell=0.5, consumption=0.0, solar=3.0),
        OptimizerHour(timestamp=START + datetime.timedelta(hours=3), buy=2.0, sell=0.5, consumption=0.0, solar=0.0),
    ]
    actions = ["grid_charging", "force_discharge", "discharge_allowed", HOLD]
    for start in (12.0, 50.0):
        result = breakdown(hours, start, cfg, actions, 1.0)
        assert result["with"]["bill"] == pytest.approx(simulate(hours, start, cfg, actions, 1.0).total, abs=0.01)
    # at the minimum the held hour buys it
    result = breakdown(hours[3:], 10.0, cfg, [HOLD], 1.0)
    assert result["with"]["standby_kwh"] == pytest.approx(0.1) and result["with"]["standby_cost"] == pytest.approx(0.2)
    assert "standby_cost" not in breakdown(hours, 50.0, _cfg(), actions, 1.0)["with"]
    # a full battery in a sun hour: the sun covers it, a sale less (also at a negative sell price: then it saves)
    for sell, income in ((0.5, -0.45), (-0.2, 0.18)):
        sunny = [OptimizerHour(timestamp=START, buy=1.0, sell=sell, consumption=0.0, solar=1.0)]
        result = breakdown(sunny, 100.0, cfg, ["discharge_allowed"], 1.0)
        assert result["with"]["solar_kwh"] == pytest.approx(0.9) and result["with"]["solar_income"] == pytest.approx(income)
        assert result["with"]["standby_kwh"] == 0.0 and result["end_level"] == pytest.approx(100.0)


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("discharge_allowed", (51.0, 0.0, 0.4, 0.0)),
        (HOLD, (55.0, 0.4, 0.0, 0.0)),
        ("grid_charging", (100.0, 4.9, 0.0, 4.5)),
        ("force_discharge", (10.0, -0.41, 4.5, 0.0)),
    ],
)
def test_without_a_drain_an_hour_is_what_it_was(action, expected) -> None:
    """Without a drain (the default) step_hour() gives what it gave before the standby use existed (literal values)."""
    hour = OptimizerHour(timestamp=START, buy=1.0, sell=0.1, consumption=0.4, solar=0.0)
    assert step_hour(hour, 55.0, action, _cfg()) == pytest.approx(expected)
    details: dict = {}
    step_hour(hour, 55.0, action, _cfg(), None, details)
    assert "standby_sun" not in details and "standby_grid" not in details


def test_the_part_of_an_hour_a_measured_curve_holds_takes_no_drain() -> None:
    """A measured efficiency curve is measured as energy against the level while the battery charges (discharges) at a power
    from its lowest step up: it holds the standby use of that part of the hour (user decision). The house and the sun are
    spread over the hour, a grid charge or a sale runs at the rate for a part of it. Under the lowest step, at rest, or a
    rounding rest at the minimum: the drain stays."""
    from dataclasses import replace

    curve = ((100.0, 1.0), (5000.0, 1.0))
    discharging = replace(_cfg(0.1), standby_skip_discharge=True, discharge_efficiency_curve=curve)
    charging = replace(_cfg(0.1), standby_skip_charge=True, charge_efficiency_curve=curve)
    house = OptimizerHour(timestamp=START, buy=2.0, sell=2.0, consumption=0.4, solar=0.0)
    assert step_hour(house, 55.0, "discharge_allowed", discharging)[0] == pytest.approx(51.0)  # 400 W: held
    assert step_hour(house, 55.0, "discharge_allowed", replace(discharging, discharge_efficiency_curve=((500.0, 1.0),)))[0] == pytest.approx(50.0)
    assert step_hour(house, 55.0, "discharge_allowed", charging)[0] == pytest.approx(50.0)  # the other direction
    assert step_hour(house, 55.0, HOLD, discharging)[0] == pytest.approx(54.0)  # at rest
    # a rounding rest above the minimum is no discharge: the standby use is bought
    level, cost, _, _ = step_hour(house, 10.0 + 1e-12, "discharge_allowed", discharging)
    assert level == pytest.approx(10.0) and cost == pytest.approx(0.4 * 2.0 + 0.2)
    # a sale of 0.9 kWh at 5 kWh an hour holds 18 % of it; the sale keeps room for all of it (the careful side)
    level, _, delivered, _ = step_hour(OptimizerHour(timestamp=START, buy=1.0, sell=2.0, consumption=0.0, solar=0.0), 20.0, "force_discharge", discharging)
    assert delivered == pytest.approx(0.9) and level == pytest.approx(11.0 - 0.82)
    # a full hour of grid charging holds all of it, a top-up of 0.2 kWh at 5 kWh an hour 4 %
    assert step_hour(_hour(buy=2.0), 50.0, "grid_charging", charging)[1] == pytest.approx(10.0)
    assert step_hour(_hour(buy=2.0), 98.0, "grid_charging", charging)[1] == pytest.approx(0.4 + 0.1 * 0.96 * 2.0)
    assert step_hour(_hour(buy=2.0), 50.0, "grid_charging", discharging)[1] == pytest.approx(10.2)
    # a full battery in a sun hour charges nothing: the spare sun still covers it
    sunny = OptimizerHour(timestamp=START, buy=1.0, sell=0.5, consumption=0.0, solar=1.0)
    assert step_hour(sunny, 100.0, "discharge_allowed", charging)[1] == pytest.approx(-0.45)


def test_a_measured_charging_curve_gives_no_more_top_ups() -> None:
    """With the measured charging curve holding the standby use of a charge, a small top-up does not pay more often."""
    from dataclasses import replace

    cfg = OptimizerConfig(battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=3.0, max_discharge=3.0, efficiency=0.95, wear=0.0, standby_drain=0.03)
    hours = [_hour(hour, 3.0 if 17 <= hour <= 20 else 1.0, 0.8 if 17 <= hour <= 20 else 0.0) for hour in range(24)]
    plain = optimize(hours, 100.0, cfg, 2.5)
    held = optimize(hours, 100.0, replace(cfg, standby_skip_charge=True, charge_efficiency_curve=((500.0, 0.95), (3000.0, 0.95))), 2.5)
    charges = [kwh for action, kwh in zip(held.actions, held.grid_kwh) if action == "grid_charging"]
    assert charges and all(kwh >= 0.1 - 1e-9 for kwh in charges), charges
    assert len(charges) <= len([1 for action in plain.actions if action == "grid_charging"])


def test_the_share_is_the_time_the_battery_runs_at_a_measured_power() -> None:
    """The house that empties the battery in the hour holds only the time it ran (0.3 of 2.0 kWh: 15 %), a part of an hour
    is judged by its own power, and nothing is held without a curve, time or rate."""
    from dataclasses import replace

    from custom_components.battmind.engine.optimizer import standby_curve_share

    cfg = replace(_cfg(0.1), standby_skip_discharge=True, discharge_efficiency_curve=((250.0, 1.0), (5000.0, 1.0)))
    house = OptimizerHour(timestamp=START, buy=3.0, sell=0.0, consumption=2.0, solar=0.0)
    assert step_hour(house, 13.0, "discharge_allowed", cfg)[1] == pytest.approx(1.7 * 3.0 + 0.1 * 0.85 * 3.0)
    assert step_hour(house, 12.0, "discharge_allowed", cfg)[1] == pytest.approx(1.8 * 3.0 + 0.1 * 0.9 * 3.0)
    # half an hour left: 0.2 kWh in it is 400 W, held from a 300 W point, not from a 500 W one
    half = OptimizerHour(timestamp=START, buy=3.0, sell=0.0, consumption=0.2, solar=0.0, fraction=0.5)
    assert step_hour(half, 55.0, "discharge_allowed", replace(cfg, discharge_efficiency_curve=((300.0, 1.0),)))[0] == pytest.approx(53.0)
    assert step_hour(half, 55.0, "discharge_allowed", replace(cfg, discharge_efficiency_curve=((500.0, 1.0),)))[0] == pytest.approx(52.5)
    curve = ((250.0, 1.0),)
    assert standby_curve_share((), 1.0, 1.0, 0.0, 0.0, 1.0) == 0.0
    assert standby_curve_share(curve, 1.0, 1.0, 0.0, 0.0, 0.0) == 0.0
    assert standby_curve_share(curve, 0.0, 0.0, 1.0, 0.0, 1.0) == 0.0
    assert standby_curve_share(curve, 0.0, 0.0, 1.0, 0.2, 1.0) == 0.0  # a rate under the lowest point
    assert standby_curve_share(curve, 0.5, 1.0, 0.0, 0.0, 1.0) == pytest.approx(0.5)


def test_with_a_drain_the_optimiser_plans_no_top_up_the_plan_would_not_run() -> None:
    """A full battery, flat cheap prices and a high value of the energy left: with 30 W of standby a grid charge hour that
    buys the standby use with a top-up of a few Wh pays on paper, but the plan never runs a charge under 0.1 kWh."""
    cfg = OptimizerConfig(battery_size=10.0, level_min=10.0, level_max=100.0, max_charge=3.0, max_discharge=3.0, efficiency=0.95, wear=0.0, standby_drain=0.03)
    hours = [_hour(hour, 3.0 if 17 <= hour <= 20 else 1.0, 0.8 if 17 <= hour <= 20 else 0.0) for hour in range(24)]
    result = optimize(hours, 100.0, cfg, 2.5)
    charges = [kwh for action, kwh in zip(result.actions, result.grid_kwh) if action == "grid_charging"]
    assert charges and all(kwh >= 0.1 - 1e-9 for kwh in charges), charges


def test_a_full_charge_from_just_under_full_is_still_reached_with_the_standby_use() -> None:
    """The top-up limit does not hold for the full charge requirement: from 98.4 % of 5 kWh with 40 W of standby use (a level
    where the plain plan may not charge into the little room) it is reached by the deadline, not dropped."""
    from dataclasses import replace

    cfg = OptimizerConfig(battery_size=5.0, level_min=10.0, level_max=100.0, max_charge=2.0, max_discharge=2.0, efficiency=0.95, wear=0.0, standby_drain=0.04)
    hours = [OptimizerHour(timestamp=START + datetime.timedelta(hours=hour), buy=1.0, sell=0.1, consumption=0.0, solar=0.0) for hour in range(24)]
    for deadline in (0, 12):
        result = optimize(hours, 98.4, replace(cfg, full_deadline=START + datetime.timedelta(hours=deadline), full_level=99.0), 0.5)
        assert result.full_dropped is None and result.full_reached is not None and result.full_reached <= deadline
        assert result.levels[result.full_reached] >= 99.0 - 1e-6


def test_the_optimiser_does_not_hold_energy_for_a_day_when_the_standby_use_eats_it() -> None:
    """1 kWh above the minimum, a house hour now at 1.00 and one 23 hours later at 1.20, cheap hours in between that may not
    charge from the grid (the choice is only to wait or not). Without standby the battery waits for the dearer hour. With 20 W of standby (0.2 % an hour, under the optimiser's 0.5 % grid)
    the waiting costs 0.46 kWh of it, worth more than the 0.20 the later hour pays: it is used now."""
    hours = [_hour(0, 1.0, 1.0), *(_hour(hour, 0.1, forbidden=frozenset({"grid_charging"})) for hour in range(1, 23)), _hour(23, 1.2, 1.0)]
    held = optimize(hours, 20.0, _cfg(), 0.0)
    assert held.levels[0] == pytest.approx(20.0) and held.levels[22] == pytest.approx(20.0)
    used = optimize(hours, 20.0, _cfg(0.02), 0.0)
    assert used.levels[0] == pytest.approx(10.0)
    # and that is the cheaper plan with the standby use: the waiting plan costs more under the same model
    assert used.total < simulate(hours, 20.0, _cfg(0.02), held.actions, 0.0).total - 0.1


class _Flow(ChargingFlow):
    def __init__(self, drain: float, solar_charging: bool, skips: tuple[bool, bool] = (False, False)) -> None:
        self.drain = drain
        self.solar_charging = solar_charging
        self.skips = skips

    def standby_curve_skips(self) -> tuple[bool, bool]:
        return self.skips

    def charging_efficiency_curve(self):
        return ((500.0, 1.0),)

    def discharging_efficiency_curve(self):
        return ((500.0, 1.0),)

    def discharge_rate_kwh(self, level: float, max_kwh: float, hours: float = 1.0) -> float:
        return abs(max_kwh) * hours

    def enabled(self, key: str) -> bool:
        return self.solar_charging

    def charge_rate_kwh(self, level: float, max_kwh: float) -> float:
        return max_kwh

    def standby_drain_kwh(self) -> float:
        return self.drain


def _flow(drain: float, level: float, now: datetime.datetime, sessions: dict | None = None, solar: dict | None = None, skips=(False, False)) -> dict:
    hours = range(24)
    plan = {0: {
        "battery_level_flow": {hour: [] for hour in hours}, "battery_level_flow_without_solar": {hour: [] for hour in hours},
        "battery_level_start_of_day": [], "battery_level_end_of_day": [],
        "charging_sessions": {START + datetime.timedelta(hours=hour): {"battery_level": added} for hour, added in (sessions or {}).items()},
        "solar_kwh_prediction": [(solar or {}).get(hour, 0.0) for hour in hours],
        "blocked_solar_charge_timestamps": [], "hour_cost_prediction": {"ema": {hour: {"percentage": 0.0} for hour in hours}},
        "discharge_timestamps": [], "force_discharge_timestamps": {},
    }}
    _Flow(drain, bool(solar), skips).battery_level_flow_prediction(plan, {"solar": {"powerwall_battery_level_min": 10.0, "powerwall_battery_level_max": 100.0}}, 1.0, "ema",
                                               lambda: level, lambda kwh: kwh * 10.0, 5.0, -5.0, now, 0, now.hour, reset_hour=True)
    return plan[0]


def test_the_level_forecast_loses_the_standby_use_every_hour_down_to_the_minimum() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    flow = _flow(0.1, 50.0, now)
    # the rest of the hour going on, then 1 % an hour, with and without the sun
    assert sum(flow["battery_level_flow"][10]) == pytest.approx(49.5)
    assert sum(flow["battery_level_flow"][23]) == pytest.approx(36.5)
    assert sum(flow["battery_level_flow_without_solar"][23]) == pytest.approx(36.5)
    # it stops at the minimum
    assert sum(_flow(0.1, 12.0, now)["battery_level_flow"][23]) == pytest.approx(10.0)
    # without a drain the level stands still
    assert sum(_flow(0.0, 50.0, now)["battery_level_flow"][23]) == pytest.approx(50.0)


def test_the_level_forecast_has_no_standby_use_in_a_charge_hour_and_the_spare_sun_covers_it() -> None:
    """As the optimiser: a grid charge hour buys the standby use with the charge, and the sun the battery does not take
    covers it before the battery does."""
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    # 12 hours of 1 % (hour 15 charges 10 %) and the half hour going on
    assert sum(_flow(0.1, 50.0, now, sessions={15: 10.0})["battery_level_flow"][23]) == pytest.approx(47.5)
    # hour 12: 5.05 kWh of sun, the battery takes 5 (its rate), the 0.05 left covers half the standby use
    flow = _flow(0.1, 20.0, now, solar={12: 5.05})
    assert sum(flow["battery_level_flow"][11]) == pytest.approx(18.5)
    assert sum(flow["battery_level_flow"][12]) == pytest.approx(68.0)
    assert sum(flow["battery_level_flow_without_solar"][12]) == pytest.approx(17.5)
    # a measured charging curve holds it in the sun hour that charges the battery (1 kW, measured from 500 W); the line
    # without the sun still loses it, and so does a sun hour under the lowest step
    flow = _flow(0.1, 20.0, now, solar={12: 1.0, 14: 0.3}, skips=(True, False))
    assert sum(flow["battery_level_flow"][12]) - sum(flow["battery_level_flow"][11]) == pytest.approx(10.0)
    assert sum(flow["battery_level_flow_without_solar"][12]) - sum(flow["battery_level_flow_without_solar"][11]) == pytest.approx(-1.0)
    assert sum(flow["battery_level_flow"][14]) - sum(flow["battery_level_flow"][13]) == pytest.approx(2.0)


def test_the_level_forecast_leaves_out_the_part_a_measured_discharging_curve_holds() -> None:
    """The house supplied from the battery at 1 kW (measured from 500 W) holds all of the hour's standby use; a sale of 1 kWh
    at 5 kWh an hour holds a fifth of it; the line without the sun the same."""
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    hours = range(24)
    plan = {0: {
        "battery_level_flow": {hour: [] for hour in hours}, "battery_level_flow_without_solar": {hour: [] for hour in hours},
        "battery_level_start_of_day": [], "battery_level_end_of_day": [], "charging_sessions": {}, "solar_kwh_prediction": [0.0] * 24,
        "blocked_solar_charge_timestamps": [],
        "hour_cost_prediction": {"ema": {hour: {"percentage": 10.0 if hour in (10, 12) else 0.0} for hour in hours}},
        "discharge_timestamps": [START + datetime.timedelta(hours=10), START + datetime.timedelta(hours=12)],
        "force_discharge_timestamps": {START + datetime.timedelta(hours=14): {"kwh": 1.0}},
    }}
    _Flow(0.1, False, (False, True)).battery_level_flow_prediction(
        plan, {"solar": {"powerwall_battery_level_min": 10.0, "powerwall_battery_level_max": 100.0}}, 1.0, "ema",
        lambda: 50.0, lambda kwh: kwh * 10.0, 5.0, -5.0, now, 0, now.hour, reset_hour=True,
    )
    for line in ("battery_level_flow", "battery_level_flow_without_solar"):
        flow = plan[0][line]
        assert sum(flow[10]) == pytest.approx(45.0), line  # the half hour left: 0.5 kWh in it is 1 kW, no standby
        assert sum(flow[11]) == pytest.approx(44.0), line  # at rest
        assert sum(flow[12]) - sum(flow[11]) == pytest.approx(-10.0), line  # the house, no standby
        assert sum(flow[13]) - sum(flow[12]) == pytest.approx(-1.0), line  # at rest
        assert sum(flow[14]) - sum(flow[13]) == pytest.approx(-10.0 - 0.8), line  # the sale, 80 % of the standby


@pytest.mark.parametrize(
    ("switch", "watts", "loss_in_use", "curves", "expected", "reason"),
    [
        (True, 40.0, False, False, 0.04, None),  # into the battery system, judged: 40 W
        (False, 40.0, False, False, 0.0, "off"),  # the switch is off (the default)
        (True, -40.0, False, False, 0.0, "out"),  # out of the battery system: already part of the house consumption
        (True, 40.0, True, False, 0.0, "measured_loss"),  # the measured round trip loss already holds it
        (True, 40.0, True, True, 0.04, None),  # curves in both directions: the measured loss is not what the plan uses
        (True, None, False, False, 0.0, "too_few"),  # not judged yet
    ],
    ids=["used", "switch_off", "out", "measured_loss", "measured_loss_under_curves", "too_few"],
)
def test_the_plan_counts_on_the_standby_use_only_when_every_condition_holds(switch, watts, loss_in_use, curves, expected, reason, monkeypatch) -> None:
    from .engine_helpers import snapshot, started_engine

    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    engine = started_engine(now, 50.0)
    days = {} if watts is None else {str(DAY.toordinal() - day): [watts, watts] for day in range(3)}
    engine.analysis_db["standby"] = {"sensors": None, "until": 0.0, "days": days}
    monkeypatch.setattr(type(engine), "measured_charging_loss", lambda self: 0.12 if loss_in_use else None)
    curve = ((500.0, 0.9), (5000.0, 0.95)) if curves else ()
    monkeypatch.setattr(type(engine), "charging_efficiency_curve", lambda self: curve)
    monkeypatch.setattr(type(engine), "discharging_efficiency_curve", lambda self: curve)
    result = engine.run_job(snapshot(now, 50.0, {"standby_drain_in_plan": switch}), engine.standby_drain_kwh)
    assert result.error is None, result.error
    assert result.value == pytest.approx(expected)
    published = engine.run_job(snapshot(now, 50.0, {"standby_drain_in_plan": switch}), engine.standby_in_plan).value
    assert published == {"enabled": switch, "kwh": pytest.approx(expected), "reason": reason}


def test_the_analysis_is_published_again_when_the_switch_changes_and_a_new_figure_plans_again() -> None:
    """The plan line of the analysis follows the switch (republish_forecast_if_changed()), and a new standby figure the plan
    counts on is a new plan input (plan_inputs_hash())."""
    from .engine_helpers import snapshot, started_engine

    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    engine = started_engine(now, 50.0)
    engine.analysis_db["standby"] = {"sensors": None, "until": 0.0, "days": {str(DAY.toordinal() - day): [40.0, 40.0] for day in range(3)}}
    off = snapshot(now, 50.0, {"standby_drain_in_plan": False})
    on = snapshot(now, 50.0, {"standby_drain_in_plan": True})
    assert engine.run_job(off, engine.publish_analysis).error is None
    assert "analysis" not in engine.run_job(off, engine.republish_forecast_if_changed).attributes
    changed = engine.run_job(on, engine.republish_forecast_if_changed)
    assert changed.attributes["analysis"]["standby"]["plan"] == {"enabled": True, "kwh": pytest.approx(0.04), "reason": None}

    before = engine.run_job(on, engine.plan_inputs_hash).value
    engine.analysis_db["standby"]["days"] = {str(DAY.toordinal() - day): [60.0, 60.0] for day in range(3)}
    assert engine.run_job(on, engine.plan_inputs_hash).value != before


def test_the_shadow_plan_counts_the_standby_use_and_the_what_if_does_not(monkeypatch) -> None:
    from custom_components.battmind.engine import BattMindEngine

    from .engine_helpers import plan, started_engine

    seen: list[float] = []
    import custom_components.battmind.engine.planner.future.optimizer as future_optimizer

    original = future_optimizer.simulate

    def simulate(hours, start_level, cfg, *args, **kwargs):
        seen.append((cfg.standby_drain, cfg.standby_skip_charge, cfg.standby_skip_discharge))
        return original(hours, start_level, cfg, *args, **kwargs)

    monkeypatch.setattr(future_optimizer, "simulate", simulate)
    monkeypatch.setattr(BattMindEngine, "standby_drain_kwh", lambda self: 0.03)
    monkeypatch.setattr(BattMindEngine, "learned_curve_in_use", lambda self, direction: direction == "discharging")
    now = datetime.datetime.combine(DAY, datetime.time(10, 30))
    engine = started_engine(now, 50.0)
    plan(engine, now, 50.0)
    assert seen and set(seen) == {(0.03, False, True)}
    # the what-if replay's battery model (it counts the standby on its own)
    assert engine.optimizer_config(5.0, -5.0, 0.95).standby_drain == 0.0


def test_the_what_if_replay_never_counts_the_standby_use_even_with_the_switch_and_a_measurement() -> None:
    """The replay's own shadow plan asks standby_drain_kwh(): it is 0 there by design, not because its database is empty."""
    from custom_components.battmind.const import build_config
    from custom_components.battmind.engine import BattMindEngine
    from custom_components.battmind.engine.whatif.replay import ReplayInputs

    from .engine_helpers import OPTIONS, TEXTS, snapshot

    replay = type("ReplayEngine", (ReplayInputs, BattMindEngine), {})(build_config(OPTIONS), "test", TEXTS)
    replay.analysis_db["standby"] = {"sensors": None, "until": 0.0, "days": {str(DAY.toordinal() - day): [40.0, 40.0] for day in range(3)}}
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(10, 30)), 50.0, {"standby_drain_in_plan": True})
    assert replay.run_job(snap, replay.standby_drain_kwh).value == 0.0


def test_the_plan_summary_shows_the_standby_use_bought_only_with_a_drain(monkeypatch) -> None:
    """The overview's bill gets a row for the standby use bought from the grid when the plan counts on it, else none."""
    from custom_components.battmind.engine import BattMindEngine

    from .planner_helpers import planned

    label = "Til batterisystemets standbyforbrug"
    engine, _ = planned(0, 10.0, {})
    assert label not in engine.last_overview
    monkeypatch.setattr(BattMindEngine, "standby_drain_kwh", lambda self: 0.05)
    engine, _ = planned(0, 10.0, {})
    assert f"↳ 💤 {label}" in engine.last_overview


def test_the_storm_level_counts_the_standby_use(monkeypatch) -> None:
    """A storm warning keeps the level the house needs through the window and the standby use the plan counts on: three
    hours of 50 Wh (battery side) more, worth 50 Wh times the efficiency as house kWh each."""
    from custom_components.battmind.engine import BattMindEngine

    from .test_storm_plan import at, planned as storm_planned, storm_snapshot

    plain, _ = storm_planned(storm_snapshot())
    monkeypatch.setattr(BattMindEngine, "standby_drain_kwh", lambda self: 0.05)
    drained, _ = storm_planned(storm_snapshot())
    before, after = plain.storm_state["plan"], drained.storm_state["plan"]
    assert 3 * 0.05 * 0.7 < after.need_kwh - before.need_kwh <= 3 * 0.05 + 1e-9
    assert after.floors[at(19)] > before.floors[at(19)] and after.floors[at(21)] > before.floors[at(21)]
    # kept where a measured discharging curve may hold it: the level is a safety reserve
    monkeypatch.setattr(BattMindEngine, "standby_curve_skips", lambda self: (False, True))
    skipped, _ = storm_planned(storm_snapshot())
    assert skipped.storm_state["plan"].need_kwh == pytest.approx(after.need_kwh)


PLAN_KEYS = ("standby_plan_used", "standby_plan_off", "standby_plan_too_few", "standby_plan_out", "standby_plan_measured_loss")


@pytest.mark.parametrize(
    ("plan", "shown"),
    [
        ({"enabled": True, "kwh": 0.04, "reason": None}, "standby_plan_used"),
        ({"enabled": False, "kwh": 0.0, "reason": "off"}, "standby_plan_off"),
        ({"enabled": True, "kwh": 0.0, "reason": "too_few"}, "standby_plan_too_few"),
        ({"enabled": True, "kwh": 0.0, "reason": "out"}, "standby_plan_out"),
        ({"enabled": True, "kwh": 0.0, "reason": "measured_loss"}, "standby_plan_measured_loss"),
        (None, "standby_plan_off"),  # published before the switch existed
    ],
    ids=["used", "off", "too_few", "out", "measured_loss", "older"],
)
async def test_the_analysis_says_whether_the_plan_counts_on_the_standby_use(hass, plan, shown) -> None:
    import json
    from pathlib import Path

    import yaml
    from homeassistant.helpers.template import Template

    from custom_components.battmind.const import build_config
    from custom_components.battmind.management.dashboard_build import render_dashboard

    from .conftest import PREFIX
    from .engine_helpers import OPTIONS

    texts = json.loads((Path(__file__).resolve().parents[1] / "custom_components/battmind/texts/da.json").read_text(encoding="utf-8"))["dashboard"]
    dashboard = yaml.safe_load(render_dashboard(build_config(OPTIONS), PREFIX, currency="DKK"))

    def walk(node):
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from walk(value)
        elif isinstance(node, list):
            for item in node:
                yield from walk(item)

    cards = [node["content"] for node in walk(dashboard) if isinstance(node.get("content"), str) and texts["standby_plan_used"] in node["content"]]
    assert len(cards) == 1
    standby = {"w": 40.0, "direction": "in", "days": 3, "windows": 6, "judged": True, **({"plan": plan} if plan else {})}
    hass.states.async_set(f"sensor.{PREFIX}_analysis", "ok", {"standby": standby})
    rendered = Template(cards[0], hass).async_render(parse_result=False)
    for key in PLAN_KEYS:
        assert (texts[key] in rendered) is (key == shown), key
    assert "None" not in rendered and "Undefined" not in rendered
