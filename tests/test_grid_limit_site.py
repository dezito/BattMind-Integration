"""Main fuse protection of grid charging: the battery's page and the main fuse entry, pre-filled from Cable Juice Planner."""
from __future__ import annotations

from types import SimpleNamespace

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN, SITE_DEFAULTS
from custom_components.battmind.flow.site import SITE_SELECTORS, site_defaults, site_errors, site_options
from custom_components.battmind.utils.cjp import CJP_DOMAIN, cjp_battery_share, cjp_site_options
from custom_components.battmind.utils.site import protected_site
from custom_components.battmind.utils.site import site_options as site_options_of

from .conftest import form_defaults
from .grid_limit_helpers import SITE_PHASES, _cjp_site, _site


# --------------------------------------------------------------------------- #
# The battery's page and the site (the main fuse)
# --------------------------------------------------------------------------- #


def test_the_site_needs_a_sensor_on_every_phase_and_a_fuse_above_the_margin() -> None:
    options = site_options({**SITE_DEFAULTS, "phase_l2_entity_id": "sensor.l2", "fuse_l3": 1.0})
    assert site_errors(options) == {
        "phase_l1_entity_id": "phase_sensor_required",
        "phase_l3_entity_id": "phase_sensor_required",
        "fuse_l3": "fuse_below_margin",
    }
    assert site_errors({**options, "fuse_protection": False}) == {}  # nothing is limited: nothing to check
    assert site_errors(site_options({**SITE_DEFAULTS, **SITE_PHASES})) == {}


def test_the_site_has_the_fields_and_ranges_of_cable_juice_planners_grid_connection() -> None:
    config = SITE_SELECTORS["margin"].config
    assert (config["min"], config["max"], config["step"], config["unit_of_measurement"]) == (0, 20, 0.5, "A")
    assert SITE_SELECTORS["fuse_l1"].config["min"] == 6 and SITE_SELECTORS["voltage"].config["max"] == 480
    assert set(SITE_DEFAULTS) == {
        "fuse_protection", "fuse_l1", "fuse_l2", "fuse_l3", "margin", "voltage",
        "phase_l1_entity_id", "phase_l2_entity_id", "phase_l3_entity_id", "home_battery_priority",
        "grid_available_entity_id", "offgrid_limit",
    }


async def test_the_island_fields_of_cable_juice_planners_grid_connection_fill_a_new_site(hass: HomeAssistant) -> None:
    _cjp_site(hass, grid_available_entity_id="binary_sensor.cjp_grid", offgrid_limit=12.0)
    values = form_defaults(await _start_site(hass))
    assert values["offgrid_limit"] == 12.0
    assert site_defaults(hass)["grid_available_entity_id"] == "binary_sensor.cjp_grid"


async def test_a_grid_connection_without_island_fields_gives_none(hass: HomeAssistant) -> None:
    _cjp_site(hass)
    values = site_defaults(hass)
    assert values["grid_available_entity_id"] == "" and values["offgrid_limit"] == 0.0


async def test_a_main_fuse_saved_before_the_island_fields_still_loads(hass: HomeAssistant) -> None:
    old = {key: value for key, value in {**SITE_DEFAULTS, **SITE_PHASES}.items() if key not in ("grid_available_entity_id", "offgrid_limit")}
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options=old)
    entry.add_to_hass(hass)
    options = site_options_of(hass)
    assert options["grid_available_entity_id"] == "" and options["offgrid_limit"] == 0.0 and options["fuse_protection"] is True
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site" and form_defaults(result)["offgrid_limit"] == 0.0
    saved = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "offgrid_limit": 9})
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["offgrid_limit"] == 9.0 and entry.options["grid_available_entity_id"] == ""  # cleared sensor: saved as ""


async def test_the_page_of_an_older_main_fuse_starts_from_cable_juice_planners_island_settings(hass: HomeAssistant) -> None:
    """Saving the page for the first time must not clear island settings made on Cable Juice Planner's page."""
    _cjp_site(hass, grid_available_entity_id="binary_sensor.cjp_grid", offgrid_limit=12.0)
    old = {key: value for key, value in {**SITE_DEFAULTS, **SITE_PHASES}.items() if key not in ("grid_available_entity_id", "offgrid_limit")}
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options=old)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert form_defaults(result)["offgrid_limit"] == 12.0 and _suggested(result, "grid_available_entity_id") == "binary_sensor.cjp_grid"
    saved = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["offgrid_limit"] == 12.0 and entry.options["grid_available_entity_id"] == "binary_sensor.cjp_grid"
    # one that has the fields keeps its own, whatever Cable Juice Planner has
    hass.config_entries.async_update_entry(entry, options={**entry.options, "offgrid_limit": 3.0})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert form_defaults(result)["offgrid_limit"] == 3.0


def test_the_island_fields_are_stored_and_do_not_need_a_value() -> None:
    """Read only by Cable Juice Planner (BattMind acts on neither): a sensor and a limit per phase, 0 and none by default, and
    neither one changes what the page accepts."""
    assert SITE_DEFAULTS["grid_available_entity_id"] == "" and SITE_DEFAULTS["offgrid_limit"] == 0.0
    assert SITE_SELECTORS["offgrid_limit"].config["min"] == 0 and SITE_SELECTORS["offgrid_limit"].config["max"] == 400
    stored = site_options({**SITE_DEFAULTS, **SITE_PHASES, "grid_available_entity_id": " binary_sensor.grid ", "offgrid_limit": 12})
    assert stored["grid_available_entity_id"] == "binary_sensor.grid" and stored["offgrid_limit"] == 12.0
    assert site_errors(stored) == {}
    cleared = site_options({**SITE_DEFAULTS, **SITE_PHASES})
    assert cleared["grid_available_entity_id"] == "" and cleared["offgrid_limit"] == 0.0 and site_errors(cleared) == {}


