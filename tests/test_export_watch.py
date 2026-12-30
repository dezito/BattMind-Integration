"""The rules of export_stop_not_working without Home Assistant: the watts, the time, and the reading of the automations."""
from __future__ import annotations

import datetime
from pathlib import Path

import pytest

from custom_components.battmind.management.automation_inputs import export_stop_measurements
from custom_components.battmind.management.export_watch import GRACE, ExportWatch, export_watts

STOP = "binary_sensor.battmind_export_stop"
METER = "sensor.grid_power"
T0 = datetime.datetime(2026, 12, 30, 12, 0, tzinfo=datetime.UTC)


def test_the_export_is_read_like_the_blueprint_reads_it() -> None:
    assert export_watts("500", "W", "positive") == 500
    assert export_watts("500", None, "positive") == 500  # no unit: watts, as the blueprint
    assert export_watts("0.5", "kW", "positive") == 500
    assert export_watts("0.0005", "MW", "positive") == 500
    assert export_watts("500", "W", "negative") == -500
    assert export_watts("-500", "W", "positive") == -500


def test_a_state_that_is_not_a_finite_number_gives_no_export() -> None:
    for value in ("unavailable", "unknown", "", "abc", "nan", "inf"):
        assert export_watts(value, "W", "positive") is None


M = datetime.timedelta(minutes=1)


def test_the_repair_is_raised_only_after_the_grace_of_continuous_export() -> None:
    watch = ExportWatch()
    assert watch.judge(T0, True, 500, 50) is None  # the time starts now
    assert watch.judge(T0 + GRACE - datetime.timedelta(seconds=1), True, 500, 50) is None
    assert watch.judge(T0 + GRACE, True, 500, 50) is True


def test_the_repair_is_deleted_only_after_the_grace_at_or_below_the_limit_with_the_stop_on() -> None:
    watch = ExportWatch()
    assert watch.judge(T0, True, 500, 50) is None
    assert watch.judge(T0 + GRACE, True, 500, 50) is True
    assert watch.judge(T0 + 20 * M, True, 50, 50) is None  # at the limit: not yet, the stop may be working for a moment
    assert watch.judge(T0 + 20 * M + GRACE, True, 50, 50) is False
    assert watch.judge(T0 + 20 * M + GRACE + M, True, 50, 50) is False  # still at the limit: the answer stands


def test_a_stop_that_is_off_is_no_conclusion_for_the_repair() -> None:
    watch = ExportWatch()
    watch.judge(T0, True, 500, 50)
    assert watch.judge(T0 + GRACE, False, 500, 50) is None  # not "it works": no conclusion
    assert watch.judge(T0 + GRACE, False, 10, 50) is None


def test_a_short_stop_off_at_a_price_period_change_keeps_the_timing() -> None:
    """15-minute prices: the stop goes off for seconds at the period end, and the export stays above the limit."""
    watch = ExportWatch()
    assert watch.judge(T0, True, 500, 50) is None
    assert watch.judge(T0 + GRACE - M, False, 500, 50) is None  # the period ends: the stop is off for seconds
    assert watch.judge(T0 + GRACE - M + datetime.timedelta(seconds=5), True, 500, 50) is None
    assert watch.judge(T0 + GRACE, True, 500, 50) is True  # the 15 minutes were not restarted


def test_an_hourly_price_with_a_short_off_each_hour_still_raises_after_the_grace() -> None:
    """Hourly prices: the stop is off for seconds at each full hour; the export above the limit raises after GRACE, not an hour."""
    watch = ExportWatch()
    assert watch.judge(T0, True, 500, 50) is None
    assert watch.judge(T0 + 10 * M, False, 500, 50) is None
    assert watch.judge(T0 + 10 * M + datetime.timedelta(seconds=20), True, 500, 50) is None
    assert watch.judge(T0 + GRACE, True, 500, 50) is True


def test_a_longer_stop_off_starts_the_timings_again() -> None:
    watch = ExportWatch()
    watch.judge(T0, True, 500, 50)
    assert watch.judge(T0 + 5 * M, False, 500, 50) is None
    assert watch.judge(T0 + 20 * M, True, 500, 50) is None  # off for 15 minutes: the blueprint has restored, timing restarts
    assert watch.judge(T0 + 20 * M + GRACE, True, 500, 50) is True


def test_an_unknown_export_or_stop_keeps_the_timing() -> None:
    watch = ExportWatch()
    watch.judge(T0, True, 500, 50)
    assert watch.judge(T0 + 5 * M, True, None, 50) is None  # the export unknown: a gap that starts
    assert watch.judge(T0 + 6 * M, True, 500, 50) is None  # back after 1 minute: a short gap keeps the timing
    assert watch.judge(T0 + GRACE, True, 500, 50) is True


