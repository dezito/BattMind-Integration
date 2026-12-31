"""The CSV files of the history: the columns, how a file is written and how one is read back. Pure (no Home Assistant).

Written for a spreadsheet that opens it with a double click: UTF-8 with BOM, CRLF, one header row with the units, "," and a decimal
point in English, else ";" and a decimal comma. Unknown is an empty cell, never 0.

The hours are local time with their UTC offset beside them ("UTC+01:00": a bare +01:00 is a formula to a spreadsheet). The hour that comes
twice when daylight saving ends is one hour in the history, so its offset is written as both (offset_text()).

Read strictly: a value that can be read in two ways is an error of its line, never a guess (parse_history()).
"""
from __future__ import annotations

import csv
import datetime
import io
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from ..const import CHARGING_TYPES, MAX_PRICE_PER_KWH


class Column(NamedTuple):
    key: str
    kind: str  # time, date, offset, period, text, count, kwh, percent, money, price
    read: bool = True  # read back by the import (else worked out by BattMind)


# the charging history: one row per hour, older ones per day
HOUR_COLUMNS = (
    Column("start", "time"),
    Column("utc_offset", "offset"),
    Column("period", "period"),
    Column("charged_kwh", "kwh"),
    Column("charged_grid_kwh", "kwh"),
    Column("charged_solar_kwh", "kwh"),
    Column("charged_percent", "percent", False),
    Column("charge_cost", "money"),
    Column("charge_price", "price"),
    Column("discharged_kwh", "kwh"),
    Column("discharged_percent", "percent", False),
    Column("discharge_cost", "money"),
    Column("discharge_price", "price"),
    Column("savings", "money"),
    Column("home_kwh", "kwh"),
    Column("use_kwh", "kwh"),
    Column("solar_kwh", "kwh"),
    Column("cost_without", "money"),
    Column("cost_without_estimate", "money", False),
    Column("buy_price", "price"),
    Column("sell_price", "price"),
    Column("rules", "text", False),
    Column("rule_keys", "text"),
)
REQUIRED_COLUMNS = ("start", "charged_kwh", "discharged_kwh")
# the daily economy of the analysis: one row per day, never read back
DAY_COLUMNS = (
    Column("date", "date"),
    Column("hours", "count"),
    Column("home_kwh", "kwh"),
    Column("ignored_kwh", "kwh"),
    Column("solar_kwh", "kwh"),
    Column("charged_kwh", "kwh"),
    Column("discharged_kwh", "kwh"),
    Column("solar_home_kwh", "kwh"),
    Column("battery_home_kwh", "kwh"),
    Column("grid_home_kwh", "kwh"),
    Column("solar_battery_kwh", "kwh"),
    Column("grid_battery_kwh", "kwh"),
    Column("export_solar_kwh", "kwh"),
    Column("export_battery_kwh", "kwh"),
    Column("level_start", "percent"),
    Column("level_end", "percent"),
    Column("average_buy_price", "price"),
    Column("cost_hours", "count"),
    Column("cost_without_all", "money"),
    Column("cost_solar_only", "money"),
    Column("cost_actual", "money"),
    Column("saved_solar", "money"),
    Column("saved_battery", "money"),
    Column("self_use_cost", "money"),
    Column("self_use_actual", "money"),
    Column("self_use_saved", "money"),
)
TABLES = {"hours": HOUR_COLUMNS, "days": DAY_COLUMNS}


class Currency(NamedTuple):
    """The currency of the prices (prices/currency.py). label: how it is written, "" when it is not known; accepts: whether a header may
    write it like this."""

    label: str
    accepts: Callable[[str], bool]


PERIODS = ("hour", "day")
# kWh and money as they are stored (3 decimals), so the sums are those of the dashboard and a file can be read back without loss
DECIMALS = {"count": 0, "kwh": 3, "percent": 1, "money": 3, "price": 3}
TEXT_KEY = "ui.history_csv"

# ---------------------------------------------------------------------- #
# Writing
# ---------------------------------------------------------------------- #


def safe_text(value: str) -> str:
    """Text a spreadsheet would run as a formula gets a ' in front (never a number of ours: those are not text)."""
    return f"'{value}" if value[:1] in ("=", "+", "-", "@", "\t", "\r") and value else value


