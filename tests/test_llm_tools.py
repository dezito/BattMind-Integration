"""llm_tools/: the AI lookup tools read the published results only, answer missing, stale and unmeasured data explicitly, and
are registered from the first step of a battery's setup until the last battery is removed."""
from __future__ import annotations

import datetime
import sys
import types
import zoneinfo
from types import SimpleNamespace
from typing import Any
from collections.abc import AsyncGenerator
from unittest.mock import patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceRegistry
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind import llm_tools
from custom_components.battmind.const import CONF_ENTITY_PREFIX, DOMAIN
from custom_components.battmind.coordinator import BattMindCoordinator
from .conftest import BATTERY_LEVEL, async_unload_and_join

TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")
UTC = datetime.timezone.utc
CONFIG: dict[str, Any] = {"prices": {"price_scale": 1.0}}
HOUR = datetime.timedelta(hours=1)
_Slot = llm_tools._Slot


def utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute, tzinfo=UTC)


def priced(start: datetime.datetime, prices: list[float | None], forecast: bool = False) -> list[_Slot]:
    """Hourly slots in real time from start; None is an hour without a price (a gap)."""
    return [_Slot(start + index * HOUR, start + (index + 1) * HOUR, price, forecast)
            for index, price in enumerate(prices) if price is not None]


def rows_from(start: datetime.datetime, prices: list[float | None], forecast: bool = False) -> list[dict[str, Any]]:
    """Hourly chart rows as prices/chart_rows.py writes them (naive local times); None is a period without a price."""
    return [{"time": (start + index * HOUR).isoformat(), "buy": price, "sell": None, "forecast": forecast}
            for index, price in enumerate(prices) if price is not None]


