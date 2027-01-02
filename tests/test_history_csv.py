"""The history as CSV without Home Assistant: how the files are written and read (utils/history_csv.py), and what the engine does
with imported hours (engine/history/imported.py). The files, services and buttons are in test_history_files.py."""
from __future__ import annotations

import csv
import datetime
import io
import json
import math
import re
from copy import deepcopy
from pathlib import Path

import pytest

from custom_components.battmind.const import CHARGING_HISTORY_COMBINE_AFTER, LANGUAGES
from custom_components.battmind.engine.analysis.publishing import _self_use_days
from custom_components.battmind.engine.history.imported import DB_KEY, merge_hours, unknown_figures
from custom_components.battmind.utils import history_csv
from custom_components.battmind.utils.history_csv import DAY_COLUMNS, HOUR_COLUMNS, TEXT_KEY, parse_history, read_names, write_history

from .test_charging_history_correct import entry
from .engine_helpers import DAY, TEXTS, TZ, plan, snapshot, started_engine

ROOT = Path(__file__).parents[1]
NOW = datetime.datetime.combine(DAY, datetime.time(12, 30))
AUTUMN_2 = datetime.datetime(2026, 10, 25, 2)  # comes twice in Copenhagen
SPRING_2 = datetime.datetime(2026, 3, 29, 2)  # does not exist


def _flat(language: str) -> dict[str, str]:
    texts: dict[str, str] = {}

    def flatten(data: dict, prefix: str = "") -> None:
        for key, value in data.items():
            if isinstance(value, dict):
                flatten(value, f"{prefix}{key}.")
            else:
                texts[f"{prefix}{key}"] = value

    flatten(json.loads((ROOT / "custom_components/battmind/texts" / f"{language}.json").read_text(encoding="utf-8")))
    return texts


ALL_TEXTS = {language: _flat(language) for language in LANGUAGES}
NAMES = read_names(ALL_TEXTS.values())


def read(text: str | bytes, now: datetime.datetime = NOW, currency=("kr", "DKK"), battery: float = 20.0):
    names = {name.casefold() for name in currency}
    money = history_csv.Currency(currency[0], lambda given: given.casefold() in names)
    return parse_history(text if isinstance(text, bytes) else text.encode(), NAMES, now, TZ, money, battery)


def table(content: bytes, separator: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), delimiter=separator))


def problems(text: str, **kwargs) -> list[tuple[str, int | None, str | None]]:
    return [(problem.code, problem.line, problem.column) for problem in read(text, **kwargs).problems]


def one(line: str, header: str = "start,charged_kwh,discharged_kwh", **kwargs) -> list[tuple[str, int | None, str | None]]:
    return problems(f"{header}\n{line}\n", **kwargs)


# --- the names ----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_column_has_a_name_that_can_be_read_back(language: str) -> None:
    texts = ALL_TEXTS[language]
    for part, columns in (("hours", HOUR_COLUMNS), ("days", DAY_COLUMNS)):
        names = [texts[f"{TEXT_KEY}.{part}.{column.key}"] for column in columns]
        assert len(set(names)) == len(names)
        # the unit follows in parentheses, and a name with the separator would be quoted
        assert not [name for name in names if re.search(r"[();]", name)]
    header = [history_csv.header_name(column, texts, "hours", "kr") for column in HOUR_COLUMNS]
    assert [key for key, _ in history_csv._header(header, NAMES)] == [column.key for column in HOUR_COLUMNS]


def test_a_name_means_the_same_column_in_every_language() -> None:
    meanings: dict[str, set[str]] = {}
    for texts in ALL_TEXTS.values():
        for column in HOUR_COLUMNS:
            meanings.setdefault(texts[f"{TEXT_KEY}.hours.{column.key}"].casefold(), set()).add(column.key)
    assert not {name: keys for name, keys in meanings.items() if len(keys) > 1}


# --- writing ------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("language", "separator", "number"),
    [("en", ",", "1234.500"), ("da", ";", "1234,500"), ("de", ";", "1234,500"), ("uk", ";", "1234,500")],
)
def test_the_format_follows_the_language(language: str, separator: str, number: str) -> None:
    rows = [{"start": datetime.datetime(2026, 9, 1, 5), "utc_offset": "UTC+02:00", "period": "hour", "charged_kwh": 1234.5, "discharged_kwh": 0.0}]
    content = write_history("hours", rows, ALL_TEXTS[language], language)
    assert content.startswith(b"\xef\xbb\xbf")
    assert content.count(b"\r\n") == 2 and content.replace(b"\r\n", b"").count(b"\n") == 0
    header, row = table(content, separator)
    assert len(header) == len(row) == len(HOUR_COLUMNS)
    assert row[:4] == ["2026-09-01 05:00", "UTC+02:00", ALL_TEXTS[language][f"{TEXT_KEY}.period.hour"], number]
    values = dict(zip((column.key for column in HOUR_COLUMNS), row))
    assert values["discharged_kwh"] == "0" + number[4] + "000"  # a real 0
    assert values["savings"] == values["buy_price"] == ""  # not known


def test_what_is_not_a_number_is_empty() -> None:
    for value in (None, math.nan, math.inf, -math.inf, "x", True):
        assert history_csv.number_text(value, "kwh", ",") == ""
    assert history_csv.number_text(-0.0001, "kwh", ",") == "0,000"  # no "-0"
    assert history_csv.number_text(-1.25, "money", ",") == "-1,250"  # a number is not text: no ' in front


