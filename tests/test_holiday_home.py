"""Holiday mode: the home again judgment (only tells), the periods kept for the highest setting, the restore that merges the
periods, and the storm buffer that is kept across a holiday."""
from __future__ import annotations

import datetime
import json
from collections.abc import Callable

import pytest
from homeassistant.util import dt as dt_util

from custom_components.battmind.const import build_config
from custom_components.battmind.engine import BattMindEngine
from custom_components.battmind.engine.holiday import (
    DB_KEY, WATCH_HOURS, clean_periods, clean_watch, merge_periods, open_watch, store_periods,
)
from custom_components.battmind.utils.codec import decode, encode

from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, snapshot, started_engine
from .test_holiday import _day, _read, _set_holiday

HOUR = datetime.timedelta(hours=1)
BUFFER_HOURS = 50  # what the coordinator keeps (const/base.py HISTORY_BUFFER_HOURS): never more than this reaches the engine
LEFT = _day(12)  # the holiday mode is turned on here in every scenario


def forecast_w(moment: datetime.datetime) -> float:
    """What the history of started_engine() forecasts: 600 W, 1500 W in the evening."""
    return 1500.0 if 17 <= moment.hour <= 21 else 600.0


def night_and_day_w(moment: datetime.datetime) -> float:
    """A house that uses little at night when somebody is home too."""
    return 150.0 if moment.hour < 7 or moment.hour == 23 else 1500.0 if 17 <= moment.hour <= 21 else 700.0


class House:
    """A house with the holiday mode on since LEFT: every hour end is judged with only BUFFER_HOURS of sensor history."""

    def __init__(self, use: Callable[[datetime.datetime], float | None], normal: Callable[[datetime.datetime], float] = forecast_w) -> None:
        self.use = use  # W of an hour, None: the consumption sensor is lost
        self.settings: dict = {"holiday_mode": True}
        self.hour = LEFT
        self.engine = started_engine(LEFT, 50)
        for hour, values in self.engine.power_values_db.items():
            for rows in values.values():
                rows[:] = [[stamp, normal(stamp)] for stamp, _ in rows]
        _set_holiday(self.engine, LEFT, True)

    def _snapshot(self, now: datetime.datetime):
        snap = snapshot(now, 50, self.settings)
        first = self.hour - BUFFER_HOURS * HOUR
        hours = [first + n * HOUR for n in range(BUFFER_HOURS + 1)]
        at = lambda moment: moment.replace(tzinfo=TZ).timestamp()  # noqa: E731
        snap.buffers = {
            "sensor.consumption": [(at(hour), self.use(hour)) for hour in hours],
            "sensor.battery_power": [(at(first), self.battery)],
        }
        return snap

    battery = 0.0  # W, positive: discharging

    def run(self, hours: int = 1, job: str = "record_holiday_hour") -> dict:
        """The next hour ends; returns the check after the last of them."""
        for _ in range(hours):
            result = self.engine.run_job(self._snapshot(self.hour.replace(minute=59)), getattr(self.engine, job), self.hour)
            assert result.error is None, result.error
            self.hour += HOUR
        return self.check()

    def check(self) -> dict:
        result = self.engine.run_job(self._snapshot(self.hour), self.engine.holiday_check)
        assert result.error is None, result.error
        return result.value

    def restart(self) -> None:
        """A new engine with the saved databases (as the store keeps them)."""
        saved = {name: json.loads(json.dumps(encode(self.engine._databases()[name]))) for name in ("power_values", "analysis")}
        self.engine = BattMindEngine(build_config(OPTIONS), "test", TEXTS)
        result = self.engine.run_job(self._snapshot(self.hour), self.engine.startup, {name: decode(raw) for name, raw in saved.items()})
        assert result.error is None, result.error

    def raised_after(self, hours: int) -> int | None:
        """Hours until the repair is raised, None when it is not within hours."""
        return next((n + 1 for n in range(hours) if self.run()["found"] is True), None)


def home_from(back: datetime.datetime, empty: float = 100.0, normal: Callable[[datetime.datetime], float] = forecast_w):
    return lambda moment: normal(moment) if moment >= back else empty