def fake_coordinator(attributes: dict[str, Any] | None = None, data: dict[str, Any] | None = None,
                     last_job: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(config=CONFIG, data=data or {}, attributes={"powerwall_action": attributes or {}},
                           last_job=last_job or {}, texts={})


NOW_LOCAL = datetime.datetime(2027, 1, 10, 10, 0)
NOW = NOW_LOCAL.replace(tzinfo=TZ)


# ---------------------------------------------------------------------- #
# Price periods (pure)
# ---------------------------------------------------------------------- #


def test_periods_keep_their_own_grid_and_never_stretch_past_it() -> None:
    rows = [
        {"time": "2027-01-10T23:30:00", "buy": 1.0, "sell": None, "forecast": False},
        {"time": "2027-01-10T23:45:00", "buy": 1.0, "sell": None, "forecast": False},  # the last quarter of the day
        {"time": "2027-01-11T10:00:00", "buy": 2.0, "sell": None, "forecast": True},  # an hour of the price history
        {"time": "2027-01-11T12:15:00", "buy": 3.0, "sell": None, "forecast": False},  # a quarter alone, before a gap
    ]
    periods = {period.start: period for period in llm_tools.periods_from_rows(rows)}
    assert periods[datetime.datetime(2027, 1, 10, 23, 45)].end == datetime.datetime(2027, 1, 11, 0, 0)
    assert periods[datetime.datetime(2027, 1, 11, 10, 0)].end == datetime.datetime(2027, 1, 11, 11, 0)
    assert periods[datetime.datetime(2027, 1, 11, 12, 15)].end == datetime.datetime(2027, 1, 11, 12, 30)


def test_periods_skip_unusable_rows_and_repeated_starts() -> None:
    start = datetime.datetime(2027, 1, 10, 10)
    rows = [
        {"time": start.isoformat(), "buy": 1.0, "sell": None, "forecast": False},
        {"time": start.isoformat(), "buy": 9.0, "sell": None, "forecast": False},  # a repeated start: the first counts
        {"time": "not a time", "buy": 1.0},
        {"time": (start + HOUR).isoformat(), "buy": float("nan")},
        {"time": (start + 2 * HOUR).isoformat(), "buy": True},  # a bool is not a price
        {"time": (start + 3 * HOUR).isoformat(), "buy": 2.0, "forecast": True},
    ]
    periods = llm_tools.periods_from_rows(rows)
    assert [(period.start, period.buy) for period in periods] == [(start, 1.0), (start + 3 * HOUR, 2.0)]
    assert periods[1].forecast is True


# ---------------------------------------------------------------------- #
# The cheapest run (pure, exact in real time)
# ---------------------------------------------------------------------- #


def test_a_one_and_a_half_hour_run_is_exact_not_whole_slots() -> None:
    slots = priced(utc(2027, 1, 10, 9), [5.0, 1.0, 1.0, 5.0])  # 10:00 5, 11:00 1, 12:00 1, 13:00 5 (local)
    result = llm_tools.cheapest_run(utc(2027, 1, 10, 9), slots, 1.5, None, TZ)
    assert result["start"] == "2027-01-10T11:00+01:00"
    assert result["finish"] == "2027-01-10T12:30+01:00"
    assert result["cost_for_1_kw"] == pytest.approx(1.5)
    assert result["started_now"] == {"available": True, "cost_for_1_kw": pytest.approx(5.5)}
    assert result["saving_for_1_kw_vs_now"] == pytest.approx(4.0)


def test_starting_now_is_cheapest_and_the_saving_is_zero() -> None:
    now = utc(2027, 1, 10, 9, 20)
    slots = priced(utc(2027, 1, 10, 9), [0.5, 0.6, 1.0, 1.0])  # 10:00 0.5, 11:00 0.6, 12:00 1.0 (local)
    result = llm_tools.cheapest_run(now, slots, 1.0, None, TZ)
    assert result["start"] == "2027-01-10T10:20+01:00"
    assert result["started_now"]["cost_for_1_kw"] == pytest.approx(0.5333, abs=1e-4)
    assert result["saving_for_1_kw_vs_now"] == 0.0


def test_a_gap_in_the_prices_does_not_disable_the_search_and_a_run_never_crosses_it() -> None:
    base = utc(2027, 1, 10, 9)
    # 10:00 and 11:00 are priced, 12:00 has no price, 13:00 and 14:00 are cheap, 15:00 is dear
    slots = priced(base, [9.0, 1.0, None, 1.0, 1.0, 9.0])
    result = llm_tools.cheapest_run(base, slots, 2.0, None, TZ)
    assert result["available"] is True
    assert result["start"] == "2027-01-10T13:00+01:00"
    assert result["finish"] == "2027-01-10T15:00+01:00"
    assert result["cost_for_1_kw"] == pytest.approx(2.0)
    # 10:00-12:00 lies inside the first priced stretch, so starting now is priced: 9 + 1 = 10
    assert result["started_now"] == {"available": True, "cost_for_1_kw": pytest.approx(10.0)}
    assert result["saving_for_1_kw_vs_now"] == pytest.approx(8.0)


def test_no_run_fits_a_window_that_is_too_short() -> None:
    base = utc(2027, 1, 10, 9)
    result = llm_tools.cheapest_run(base, priced(base, [1.0, 1.0, 1.0]), 3.0, base + HOUR, TZ)
    assert result["available"] is False and result["reason"] == "window_too_short"
    assert llm_tools.cheapest_run(base, [], 1.0, None, TZ) == {"available": False, "reason": "no_prices"}


def test_a_run_before_a_limit_uses_only_the_time_before_it() -> None:
    base = utc(2027, 1, 10, 9)
    slots = priced(base, [9.0, 9.0, 9.0, 1.0, 1.0])
    free = llm_tools.cheapest_run(base, slots, 1.0, None, TZ)
    limited = llm_tools.cheapest_run(base, slots, 1.0, base + 2 * HOUR, TZ)
    assert free["start"] == "2027-01-10T13:00+01:00"
    assert limited["start"] == "2027-01-10T10:00+01:00"
    assert limited["finish"] == "2027-01-10T11:00+01:00"


def test_a_run_inside_a_spring_change_lasts_two_real_hours() -> None:
    # 2027-03-28: 02:00 does not exist in Copenhagen; the periods have no 02:00 row
    rows = rows_from(datetime.datetime(2027, 3, 28, 0), [5.0, 5.0, None, 1.0, 1.0, 5.0, 5.0])
    slots = llm_tools.slots_from_periods(llm_tools.periods_from_rows(rows), TZ)
    now = datetime.datetime(2027, 3, 28, 0, 30, tzinfo=TZ)
    result = llm_tools.cheapest_run(now, slots, 2.0, None, TZ)
    assert result["start"] == "2027-03-28T03:00+02:00"
    assert result["finish"] == "2027-03-28T05:00+02:00"
    begin, finish = dt_util.parse_datetime(result["start"]), dt_util.parse_datetime(result["finish"])
    assert finish - begin == datetime.timedelta(hours=2)
    assert result["cost_for_1_kw"] == pytest.approx(2.0)


def test_both_passes_of_the_autumn_change_are_real_intervals() -> None:
    # 2027-10-31: 02:00-03:00 happens twice. In UTC the first pass is 00:00-01:00 and the second is 01:00-02:00.
    slots = [_Slot(utc(2027, 10, 30, 23), utc(2027, 10, 31, 0), 5.0, False),
             _Slot(utc(2027, 10, 31, 0), utc(2027, 10, 31, 1), 3.0, False),   # 02:00 CEST, first pass
             _Slot(utc(2027, 10, 31, 1), utc(2027, 10, 31, 2), 1.0, False),   # 02:00 CET, second pass
             _Slot(utc(2027, 10, 31, 2), utc(2027, 10, 31, 3), 5.0, False)]
    result = llm_tools.cheapest_run(utc(2027, 10, 30, 23, 30), slots, 1.0, None, TZ)
    assert result["start"] == "2027-10-31T02:00+01:00"
    assert result["finish"] == "2027-10-31T03:00+01:00"
    assert result["cost_for_1_kw"] == pytest.approx(1.0)


def test_a_local_repeated_hour_in_the_chart_maps_to_its_first_pass() -> None:
    rows = [{"time": "2027-10-31T02:30:00", "buy": 1.0, "sell": None, "forecast": False}]
    slots = llm_tools.slots_from_periods(llm_tools.periods_from_rows(rows), TZ)
    assert slots[0].start == utc(2027, 10, 31, 0, 30)


# ---------------------------------------------------------------------- #
# Published values (pure)
# ---------------------------------------------------------------------- #


def test_planned_actions_read_the_datetimes_the_plan_publishes() -> None:
    attributes = {
        "charge_periods": [{"start": datetime.datetime(2027, 1, 10, 11), "end": datetime.datetime(2027, 1, 10, 12)}],
        "force_discharge_periods": [{"start": datetime.datetime(2027, 1, 10, 13, 15), "end": datetime.datetime(2027, 1, 10, 13, 30)}],
        "discharge_timestamps": [datetime.datetime(2027, 1, 10, 9)],
    }
    flow_hours = {datetime.datetime(2027, 1, 10, hour) for hour in range(9, 14)}  # the hours the plan covers
    action_of = llm_tools._action_lookup(attributes, flow_hours, frozenset())
    period = lambda hour, minute=0: llm_tools._Period(  # noqa: E731
        datetime.datetime(2027, 1, 10, hour, minute), datetime.datetime(2027, 1, 10, hour, minute) + datetime.timedelta(minutes=15),
        1.0, None, False)
    assert action_of(period(11)) == "grid_charging"
    assert action_of(period(13, 15)) == "force_discharge"
    assert action_of(period(13, 30)) == "force_solar_only_charging"  # the sale is only its own quarter: the rest is the default
    assert action_of(period(9)) == "discharge_allowed"
    assert action_of(period(10)) == "force_solar_only_charging"  # no list covers the hour, but the plan covers it: the default
    assert action_of(period(15)) is None  # an hour the plan does not cover gets no action, not the default


def test_expected_levels_are_the_level_at_the_end_of_each_planned_hour() -> None:
    flow = [
        {"hour": datetime.datetime(2027, 1, 10, 10), "battery_level": 58.4},
        {"hour": datetime.datetime(2027, 1, 10, 11), "battery_level": 61.0},
        {"hour": datetime.datetime(2027, 1, 10, 12), "battery_level": "unknown"},
        {"hour": "not a time", "battery_level": 70.0},
    ]
    assert llm_tools.expected_levels(flow) == {datetime.datetime(2027, 1, 10, 10): 58, datetime.datetime(2027, 1, 10, 11): 61}
    assert llm_tools.expected_levels(None) == {}


def test_savings_name_the_period_and_mark_only_the_saved_figures_as_estimates() -> None:
    analysis = {"months": [
        {"month": "2026-12", "savings": 40.0, "savings_estimated": True, "saved_total": 41.0, "saved_battery": 30.0,
         "saved_solar": 11.0},
        {"month": "2027-01", "savings": 12.346, "savings_estimated": False, "saved_total": None},
    ]}
    result = llm_tools._savings(SimpleNamespace(config=CONFIG, data={}, attributes={"analysis": analysis}), NOW, "DKK")
    assert result["available"] is True
    assert result["period"] == {"from": "2026-12", "to": "2027-01", "months": 2}
    assert result["total_savings_after_wear"] == pytest.approx(52.35)
    assert result["this_month"]["savings_after_wear"] == 12.35
    assert result["months"][0]["saved_estimated"] is True and result["months"][0]["saved_total"] == 41.0
    assert llm_tools._savings(SimpleNamespace(config=CONFIG, data={}, attributes={}), NOW, None) == {
        "available": False, "reason": "no_months_published", "currency": None}


def test_a_fresh_action_without_plan_data_is_not_a_plan() -> None:
    coordinator = fake_coordinator({"updated": "2027-01-10T10:00:00+01:00", "valid_until": "2027-01-10T10:45:00+01:00"})
    assert llm_tools._status(coordinator, NOW, TZ, "DKK")["reason"] == "not_calculated_yet"


def test_stale_plan_and_a_failed_calculation_give_no_figures() -> None:
    attributes = {"plan_calculated": "2027-01-10T09:00:00+01:00", "updated": "2027-01-10T09:00:00+01:00",
                  "valid_until": "2027-01-10T09:45:00+01:00", "charge_periods": []}
    stale = llm_tools._plan(fake_coordinator(attributes), NOW, TZ, None)
    assert stale["available"] is False and stale["reason"] == "plan_stale"
    assert stale["plan_calculated"] == "2027-01-10T09:00+01:00"
    fresh = dict(attributes, valid_until="2027-01-10T10:45:00+01:00", updated="2027-01-10T10:00:00+01:00",
                 plan_calculated="2027-01-10T10:00:00+01:00", rules_now=["solar"])
    failed = llm_tools._status(fake_coordinator(dict(fresh, calculation_ok=False)), NOW, TZ, None)
    assert failed == {"available": False, "reason": "calculation_failed", "plan_calculated": "2027-01-10T10:00+01:00",
                      "plan_valid_until": "2027-01-10T10:45+01:00", "last_checked": "2027-01-10T10:00+01:00", "currency": None,
                      "recent_changes": []}


def test_status_of_a_fresh_plan_with_rules_and_an_unmeasured_level() -> None:
    attributes = {
        "plan_calculated": "2027-01-10T10:00:00+01:00", "updated": "2027-01-10T10:00:00+01:00",
        "valid_until": "2027-01-10T10:45:00+01:00", "charge_periods": [],
        "rules_now": ["cheapest_hour_fill_planner", "solar"], "reason_code": "planned_charging",
        "held_until": "2027-01-10T10:30:00+01:00",
        "price_chart": rows_from(datetime.datetime(2027, 1, 10, 9), [3.0, 2.0], forecast=True),
    }
    coordinator = fake_coordinator(attributes, data={"powerwall_action": "grid_charging"})
    coordinator.texts = {"charging_type.solar.description": "Charging from solar"}
    result = llm_tools._status(coordinator, NOW, TZ, "DKK")
    assert result["available"] is True and result["action_now"] == "grid_charging"
    assert result["rules"] == [{"code": "cheapest_hour_fill_planner", "description": "cheapest_hour_fill_planner"},
                               {"code": "solar", "description": "Charging from solar"}]
    assert result["held"] is True and result["held_until"] == "2027-01-10T10:30+01:00"
    assert result["battery_level"] == {"percent": None, "reason": "not_measured"}
    assert result["price_now"]["buy"] == 2.0 and result["price_now"]["buy_forecast"] is True
    assert result["currency"] == "DKK"
    assert result["reason_code"] == "planned_charging" and result["sell_forecast_marked"] is False
    assert result["next_charge_period"] is None and result["automation_test"] is False


def test_plan_rows_are_hours_with_weighted_prices_and_no_level_when_unmeasured() -> None:
    attributes = {
        "plan_calculated": "2027-01-10T10:00:00+01:00", "updated": "2027-01-10T10:00:00+01:00",
        "valid_until": "2027-01-10T10:45:00+01:00",
        "battery_level_flow": [{"hour": "2027-01-10T10:00:00", "battery_level": 50}],
        "charge_periods": [{"start": datetime.datetime(2027, 1, 10, 10, 15), "end": datetime.datetime(2027, 1, 10, 10, 30)}],
        "price_chart": [
            {"time": "2027-01-10T10:00:00", "buy": 1.0, "sell": 0.5, "forecast": False},
            {"time": "2027-01-10T10:15:00", "buy": 3.0, "sell": 0.5, "forecast": True},
            {"time": "2027-01-10T10:30:00", "buy": 1.0, "sell": 0.5, "forecast": False},
            {"time": "2027-01-10T10:45:00", "buy": 1.0, "sell": 0.5, "forecast": False},
        ],
    }
    result = llm_tools._plan(fake_coordinator(attributes), NOW, TZ, None)
    assert result["available"] is True and len(result["hours"]) == 1
    hour = result["hours"][0]
    assert hour["start"] == "2027-01-10T10:00+01:00" and hour["end"] == "2027-01-10T11:00+01:00"
    assert hour["buy_average"] == 1.5 and hour["buy_min"] == 1.0 and hour["buy_max"] == 3.0
    assert hour["buy_forecast"] is True and hour["sell"] == 0.5
    assert hour["actions"] == [
        {"action": "force_solar_only_charging", "start": "2027-01-10T10:00+01:00", "end": "2027-01-10T10:15+01:00"},
        {"action": "grid_charging", "start": "2027-01-10T10:15+01:00", "end": "2027-01-10T10:30+01:00"},
        {"action": "force_solar_only_charging", "start": "2027-01-10T10:30+01:00", "end": "2027-01-10T11:00+01:00"},
    ]
    assert hour["expected_level_percent"] is None and hour["expected_level_reason"] == "not_measured"
    assert result["hours_truncated"] is False


def test_a_plan_of_many_hours_is_capped_at_48_rows() -> None:
    rows = rows_from(datetime.datetime(2027, 1, 10, 0), [1.0] * 80)
    result = llm_tools._plan(fake_coordinator({"plan_calculated": "2027-01-10T10:00:00+01:00", "updated": "2027-01-10T10:00:00+01:00",
                                               "valid_until": "2027-01-10T10:45:00+01:00", "charge_periods": [],
                                               "price_chart": rows}), NOW, TZ, None)
    assert len(result["hours"]) == llm_tools.PLAN_MAX_ROWS
    assert result["hours_truncated"] is True


def test_names_select_one_battery_and_an_unknown_name_lists_the_valid_ones() -> None:
    main, garage = SimpleNamespace(title="BattMind (main)"), SimpleNamespace(title="BattMind (garage)")
    everything, error = llm_tools._select([main, garage], {})
    assert error is None and everything == [main, garage]
    one, error = llm_tools._select([main, garage], {"name": "battmind (GARAGE)"})
    assert error is None and one == [garage]
    none, error = llm_tools._select([main, garage], {"name": "cellar"})
    assert none == [] and error == {"available": False, "reason": "unknown_name",
                                    "valid_names": ["BattMind (main)", "BattMind (garage)"]}
    assert llm_tools._select([], {}) == ([], {"available": False, "reason": "not_loaded"})


def test_a_blank_latest_finish_is_not_given() -> None:
    assert llm_tools._limit_from({"latest_finish": "  "}, NOW, TZ) == (None, None)
    assert llm_tools._limit_from({"latest_finish": "2027-01-10T12:00", "within_hours": 2}, NOW, TZ)[1] is not None


# ---------------------------------------------------------------------- #
# The tool schemas convert the way the running Home Assistant converts them
# ---------------------------------------------------------------------- #


@pytest.mark.skipif(getattr(llm, "probatio", None) is None, reason="Home Assistant without probatio converts voluptuous schemas")
def test_every_tool_schema_converts_to_openapi() -> None:
    import probatio

    for name, _text, parameters, _handler in llm_tools._tool_specs():
        converted = probatio.to_openapi(parameters)
        assert converted["type"] == "object", name
        # every parameter is one plain type: no anyOf/oneOf, which some AI providers reject or drop
        for parameter, schema in converted["properties"].items():
            assert set(schema) & {"anyOf", "oneOf", "allOf", "not"} == set(), (name, parameter)
            assert schema["type"] in {"string", "number", "integer", "boolean", "object", "array"}, (name, parameter)
    cheapest = probatio.to_openapi(llm_tools._tool_specs()[2][2])
    assert cheapest["required"] == ["run_hours"]
    assert cheapest["properties"]["run_hours"]["maximum"] == llm_tools.MAX_RUN_HOURS


# ---------------------------------------------------------------------- #
# Registration
# ---------------------------------------------------------------------- #


def _battery_entry(hass: HomeAssistant, title: str) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title=title, data={CONF_ENTITY_PREFIX: title.lower().replace(" ", "_")})
    entry.add_to_hass(hass)
    return entry


