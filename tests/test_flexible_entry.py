"""A flexible load as its own config entry: the first menu, the page and its checks, the prefix, the options flow, and the
entry type helpers (the contract key Cable Juice Planner reads)."""
from __future__ import annotations

import datetime

import pytest

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import (
    CONF_ENTITY_PREFIX,
    CONF_FLEXIBLE_LOAD,
    DOMAIN,
    FLEXIBLE_DEFAULTS,
    SITE_DEFAULTS,
    is_battery_entry,
    is_flexible_entry,
    is_site_entry,
)
from custom_components.battmind.utils.flexible_options import flexible_errors, flexible_options, flexible_settings, parse_time

from .conftest import form_defaults, start_battery_flow


@pytest.fixture(autouse=True)
async def component(hass: HomeAssistant) -> None:
    """BattMind's component set up first: a flexible load made by the flow is then set up alone, not the (unconfigured) batteries
    of these tests too."""
    assert await async_setup_component(hass, DOMAIN, {})


def _battery(hass: HomeAssistant, prefix: str = "bmtest", title: str = "BattMind (bmtest)") -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title=title, data={CONF_ENTITY_PREFIX: prefix, "legacy_prefix": None, "initial_settings": {}})
    entry.add_to_hass(hass)
    return entry


def _site(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options=dict(SITE_DEFAULTS))
    entry.add_to_hass(hass)
    return entry


def _flexible(hass: HomeAssistant, battery: MockConfigEntry, prefix: str = "pool", **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="BattMind – Pool pump",
        data={CONF_FLEXIBLE_LOAD: True, CONF_ENTITY_PREFIX: prefix},
        options={**FLEXIBLE_DEFAULTS, "name": "Pool pump", "battery_entry_id": battery.entry_id, **options},
    )
    entry.add_to_hass(hass)
    return entry


async def _menu(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})


async def _flexible_page(hass: HomeAssistant):
    result = await _menu(hass)
    assert result["type"] is FlowResultType.MENU and "flexible_load" in result["menu_options"]
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "flexible_load"})


# --------------------------------------------------------------------------- #
# The entry types (Cable Juice Planner counts every entry that is neither the site nor a flexible load as a battery)
# --------------------------------------------------------------------------- #


def test_the_contract_key_and_the_entry_types() -> None:
    assert CONF_FLEXIBLE_LOAD == "flexible_load"  # read by Cable Juice Planner: never rename
    battery = MockConfigEntry(domain=DOMAIN, data={CONF_ENTITY_PREFIX: "bmtest"})
    site = MockConfigEntry(domain=DOMAIN, data={"site": True})
    flexible = MockConfigEntry(domain=DOMAIN, data={"flexible_load": True, CONF_ENTITY_PREFIX: "pool"})
    assert [is_battery_entry(entry) for entry in (battery, site, flexible)] == [True, False, False]
    assert [is_flexible_entry(entry) for entry in (battery, site, flexible)] == [False, False, True]
    assert [is_site_entry(entry) for entry in (battery, site, flexible)] == [False, True, False]


# --------------------------------------------------------------------------- #
# The first menu
# --------------------------------------------------------------------------- #


async def test_without_a_battery_the_menu_has_no_flexible_load(hass: HomeAssistant) -> None:
    result = await _menu(hass)
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["battery", "site"]


async def test_with_a_battery_the_menu_offers_a_flexible_load(hass: HomeAssistant) -> None:
    _battery(hass)
    result = await _menu(hass)
    assert result["menu_options"] == ["battery", "site", "flexible_load"]


async def test_with_the_site_and_a_battery_the_menu_has_the_battery_and_the_flexible_load(hass: HomeAssistant) -> None:
    _battery(hass)
    _site(hass)
    result = await _menu(hass)
    assert result["menu_options"] == ["battery", "flexible_load"]


