"""Repairs for the Strømligning, Solcast and Energy Price Forecast sensors BattMind uses but Home Assistant has disabled or the integration doesn't give.

Both integrations switch some of their sensors off by default (all Strømligning *_ex_vat sensors, the Solcast
forecast sensors of day 3 and on), and a disabled sensor has no state, so BattMind simply doesn't see it: a selected sell
tariff sensor that gives no number drops the sell price (never a too high one) and a missing Solcast day is planned from the weather and the stored solar
history instead. The repair names the sensors and goes away by itself when they are fixed. Nothing is changed in the
other integrations.

A third repair names the Energy Price Forecast sensors that have only a forecast and no published prices (a market
where it publishes none): the hours of today that have passed then have no price. The repair for price sensors in the
wrong unit (ct/kWh, per MWh) is one of the health checks (health_checks.py, `price_unit_scale`).
"""
from __future__ import annotations

import datetime
import logging
from collections.abc import Callable, Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..prices import stromligning_problems
from ..prices.currency import forecast_only_sensors
from ..utils.solcast import SOLCAST_PLATFORM, SOLCAST_UNIQUE_IDS, strip_forecast_suffix

_LOGGER = logging.getLogger(__name__)

ISSUE_STROMLIGNING = "stromligning_entities"
ISSUE_SOLCAST = "solcast_entities"
ISSUE_FORECAST_ONLY = "energypriceforecast_forecast_only"
# an Energy Price Forecast sensor with only a forecast gets the repair when it has been so on two checks an hour apart
# (the hourly check comes a moment after a full hour): prices that are only late (just after midnight, an outage of
# the published prices) make none
FORECAST_ONLY_GRACE = datetime.timedelta(minutes=59)


def _utcnow() -> datetime.datetime:
    """The clock of the forecast-only repair (a function, so a test can move it)."""
    return dt_util.utcnow()


# the repairs of management/health_checks.py (the names are here so that removing an entry deletes them too)
ISSUE_ENTITIES_MISSING = "entities_missing"
ISSUE_ENTITY_UNITS = "entity_units"
ISSUE_BLUEPRINT_LOST = "blueprint_automation_lost"
ISSUE_PLAN_NOT_FOLLOWED = "plan_not_followed"
ISSUE_NOT_FOLLOWING = "battery_not_following"  # the battery does not do the charge or sale going on now (follow_watch.py)
ISSUE_HOLIDAY_FORGOTTEN = "holiday_forgotten"  # the holiday mode is still on while the house is used again (engine/holiday.py)
ISSUE_POWER_WITHOUT_UNIT = "power_without_unit"
ISSUE_BATTERY_FRACTION = "battery_level_fraction"
ISSUE_PRICE_UNIT = "price_unit_scale"
ISSUE_SELL_NEAR_BUY = "sell_price_near_buy"
ISSUE_EXPORT_STOP_NOT_WORKING = "export_stop_not_working"
ISSUE_CONSUMPTION_FROZEN = "consumption_frozen"
ISSUE_BATTERY_SIGN = "battery_sign_wrong"  # the battery power has the other sign than the setting (sign_check.py)
ISSUE_BATTERY_UNSIGNED = "battery_power_unsigned"  # the battery power shows the same sign for charging and discharging
ISSUE_STORM_GUSTS = "storm_gusts_missing"  # the weather entity of the storm warning gives no hourly forecast with wind gusts
# the saved copy of the sidebar dashboard still names old cards (dashboard_build.py)
ISSUE_OLD_CARDS = "dashboard_old_cards"
HEALTH_ISSUES = (
    ISSUE_ENTITIES_MISSING,
    ISSUE_ENTITY_UNITS,
    ISSUE_BLUEPRINT_LOST,
    ISSUE_PLAN_NOT_FOLLOWED,
    ISSUE_NOT_FOLLOWING,
    ISSUE_HOLIDAY_FORGOTTEN,
    ISSUE_POWER_WITHOUT_UNIT,
    ISSUE_BATTERY_FRACTION,
    ISSUE_PRICE_UNIT,
    ISSUE_SELL_NEAR_BUY,
    ISSUE_EXPORT_STOP_NOT_WORKING,
    ISSUE_CONSUMPTION_FROZEN,
    ISSUE_BATTERY_SIGN,
    ISSUE_BATTERY_UNSIGNED,
    ISSUE_STORM_GUSTS,
)
# Home Assistant reloads an integration about 30 seconds after one of its entities was enabled or disabled
RECHECK_DELAY = 60
RECHECK_INTERVAL = datetime.timedelta(hours=1)
NOTHING = "–"
# the list in a flow page: the first sensors, then how many more there are
FLOW_LIST_LIMIT = 12