def test_home_after_five_days_is_raised_within_a_day_and_stays_with_the_same_time() -> None:
    """The buffers hold two days, so days at home would soon be all they hold: the judgment reads the stored hours."""
    back = LEFT + datetime.timedelta(days=5)
    house = House(home_from(back))
    assert house.run(5 * 24)["found"] is not True
    after = house.raised_after(26)
    assert after is not None and 18 <= after <= 24, after
    first = house.check()
    assert first["kind"] == "level" and first["changed"] == back.isoformat(timespec="minutes")
    assert first["since"] == LEFT.isoformat(timespec="minutes")
    assert first["level"] == pytest.approx(2400 / 18900, abs=0.01) and first["recent"] > 0.8 and first["up"] >= 18
    for days in (1, 2, 3, 4):
        house.run(int((back + datetime.timedelta(days=days) - house.hour) / HOUR) if days == 1 else 24)
        assert house.check() == first, days  # the same time and figures, so the repair is never written again


def test_a_family_that_is_out_at_work_all_day_is_home_too() -> None:
    back = LEFT + datetime.timedelta(days=3, hours=5)  # 17:00
    house = House(lambda moment: forecast_w(moment) if moment >= back and (moment.hour in (6, 7, 8) or moment.hour >= 16) else 100.0)
    house.run(3 * 24 + 5)
    assert house.raised_after(30) is not None
    assert house.check()["changed"] == back.isoformat(timespec="minutes")


def test_a_forgotten_switch_after_a_trip_of_24_hours() -> None:
    house = House(home_from(LEFT + HOUR * 24))
    assert house.run(24)["found"] is not True
    after = house.raised_after(26)
    assert after is not None and after <= 24, after
    first = house.check()
    assert first["changed"] == (LEFT + HOUR * 24).isoformat(timespec="minutes")
    for _ in range(4):
        assert house.run(24) == first  # four days later it is still there, unchanged


def test_a_switch_turned_on_while_still_at_home_does_not_raise_the_level() -> None:
    """Home for the first half day: the level is the lowest day, so those hours do not hide the return."""
    left, back = LEFT + 12 * HOUR, LEFT + 60 * HOUR
    house = House(lambda moment: 100.0 if left <= moment < back else forecast_w(moment))
    house.run(60)
    assert house.raised_after(26) is not None
    first = house.check()
    assert first["level"] == pytest.approx(2400 / 18900, abs=0.01)
    assert house.run(48) == first


EVENING = LEFT + datetime.timedelta(days=2, hours=5)  # 17:00


@pytest.mark.parametrize("event", [
    pytest.param(lambda m: 1500.0 if EVENING <= m < EVENING + 7 * HOUR else None, id="one evening"),
    pytest.param(lambda m: 1500.0 if EVENING <= m < EVENING + 7 * HOUR else 700.0 if EVENING + 13 * HOUR <= m < EVENING + 16 * HOUR else None,
                 id="a guest who stays the night"),
    pytest.param(lambda m: 11000.0 if EVENING <= m < EVENING + 6 * HOUR else None, id="one car charge"),
    pytest.param(lambda m: 2300.0 if EVENING <= m < EVENING + 14 * HOUR else None, id="one slow car charge"),
    pytest.param(lambda m: 9000.0 if EVENING <= m < EVENING + 3 * HOUR else None, id="a sauna"),
    pytest.param(lambda m: 120.0 + 300.0 if EVENING <= m < EVENING + 48 * HOUR else None, id="a cold spell of two days"),
    pytest.param(lambda m: 1500.0 if m >= LEFT + 24 * HOUR and 18 <= m.hour <= 22 else None, id="the same evenings every day"),
])
def test_an_empty_house_with_a_day_and_night_forecast_is_not_raised(event) -> None:
    """At night an empty house uses 120 W of the 150 W it uses with people in it: those hours say nothing."""
    house = House(lambda moment: event(moment) or 120.0, night_and_day_w)
    for _ in range(6 * 24):
        assert house.run()["found"] is not True, house.hour