async def test_with_only_the_site_the_battery_page_comes_at_once(hass: HomeAssistant) -> None:
    _site(hass)
    result = await _menu(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "battery"


async def test_a_battery_removed_while_the_menu_is_open_aborts_with_a_reason(hass: HomeAssistant) -> None:
    battery = _battery(hass)
    result = await _menu(hass)
    assert "flexible_load" in result["menu_options"]
    await hass.config_entries.async_remove(battery.entry_id)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "flexible_load"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "no_battery"


# --------------------------------------------------------------------------- #
# The page
# --------------------------------------------------------------------------- #


async def test_a_new_flexible_load_defaults_to_the_whole_day_and_the_first_battery(hass: HomeAssistant) -> None:
    battery = _battery(hass)
    result = await _flexible_page(hass)
    assert result["step_id"] == "flexible_load"
    values = form_defaults(result)
    assert values["battery_entry_id"] == battery.entry_id
    assert values["window_start"] == values["window_end"] == "00:00"
    assert values["hours"] == 2.0 and values["min_run_minutes"] == 0 and values["max_starts"] == 0 and values["contiguous"] is False
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**values, CONF_ENTITY_PREFIX: " Pool ", "name": "Pool pump", "window_start": "00:00:00", "window_end": "00:00:00"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "BattMind – Pool pump"
    assert result["data"] == {"flexible_load": True, CONF_ENTITY_PREFIX: "pool"}
    assert result["options"] == {
        "name": "Pool pump",
        "battery_entry_id": battery.entry_id,
        "hours": 2.0,
        "window_start": "00:00",
        "window_end": "00:00",
        "min_run_minutes": 0,
        "contiguous": False,
        "max_starts": 0,
        "running_entity_id": "",
    }
    await hass.async_block_till_done()


async def test_several_flexible_loads_are_allowed_each_with_its_own_prefix(hass: HomeAssistant) -> None:
    battery = _battery(hass)
    _flexible(hass, battery, "pool")
    result = await _flexible_page(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**form_defaults(result), CONF_ENTITY_PREFIX: "water_heater", "name": "Water heater", "hours": 3, "max_starts": 2.0}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["options"]["max_starts"] == 2
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("prefix", "error"),
    [
        ("1pool", "invalid_prefix"),
        ("pool-pump", "invalid_prefix"),
        ("bmtest", "prefix_in_use"),  # the battery's
        ("pool", "prefix_in_use"),  # another flexible load's
        ("spa", "prefix_entities_exist"),  # entities of something else
    ],
)
async def test_the_prefix_is_checked_against_every_entry_and_existing_entities(hass: HomeAssistant, prefix: str, error: str) -> None:
    battery = _battery(hass)
    _flexible(hass, battery, "pool")
    hass.states.async_set("binary_sensor.spa_run_now", "off")
    result = await _flexible_page(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**form_defaults(result), CONF_ENTITY_PREFIX: prefix, "name": "Spa"})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {CONF_ENTITY_PREFIX: error}


async def test_a_new_battery_cannot_take_a_flexible_loads_prefix(hass: HomeAssistant) -> None:
    battery = _battery(hass)
    _flexible(hass, battery, "pool")
    result = await start_battery_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ENTITY_PREFIX: "pool", "language": "en"})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {CONF_ENTITY_PREFIX: "prefix_in_use"}


@pytest.mark.parametrize(
    ("changes", "errors"),
    [
        ({"name": "  "}, {"name": "name_required"}),
        ({"hours": 0.3}, {"hours": "invalid_hours"}),
        ({"window_start": "22:00:00", "window_end": "02:00:00", "hours": 5}, {"hours": "window_too_short"}),
    ],
)
async def test_settings_that_cannot_be_planned_are_refused(hass: HomeAssistant, changes: dict, errors: dict) -> None:
    _battery(hass)
    result = await _flexible_page(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**form_defaults(result), CONF_ENTITY_PREFIX: "pool", "name": "Pool pump", **changes}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == errors


async def test_a_battery_removed_while_the_page_is_open_is_refused(hass: HomeAssistant) -> None:
    first = _battery(hass)
    _battery(hass, "garage", "BattMind (garage)")
    result = await _flexible_page(hass)
    await hass.config_entries.async_remove(first.entry_id)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**form_defaults(result), CONF_ENTITY_PREFIX: "pool", "name": "Pool pump", "battery_entry_id": first.entry_id}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"battery_entry_id": "battery_required"}


def test_the_options_become_the_planners_settings() -> None:
    options = flexible_options({"name": " Pump ", "battery_entry_id": "x", "hours": 1.5, "window_start": "22:00:00", "window_end": "06:00",
                                "min_run_minutes": 30.0, "contiguous": True, "max_starts": 1.0, "running_entity_id": " switch.pump "})
    assert options == {"name": "Pump", "battery_entry_id": "x", "hours": 1.5, "window_start": "22:00", "window_end": "06:00",
                       "min_run_minutes": 30, "contiguous": True, "max_starts": 1, "running_entity_id": "switch.pump"}
    assert flexible_errors(options) == {}
    settings = flexible_settings(options)
    assert settings is not None and settings.window_start == datetime.time(22) and settings.window_end == datetime.time(6)
    assert settings.min_run_minutes == 30 and settings.max_starts == 1 and settings.contiguous is True


