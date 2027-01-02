"""What the main fuse tests share (test_grid_limit*.py and others): batteries behind a fuse, the phase sensors, a main fuse entry, Cable Juice Planner's site."""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.battmind.const import DOMAIN, SITE_DEFAULTS
from custom_components.battmind.coordinator.grid_limit import GRID_LIMIT_KEY
from custom_components.battmind.utils.cjp import CJP_DOMAIN
from custom_components.battmind.utils.grid_limit import FuseSettings, LimitState

from .conftest import MOCK_OPTIONS, PREFIX, set_source_states

V = 230.0
THREE = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0, 1, 2), max_power=11000.0, min_power=500.0, discharge_power=5000.0)
L2 = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(1,), max_power=5000.0, min_power=500.0, discharge_power=3000.0)
NO_SHARE = [0.0, 0.0, 0.0]

SMALL = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0, 1, 2), max_power=5000.0, min_power=500.0, discharge_power=3000.0)
L1 = FuseSettings(fuses=(25.0, 25.0, 25.0), margin=1.0, voltage=V, phases=(0,), max_power=5000.0, min_power=500.0, discharge_power=3000.0)

SITE_PHASES = {f"phase_l{i}_entity_id": f"sensor.site_l{i}" for i in (1, 2, 3)}


def _cjp_site(hass: HomeAssistant, **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=CJP_DOMAIN,
        data={"site": True},
        options={"phase_l1_entity_id": "sensor.cjp_l1", "phase_l2_entity_id": "sensor.cjp_l2", "phase_l3_entity_id": "sensor.cjp_l3", **options},
    )
    entry.add_to_hass(hass)
    return entry


def _site(hass: HomeAssistant, **options) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options={**SITE_DEFAULTS, **SITE_PHASES, **options})
    entry.add_to_hass(hass)
    return entry


SENSOR = f"sensor.{PREFIX}_{GRID_LIMIT_KEY}"


async def _load(hass: HomeAssistant, site: dict | None = None, prefix: str = PREFIX, **options) -> MockConfigEntry:
    """A loaded battery behind a site that protects the fuse (the site's sensors sensor.site_l1..3), its limit calculated
    again with the battery not charging from the grid (the first calculation may have planned grid charging in this hour)."""
    set_source_states(hass)
    if not any(entry.data.get("site") for entry in hass.config_entries.async_entries(DOMAIN)):
        _site(hass, **(site or {}))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"BattMind ({prefix})",
        data={"entity_prefix": prefix, "legacy_prefix": None, "initial_settings": {}},
        options={**MOCK_OPTIONS, "powerwall_charging_power_limit": 11000.0, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    coordinator.data["powerwall_action"] = "discharge_allowed"
    coordinator.grid_limiter.state = LimitState()
    coordinator.grid_limiter.evaluate()
    await hass.async_block_till_done()
    return entry


def _phases(hass: HomeAssistant, prefix: str, amps: tuple[float, float, float]) -> None:
    for i, value in enumerate(amps, start=1):
        hass.states.async_set(f"sensor.{prefix}_l{i}", str(value), {"unit_of_measurement": "A"})