def _raised(back_days: int = 2) -> House:
    house = House(home_from(LEFT + datetime.timedelta(days=back_days)))
    house.run((back_days + 1) * 24)
    assert house.check()["found"] is True
    return house


def test_a_lost_sensor_keeps_the_repair_also_when_the_battery_covers_the_house() -> None:
    """Without the consumption sensor only the battery's discharge is left, which looks like a low use of a whole day."""
    house = _raised()
    before = house.check()
    house.use = lambda moment: None
    house.battery = 100.0  # discharging 100 W: added to a consumption of 0 it would be a day at the holiday's level
    assert house.run(30) == before


def test_a_lost_sensor_during_the_holiday_is_not_its_level() -> None:
    lost = LEFT + 30 * HOUR
    house = House(lambda moment: None if lost <= moment < lost + 26 * HOUR else 200.0)
    house.battery = 20.0  # discharging, which BattMind adds to the consumption sensor
    house.run(72)
    assert house.check()["level"] == pytest.approx(220 * 24 / 18900, abs=0.01)  # 200 W and the discharge, never the 20 W alone


def test_extra_consumption_keeps_the_repair_and_is_never_judged() -> None:
    house = _raised()
    before, hours = house.check(), len(open_watch(house.engine.analysis_db[DB_KEY])["hours"])
    house.settings.update({
        "extra_consumption_kw": 2.0, "extra_consumption_start": house.hour, "extra_consumption_end": house.hour + 30 * HOUR,
    })
    house.use = lambda moment: 50.0
    assert house.run(30) == before
    assert len(open_watch(house.engine.analysis_db[DB_KEY])["hours"]) == hours  # none of them was stored


def test_a_use_that_is_really_low_again_for_a_day_clears_the_repair() -> None:
    house = _raised()
    house.use = lambda moment: 100.0
    assert house.run(12)["found"] is True  # half a day out of the house is not a day
    assert house.run(14)["found"] is False
    again = house.hour
    house.use = home_from(again)
    assert house.raised_after(26) is not None
    assert house.check()["changed"] == again.isoformat(timespec="minutes")  # a new return has its own time


def test_turning_the_switch_off_clears_the_repair_and_removes_the_stored_hours() -> None:
    house = _raised()
    house.settings["holiday_mode"] = False
    result = house.engine.run_job(house._snapshot(house.hour), house.engine.sync_holiday_mode, False)
    assert result.error is None and result.attributes["powerwall_action"]["holiday_check"]["found"] is False  # at once, not at the next hour
    assert house.engine.analysis_db[DB_KEY] == [{"start": LEFT, "end": house.hour}]
    _set_holiday(house.engine, house.hour, True)
    assert open_watch(house.engine.analysis_db[DB_KEY]) is None  # a new holiday starts from nothing


@pytest.mark.parametrize("at", [30, 60, 75], ids=["away", "home, not raised yet", "raised"])
def test_a_restart_in_the_middle_changes_nothing(at: int) -> None:
    house, other = House(home_from(LEFT + 48 * HOUR)), House(home_from(LEFT + 48 * HOUR))
    house.run(at)
    other.run(at)
    house.restart()
    assert house.check() == other.check()
    assert house.run(80 - at) == other.run(80 - at)
    assert house.check()["found"] is True


def test_a_house_whose_use_never_fell_is_raised_after_three_days() -> None:
    house = House(lambda moment: 0.85 * forecast_w(moment))
    assert house.run(66)["found"] is None  # cannot tell yet
    assert house.raised_after(8) is not None
    check = house.check()
    assert check["kind"] == "normal" and check["changed"] is None
    assert house.run(48) == {**check, "level": house.check()["level"]}


def test_guests_who_use_far_more_than_normal_are_home_too() -> None:
    house = House(lambda moment: 2.0 * forecast_w(moment))
    house.run(74)
    assert house.check()["found"] is True and house.check()["kind"] == "normal"
    away = House(home_from(LEFT + 48 * HOUR, normal=lambda moment: 2.0 * forecast_w(moment)))
    away.run(73)
    assert away.check()["found"] is True and away.check()["kind"] == "level"


