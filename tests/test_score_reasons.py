"""Why a day lost most (engine/analysis/reasons.py): each hour's loss, what happened in the hour, and the work done over the
next day."""

from __future__ import annotations

import datetime
import json
import re

import pytest
import yaml
from homeassistant.helpers.template import Template

from custom_components.battmind.const import build_config, default_options
from custom_components.battmind.management.dashboard_build import render_dashboard
from custom_components.battmind.engine.analysis import reasons
from custom_components.battmind.engine.analysis.helpers import SCORE_VERSION, day_score, hindsight_costs

from .test_analysis import _buffers, _level
from .test_engine import DAY, snapshot
from .test_hindsight_score import FILL, ONE, _engine, _hours
from .test_plan_check import _hour_end as _plan_hour_end

@pytest.fixture(autouse=True)
def _few_battery_levels(monkeypatch) -> None:
    """The reasons run the score's calculation once per hour: 80 battery level steps (0.1 kWh, which the kWh of these days
    are whole numbers of) keep that short. With much coarser steps the best plan comes out worse than the day itself, and
    the tests would pass on a day without a loss."""
    for name in ("SCORE_STEPS_MIN", "SCORE_STEPS_MAX"):
        monkeypatch.setattr(f"custom_components.battmind.engine.analysis.helpers.{name}", 80)


ARGS = {"max_charge": 3.0, "max_discharge": 3.0, "wear": 0.0, "min_profit_per_kwh": 0.0, "min_total_profit": 0.0,
        "min_sell_kwh": 0.0, "reserve": None, "charge_curve": [], "discharge_curve": [], "fallback": 1.0,
        "level_min": 5.0, "level_max": 100.0}
# the battery covers the house from 3 to 18, but not in hour 18 (the dearest) and uses it later, in the cheaper hour 19
PRICE = lambda hour: 1.0 if hour in (0, 1, 2) else 4.0 if hour == 18 else 3.0 if hour < 19 else 2.0  # noqa: E731
HELD_AT_18 = {**dict.fromkeys(range(3, 18), 0.5), 19: 0.5}


def _scored(hours: list[dict], start: float = 1.0, end: float = 1.0) -> tuple[dict, dict]:
    """day_score() of the hours (a 10 kWh battery between 1 and 9, no losses) and what it was calculated from."""
    hours = [{"at": index, **hour} if "at" not in hour else hour for index, hour in enumerate(hours)]
    details: dict = {}
    score, why = day_score(hours, start, end, 1.0, 9.0, [start, end], 3.0, 3.0, ONE, ONE, 0.0, details=details)
    assert why is None
    # the day held back 0.5 kWh at 4.0 and used it at 2.0: it lost 1.0 against the best plan
    assert score["actual"] - score["optimal_raw"] == pytest.approx(1.0, abs=0.1), score
    return score, details


def _start(engine, key: str, score: dict, details: dict, actions: dict, start_levels: dict) -> dict:
    """reasons_start() as a job of the engine (it reads the settings of the snapshot): the stored work afterwards."""
    now = datetime.datetime.combine(DAY, datetime.time(23, 59))
    result = engine.run_job(snapshot(now, 50.0), engine.reasons_start, key, score, details, actions, start_levels)
    assert result.error is None
    return engine.analysis_db["why_work"]


def _finished(work: dict) -> dict:
    assert reasons.run_hours(work, 100) is True
    return work


def test_the_first_move_of_the_best_plan_is_reported_and_changes_nothing() -> None:
    rows = [{"load": 0.5, "buy": 1.0, "sell": 0.0}] + [{"load": 1.5, "buy": 3.0, "sell": 0.0}] * 2
    arguments = (rows, 1.0, [1.0], 1.0, 9.0, 3.0, 3.0, ONE, ONE, 0.0)
    moves: list = []
    assert hindsight_costs(*arguments, first_rows=1, first_moves=moves) == hindsight_costs(*arguments)
    assert moves == [pytest.approx(3.0, abs=0.05)]  # charged in the cheap hour for the two dear ones
    moves = []
    hindsight_costs((rows[1:]), 4.0, [1.0], 1.0, 9.0, 3.0, 3.0, ONE, ONE, 0.0, first_rows=1, first_moves=moves)
    assert moves == [pytest.approx(-1.5, abs=0.05)]  # covers the house


