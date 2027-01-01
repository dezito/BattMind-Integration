"""Export / import of the BattMind data (management/backup.py)."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers.restore_state import StoredState
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import mock_restore_cache

from custom_components.battmind.management import backup
from custom_components.battmind.management.backup import BACKUP_DIR, async_get_stored_state
from custom_components.battmind.const import CONF_ENTITY_PREFIX, DOMAIN
from custom_components.battmind.engine.analysis.helpers import ANALYSIS_BACKFILL_VERSION, BILL_BACKFILL_KEY, BILL_BACKFILL_VERSION

from .conftest import PREFIX, async_join_workers, async_unload_and_join, form_defaults, start_battery_flow

SWITCH = f"switch.{PREFIX}_cheapest_hour_fill_up"
NUMBER = f"number.{PREFIX}_cheap_price_periods"


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    """The backups are written to <config>/battmind_backups, keep them out of the shared test config."""
    hass.config.config_dir = str(tmp_path)
    return tmp_path / BACKUP_DIR


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_stored_state_of_an_unloaded_entity(hass: HomeAssistant) -> None:
    mock_restore_cache(hass, [State(SWITCH, "on")])
    assert async_get_stored_state(hass, SWITCH).state.state == "on"
    assert async_get_stored_state(hass, NUMBER) is None


@pytest.mark.parametrize("api", ["async_get_stored_state", "last_states"])
async def test_stored_state_supports_both_restore_state_apis(hass: HomeAssistant, monkeypatch, api: str) -> None:
    """HA 2026.11 replaced RestoreStateData.last_states with async_get_stored_state."""
    stored = StoredState(State(SWITCH, "on"), None, dt_util.utcnow())
    states = {SWITCH: stored}
    data = SimpleNamespace(async_get_stored_state=states.get) if api == "async_get_stored_state" else SimpleNamespace(last_states=states)
    monkeypatch.setattr(backup, "async_get_restore_data", lambda hass: data)
    assert async_get_stored_state(hass, SWITCH) is stored
    assert async_get_stored_state(hass, NUMBER) is None


async def test_export_and_import_service(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    entry_id = loaded_entry.entry_id
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": NUMBER, "value": 4}, blocking=True)

    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    file = response["files"][PREFIX]
    backup = json.loads((config_dir.parent / file).read_text(encoding="utf-8"))
    assert backup["integration"] == DOMAIN
    assert backup["settings"]["switch.cheapest_hour_fill_up"] == "on"
    assert float(backup["settings"]["number.cheap_price_periods"]) == 4
    assert set(backup["databases"]) == {"charging_history", "power_values", "kwh_avg_prices", "solar_available", "analysis"}

    # change the data, then import the backup again
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": NUMBER, "value": 2}, blocking=True)
    hass_storage[f"{DOMAIN}.{entry_id}.solar_available"]["data"] = {}
    old_coordinator = loaded_entry.runtime_data
    await hass.services.async_call(
        DOMAIN, "import_data", {"config_entry_id": entry_id, "file": file}, blocking=True
    )
    await _settle(hass)
    await async_join_workers(hass, old_coordinator)

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert loaded_entry.runtime_data is not old_coordinator
    assert hass.states.get(SWITCH).state == "on"
    assert float(hass.states.get(NUMBER).state) == 4
    assert hass_storage[f"{DOMAIN}.{entry_id}.solar_available"]["data"] == backup["databases"]["solar_available"]
    # the replaced data was exported first
    assert any(name.endswith("_before_import.json") for name in (p.name for p in config_dir.iterdir()))


async def test_the_storm_from_wind_gusts_and_the_fixed_cost_are_in_the_backup(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    number = f"number.{PREFIX}_month_fixed_cost"
    gusts = {"storm_gust_entity_id": "weather.home", "storm_gust_limit": 22.5}
    hass.config_entries.async_update_entry(loaded_entry, options={**loaded_entry.options, **gusts})
    await _settle(hass)
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 120}, blocking=True)
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 0}, blocking=True)
    hass.config_entries.async_update_entry(loaded_entry, options={key: value for key, value in loaded_entry.options.items() if key not in gusts})
    await _settle(hass)
    old_coordinator = loaded_entry.runtime_data
    chosen = {"config_entry_id": loaded_entry.entry_id, "file": response["files"][PREFIX], "restore_configuration": True}
    await hass.services.async_call(DOMAIN, "import_data", chosen, blocking=True)
    await _settle(hass)
    await async_join_workers(hass, old_coordinator)
    assert gusts.items() <= loaded_entry.options.items()
    assert float(hass.states.get(number).state) == 120.0


async def test_a_restore_makes_the_bills_since_the_backup_and_never_reads_the_year_again(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """The bills of the days since are not in the backup. The energy of its days is kept: read again, a sensor without statistics (another
    inverter) would count as 0."""
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / response["files"][PREFIX]
    stored = json.loads(path.read_text(encoding="utf-8"))
    day = (dt_util.now().date() - timedelta(days=9)).isoformat()
    stored["databases"]["analysis"] = {
        "days": {day: {"final": True, "statistics": True, "solar": 12.0, "charged": 5.0, "bill": {"n": 24, "paid": 5.0, "earned": 0.0}}}, "hours": {}, "backfilled": ANALYSIS_BACKFILL_VERSION, BILL_BACKFILL_KEY: BILL_BACKFILL_VERSION,
    }
    path.write_text(json.dumps(stored), encoding="utf-8")
    old_coordinator = loaded_entry.runtime_data
    await hass.services.async_call(DOMAIN, "import_data", {"config_entry_id": loaded_entry.entry_id, "file": response["files"][PREFIX]}, blocking=True)
    await _settle(hass)
    await async_join_workers(hass, old_coordinator)
    engine = loaded_entry.runtime_data.engine
    assert engine is not old_coordinator.engine and engine.analysis_db["days"][day]["bill"]["paid"] == 5.0
    assert engine.analysis_db["days"][day]["solar"] == 12.0 and engine.analysis_db["days"][day]["charged"] == 5.0
    assert engine.analysis_backfilled() and not engine.month_bill_backfilled()


async def test_import_rejects_unknown_file(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "import_data", {"config_entry_id": loaded_entry.entry_id, "file": "../secrets.json"}, blocking=True
        )
    assert loaded_entry.state is ConfigEntryState.LOADED


def _write_backup(folder: Path, name: str, **fields) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    content = {"integration": DOMAIN, "title": name, "created": "2026-11-01T10:00:00+01:00", "options": {}, "databases": {}, **fields}
    (folder / name).write_text(json.dumps(content), encoding="utf-8")


@pytest.mark.parametrize("value", [2, 0, "1", True, None, 1.5], ids=["newer", "zero", "text", "bool", "null", "fraction"])
async def test_import_refuses_a_format_it_can_not_read(hass: HomeAssistant, config_dir: Path, loaded_entry, value) -> None:
    """A newer BattMind may store the data in another way: nothing is replaced and nothing is exported first."""
    _write_backup(config_dir, "newer.json", format=value, databases={"solar_available": {}})
    coordinator = loaded_entry.runtime_data
    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call(
            DOMAIN, "import_data", {"config_entry_id": loaded_entry.entry_id, "file": "newer.json"}, blocking=True
        )
    assert raised.value.translation_key == "backup_unsupported_format"
    assert loaded_entry.state is ConfigEntryState.LOADED and loaded_entry.runtime_data is coordinator
    assert [path.name for path in config_dir.iterdir()] == ["newer.json"]


def test_only_backups_with_a_readable_format_are_offered(tmp_path: Path, caplog) -> None:
    _write_backup(tmp_path, "current.json", format=backup.BACKUP_FORMAT)
    _write_backup(tmp_path, "without.json")  # a file without the field is read as the first format
    _write_backup(tmp_path, "newer.json", format=backup.BACKUP_FORMAT + 1)
    assert set(backup.list_backups(str(tmp_path))) == {"current.json", "without.json"}
    assert "newer.json" in caplog.text  # why it is not in the list


async def test_import_requires_admin(
    hass: HomeAssistant, config_dir: Path, loaded_entry, hass_read_only_user: User
) -> None:
    """import_data replaces the databases and options, so only administrators may call it."""
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    file = next(iter(response["files"].values()))
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "import_data",
            {"config_entry_id": loaded_entry.entry_id, "file": file},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert not any(name.endswith("_before_import.json") for name in (p.name for p in config_dir.iterdir()))


async def test_deleted_entry_is_restored_by_the_config_flow(
    hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage
) -> None:
    entry_id = loaded_entry.entry_id
    await hass.services.async_call("number", "set_value", {"entity_id": NUMBER, "value": 4}, blocking=True)
    databases = {name: hass_storage[f"{DOMAIN}.{entry_id}.{name}"]["data"] for name in ("power_values", "solar_available")}
    coordinator = loaded_entry.runtime_data
    await hass.config_entries.async_remove(entry_id)
    await _settle(hass)
    await async_join_workers(hass, coordinator)

    backups = [p.name for p in config_dir.iterdir()]
    assert len(backups) == 1 and backups[0].endswith("_deleted.json")
    assert f"{DOMAIN}.{entry_id}.power_values" not in hass_storage

    hass.config.country = "DE"  # the backup shows its own country (Denmark), not the one of Home Assistant
    result = await start_battery_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ENTITY_PREFIX: "restored", "language": "da"})
    assert result["step_id"] == "restore_backup"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"backup": backups[0]})
    # the pages are prefilled with the configuration of the backup
    assert result["step_id"] == "battery_entities"
    while result["type"] is FlowResultType.FORM:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form_defaults(result))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await _settle(hass)

    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert "restore_backup" not in entry.data  # only restored once
    assert entry.options["price_country"] == "DK"  # the backup keeps its own country: the country page shows it, not the country of Home Assistant
    assert float(hass.states.get("number.restored_cheap_price_periods").state) == 4
    for name, data in databases.items():
        assert hass_storage[f"{DOMAIN}.{entry.entry_id}.{name}"]["data"] == data
    await async_unload_and_join(hass, entry)


async def test_options_flow_export_and_import(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    exported = hass.states.get(NUMBER).state
    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    assert "backup" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "backup"})
    assert result["step_id"] == "backup"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"backup": "export"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "backup_exported"
    name = result["description_placeholders"]["file"].split("/")[-1]

    await hass.services.async_call("number", "set_value", {"entity_id": NUMBER, "value": 5}, blocking=True)
    old_coordinator = loaded_entry.runtime_data
    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "backup"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"backup": name})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "backup_imported"
    await _settle(hass)
    await async_join_workers(hass, old_coordinator)
    assert hass.states.get(NUMBER).state == exported != "5.0"


async def test_restoring_an_old_backup_does_not_bring_back_the_removed_testing_mode(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """The configuration of a backup from before the removal may hold testing_mode; it is not restored."""
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / response["files"][PREFIX]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data["options"], dict)
    data["options"]["testing_mode"] = True
    path.write_text(json.dumps(data), encoding="utf-8")

    old_coordinator = loaded_entry.runtime_data
    await backup.async_import(hass, loaded_entry, path.name, restore_configuration=True)
    await _settle(hass)
    await async_join_workers(hass, old_coordinator)
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert "testing_mode" not in loaded_entry.options


MAX_AGE = f"number.{PREFIX}_powerwall_max_hours_old"


@pytest.mark.parametrize(("stored", "expected"), [("6", 12.0), ("1", 12.0), ("24", 24.0), ("100", 72.0)])
async def test_stored_max_age_is_kept_inside_the_limits_of_the_entity(hass: HomeAssistant, mock_entry, stored: str, expected: float) -> None:
    """A value stored by an older version (the minimum was 1 h, now 12 h) is raised to the minimum on restore."""
    from .conftest import set_source_states

    mock_restore_cache(hass, [State(MAX_AGE, stored)])
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await _settle(hass)
    assert float(hass.states.get(MAX_AGE).state) == expected
    await async_unload_and_join(hass, mock_entry)


async def test_imported_max_age_is_kept_inside_the_limits_of_the_entity(hass: HomeAssistant) -> None:
    """The first value of a new entry (e.g. imported from the PyScript version) is raised to the minimum of 12 h too."""
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import MOCK_OPTIONS, set_source_states

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"BattMind ({PREFIX})",
        data={CONF_ENTITY_PREFIX: PREFIX, "legacy_prefix": None, "initial_settings": {"powerwall_max_hours_old": 6}},
        options=dict(MOCK_OPTIONS),
    )
    set_source_states(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert float(hass.states.get(MAX_AGE).state) == 12.0
    await async_unload_and_join(hass, entry)


async def test_restoring_an_old_backup_without_a_country_puts_the_entry_in_denmark(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """A backup from before the country existed is in Denmark: the country the entry has now is not kept for it."""
    first = loaded_entry.runtime_data
    hass.config_entries.async_update_entry(loaded_entry, options={**loaded_entry.options, "price_country": "DE"})
    await _settle(hass)
    await async_join_workers(hass, first)
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / response["files"][PREFIX]
    data = json.loads(path.read_text(encoding="utf-8"))
    data["options"].pop("price_country", None)
    path.write_text(json.dumps(data), encoding="utf-8")

    old_coordinator = loaded_entry.runtime_data
    await backup.async_import(hass, loaded_entry, path.name, restore_configuration=True)
    await _settle(hass)
    await async_join_workers(hass, old_coordinator)
    assert loaded_entry.options["price_country"] == "DK"


@pytest.mark.parametrize(("stored", "expected"), [(15, 56), (15.0, 56), (20, 20), (56, 56)])
async def test_an_entry_of_options_version_1_gets_8_weeks_of_consumption_history(hass: HomeAssistant, stored, expected) -> None:
    """The old default of 15 days becomes 56 (the forecast reads the same weekday); any other value is the user's and stays."""
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import MOCK_OPTIONS, set_source_states

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"BattMind ({PREFIX})",
        data={CONF_ENTITY_PREFIX: PREFIX, "legacy_prefix": None, "initial_settings": {}},
        options={**MOCK_OPTIONS, "power_values_db_data_to_save": stored},
        version=1,
        minor_version=1,
    )
    set_source_states(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert (entry.version, entry.minor_version) == (1, 2)
    assert entry.options["power_values_db_data_to_save"] == expected
    assert entry.runtime_data.config["database"]["power_values_db_data_to_save"] == expected
    await async_unload_and_join(hass, entry)


async def test_an_entry_of_options_version_2_keeps_a_15_chosen_by_the_user(hass: HomeAssistant) -> None:
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import MOCK_OPTIONS, set_source_states

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"BattMind ({PREFIX})",
        data={CONF_ENTITY_PREFIX: PREFIX, "legacy_prefix": None, "initial_settings": {}},
        options={**MOCK_OPTIONS, "power_values_db_data_to_save": 15},
        version=1,
        minor_version=2,
    )
    set_source_states(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert entry.options["power_values_db_data_to_save"] == 15
    await async_unload_and_join(hass, entry)


async def test_an_entry_of_a_newer_minor_version_loads_unchanged(hass: HomeAssistant) -> None:
    """A downgrade: options written by a newer minor version are read as they are."""
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import MOCK_OPTIONS, set_source_states

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"BattMind ({PREFIX})",
        data={CONF_ENTITY_PREFIX: PREFIX, "legacy_prefix": None, "initial_settings": {}},
        options={**MOCK_OPTIONS, "power_values_db_data_to_save": 15},
        version=1,
        minor_version=3,
    )
    set_source_states(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert (entry.minor_version, entry.options["power_values_db_data_to_save"]) == (3, 15)
    await async_unload_and_join(hass, entry)


async def test_the_backup_of_an_entry_not_migrated_yet_holds_its_options_in_the_new_form(hass: HomeAssistant, config_dir: Path) -> None:
    """An entry of options version 1 that was never loaded (disabled, then deleted) is exported with 56 days, as version 2."""
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import MOCK_OPTIONS

    entry = MockConfigEntry(
        domain=DOMAIN, title=f"BattMind ({PREFIX})", data={CONF_ENTITY_PREFIX: PREFIX},
        options={**MOCK_OPTIONS, "power_values_db_data_to_save": 15}, version=1, minor_version=1,
    )
    entry.add_to_hass(hass)
    name = await backup.async_export(hass, entry, "deleted")
    data = json.loads((config_dir / name).read_text(encoding="utf-8"))
    assert data["options_version"] == 2
    assert data["options"]["power_values_db_data_to_save"] == 56
    assert entry.options["power_values_db_data_to_save"] == 15  # the entry itself is not changed


async def test_an_entry_of_a_newer_major_version_is_not_loaded(hass: HomeAssistant) -> None:
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import MOCK_OPTIONS

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ENTITY_PREFIX: PREFIX}, options=dict(MOCK_OPTIONS), version=2)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


