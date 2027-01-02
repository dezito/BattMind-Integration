"""A flexible load at runtime: the planned cost and energy of the remaining runs."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from flexible_helpers.py (pytest needs them by name)
import dataclasses
import datetime

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.utils.flexible import PriceSlot

from .conftest import form_defaults
from .flexible_helpers import (  # noqa: F401 - with the fixtures
    DAY,
    _at,
    _battery,
    _hourly,
    _load,
    _move,
    _provider,
    _run_now,
    _start,
    copenhagen,
)


# --------------------------------------------------------------------------- #
# The planned cost and energy of the remaining runs (power_kw, utils/flexible_power.py)
# --------------------------------------------------------------------------- #


async def test_without_a_power_the_entities_and_their_attributes_are_the_same_as_before(hass: HomeAssistant, freezer) -> None:
    """Characterisation: an entry without power_kw has exactly the three entities it had before the power was added, and the planning switch."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2)
    entity_ids = {item.entity_id for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert entity_ids == {"sensor.pool_next_start", "sensor.pool_remaining", "binary_sensor.pool_run_now", "switch.pool_planning"}
    assert hass.states.get("sensor.pool_planned_cost") is None and hass.states.get("sensor.pool_planned_energy") is None
    assert set(hass.states.get("sensor.pool_remaining").attributes) == {"friendly_name", "unit_of_measurement", "device_class"}
    assert set(hass.states.get("sensor.pool_next_start").attributes) == {"friendly_name", "device_class", "next_end"}


async def test_with_a_power_the_planned_cost_and_energy_of_the_remaining_runs_are_shown(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    cost = hass.states.get("sensor.pool_planned_cost")
    energy = hass.states.get("sensor.pool_planned_energy")
    assert cost.attributes["device_class"] == "monetary" and cost.attributes["unit_of_measurement"] == hass.config.currency
    assert energy.attributes["device_class"] == "energy" and energy.attributes["unit_of_measurement"] == "kWh"
    assert "state_class" not in cost.attributes and "state_class" not in energy.attributes  # not a meter for the Energy dashboard
    assert float(cost.state) == pytest.approx(0.75) and float(energy.state) == pytest.approx(3.0)  # 1.5 kW x (0.2 + 0.3), 2 h
    await _move(hass, freezer, _at(DAY, 3))  # the run starts at 03:00
    assert _run_now(hass).state == "on"
    # 03:30: half an hour at 0.2 and an hour at 0.3 are left, 1.5 kW: the figures count from now, the minute refresh shows them
    await _move(hass, freezer, _at(DAY, 3, 30))
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(2.25)
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(1.5 * (0.5 * 0.2 + 1.0 * 0.3))


async def test_the_planned_figures_follow_the_real_time_of_a_run_through_the_repeated_autumn_hour(hass: HomeAssistant, freezer) -> None:
    """Literal figures, not derived from runs_real(). On 2026-10-25 the repeated hour 02:00-03:00 has one price (0.1), the others
    1.0. The planner's run is 00:00 to 03:00 (wall clock) and lasts 4 real hours: 00:00-02:00 CEST (1.0 + 1.0), 02:00-03:00 CEST
    and 02:00-03:00 CET (0.1 + 0.1). At 1 kW: cost 2.2, energy 4.0 kWh. cost_index counts the repeated hour once (2.1): the known
    difference of the planner, not an error."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_hourly(autumn, {2: 0.1}, default=1.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 0), hours=3, power_kw=1.0)
    load = _load(entry)
    assert load.plan.runs == ((datetime.datetime(2026, 10, 25, 0, 0), datetime.datetime(2026, 10, 25, 3, 0)),)
    assert load.plan.cost_index == pytest.approx(2.1)
    cost, energy = load.planned_remaining(dt_util.utcnow())
    assert cost == pytest.approx(2.2) and energy == pytest.approx(4.0)
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(2.2)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(4.0)


async def test_KNOWN_LIMITATION_the_sensors_count_the_repeated_hour_in_real_time_while_the_planner_counts_it_once(hass, freezer) -> None:
    """KNOWN LIMITATION (kept on purpose, see docs/flexible-load.md). The planner's own figures (cost_index, planned_seconds, the
    choice of runs) count a priced repeated hour once. The sensors planned_cost and planned_energy are computed from the runs in
    real time and count both passes. On 2026-10-25, 02:00 costs 0.33 in both passes, the other hours 1.0. A 3 h need over the
    default window (the same shape as the 2.1 test above) takes the cheapest three clock hours: 00:00, 01:00 and 02:00, which is
    four real hours. cost_index 2.33 and planned 10800 s are the planner's own figures. The sensors show the real cost
    1 + 1 + 0.33 + 0.33 = 2.66 and the energy 4.0 kWh at 1 kW. The correct planner values would be 14400 s and 2.65 (0.325 per hour, not rounded)."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_hourly(autumn, {2: 0.33}, default=1.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 0), hours=3, power_kw=1.0)
    load = _load(entry)
    assert load.plan.cost_index == pytest.approx(2.33)  # the planner's own figure (prices and cost rounded to 2 decimals here)
    assert load.plan.planned_seconds == 10800
    cost, energy = load.planned_remaining(dt_util.utcnow())
    assert cost == pytest.approx(2.66) and energy == pytest.approx(4.0)
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(2.66)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(4.0)


async def test_clearing_the_power_removes_the_planned_entities_from_the_registry(hass: HomeAssistant, freezer) -> None:
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_planned_cost")
    options = {key: value for key, value in entry.options.items() if key != "power_kw"}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_planned_cost") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_planned_energy") is None
    assert hass.states.get("sensor.pool_planned_cost") is None and hass.states.get("sensor.pool_planned_energy") is None
    assert "power_kw" not in entry.options