def test_a_heated_house_between_low_and_normal_is_never_judged() -> None:
    house = House(lambda moment: 0.6 * forecast_w(moment))
    assert house.run(6 * 24)["found"] is None


def solar_w(moment: datetime.datetime) -> float:
    """A house whose battery charges from the sun: the use that is left is 0 W in the middle of the day."""
    return 0.0 if 10 <= moment.hour <= 15 else forecast_w(moment)


def test_hours_with_a_use_of_zero_are_measured() -> None:
    """0 W is what is left when the battery's charging is taken off the use: without those hours no day had enough of them."""
    back = LEFT + datetime.timedelta(days=3, hours=5)
    house = House(home_from(back, normal=solar_w), solar_w)
    house.use = lambda moment: solar_w(moment) if moment >= back or 10 <= moment.hour <= 15 else 100.0
    house.run(3 * 24 + 5)
    watch = open_watch(house.engine.analysis_db[DB_KEY])
    assert [LEFT + HOUR, 0.0, 0.0] in watch["hours"] and house.check()["found"] is False
    assert house.check()["level"] == pytest.approx(1800 / 15300, abs=0.01)  # an hour without an expected use has no weight
    assert house.raised_after(30) is not None
    assert house.check()["changed"] == back.isoformat(timespec="minutes")


def test_a_house_measured_at_zero_all_day_has_a_level_of_zero() -> None:
    back = LEFT + datetime.timedelta(days=2)
    house = House(home_from(back, empty=0.0))
    assert house.run(48)["level"] == 0.0 and house.check()["found"] is False
    assert house.raised_after(26) is not None
    house.restart()
    assert house.check()["found"] is True and house.check()["level"] == 0.0


def test_a_house_expected_to_use_nothing_is_not_judged() -> None:
    house = House(lambda moment: 100.0, lambda moment: 0.0)
    assert house.run(80)["found"] is None and house.check()["level"] is None


def test_a_lost_consumption_sensor_is_not_a_use_of_zero() -> None:
    """The battery stands still, so all that is left of a lost sensor is 0 W."""
    house = _raised()
    before, hours = house.check(), open_watch(house.engine.analysis_db[DB_KEY])["hours"]
    house.use = lambda moment: None
    assert house.run(50) == before
    assert open_watch(house.engine.analysis_db[DB_KEY])["hours"] == hours


@pytest.mark.parametrize("level", [0.4, 0.45, 0.5])
def test_a_house_that_uses_nearly_half_when_empty_is_raised_after_three_normal_days(level: float) -> None:
    """A normal day is 0.75 to 1 with its peaks cut off, and the bar of such a house is up to 0.8: near normal three days in a row
    is enough, with the first hour home as the time."""
    back = LEFT + datetime.timedelta(days=2, hours=5)
    house = House(lambda moment: (0.72 if moment >= back else level) * forecast_w(moment))
    assert house.run(2 * 24 + 5)["found"] is False
    after = house.raised_after(74)
    assert after is not None and after >= 66, after
    first = house.check()
    assert first["kind"] == "level" and first["changed"] == back.isoformat(timespec="minutes")
    assert first["level"] == pytest.approx(level, abs=0.01)
    assert house.run(60) == first  # three days near normal are no low days: it is not cleared again


def test_an_empty_house_with_two_high_days_is_not_raised_by_the_three_day_rule() -> None:
    house = House(lambda moment: (0.72 if LEFT + 48 * HOUR <= moment < LEFT + 96 * HOUR else 0.45) * forecast_w(moment))
    for _ in range(8 * 24):
        assert house.run()["found"] is not True, house.hour


def _heater(hours: list[tuple[int, int]]) -> Callable[[datetime.datetime], bool]:
    """A heater that runs for an hour twice a day, at the hours of that day."""
    return lambda moment: moment.hour in hours[moment.toordinal() % len(hours)]