def _plain_text(value: str) -> str:
    """The text without the ' of safe_text()."""
    return value[1:] if value[:1] == "'" and value[1:2] in ("=", "+", "-", "@", "\t", "\r") and value[1:2] else value


def number_text(value: Any, kind: str, decimal: str) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return ""
    text = f"{value:.{DECIMALS[kind]}f}"
    if float(text) == 0.0:
        text = text.removeprefix("-")
    return text.replace(".", decimal)


def utc_offsets(when: datetime.datetime, tz: datetime.tzinfo) -> tuple[datetime.timedelta, ...]:
    """The UTC offsets a naive local time can have: one, two when it comes twice (summer time first), none when it is skipped in the spring."""
    first, second = (when.replace(tzinfo=tz, fold=fold).utcoffset() for fold in (0, 1))
    if first == second:
        return (first,)
    return (first, second) if first > second else ()


def offset_text(offsets: Iterable[datetime.timedelta]) -> str:
    """UTC+01:00; both (UTC+02:00/+01:00) for the hour that comes twice, which the history holds as one."""
    texts = []
    for offset in offsets:
        minutes = round(offset.total_seconds() / 60)
        texts.append(f"{'-' if minutes < 0 else '+'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}")
    return f"UTC{'/'.join(texts)}" if texts else ""


def dialect(language: str) -> tuple[str, str]:
    """(separator, decimal sign) of the language."""
    return (",", ".") if language.split("-")[0] == "en" else (";", ",")


def kwh_unit(texts: Mapping[str, str]) -> str:
    """kWh as the language writes it."""
    return texts.get("ui.common.valuta_kwh", "").rpartition("/")[2] or "kWh"


def header_name(column: Column, texts: Mapping[str, str], table: str, currency: str = "") -> str:
    """currency: the label of the prices' currency; "" when it is not known, and then no currency is written (not one that is guessed)."""
    unit = {
        "kwh": kwh_unit(texts), "percent": "%", "money": currency, "price": f"{currency}/{kwh_unit(texts)}" if currency else "",
    }.get(column.kind)
    name = texts.get(f"{TEXT_KEY}.{table}.{column.key}", column.key)
    return f"{name} ({unit})" if unit else name


def write_history(table: str, rows: Iterable[Mapping[str, Any]], texts: Mapping[str, str], language: str, currency: str = "") -> bytes:
    """The CSV file of a table ("hours" or "days")."""
    columns = TABLES[table]
    separator, decimal = dialect(language)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=separator, lineterminator="\r\n")
    writer.writerow([safe_text(header_name(column, texts, table, currency)) for column in columns])

    def cell(column: Column, value: Any) -> str:
        if value is None:
            return ""
        if column.kind == "time":
            return value.strftime("%Y-%m-%d %H:%M")
        if column.kind == "date":
            return value.isoformat()
        if column.kind == "period":
            return safe_text(texts.get(f"{TEXT_KEY}.period.{value}", value))
        if column.kind in ("text", "offset"):
            return safe_text(str(value))
        return number_text(value, column.kind, decimal)

    for row in rows:
        writer.writerow([cell(column, row.get(column.key)) for column in columns])
    return buffer.getvalue().encode("utf-8-sig")


# ---------------------------------------------------------------------- #
# Reading
# ---------------------------------------------------------------------- #

MAX_FILE_BYTES = 5_000_000
MAX_ROWS = 20_000  # more than two years of hours
HOUSE_MAX_KWH = 100.0  # the most a house uses or its panels give in an hour (a value in Wh is above it)
KWH_UNITS = {"kwh", "квт·год"}  # as the languages write it (ui.common.valuta_kwh)
HOUSE_MIN_KWH = -1.0  # a meter corrected for the battery, or panels at night, can be a little below 0
TOLERANCE_KWH = {"hour": 0.02, "day": 0.1}  # grid + solar against the total: rounded figures, a day is a sum of them

