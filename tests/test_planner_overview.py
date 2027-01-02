"""The overview of the plan (engine/planner/overview.py): the figures, the squares, the periods, the cars, the totals and why nothing is sold."""
from __future__ import annotations

import datetime

import pytest

from custom_components.battmind.engine import BattMindEngine

from .engine_helpers import DAY, TEXTS, TZ
from .planner_helpers import _only, planned, realistic_snapshot, sales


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