async def test_without_a_plan_the_planned_cost_and_energy_are_unknown(hass: HomeAssistant, freezer) -> None:
    """Guard: no plan (the battery is missing) with a power: both figures are unknown, never 0."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 0, 30), battery_id="gone", power_kw=1.5)
    state = _run_now(hass)
    assert state.attributes["status"] == "no_prices" and state.attributes["reason"] == "no_battery"
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


def _prices_by_hour(day: datetime.date, prices: dict[int, float]) -> dict:
    """Real prices by hour of a day (naive local) for the hours given only: nothing else is priced."""
    return {datetime.datetime.combine(day, datetime.time(hour)): price for hour, price in prices.items()}


def _quarter_prices(day: datetime.date, cheap: dict[tuple[int, int], float], default: float) -> dict:
    """Quarter-hour real prices of hours 0 to 5 of a day (naive local): `cheap` by (hour, minute), `default` for the others."""
    return {
        datetime.datetime.combine(day, datetime.time(hour, minute)): cheap.get((hour, minute), default)
        for hour in range(6)
        for minute in (0, 15, 30, 45)
    }


async def test_an_insufficient_window_with_unpriced_time_after_its_last_price_gives_no_figures(hass: HomeAssistant, freezer) -> None:
    """Fail first: the plan covers the known prices only (until 03:00, the window ends at 06:00). Its figures would be too low, so
    they are unknown until the rest of the prices come."""
    _battery(hass, _provider(_prices_by_hour(DAY, {0: 0.1, 1: 0.1, 2: 0.1})))
    await _start(hass, freezer, _at(DAY, 1, 0), hours=6, power_kw=1.5, window_start="00:00", window_end="06:00")
    state = _run_now(hass)
    assert state.attributes["status"] == "insufficient_window" and state.attributes["known_until"] == "2026-12-17T03:00+01:00"
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_an_insufficient_window_priced_to_its_end_keeps_its_figures(hass: HomeAssistant, freezer) -> None:
    """Guard: every hour of the window is priced, so the plan's runs are the whole truth: 1.5 kW x 3 h x 0.1 = 0.45, 4.5 kWh."""
    _battery(hass, _provider(_prices_by_hour(DAY, {0: 0.1, 1: 0.1, 2: 0.1})))
    await _start(hass, freezer, _at(DAY, 0, 0), hours=4, power_kw=1.5, window_start="00:00", window_end="03:00", contiguous=True)
    state = _run_now(hass)
    assert state.attributes["status"] == "insufficient_window" and state.attributes["known_until"] == "2026-12-17T03:00+01:00"
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(0.45)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(4.5)