_NUMBER = re.compile(r"[+-]?([0-9]{1,15})(?:([.,])([0-9]{1,15}))?")
_ISO = re.compile(r"([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})[ T]([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?")
_DAY_FIRST = re.compile(r"([0-9]{1,2})([-.])([0-9]{1,2})\2([0-9]{4}) +([0-9]{1,2})[:.]([0-9]{2})(?:[:.]([0-9]{2}))?")
_LINE_START = re.compile(r"\n[^\n]*(?:[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}|[0-9]{1,2}[-.][0-9]{1,2}[-.][0-9]{4})[ T]+[0-9]{1,2}[:.][0-9]{2}")
_OFFSET = re.compile(r"(?:UTC)?\s*([+-])([0-9]{1,2}):?([0-9]{2})", re.IGNORECASE)
_UNIT = re.compile(r"\s*\(([^()]*)\)\s*$")


@dataclass(frozen=True)
class Problem:
    """One thing that is wrong in the file; the text is ui.history_csv.error.<code>."""

    code: str
    line: int | None = None
    column: str | None = None
    values: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedHistory:
    rows: list[tuple[datetime.datetime, dict]] = field(default_factory=list)  # an hour that comes twice can be there twice
    problems: list[Problem] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)  # column names of the file that are not known


@dataclass(frozen=True)
class Names:
    """The words a file may use: every language's and the keys."""

    columns: dict[str, str]
    periods: dict[str, str]


class _Wrong(Exception):
    def __init__(self, code: str, key: str | None = None, **values: Any) -> None:
        super().__init__(code)
        self.code, self.key, self.values = code, key, values


def shown(value: str) -> str:
    """A value of the file for a message: short, and without what a notification would take for markup."""
    text = re.sub(r"[`*<>\[\]()|\\\s]+", " ", value).strip()
    return f"{text[:40]}…" if len(text) > 40 else text


def _name(text: str) -> str:
    return " ".join(_plain_text(text).split()).casefold()


def read_names(languages: Iterable[Mapping[str, str]]) -> Names:
    """The column and period names of the given runtime texts (flattened) and the keys."""
    columns = {column.key: column.key for column in HOUR_COLUMNS}
    periods = {period: period for period in PERIODS}
    for texts in languages:
        columns |= {_name(texts[name]): column.key for column in HOUR_COLUMNS if (name := f"{TEXT_KEY}.hours.{column.key}") in texts}
        periods |= {_name(texts[name]): period for period in PERIODS if (name := f"{TEXT_KEY}.period.{period}") in texts}
    return Names(columns, periods)


def _header(cells: list[str], names: Names) -> list[tuple[str | None, str | None]]:
    """Per cell (the key of the column or None, the unit in parentheses or None)."""
    found = []
    for cell in cells:
        unit = _UNIT.search(cell)
        found.append((names.columns.get(_name(_UNIT.sub("", cell))), unit.group(1).strip() if unit else None))
    return found


def _check_header(header: list[tuple[str | None, str | None]], cells: list[str], currency: Currency, line: int) -> list[Problem]:
    problems = []
    kinds = {column.key: column.kind for column in HOUR_COLUMNS}
    seen: set[str] = set()
    for (key, unit), cell in zip(header, cells):
        if key is None:
            continue
        if key in seen:
            problems.append(Problem("duplicate_column", line, shown(cell)))
        seen.add(key)
        if not unit:
            continue
        kind, given = kinds[key], unit.replace(" ", "")
        money, _, energy = given.rpartition("/")
        right = {
            "kwh": given.casefold() in KWH_UNITS, "percent": given == "%", "money": currency.accepts(given),
            "price": energy.casefold() in KWH_UNITS and currency.accepts(money),
        }.get(kind, True)
        if not right:
            name = currency.label or "EUR"  # an example, when the currency of the prices is not known
            expected = {"kwh": "kWh", "percent": "%", "money": name, "price": f"{name}/kWh"}[kind]
            problems.append(Problem("unit", line, shown(cell), {"value": shown(unit), "expected": expected}))
    if missing := [key for key in REQUIRED_COLUMNS if key not in seen]:
        problems.append(Problem("missing_columns", line, None, {"columns": ", ".join(missing)}))
    return problems


def _csv_problem(err: csv.Error, line: int) -> Problem:
    """What the csv module could not read: a value above its limit has no error of its own class, only its text."""
    return Problem("too_long" if "field limit" in str(err) else "quotes", line)