HEATERS = {
    "every other day": [(7, 13), (8, 14)],
    "other hours each day": [(6, 13), (9, 16), (7, 14), (8, 15)],
    "far apart": [(5, 11), (10, 15), (7, 13)],
}


@pytest.mark.parametrize("heater", HEATERS)
@pytest.mark.parametrize("days", [2, 3, 5])
def test_a_heater_at_changing_hours_and_one_evening_is_not_a_return(heater: str, days: int) -> None:
    runs = _heater(HEATERS[heater])
    evening = LEFT + datetime.timedelta(days=days, hours=5)  # 17:00
    house = House(lambda moment: 1500.0 if evening <= moment < evening + 7 * HOUR else 700.0 if runs(moment) else 120.0, night_and_day_w)
    for _ in range((days + 3) * 24):
        assert house.run()["found"] is not True, house.hour


@pytest.mark.parametrize("heater", HEATERS)
@pytest.mark.parametrize("hour", [0, 5, 19])
def test_a_return_to_a_house_with_a_heater_at_changing_hours(heater: str, hour: int) -> None:
    runs = _heater(HEATERS[heater])
    back = LEFT + datetime.timedelta(days=5, hours=hour)
    house = House(lambda moment: night_and_day_w(moment) if moment >= back else 700.0 if runs(moment) else 120.0, night_and_day_w)
    assert house.run(5 * 24 + hour)["found"] is False
    assert house.raised_after(74) is not None
    changed = datetime.datetime.fromisoformat(house.check()["changed"])
    assert back <= changed <= back + 24 * HOUR


def test_a_cold_spell_in_an_empty_house_clears_the_repair_when_it_eases() -> None:
    """A heat pump in a hard frost looks like people. When the frost eases the house never comes back to its lowest day, but two
    clearly low days in a row tell that it is empty; days in between keep the repair as it is, so it does not flap."""
    frost, easier, back = LEFT + 48 * HOUR, LEFT + 96 * HOUR, LEFT + 245 * HOUR
    share = lambda moment: 1.0 if moment >= back else 0.12 if moment < frost else 0.85 if moment < easier else 0.3  # noqa: E731
    house = House(lambda moment: share(moment) * forecast_w(moment))
    answers = []
    for _ in range(275):
        found = house.run()["found"]
        if not answers or answers[-1][1] is not found:
            answers.append((house.hour, found, house.check()["changed"]))
    assert [found for _, found, _ in answers] == [None, False, True, False, True]
    assert answers[2][2] == frost.isoformat(timespec="minutes")
    assert easier + 40 * HOUR <= answers[3][0] <= easier + 48 * HOUR
    assert answers[4][2] == back.isoformat(timespec="minutes") and answers[4][0] <= back + 26 * HOUR  # the real return, its own time


def test_a_frost_that_comes_and_goes_does_not_flap() -> None:
    days = [0.12, 0.12, 0.85, 0.85, 0.3, 0.7, 0.3, 0.7, 0.45, 0.45, 0.3, 0.6]
    house = House(lambda moment: days[min((moment - LEFT).days, len(days) - 1)] * forecast_w(moment))
    found = []
    for _ in range(len(days) * 24):
        if (answer := house.run()["found"]) not in found[-1:]:
            found.append(answer)
    assert found == [None, False, True]  # never two low days in a row: it is raised once and stays


def test_a_new_installation_without_learned_use_is_not_judged() -> None:
    house = House(home_from(LEFT + 24 * HOUR))
    house.engine.power_values_db = {}
    house.engine._job_cache.clear()
    assert house.run(60)["found"] is None
    assert open_watch(house.engine.analysis_db[DB_KEY]) is None