@pytest.mark.parametrize("parts", [1, 4], ids=["hours", "quarters"])
def test_the_losses_of_the_hours_add_up_to_what_the_day_lost(parts: int) -> None:
    hours = [
        {**row, "at": index, "hours": 1.0 / parts, **{key: row[key] / parts for key in ("use", "charge", "discharge")}}
        for index, row in enumerate(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18)) for _part in range(parts)
    ]
    score, details = _scored(hours)
    work = _finished(reasons.build_work(details, score, {}, ARGS, 0.10))
    losses = dict(reasons.hour_losses(work))
    assert len(losses) == 24
    assert sum(losses.values()) == pytest.approx(score["actual"] - score["optimal_raw"], abs=0.05)
    assert max(losses, key=losses.get) == 18 and losses[18] == pytest.approx(1.0, abs=0.1)
    assert all(abs(loss) < 0.10 for hour, loss in losses.items() if hour != 18), losses  # no noise that could be a reason


def test_the_hour_the_battery_was_held_in_is_named() -> None:
    score, details = _scored(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18))
    work = reasons.build_work(details, score, {18: {"force_solar_only_charging": 2100, "discharge_allowed": 1500}}, ARGS, 0.10, {18: 60.0})
    assert reasons.reasons_of(_finished(work)) == [{"r": "held", "h": 18}]


def test_an_hour_that_lost_less_than_the_least_is_no_reason() -> None:
    score, details = _scored(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18))
    work = reasons.build_work(details, score, {18: {"force_solar_only_charging": 3600}}, ARGS, 100.0, {18: 60.0})
    assert reasons.reasons_of(_finished(work)) == []


def test_at_most_two_reasons_the_dearest_first(monkeypatch) -> None:
    monkeypatch.setattr(reasons, "hour_losses", lambda work: [(3, 0.2), (7, 0.9), (9, 0.05), (11, 0.5), (13, 0.4)])
    monkeypatch.setattr(reasons, "hour_reason", lambda work, hour, failed=None: None if hour == 7 else "held")
    assert reasons.reasons_of({"min_loss": 0.10}) == [{"r": "held", "h": 11}, {"r": "held", "h": 13}]


def test_an_hour_without_a_plan_costs_only_its_own_reasons(monkeypatch) -> None:
    score, details = _scored(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18))
    work = reasons.build_work(details, score, {18: {"force_solar_only_charging": 3600}}, ARGS, 0.10, {18: 50.0})
    run = reasons.hindsight_costs
    monkeypatch.setattr(reasons, "hindsight_costs", lambda rows, *args, **kwargs: [None] if rows[0]["at"] == 22 else run(rows, *args, **kwargs))
    assert reasons.run_hours(work, 100) is True
    losses = dict(reasons.hour_losses(work))
    assert 21 not in losses and 22 not in losses and len(losses) == 22  # the two hours that need that figure
    assert reasons.reasons_of(work) == [{"r": "held", "h": 18}]


@pytest.mark.parametrize(
    ("level", "reason"),
    [(50.0, [{"r": "held", "h": 18}]), (6.0, []), (None, [])],
    ids=["charged", "empty", "unknown"],
)
def test_the_measured_level_decides_whether_a_battery_could_be_held(level: float | None, reason: list) -> None:
    score, details = _scored(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18))
    work = reasons.build_work(details, score, {18: {"force_solar_only_charging": 3600}}, ARGS, 0.10, {18: level})
    assert reasons.reasons_of(_finished(work)) == reason


@pytest.mark.parametrize(("ends", "empty_full"), [(60.0, (False, False)), (99.0, (False, True))], ids=["room_left", "ended_full"])
def test_a_battery_that_ended_the_hour_full_had_no_room_for_more(monkeypatch, ends: float, empty_full: tuple) -> None:
    score, details = _scored(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18))
    work = _finished(reasons.build_work(details, score, {18: {"discharge_allowed": 3600}}, ARGS, 0.10, {18: 60.0, 19: ends}))
    seen: dict = {}
    monkeypatch.setattr(reasons, "classify", lambda hour, *args: seen.update(hour))
    reasons.hour_reason(work, 18)
    assert (seen["empty"], seen["full"]) == empty_full