def test_registration_is_once_for_all_batteries(hass: HomeAssistant) -> None:
    first, second = _battery_entry(hass, "BattMind (a)"), _battery_entry(hass, "BattMind (b)")
    llm_tools.async_add_battery_entry(hass, first)
    registered = hass.data[llm_tools._DATA_KEY]
    llm_tools.async_add_battery_entry(hass, second)
    assert hass.data[llm_tools._DATA_KEY] is registered
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]


def test_removing_one_battery_keeps_the_api_and_removing_the_last_takes_it_away(hass: HomeAssistant) -> None:
    first, second = _battery_entry(hass, "BattMind (a)"), _battery_entry(hass, "BattMind (b)")
    llm_tools.async_add_battery_entry(hass, first)
    llm_tools.async_add_battery_entry(hass, second)
    # Home Assistant takes the entry out of its list before async_remove_entry runs
    hass.config_entries._entries.pop(first.entry_id)
    llm_tools.async_remove_battery_entry(hass, first)
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    hass.config_entries._entries.pop(second.entry_id)
    llm_tools.async_remove_battery_entry(hass, second)
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]
    assert llm_tools._DATA_KEY not in hass.data


def test_a_failed_registration_is_logged_and_never_raises(hass: HomeAssistant, caplog) -> None:
    entry = _battery_entry(hass, "BattMind (a)")
    with patch.object(llm, "async_register_api", side_effect=RuntimeError("boom")):
        llm_tools.async_add_battery_entry(hass, entry)
    assert "Could not register the BattMind AI tools" in caplog.text
    with patch.object(hass.config_entries, "async_entries", side_effect=RuntimeError("boom")):
        llm_tools.async_remove_battery_entry(hass, entry)
    assert "Could not remove the BattMind AI tools" in caplog.text


