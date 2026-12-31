"""The history as CSV in Home Assistant (management/history_files.py): the export service and button, the download, and the import
through the service and the options flow. Who may use them is in test_privacy_and_permissions.py, the format in test_history_csv.py."""
from __future__ import annotations

import asyncio
import csv
import datetime
import io
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.battmind.const import DOMAIN
from custom_components.battmind.management import history_files
from custom_components.battmind.management.backup import BACKUP_DIR
from custom_components.battmind.management.history_files import HISTORY_DIR, KEEP_EXPORTS

from .conftest import PREFIX, PRICE
from .test_charging_history_correct import entry as history_entry

BUTTON = f"button.{PREFIX}_export_history"
SMALL = "start,charged_kwh,discharged_kwh\n{day} 02:00,2.4,0\n{day} 18:00,0,1.9\n"


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    return tmp_path


def days_ago(days: int) -> datetime.date:
    return dt_util.now().date() - datetime.timedelta(days=days)


def seed(entry, hours: int = 2) -> None:
    """Recorded hours of the day before yesterday."""
    day = days_ago(2)
    entry.runtime_data.engine.charging_history_db = {
        datetime.datetime.combine(day, datetime.time(hour)): history_entry(1.5, 0.5) for hour in range(5, 5 + hours)
    }


def put(config_dir: Path, name: str, text: str | bytes) -> str:
    (config_dir / HISTORY_DIR).mkdir(exist_ok=True)
    (config_dir / HISTORY_DIR / name).write_bytes(text if isinstance(text, bytes) else text.encode())
    return name


def names(config_dir: Path, folder: str = HISTORY_DIR) -> list[str]:
    return sorted(path.name for path in (config_dir / folder).iterdir()) if (config_dir / folder).is_dir() else []


def notification(hass: HomeAssistant, kind: str) -> str | None:
    found = persistent_notification._async_get_or_create_notifications(hass).get(f"{PREFIX}_history_{kind}")
    return found["message"] if found else None


async def export(hass: HomeAssistant, context: Context | None = None) -> list[dict]:
    response = await hass.services.async_call(DOMAIN, "export_history", {}, blocking=True, return_response=True, context=context)
    return response["files"][PREFIX]


async def import_history(hass: HomeAssistant, entry, file: str, **data) -> dict:
    data = {"config_entry_id": entry.entry_id, "file": file, **data}
    return await hass.services.async_call(DOMAIN, "import_history", data, blocking=True, return_response=True)


# --- export -------------------------------------------------------------------------------------------------------------------


async def test_the_export_writes_a_file_a_spreadsheet_opens(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    seed(loaded_entry)
    loaded_entry.runtime_data.engine.analysis_db["days"] = {days_ago(1).isoformat(): {"home": 10.0, "hours": 24}}
    hours, days = await export(hass)
    assert hours["rows"] == 2 and days["rows"] == 1
    assert "_history_hours_" in hours["file"] and "_history_days_" in days["file"]
    content = (config_dir / hours["file"]).read_bytes()
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), delimiter=";"))
    assert content.startswith(b"\xef\xbb\xbf") and rows[0][0] == "Start" and rows[0][3] == "Opladet (kWh)" and rows[1][3] == "1,500"
    assert not [name for name in names(config_dir) if name.endswith(".tmp")]


async def test_only_a_person_gets_a_link(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_admin_user) -> None:
    await async_setup_component(hass, "http", {})
    seed(loaded_entry)
    [file] = await export(hass)
    message = notification(hass, "export")
    assert file["file"] in message and "authSig" not in message and "href" not in message
    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True, context=Context(user_id=hass_admin_user.id))
    message = notification(hass, "export")
    assert f"/api/{DOMAIN}/history/{PREFIX}_history_hours_" in message and "authSig" in message
    assert "alle der kan se" in message  # who the link works for