@pytest.mark.parametrize(
    ("changes", "field", "error", "plannable"),
    [
        ({"hours": 0}, "hours", "invalid_hours", False),
        ({"hours": 24.5}, "hours", "invalid_hours", False),
        ({"hours": float("nan")}, "hours", "invalid_hours", False),
        ({"window_start": "25:00"}, "window_start", "invalid_window", False),
        ({"window_end": None}, "window_end", "invalid_window", False),
        ({"min_run_minutes": 2.5}, "min_run_minutes", "invalid_min_run", False),
        ({"max_starts": -1}, "max_starts", "invalid_max_starts", False),
        # outside the page's range, but the planner could still plan them (a stored value is never replaced by a guess)
        ({"min_run_minutes": 721}, "min_run_minutes", "invalid_min_run", True),
        ({"max_starts": 11}, "max_starts", "invalid_max_starts", True),
    ],
)
def test_options_that_cannot_be_stored_are_named(changes: dict, field: str, error: str, plannable: bool) -> None:
    options = flexible_options({"name": "Pump", "battery_entry_id": "x", **changes})
    assert flexible_errors(options).get(field) == error
    assert (flexible_settings(options) is not None) is plannable


def test_a_time_with_seconds_is_read_as_whole_minutes() -> None:
    assert parse_time("06:30:59") == datetime.time(6, 30)
    assert parse_time("") is None and parse_time(6) is None


# --------------------------------------------------------------------------- #
# The options flow
# --------------------------------------------------------------------------- #


async def test_the_options_flow_changes_the_load_but_not_its_prefix(hass: HomeAssistant) -> None:
    battery = _battery(hass)
    entry = _flexible(hass, battery)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "flexible_load"
    assert CONF_ENTITY_PREFIX not in {str(key) for key in result["data_schema"].schema}
    values = form_defaults(result)
    assert values["name"] == "Pool pump" and values["battery_entry_id"] == battery.entry_id
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**values, "name": "Spa", "hours": 0.3}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"hours": "invalid_hours"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**values, "name": "Spa", "hours": 4, "window_start": "21:00:00", "window_end": "07:00:00"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.title == "BattMind – Spa"
    assert entry.options["hours"] == 4.0 and entry.options["window_start"] == "21:00" and entry.options["window_end"] == "07:00"
    assert entry.data == {CONF_FLEXIBLE_LOAD: True, CONF_ENTITY_PREFIX: "pool"}


async def test_saving_a_new_name_and_settings_reloads_the_load_once(hass: HomeAssistant, monkeypatch) -> None:
    battery = _battery(hass)
    entry = _flexible(hass, battery)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    reloads: list[str] = []
    schedule = hass.config_entries.async_schedule_reload

    def counting(entry_id: str) -> None:
        reloads.append(entry_id)
        schedule(entry_id)

    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", counting)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "name": "Spa", "hours": 3})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert reloads == [entry.entry_id]
    assert entry.title == "BattMind – Spa" and entry.options["hours"] == 3.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_disabled_battery_is_not_offered(hass: HomeAssistant) -> None:
    disabled = MockConfigEntry(domain=DOMAIN, title="BattMind (old)", data={CONF_ENTITY_PREFIX: "old"}, disabled_by=ConfigEntryDisabler.USER)
    disabled.add_to_hass(hass)
    result = await _menu(hass)
    assert "flexible_load" not in result["menu_options"]  # only a disabled battery: no prices to plan on
    battery = _battery(hass)
    result = await _flexible_page(hass)
    assert form_defaults(result)["battery_entry_id"] == battery.entry_id
    options = next(
        selector.config["options"] for key, selector in result["data_schema"].schema.items() if str(key) == "battery_entry_id"
    )
    assert [option["value"] for option in options] == [battery.entry_id]
    with pytest.raises(InvalidData):  # not one of the choices
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {**form_defaults(result), CONF_ENTITY_PREFIX: "pool", "name": "Pool pump", "battery_entry_id": disabled.entry_id}
        )