@pytest.mark.parametrize("text", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"])
def test_text_is_never_a_formula(text: str) -> None:
    content = write_history("hours", [{"start": NOW, "rules": text}], ALL_TEXTS["en"], "en")
    assert dict(zip((column.key for column in HOUR_COLUMNS), table(content, ",")[1]))["rules"] == f"'{text}"
    assert history_csv._plain_text(f"'{text}") == text
    assert history_csv._plain_text("'quoted'") == "'quoted'"


def test_the_utc_offset_is_text_and_names_both_hours_that_come_twice() -> None:
    offset = lambda when: history_csv.offset_text(history_csv.utc_offsets(when, TZ))  # noqa: E731
    assert offset(datetime.datetime(2026, 7, 1, 5)) == "UTC+02:00"
    assert offset(datetime.datetime(2026, 12, 1, 5)) == "UTC+01:00"
    assert offset(AUTUMN_2) == "UTC+02:00/+01:00"
    assert history_csv.utc_offsets(SPRING_2, TZ) == ()
    assert history_csv.offset_text([datetime.timedelta(hours=-3, minutes=-30)]) == "UTC-03:30"


# --- reading ------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.parametrize("bom", ["", "\ufeff"])
@pytest.mark.parametrize(("separator", "decimal"), [(",", "."), (";", ","), (";", ".")])
def test_a_file_is_read_in_every_format(ending: str, bom: str, separator: str, decimal: str) -> None:
    lines = [separator.join(cells) for cells in (("start", "charged_kwh", "discharged_kwh"), ("2026-09-01 05:00", f"1{decimal}5", "0"))]
    parsed = read((bom + ending.join(lines) + ending).encode())
    assert not parsed.problems
    [(when, row)] = parsed.rows
    assert when == datetime.datetime(2026, 9, 1, 5) and row["charged"]["kWh"] == 1.5 and row["discharged"]["kWh"] == 0.0
    # what the file does not have is unknown, never 0
    assert unknown_figures(row) == {"charge_cost", "source", "home", "use", "solar"}


def test_what_can_be_read_in_two_ways_is_an_error() -> None:
    assert one('2026-09-01 05:00,"1,234",0') == [("number_two_ways", 2, "charged_kwh")]
    assert one("2026-09-01 05:00;1.234;0", "start;charged_kwh;discharged_kwh") == [("number_two_ways", 2, "charged_kwh")]
    assert one("2026-09-01 05:00;0.234;0", "start;charged_kwh;discharged_kwh") == []  # (not a thousand)
    assert one("05-09-2026 05:00,1,0") == [("time_order", 2, "start")]
    # a date in the file that proves the day is first settles it, and one that has the month first does too
    header = "start,charged_kwh,discharged_kwh\n"
    parsed = read(f"{header}05-09-2026 05:00,1,0\n13-09-2026 05:00,1,0\n")
    assert [when.date().isoformat() for when, _ in parsed.rows] == ["2026-09-05", "2026-09-13"]
    assert problems(f"{header}05-09-2026 05:00,1,0\n09-13-2026 05:00,1,0\n") == [("time_order", 2, "start"), ("time_order", 3, "start")]
    assert [when.date().isoformat() for when, _ in read(f"{header}05.09.2026 05:00,1,0\n").rows] == ["2026-09-05"]


def test_a_decimal_comma_in_a_file_separated_by_commas_never_moves_the_values() -> None:
    assert one("2026-09-01 05:00,1,5,0") == [("cells", 2, None)]


@pytest.mark.parametrize(
    ("line", "code", "column"),
    [
        ("2026-09-01 05:15,1,0", "time_minutes", "start"),
        ("2026-10-22 13:00,1,0", "future", "start"),
        ("2026-09-31 05:00,1,0", "time", "start"),
        ("09/01/2026 05:00,1,0", "time", "start"),
        ("2026-09-01T05:00:00Z,1,0", "time", "start"),
        ("2026-03-29 02:00,1,0", "time_gap", "start"),
        ("2026-09-01 05:00,-1,0", "negative", "charged_kwh"),
        ("2026-09-01 05:00,1500,0", "too_big_kwh", "charged_kwh"),
        ("2026-09-01 05:00,1.5E+03,0", "number", "charged_kwh"),
        ("2026-09-01 05:00,nan,0", "number", "charged_kwh"),
        ("2026-09-01 05:00,1 kWh,0", "number", "charged_kwh"),
        ("2026-09-01 05:00,1 234,0", "number", "charged_kwh"),
        ("2026-09-01 05:00,1,", "missing", "discharged_kwh"),
        (",1,0", "missing", "start"),
    ],
)
def test_a_wrong_row_is_named(line: str, code: str, column: str) -> None:
    assert one(line) == [(code, 2, column)]


@pytest.mark.parametrize(
    ("columns", "values", "code"),
    [
        ("charged_grid_kwh,charged_solar_kwh", "1,2", "split"),
        ("charged_solar_kwh", "3", "split"),
        ("charge_cost,charge_price", "4,1", "money"),
        ("discharge_cost", "1", "money"),
        ("savings", "1", "money"),
        ("charge_price", "150000", "too_big"),
        ("buy_price", "150000", "too_big"),
        ("period", "week", "period"),
        ("rule_keys", "my_rule", "rule"),
        ("utc_offset", "UTC+01:00", "offset_wrong"),
        ("utc_offset", "Copenhagen", "offset"),
        ("home_kwh", "650", "too_big_kwh"),
    ],
)
def test_figures_that_do_not_fit_are_an_error(columns: str, values: str, code: str) -> None:
    assert [problem[0] for problem in one(f"2026-09-01 05:00,2,0,{values}", f"start,charged_kwh,discharged_kwh,{columns}")] == [code]


def test_a_cost_can_be_an_amount_or_a_price() -> None:
    header = "start,charged_kwh,discharged_kwh,charge_cost,charge_price\n"
    parsed = read(f"{header}2026-09-01 05:00,2,0,3,\n2026-09-01 06:00,2,0,,1.5\n2026-09-01 07:00,2,0,3,1.5\n2026-09-01 08:00,2,0,,\n")
    assert not parsed.problems
    assert [(row["charged"]["cost"], row["charged"]["price"]) for _, row in parsed.rows] == [(3.0, 1.5), (3.0, 1.5), (3.0, 1.5), (None, None)]


def test_rounded_figures_as_battmind_stores_them_are_read_back() -> None:
    """Less than half a Wh is 0 kWh with a real amount, and a meter corrected for the battery can be a little below 0."""
    header = "start,charged_kwh,discharged_kwh,discharge_cost,savings,home_kwh,solar_kwh"
    assert one("2026-09-01 05:00,1,0,0.002,-0.001,-0.02,-0.005", header) == []
    assert one("2026-09-01 05:00,1,0,0,0,-5,0", header) == [("negative", 2, "home_kwh")]


@pytest.mark.parametrize("text", ["UTC+02:00", "+02:00", "'+02:00", "utc +02:00", "+0200", ""])
def test_the_utc_offset_can_be_written_in_these_ways(text: str) -> None:
    assert one(f"2026-09-01 05:00,{text},1,0", "start,utc_offset,charged_kwh,discharged_kwh") == []


def test_the_hour_that_comes_twice_needs_its_offset() -> None:
    header, now = "start,utc_offset,charged_kwh,discharged_kwh\n", datetime.datetime(2026, 11, 1, 12)
    assert problems(f"{header}2026-10-25 02:00,,1,0\n", now=now) == [("offset_missing", 2, "utc_offset")]
    assert problems("start,charged_kwh,discharged_kwh\n2026-10-25 02:00,1,0\n", now=now) == [("offset_missing", 2, "utc_offset")]
    both = f"{header}2026-10-25 02:00,UTC+02:00,1,0\n2026-10-25 02:00,+01:00,2,0\n"
    parsed = read(both, now=now)
    assert not parsed.problems and [row["charged"]["kWh"] for _, row in parsed.rows] == [1.0, 2.0]
    assert problems(f"{both}2026-10-25 02:00,UTC+01:00,1,0\n", now=now) == [("duplicate", 4, "start")]
    # as BattMind writes it: one row for both, and then no other
    assert problems(f"{header}2026-10-25 02:00,UTC+02:00/+01:00,1,0\n", now=now) == []
    assert problems(f"{both}2026-10-25 02:00,UTC+02:00/+01:00,1,0\n", now=now) == [("duplicate", 4, "start")]
    assert problems(f"{header}2026-10-24 02:00,UTC+02:00/+01:00,1,0\n", now=now) == [("offset", 2, "utc_offset")]
    # a day is the same day with any offset
    assert problems("start,period,charged_kwh,discharged_kwh\n2026-10-25 02:00,day,1,0\n", now=now) == []


def test_the_same_hour_twice_is_an_error_with_the_other_line() -> None:
    parsed = read("start,charged_kwh,discharged_kwh\n2026-09-01 05:00,1,0\n\n2026-09-01 05:00,1,0\n")
    [problem] = parsed.problems
    assert (problem.code, problem.line, problem.values) == ("duplicate", 4, {"other": 2})


def test_problems_of_the_whole_file() -> None:
    assert problems("") == problems("\n;;\n") == problems('""\n') == [("empty_file", None, None)]
    assert problems("start,charged_kwh,discharged_kwh\n") == [("no_rows", None, None)]
    [missing] = read("start,charged_kwh\n2026-09-01 05:00,1\n").problems
    assert missing.code == "missing_columns" and missing.values == {"columns": "discharged_kwh"}
    assert problems("start,start,charged_kwh,discharged_kwh\nx,x,1,0\n") == [("duplicate_column", 1, "start")]
    assert [problem.code for problem in read("æ".encode("cp1252")).problems] == ["encoding"]
    assert [problem.code for problem in read("start".encode("utf-16")).problems] == ["encoding"]
    assert problems('start,charged_kwh,discharged_kwh\n"2026-09-01 05:00,1,0\n') == [("quotes", 2, None)]


def test_a_quote_closed_on_a_later_line_does_not_hide_the_lines_between() -> None:
    header = "start,charged_kwh,discharged_kwh,note\n"
    for date in ("2026-09-01", "01.09.2026"):
        assert problems(f'{header}{date} 02:00,1,0,"home\n{date} 03:00,2,0,x\n{date} 04:00,3,0,y"\n') == [("quotes", 2, None)]
    assert problems(f'{header}2026-09-01 02:00,1,0,"two\nlines"\n2026-09-01 03:00,2,0,x\n') == []


@pytest.mark.parametrize(("unit", "wrong"), [("kWh", False), ("Wh", True), ("MWh", True)])
def test_the_unit_in_the_header_is_checked(unit: str, wrong: bool) -> None:
    found = problems(f"start,Charged ({unit}),Discharged (kWh)\n2026-09-01 05:00,1,0\n")
    assert found == ([("unit", 1, f"Charged {unit}")] if wrong else [])


def test_another_currency_is_an_error_and_not_converted() -> None:
    header = "start,charged_kwh,discharged_kwh,Charging cost ({})\n2026-09-01 05:00,1,0,2\n"
    assert problems(header.format("kr")) == problems(header.format("DKK")) == []
    assert [problem[0] for problem in problems(header.format("€"))] == ["unit"]


def test_unknown_columns_are_named_and_not_read() -> None:
    parsed = read("start,charged_kwh,discharged_kwh,Note\n2026-09-01 05:00,1,0,=HYPERLINK(1)\n")
    assert not parsed.problems and parsed.ignored == ["Note"]


def test_too_many_rows_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history_csv, "MAX_ROWS", 2)
    lines = "".join(f"2026-09-01 0{hour}:00,1,0\n" for hour in range(3))
    assert problems(f"start,charged_kwh,discharged_kwh\n{lines}") == [("too_many_rows", None, None)]