def test_the_hour_end_stores_the_hour_and_publishes_the_check() -> None:
    """The real job: the hour is stored before the check is published, a retried hour replaces its own row, the stored hours are
    bounded, and the first hour, which the holiday covers only in part, is not stored."""
    house = House(lambda moment: 100.0 + moment.hour % 2 / 100)  # (a meter that moves: one that stands still is stuck)
    _set_holiday(house.engine, LEFT, False)
    _set_holiday(house.engine, LEFT + 20 * datetime.timedelta(minutes=1), True)
    house.run(2, job="hour_end")
    result = house.engine.run_job(house._snapshot(house.hour.replace(minute=59)), house.engine.hour_end, house.hour)
    result = house.engine.run_job(house._snapshot(house.hour.replace(minute=59)), house.engine.hour_end, house.hour)
    assert result.error is None, result.error
    watch = open_watch(house.engine.analysis_db[DB_KEY])
    assert watch["hours"] == [[LEFT + HOUR, 100.0, 600.0], [LEFT + 2 * HOUR, 100.0, 600.0]]
    assert "analysis" in result.db_saves
    assert result.attributes["powerwall_action"]["holiday_check"]["found"] is None
    house.run(WATCH_HOURS + 10)
    assert len(open_watch(house.engine.analysis_db[DB_KEY])["hours"]) == WATCH_HOURS


def test_a_judgment_that_fails_never_fails_the_hour(monkeypatch) -> None:
    monkeypatch.setattr("custom_components.battmind.engine.holiday.watch_hour", lambda *args: 1 / 0)
    house = House(lambda moment: 100.0)
    assert house.run(job="hour_end")["found"] is None


def test_a_malformed_watch_is_cleaned() -> None:
    assert open_watch("junk") is None and open_watch([{"start": LEFT, "end": None}]) is None
    watch = clean_watch({
        "hours": [[LEFT, 100.0, 600.0], [LEFT, "x", 600.0], [None, 1, 1], "junk", [LEFT + HOUR, float("nan"), 600.0]],
        "level": "low", "own": {3: 100.0, "4": 100.0, 30: 1.0}, "high": {3: [100.0, 0.2], 4: [1.0], 5: "x", "6": [1.0, 1.0], 7: [-1.0, 0.2]},
        "cleared": "today", "answer": True, "kind": "level", "changed": "yesterday",
    })
    assert watch["hours"] == [[LEFT, 100.0, 600.0]] and watch["level"] is None and watch["own"] == {3: 100.0}
    assert watch["high"] == {3: [100.0, 0.2]} and watch["cleared"] is None
    assert watch["answer"] is None  # an answer without its time or level is no answer


def test_a_period_is_kept_for_the_highest_setting_not_the_current_one() -> None:
    """With a setting of 3 days a 10 day old holiday is still kept: the periods follow the highest setting (HOLIDAY_KEEP_DAYS)."""
    engine = started_engine(_day(12, 30), 50)
    engine.config["database"]["power_values_db_data_to_save"] = 3
    old = (_day(2, days=-10), _day(6, days=-10))
    engine.analysis_db[DB_KEY] = store_periods([old])
    engine._job_cache.clear()
    _set_holiday(engine, _day(12, 30), False)  # the switch sync prunes the periods
    assert engine.analysis_db[DB_KEY] == store_periods([old])


def test_the_restore_keeps_the_periods_of_the_current_database() -> None:
    """Restoring an older backup during a holiday: the current period is merged in, the same period is kept once."""
    current = [(_day(1, days=-3), _day(5, days=-3)), (_day(12, days=-1), None)]
    restored = [(_day(8, days=-20), _day(9, days=-20)), (_day(1, days=-3), _day(5, days=-3))]
    assert merge_periods(current, restored, _day(0, days=-2)) == [
        (_day(8, days=-20), _day(9, days=-20)), (_day(1, days=-3), _day(5, days=-3)), (_day(12, days=-1), None),
    ]
    assert clean_periods(store_periods(merge_periods(current, restored))) == merge_periods(current, restored)