def test_the_plan_checks_verdicts_of_the_day_are_given_to_the_reasons(monkeypatch) -> None:
    """Only what the plan check judged as not followed, and only hours of the day itself."""
    engine = _engine()
    score, key = _with_work(engine)
    other = (DAY - datetime.timedelta(days=1)).isoformat()
    engine.analysis_db["plan_check"].update({
        f"{key}T18": {"a": "grid_charging", "ok": False}, f"{key}T19": {"a": "force_discharge", "ok": True},
        f"{key}T20": {"a": "grid_charging", "ok": None, "skip": "limit"}, f"{other}T07": {"a": "grid_charging", "ok": False},
    })
    given: dict = {}
    monkeypatch.setattr(reasons, "reasons_of", lambda work, failed=None: given.update(failed) or [])
    for hour in range(24):
        _hour_end(engine, datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(hour, 59)))
    assert given == {18: "grid_charging"} and score["why"] == []


HOUR = {"charge": 0.0, "given": 0.0, "load": 0.8, "sold": 0.0, "surplus": False, "empty": False, "full": False, "no_grid": False}


@pytest.mark.parametrize(
    ("hour", "best", "seconds", "reason"),
    [
        # the best plan used the battery more, and BattMind held it for a part of the hour
        ({"given": 0.9}, -2.1, {"discharge_allowed": 1500, "force_solar_only_charging": 2100}, "held"),
        ({}, -0.8, {"battery_stopped": 3600}, "held"),
        ({}, -0.8, {"discharge_allowed": 3000, "force_solar_only_charging": 300}, None),  # held too briefly to say so
        ({}, -0.1, {"force_solar_only_charging": 3600}, None),  # the best plan hardly used it either
        # the best plan charged from the grid
        ({"charge": 0.07}, 2.1, {"discharge_allowed": 3300, "grid_charging": 300}, "no_charge"),
        ({"charge": 0.07}, 2.1, {"discharge_allowed": 1800, "grid_charging": 300}, None),  # half the hour is not known
        ({"charge": 2.9}, 3.3, {"grid_charging": 3000, "discharge_allowed": 600}, None),  # charged as asked, only less
        ({"charge": 0.05, "failed": "grid_charging"}, 2.1, {"grid_charging": 3600}, "not_followed"),
        # without the plan check's verdict (a full battery, a part of an hour ...) nothing says it did not follow
        ({"charge": 0.05}, 2.1, {"grid_charging": 3600}, None),
        ({"charge": 0.05, "failed": "force_discharge"}, 2.1, {"grid_charging": 3600}, None),
        ({"charge": 0.0, "load": -1.0, "surplus": True}, 0.9, {"discharge_allowed": 3600}, None),  # the sun, not the grid
        ({"surplus": True}, 0.9, {"discharge_allowed": 3600}, None),  # a surplus in a part of the hour only
        ({"full": True}, 2.1, {"discharge_allowed": 3600}, None),  # a full battery can't be charged
        ({"no_grid": True}, 2.1, {"discharge_allowed": 3600}, None),  # grid charging is not one of the battery's actions
        ({"empty": True}, -0.8, {"battery_stopped": 3600}, None),  # an empty battery is not held
        # the battery gave more than the best plan, which kept it for later
        ({"given": 0.8}, 0.0, {"discharge_allowed": 3600}, "used_early"),
        ({"given": 2.5, "sold": 1.7}, -0.8, {"force_discharge": 3600}, "sold_early"),
        # asked to sell, and it did not
        ({"given": 0.8, "failed": "force_discharge"}, -2.8, {"force_discharge": 3600}, "not_followed"),
        ({"given": 0.8}, -2.8, {"force_discharge": 3600}, None),
        # close to the best, an automation test, and nothing known about the actions
        ({"given": 0.8}, -0.85, {"discharge_allowed": 3600}, None),
        ({}, -2.0, {"force_solar_only_charging": 1800, "test": 600}, None),
        ({}, 2.0, {}, None),
    ],
)
def test_what_happened_in_an_hour(hour: dict, best: float, seconds: dict, reason: str | None) -> None:
    values = {**HOUR, **hour}
    assert reasons.classify(values, best, seconds, values.pop("failed", None)) == reason