async def test_waiting_for_a_window_without_prices_gives_no_figures(hass: HomeAssistant, freezer) -> None:
    """Guard: outside the window, the next window has no price yet: status waiting, and nothing is counted as 0."""
    _battery(hass, _provider(_prices_by_hour(DAY, {3: 0.2})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=0.5, power_kw=1.5, window_start="10:00", window_end="11:00")
    assert _run_now(hass).attributes["status"] == "waiting"
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_a_run_cut_by_the_autumn_change_gives_no_figures_until_the_plan_is_made_again(hass: HomeAssistant, freezer) -> None:
    """Fail first, with the planner's own run: on 2026-10-25 a one-hour run from 02:15 (wall clock, 15-minute prices) is cut at the
    change (03:00 CEST = 02:00 CET), so its real end is not known yet. The figures used to stop at the change (0.3 and 0.75 h), so
    they are unknown now."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_quarter_prices(autumn, {(2, 30): 0.1, (2, 45): 0.1, (3, 0): 0.1}, 1.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 0), hours=1, power_kw=1.0, window_start="00:00", window_end="06:00",
                         contiguous=True)
    assert _load(entry).plan.runs == ((datetime.datetime(2026, 10, 25, 2, 15), datetime.datetime(2026, 10, 25, 3, 15)),)
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_an_autumn_run_across_the_change_gets_its_real_figures(hass: HomeAssistant, freezer) -> None:
    """Guard with fixed figures, not from runs_real(). The run 01:30-03:30 (wall clock) is not cut: the wall clock after the change
    (02:00) lies in it. Real time: 01:30-02:00 CEST at 0.1 (0.5 h), 02:00-03:00 CEST and 02:00-03:00 CET at 0.2 (2 h), 03:00-03:30
    CET at 0.3 (0.5 h). That is 3 h: cost 0.05 + 0.4 + 0.15 = 0.6 at 1 kW, energy 3.0 kWh."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_hourly(autumn, {}, default=2.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 30), hours=1, power_kw=1.0)
    load = _load(entry)
    load._plan_slots = [
        PriceSlot(datetime.datetime.combine(autumn, datetime.time(hour)), datetime.datetime.combine(autumn, datetime.time(hour + 1)), price)
        for hour, price in ((1, 0.1), (2, 0.2), (3, 0.3))
    ]
    load.plan = dataclasses.replace(
        load.plan,
        runs=((datetime.datetime.combine(autumn, datetime.time(1, 30)), datetime.datetime.combine(autumn, datetime.time(3, 30))),),
        status="planned",
        mandatory_only=False,
    )
    cost, energy = load.planned_remaining(dt_util.utcnow())
    assert cost == pytest.approx(0.6) and energy == pytest.approx(3.0)


async def test_the_planned_cost_has_the_currency_of_the_battery_prices(hass: HomeAssistant, freezer) -> None:
    """Fail first: a battery whose price sensor says DKK/kWh gives DKK, not the Home Assistant currency (EUR by default)."""
    battery = _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    hass.states.async_set("sensor.spot_buy", "1.2", {"unit_of_measurement": "kr/kWh"})
    assert hass.config_entries.async_update_entry(battery, options={"energidataservice_buy_entity_id": "sensor.spot_buy"})
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    assert hass.states.get("sensor.pool_planned_cost").attributes["unit_of_measurement"] == "DKK"


async def test_without_a_price_sensor_unit_the_home_currency_is_the_unit(hass: HomeAssistant, freezer) -> None:
    """Guard: no price sensor says its currency, so the Home Assistant currency is used (it is not guessed from the prices)."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    assert hass.states.get("sensor.pool_planned_cost").attributes["unit_of_measurement"] == hass.config.currency


async def test_a_power_added_in_the_options_makes_the_planned_entities(hass: HomeAssistant, freezer) -> None:
    """Guard: an entry without a power gets the two sensors once a power is set in Configure (the entry reloads)."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2)
    assert hass.states.get("sensor.pool_planned_cost") is None
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "power_kw": 1.5})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(0.75)  # 1.5 kW x (0.2 + 0.3)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(3.0)


