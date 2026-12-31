"""The history as CSV files, and the import of the charging history from one (utils/history_csv.py has the format).

The export_history service/button writes the hours of the charging history and the days of the analysis to
<config>/battmind_history/<prefix>_history_<hours|days>_<time>.csv and creates a notification, with a download link when a person asked.
The import_history service and the options flow read a file the user put into that folder: checked first (dry run), all or nothing, only
days that have nothing recorded, and a backup before anything is written. What the engine does with the hours, and why they can not
change the plan, is in engine/history/imported.py; how an import is stored, or taken back, in coordinator/history_import.py.

One export or import of an instance runs at a time (history_lock()): the unload and the removal of the entry wait for it,
with a time limit for a job that hangs.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, LANGUAGES, currency_symbol
from ..prices.currency import KRONE_CODES, currency_of_unit, price_currency_of
from ..utils.history_csv import (
    MAX_FILE_BYTES, TEXT_KEY, Currency, Names, ParsedHistory, Problem, dialect, kwh_unit, parse_history, read_names, write_history,
)
from .backup import BACKUP_DIR, async_export
from .downloads import LINK_VALID, FileDownloadView, signed_link

if TYPE_CHECKING:
    from ..coordinator import BattMindCoordinator

_LOGGER = logging.getLogger(__name__)

HISTORY_DIR = f"{DOMAIN}_history"
VIEW_URL = f"/api/{DOMAIN}/history"
KEEP_EXPORTS = 5  # per instance
SHOWN_PROBLEMS = 10
MIN_BATTERY_LIMIT_KWH = 20.0  # an older battery may have been bigger than the one set up now
_LOCKS = f"{DOMAIN}_history_locks"
_EXPORT_RE = re.compile(r"[A-Za-z0-9_.-]+_history_(?:hours|days)_[0-9]{8}_[0-9]{6}\.csv")
_IMPORT_RE = re.compile(r"\w[\w .()-]*\.csv", re.IGNORECASE)
_TEXTS = Path(__file__).parent.parent / "texts"


def history_lock(hass: HomeAssistant, entry_id: str) -> asyncio.Lock:
    """One export or import of an entry at a time. The unload and the removal of the entry wait for it, but not for a job that hangs
    (coordinator.async_close_history())."""
    return hass.data.setdefault(_LOCKS, {}).setdefault(entry_id, asyncio.Lock())


def forget_history_lock(hass: HomeAssistant, entry_id: str) -> None:
    hass.data.get(_LOCKS, {}).pop(entry_id, None)


def _error(key: str, **placeholders: Any) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders={name: str(value) for name, value in placeholders.items()}
    )


def _check_ready(coordinator: BattMindCoordinator) -> None:
    """The databases are loaded by the start: before that the history looks empty, and what is imported would be lost."""
    if coordinator.unloaded:
        raise _error("history_reloading")
    if coordinator.engine is None or not coordinator.started:
        raise _error("history_not_ready")


async def _async_one_at_a_time[T](hass: HomeAssistant, coordinator: BattMindCoordinator, work: Callable[[], Awaitable[T]]) -> T:
    """Run an export or import under the lock, in a task of its own: it is finished, or taken back, also when its caller is cancelled.
    The unload cancels the task when it has waited long enough (coordinator.async_close_history())."""

    async def run() -> T:
        async with history_lock(hass, coordinator.entry.entry_id):
            return await work()

    task = hass.async_create_task(run(), f"battmind_{coordinator.prefix}_history_csv")
    coordinator.history_tasks.add(task)
    task.add_done_callback(coordinator.history_tasks.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as err:
        caller = asyncio.current_task()
        if not (coordinator.unloaded and task.cancelled()) or (caller is not None and caller.cancelling()):
            raise
        raise _error("history_reloading") from err


async def _async_job[T](coordinator: BattMindCoordinator, job: Awaitable[T]) -> T:
    """The result of a job in the worker thread. An unload that did not wait closes the thread under the job, which is told as what it
    is, not as the RuntimeError or the cancelled future it gives."""
    try:
        return await job
    except (RuntimeError, asyncio.CancelledError) as err:
        task = asyncio.current_task()
        if not coordinator.unloaded or (isinstance(err, asyncio.CancelledError) and task is not None and task.cancelling()):
            raise
        raise _error("history_reloading") from err


def price_currency(hass: HomeAssistant, coordinator: BattMindCoordinator) -> Currency:
    """The currency the price sensors say, never Home Assistant's own setting (it is EUR by default). When they do not say one it is not
    known: an export names none, and an import takes any currency but no subunit (øre, cents)."""
    options, get_state = coordinator.entry.options, hass.states.get
    code = price_currency_of(options, get_state, hass.config.currency)
    # a sensor that only says "kr" does not say which krone: it follows the last argument, so every krone it can be is accepted
    codes = {price_currency_of(options, get_state, krone) for krone in KRONE_CODES} | {code}
    label = currency_symbol(code) or ""

    def accepts(given: str) -> bool:
        named = currency_of_unit(f"{given}/kWh") if "/" not in given else None
        return named is not None and (code is None or named in codes or given.casefold().rstrip(".") == label.casefold())

    return Currency(label, accepts)


# ---------------------------------------------------------------------- #
# Export
# ---------------------------------------------------------------------- #


def _write_files(
    folder: str, prefix: str, now: datetime.datetime, tables: dict[str, list[dict]], texts: dict[str, str], language: str, currency: str,
) -> dict[str, int]:
    """Write a file per table that has rows, all or none, and remove the oldest exports of the instance: {file name: rows} (blocking).
    The files of an export have the same time in their names: the first free second from now."""
    contents = {table: write_history(table, rows, texts, language, currency) for table, rows in tables.items() if rows}
    os.makedirs(folder, exist_ok=True)

    def path(table: str) -> str:
        return os.path.join(folder, f"{prefix}_history_{table}_{now:%Y%m%d_%H%M%S}.csv")

    while any(os.path.exists(f"{path(table)}{end}") for table in contents for end in ("", ".tmp")):
        now += datetime.timedelta(seconds=1)
    written: list[str] = []  # what this export made: nothing else is removed when it fails
    try:
        for table, content in contents.items():
            with open(f"{path(table)}.tmp", "xb") as file:
                written.append(file.name)
                file.write(content)
        for table in contents:
            os.replace(f"{path(table)}.tmp", path(table))
            written.append(path(table))
    except OSError:
        for name in written:
            try:
                os.remove(name)
            except OSError:
                pass
        raise
    names = {table: os.path.basename(path(table)) for table in contents}
    try:
        _remove_old_exports(folder, prefix, names)
    except OSError as err:
        _LOGGER.warning("Could not look for old history exports: %s", err)
    return {name: len(tables[table]) for table, name in names.items()}


def _remove_old_exports(folder: str, prefix: str, names: dict[str, str]) -> None:
    """Keep the files just written, whatever the clock says, and the newest of the others (blocking)."""
    for table, name in names.items():
        # only our own exports of this instance: never a file the user put here to import
        own = re.compile(re.escape(f"{prefix}_history_{table}_") + r"[0-9]{8}_[0-9]{6}\.csv")
        others = sorted(found for found in os.listdir(folder) if own.fullmatch(found) and found != name)
        for old in others[:-(KEEP_EXPORTS - 1)]:
            try:
                os.remove(os.path.join(folder, old))
            except OSError as err:
                _LOGGER.warning("Could not remove the old history export %s: %s", old, err)


async def async_export_history(hass: HomeAssistant, coordinator: BattMindCoordinator, person: bool) -> dict[str, int]:
    """Write the history of coordinator as CSV files and tell where they are: {file name: rows}. The notification has a download link
    only when a person asked for it."""
    return await _async_one_at_a_time(hass, coordinator, lambda: _async_export(hass, coordinator, person))


async def _async_export(hass: HomeAssistant, coordinator: BattMindCoordinator, person: bool) -> dict[str, int]:
    _check_ready(coordinator)
    result = await _async_job(coordinator, coordinator.async_run_job("history_csv_rows", publish=False))
    if result.error:
        raise _error("action_failed", error=result.error) from result.error
    if not any(result.value.values()):
        raise _error("history_empty")
    try:
        files = await hass.async_add_executor_job(
            _write_files, hass.config.path(HISTORY_DIR), coordinator.prefix, dt_util.now().replace(tzinfo=None),
            result.value, coordinator.texts, coordinator.language, price_currency(hass, coordinator).label,
        )
    except OSError as err:
        _LOGGER.error("The history of BattMind %s could not be written: %s", coordinator.prefix, err)
        raise _error("history_write_failed", folder=HISTORY_DIR, error=err.strerror or err) from err
    _LOGGER.info("History of BattMind %s written to %s: %s", coordinator.prefix, HISTORY_DIR, ", ".join(files))

    t = coordinator.t
    lines = []
    linked = False
    for name, rows in files.items():
        link = signed_link(hass, VIEW_URL, name) if person else None
        linked = linked or link is not None
        shown = f'<a href="{link}" target="_blank" download="{name}">⬇️ {name}</a>' if link else f"`{HISTORY_DIR}/{name}`"
        lines.append(f"- {shown} ({t(f'{TEXT_KEY}.rows', count=rows)})")
    message = [t(f"{TEXT_KEY}.exported", folder=HISTORY_DIR), "\n".join(lines)]
    if linked:
        message.append(t(f"{TEXT_KEY}.link", hours=int(LINK_VALID.total_seconds() // 3600)))
    persistent_notification.async_create(
        hass, "\n\n".join(message), title=f"📊BattMind ({coordinator.prefix})", notification_id=f"{coordinator.prefix}_history_export"
    )
    return files


class HistoryDownloadView(FileDownloadView):
    """Download of an exported CSV file (logged in as an administrator, or the signed link of the notification)."""

    url = VIEW_URL + "/{name}"
    name = f"api:{DOMAIN}:history"
    admin_only = True
    folder = HISTORY_DIR
    pattern = _EXPORT_RE
    content_type = "text/csv; charset=utf-8"


# ---------------------------------------------------------------------- #
# Import
# ---------------------------------------------------------------------- #


def list_history_files(folder: str) -> list[str]:
    """The CSV files that can be chosen for an import, newest first (blocking). The exports per day are not read back."""
    if not os.path.isdir(folder):
        return []
    names = [name for name in os.listdir(folder) if _IMPORT_RE.fullmatch(name) and "_history_days_" not in name and os.path.isfile(os.path.join(folder, name))]
    return sorted(names, key=lambda name: os.path.getmtime(os.path.join(folder, name)), reverse=True)


def _all_names() -> Names:
    """The column names in every language (blocking)."""
    languages = []
    for language in LANGUAGES:
        texts = json.loads((_TEXTS / f"{language}.json").read_text(encoding="utf-8"))["ui"]["history_csv"]
        languages.append({f"{TEXT_KEY}.{part}.{key}": value for part in ("hours", "period") for key, value in texts[part].items()})
    return read_names(languages)


def _read_file(
    folder: str, name: str, now: datetime.datetime, currency: Currency, max_battery_kwh: float, checked_hash: str | None,
) -> tuple[ParsedHistory, str]:
    """Read and check a file of the folder: (what it holds, the SHA-256 of its content) (blocking). checked_hash: the one of the check that
    was confirmed; a file with another content is not the file that was seen, and raises."""
    if not _IMPORT_RE.fullmatch(name):
        raise _error("history_invalid_name", name=name)
    root = Path(folder).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise _error("history_file_not_found", path=f"{HISTORY_DIR}/{name}")
    try:
        with open(path, "rb") as file:
            content = file.read(MAX_FILE_BYTES + 1)
    except OSError as err:
        raise _error("history_unreadable", name=name, error=err.strerror or err) from err
    if len(content) > MAX_FILE_BYTES:
        raise _error("history_too_big", name=name, limit=MAX_FILE_BYTES // 1_000_000)
    file_hash = hashlib.sha256(content).hexdigest()
    if checked_hash is not None and checked_hash.lower() != file_hash:
        raise _error("history_file_changed", name=name)
    return parse_history(content, _all_names(), now.replace(tzinfo=None), now.tzinfo, currency, max_battery_kwh), file_hash


def problem_text(t: Any, problem: Problem) -> str:
    text = t(f"{TEXT_KEY}.error.{problem.code}", **problem.values)
    if problem.line is None:
        return text
    if problem.column is None:
        return t(f"{TEXT_KEY}.at_line", line=problem.line, problem=text)
    return t(f"{TEXT_KEY}.at_column", line=problem.line, column=problem.column, problem=text)


def _totals_lines(hass: HomeAssistant, coordinator: BattMindCoordinator, report: dict[str, Any]) -> list[str]:
    """The period and the sums of the rows, as the user writes numbers: a file in Wh or in øre is seen here."""
    totals = report["totals"]
    if totals is None:
        return []
    t, currency = coordinator.t, price_currency(hass, coordinator).label
    decimal = dialect(coordinator.language)[1]

    def number(value: float, decimals: int) -> str:
        return f"{value:.{decimals}f}".replace(".", decimal)

    def money(name: str, price: str | None = None) -> str:
        if totals[name] is None:
            return "–"
        text = f"{number(totals[name], 2)} {currency}".rstrip()
        if name in report["unknown"] or totals.get(f"{name}_missing"):
            text += " + ?"
        if price and totals[price] is not None:
            text += f" ({number(totals[price], 2)} {f'{currency}/' if currency else '/'}{kwh_unit(coordinator.texts)})"
        return text

    lines = [
        t(f"{TEXT_KEY}.totals.period", start=totals["from"], end=totals["to"]),
        t(f"{TEXT_KEY}.totals.charged", kwh=number(totals["charged_kwh"], 1), cost=money("charge_cost", "charge_price")),
        t(f"{TEXT_KEY}.totals.discharged", kwh=number(totals["discharged_kwh"], 1), cost=money("discharge_cost", "discharge_price")),
        t(f"{TEXT_KEY}.totals.savings", amount=money("savings")),
        f"{t(f'{TEXT_KEY}.hours.cost_without')}: {money('cost_without')}",
    ]
    if report["dry_run"]:
        lines.append(t(f"{TEXT_KEY}.totals.check"))
    return lines


def report_text(hass: HomeAssistant, coordinator: BattMindCoordinator, report: dict[str, Any]) -> str:
    """What an import did, or would do, as Markdown."""
    t = coordinator.t
    dry_run = report["dry_run"]
    lines = [t(f"{TEXT_KEY}.{'checked' if dry_run else 'imported'}", file=report["file"], count=report["added"])]
    lines += [f"- {line}" for line in _totals_lines(hass, coordinator, report)]
    if report["mixed_days"]:
        lines.append(f"- {t(f'{TEXT_KEY}.mixed_days', count=report['mixed_days'])}")
    lines += [f"- {t(f'{TEXT_KEY}.skipped.{reason}', count=count)}" for reason, count in report["skipped"].items()]
    lines += [f"- {t(f'{TEXT_KEY}.unknown.{name}', count=count)}" for name, count in report["unknown"].items()]
    if report["ignored_columns"]:
        lines.append(f"- {t(f'{TEXT_KEY}.ignored', columns=', '.join(report['ignored_columns']))}")
    if report["error_count"]:
        lines += ["", t(f"{TEXT_KEY}.wrong", count=report["error_count"]), *(f"- {text}" for text in report["errors"])]
        if report["error_count"] > len(report["errors"]):
            lines.append(f"- {t(f'{TEXT_KEY}.more', count=report['error_count'] - len(report['errors']))}")
    if report["backup"]:
        lines += ["", t(f"{TEXT_KEY}.backup", file=report["backup"])]
    return "\n".join(lines)


async def async_import_history(
    hass: HomeAssistant, coordinator: BattMindCoordinator, file: str, dry_run: bool, file_hash: str | None = None,
) -> dict[str, Any]:
    """Check a file of the history folder, and without dry_run add its hours: what was, or would be, added and skipped.

    A file with anything wrong raises without dry_run, and nothing is written; so do a backup that can't be made and hours that can't be
    stored. file_hash: the "file_hash" of the dry run that was looked at; without dry_run a file with another content raises."""
    return await _async_one_at_a_time(hass, coordinator, lambda: _async_import(hass, coordinator, file, dry_run, file_hash))


async def _async_import(
    hass: HomeAssistant, coordinator: BattMindCoordinator, file: str, dry_run: bool, file_hash: str | None,
) -> dict[str, Any]:
    _check_ready(coordinator)
    name = file.removeprefix(f"{HISTORY_DIR}/")
    solar = coordinator.config["solar"]
    battery = max(abs(float(solar[key] or 0.0)) * factor for key, factor in (
        ("powerwall_battery_size", 1.0), ("powerwall_charging_power_limit", 0.001), ("powerwall_discharging_power", 0.001),
    ))
    parsed, content_hash = await hass.async_add_executor_job(
        _read_file, hass.config.path(HISTORY_DIR), name, dt_util.now(), price_currency(hass, coordinator),
        max(2.0 * battery, MIN_BATTERY_LIMIT_KWH), None if dry_run else file_hash,
    )
    errors = [problem_text(coordinator.t, problem) for problem in parsed.problems[:SHOWN_PROBLEMS]]
    if errors and not dry_run:
        raise _error("history_import_wrong", file=name, count=len(parsed.problems), errors=" ".join(errors))

    # as keywords: the rows are not kept in the debug export
    result = await _async_job(coordinator, coordinator.async_run_job("import_history", rows=parsed.rows, write=False, publish=False))
    if result.error:
        raise _error("action_failed", error=result.error) from result.error
    outcome = result.value
    backup = None
    if not dry_run and outcome["added"]:
        try:
            backup = f"{BACKUP_DIR}/{await async_export(hass, coordinator.entry, 'before_import')}"
        except Exception as err:
            _LOGGER.exception("No backup before the import of %s: nothing was imported", name)
            raise _error("history_backup_failed", error=err) from err
        outcome = await _async_job(coordinator, coordinator.async_import_history(parsed.rows))
        _LOGGER.info("Imported %s hours of the charging history of BattMind %s from %s", outcome["added"], coordinator.prefix, name)
    return {
        "file": name, "file_hash": content_hash, "dry_run": dry_run, **outcome, "ignored_columns": parsed.ignored,
        "error_count": len(parsed.problems), "errors": errors, "backup": backup,
    }


def notify_import(hass: HomeAssistant, coordinator: BattMindCoordinator, report: dict[str, Any]) -> None:
    text = report_text(hass, coordinator, report)
    if report["dry_run"] and report["added"] and not report["error_count"]:
        text += "\n\n" + coordinator.t(f"{TEXT_KEY}.nothing_written")
    persistent_notification.async_create(
        hass, text, title=f"📊BattMind ({coordinator.prefix})",
        notification_id=f"{coordinator.prefix}_history_import",
    )