async def test_reload_and_a_failed_setup_keep_the_api_and_answer_not_loaded(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    await async_unload_and_join(hass, loaded_entry)
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    assert await hass.config_entries.async_setup(loaded_entry.entry_id)  # a reload
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_unload_and_join(hass, loaded_entry)
    with patch.object(BattMindCoordinator, "async_setup", side_effect=RuntimeError("setup failed")):
        assert not await hass.config_entries.async_setup(loaded_entry.entry_id)
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]
    context = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)
    api = await llm.async_get_api(hass, DOMAIN, context)
    assert llm_tools._select(llm_tools._battery_entries(hass), {}) == ([], {"available": False, "reason": "not_loaded"})
    assert api.tools


# ---------------------------------------------------------------------- #
# The real API, the real calculation
# ---------------------------------------------------------------------- #


@pytest.fixture
def conversation_trace(monkeypatch) -> None:
    """HA records a tool call in the conversation component, which imports hassil; the test venv has no hassil. Only that trace
    hook is stubbed: the tool call itself is the real one."""
    stub = types.ModuleType("homeassistant.components.conversation")
    stub.ConversationTraceEventType = SimpleNamespace(TOOL_CALL="tool_call")
    stub.async_conversation_trace_append = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "homeassistant.components.conversation", stub)


@pytest.fixture
def service_calls(monkeypatch) -> list[tuple[str, str]]:
    """Records every service call, and a call makes the test fail: the tools must never call a service."""
    calls: list[tuple[str, str]] = []

    async def refuse(self, domain: str, service: str, *args: Any, **kwargs: Any) -> None:
        calls.append((domain, service))
        raise AssertionError(f"a service was called: {domain}.{service}")

    monkeypatch.setattr(ServiceRegistry, "async_call", refuse)
    return calls


async def _context_api(hass: HomeAssistant):
    context = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)
    return await llm.async_get_api(hass, DOMAIN, context)