async def test_the_download_needs_a_login_or_the_link_and_serves_only_exports(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_client_no_auth) -> None:
    await async_setup_component(hass, "http", {})
    seed(loaded_entry)
    [file] = await export(hass)
    name = file["file"].split("/")[-1]
    put(config_dir, "my_history.csv", "mine")
    (config_dir / "secrets.yaml").write_text("x", encoding="utf-8")
    client = await hass_client_no_auth()

    def signed(wanted: str) -> str:
        return async_sign_path(hass, f"/api/{DOMAIN}/history/{wanted}", datetime.timedelta(minutes=5), use_content_user=True)

    assert (await client.get(f"/api/{DOMAIN}/history/{name}")).status == 401
    download = await client.get(signed(name))
    assert download.status == 200
    assert download.headers["Content-Type"] == "text/csv; charset=utf-8" and download.headers["Cache-Control"] == "no-store"
    assert download.headers["Content-Disposition"] == f'attachment; filename="{name}"'
    assert await download.read() == (config_dir / file["file"]).read_bytes()
    for wanted in ("..%2Fsecrets.yaml", "..%2F..%2Fsecrets.yaml", "secrets.yaml", "my_history.csv", f"{name}.tmp",
                   name.replace(".csv", "_1.csv"), name.replace("20", "19", 1)):
        assert (await client.get(signed(wanted))).status == 404, wanted
    assert not history_files.HistoryDownloadView.pattern.fullmatch(f"{name}\n")