# the work over the next day --------------------------------------------------------------------------------------------


def _with_work(engine, date: datetime.date = DAY) -> tuple[dict, str]:
    """An engine whose day `date` has a score and the work for its reasons."""
    score, details = _scored(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18))
    key = date.isoformat()
    engine.analysis_db["days"][key] = {"final": True, "score": score}
    engine.analysis_db["why_work"][key] = reasons.build_work(details, score, {18: {"force_solar_only_charging": 3600}}, ARGS, 0.10, {18: 60.0})
    return score, key


def _hour_end(engine, now: datetime.datetime):
    result = engine.run_job(snapshot(now, 50.0), engine.reasons_hour_end, now)
    assert result.error is None


def test_the_reasons_are_calculated_a_little_every_hour_of_the_next_day() -> None:
    engine = _engine()
    score, key = _with_work(engine)
    done = []
    for hour in range(24):
        _hour_end(engine, datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(hour, 59)))
        work = engine.analysis_db["why_work"].get(key)
        done.append(24 if work is None else len(work["done"]))
        if work is not None:
            engine.analysis_db["why_work"][key] = json.loads(json.dumps(work))  # as after a restart
    assert max(after - before for before, after in zip([0, *done], done)) <= 2
    assert done[-1] == 24 and key not in engine.analysis_db["why_work"]
    assert score["why"] == [{"r": "held", "h": 18}]


def test_nothing_is_calculated_in_the_hour_the_day_was_scored() -> None:
    engine = _engine()
    _score_, key = _with_work(engine)
    _hour_end(engine, datetime.datetime.combine(DAY, datetime.time(23, 59)))
    assert engine.analysis_db["why_work"][key]["done"] == {}


@pytest.mark.parametrize("change", ["rescored", "no_score", "too_late"])
def test_work_for_a_score_that_changed_or_is_too_old_is_dropped(change: str) -> None:
    engine = _engine()
    score, key = _with_work(engine)
    days_later = 2 if change == "too_late" else 1
    if change == "rescored":
        engine.analysis_db["days"][key]["score"] = {**score, "actual": score["actual"] + 1.0}
    if change == "no_score":
        engine.analysis_db["days"][key] = {"final": True, "no_score": "gap"}
    _hour_end(engine, datetime.datetime.combine(DAY + datetime.timedelta(days=days_later), datetime.time(0, 59)))
    assert key not in engine.analysis_db["why_work"]
    assert "why" not in engine.analysis_db["days"][key].get("score", {})


def test_the_work_is_kept_with_the_analysis_database() -> None:
    engine = _engine()
    _score_, key = _with_work(engine)
    saved = json.loads(json.dumps(engine.analysis_db["why_work"]))
    engine.load_analysis_db({"why_work": saved})
    assert engine.analysis_db["why_work"] == saved
    engine.load_analysis_db({})  # an older backup
    assert engine.analysis_db["why_work"] == {}


def test_the_actions_of_a_recorded_hour_are_stored_with_it_and_counted_once() -> None:
    """Through the real hour end: the seconds are taken before the hour is recorded (hour 23 closes the day in the same job),
    and the plan check judges the same seconds."""
    engine = _engine()
    engine.config["cron_interval"] = 60  # a call of the plan check counts at most two planning intervals
    buffers = _buffers()
    for hour in range(3):
        snap = snapshot(datetime.datetime.combine(DAY, datetime.time(hour, 59)), _level(hour))
        snap.buffers = buffers
        assert engine.run_job(snap, engine.charge_if_needed, False).error is None  # publishes the action
        assert _plan_hour_end(engine, hour, buffers).error is None
    rows = [engine.analysis_db["hours"][f"{DAY.isoformat()}T{hour:02d}"] for hour in (1, 2)]
    assert all(3540 <= sum(row["actions"].values()) <= 3600 for row in rows), [row.get("actions") for row in rows]
    assert not engine._plan_tally["hours"].keys() - {f"{DAY.isoformat()}T03"}  # taken once: nothing left of the closed hours