# --- the engine ---------------------------------------------------------------------------------------------------------------


def job(engine, method, *args, now: datetime.datetime = NOW, **kwargs):
    result = engine.run_job(snapshot(now, 50.0), method, *args, **kwargs)
    assert result.error is None, result.error
    return result


def history(days: int = 40, end: datetime.date = DAY) -> dict[datetime.datetime, dict]:
    """Four hours a day before end: more than are kept hourly."""
    found = {}
    for back in range(1, days + 1):
        day = end - datetime.timedelta(days=back)
        for hour, charged, discharged in ((2, 1.234, 0.0), (3, 2.345, 0.0), (18, 0.0, 1.111), (19, 0.0, 0.777)):
            row = entry(charged, discharged, {"cheapest_hour_fill_planner": True} if charged else {"discharging": True})
            row["energy_summary"].update(use_kwh=0.5, cost_without_solar_battery=0.75)
            row["discharged"]["savings"] = 0.123 if discharged else 0.0
            found[datetime.datetime.combine(day, datetime.time(hour))] = row
    return found


def engine_with(own: dict | None = None, now: datetime.datetime = NOW):
    engine = started_engine(now, 50.0)
    engine.charging_history_db = deepcopy(own or {})
    if own:
        job(engine, engine.save_charging_history, now=now)
        job(engine, engine.charging_history_combine_and_set, now=now)
    return engine