def test_only_the_current_database_gives_an_open_period() -> None:
    created = _day(10, days=-5)
    backup_open = [(_day(12, days=-9), None)]
    # it ended some time after the backup: the days since the backup are not known to be a holiday
    assert merge_periods([], backup_open, created) == [(_day(12, days=-9), created)]
    # a later holiday that is running now keeps its own start (not the earliest open start)
    assert merge_periods([(_day(8), None)], backup_open, created) == [(_day(12, days=-9), created), (_day(8), None)]
    # the same period: the current database knows its end, or that it is still on
    assert merge_periods([(_day(12, days=-9), _day(9, days=-3))], backup_open, created) == [(_day(12, days=-9), _day(9, days=-3))]
    assert merge_periods([(_day(12, days=-9), None)], backup_open, created) == [(_day(12, days=-9), None)]
    # without a usable time of the backup its end is not known: never an open period
    assert merge_periods([], backup_open, None) == [] == merge_periods([], backup_open, _day(12, days=-10))


def test_a_plan_run_syncs_a_switch_that_is_on_into_an_open_period() -> None:
    """The plan (charge_if_needed) syncs the periods like the hour end: a switch set on is an open period at once."""
    now = _day(12, 30)
    engine = started_engine(now, 50)
    snap = snapshot(now, 50, {"holiday_mode": True})
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert engine.analysis_db[DB_KEY] and engine.analysis_db[DB_KEY][-1]["end"] is None


def test_the_check_without_an_open_period_is_found_false() -> None:
    engine = started_engine(_day(12, 30), 50)
    assert _read(engine, _day(12, 30), engine.holiday_check)["found"] is False


class _FakeStorage:
    """The two calls of BattMindStorage the restore makes."""

    def __init__(self, hass, current) -> None:
        self.hass = hass
        self._current = current
        self.saved: dict = {}

    async def async_load_raw(self) -> dict:
        return {"analysis": self._current}

    async def async_save(self, name: str, encoded) -> None:
        self.saved[name] = encoded


async def _restored(hass, current, restored, created="2026-10-20T10:00:00+02:00"):
    """The analysis database async_restore_databases() saves."""
    from custom_components.battmind.management.backup import async_restore_databases

    storage = _FakeStorage(hass, current)
    assert await async_restore_databases(storage, {"created": created, "databases": {"analysis": restored}}) == ["analysis"]
    return storage.saved["analysis"]


async def test_a_restore_of_an_older_backup_keeps_the_current_periods(hass) -> None:
    """Restoring an older backup while the holiday runs: the current periods are merged into the restored database, with the
    hours the open one is judged on (never those of the backup)."""
    watch = clean_watch({"hours": [[_day(13), 100.0, 600.0]], "level": 0.2})
    current = encode({"holiday": store_periods([(_day(12, days=-1), None)], watch)})
    restored = encode({"days": {}, "holiday": store_periods([(_day(1, days=-30), _day(5, days=-30))])})
    data = decode(await _restored(hass, current, restored))
    assert data["holiday"] == store_periods([(_day(1, days=-30), _day(5, days=-30)), (_day(12, days=-1), None)], watch)
    assert data["days"] == {}


async def test_a_backup_taken_during_a_holiday_ends_it_when_the_backup_was_made(hass) -> None:
    """Restored weeks later, or in a new entry without a database: the days since the backup are normal days."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    start = datetime.datetime(2026, 10, 10, 12)
    backup = encode({"days": {}, "holiday": store_periods([(start, None)], clean_watch({"hours": [[_day(13), 100.0, 600.0]]}))})
    for current in (encode({"days": {}}), None):
        data = decode(await _restored(hass, current, backup, "2026-10-20T10:00:00+02:00"))
        assert data["holiday"] == [{"start": start, "end": datetime.datetime(2026, 10, 20, 10)}]
    for created in (None, "junk", 5):  # its end is not known: never an open period
        assert decode(await _restored(hass, None, backup, created))["holiday"] == []


@pytest.mark.parametrize("offset", ["-05:00", "+00:00", "+11:00"])
async def test_a_backup_from_another_time_zone_ends_the_holiday_at_its_own_clock_time(hass, offset: str) -> None:
    """The periods hold the clock where the backup was made, and so does its time: it is never converted to the zone of now."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    start = datetime.datetime(2026, 10, 10, 12)
    backup = encode({"holiday": store_periods([(start, None)])})
    data = decode(await _restored(hass, None, backup, f"2026-10-20T10:00:00{offset}"))
    assert data["holiday"] == [{"start": start, "end": datetime.datetime(2026, 10, 20, 10)}]
    # a clock that was wrong: never later than now
    before = dt_util.now().replace(tzinfo=None, microsecond=0)
    end = decode(await _restored(hass, None, backup, f"2099-01-01T10:00:00{offset}"))["holiday"][0]["end"]
    assert before <= end <= dt_util.now().replace(tzinfo=None)