async def test_the_real_calculation_with_fixed_prices_gives_the_known_answers(
    hass: HomeAssistant, fixed_prices_entry: MockConfigEntry, conversation_trace, service_calls, freezer
) -> None:
    # frozen at noon of the day the fixed prices start: the next 03:00 is the cheap hour of tomorrow, always within 24 hours
    freezer.move_to(datetime.datetime.combine(dt_util.now().date(), datetime.time(12), tzinfo=dt_util.get_default_time_zone()))
    coordinator = fixed_prices_entry.runtime_data
    await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    api = await _context_api(hass)
    assert sorted(tool.name for tool in api.tools) == ["battmind_cheapest_start", "battmind_plan", "battmind_savings", "battmind_status"]

    status = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_status", tool_args={}))).data["batteries"][0]
    assert status["available"] is True and status["name"] == fixed_prices_entry.title
    assert status["battery_level"]["percent"] == pytest.approx(50.0)  # set_source_states: the sensor shows 50 %
    assert status["reason_code"] in KNOWN_REASON_CODES and "rules" in status and "Error" not in str(status["rules"])

    plan = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_plan", tool_args={}))).data["batteries"][0]
    assert plan["available"] is True and 0 < len(plan["hours"]) <= llm_tools.PLAN_MAX_ROWS
    # the fixed prices: 0.10 at 03:00 every day, 1.0 by day, 3.0 from 17:00 to 20:59
    cheapest_hour = _next_cheap_hour()

    def hour_row(when: datetime.datetime) -> dict:
        return next(row for row in plan["hours"] if dt_util.parse_datetime(row["start"]) == when)

    row = hour_row(cheapest_hour)
    assert row["buy_average"] == pytest.approx(0.10)
    assert [action["action"] for action in row["actions"]] == ["grid_charging"]  # the plan charges in the cheapest hour
    # the expected levels (battery_level_flow, measured 50 % now): 50 % before the charge, 97 % from the end of the charge hour
    assert hour_row(cheapest_hour - datetime.timedelta(hours=1))["expected_level_percent"] == 50
    assert row["expected_level_percent"] == 97
    assert hour_row(cheapest_hour + datetime.timedelta(hours=1))["expected_level_percent"] == 97
    for row in plan["hours"]:
        assert row["buy_min"] <= row["buy_average"] <= row["buy_max"]
        assert row["expected_level_percent"] is not None and row["expected_level_reason"] is None

    cheap = (await api.async_call_tool(
        llm.ToolInput(tool_name="battmind_cheapest_start", tool_args={"run_hours": 1.0, "within_hours": 24})
    )).data["batteries"][0]
    assert cheap["available"] is True
    assert dt_util.parse_datetime(cheap["start"]) == cheapest_hour
    assert dt_util.parse_datetime(cheap["finish"]) - dt_util.parse_datetime(cheap["start"]) == datetime.timedelta(hours=1)
    assert cheap["cost_for_1_kw"] == pytest.approx(0.10)
    assert cheap["started_now"]["available"] is True and cheap["saving_for_1_kw_vs_now"] >= 0
    assert dt_util.parse_datetime(status["next_charge_period"]["start"]) == cheapest_hour

    savings = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_savings", tool_args={}))).data["batteries"][0]
    assert savings == {"name": fixed_prices_entry.title, "available": False, "reason": "no_months_published", "currency": "DKK"}
    assert service_calls == []


async def test_a_failed_calculation_after_a_good_one_is_not_answered_with_the_old_plan(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, conversation_trace, service_calls
) -> None:
    coordinator = loaded_entry.runtime_data
    await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    api = await _context_api(hass)
    good = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_status", tool_args={}))).data["batteries"][0]
    assert good["available"] is True and "action_now" in good

    # charge_if_needed catches its own errors (engine/planning.py): the failure shows only in calculation_ok
    with patch.object(coordinator.engine, "cheap_grid_charge_hours", side_effect=RuntimeError("secret detail")):
        await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    failed = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_status", tool_args={}))).data["batteries"][0]
    assert failed["available"] is False and failed["reason"] == "calculation_failed"
    assert "action_now" not in failed and "rules" not in failed and "secret detail" not in str(failed)

    await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)  # the next calculation that works
    again = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_status", tool_args={}))).data["batteries"][0]
    assert again["available"] is True
    assert service_calls == []


async def test_a_failed_data_collection_is_a_failed_calculation(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, conversation_trace
) -> None:
    coordinator = loaded_entry.runtime_data
    await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    api = await _context_api(hass)
    with patch.object(coordinator, "_async_snapshot", side_effect=RuntimeError("secret detail")):
        with pytest.raises(RuntimeError):
            await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    failed = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_status", tool_args={}))).data["batteries"][0]
    assert failed["available"] is False and failed["reason"] == "calculation_failed"
    assert "action_now" not in failed and "secret detail" not in str(failed)


async def test_a_lost_battery_sensor_is_not_reported_as_full(hass: HomeAssistant, loaded_entry: MockConfigEntry,
                                                             conversation_trace) -> None:
    hass.states.async_set(BATTERY_LEVEL, "unavailable")
    coordinator = loaded_entry.runtime_data
    await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    api = await _context_api(hass)
    battery = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_status", tool_args={}))).data["batteries"][0]
    assert battery["battery_level"] == {"percent": None, "reason": "not_measured"}
    plan = (await api.async_call_tool(llm.ToolInput(tool_name="battmind_plan", tool_args={}))).data["batteries"][0]
    assert all(row["expected_level_percent"] is None for row in plan["hours"])


async def test_a_failing_tool_answers_neutrally_and_does_not_raise(hass: HomeAssistant, loaded_entry: MockConfigEntry,
                                                                  conversation_trace, caplog) -> None:
    api = await _context_api(hass)
    with patch.object(llm_tools.tools, "_status", side_effect=RuntimeError("secret internals")):
        result = await api.async_call_tool(llm.ToolInput(tool_name="battmind_status", tool_args={}))
    assert result.error is True
    assert result.data == {"available": False, "reason": "error"}
    assert "secret internals" not in str(result.data)


# ---------------------------------------------------------------------- #
# Review round 2: grids, DST, second pass, calculation flag, actions, savings
# ---------------------------------------------------------------------- #

QUARTER = datetime.timedelta(minutes=15)


def chart(*items: tuple[datetime.datetime, float, bool]) -> list[dict[str, Any]]:
    """Chart rows as prices/chart_rows.py writes them: naive local times, (time, buy, forecast)."""
    return [{"time": moment.isoformat(), "buy": buy, "sell": None, "forecast": forecast} for moment, buy, forecast in items]