@pytest.mark.parametrize("curves", [False, True], ids=["round_trip_loss", "efficiency_curves"])
def test_closing_a_day_starts_work_that_gives_the_days_own_figure(monkeypatch, curves: bool) -> None:
    """The run of the whole day from the stored work must be exactly the score's best plan: the limits, the reserve, the
    losses and the curves are the ones the day was scored with."""
    engine = _engine()
    engine.config["solar"]["powerwall_charge_discharge_loss"] = 0.14
    if curves:
        engine.config["solar"]["battery_charging_efficiency_curve"] = {"500": 88, "3000": 95}
        engine.config["solar"]["battery_discharging_efficiency_curve"] = {"250": 75, "1500": 90}
    # fewer discharge hours than HELD_AT_18: with the losses of the curves the day still adds up
    hours = _hours(price=PRICE, charge={0: 3.0, 1: 3.0, 2: 3.0}, discharge={**dict.fromkeys(range(3, 13), 0.5), 19: 0.5})
    key = DAY.isoformat()
    for index, hour in enumerate(hours):
        engine.analysis_db["hours"][f"{key}T{index:02d}"] = {
            "home": hour["use"], "ignored": 0.0, "use": hour["use"], "solar": 0.0, "charge": hour["charge"],
            "discharge": hour["discharge"], "soc": 5.0, "buy": hour["buy"], "sell": 0.5, "pred": {}, "sv": SCORE_VERSION,
            "actions": {"force_solar_only_charging" if index == 18 else "discharge_allowed": 3600},
        }
    engine.analysis_db["days"][(DAY - datetime.timedelta(days=1)).isoformat()] = {"final": True, "soc_end": 5.0, "soc_exact": True}
    monkeypatch.setattr(engine, "_hour_keys", lambda *args: {f"{key}T{index:02d}" for index in range(24)})
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59)), 5.0), engine._analysis_day, DAY, True)
    assert result.error is None
    day = engine.analysis_db["days"][key]
    assert day.get("score"), day.get("no_score")
    work = engine.analysis_db["why_work"][key]
    assert work["actions"]["18"] == {"force_solar_only_charging": 3600} and len(work["starts"]) == 24
    assert (work["actual"], work["optimal_raw"]) == (day["score"]["actual"], day["score"]["optimal_raw"])
    assert bool(work["args"]["discharge_curve"]) is curves and work["args"]["fallback"] < 1.0
    assert work["start_levels"]["5"] == 5.0
    assert reasons.run_hours(work, 1) is False
    assert round(work["done"]["0"][0], 3) == day["score"]["optimal_raw"]


@pytest.mark.parametrize(("unsupported", "no_grid"), [([], False), (["grid_charging"], True)], ids=["supported", "unsupported"])
def test_the_work_knows_whether_the_battery_can_charge_from_the_grid(unsupported: list, no_grid: bool) -> None:
    engine = _engine()
    engine.config["home"]["unsupported_actions"] = unsupported  # where the option of the setup is
    score, details = _scored(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18))
    work = _start(engine, DAY.isoformat(), score, details, {18: {"discharge_allowed": 3600}}, {18: 60.0})
    assert work[DAY.isoformat()]["args"]["no_grid"] is no_grid