def solcast_problems(hass: HomeAssistant, forecast_entity: str, endings: list[str]) -> dict[str, list[str]] | None:
    """Which of the Solcast forecast sensors a plan needs are disabled, named differently or without hourly detail.

    Found by their unique id, so a renamed sensor is still found: BattMind reads <base>_today, <base>_tomorrow and
    <base>_day_N of the selected sensor, so a sensor under another name is as good as missing. None when the
    forecast sensor isn't a Solcast one.
    """
    registry = er.async_get(hass)
    selected = registry.async_get(forecast_entity) if forecast_entity else None
    if selected is not None:
        if selected.platform != SOLCAST_PLATFORM:
            return None
    elif not forecast_entity or not forecast_entity.endswith(tuple(f"_{ending}" for ending in SOLCAST_UNIQUE_IDS)):
        return None
    elif registry.async_get_entity_id("sensor", SOLCAST_PLATFORM, SOLCAST_UNIQUE_IDS["today"]) is None:
        return None
    # (a selected sensor that is no longer in the registry, e.g. renamed, is judged by the Solcast sensors that are)
    base = strip_forecast_suffix(forecast_entity)
    disabled: list[str] = []
    renamed: list[str] = []
    no_detail: list[str] = []
    for ending in endings:
        expected = f"{base}_{ending}"
        entity_id = registry.async_get_entity_id("sensor", SOLCAST_PLATFORM, SOLCAST_UNIQUE_IDS[ending])
        entry = registry.async_get(entity_id) if entity_id else None
        if entry is None:
            renamed.append(expected)
        elif entry.disabled_by:
            disabled.append(entity_id)
        elif entity_id != expected:
            renamed.append(f"{entity_id} → {expected}")
        elif (state := hass.states.get(entity_id)) is not None and state.state != "unavailable" and "detailedHourly" not in state.attributes:
            no_detail.append(entity_id)
    return {"disabled": disabled, "renamed": renamed, "no_detail": no_detail}


def solcast_flow_problems(hass: HomeAssistant, forecast_entity: str, endings: list[str]) -> str:
    """What stands in the way of the Solcast sensors a plan needs, for the flow page: the ones that are disabled, missing,
    under another name, unavailable or without hourly detail. "" only when all of them are seen to be ready: no Solcast
    sensor at all, or one without a state to judge, is not."""
    registry = er.async_get(hass)
    selected = registry.async_get(forecast_entity) if forecast_entity else None
    if not forecast_entity or (selected is not None and selected.platform != SOLCAST_PLATFORM):
        forecast_entity = registry.async_get_entity_id("sensor", SOLCAST_PLATFORM, SOLCAST_UNIQUE_IDS["today"]) or ""
    found = solcast_problems(hass, forecast_entity, endings) if forecast_entity else None
    if found is None:
        names = [f"sensor.solcast_pv_forecast_forecast_{ending}" for ending in endings]
    else:
        names = [*found["disabled"], *found["renamed"], *found["no_detail"]]
        # the repair leaves a sensor without a state alone, but the page must not call it ready
        base = strip_forecast_suffix(forecast_entity)
        for ending in endings:
            entity_id = f"{base}_{ending}"
            state = hass.states.get(entity_id)
            if not any(entity_id in name for name in names) and (state is None or state.state == "unavailable"):
                names.append(entity_id)
    shown = ", ".join(names[:FLOW_LIST_LIMIT])
    return f"{shown} … (+{len(names) - FLOW_LIST_LIMIT})" if len(names) > FLOW_LIST_LIMIT else shown


def _wanted(unique_id: str, prefix: str | tuple[str, ...], unused: tuple[str, ...]) -> bool:
    """Whether a unique id starts with one of the prefixes and with none of the unused ones."""
    return unique_id.startswith(prefix) and not (unused and unique_id.startswith(unused))


def sensors_registered(hass: HomeAssistant, platform: str, unique_id_prefix: str | tuple[str, ...], unused: tuple[str, ...] = ()) -> bool:
    """Whether the integration has any such sensor, enabled or not: without one an empty list of disabled ones says nothing."""
    return any(entry.platform == platform and _wanted(entry.unique_id, unique_id_prefix, unused) for entry in er.async_get(hass).entities.values())