def shown(engine, now: datetime.datetime = NOW) -> str:
    return job(engine, engine.charging_history_combine_and_set, now=now).attributes["charging_history"]["history"]


def export(engine, language: str = "da", now: datetime.datetime = NOW) -> bytes:
    return write_history("hours", job(engine, engine.history_csv_rows, now=now).value["hours"], ALL_TEXTS[language], language)


def import_file(engine, content: bytes | str, write: bool = True, now: datetime.datetime = NOW, currency=("kr", "DKK")) -> dict:
    parsed = read(content, now=now, currency=currency)
    assert not parsed.problems, parsed.problems[:3]
    return job(engine, engine.import_history, now=now, rows=parsed.rows, write=write).value


def totals(engine) -> dict[str, float]:
    return {key: round(value, 6) for key, value in engine.charging_history_total.items()}


def test_the_hours_file_adds_up_to_the_table_of_the_dashboard() -> None:
    engine = engine_with(history())
    rows = job(engine, engine.history_csv_rows).value["hours"]
    assert sum(row["period"] == "hour" for row in rows) == CHARGING_HISTORY_COMBINE_AFTER < len(rows)
    assert [row["start"] for row in rows] == sorted(row["start"] for row in rows)
    kwh = {key: sum(row[key] for row in rows) for key in ("charged_kwh", "discharged_kwh")}
    assert {key: pytest.approx(value) for key, value in kwh.items()} == {key: totals(engine)[key] for key in kwh}
    # the total of the money and of a month, as shown
    text = shown(engine)
    assert f"{sum(row['savings'] for row in rows):.2f}kr" in text
    month = [row for row in rows if row["start"].month == 9]
    charged, discharged, cost = (sum(row[key] for row in month) for key in ("charged_kwh", "discharged_kwh", "charge_cost"))
    assert f"| {charged:.1f} | -{discharged:.1f} | {charged - discharged:.1f} | {cost:.2f}" in text


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_file_read_back_gives_the_same_table(language: str) -> None:
    """Also when BattMind is in another language than the file (the currency is the same)."""
    first = engine_with(history())
    second = engine_with()
    currency = (ALL_TEXTS[language]["ui.common.valuta"],)
    outcome = import_file(second, export(first, language), currency=currency)
    assert outcome["added"] == len(first.charging_history_db) and not outcome["skipped"] and not outcome["unknown"]
    assert second.charging_history_db == {}
    assert totals(second) == totals(first)
    assert shown(second) == shown(first)
    assert export(second) == export(first)