def local(hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime(2027, 1, 10, hour, minute)


def spans_of(periods: list[llm_tools._Period]) -> list[tuple[str, str]]:
    return [(period.start.strftime("%H:%M"), period.end.strftime("%H:%M")) for period in periods]


def test_a_quarter_row_next_to_a_gap_lasts_a_quarter() -> None:
    rows = chart((local(10), 1.0, False), (local(10, 15), 1.0, False), (local(10, 30), 1.0, False), (local(11), 5.0, False))
    assert spans_of(llm_tools.periods_from_rows(rows)) == [("10:00", "10:15"), ("10:15", "10:30"), ("10:30", "10:45"), ("11:00", "11:15")]


def test_a_half_hour_grid_with_a_gap_lasts_half_an_hour() -> None:
    rows = chart((local(10), 1.0, False), (local(10, 30), 2.0, False), (local(11, 30), 3.0, False))
    assert spans_of(llm_tools.periods_from_rows(rows)) == [("10:00", "10:30"), ("10:30", "11:00"), ("11:30", "12:00")]


def test_an_hourly_grid_with_a_gap_lasts_an_hour() -> None:
    rows = chart((local(10), 1.0, False), (local(12), 2.0, False), (local(13), 3.0, False))
    assert spans_of(llm_tools.periods_from_rows(rows)) == [("10:00", "11:00"), ("12:00", "13:00"), ("13:00", "14:00")]


def test_an_hour_filled_from_history_lasts_the_hour_and_never_runs_past_the_next_row() -> None:
    rows = chart((local(10), 1.0, False), (local(10, 15), 1.0, False), (local(10, 30), 1.0, False), (local(10, 45), 1.0, False),
                 (local(11), 2.0, True), (local(12), 2.0, False), (local(12, 15), 2.0, False))
    assert spans_of(llm_tools.periods_from_rows(rows)) == [
        ("10:00", "10:15"), ("10:15", "10:30"), ("10:30", "10:45"), ("10:45", "11:00"),
        ("11:00", "12:00"), ("12:00", "12:15"), ("12:15", "12:30"),
    ]


AUTUMN_NOW = utc(2027, 10, 30, 22)  # 00:00 CEST on 31 October 2027: the clock goes back at 03:00 CEST


def autumn_chart() -> list[dict[str, Any]]:
    """Live data of the autumn change: one row per local quarter of the repeated hour (the first pass only). 02:45 is cheap."""
    items = []
    moment = datetime.datetime(2027, 10, 31, 0, 0)
    while moment <= datetime.datetime(2027, 10, 31, 3, 45):
        items.append((moment, 0.10 if moment == datetime.datetime(2027, 10, 31, 2, 45) else 1.0, False))
        moment += QUARTER
    return chart(*items)


def test_the_last_quarter_before_the_second_pass_is_not_stretched_into_it() -> None:
    slots = llm_tools.slots_from_periods(llm_tools.periods_from_rows(autumn_chart()), TZ)
    cheap = next(slot for slot in slots if slot.price == 0.10)
    assert cheap.start == utc(2027, 10, 31, 0, 45) and cheap.end == utc(2027, 10, 31, 1, 0)  # 15 minutes, not up to 02:00 UTC
    result = llm_tools.cheapest_run(AUTUMN_NOW, slots, 1.0, None, TZ)
    # 00:00-01:00 UTC: 0.75 h at 1.0 and 0.25 h at 0.10. Any run that ends in the second pass has no price there.
    assert result["start"] == "2027-10-31T02:00+02:00"
    assert result["finish"] == "2027-10-31T02:00+01:00"
    assert result["cost_for_1_kw"] == pytest.approx(0.775)
    assert result["started_now"] == {"available": True, "cost_for_1_kw": pytest.approx(1.0)}
    assert result["saving_for_1_kw_vs_now"] == pytest.approx(0.225)


def test_starting_in_the_second_pass_is_not_priced_and_says_why() -> None:
    slots = llm_tools.slots_from_periods(llm_tools.periods_from_rows(autumn_chart()), TZ)
    result = llm_tools.cheapest_run(utc(2027, 10, 31, 1, 30), slots, 1.0, None, TZ)  # 02:30 CET, the second pass
    assert result["started_now"] == {"available": False, "reason": "second_pass_of_repeated_hour"}
    assert result["saving_for_1_kw_vs_now"] is None
    assert result["start"] == "2027-10-31T03:00+01:00" and result["cost_for_1_kw"] == pytest.approx(1.0)


def test_price_now_in_the_second_pass_is_unavailable_with_a_reason() -> None:
    attributes = {"plan_calculated": "2027-10-31T00:00+02:00", "updated": "2027-10-31T00:00+02:00",
                  "valid_until": "2027-10-31T03:00+01:00", "charge_periods": [], "price_chart": autumn_chart()}
    result = llm_tools._status(fake_coordinator(attributes), utc(2027, 10, 31, 1, 30), TZ, None)
    assert result["price_now"] == {"available": False, "reason": "second_pass_of_repeated_hour"}


def test_last_checked_is_the_renewed_action_and_plan_calculated_is_the_plan_own_time() -> None:
    attributes = {"plan_calculated": "2027-01-10T09:55:00+01:00", "updated": "2027-01-10T10:00:00+01:00",
                  "valid_until": "2027-01-10T10:45:00+01:00", "charge_periods": []}
    coordinator = fake_coordinator(attributes, last_job={"job": "charge_if_needed", "finished": "2027-01-10T10:03:00+01:00",
                                                         "error": None})
    result = llm_tools._plan(coordinator, NOW, TZ, None)
    assert result["plan_calculated"] == "2027-01-10T09:55+01:00"
    assert result["last_checked"] == "2027-01-10T10:00+01:00"


def test_the_automation_test_is_named_and_carries_no_rules() -> None:
    attributes = {"plan_calculated": "2027-01-10T10:00:00+01:00", "updated": "2027-01-10T10:00:00+01:00",
                  "valid_until": "2027-01-10T10:45:00+01:00", "charge_periods": [], "automation_test": True,
                  "reason_code": "automation_test", "rules_now": [],
                  "price_chart": rows_from(datetime.datetime(2027, 1, 10, 9), [3.0, 2.0])}
    coordinator = fake_coordinator(attributes, data={"powerwall_action": "discharge_allowed"})
    result = llm_tools._status(coordinator, NOW, TZ, None)
    assert result["automation_test"] is True and result["rules"] == [] and result["reason_code"] == "automation_test"


def test_the_charge_period_running_or_next_is_in_the_status() -> None:
    attributes = {"plan_calculated": "2027-01-10T10:00:00+01:00", "updated": "2027-01-10T10:00:00+01:00",
                  "valid_until": "2027-01-10T10:45:00+01:00", "reason_code": "not_planned",
                  "charge_periods": [{"start": local(9), "end": local(9, 30)}, {"start": local(11), "end": local(12)}],
                  "price_chart": rows_from(datetime.datetime(2027, 1, 10, 9), [1.0, 2.0, 3.0])}
    result = llm_tools._status(fake_coordinator(attributes), NOW, TZ, None)
    assert result["next_charge_period"] == {"start": "2027-01-10T11:00+01:00", "end": "2027-01-10T12:00+01:00"}


def test_the_actions_of_an_hour_are_listed_with_their_own_times() -> None:
    attributes = {"plan_calculated": "2027-01-10T10:00:00+01:00", "updated": "2027-01-10T10:00:00+01:00",
                  "valid_until": "2027-01-10T10:45:00+01:00", "charge_periods": [],
                  "battery_level_flow": [{"hour": "2027-01-10T18:00:00", "battery_level": 50}],
                  "force_discharge_periods": [{"start": local(18), "end": local(18, 15)}],
                  "price_chart": chart((local(18), 2.0, False), (local(18, 15), 2.0, False), (local(18, 30), 2.0, False))}
    result = llm_tools._plan(fake_coordinator(attributes), NOW, TZ, None)
    assert result["hours"][0]["actions"] == [
        {"action": "force_discharge", "start": "2027-01-10T18:00+01:00", "end": "2027-01-10T18:15+01:00"},
        {"action": "force_solar_only_charging", "start": "2027-01-10T18:15+01:00", "end": "2027-01-10T18:45+01:00"},
    ]


def test_savings_mark_the_partial_months_and_the_total_names_them() -> None:
    def month(key: str, partial: Any) -> dict[str, Any]:
        return {"month": key, "savings": 1.0, "saved_battery": 1.0, "saved_solar": 0.0, "saved_total": 1.0,
                "savings_estimated": False, "savings_partial": partial}

    coordinator = fake_coordinator({})
    coordinator.attributes["analysis"] = {"months": [month("2027-01", False), month("2027-02", True), month("2027-03", None)]}
    result = llm_tools._savings(coordinator, NOW, None)
    assert [row["saved_partial"] for row in result["months"]] == [False, True, None]
    assert result["partial_months"] == ["2027-02"]
    assert result["period"] == {"from": "2027-01", "to": "2027-03", "months": 3}
    assert "savings_partial" not in result  # the flag is per month: the period's coverage is in period.months


def test_savings_against_plain_self_use_are_an_estimate_with_its_days() -> None:
    coordinator = fake_coordinator({})
    coordinator.attributes["analysis"] = {"months": [
        {"month": "2026-11", "savings": 1.0},  # from before the figure existed: unknown, not 0
        {"month": "2026-12", "savings": 1.0, "saved_self_use": -4.0, "self_use_days": 28, "self_use_missing": 3},
        {"month": "2027-01", "savings": 1.0, "saved_self_use": 6.504, "self_use_days": 9, "self_use_missing": 0},
        {"month": "2027-02", "savings": 1.0, "saved_self_use": None, "self_use_days": 0, "self_use_missing": 1},
    ]}
    result = llm_tools._savings(coordinator, NOW, "DKK")
    assert [(row["estimated_saved_vs_self_use"], row["vs_self_use_days"], row["vs_self_use_days_left_out"]) for row in result["months"]] == [
        (None, None, None), (-4.0, 28, 3), (6.5, 9, 0), (None, 0, 1)]
    assert result["total_estimated_saved_vs_self_use"] == 2.5
    assert (result["total_vs_self_use_days"], result["total_vs_self_use_days_left_out"]) == (37, 4)
    coordinator.attributes["analysis"] = {"months": [{"month": "2026-11", "savings": 1.0}]}
    unknown = llm_tools._savings(coordinator, NOW, "DKK")
    assert unknown["total_estimated_saved_vs_self_use"] is None
    assert unknown["total_vs_self_use_days"] is None and unknown["total_vs_self_use_days_left_out"] is None


def test_a_quarter_row_is_not_stretched_by_an_hour_filled_from_history() -> None:
    rows = chart((local(10), 1.0, False), (local(10, 15), 1.0, False), (local(11), 2.0, True))
    assert spans_of(llm_tools.periods_from_rows(rows)) == [("10:00", "10:15"), ("10:15", "10:30"), ("11:00", "12:00")]


def test_a_blank_within_hours_is_not_given() -> None:
    assert llm_tools._limit_from({"within_hours": "  "}, NOW, TZ) == (None, None)



def fixed_price_rows(day: datetime.date, base: float) -> list[dict[str, Any]]:
    """Fixed prices for the test: 1.0 all day, 3.0 from 17:00 to 20:59, and one cheap hour at 03:00 (0.10). base is not used."""
    tz = dt_util.get_default_time_zone()
    rows = []
    for hour in range(24):
        price = 0.10 if hour == 3 else 3.0 if 17 <= hour <= 20 else 1.0
        rows.append({"hour": datetime.datetime.combine(day, datetime.time(hour), tzinfo=tz).isoformat(), "price": price})
    return rows


KNOWN_REASON_CODES = {
    "temperature_unknown", "temperature_stop", "planned_charging", "force_discharge", "export_reserve", "planned_discharge",
    "max_hours_old_discharge", "blocked_solar", "not_planned", "not_supported", "automation_test", "battery_level_unknown",
}


def _next_cheap_hour() -> datetime.datetime:
    """The first 03:00 (local) at or after now: the cheap hour of the fixed prices, within the next 24 hours."""
    now = dt_util.now().replace(microsecond=0)
    candidate = datetime.datetime.combine(now.date(), datetime.time(3), tzinfo=now.tzinfo)
    return candidate if candidate >= now else candidate + datetime.timedelta(days=1)


@pytest.fixture
async def fixed_prices_entry(hass: HomeAssistant, mock_entry: MockConfigEntry, monkeypatch) -> AsyncGenerator[MockConfigEntry]:
    """BattMind set up against the simulated entities, with the fixed prices above from the first run."""
    from . import conftest as shared

    monkeypatch.setattr(shared, "price_rows", fixed_price_rows)
    shared.set_source_states(hass)
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    yield mock_entry
    await hass.async_block_till_done(wait_background_tasks=True)
    if mock_entry.state is ConfigEntryState.LOADED:
        await async_unload_and_join(hass, mock_entry)



def test_the_default_action_of_an_unsupported_battery_is_what_it_runs_instead() -> None:
    """The plan's default (solar only) is what the battery runs instead when the inverter can not run it, and an hour the plan
    does not cover gets no action at all."""
    attributes = {"plan_calculated": "2027-01-10T10:00:00+01:00", "updated": "2027-01-10T10:00:00+01:00"}
    hour = datetime.datetime(2027, 1, 10, 10)
    period = llm_tools._Period(hour, hour + datetime.timedelta(minutes=15), 1.0, None, False)
    flow_hours = {hour}
    assert llm_tools._action_lookup(attributes, flow_hours, frozenset())(period) == "force_solar_only_charging"
    assert llm_tools._action_lookup(attributes, flow_hours, frozenset({"force_solar_only_charging"}))(period) == "discharge_allowed"
    outside = llm_tools._Period(hour.replace(hour=15), hour.replace(hour=15, minute=15), 1.0, None, False)
    assert llm_tools._action_lookup(attributes, flow_hours, frozenset())(outside) is None


async def test_the_cheapest_start_action_answers_like_the_tool_and_checks_its_input(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, conversation_trace
) -> None:
    """battmind.cheapest_start (read only, a response) is the same calculation as battmind_cheapest_start; a wrong input is a
    translated error, and the action only answers when it is asked for a response."""
    from homeassistant.exceptions import ServiceValidationError

    api = await _context_api(hass)
    tool = (await api.async_call_tool(
        llm.ToolInput(tool_name="battmind_cheapest_start", tool_args={"run_hours": 1.0, "within_hours": 24})
    )).data["batteries"][0]
    answer = await hass.services.async_call(
        DOMAIN, "cheapest_start", {"run_hours": 1.0, "within_hours": 24}, blocking=True, return_response=True)
    battery = answer["batteries"][0]
    assert battery["name"] == loaded_entry.title
    assert battery["available"] == tool["available"]
    assert set(battery) == set(tool)  # the same answer keys, for the calculation has the same shape
    assert battery.get("reason") == tool.get("reason")

    for data, key in (
        ({"run_hours": 1.0, "within_hours": 24, "latest_finish": "2027-01-10T12:00:00"}, "cheapest_start_both_limits"),
        ({"run_hours": 1.0, "latest_finish": "not a time"}, "cheapest_start_latest_finish"),
        ({"run_hours": 1.0, "within_hours": 500}, None),  # the schema range: Home Assistant refuses it before the action runs
    ):
        with pytest.raises(Exception) as err:
            await hass.services.async_call(DOMAIN, "cheapest_start", data, blocking=True, return_response=True)
        if key is not None:
            assert isinstance(err.value, ServiceValidationError) and err.value.translation_key == key
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "cheapest_start", {"run_hours": 1.0}, blocking=True)  # no response asked for