def parse_history(
    content: bytes, names: Names, now: datetime.datetime, tz: datetime.tzinfo, currency: Currency, max_battery_kwh: float,
) -> ParsedHistory:
    """Read a file of hours. Any problem means that nothing of it may be imported.

    now: the local time (naive) in tz; currency: the one of the user's prices, checked against the header; max_battery_kwh: the most the battery can
    plausibly charge or discharge in an hour (it catches a file in Wh)."""
    result = ParsedHistory()
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        result.problems.append(Problem("encoding"))
        return result
    if "\x00" in text:
        result.problems.append(Problem("encoding"))
        return result
    first_line, first = next(((number, line) for number, line in enumerate(text.splitlines(), 1) if line.strip(" ;,")), (0, None))
    if first is None:
        result.problems.append(Problem("empty_file"))
        return result
    # the separator is the one the known column names are found with
    try:
        separator = max((";", ","), key=lambda mark: sum(key is not None for key, _ in _header(next(csv.reader([first], delimiter=mark)), names)))
    except csv.Error as err:
        result.problems.append(_csv_problem(err, first_line))
        return result

    table: list[tuple[int, list[str]]] = []
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=separator, strict=True)
    started = 1
    try:
        for cells in reader:
            line, started = started, reader.line_num + 1
            if any("\n" in cell and _LINE_START.search(cell) for cell in cells):
                # a line of the file inside a cell: the quotation mark was closed by one of a later line, which is no error to the module
                result.problems.append(Problem("quotes", line))
                return result
            if any(cell.strip() for cell in cells):
                table.append((line, cells))
            if len(table) > MAX_ROWS + 1:
                result.problems.append(Problem("too_many_rows", None, None, {"rows": MAX_ROWS}))
                return result
    except csv.Error as err:
        result.problems.append(_csv_problem(err, started))
        return result

    if not table:
        result.problems.append(Problem("empty_file"))
        return result
    header_line, cells = table[0]
    header = _header(cells, names)
    result.problems += _check_header(header, cells, currency, header_line)
    if result.problems:
        return result
    result.ignored = [shown(cell) for (key, _), cell in zip(header, cells) if key is None and cell.strip()]
    if len(table) == 1:
        result.problems.append(Problem("no_rows"))
        return result

    labels = {key: shown(cell) for (key, _), cell in zip(header, cells) if key}
    day_first = _day_first(row[index] for _, row in table[1:] for index, (key, _) in enumerate(header) if key == "start" and index < len(row))
    reads = {column.key for column in HOUR_COLUMNS if column.read}
    lines_of: dict[datetime.datetime, dict[datetime.timedelta | None, int]] = {}  # per hour the line of each of its UTC offsets
    for line, row in table[1:]:
        try:
            # a decimal comma in a file separated by commas makes one cell more: never read on with the values moved
            if len(row) < len(header) or any(cell.strip() for cell in row[len(header):]):
                raise _Wrong("cells", None, found=len(row), expected=len(header))
            values = {key: _plain_text(row[index].strip().strip("\u00a0")) for index, (key, _) in enumerate(header) if key in reads}
            when, offset, entry = _read_row(values, names, separator, day_first, now, tz, max_battery_kwh)
            others = lines_of.setdefault(when, {})
            if others and (offset is None or None in others or offset in others):
                raise _Wrong("duplicate", "start", other=others.get(offset, next(iter(others.values()))))
            others[offset] = line
        except _Wrong as wrong:
            label = labels.get(wrong.key, wrong.key) if wrong.key else None
            result.problems.append(Problem(wrong.code, line, label, wrong.values))
            continue
        result.rows.append((when, entry))
    return result


def _day_first(cells: Iterable[str]) -> bool | None:
    """Whether the dates written 13-12-2026 in the file have the day first: only when one of them proves it (a day above 12) and none
    speaks against it. None: it can't be told."""
    dates = [match for cell in cells if (match := _DAY_FIRST.fullmatch(_plain_text(cell.strip()))) and match.group(2) == "-"]
    if any(int(match.group(3)) > 12 for match in dates):
        return False
    return True if any(int(match.group(1)) > 12 for match in dates) else None


