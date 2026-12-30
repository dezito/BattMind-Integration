"""Why nothing is sold, with the optimiser in control: the reason comes from the optimiser's own numbers (optimizer.py
optimal_no_sale_reason), never from the rules' plan. Unit level: the figures and the text chosen."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from custom_components.battmind.engine.planner.future import optimizer as optimizer_module

START = datetime.datetime(2027, 1, 10, 0, 0)


class _Ctx:
    current_hour = START
    valuta_kwh = "kr/kWh"

    def r(self, key: str, **figures) -> str:
        return f"{key} {figures}" if figures else key


def _hours(sells: list[float]) -> list:
    return [SimpleNamespace(timestamp=START + datetime.timedelta(hours=i), sell=sell, can_sell=True) for i, sell in enumerate(sells)]


def _future(keep: float, rules: tuple[str, ...] = ("sell_excess_kwh_available",), can_discharge: bool = True, priced: bool = True):
    future = object.__new__(optimizer_module.FutureOptimizer)
    future.optimal_battery_kwh_cost = lambda ctx, steps, index: keep  # the cost of the energy in the battery, with loss and wear
    future.config = {}
    future.enabled = lambda name: name in rules
    future.supported_action = lambda action: action if can_discharge else "force_solar_only_charging"
    future.has_sell_price = lambda ctx, timestamp: priced
    return future


def _reason(sells: list[float], keep: float, day: int = 0) -> str:
    return _future(keep).optimal_no_sale_reason(_Ctx(), _hours(sells), None, [], day)


def test_a_best_sell_price_below_the_energy_cost_says_the_energy_is_kept() -> None:
    text = _reason([0.2, 0.3, 0.25], keep=0.5)
    assert text.startswith("rest_of_day_keeps_energy")
    assert "0.30" in text and "0.50" in text  # the day's best sell price and the cost it does not cover


def test_a_best_sell_price_above_the_energy_cost_is_stated_neutrally_not_as_a_limit() -> None:
    text = _reason([0.2, 0.9, 0.4], keep=0.5)
    assert text.startswith("rest_of_day_no_sale")
    assert "rules" not in text and "stopped_by" not in text  # never a limit of the rules' plan


def test_a_day_without_hours_has_no_reason() -> None:
    assert _future(keep=0.5).optimal_no_sale_reason(_Ctx(), _hours([0.3]), None, [], 1) == ""  # tomorrow has no hours here


@pytest.mark.parametrize("sell, keep, key", [(0.5, 0.5, "rest_of_day_keeps_energy"), (0.51, 0.5, "rest_of_day_no_sale")])
def test_equal_figures_count_as_not_paying(sell: float, keep: float, key: str) -> None:
    assert _reason([sell], keep=keep).startswith(key)


def test_the_rest_of_today_is_named_and_a_past_hour_is_not_judged() -> None:
    # the best sell price (0.9) is in an hour that has passed: only the rest of today counts, and the text says so
    hours = _hours([0.2, 0.3])
    hours.insert(0, SimpleNamespace(timestamp=START - datetime.timedelta(hours=1), sell=0.9, can_sell=True))
    text = _future(keep=0.5).optimal_no_sale_reason(_Ctx(), hours, None, [], 0)
    assert text.startswith("rest_of_day_keeps_energy") and "0.30" in text and "0.90" not in text
    # tomorrow is judged as a whole day and keeps the plain texts


def test_tomorrow_is_judged_as_a_whole_day_with_the_plain_texts() -> None:
    tomorrow = [SimpleNamespace(timestamp=START + datetime.timedelta(days=1, hours=i), sell=sell, can_sell=True)
                for i, sell in enumerate([0.2, 0.3])]
    assert _future(keep=0.5).optimal_no_sale_reason(_Ctx(), tomorrow, None, [], 1).startswith("optimizer_keeps_energy")


@pytest.mark.parametrize("rule", [
    "sell_excess_kwh_available", "most_profit", "force_powerwall_max_hours_old_discharge", "discharge_before_solar", "grid_charge_to_sell",
])
def test_one_sale_rule_on_is_enough_for_a_reason(rule: str) -> None:
    # the optimiser may sell when any of its sale rules is on, so any of them gives a reason
    assert _future(keep=0.5, rules=(rule,)).optimal_no_sale_reason(_Ctx(), _hours([0.3]), None, [], 0)


def test_the_figures_have_the_decimals_of_the_currency(monkeypatch) -> None:
    monkeypatch.setattr(optimizer_module, "price_decimals", lambda config: 3)  # euro
    text = _future(keep=0.105).optimal_no_sale_reason(_Ctx(), _hours([0.092]), None, [], 0)
    assert "0.092" in text and "0.105" in text


def test_all_sale_rules_off_or_a_battery_that_can_not_discharge_gives_no_reason() -> None:
    assert _future(keep=0.5, rules=()).optimal_no_sale_reason(_Ctx(), _hours([0.9]), None, [], 0) == ""
    assert _future(keep=0.5, can_discharge=False).optimal_no_sale_reason(_Ctx(), _hours([0.9]), None, [], 0) == ""


def test_an_hour_that_may_not_be_sold_in_or_without_a_sell_price_is_not_the_best() -> None:
    hours = _hours([0.9, 0.3])
    hours[0].can_sell = False  # an excluded sell hour
    assert _future(keep=0.5).optimal_no_sale_reason(_Ctx(), hours, None, [], 0).startswith("rest_of_day_keeps_energy")
    assert _future(keep=0.5, priced=False).optimal_no_sale_reason(_Ctx(), _hours([0.9]), None, [], 0) == ""


def test_two_figures_that_round_to_the_same_show_more_decimals() -> None:
    # 0.504 against 0.5: "0.50 is above 0.50" would be false to read, so the figures show four decimals
    text = _reason([0.504], keep=0.5)
    assert text.startswith("rest_of_day_no_sale") and "0.5040" in text and "0.5000" in text