def test_importing_twice_adds_nothing() -> None:
    first, second = engine_with(history()), engine_with()
    content = export(first)
    added = import_file(second, content)["added"]
    before = deepcopy(second.analysis_db[DB_KEY])
    outcome = import_file(second, content)
    assert outcome["added"] == 0 and outcome["skipped"] == {"exists": added}
    assert second.analysis_db[DB_KEY] == before


def test_a_check_writes_nothing() -> None:
    engine = engine_with(history(5))
    before, table_before = deepcopy(engine.analysis_db), shown(engine)
    result = job(engine, engine.import_history, rows=read("start,charged_kwh,discharged_kwh\n2026-09-01 05:00,1,0\n").rows, write=False)
    assert result.value["added"] == 1
    assert engine.analysis_db == before and not result.db_saves and shown(engine) == table_before


def test_only_whole_days_without_a_history_are_added() -> None:
    engine = engine_with(history(3))
    own = deepcopy(engine.charging_history_db)
    outcome = import_file(engine, "\n".join((
        "start,charged_kwh,discharged_kwh",
        "2026-10-20 05:00,1,0",  # another hour of a recorded day: which hours are missing can't be told
        "2026-10-20 02:00,9,0",
        "2026-10-22 05:00,1,0",  # today
        "2025-08-01 05:00,1,0",  # older than the history is kept
        "2026-10-01 05:00,0,0",  # nothing happened
        "2026-10-01 06:00,1,0",
    )))
    assert outcome["added"] == 1 and outcome["skipped"] == {"exists": 2, "today": 1, "too_old": 1, "idle": 1}
    assert engine.charging_history_db == own
    assert list(engine.imported_history()) == [datetime.datetime(2026, 10, 1, 6)]


def test_an_import_does_not_change_the_battery_price_the_loss_the_analysis_or_the_plan() -> None:
    """Point 7 of the design: everything that decides reads charging_history_db, and the imported hours are not in it."""
    def state(engine) -> dict:
        result = plan(engine, NOW, 50.0)
        attributes = {
            entity: {key: value for key, value in values.items() if key not in ("history", "updated", "valid_until", "calculated")}
            for entity, values in result.attributes.items()
        }
        job(engine, engine.current_battery_level_expenses)
        expenses = deepcopy(engine.battery_expenses)
        published = job(engine, engine.publish_analysis)
        return {
            "own": deepcopy(engine.charging_history_db), "expenses": expenses, "loss": engine.effective_round_trip_loss(),
            "charge_hours": deepcopy(engine.charge_hours), "states": result.states, "attributes": attributes,
            "analysis": {key: value for key, value in engine.analysis_db.items() if key != DB_KEY},
            "published": (published.states, published.attributes),
        }

    own = {when: row for when, row in history(5).items() if when.date() != DAY - datetime.timedelta(days=2)}
    without, imported = engine_with(own), engine_with(own)
    # an hour the day before yesterday, cheap enough and big enough to matter, and a lot before the recorded history
    lines = "".join(f"2026-10-{day:02d} 0{hour}:00,9,0,0.9\n" for day in (*range(1, 17), 20) for hour in range(8))
    assert import_file(imported, f"start,charged_kwh,discharged_kwh,charge_cost\n{lines}")["added"] == 17 * 8
    assert state(imported) == state(without)

    # the same hours among the recorded ones do change it: the comparison above can see it
    wrong = engine_with(own)
    wrong.charging_history_db.update({when: row for when, row in imported.imported_history().items()})
    assert state(wrong)["expenses"] != state(without)["expenses"]


def test_imported_hours_do_not_change_which_recorded_hours_are_combined() -> None:
    own = history(30)
    without, imported = engine_with(own), engine_with(own)
    header = "start,charged_kwh,discharged_kwh\n"
    import_file(imported, header + "".join(f"2026-09-{day:02d} 0{hour}:00,1,0\n" for day in range(1, 20) for hour in range(8)))
    shown(without), shown(imported)
    assert imported.charging_history_db == without.charging_history_db


def test_unknown_is_never_0() -> None:
    engine = engine_with()
    outcome = import_file(engine, "\n".join((
        "start,charged_kwh,discharged_kwh,charge_cost,discharge_cost,savings",
        "2026-10-01 05:00,2,0,3,,",
        "2026-10-01 06:00,2,0,,,",
        "2026-10-01 18:00,0,1,,,",
    )))
    assert outcome["unknown"] == {"source": 2, "charge_cost": 1, "discharge_cost": 1, "savings": 1}
    text = shown(engine)
    # the first row lacks only the cost without solar and battery
    assert "–" in text and TEXTS[f"{TEXT_KEY}.unknown_money"].format(count=3) in text
    assert "(1.50)" in text and "(0.75)" not in text  # the average is of the 2 kWh with a known cost, not of all 4
    rows = job(engine, engine.history_csv_rows).value["hours"]
    assert [row["charge_cost"] for row in rows] == [3.0, None, 0.0]
    assert rows[2]["savings"] is None and rows[0]["home_kwh"] is None and rows[0]["charged_solar_kwh"] is None
    second = engine_with()
    import_file(second, export(engine))
    assert shown(second) == text