async def test_the_cheapest_start_action_gives_the_tools_start_and_cost_for_the_named_battery(
    hass: HomeAssistant, fixed_prices_entry: MockConfigEntry, conversation_trace, freezer
) -> None:
    """With the fixed prices (0.10 at 03:00, the cheapest hour): the action names an actual start, gives the same answer as the
    tool, and asks only the battery it names. An unknown entry is a translated error."""
    from homeassistant.exceptions import ServiceValidationError

    freezer.move_to(datetime.datetime.combine(dt_util.now().date(), datetime.time(12), tzinfo=dt_util.get_default_time_zone()))
    await fixed_prices_entry.runtime_data.async_run_job("charge_if_needed", True, include_forecast=True)
    api = await _context_api(hass)
    tool = (await api.async_call_tool(
        llm.ToolInput(tool_name="battmind_cheapest_start", tool_args={"run_hours": 1.0, "within_hours": 24})
    )).data["batteries"][0]
    answer = await hass.services.async_call(
        DOMAIN, "cheapest_start", {"run_hours": 1.0, "within_hours": 24, "config_entry_id": fixed_prices_entry.entry_id},
        blocking=True, return_response=True)
    assert len(answer["batteries"]) == 1
    battery = answer["batteries"][0]
    assert battery["name"] == fixed_prices_entry.title
    assert battery["available"] is True and battery["start"] is not None
    assert dt_util.parse_datetime(battery["start"]) == dt_util.parse_datetime(tool["start"])
    assert battery["cost_for_1_kw"] == pytest.approx(0.10) == pytest.approx(tool["cost_for_1_kw"])
    assert battery == tool
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "cheapest_start", {"run_hours": 1.0, "config_entry_id": "not-an-entry"},
                                       blocking=True, return_response=True)
    assert err.value.translation_key in ("entry_not_loaded", "not_an_entry")