@pytest.mark.parametrize(("options_version", "expected"), [(None, 56), (1, 56), (2, 15)])
async def test_a_backup_restores_15_days_only_when_it_was_written_with_options_version_2(
    hass: HomeAssistant, config_dir: Path, loaded_entry, options_version, expected
) -> None:
    """A backup written before "options_version" existed holds the old default; a newer one holds what the user chose."""
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / response["files"][PREFIX]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["options_version"] == 2  # every new backup says it
    data["options"]["power_values_db_data_to_save"] = 15
    if options_version is None:
        del data["options_version"]
    else:
        data["options_version"] = options_version
    path.write_text(json.dumps(data), encoding="utf-8")

    old_coordinator = loaded_entry.runtime_data
    await backup.async_import(hass, loaded_entry, path.name, restore_configuration=True)
    await _settle(hass)
    await async_join_workers(hass, old_coordinator)
    assert loaded_entry.options["power_values_db_data_to_save"] == expected


@pytest.mark.parametrize(("backup_data", "expected"), [
    ({"options": {"power_values_db_data_to_save": 15}}, 56),
    ({"options": {"power_values_db_data_to_save": 15}, "options_version": 2}, 15),
    ({"options": {"power_values_db_data_to_save": 15}, "options_version": True}, 56),  # not a version: the oldest
    ({"options": {"power_values_db_data_to_save": 30}}, 30),
])
def test_backup_options_are_made_current(backup_data: dict, expected) -> None:
    assert backup.backup_options(backup_data)["power_values_db_data_to_save"] == expected


def test_backup_options_without_options_are_empty() -> None:
    assert backup.backup_options({}) == {} == backup.backup_options({"options": None})