def test_a_day_with_an_hour_without_a_cost_has_no_cost_when_it_is_combined() -> None:
    engine = engine_with()
    lines = [f"2026-09-{day:02d} {hour:02d}:00,1,0,{'' if day == 2 and hour == 5 else 2}" for day in range(1, 11) for hour in range(10)]
    import_file(engine, "\n".join(("start,charged_kwh,discharged_kwh,charge_cost", *lines)))
    rows = {row["start"].date().isoformat(): row for row in job(engine, engine.history_csv_rows).value["hours"] if row["period"] == "day"}
    assert rows["2026-09-01"]["charge_cost"] == pytest.approx(20.0)
    assert rows["2026-09-02"]["charge_cost"] is None and rows["2026-09-02"]["charge_price"] is None
    assert rows["2026-09-02"]["charged_kwh"] == pytest.approx(10.0)  # the energy is known
    # and it stays like that the next times
    before = deepcopy(engine.imported_history())
    shown(engine), shown(engine)
    assert engine.imported_history() == before


def test_the_hour_that_comes_twice_is_exported_as_both_and_read_back() -> None:
    now = datetime.datetime(2026, 10, 28, 12)
    engine = engine_with({AUTUMN_2: entry(1.5, 0.5), AUTUMN_2 + datetime.timedelta(hours=1): entry(1.0, 0.5)}, now=now)
    cells = table(export(engine, now=now), ";")
    assert [row[:2] for row in cells[1:]] == [["2026-10-25 02:00", "UTC+02:00/+01:00"], ["2026-10-25 03:00", "UTC+01:00"]]
    second = engine_with(now=now)
    assert import_file(second, export(engine, now=now), now=now)["added"] == 2
    assert export(second, now=now) == export(engine, now=now)


def test_the_two_hours_with_the_same_local_time_are_added_up() -> None:
    now = datetime.datetime(2026, 10, 28, 12)
    engine = engine_with(now=now)
    outcome = import_file(engine, "\n".join((
        "start,utc_offset,charged_kwh,discharged_kwh,charge_cost,buy_price",
        "2026-10-25 02:00,UTC+02:00,1,0,1,1",
        "2026-10-25 02:00,UTC+01:00,3,0,5,2",
    )), now=now)
    assert outcome["added"] == 2
    [(when, row)] = engine.imported_history().items()
    assert when == AUTUMN_2 and row["charged"]["kWh"] == 4.0 and row["charged"]["cost"] == 6.0 and row["charged"]["price"] == 1.5
    assert row["prices"]["buy_price"] == 1.5
    unknown = deepcopy(row)
    unknown["charged"]["cost"] = None
    assert merge_hours(row, unknown)["charged"]["cost"] is None


def test_the_days_file_is_the_daily_economy_of_the_analysis() -> None:
    engine = engine_with(history(5))
    day = {
        "home": 10.0, "solar": 5.0, "charged": 3.0, "discharged": 2.0, "hours": 24, "price_sum": 48.0, "price_hours": 24,
        "soc_start": 40.0, "soc_end": 60.0, "money": {"n": 24, "of": 24, "bare": 20.0, "solar_only": 12.0, "actual": 9.0},
    }
    engine.analysis_db["days"] = {
        "2026-10-18": {**day, "self_use": {"saved": 1.25, "cost": 10.5, "actual": 9.25, "ahead": 0.0, "value": 1.0}},
        "2026-10-19": {**day, "no_self_use": "gap", "money": {}},
        "2026-10-21": {**day, "self_use": {"saved": -0.5, "cost": 9.0, "actual": 9.5, "ahead": 0.0, "value": 1.0}},
        "2026-10-22": dict(day),  # today
    }
    rows = job(engine, engine.history_csv_rows).value["days"]
    assert [row["date"].isoformat() for row in rows] == ["2026-10-18", "2026-10-19", "2026-10-20", "2026-10-21"]
    compared, _ = _self_use_days(engine.analysis_db["days"], DAY, DAY - datetime.timedelta(days=30))
    assert sum(row["self_use_saved"] or 0.0 for row in rows) == pytest.approx(sum(row["saved"] for row in compared)) == 0.75
    assert rows[0]["saved_solar"] == 8.0 and rows[0]["saved_battery"] == 3.0 and rows[0]["average_buy_price"] == 2.0
    # left out and not recorded: empty, not 0
    assert rows[1]["self_use_saved"] is None and rows[1]["cost_actual"] is None and rows[1]["home_kwh"] == 10.0
    cells = table(write_history("days", rows, ALL_TEXTS["da"], "da"), ";")
    assert cells[3] == ["2026-10-20"] + [""] * (len(DAY_COLUMNS) - 1)
    assert not [name for name in cells[0] if "anslået" in name and not name.startswith(("Almindeligt", "Sparet mod"))]


def test_an_old_entry_without_the_house_is_empty_and_an_estimate_is_kept_apart() -> None:
    old = entry(1.0)
    old["energy_summary"] = {"home_consumption_kwh": 0.0, "solar_production_kwh": 0.0, "use_kwh": None}
    estimated = entry(1.0)
    engine = engine_with({datetime.datetime(2026, 10, 20, 5): old, datetime.datetime(2026, 10, 20, 6): estimated})
    first, second = job(engine, engine.history_csv_rows).value["hours"]
    assert first["home_kwh"] is None and first["cost_without"] is None and first["cost_without_estimate"] is None
    assert second["cost_without"] is None and second["cost_without_estimate"] == pytest.approx(0.6 * 1.5)