def disabled_sensors(hass: HomeAssistant, platform: str, unique_id_prefix: str | tuple[str, ...] = "", unused: tuple[str, ...] = ()) -> str:
    """The disabled sensors of an integration as text for a config flow page (the entity picker can't offer them).

    unique_id_prefix keeps the list to the sensors that can be used (Strømligning has about 20 per entry); its unique
    ids start with the key of the sensor.
    """
    registry = er.async_get(hass)
    found = sorted(
        entry.entity_id
        for entry in registry.entities.values()
        if entry.platform == platform and entry.disabled_by and _wanted(entry.unique_id, unique_id_prefix, unused)
    )
    if not found:
        return NOTHING
    shown = ", ".join(found[:FLOW_LIST_LIMIT])
    return f"{shown} … (+{len(found) - FLOW_LIST_LIMIT})" if len(found) > FLOW_LIST_LIMIT else shown


def _lines(entity_ids: list[str]) -> str:
    return "\n".join(f"- {entity_id}" for entity_id in entity_ids) or NOTHING


@callback
def remove_dependency_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the Strømligning, Solcast and Energy Price Forecast repairs of a config entry (it no longer uses them).

    Not the health checks: a start or reload with nothing to watch here must keep their repairs, and the user's "ignore"."""
    for issue in (ISSUE_STROMLIGNING, ISSUE_SOLCAST, ISSUE_FORECAST_ONLY):
        ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_{issue}")