async def _fuse_page(hass: HomeAssistant, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU and "menu_grid_fuse" in result["menu_options"]
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "menu_grid_fuse"})


async def test_the_batterys_page_stores_its_phases_and_least_power(hass: HomeAssistant, loaded_entry) -> None:
    result = await _fuse_page(hass, loaded_entry)
    assert result["step_id"] == "grid_fuse"
    assert set(form_defaults(result)) == {"grid_battery_phases", "grid_min_power"}  # the fuse is the site's
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"grid_battery_phases": "l1", "grid_min_power": 800})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    grid = loaded_entry.runtime_data.config["grid"]
    assert grid == {"battery_phases": "l1", "min_power": 800.0}


async def _start_site(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["battery", "site"]
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "site"})


async def test_a_new_site_is_pre_filled_from_cable_juice_planners_grid_connection(hass: HomeAssistant) -> None:
    _cjp_site(hass, fuse_l1=35, fuse_l2=35, fuse_l3=35, margin=2.0)
    result = await _start_site(hass)
    assert result["step_id"] == "site"
    values = form_defaults(result)
    assert values["fuse_l1"] == 35 and values["margin"] == 2.0 and values["fuse_protection"] is True
    assert {key: _suggested(result, key) for key in SITE_PHASES} == {f"phase_l{i}_entity_id": f"sensor.cjp_l{i}" for i in (1, 2, 3)}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**values, **{f"phase_l{i}_entity_id": f"sensor.cjp_l{i}" for i in (1, 2, 3)}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["data"] == {"site": True}
    assert result["options"]["fuse_l1"] == 35.0 and result["options"]["phase_l1_entity_id"] == "sensor.cjp_l1"
    await hass.async_block_till_done()
    # one site: adding BattMind again goes to a battery
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "battery"


async def test_the_site_without_sensors_is_refused_while_it_protects(hass: HomeAssistant) -> None:
    result = await _start_site(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form_defaults(result))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {f"phase_l{i}_entity_id": "phase_sensor_required" for i in (1, 2, 3)}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**form_defaults(result), "fuse_protection": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["options"]["fuse_protection"] is False


async def test_the_sites_options_are_changed_on_its_own_page(hass: HomeAssistant) -> None:
    entry = _site(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form_defaults(result), **SITE_PHASES, "fuse_l2": 20, "home_battery_priority": "cars_first"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["fuse_l2"] == 20.0 and entry.options["home_battery_priority"] == "cars_first"
    assert site_options_of(hass)["fuse_l2"] == 20.0
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fuse_protection": False})
    assert protected_site(hass) is None and site_options_of(hass) is not None


def _suggested(result, key: str):
    for marker in result["data_schema"].schema:
        if str(marker) == key:
            return (marker.description or {}).get("suggested_value")
    raise AssertionError(f"{key} is not on the form")


def test_cable_juice_planners_fuse_is_read_to_pre_fill_the_site(hass: HomeAssistant) -> None:
    assert cjp_site_options(hass) is None
    _cjp_site(hass, fuse_l1=16, phase_l3_entity_id="")
    options = cjp_site_options(hass)
    assert options["fuse_l1"] == 16 and options["fuse_l2"] == 25.0 and options["margin"] == 1.0 and options["voltage"] == 230.0
    assert options["phase_l3_entity_id"] == ""


async def test_a_disabled_cable_juice_planner_site_pre_fills_nothing(hass: HomeAssistant) -> None:
    entry = _cjp_site(hass, fuse_l1=16)
    await hass.config_entries.async_set_disabled_by(entry.entry_id, config_entries.ConfigEntryDisabler.USER)
    assert cjp_site_options(hass) is None


def test_the_share_of_cable_juice_planner_is_used_only_when_it_is_three_numbers(hass: HomeAssistant) -> None:
    assert cjp_battery_share(hass, "battery_first") is None  # no CJP
    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace()}
    assert cjp_battery_share(hass, "battery_first") is None  # an older CJP
    asked = []
    for given, expected in (
        ([1, 2, 3], [1.0, 2.0, 3.0]),
        ([1, 2], None),
        ([1, "x", 3], None),
        ([1, float("nan"), 3], None),
    ):
        hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(home_battery_share=lambda priority, given=given: asked.append(priority) or given)}
        assert cjp_battery_share(hass, "cars_first") == expected
    assert set(asked) == {"cars_first"}  # the site's priority goes to CJP

    def broken(priority):
        raise RuntimeError("boom")

    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(home_battery_share=broken)}
    assert cjp_battery_share(hass, "battery_first") is None
    # a CJP whose method takes no priority (not released): no share, not an error
    hass.data[CJP_DOMAIN] = {"site": SimpleNamespace(home_battery_share=lambda: [1, 2, 3])}
    assert cjp_battery_share(hass, "battery_first") is None