def test_an_empty_history_has_no_rows() -> None:
    assert job(engine_with(), engine_with().history_csv_rows).value == {"hours": [], "days": []}


def test_the_imported_hours_are_loaded_shown_and_removed_when_they_are_too_old() -> None:
    engine = engine_with()
    import_file(engine, "start,charged_kwh,discharged_kwh\n2026-09-01 05:00,1,0\n")
    stored = deepcopy(engine.analysis_db)
    stored[DB_KEY]["nonsense"] = {}
    stored[DB_KEY][datetime.datetime(2026, 9, 2, 5)] = {"charged": None}
    fresh = started_engine(NOW, 50.0)
    result = fresh.run_job(snapshot(NOW, 50.0), fresh.startup, {"analysis": stored})
    assert result.error is None and "01/09" in result.attributes["charging_history"]["history"]
    assert list(fresh.imported_history()) == [datetime.datetime(2026, 9, 1, 5)]
    later = NOW.replace(year=NOW.year + 2)
    job(fresh, fresh.prune_imported_history, now=later)
    assert DB_KEY not in fresh.analysis_db


# --- unknown amounts in the lines with sums ------------------------------------------------------------------------------------


def recorded_40_days() -> dict[datetime.datetime, dict]:
    """The recorded hours of fixtures/history_table_recorded.md: some with the cost without solar and battery, some with an estimate
    of it and some with neither."""
    found = history()
    for when, row in found.items():
        back = (DAY - when.date()).days
        if back <= 10:
            row["energy_summary"].pop("use_kwh")
            row["energy_summary"].pop("cost_without_solar_battery")
        if 20 < back < 25:
            row["prices"]["buy_price"] = None
    return found


def test_the_sums_of_a_recorded_history_are_as_they_were() -> None:
    """The totals and months of a history without imported hours, locked to what BattMind showed before it could import any."""
    engine = started_engine(NOW, 50.0)
    engine.charging_history_db = recorded_40_days()
    shown(engine)
    text = shown(engine)
    fixture = (ROOT / "tests/fixtures/history_table_recorded.md").read_text(encoding="utf-8")
    assert text[text.index("---"):].strip() == fixture.strip()


def sums(engine) -> tuple[str, dict[str, list[str]]]:
    """(the line with the totals, the cells of each month and of the total row)."""
    text = shown(engine).split("\n---\n")[1]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in text.splitlines() if line.startswith("| ")]
    return text.split("</b></summary>")[0], {row[0]: row[1:] for row in rows if len(row) == 8 and "2026" in row[0] or "**" in row[0]}


def test_an_amount_that_is_not_known_is_not_0_in_the_sums() -> None:
    engine = engine_with()
    lines = [f"2026-08-{day:02d} 0{hour}:00,3,0,," for day in range(1, 21) for hour in range(5)]
    lines += [f"2026-08-{day:02d} 18:00,0,2,," for day in range(1, 21)]
    import_file(engine, "\n".join(("start,charged_kwh,discharged_kwh,charge_cost,savings", *lines)))
    first, rows = sums(engine)
    [month] = [cells for name, cells in rows.items() if "**" not in name]
    # kWh charged, discharged and the balance; the cost, the cost of the discharged energy, the savings, without solar and battery
    assert month == ["300.0", "-40.0", "260.0", "–", "–", "–", "–"]
    assert [cell.strip("*") for cell in rows[f"**{TEXTS['ui.common.total']}**"]] == month
    assert "0.00" not in first and first.count("–") == 4  # charged, discharged, the balance and the savings


def test_a_sum_that_does_not_have_every_amount_is_marked() -> None:
    engine = engine_with()
    import_file(engine, "\n".join((
        "start,charged_kwh,discharged_kwh,charge_cost,discharge_cost,savings,cost_without",
        "2026-08-01 05:00,2,0,3,,,7",
        "2026-08-02 05:00,2,0,,,,",
        "2026-08-02 18:00,0,2,,1,0.5,",
        "2026-09-01 05:00,2,0,4,,,8",
    )))
    first, rows = sums(engine)
    august, september = [cells for name, cells in rows.items() if "**" not in name]
    assert august[3:] == ["3.00 + ?<br>(1.50)", "1.00<br>(0.50)", "0.50<br>(0.25)", "7.00 + ?"]
    assert september[3:] == ["4.00<br>(2.00)", "0.00", "0.00", "8.00"]  # nothing is missing here
    assert "7.00kr + ?" in first and "1.00kr<" in first
    assert "6.00kr" not in first  # no balance when one side is not known
    assert TEXTS[f"{TEXT_KEY}.unknown_money"].format(count=2) in shown(engine)


def test_the_table_fits_the_attribute_right_after_an_import() -> None:
    """The state attributes may hold 16 KB: the size of the months at the bottom is measured before the rows are written."""
    now = datetime.datetime(2026, 10, 31, 12)
    engine = engine_with(now=now)
    days = [now.date() - datetime.timedelta(days=back) for back in range(1, 400)]
    lines = [f"{day} {hour:02d}:00,2,1.5,1.5,1.2,0.8,3,1,1" for day in days if day.year == 2026 or day.month >= 10 for hour in (1, 2, 18, 19)]
    parsed = read("\n".join(("start,charged_kwh,discharged_kwh,charge_cost,discharge_cost,savings,home_kwh,solar_kwh,buy_price", *lines)), now=now)
    parsed.rows = [row for row in parsed.rows if row[0].hour != 2 or row[0].month not in (3, 10)]
    result = job(engine, engine.import_history, now=now, rows=parsed.rows, write=True)
    size = len(result.attributes["charging_history"]["history"].encode())
    assert result.value["added"] > 1400 and 12000 < size <= 16384, size