async def test_a_restore_without_any_period_saves_the_backup_unchanged(hass) -> None:
    """An old backup and no current period: the data is saved exactly as the backup has it."""
    restored = encode({"days": {}})
    assert await _restored(hass, encode({"days": {}}), restored) is restored
    with_period = encode({"days": {}, "holiday": store_periods([(_day(1, days=-30), _day(5, days=-30))])})
    assert await _restored(hass, None, with_period) is with_period


async def test_damaged_data_never_stops_the_restore(hass, caplog) -> None:
    """decode() raises on both: a damaged backup is saved as it is, a damaged current database gives no periods."""
    damaged = {"holiday": [{"start": {"__dt__": "not a time"}, "end": None}]}
    running = encode({"holiday": store_periods([(_day(12, days=-1), None)])})
    assert await _restored(hass, running, damaged) is damaged
    assert "could not be merged" in caplog.text
    caplog.clear()
    backup = encode({"holiday": store_periods([(datetime.datetime(2026, 10, 10, 12), None)])})
    data = decode(await _restored(hass, damaged, backup))
    assert "could not be read" in caplog.text
    assert data["holiday"][0]["end"] is not None  # what was open in the backup is still closed


def test_the_storm_buffer_keeps_the_measured_days_before_a_long_holiday() -> None:
    """A holiday longer than the 30 day window has no measured days in it: the buffer is the last measured days before it,
    not the minimum of 20 %. Without the holiday the minimum is the answer (nothing was measured)."""
    from custom_components.battmind.engine.analysis.helpers import FORECAST_TYPES

    now = _day(12, 30)
    engine = started_engine(now, 50)
    days = {}
    for n in range(45, 55):  # ten measured days, all before the holiday: the relative error is 72 / 240 = 0.3
        days[(now.date() - datetime.timedelta(days=n)).isoformat()] = {"forecast": {"hours": 24, "use": 240.0, **{kind: [72.0, 0.0] for kind in FORECAST_TYPES}}}
    engine.analysis_db["days"] = days
    engine._job_cache.clear()
    assert _read(engine, now, engine.storm_buffer) == (0.2, "default")
    engine.analysis_db[DB_KEY] = store_periods([(_day(0, days=-40), None)])
    engine._job_cache.clear()
    buffer, source = _read(engine, now, engine.storm_buffer)
    assert source == "measured_before_holiday" and buffer == pytest.approx(0.3, abs=0.01)


def test_the_storm_buffer_survives_two_holidays_close_together() -> None:
    """Four normal days between two holidays: the last 30 days before the second one are mostly the first one's, which have no
    recorded forecast. The last 30 days with one are read, not the last 30 days."""
    from custom_components.battmind.engine.analysis.helpers import FORECAST_TYPES

    now = _day(12, 30)
    engine = started_engine(now, 50)
    measured = {"forecast": {"hours": 24, "use": 240.0, **{kind: [96.0, 0.0] for kind in FORECAST_TYPES}}}
    empty = {"forecast": {"hours": 0, "use": 0.0, **{kind: [0.0, 0.0] for kind in FORECAST_TYPES}}}
    for n in range(1, 90):
        normal = 34 <= n < 38 or n >= 70
        engine.analysis_db["days"][(DAY - datetime.timedelta(days=n)).isoformat()] = measured if normal else empty
    engine.analysis_db[DB_KEY] = store_periods([(_day(0, days=-69), _day(0, days=-37)), (_day(0, days=-33), None)])
    buffer, source = _read(engine, now, engine.storm_buffer)
    assert source == "measured_before_holiday" and buffer == pytest.approx(0.4, abs=0.01)