def _read_time(text: str, day_first: bool | None, now: datetime.datetime) -> datetime.datetime:
    if match := _ISO.fullmatch(text):
        year, month, day, hour, minute, second = (int(part or 0) for part in match.groups())
    elif match := _DAY_FIRST.fullmatch(text):
        day, _, month, year, hour, minute, second = (int(part or 0) if part not in ("-", ".") else 0 for part in match.groups())
        # with dots the day is always first
        if match.group(2) == "-" and day != month and not day_first:
            raise _Wrong("time_order", "start", value=shown(text))
    else:
        raise _Wrong("time", "start", value=shown(text))
    try:
        when = datetime.datetime(year, month, day, hour, minute, second)
    except ValueError:
        raise _Wrong("time", "start", value=shown(text)) from None
    if minute or second:
        raise _Wrong("time_minutes", "start", value=shown(text))
    if when > now:
        raise _Wrong("future", "start", value=shown(text))
    return when


def _read_offset(text: str, when: datetime.datetime, tz: datetime.tzinfo) -> datetime.timedelta | None:
    """Which of the two hours it is when the hour comes twice; None when there is only one, or the row is both of them."""
    offsets = utc_offsets(when, tz)
    if not offsets:
        raise _Wrong("time_gap", "start", value=when.strftime("%Y-%m-%d %H:%M"))
    if not text:
        if len(offsets) > 1:
            raise _Wrong("offset_missing", "utc_offset", expected=" / ".join(offset_text([offset]) for offset in offsets))
        return None
    if len(offsets) > 1 and re.sub(r"\s", "", text).upper() == offset_text(offsets):
        return None  # as BattMind writes it: one row for both
    match = _OFFSET.fullmatch(text)
    if match is None:
        raise _Wrong("offset", "utc_offset", value=shown(text))
    offset = datetime.timedelta(hours=int(match.group(2)), minutes=int(match.group(3))) * (-1 if match.group(1) == "-" else 1)
    if offset not in offsets:
        raise _Wrong("offset_wrong", "utc_offset", value=shown(text), expected=" / ".join(offset_text([allowed]) for allowed in offsets))
    return offset if len(offsets) > 1 else None


def _read_number(values: Mapping[str, str], key: str, separator: str) -> float | None:
    """The number of a cell, None when it is empty or the file has no such column."""
    text = values.get(key, "")
    if not text:
        return None
    match = _NUMBER.fullmatch(text)
    if match is None:
        raise _Wrong("number", key, value=shown(text))
    whole, mark, decimals = match.groups()
    # "1,234" in a file separated by commas, "1.234" in one separated by semicolons: a thousand or a decimal? Not guessed
    if mark == separator.replace(";", ".") and len(decimals) == 3 and len(whole) <= 3 and not whole.startswith("0"):
        raise _Wrong("number_two_ways", key, value=shown(text), decimal="." if separator == "," else ",")
    return float(text.replace(",", "."))


def _read_money(values: Mapping[str, str], amount_key: str, price_key: str, kwh: float, separator: str, slack: float) -> tuple[float | None, float | None]:
    """(amount, price per kWh) of kwh, from the amount, the price or both; None when the file has neither. slack: what less than half a
    Wh can be worth, an amount beside kWh that are rounded to 0."""
    amount, price = _read_number(values, amount_key, separator), _read_number(values, price_key, separator)
    if price is not None and abs(price) > MAX_PRICE_PER_KWH:
        raise _Wrong("too_big", price_key, value=shown(values[price_key]), limit=MAX_PRICE_PER_KWH)
    if kwh <= 0.0:
        if abs(amount or 0.0) > slack:
            raise _Wrong("money", amount_key)
        return amount or 0.0, None
    if amount is None:
        return (None, None) if price is None else (price * kwh, price)
    if price is not None and abs(amount - price * kwh) > 0.01 + 0.005 * kwh + 0.005 * abs(price):
        raise _Wrong("money", amount_key)
    if abs(amount) > MAX_PRICE_PER_KWH * max(kwh, 1.0):
        raise _Wrong("too_big", amount_key, value=shown(values[amount_key]), limit=MAX_PRICE_PER_KWH)
    return amount, price if price is not None else amount / kwh