# --- a file that is no CSV file ------------------------------------------------------------------------------------------------


def test_a_value_that_is_too_long_is_named_with_its_line() -> None:
    long = "x" * 140_000
    assert problems(long) == [("too_long", 1, None)]
    assert problems(f"\nstart,charged_kwh,discharged_kwh,{long}\n") == [("too_long", 2, None)]
    assert problems(f"start,charged_kwh,discharged_kwh,note\n2026-09-01 05:00,1,0,{long}\n") == [("too_long", 2, None)]


def test_a_day_row_beside_hours_of_the_same_day_is_counted() -> None:
    engine = engine_with()
    content = "\n".join((
        "start,period,charged_kwh,discharged_kwh",
        "2026-09-01 00:00,day,6.2,0", "2026-09-01 05:00,hour,6.2,0", "2026-09-02 00:00,day,1,0", "2026-09-03 05:00,hour,1,0",
    ))
    assert import_file(engine, content, write=False)["mixed_days"] == 1
    assert import_file(engine, content)["mixed_days"] == 1
    assert engine.charging_history_total["charged_kwh"] == pytest.approx(14.4)


def test_the_check_adds_up_what_would_be_imported() -> None:
    engine = engine_with()
    outcome = import_file(engine, "\n".join((
        "start,charged_kwh,discharged_kwh,charge_cost,discharge_cost,savings",
        "2026-09-01 05:00,2,0,3,,", "2026-09-04 05:00,2,0,,,", "2026-09-03 18:00,0,1,,,",
    )), write=False)
    assert outcome["totals"] == {
        "from": "2026-09-01", "to": "2026-09-04", "charged_kwh": 4.0, "discharged_kwh": 1.0,
        "charge_cost": 3.0, "charge_price": 1.5, "discharge_cost": None, "discharge_price": None, "savings": None,
        "cost_without": None, "cost_without_missing": 3,
    }
    assert import_file(engine, "start,charged_kwh,discharged_kwh\n2026-09-01 05:00,0,0\n", write=False)["totals"] is None


def test_the_cost_without_solar_and_battery_is_checked_and_added_up() -> None:
    header = "start,charged_kwh,discharged_kwh,home_kwh,cost_without"
    limit = history_csv.MAX_PRICE_PER_KWH
    assert one(f"2026-09-01 05:00,1,0,2,{2 * limit + 1}", header) == [("too_big", 2, "cost_without")]
    assert one(f"2026-09-01 05:00,1,0,,{100 * limit + 1}", header) == [("too_big", 2, "cost_without")]  # the most a house uses
    assert one(f"2026-09-01 05:00,1,0,2,{2 * limit}", header) == [] and one("2026-09-01 05:00,1,0,2,-5", header) == []
    outcome = import_file(engine_with(), f"{header}\n2026-09-01 05:00,1,0,2,2400\n2026-09-02 05:00,1,0,2,10\n2026-09-03 05:00,1,0,2,\n", write=False)
    assert (outcome["totals"]["cost_without"], outcome["totals"]["cost_without_missing"]) == (2410.0, 1)


# --- the documentation --------------------------------------------------------------------------------------------------------

DOCS = (ROOT / "docs/history-csv.md").read_text(encoding="utf-8")


def test_the_examples_of_the_documentation_can_be_imported() -> None:
    smallest, full = re.findall(r"```csv\n(.*?)```", DOCS, re.DOTALL)
    engine = engine_with()
    assert import_file(engine, smallest)["added"] == 3
    parsed = read(full)
    assert not parsed.problems and not parsed.ignored
    outcome = import_file(engine, full)
    assert {key: outcome[key] for key in ("added", "skipped", "unknown", "mixed_days")} == {"added": 4, "skipped": {}, "unknown": {}, "mixed_days": 0}
    # every column that is read is in the full example
    header = full.splitlines()[0].split(";")
    assert {key for key, _ in history_csv._header(header, NAMES)} == {column.key for column in HOUR_COLUMNS if column.read}


def test_the_documentation_names_every_column() -> None:
    english = ALL_TEXTS["en"]
    section = DOCS.split("### The columns")[1].split("###")[0]
    documented = {
        cells[1].strip("` "): (cells[0].strip(), "yes" in cells[2]) for line in section.splitlines()
        if line.startswith("|") and "`" in line and (cells := line.strip("|").split("|"))
    }
    assert documented == {
        column.key: (english[f"{TEXT_KEY}.hours.{column.key}"], column.key in history_csv.REQUIRED_COLUMNS)
        for column in HOUR_COLUMNS if column.read
    }
    days = DOCS.split("### The days")[1].split("###")[0]
    assert not [name for column in DAY_COLUMNS if (name := english[f"{TEXT_KEY}.days.{column.key}"]) not in days]


def test_the_example_formula_adds_up_the_savings() -> None:
    letter = re.search(r"=SUMIFS\((\w):\1, A:A", DOCS).group(1)
    assert HOUR_COLUMNS[ord(letter) - ord("A")].key == "savings"