async def test_the_options_page_sets_the_power_and_clearing_it_removes_the_key(hass: HomeAssistant) -> None:
    battery = _battery(hass)
    entry = _flexible(hass, battery)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    values = form_defaults(result)
    assert "power_kw" not in values  # no default: the power is optional and nothing is stored until it is given
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**values, "power_kw": 1.5})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["power_kw"] == 1.5
    result = await hass.config_entries.options.async_init(entry.entry_id)
    values = form_defaults(result)
    assert values["power_kw"] == 1.5  # shown as the suggested value
    values.pop("power_kw")  # the field emptied
    result = await hass.config_entries.options.async_configure(result["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "power_kw" not in entry.options  # the key is gone, never 0


def _suggested_power(result) -> object:
    description = next(key.description for key in result["data_schema"].schema if str(key) == "power_kw")
    return (description or {}).get("suggested_value")


async def test_a_failed_page_does_not_show_a_cleared_power_again(hass: HomeAssistant) -> None:
    battery = _battery(hass)
    entry = _flexible(hass, battery, power_kw=1.5)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    values = form_defaults(result)
    assert values["power_kw"] == 1.5
    values.pop("power_kw")  # the field emptied
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**values, "window_start": "22:00", "window_end": "02:00", "hours": 5}  # 4 h window, 5 h needed
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"hours": "window_too_short"}
    assert _suggested_power(result) is None  # not 1.5 again
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**values, "window_start": "00:00", "window_end": "00:00", "hours": 2}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "power_kw" not in entry.options


@pytest.mark.parametrize("value", [0, -1, 101])
async def test_a_power_outside_the_range_is_refused_by_the_form(hass: HomeAssistant, value) -> None:
    """Guard: a power must be more than 0 and at most 100 kW, so 0, a negative and a larger value stop the form."""
    _battery(hass)
    result = await _flexible_page(hass)
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {**form_defaults(result), CONF_ENTITY_PREFIX: "pool", "name": "Pool pump", "power_kw": value}
        )


async def test_a_failed_page_keeps_the_power_that_was_typed_and_then_saves_it(hass: HomeAssistant) -> None:
    """Guard: the page shows the typed power again after an error, and the saved entry has it."""
    _battery(hass)
    result = await _flexible_page(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {**form_defaults(result), CONF_ENTITY_PREFIX: "pool", "name": "Pool pump", "power_kw": 1.5,
         "window_start": "22:00", "window_end": "02:00", "hours": 5},  # 4 h window, 5 h needed
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"hours": "window_too_short"}
    assert _suggested_power(result) == 1.5
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**form_defaults(result), "window_start": "00:00", "window_end": "00:00", "hours": 2}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].options["power_kw"] == 1.5


async def test_planned_entities_that_belong_to_something_else_block_the_prefix(hass: HomeAssistant) -> None:
    """Fail first: a sensor of the planned cost that already exists from something else blocks the prefix, also before a power is
    set, because the power may be set later."""
    _battery(hass)
    hass.states.async_set("sensor.pool_planned_cost", "1")
    result = await _flexible_page(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**form_defaults(result), CONF_ENTITY_PREFIX: "pool", "name": "Pool pump"}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {CONF_ENTITY_PREFIX: "prefix_entities_exist"}


async def test_a_power_is_refused_in_the_options_while_its_planned_entities_belong_to_something_else(hass: HomeAssistant) -> None:
    """Fail first: setting a power in Configure is refused with its own error while a planned sensor of this prefix belongs to
    something else (it would clash with it)."""
    battery = _battery(hass)
    entry = _flexible(hass, battery)
    hass.states.async_set("sensor.pool_planned_energy", "1")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "power_kw": 1.5})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"power_kw": "power_entities_exist"}
    assert "power_kw" not in entry.options


async def test_saving_another_option_is_not_blocked_by_a_foreign_entity_while_the_power_is_saved(hass: HomeAssistant) -> None:
    """Fail first: the power was saved before; a foreign sensor of its planned cost appeared later. Saving another option does not
    add the power, so the check does not run and the page saves."""
    battery = _battery(hass)
    entry = _flexible(hass, battery, power_kw=1.5)
    hass.states.async_set("sensor.pool_planned_cost", "1")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "name": "Spa"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["power_kw"] == 1.5


async def test_removing_the_power_is_not_blocked_by_a_foreign_entity(hass: HomeAssistant) -> None:
    """Guard: clearing the power with a foreign planned sensor present saves (nothing is added)."""
    battery = _battery(hass)
    entry = _flexible(hass, battery, power_kw=1.5)
    hass.states.async_set("sensor.pool_planned_cost", "1")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    values = form_defaults(result)
    values.pop("power_kw")
    result = await hass.config_entries.options.async_configure(result["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "power_kw" not in entry.options