async def test_the_newest_exports_are_kept_and_other_files_are_left_alone(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    seed(loaded_entry)
    loaded_entry.runtime_data.engine.analysis_db["days"] = {days_ago(1).isoformat(): {"home": 10.0}}
    for kind in ("hours", "days"):
        for index in range(KEEP_EXPORTS + 2):
            put(config_dir, f"{PREFIX}_history_{kind}_20200101_00000{index}.csv", "")
    others = [f"other_{PREFIX}_history_hours_20200101_000000.csv", "my_history.csv", f"{PREFIX}_history_hours_mine.csv"]
    for name in others:
        put(config_dir, name, "")
    await export(hass)
    for kind in ("hours", "days"):
        own = [name for name in names(config_dir) if name.startswith(f"{PREFIX}_history_{kind}_2")]
        assert len(own) == KEEP_EXPORTS and "_2020" not in own[-1]
    assert set(others) <= set(names(config_dir))


async def test_an_empty_history_makes_no_file(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    with pytest.raises(ServiceValidationError) as raised:
        await export(hass)
    assert raised.value.translation_key == "history_empty"
    assert names(config_dir) == [] and notification(hass, "export") is None


async def test_a_file_that_can_not_be_written_is_told(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    seed(loaded_entry)
    with patch.object(history_files.os, "replace", side_effect=OSError(28, "No space left on device")):
        with pytest.raises(ServiceValidationError) as raised:
            await export(hass)
    assert raised.value.translation_key == "history_write_failed"
    assert raised.value.translation_placeholders == {"folder": HISTORY_DIR, "error": "No space left on device"}
    assert names(config_dir) == [] and notification(hass, "export") is None


# --- import -------------------------------------------------------------------------------------------------------------------


async def test_the_import_checks_first_and_then_adds_with_a_backup(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    seed(loaded_entry)
    engine = loaded_entry.runtime_data.engine

    def recorded() -> dict:
        return {when: (row["charged"]["kWh"], row["charged"]["cost"], row["discharged"]["kWh"]) for when, row in engine.charging_history_db.items()}

    own = recorded()
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)) + SMALL.format(day=days_ago(2)).split("\n", 1)[1])
    report = await import_history(hass, loaded_entry, file)
    assert report["dry_run"] is True and report["added"] == 2 and report["skipped"] == {"exists": 2} and report["backup"] is None
    assert engine.imported_history() == {} and names(config_dir, BACKUP_DIR) == []
    message = notification(hass, "import")
    assert "Rækker der kan importeres: 2" in message and "allerede har en historik: 2" in message and "Uden pris for opladningen: 1" in message
    assert "uden prøvekørsel" in message

    report = await import_history(hass, loaded_entry, f"{HISTORY_DIR}/{file}", dry_run=False)
    assert report["added"] == 2 and [report["backup"]] == [f"{BACKUP_DIR}/{name}" for name in names(config_dir, BACKUP_DIR)]
    assert report["backup"].endswith("_before_import.json")
    assert len(engine.imported_history()) == 2 and recorded() == own
    assert days_ago(10).strftime("%d/%m") in hass.states.get(f"sensor.{PREFIX}_charging_history").attributes["history"]
    assert "uden prøvekørsel" not in notification(hass, "import")
    # it is stored, and a second time there is nothing to add (and no other backup)
    await hass.async_block_till_done()
    assert (await import_history(hass, loaded_entry, file, dry_run=False))["added"] == 0
    assert len(names(config_dir, BACKUP_DIR)) == 1


async def test_the_imported_hours_are_stored_and_in_the_backup(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    from custom_components.battmind.utils.codec import decode

    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    await import_history(hass, loaded_entry, file, dry_run=False)
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    backup = history_files.json.loads((config_dir / response["files"][PREFIX]).read_text(encoding="utf-8"))
    stored = decode(backup["databases"]["analysis"])["imported_history"]
    assert sorted(when.hour for when in stored) == [2, 18]


async def test_one_wrong_row_imports_nothing(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    text = SMALL.format(day=days_ago(10)) + "".join(f"{days_ago(9)} {hour:02d}:00,2400,0\n" for hour in range(12))
    file = put(config_dir, "my_history.csv", text)
    report = await import_history(hass, loaded_entry, file)
    assert report["error_count"] == 12 and len(report["errors"]) == 10
    assert report["errors"][0].startswith('Linje 4, kolonne "charged_kwh": 2400 kWh er for meget')
    message = notification(hass, "import")
    assert "og 2 mere" in message and "uden prøvekørsel" not in message
    with pytest.raises(ServiceValidationError) as raised:
        await import_history(hass, loaded_entry, file, dry_run=False)
    assert raised.value.translation_key == "history_import_wrong" and "Linje 4" in raised.value.translation_placeholders["errors"]
    assert loaded_entry.runtime_data.engine.imported_history() == {} and names(config_dir, BACKUP_DIR) == []


async def test_without_a_backup_nothing_is_imported(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    with patch.object(history_files, "async_export", side_effect=OSError("disk full")):
        with pytest.raises(ServiceValidationError) as raised:
            await import_history(hass, loaded_entry, file, dry_run=False)
    assert raised.value.translation_key == "history_backup_failed"
    assert loaded_entry.runtime_data.engine.imported_history() == {}


@pytest.mark.parametrize(
    ("file", "key"),
    [
        ("../secrets.csv", "history_invalid_name"),
        ("..\\secrets.csv", "history_invalid_name"),
        ("sub/file.csv", "history_invalid_name"),
        ("C:/secrets.csv", "history_invalid_name"),
        ("secrets.yaml", "history_invalid_name"),
        (".csv", "history_invalid_name"),
        ("missing.csv", "history_file_not_found"),
        ("folder.csv", "history_file_not_found"),
        ("big.csv", "history_too_big"),
    ],
)
async def test_only_a_csv_file_of_the_folder_is_read(
        hass: HomeAssistant, config_dir: Path, loaded_entry, monkeypatch: pytest.MonkeyPatch, file: str, key: str) -> None:
    monkeypatch.setattr(history_files, "MAX_FILE_BYTES", 1000)
    (config_dir / "secrets.csv").write_text(SMALL.format(day=days_ago(10)), encoding="utf-8")
    put(config_dir, "big.csv", "x" * 1001)
    (config_dir / HISTORY_DIR / "folder.csv").mkdir()
    with pytest.raises(ServiceValidationError) as raised:
        await import_history(hass, loaded_entry, file)
    assert raised.value.translation_key == key


async def test_an_export_can_be_imported_after_the_history_is_gone(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    seed(loaded_entry)
    [file] = await export(hass)
    loaded_entry.runtime_data.engine.charging_history_db = {}
    report = await import_history(hass, loaded_entry, file["file"], dry_run=False)
    assert report["added"] == 2 and not report["ignored_columns"] and not report["unknown"]
    [again] = await export(hass)
    assert (config_dir / again["file"]).read_bytes() == (config_dir / file["file"]).read_bytes()


async def test_the_options_flow_shows_the_check_before_it_imports(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    async def start() -> dict:
        result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
        assert "import_history" in result["menu_options"]
        return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "import_history"})

    result = await start()
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "history_no_files"
    engine = loaded_entry.runtime_data.engine
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    put(config_dir, "wrong.csv", "start\n")
    put(config_dir, f"{PREFIX}_history_days_20260101_000000.csv", "")

    result = await start()
    [options] = [selector.config["options"] for selector in result["data_schema"].schema.values()]
    assert sorted(options) == ["my_history.csv", "wrong.csv"]  # the file per day can't be imported
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"file": file})
    assert result["step_id"] == "import_history_confirm" and "Rækker der kan importeres: 2" in result["description_placeholders"]["report"]
    assert engine.imported_history() == {}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "history_report"
    assert "Rækker tilføjet: 2" in result["description_placeholders"]["report"]
    assert len(engine.imported_history()) == 2 and len(names(config_dir, BACKUP_DIR)) == 1

    result = await start()
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"file": "wrong.csv"})
    assert result["reason"] == "history_report" and "charged_kwh, discharged_kwh" in result["description_placeholders"]["report"]