def _write(path: Path, text: str) -> str:
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_the_export_stop_measurements_come_from_the_blueprint_automations(tmp_path: Path) -> None:
    path = _write(tmp_path / "automations.yaml", f"""- id: a1
  use_blueprint:
    path: battmind/export_stop.yaml
    input:
      export_stop: {STOP}
      export_power: {METER}
      export_limit: 80
      export_sign: negative
- id: a2
  use_blueprint:
    path: battmind/export_stop.yaml
    input:
      export_stop: {STOP}
      export_power: ""
- id: a3
  use_blueprint:
    path: battmind/export_stop.yaml
    input:
      export_stop: binary_sensor.other_export_stop
      export_power: sensor.other_power
- id: a4
  use_blueprint:
    path: battmind/export_stop.yaml
    input:
      export_stop: {STOP}
      export_power: sensor.bad_limit
      export_limit: "many"
""")
    assert export_stop_measurements(path, STOP) == [{"power": METER, "limit": 80.0, "sign": "negative"}]


def test_no_measurement_is_known_from_a_missing_or_unreadable_file(tmp_path: Path) -> None:
    assert export_stop_measurements(str(tmp_path / "missing.yaml"), STOP) == []
    assert export_stop_measurements(_write(tmp_path / "empty.yaml", ""), STOP) == []
    assert export_stop_measurements(_write(tmp_path / "map.yaml", "id: a1\n"), STOP) is None
    assert export_stop_measurements(_write(tmp_path / "bad.yaml", "- id: [unclosed\n"), STOP) is None
    assert export_stop_measurements(_write(tmp_path / "none.yaml", "[]\n"), STOP) == []


HOURS = datetime.timedelta(hours=2)


@pytest.mark.parametrize("gap", [
    pytest.param(dict(stop_on=False, export_w=500), id="stop-off"),
    pytest.param(dict(stop_on=False, export_w=None), id="stop-unavailable-meter-lost"),
    pytest.param(dict(stop_on=True, export_w=None), id="stop-on-export-unknown"),
])
def test_a_long_gap_of_any_kind_restarts_both_timings(gap: dict) -> None:
    """Each kind of gap: after it, the raise needs GRACE again from the return, never the time before the gap."""
    watch = ExportWatch()
    assert watch.judge(T0, True, 500, 50) is None
    assert watch.judge(T0 + 5 * M, gap["stop_on"], gap["export_w"], 50) is None
    back = T0 + 5 * M + HOURS
    assert watch.judge(back, True, 500, 50) is None  # not at once after hours
    assert watch.judge(back + GRACE - M, True, 500, 50) is None
    assert watch.judge(back + GRACE, True, 500, 50) is True


@pytest.mark.parametrize("gap", [
    pytest.param(dict(stop_on=False, export_w=500), id="stop-off"),
    pytest.param(dict(stop_on=True, export_w=None), id="export-unknown"),
])
def test_a_long_gap_restarts_the_clear_timing_too(gap: dict) -> None:
    watch = ExportWatch()
    assert watch.judge(T0, True, 50, 50) is None
    assert watch.judge(T0 + 5 * M, gap["stop_on"], gap["export_w"], 50) is None
    back = T0 + 5 * M + HOURS
    assert watch.judge(back, True, 50, 50) is None  # the clear answer comes GRACE after the return, not at once
    assert watch.judge(back + GRACE, True, 50, 50) is False


def test_a_gap_of_a_few_minutes_keeps_both_timings() -> None:
    watch = ExportWatch()
    assert watch.judge(T0, True, 500, 50) is None
    assert watch.judge(T0 + 13 * M, False, None, 50) is None  # a gap of 2 minutes, just before the grace ends
    assert watch.judge(T0 + GRACE, True, 500, 50) is True  # from T0 on: the gap was short


def test_a_quiet_sun_is_no_proof_that_the_stop_works() -> None:
    """At or below the limit with the stop on, the stop is proven only while the sun could give more than the limit."""
    watch = ExportWatch()
    assert watch.judge(T0, True, 40, 50, solar_w=0.0) is None
    assert watch.judge(T0 + GRACE, True, 40, 50, solar_w=0.0) is None  # night: nothing deleted
    assert watch.judge(T0 + GRACE + M, True, 40, 50, solar_w=2000.0) is None  # the sun is up: the clear timing starts now
    assert watch.judge(T0 + 2 * GRACE + M, True, 40, 50, solar_w=2000.0) is False


def test_without_a_solar_reading_the_clear_answer_works_as_before() -> None:
    watch = ExportWatch()
    assert watch.judge(T0, True, 40, 50) is None
    assert watch.judge(T0 + GRACE, True, 40, 50) is False