def test_a_day_at_100_percent_or_without_a_percent_starts_no_work() -> None:
    engine = _engine()
    _score_, details = _scored(_hours(price=PRICE, charge=FILL, discharge=HELD_AT_18))
    actions = {18: {"discharge_allowed": 3600}}
    for score in ({"actual": 8.0, "no_battery": 18.0, "optimal": 8.0, "optimal_neutral": 10.0, "noise": 0.1},
                  {"actual": 9.0, "no_battery": 10.05, "optimal": 8.9, "optimal_neutral": 10.0, "noise": 0.3}):
        full = {**score, "optimal_raw": score["optimal"], "v": SCORE_VERSION}
        assert _start(engine, "2026-10-20", full, details, actions, {}) == {}
    # the same call with a day that did lose starts the work: the two above were not left out for another reason
    lost = {"actual": 9.0, "no_battery": 18.0, "optimal": 8.0, "optimal_raw": 8.0, "optimal_neutral": 10.0, "noise": 0.1, "v": SCORE_VERSION}
    assert list(_start(engine, "2026-10-20", lost, details, actions, {})) == ["2026-10-20"]


# the dashboard card ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["da", "de", "en", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
async def test_the_score_card_shows_the_reason_column_in_every_language(hass, language: str) -> None:
    config = build_config({**default_options(), "language": language})
    dashboard = yaml.safe_load(render_dashboard(config, "mine"))
    cards = [card for view in dashboard["views"] for part in view["sections"] for card in part["cards"]]
    (card,) = [card["content"] for card in cards if "a.score_missing" in card.get("content", "")]
    row = {"saved": 1.0, "possible": 2.0}
    hass.states.async_set("sensor.mine_analysis", "0", {"score_30": 0.5, "score_days": 4, "score_missing": {}, "scores": [
        {**row, "date": "2026-10-19", "score": None},
        {**row, "date": "2026-10-20", "score": 0.5, "why": [{"r": "held", "h": 7}, {"r": "no_charge", "h": 13}, {"r": "new", "h": 1}]},
        {**row, "date": "2026-10-21", "score": 0.94, "why": [{"r": "sold_early", "h": 19}]},
        {**row, "date": "2026-10-22", "score": 1.0, "perfect": True},
        {**row, "date": "2026-10-23", "score": 0.82},
    ]})
    shown = Template(card, hass).async_render(parse_result=False)
    assert "@@" not in shown and "{hour}" not in shown, shown
    lines = {line.split("|")[1].strip(): [cell.strip() for cell in line.split("|")[1:-1]] for line in shown.splitlines()
             if re.match(r"\| \d\d/\d\d \|", line)}
    assert len(lines) == 5 and all(len(cells) == 5 for cells in lines.values()), shown
    # the rows follow each other without an empty line, or the table breaks
    assert re.search(r"\|:---\|---:\|---:\|---:\|:---\|\n(\| \d\d/\d\d \|[^\n]*\|(\n|$)){5}", shown), shown
    reason = {date: cells[4] for date, cells in lines.items()}
    assert reason["19/10"] == "–" and reason["23/10"] == "–"
    first, second = reason["20/10"].split("<br>")
    assert first.startswith("⏸") and "07" in first and second.startswith("🔌") and "13" in second
    near, sold = reason["21/10"].split("<br>")
    assert near.startswith("✅") and sold.startswith("💰") and "19" in sold
    assert reason["22/10"].startswith("✅") and "<br>" not in reason["22/10"] and reason["22/10"] != near


# what is published -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("actual", "perfect", "shown"),
    [
        (8.0, True, None),  # 100 %: no reason
        (8.5, False, 1),  # 94 %: at most one
        (10.0, False, 2),  # 75 %: at most two
    ],
)
def test_a_score_is_published_with_as_many_reasons_as_its_percent_allows(actual: float, perfect: bool, shown: int | None) -> None:
    engine = _engine()
    why = [{"r": "held", "h": 17}, {"r": "no_charge", "h": 13}]
    day = (DAY - datetime.timedelta(days=1)).isoformat()
    engine.analysis_db["days"][day] = {"final": True, "score": {
        "actual": actual, "no_battery": 18.0, "optimal": 8.0, "optimal_neutral": 10.0, "why": why, "v": SCORE_VERSION}}
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(0, 5)), 50.0), engine.publish_analysis)
    row = next(row for row in result.attributes["analysis"]["scores"] if row["date"] == day)
    assert row.get("perfect", False) is perfect
    assert row.get("why") == (None if shown is None else why[:shown])