def _read_row(
    values: Mapping[str, str], names: Names, separator: str, day_first: bool | None, now: datetime.datetime,
    tz: datetime.tzinfo, max_battery_kwh: float,
) -> tuple[datetime.datetime, datetime.timedelta | None, dict]:
    """The hour, its UTC offset when the hour comes twice, and the entry of a line, as engine/history/imported.py stores it."""
    for key in REQUIRED_COLUMNS:
        if not values.get(key):
            raise _Wrong("missing", key)
    when = _read_time(values["start"], day_first, now)
    period = names.periods.get(_name(values.get("period", "") or "hour"))
    if period is None:
        raise _Wrong("period", "period", value=shown(values["period"]))
    hours = 24 if period == "day" else 1
    offset = _read_offset(values.get("utc_offset", ""), when, tz) if period == "hour" else None  # (a day is the same day with any)

    def kwh(key: str, most: float, least: float = 0.0) -> float | None:
        value = _read_number(values, key, separator)
        if value is not None and value < least * hours:
            raise _Wrong("negative", key, value=shown(values[key]))
        if value is not None and value > most * hours:
            raise _Wrong("too_big_kwh", key, value=shown(values[key]), limit=round(most * hours))
        return value

    charged, discharged = kwh("charged_kwh", max_battery_kwh), kwh("discharged_kwh", max_battery_kwh)
    solar, grid = kwh("charged_solar_kwh", max_battery_kwh), kwh("charged_grid_kwh", max_battery_kwh)
    tolerance = TOLERANCE_KWH[period]
    if (solar or 0.0) + (grid or 0.0) > charged + tolerance or (None not in (solar, grid) and solar + grid < charged - tolerance):
        raise _Wrong("split", "charged_solar_kwh" if solar is not None else "charged_grid_kwh")
    if charged <= 0.0:
        solar = grid = 0.0
    elif solar is None and grid is not None:
        solar = max(charged - grid, 0.0)
    elif grid is None and solar is not None:
        grid = max(charged - solar, 0.0)

    prices = {}
    for key in ("buy_price", "sell_price"):
        prices[key] = _read_number(values, key, separator)
        if prices[key] is not None and abs(prices[key]) > MAX_PRICE_PER_KWH:
            raise _Wrong("too_big", key, value=shown(values[key]), limit=MAX_PRICE_PER_KWH)
    slack = 0.05 + 0.001 * max(abs(price or 0.0) for price in prices.values())
    charge_cost, charge_price = _read_money(values, "charge_cost", "charge_price", charged, separator, slack)
    discharge_cost, discharge_price = _read_money(values, "discharge_cost", "discharge_price", discharged, separator, slack)
    savings = _read_number(values, "savings", separator)
    if savings is not None and abs(savings) > MAX_PRICE_PER_KWH * max(discharged, 1.0):
        raise _Wrong("too_big", "savings", value=shown(values["savings"]), limit=MAX_PRICE_PER_KWH)
    if discharged <= 0.0:
        if abs(savings or 0.0) > slack:
            raise _Wrong("money", "savings")
        savings = savings or 0.0
    home, use = kwh("home_kwh", HOUSE_MAX_KWH, HOUSE_MIN_KWH), kwh("use_kwh", HOUSE_MAX_KWH)
    cost_without = _read_number(values, "cost_without", separator)
    needed = use if use is not None else home if home is not None else HOUSE_MAX_KWH * hours  # not known: the most it can be
    if cost_without is not None and abs(cost_without) > MAX_PRICE_PER_KWH * max(needed, 1.0):
        raise _Wrong("too_big", "cost_without", value=shown(values["cost_without"]), limit=MAX_PRICE_PER_KWH)
    rules = {}
    for key in re.split(r"[\s+,;]+", values.get("rule_keys", "")):
        if key and key not in CHARGING_TYPES:
            raise _Wrong("rule", "rule_keys", value=shown(key))
        if key:
            rules[key] = True
    entry = {
        "energy_summary": {
            "home_consumption_kwh": home,
            "solar_production_kwh": kwh("solar_kwh", HOUSE_MAX_KWH, HOUSE_MIN_KWH),
            "use_kwh": use,
            "cost_without_solar_battery": cost_without,
        },
        "prices": prices,
        "charged": {"kWh": charged, "kWh_from_grid": grid, "kWh_from_local_energy": solar, "cost": charge_cost, "price": charge_price},
        "discharged": {"kWh": discharged, "cost": discharge_cost, "price": discharge_price, "savings": savings},
        "rules": rules,
    }
    if period == "day":
        entry["period"] = "day"
    return when, offset, entry