@callback
def remove_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete all repairs of a config entry (it was removed)."""
    remove_dependency_issues(hass, entry_id)
    for issue in (*HEALTH_ISSUES, ISSUE_OLD_CARDS):
        ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_{issue}")


class DependencyWatcher:
    """Keeps the repairs of one config entry up to date: at start, every hour and after a watched sensor changed."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        label: str,
        stromligning_entities: list[str],
        forecast_entity: str,
        solcast_endings: list[str],
        price_forecast_entities: list[str] | tuple[str, ...] = (),
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.label = label
        self.stromligning_entities = list(stromligning_entities)
        self.forecast_entity = forecast_entity
        self.solcast_endings = list(solcast_endings)
        self.price_forecast_entities = list(price_forecast_entities)
        self._forecast_only_since: dict[str, datetime.datetime] = {}
        self._unsubs: list[CALLBACK_TYPE] = []
        self._later: CALLBACK_TYPE | None = None
        base = strip_forecast_suffix(forecast_entity) if forecast_entity else ""
        self._watched = {*self.stromligning_entities, *(f"{base}_{ending}" for ending in self.solcast_endings if base)}

    def covered_entities(self) -> set[str]:
        """The sensors the repairs above judge, which the health checks leave out.

        The Strømligning sensors always; the Solcast forecast sensors only while the selected sensor is a Solcast one
        (for another forecast integration nothing is judged, so nothing is covered)."""
        covered = set(self.stromligning_entities)
        if self.forecast_entity and solcast_problems(self.hass, self.forecast_entity, self.solcast_endings) is not None:
            base = strip_forecast_suffix(self.forecast_entity)
            covered.update(f"{base}_{ending}" for ending in self.solcast_endings)
        return covered

    def _issue_id(self, issue: str) -> str:
        return f"{self.entry.entry_id}_{issue}"

    @callback
    def start(self) -> None:
        if not self.stromligning_entities and not self.forecast_entity and not self.price_forecast_entities:
            remove_dependency_issues(self.hass, self.entry.entry_id)  # nothing to watch any more: no repair about it either
            return
        if (unsub := async_at_started(self.hass, self._started)) is not None:
            self._unsubs.append(unsub)
        self._unsubs.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed, event_filter=self._registry_filter))
        self._unsubs.append(async_track_time_interval(self.hass, self._interval, RECHECK_INTERVAL))

    @callback
    def stop(self) -> None:
        """Stop watching. The repairs stay (see remove_issues): an unload also happens for every reload, and a repair
        the user chose to ignore must not come back each time. The first check after the start decides about them."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._later is not None:
            self._later()
            self._later = None

    @callback
    def _registry_filter(self, data: Mapping[str, Any]) -> bool:
        return data.get("entity_id") in self._watched or data.get("old_entity_id") in self._watched or self._is_solcast_entity(data.get("entity_id"))

    @callback
    def _is_solcast_entity(self, entity_id: str | None) -> bool:
        """A forecast sensor of Solcast, whatever its name (it may have just been renamed or enabled)."""
        if not entity_id or not self.forecast_entity:
            return False
        entry = er.async_get(self.hass).async_get(entity_id)
        return entry is not None and entry.platform == SOLCAST_PLATFORM and entry.unique_id in SOLCAST_UNIQUE_IDS.values()

    @callback
    def _started(self, _hass: HomeAssistant) -> None:
        self.check()

    @callback
    def _interval(self, _now: datetime.datetime) -> None:
        self.check()

    @callback
    def _registry_changed(self, _event: Event) -> None:
        """Check a minute later: Home Assistant reloads the integration after a sensor was enabled or disabled."""
        if self._later is not None:
            self._later()
        self._later = async_call_later(self.hass, RECHECK_DELAY, self._check_later)

    @callback
    def _check_later(self, _now: datetime.datetime) -> None:
        self._later = None
        self.check()

    @callback
    def check(self) -> None:
        self._check_stromligning()
        self._check_solcast()
        self._check_forecast_only()

    def _set_issue(self, issue: str, problems: dict[str, list[str]], placeholders: Callable[[dict[str, list[str]]], dict[str, str]]) -> None:
        issue_id = self._issue_id(issue)
        if not any(problems.values()):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue,
            translation_placeholders={"prefix": self.label, **placeholders(problems)},
        )

    def _check_stromligning(self) -> None:
        if not self.stromligning_entities:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(ISSUE_STROMLIGNING))
            return
        problems = stromligning_problems(self.hass, self.stromligning_entities)
        self._set_issue(
            ISSUE_STROMLIGNING, problems, lambda found: {"disabled": _lines(found["disabled"]), "not_provided": _lines(found["not_provided"])}
        )

    def _check_solcast(self) -> None:
        problems = solcast_problems(self.hass, self.forecast_entity, self.solcast_endings)
        if problems is None:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(ISSUE_SOLCAST))
            return
        self._set_issue(
            ISSUE_SOLCAST,
            problems,
            lambda found: {"disabled": _lines(found["disabled"]), "renamed": _lines(found["renamed"]), "no_detail": _lines(found["no_detail"])},
        )

    def _check_forecast_only(self) -> None:
        """Energy Price Forecast sensors with only a forecast (is_forecast_only; the price page refuses them, this is for an
        entry set up before, restored from a backup, or whose own price source was removed in Energy Price Forecast later).

        The repair names the sensors that have only a forecast now and had it already FORECAST_ONLY_GRACE before, so
        prices that are only late make none. A sensor that can't be judged now (forecast_only_sensors: None) keeps a time
        that has passed the grace time (a shorter one starts again) and makes no new repair; an existing repair keeps it
        on its list. The repair goes when no sensor has only a forecast and every sensor can be judged. One the user
        ignored stays ignored (Home Assistant keeps that over an update). After a restart Home Assistant loads the repair
        inactive: it is shown again at once while a sensor still has only a forecast."""
        issue_id = self._issue_id(ISSUE_FORECAST_ONLY)
        now = _utcnow()
        judged = forecast_only_sensors(self.hass, self.price_forecast_entities)
        since = self._forecast_only_since
        for entity_id, forecast_only in judged.items():
            if forecast_only:
                since.setdefault(entity_id, now)
            elif forecast_only is False or (entity_id in since and now - since[entity_id] < FORECAST_ONLY_GRACE):
                since.pop(entity_id, None)
        found = [entity_id for entity_id, forecast_only in judged.items() if forecast_only]
        confirmed = [entity_id for entity_id in judged if entity_id in since and now - since[entity_id] >= FORECAST_ONLY_GRACE]
        lasting = [entity_id for entity_id in confirmed if judged[entity_id]]
        existing = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        if existing is None and not lasting:
            return  # nothing confirmed now: no new repair (also not from a sensor that can't be judged)
        if lasting:
            shown = lasting if existing is None else confirmed
        elif not existing.active and found:
            shown = found  # loaded inactive after a restart: shown again at once
        elif not found and None not in judged.values():
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        elif confirmed:
            shown = confirmed  # a fixed sensor leaves the list, one that can't be judged stays on it
        else:
            return
        self._set_issue(ISSUE_FORECAST_ONLY, {"entities": shown}, lambda problems: {"entities": _lines(problems["entities"])})