async def test_the_cheapest_start_action_refuses_an_impossible_date_and_no_battery(hass: HomeAssistant, loaded_entry: MockConfigEntry, conversation_trace) -> None:
    from homeassistant.exceptions import ServiceValidationError

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "cheapest_start", {"run_hours": 1.0, "latest_finish": "2027-02-30T10:00:00"},
                                       blocking=True, return_response=True)
    assert err.value.translation_key == "cheapest_start_latest_finish"
    # no battery loaded any more: the translated no-battery error
    await async_unload_and_join(hass, loaded_entry)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "cheapest_start", {"run_hours": 1.0}, blocking=True, return_response=True)
    assert err.value.translation_key == "cheapest_start_no_battery"


async def test_the_cheapest_start_action_names_every_battery_and_one_when_it_is_asked_for(hass: HomeAssistant, loaded_entry: MockConfigEntry, conversation_trace) -> None:
    """Two batteries: without config_entry_id the action answers for each, with it only for the named one; the values are the
    tool's, battery by battery."""
    from .conftest import MOCK_OPTIONS

    second = MockConfigEntry(
        domain=DOMAIN, title="BattMind (bmtest2)",
        data={CONF_ENTITY_PREFIX: "bmtest2", "legacy_prefix": None, "initial_settings": {}}, options=dict(MOCK_OPTIONS),
    )
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    try:
        api = await _context_api(hass)
        tool = (await api.async_call_tool(
            llm.ToolInput(tool_name="battmind_cheapest_start", tool_args={"run_hours": 1.0, "within_hours": 24})
        )).data["batteries"]
        answer = await hass.services.async_call(
            DOMAIN, "cheapest_start", {"run_hours": 1.0, "within_hours": 24}, blocking=True, return_response=True)
        by_name = {battery["name"]: battery for battery in answer["batteries"]}
        assert set(by_name) == {loaded_entry.title, second.title}
        assert by_name == {battery["name"]: battery for battery in tool}
        one = await hass.services.async_call(
            DOMAIN, "cheapest_start", {"run_hours": 1.0, "within_hours": 24, "config_entry_id": second.entry_id},
            blocking=True, return_response=True)
        assert len(one["batteries"]) == 1
        assert one["batteries"][0] == by_name[second.title]
    finally:
        await async_unload_and_join(hass, second)