async def test_an_insufficient_window_with_a_missing_hour_inside_it_gives_no_figures(hass: HomeAssistant, freezer) -> None:
    """Fail first: prices for 00-02 and 03-06, the hour 02-03 has none, 7 h needed in a 6 h window. The known prices reach the
    window end, so only a check of the real time left (not of the last price) finds the unpriced hour: unknown."""
    _battery(hass, _provider(_prices_by_hour(DAY, {0: 0.1, 1: 0.1, 3: 0.1, 4: 0.1, 5: 0.1})))
    await _start(hass, freezer, _at(DAY, 0, 0), hours=7, power_kw=1.5, window_start="00:00", window_end="06:00")
    assert _run_now(hass).attributes["status"] == "insufficient_window"
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_a_done_plan_with_prices_and_nothing_left_gives_zero_and_without_prices_unknown(hass: HomeAssistant, freezer) -> None:
    """Guard for the decision on a done plan: with price data and no run left, nothing remains to pay: 0. Without any price data
    (no slots), a done plan is unknown, never a favourable 0."""
    _battery(hass, _provider(_prices_by_hour(DAY, {3: 0.2})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    load = _load(entry)
    load.plan = dataclasses.replace(load.plan, status="done", runs=(), mandatory_only=False)
    load._plan_slots = [PriceSlot(datetime.datetime.combine(DAY, datetime.time(3)), datetime.datetime.combine(DAY, datetime.time(4)), 0.2)]
    assert load.planned_remaining(dt_util.utcnow()) == (0.0, 0.0)
    load._plan_slots = []
    assert load.planned_remaining(dt_util.utcnow()) == (None, None)


async def test_a_fully_priced_window_that_starts_after_now_gives_its_figures(hass: HomeAssistant, freezer) -> None:
    """Fail first: the window 01:00-03:00 is priced, the time before it (00:30-01:00) is not. Its insufficient plan has nothing in
    it, so the figures are 0 for the window, not unknown because of the time before it."""
    _battery(hass, _provider(_prices_by_hour(DAY, {1: 0.1, 2: 0.1})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5, window_start="01:00", window_end="03:00", min_run_minutes=180)
    assert _run_now(hass).attributes["status"] == "insufficient_window"
    assert float(hass.states.get("sensor.pool_planned_cost").state) == pytest.approx(0.0)
    assert float(hass.states.get("sensor.pool_planned_energy").state) == pytest.approx(0.0)


async def test_a_cut_run_gets_its_figures_again_once_the_plan_is_made_at_the_change(hass: HomeAssistant, freezer) -> None:
    """Guard for the 02:15 scenario of 2026-10-25: the plan made at 00:00 cuts the run at the change, so the figures are unknown.
    At 01:05 UTC (after the change) the plan is made again in the second pass: the run 02:15-03:15 CET at 1 kW is 0.25 h at 1.0,
    then 0.5 h and 0.25 h at 0.1 (the prices are 0.1 from 02:30 to 03:15): 0.325 and 1.0 kWh."""
    autumn = datetime.date(2026, 10, 25)
    _battery(hass, _provider(_quarter_prices(autumn, {(2, 30): 0.1, (2, 45): 0.1, (3, 0): 0.1}, 1.0)))
    entry = await _start(hass, freezer, _at(autumn, 0, 0), hours=1, power_kw=1.0, window_start="00:00", window_end="06:00",
                         contiguous=True)
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    await _move(hass, freezer, datetime.datetime(2026, 10, 25, 1, 5, tzinfo=datetime.timezone.utc))
    assert _load(entry).plan.runs == ((datetime.datetime(2026, 10, 25, 2, 15), datetime.datetime(2026, 10, 25, 3, 15)),)
    assert _load(entry).planned_remaining(dt_util.utcnow())[0] == pytest.approx(0.325)  # exact, before the display rounding
    assert hass.states.get("sensor.pool_planned_cost").state == "0.32"  # shown with 2 decimals
    assert hass.states.get("sensor.pool_planned_energy").state == "1.0"


async def test_the_cost_unit_follows_the_battery_prices_once_they_are_known(hass: HomeAssistant, freezer) -> None:
    """Fail first: the battery's price sensors come after the load started. Their unit (DKK) reaches the cost sensor at the next
    minute, and the value does not change: the unit is part of what the sensor writes."""
    battery = _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    cost = hass.states.get("sensor.pool_planned_cost")
    assert cost.attributes["unit_of_measurement"] == hass.config.currency
    value = cost.state
    hass.states.async_set("sensor.spot_buy", "1.2", {"unit_of_measurement": "kr/kWh"})
    assert hass.config_entries.async_update_entry(battery, options={"energidataservice_buy_entity_id": "sensor.spot_buy"})
    await _move(hass, freezer, _at(DAY, 0, 32))
    cost = hass.states.get("sensor.pool_planned_cost")
    assert cost.attributes["unit_of_measurement"] == "DKK" and cost.state == value


async def test_a_plan_made_for_another_utc_offset_gives_no_figures(hass: HomeAssistant, freezer) -> None:
    """Fail first: the UTC offset changed and the plan was made with the old one (its wall-clock runs mean other times now): no
    figures until the plan is made again. Set on the load, as a change of the offset would leave it."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    entry = await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    load = _load(entry)
    assert load.planned_remaining(dt_util.utcnow()) == pytest.approx((0.75, 3.0))
    load._plan_offset = datetime.timedelta(hours=2)  # made with the summer offset, now the winter one (+01:00)
    assert load.planned_remaining(dt_util.utcnow()) == (None, None)


async def test_a_missing_price_inside_the_plan_gives_unknown_figures(hass: HomeAssistant, freezer) -> None:
    """Guard: a price that is None gives no slot (price_slots drops it): the hour without it can't be priced, so the figures are
    unknown, never 0."""
    _battery(hass, _provider(_prices_by_hour(DAY, {3: 0.2, 4: None})))
    await _start(hass, freezer, _at(DAY, 0, 30), hours=2, power_kw=1.5)
    assert hass.states.get("sensor.pool_planned_cost").state == "unknown"
    assert hass.states.get("sensor.pool_planned_energy").state == "unknown"


async def test_the_cached_figures_follow_a_new_plan_in_the_same_minute_and_each_load_has_its_own(hass: HomeAssistant, freezer) -> None:
    """Guard for the once-a-minute cache: a new plan in the same minute gives new figures, and another load's figures are its own."""
    _battery(hass, _provider(_hourly(DAY, {3: 0.2, 4: 0.3})))
    first = await _start(hass, freezer, _at(DAY, 0, 30), hours=1, power_kw=1.5)
    second = await _start(hass, freezer, _at(DAY, 0, 30), prefix="heater", hours=2, power_kw=1.5)
    assert _load(first).planned_figures_now() == pytest.approx((0.3, 1.5))  # 03:00-04:00 at 0.2
    assert _load(second).planned_figures_now() == pytest.approx((0.75, 3.0))
    _load(first).plan = dataclasses.replace(_load(first).plan, runs=((datetime.datetime.combine(DAY, datetime.time(4)),
                                                                     datetime.datetime.combine(DAY, datetime.time(5))),))
    assert _load(first).planned_figures_now() == pytest.approx((0.45, 1.5))  # 04:00-05:00 at 0.3: a new plan, the same minute
    assert _load(second).planned_figures_now() == pytest.approx((0.75, 3.0))