# --- one at a time, and whole --------------------------------------------------------------------------------------------------


def seed_both(entry) -> None:
    seed(entry)
    entry.runtime_data.engine.analysis_db["days"] = {days_ago(1).isoformat(): {"home": 10.0, "hours": 24}}


async def test_exports_at_the_same_time_get_their_own_files(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    seed_both(loaded_entry)
    exports = await asyncio.gather(*(export(hass) for _ in range(3)))
    files = [file["file"].split("/")[-1] for written in exports for file in written]
    assert len(set(files)) == 6 and sorted(files) == names(config_dir)
    for hours, days in exports:  # the two files of an export have the same time
        assert hours["file"].replace("_hours_", "_days_") == days["file"]


async def test_an_export_writes_both_files_or_none(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    seed_both(loaded_entry)
    before = {file["file"].split("/")[-1]: (config_dir / file["file"]).read_bytes() for file in await export(hass)}
    real = os.replace

    def replace(source, target):
        if "_days_" in str(target):
            raise OSError(28, "No space left on device")
        real(source, target)

    with patch.object(history_files.os, "replace", side_effect=replace):
        with pytest.raises(ServiceValidationError):
            await export(hass)
    assert {name: (config_dir / HISTORY_DIR / name).read_bytes() for name in names(config_dir)} == before


async def test_the_file_just_written_is_kept_when_the_clock_was_set_back(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    seed(loaded_entry)
    for index in range(KEEP_EXPORTS):
        put(config_dir, f"{PREFIX}_history_hours_29990101_00000{index}.csv", "")
    [file] = await export(hass)
    assert (config_dir / file["file"]).is_file() and len(names(config_dir)) == KEEP_EXPORTS


async def test_the_removal_of_the_entry_waits_for_the_export(hass: HomeAssistant, config_dir: Path, mock_entry) -> None:
    from .conftest import async_join_workers, set_source_states

    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    seed(mock_entry)
    coordinator = mock_entry.runtime_data
    release = block_worker(coordinator)
    exporting = hass.async_create_task(export(hass))
    await asyncio.sleep(0.05)
    removing = hass.async_create_task(hass.config_entries.async_remove(mock_entry.entry_id))
    await asyncio.sleep(0.05)
    assert not removing.done()
    release.set()
    [file] = await exporting
    await removing
    assert (config_dir / file["file"]).is_file()
    await async_join_workers(hass, coordinator)


def block_worker(coordinator) -> threading.Event:
    """Keep the worker thread busy until the event is set."""
    release = threading.Event()
    coordinator._executor.submit(release.wait, 10)
    return release


# --- the import that can't be finished -----------------------------------------------------------------------------------------


async def test_an_import_that_can_not_be_stored_is_told_and_undone(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    seed(loaded_entry)
    engine = loaded_entry.runtime_data.engine
    sensor = f"sensor.{PREFIX}_charging_history"
    before = (hass.states.get(sensor).attributes["history"], hass_storage.get(f"{DOMAIN}.{loaded_entry.entry_id}.analysis"))
    real = Store._async_write_data

    async def write(self, data) -> None:
        if self.key.endswith(".analysis"):
            raise WriteError("No space left on device")
        await real(self, data)

    # Home Assistant's own Store logs a file it can't write and goes on
    with patch.object(Store, "_async_write_data", write):
        with pytest.raises(ServiceValidationError) as raised:
            await import_history(hass, loaded_entry, file, dry_run=False)
    assert raised.value.translation_key == "history_not_stored"
    assert engine.imported_history() == {}
    assert (hass.states.get(sensor).attributes["history"], hass_storage.get(f"{DOMAIN}.{loaded_entry.entry_id}.analysis")) == before
    assert notification(hass, "import") is None
    # and it can be done again
    assert (await import_history(hass, loaded_entry, file, dry_run=False))["added"] == 2


async def test_a_reload_while_the_import_waits_is_a_clear_error(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    coordinator = loaded_entry.runtime_data
    release = block_worker(coordinator)
    importing = hass.async_create_task(import_history(hass, loaded_entry, file, dry_run=False))
    await asyncio.sleep(0.1)
    coordinator.unloaded = True
    coordinator._executor.shutdown(wait=False, cancel_futures=True)  # what the unload does
    release.set()
    with pytest.raises(ServiceValidationError) as raised:
        await importing
    assert raised.value.translation_key == "history_reloading"
    with pytest.raises(ServiceValidationError) as raised:
        await import_history(hass, loaded_entry, file)
    assert raised.value.translation_key == "history_reloading"


async def test_a_reload_waits_for_the_import_that_is_going_on(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    from .conftest import async_join_workers

    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    coordinator = loaded_entry.runtime_data
    release = block_worker(coordinator)
    importing = hass.async_create_task(import_history(hass, loaded_entry, file, dry_run=False))
    await asyncio.sleep(0.05)
    reloading = hass.async_create_task(hass.config_entries.async_reload(loaded_entry.entry_id))
    await asyncio.sleep(0.05)
    release.set()
    assert (await importing)["added"] == 2 and await reloading
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.runtime_data is not coordinator
    assert len(loaded_entry.runtime_data.engine.imported_history()) == 2
    await async_join_workers(hass, coordinator)


# --- the file that was checked is the one that is imported ---------------------------------------------------------------------


async def test_the_service_refuses_a_file_that_changed_after_the_check(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    checked = (await import_history(hass, loaded_entry, file))["file_hash"]
    put(config_dir, file, SMALL.format(day=days_ago(11)))
    with pytest.raises(ServiceValidationError) as raised:
        await import_history(hass, loaded_entry, file, dry_run=False, file_hash=checked)
    assert raised.value.translation_key == "history_file_changed"
    assert loaded_entry.runtime_data.engine.imported_history() == {} and names(config_dir, BACKUP_DIR) == []
    checked = (await import_history(hass, loaded_entry, file))["file_hash"]
    assert (await import_history(hass, loaded_entry, file, dry_run=False, file_hash=checked.upper()))["added"] == 2


async def test_configure_checks_a_changed_file_again(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    engine = loaded_entry.runtime_data.engine
    options = hass.config_entries.options
    result = await options.async_init(loaded_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "import_history"})
    result = await options.async_configure(result["flow_id"], {"file": file})
    assert result["description_placeholders"]["report"].count("ændret") == 0
    put(config_dir, file, SMALL.format(day=days_ago(11)) + f"{days_ago(12)} 05:00,1,0\n")
    result = await options.async_configure(result["flow_id"], {})
    report = result["description_placeholders"]["report"]
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "import_history_confirm"
    assert "ændret" in report and "Rækker der kan importeres: 3" in report and engine.imported_history() == {}
    result = await options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and len(engine.imported_history()) == 3


async def test_the_check_shows_the_period_and_the_sums(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    text = f"start,charged_kwh,discharged_kwh,charge_cost\n{days_ago(10)} 02:00,2,0,300\n{days_ago(8)} 18:00,0,1.5,\n"
    report = await import_history(hass, loaded_entry, put(config_dir, "my_history.csv", text))
    assert report["totals"]["charge_cost"] == 300.0 and report["totals"]["savings"] is None
    message = notification(hass, "import")
    assert f"{days_ago(10)}" in message and f"{days_ago(8)}" in message
    assert "2,0 kWh" in message and "1,5 kWh" in message and "300,00 kr (150,00 kr/kWh)" in message  # øre: seen before the import


async def test_the_currency_is_the_one_of_the_prices(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """Never Home Assistant's own setting: it is EUR here, as it is by default, and the prices are in kroner."""
    assert hass.config.currency == "EUR"
    row = f"{days_ago(10)} 02:00,2,0,3\n"
    for unit, wrong in (("kr", 0), ("DKK", 0), ("EUR", 1), ("€", 1), ("SEK", 0), ("øre", 1)):  # (the sensor only says "kr")
        file = put(config_dir, "my_history.csv", f"start,charged_kwh,discharged_kwh,Charging cost ({unit})\n{row}")
        assert (await import_history(hass, loaded_entry, file))["error_count"] == wrong, unit


async def test_the_header_has_the_currency_of_the_prices(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    async def money() -> str:
        [file] = await export(hass)
        return (config_dir / file["file"]).read_text(encoding="utf-8-sig").splitlines()[0].split(";")[7]

    seed(loaded_entry)
    assert await money() == "Pris for opladning (kr)"
    hass.states.async_set(PRICE, "1.2", {**hass.states.get(PRICE).attributes, "unit_of_measurement": "EUR/kWh"})
    assert await money() == "Pris for opladning (€)"
    hass.states.async_set(PRICE, "1.2", {**hass.states.get(PRICE).attributes, "unit_of_measurement": None})
    assert await money() == "Pris for opladning"  # not known: none is named


async def test_only_an_administrator_downloads_the_history(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_client, hass_client_no_auth, hass_read_only_access_token) -> None:
    await async_setup_component(hass, "http", {})
    seed(loaded_entry)
    [file] = await export(hass)
    url = f"/api/{DOMAIN}/history/{file['file'].split('/')[-1]}"
    assert (await (await hass_client()).get(url)).status == 200
    assert (await (await hass_client(hass_read_only_access_token)).get(url)).status == 401
    token = hass.auth.async_validate_access_token(hass_read_only_access_token)
    signed = async_sign_path(hass, url, datetime.timedelta(minutes=5), refresh_token_id=token.id)
    assert (await (await hass_client_no_auth()).get(signed)).status == 401


@pytest.mark.parametrize("file_hash", ["", " ", "abc", "g" * 64, "a" * 65])
async def test_a_hash_that_is_none_is_refused(hass: HomeAssistant, config_dir: Path, loaded_entry, file_hash: str) -> None:
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    with pytest.raises(vol.Invalid):
        await import_history(hass, loaded_entry, file, dry_run=False, file_hash=file_hash)
    # and not only by the service
    with pytest.raises(HomeAssistantError) as raised:
        await history_files.async_import_history(hass, loaded_entry.runtime_data, file, False, file_hash)
    assert raised.value.translation_key == "history_file_changed"
    assert loaded_entry.runtime_data.engine.imported_history() == {}


async def test_the_check_shows_the_cost_without_solar_and_battery(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    text = f"start,charged_kwh,discharged_kwh,cost_without\n{days_ago(10)} 02:00,2,0,24100\n{days_ago(8)} 18:00,0,1.5,\n"
    await import_history(hass, loaded_entry, put(config_dir, "my_history.csv", text))
    assert "Pris uden solceller og batteri: 24100,00 kr + ?" in notification(hass, "import")


@pytest.mark.parametrize(("unit", "refused"), [
    ("kr/kWh", {"EUR", "€", "øre"}), ("kr./kWh", {"EUR", "€", "øre"}), ("DKK/kWh", {"SEK", "NOK", "ISK", "EUR", "€", "øre"}),
    ("SEK/kWh", {"DKK", "NOK", "ISK", "EUR", "€", "øre"}), ("EUR/kWh", {"kr", "DKK", "SEK", "NOK", "ISK", "øre"}),
])
async def test_a_bare_kr_is_any_krone(hass: HomeAssistant, config_dir: Path, loaded_entry, unit: str, refused: set[str]) -> None:
    hass.states.async_set(PRICE, "1.2", {**hass.states.get(PRICE).attributes, "unit_of_measurement": unit})
    for ha_currency in ("EUR", "SEK"):
        hass.config.currency = ha_currency
        currency = history_files.price_currency(hass, loaded_entry.runtime_data)
        names = ("kr", "DKK", "SEK", "NOK", "ISK", "EUR", "€", "øre")
        assert {name for name in names if not currency.accepts(name)} == refused, ha_currency


# --- an unload or a removal while a job hangs, or the disk is slow ---------------------------------------------------------------


@pytest.fixture
def short_limit():
    with patch("custom_components.battmind.coordinator.history_import.HISTORY_UNLOAD_SECONDS", 0.2):
        yield


async def start_hanging_import(hass: HomeAssistant, config_dir: Path, entry, phase: str) -> tuple[asyncio.Task, threading.Event]:
    """An import that waits for the worker thread, or whose own job hangs in it, until the event is set."""
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    coordinator = entry.runtime_data
    if phase == "queued":
        release, hanging = block_worker(coordinator), threading.Event()
        hanging.set()
    else:
        release, hanging, real = threading.Event(), threading.Event(), coordinator.engine.import_history

        def hang(*, rows=(), write=False):
            if write:
                hanging.set()
                release.wait(20)
            return real(rows=rows, write=write)

        coordinator.engine.import_history = hang
    importing = hass.async_create_task(import_history(hass, entry, file, dry_run=False))
    await asyncio.sleep(0.05)
    assert await asyncio.to_thread(hanging.wait, 5)
    return importing, release


@pytest.mark.parametrize("phase", ["queued", "writing"])
async def test_a_reload_does_not_wait_forever_for_a_job_that_hangs(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, short_limit, phase: str) -> None:
    from .conftest import async_join_workers

    coordinator = loaded_entry.runtime_data
    importing, release = await start_hanging_import(hass, config_dir, loaded_entry, phase)
    try:
        async with asyncio.timeout(8):
            assert await hass.config_entries.async_reload(loaded_entry.entry_id)
        with pytest.raises(ServiceValidationError) as raised:
            async with asyncio.timeout(2):
                await importing
        assert raised.value.translation_key == "history_reloading"
    finally:
        release.set()
    await async_join_workers(hass, coordinator)
    await hass.async_block_till_done(wait_background_tasks=True)
    # what the thread finished afterwards is in no database, and the new one works
    assert loaded_entry.runtime_data is not coordinator and loaded_entry.runtime_data.engine.imported_history() == {}
    assert "imported_history" not in hass_storage[f"{DOMAIN}.{loaded_entry.entry_id}.analysis"]["data"]
    assert (await import_history(hass, loaded_entry, "my_history.csv", dry_run=False))["added"] == 2


@pytest.mark.parametrize("ending", ["reload", "remove"])
async def test_a_file_that_is_being_written_is_waited_for(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, short_limit, ending: str) -> None:
    from .conftest import async_join_workers

    coordinator = loaded_entry.runtime_data
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    real, writing, go_on = Store._async_write_data, asyncio.Event(), asyncio.Event()

    async def write(self, data) -> None:
        if self.key.endswith(".analysis"):
            writing.set()
            await go_on.wait()
        await real(self, data)

    with patch.object(Store, "_async_write_data", write):
        importing = hass.async_create_task(import_history(hass, loaded_entry, file, dry_run=False))
        async with asyncio.timeout(5):
            await writing.wait()
        entries = hass.config_entries
        leaving = hass.async_create_task(getattr(entries, f"async_{ending}")(loaded_entry.entry_id))
        await asyncio.sleep(0.6)
        try:
            assert not leaving.done() and f"{DOMAIN}.{loaded_entry.entry_id}.analysis" in hass_storage
        finally:
            go_on.set()
        assert (await importing)["added"] == 2  # stored, and told so
        await leaving
    await async_join_workers(hass, coordinator)
    await hass.async_block_till_done(wait_background_tasks=True)
    if ending == "reload":
        assert len(loaded_entry.runtime_data.engine.imported_history()) == 2
    else:
        assert not [key for key in hass_storage if loaded_entry.entry_id in key and key.endswith(".analysis")]


async def test_a_removal_does_not_wait_forever_and_nothing_is_written_after_it(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, short_limit) -> None:
    from .conftest import async_join_workers

    coordinator = loaded_entry.runtime_data
    importing, release = await start_hanging_import(hass, config_dir, loaded_entry, "writing")
    try:
        async with asyncio.timeout(8):
            await hass.config_entries.async_remove(loaded_entry.entry_id)
        with pytest.raises(ServiceValidationError):
            async with asyncio.timeout(2):
                await importing
    finally:
        release.set()
    await async_join_workers(hass, coordinator)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not [key for key in hass_storage if loaded_entry.entry_id in key and key.endswith(".analysis")]


async def test_a_reload_while_an_import_is_taken_back_leaves_the_file_from_before(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, short_limit) -> None:
    from .conftest import async_join_workers

    coordinator = loaded_entry.runtime_data
    file = put(config_dir, "my_history.csv", SMALL.format(day=days_ago(10)))
    release, hanging, real = threading.Event(), threading.Event(), Store._async_write_data
    coordinator.engine.restore_imported_history = lambda before: (hanging.set(), release.wait(20))

    async def write(self, data) -> None:
        if self.key.endswith(".analysis") and not hanging.is_set():
            raise WriteError("No space left on device")
        await real(self, data)

    try:
        with patch.object(Store, "_async_write_data", write):
            importing = hass.async_create_task(import_history(hass, loaded_entry, file, dry_run=False))
            assert await asyncio.to_thread(hanging.wait, 5)
            async with asyncio.timeout(8):
                assert await hass.config_entries.async_reload(loaded_entry.entry_id)
            with pytest.raises(ServiceValidationError) as raised:
                await importing
        assert raised.value.translation_key == "history_reloading"
    finally:
        release.set()
    await async_join_workers(hass, coordinator)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.runtime_data.engine.imported_history() == {}
    assert "imported_history" not in hass_storage[f"{DOMAIN}.{loaded_entry.entry_id}.analysis"]["data"]
