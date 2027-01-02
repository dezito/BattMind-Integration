"""The health watcher of a battery entry: the checks in their order, their listeners, the store and the repairs."""
from __future__ import annotations

import asyncio
import datetime
import logging
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ...const import DOMAIN
from ...utils.power import unique_entity_ids
from ..dependency_checks import ISSUE_ENTITIES_MISSING, ISSUE_STORM_GUSTS, NOTHING, RECHECK_DELAY, _lines
from ..export_watch import ExportWatch
from ..follow_watch import FollowWatch, Reading
from ..sign_check import DOUBTED, SIGNED, UNSIGNED
from .common import PUSH_KINDS, _utcnow
from .units import STORE_VALUES_FLAGGED, VALUE_ISSUES, UnitChecks
from .consumption import FrozenValue, _frozen_value, ConsumptionChecks
from .automation import AutomationChecks
from .following import FOLLOW_EVERY, NotFollowing, _not_following, FollowingChecks
from .export import ExportChecks

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
# what the store keeps, because a restart can't learn it again: the blueprint automation was seen in use (the file alone
# can't tell "never used" from "switched off"), and the sensors flagged with a unit, until they are judged OK again
STORE_AUTOMATION_SEEN = "automation_seen"
STORE_UNITS_FLAGGED = "units_flagged"
# the repairs (issue keys) whose list of flagged sensors is complete: read intact from the store, every sensor judged in one check,
# or no repair in the issue registry when the store had no list
STORE_VALUES_KNOWN = "values_known"
# the value consumption_frozen is about, kept until the value changes: {"entity", "value" (the state as it was), "since" (ISO time)}
STORE_CONSUMPTION_FROZEN = "consumption_frozen"
# battery_sign_wrong was found: {"entity", "inverted"}, the sensor and the setting it is about
STORE_BATTERY_SIGN = "battery_sign_wrong"
# the sign of the battery power is doubted: {"entity", "level"}, the sensor and DOUBTED or UNSIGNED (sign_check.py)
STORE_BATTERY_UNSIGNED = "battery_power_unsigned"
# the checks also run this often, so a change that nothing announced is still found
RECHECK_INTERVAL = datetime.timedelta(hours=1)
# sensors_unavailable (a push notification only, no repair): a sensor has been unavailable this long (its last_changed is that old)
UNAVAILABLE_AFTER = datetime.timedelta(minutes=30)
# battery_not_following: {"entity", "inverted", "found": [{"action", "since", "last" (ISO times), "power" (W, + charging)}]}
STORE_NOT_FOLLOWING = "battery_not_following"
# homeassistant.components.automation.EVENT_AUTOMATION_RELOADED: the string is kept here, so that the integration does not
# import the automation component (the test for the constant is in tests/test_health_automation.py)
EVENT_AUTOMATION_RELOADED = "automation_reloaded"


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.health"


SAVES_KEY = f"{DOMAIN}_health_saves"


def _pending_saves(hass: HomeAssistant, entry_id: str) -> set[asyncio.Task[None]]:
    """The saves of an entry still being written. Kept in hass.data, so that a removal can wait for them."""
    return hass.data.setdefault(SAVES_KEY, {}).setdefault(entry_id, set())


async def async_remove_health_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the store of the health checks of a config entry that was removed. Every save still in progress is waited for
    first (also one started while waiting), so it can't write the file again after it was deleted."""
    current = asyncio.current_task()
    while pending := [task for task in _pending_saves(hass, entry_id) if task is not current and not task.done()]:
        # asyncio.wait, not gather: a removal that is cancelled must not cancel the saves it waits for
        await asyncio.wait(pending)
    try:
        await Store(hass, STORE_VERSION, store_key(entry_id), private=True, atomic_writes=True).async_remove()
    finally:
        hass.data.get(SAVES_KEY, {}).pop(entry_id, None)


class HealthWatcher(UnitChecks, ConsumptionChecks, AutomationChecks, FollowingChecks, ExportChecks):
    """Keeps the health repairs of one battery entry up to date: at start, every hour, after a registry change of a
    watched sensor, when the blueprint automation changes state, and when the plan check is published again."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        prefix: str,
        config: dict[str, Any],
        entities: Iterable[str],
        covered: Callable[[], set[str]],
        text: Callable[[str, str | None], str],
        price_units: Callable[[], tuple[list[tuple[str, str]], bool] | None] | None = None,
        sell_near_buy: Callable[[], tuple[int, int] | None] | None = None,
        notifier: Any = None,
        gusts_missing: Callable[[], bool | None] | None = None,
        battery_rows: Callable[[], tuple[list, list]] | None = None,
        following: Callable[[], Reading | None] | None = None,
    ) -> None:
        """config: the BattMind configuration (build_config); entities: the configured entities of the entry;
        covered: the sensors the Strømligning and Solcast repairs already judge (called at each check); text: the
        translation of a key from texts/<language>.json (coordinator.t), for the words in the repair texts; price_units:
        the price entities in a unit the prices are not read in, as (problems, all judged) (CombinedPriceProvider
        .price_unit_problems); None when there is no price provider yet, so nothing is judged; gusts_missing: whether the weather
        entity of the storm warning has given no gusts for too long (None: can't be judged now); battery_rows: the history buffers of the battery power and the battery level;
        following: what battery_not_following judges now (None: nothing may be judged)."""
        self.hass = hass
        self.entry = entry
        self.prefix = prefix
        self.action_sensor = f"sensor.{prefix}_powerwall_action"
        self._covered = covered
        self._text = text
        self._price_units = price_units
        self._sell_near_buy = sell_near_buy
        self._gusts_missing = gusts_missing
        self._gust_entity: str = config["home"]["entity_ids"].get("storm_gust_entity_id") or ""
        # the push notifications (management/notifier.py): None without (the repairs are the same)
        self._notifier = notifier
        self.configured = set(entities)
        self._entities = sorted(self.configured)
        home = config["home"]["entity_ids"]
        self._solar_entity = config["solar"]["entity_ids"]["production_entity_id"] or None  # the sun, for the export stop check
        power = unique_entity_ids(
            [
                home["powerwall_watt_flow_entity_id"],
                home["power_consumption_entity_id"],
                config["solar"]["entity_ids"]["production_entity_id"],
                *home["ignore_consumption_from_entity_ids"],
            ]
        )
        # the sensors BattMind reads with a unit: power (utils/power.py) and the battery level, only those it is configured with
        self._unit_entities = [(entity_id, False) for entity_id in power if entity_id in self.configured]
        level = home["powerwall_battery_level_entity_id"]
        self._battery_level: str = level or ""
        # battery_sign_wrong: the sensor and the setting it is judged for, and whether the sign was found wrong (persisted)
        self._battery_rows = battery_rows
        self._sign_about = {
            "entity": home["powerwall_watt_flow_entity_id"] or "",
            "inverted": bool(config["home"]["invert_powerwall_watt_flow_entity_id"]),
        }
        self.battery_sign_wrong = False
        self._unsigned = SIGNED  # DOUBTED: for the main fuse only; UNSIGNED: also the repair battery_power_unsigned (persisted)
        self._unsigned_other = False
        self._sign_other = False  # the store names another sensor or setting: the repair is about something that is gone
        # battery_not_following: the finding of each action (persisted), the timing, and whether a repair from before the start may still be there
        self._following = following
        self._follow_watch = FollowWatch()
        self._follow_found: dict[str, NotFollowing] = {}
        self._follow_cleared = False
        self._follow_gone = False
        self._unsupported = frozenset(config["home"].get("unsupported_actions") or ())
        # the sensors the plan can not be made without: sensors_unavailable is about these only
        self._essential: list[str] = unique_entity_ids([home["power_consumption_entity_id"], home["powerwall_watt_flow_entity_id"]])
        if level in self.configured:
            self._unit_entities.append((level, True))
        # the house consumption sensor of consumption_frozen ("" when none is configured)
        self._consumption: str = home["power_consumption_entity_id"] or ""
        # consumption_frozen: the value the repair is about, kept until it changes (persisted)
        self._frozen: FrozenValue | None = None
        # when the watcher started (Home Assistant had started); the grace ends at the first judged check at least
        # CONSUMPTION_GRACE later, and until then the listener of the sensor does nothing (see _grace_passed)
        self._grace_started: datetime.datetime | None = None
        self._grace_over = False
        self._store = Store(hass, STORE_VERSION, store_key(entry.entry_id), private=True, atomic_writes=True)
        # persisted: the blueprint automation was seen in use, and the sensors flagged with a unit (entity id -> unit)
        self._automation_seen = False
        self._unit_flagged: dict[str, str] = {}
        # False until a list was written: without one (the store is gone) the unit repair is only deleted when every sensor is judged
        self._unit_list_known = False
        # power_without_unit and battery_level_fraction: the flagged sensors (persisted, entity id -> repair) and the repairs
        # whose list is known (persisted, per repair: complete when read intact from the store or when every sensor was judged in
        # one check), and in memory the last history read of each sensor, its verdict and the highest absolute value it showed
        self._value_flagged: dict[str, str] = {}
        self._value_known: set[str] = set()
        self._value_read: dict[str, datetime.datetime] = {}
        self._value_verdict: dict[str, bool | None] = {}
        self._value_max: dict[str, float] = {}
        # True after a failed history read (logged as a warning once, then at debug until a read works again)
        self._value_read_failed = False
        # the automation entities of the blueprint found by the last check, and their state listener
        self._automations: frozenset[str] = frozenset()
        self._automation_unsub: CALLBACK_TYPE | None = None
        # export_stop_not_working: the measurements of the export stop automations found by the last check, their timings, whether
        # a check has read the file yet, and the listener and timer of the states
        self._export_stop = ""
        self._export_cfgs: list[dict] = []
        self._export_known = False
        self._export_watches: dict[tuple[str, float, str], ExportWatch] = {}
        self._export_entities: frozenset[str] = frozenset()
        self._export_unsub: CALLBACK_TYPE | None = None
        self._export_later: CALLBACK_TYPE | None = None
        self._export_raised: bool | None = None  # what the repair was last set to (None: not yet judged since the start)
        self._unsubs: list[CALLBACK_TYPE] = []
        self._later: CALLBACK_TYPE | None = None
        self._task: asyncio.Task | None = None
        self._rerun = False
        self._started = False
        self._stopped = False
        # every check has run once since the start (coordinator/problems.py: a repair that is not there says nothing before that)
        self.checked = False

    async def async_load(self) -> None:
        """Read the store (in the executor, by Store): what a restart can't learn again. A store that can't be read is
        logged and the defaults are kept (no automation seen, no unit list): the safe side, the entry still sets up. The
        next save writes over the old file, so the blueprint repair waits until the automation is seen on again."""
        try:
            data = await self._store.async_load()
        except (HomeAssistantError, OSError) as err:
            _LOGGER.warning("Could not read the BattMind health check store, starting without it: %s", err)
            return
        if not isinstance(data, dict):
            return
        self._automation_seen = data.get(STORE_AUTOMATION_SEEN) is True
        flagged = data.get(STORE_UNITS_FLAGGED)
        if isinstance(flagged, dict):
            self._unit_flagged = {str(entity_id): str(unit) for entity_id, unit in flagged.items()}
            self._unit_list_known = True
        values = data.get(STORE_VALUES_FLAGGED)
        if isinstance(values, dict):
            self._value_flagged = {str(entity_id): issue for entity_id, issue in values.items() if issue in VALUE_ISSUES}
            # a list is known only when the store was read intact: no entry dropped as malformed, and the known list present
            known = data.get(STORE_VALUES_KNOWN)
            if len(self._value_flagged) == len(values) and isinstance(known, list):
                self._value_known = {issue for issue in known if issue in VALUE_ISSUES}
        if isinstance(sign := data.get(STORE_BATTERY_SIGN), dict):
            self.battery_sign_wrong = sign == self._sign_about
            self._sign_other = not self.battery_sign_wrong
        if isinstance(doubt := data.get(STORE_BATTERY_UNSIGNED), dict):
            self._unsigned_other = doubt.get("entity") != self._sign_about["entity"]
            if not self._unsigned_other:
                self._unsigned = UNSIGNED if doubt.get("level") == UNSIGNED else DOUBTED
        if isinstance(about := data.get(STORE_NOT_FOLLOWING), dict):
            if {key: about.get(key) for key in self._sign_about} == self._sign_about:
                self._follow_found = _not_following(about)
            self._follow_gone = not self._follow_found  # of another sensor or another sign: it says nothing any more
        # a malformed entry is None: with the repair in the registry it is then saved anew from the value seen first
        self._frozen = _frozen_value(data.get(STORE_CONSUMPTION_FROZEN))

    @callback
    def start(self) -> None:
        """Start the checks. The first one runs once Home Assistant has started."""
        if (unsub := async_at_started(self.hass, self._on_started)) is not None:
            self._unsubs.append(unsub)
        self._unsubs.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed, event_filter=self._registry_filter))
        self._unsubs.append(self.hass.bus.async_listen(EVENT_AUTOMATION_RELOADED, self._automation_reloaded))
        self._unsubs.append(async_track_time_interval(self.hass, self._hourly, RECHECK_INTERVAL))
        self._unsubs.append(async_track_state_change_event(self.hass, [self.action_sensor], self._action_changed))
        if self._consumption:
            self._unsubs.append(async_track_state_change_event(self.hass, [self._consumption], self._consumption_changed))
        if self._following is not None and self._sign_about["entity"] and self._battery_level:
            self._unsubs.append(async_track_time_interval(self.hass, self._follow_tick, FOLLOW_EVERY))

    @callback
    def stop(self) -> None:
        """Stop watching. The repairs stay: an unload also happens at every reload, and a repair the user chose to ignore
        must not come back. The first check after the next start decides about them."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._watch_automations(frozenset())
        self._watch_export(frozenset())
        if self._export_later is not None:
            self._export_later()
            self._export_later = None
        if self._later is not None:
            self._later()
            self._later = None
        if self._task is not None and not self._task.done():
            self._task.cancel()

    @callback
    def _on_started(self, _hass: HomeAssistant) -> None:
        self._started = True
        self._grace_started = _utcnow()
        self._schedule()

    @callback
    def _schedule(self) -> None:
        """Run a check as a task (the blueprint file is read in the executor). A request during a check runs one more."""
        if self._stopped or not self._started:
            return
        if self._task is not None and not self._task.done():
            self._rerun = True
            return
        self._task = self.entry.async_create_background_task(self.hass, self._async_run(), name=f"battmind_{self.prefix}_health_checks")

    async def _async_run(self) -> None:
        while True:
            self._rerun = False
            await self._async_check()
            if not self._rerun or self._stopped:
                return

    @callback
    def _hourly(self, _now: datetime.datetime) -> None:
        self._schedule()

    @callback
    def _automation_reloaded(self, _event: Event) -> None:
        self._schedule()

    @callback
    def _action_changed(self, event: Event) -> None:
        """Only when the plan check or the holiday check was published again: the other attributes change with every calculation."""
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if new is not None and (old is None or any(old.attributes.get(key) != new.attributes.get(key) for key in ("plan_check", "holiday_check"))):
            self._schedule()

    @callback
    def _registry_filter(self, data: Mapping[str, Any]) -> bool:
        """A watched sensor or blueprint automation, under its old or its new entity id (a rename changes the id)."""
        watched = self.configured | self._automations
        return data.get("entity_id") in watched or data.get("old_entity_id") in watched

    @callback
    def _registry_changed(self, _event: Event) -> None:
        """Check a minute later: Home Assistant reloads the integration after a sensor was enabled or disabled."""
        if self._later is not None:
            self._later()
        self._later = async_call_later(self.hass, RECHECK_DELAY, self._check_later)

    @callback
    def _check_later(self, _now: datetime.datetime) -> None:
        self._later = None
        self._schedule()

    async def _async_check(self) -> None:
        """Every check runs on its own: one that fails is logged with its name, and the others still run."""
        checks = (
            ("blueprint_automation_lost", self._async_check_blueprint),
            ("entities_missing", self._check_missing),
            ("entity_units", self._check_units),
            ("power_without_unit", self._check_power_scale),
            ("battery_level_fraction", self._check_battery_scale),
            ("battery_sign_wrong", self._check_battery_sign),
            ("price_unit_scale", self._check_price_units),
            ("sell_price_near_buy", self._check_sell_near_buy),
            ("export_stop_not_working", self._check_export_stop),
            ("plan_not_followed", self._check_plan),
            ("battery_not_following", self._check_following),
            ("holiday_forgotten", self._check_holiday),
            ("consumption_frozen", self._check_consumption_frozen),
            ("storm_gusts_missing", self._check_storm_gusts),
            ("sensors_unavailable", self._check_unavailable),
        )
        for name, check in checks:
            if self._stopped:
                return
            try:
                await check()
            except Exception:  # noqa: BLE001 - logged with the name of the check; the next check still runs
                _LOGGER.exception("BattMind health check %s failed (%s)", name, self.prefix)
        self.checked = True

    # ------------------------------------------------------------------ #
    # The repairs
    # ------------------------------------------------------------------ #

    async def _check_missing(self) -> None:
        """entities_missing: disabled, or in neither the entity registry nor the states (a sensor with a state but no
        registry entry, e.g. from YAML without a unique id, is fine)."""
        registry = er.async_get(self.hass)
        covered = self._covered()
        disabled: list[str] = []
        missing: list[str] = []
        for entity_id in self._entities:
            if entity_id in covered:
                continue
            entry = registry.async_get(entity_id)
            if entry is not None:
                if entry.disabled_by:
                    disabled.append(entity_id)
            elif self.hass.states.get(entity_id) is None:
                missing.append(entity_id)
        self._set_issue(ISSUE_ENTITIES_MISSING, bool(disabled or missing), {"disabled": _lines(disabled), "missing": _lines(missing)})

    async def _check_storm_gusts(self) -> None:
        """storm_gusts_missing: the storm warning is to follow the wind gusts of a weather forecast that has none. It goes when the
        forecast has a gust or the option is cleared; while the forecast can't be read nothing is judged."""
        if not self._gust_entity:
            self._delete(ISSUE_STORM_GUSTS)
            return
        missing = self._gusts_missing() if self._gusts_missing is not None else None
        if missing is not None:
            self._set_issue(ISSUE_STORM_GUSTS, missing, {"entity": self._gust_entity})

    def unavailable_sensors(self) -> tuple[list[str], bool]:
        """(the essential sensors that have been unavailable or unknown for UNAVAILABLE_AFTER, whether another one can't be judged now).
        Also asked by the problem sensor (coordinator/problems.py)."""
        now = dt_util.utcnow()
        waiting: list[str] = []
        unsure = False
        for entity_id in self._essential:
            state = self.hass.states.get(entity_id)
            if state is None:
                continue  # (not there at all: entities_missing)
            if state.state not in ("unavailable", "unknown"):
                continue
            if now - state.last_changed >= UNAVAILABLE_AFTER:
                waiting.append(entity_id)
            else:
                # for less than that (also after a restart: last_changed starts again then): nothing can be said, so a push that was
                # sent is not called over
                unsure = True
        return waiting, unsure

    async def _check_unavailable(self) -> None:
        """sensors_unavailable (a push notification, no repair): the house consumption or the battery power sensor has been unavailable
        or unknown for UNAVAILABLE_AFTER. Only those two: the plan can not be made without them (the hindsight score treats them as essential
        too). The prices have their own checks, a solar sensor is unavailable every night for many inverters, and the battery level
        has battery_level_lost. A sensor that is not there at all is entities_missing, not this."""
        if self._notifier is None:
            return
        waiting, unsure = self.unavailable_sensors()
        if waiting:
            self._notifier.report("sensors_unavailable", True, entities=_lines(waiting))
        else:
            self._notifier.report("sensors_unavailable", None if unsure else False)

    @callback
    def _save_soon(self) -> None:
        """Save from a callback. Not an entry task: unload cancels those, and the save that forgets a finding must still be written.
        The save is pending until it is written, so the removal of the entry waits for it (async_remove_health_store)."""
        task = self.hass.async_create_task(self._async_save(), name=f"battmind_{self.prefix}_health_save_soon")
        pending = _pending_saves(self.hass, self.entry.entry_id)
        pending.add(task)
        task.add_done_callback(pending.discard)

    async def _async_save(self) -> None:
        """Write the state that a restart can't learn again. A failed write is logged; the next change writes again. The write
        runs as a task of its own, registered in the pending saves of the entry: a check that is cancelled (an unload) does not
        stop it, and a removal of the entry waits for it."""
        pending = _pending_saves(self.hass, self.entry.entry_id)
        task = self.hass.async_create_task(self._write_state(), name=f"battmind_{self.prefix}_health_save")
        pending.add(task)
        task.add_done_callback(pending.discard)
        await asyncio.shield(task)

    async def _write_state(self) -> None:
        data: dict[str, Any] = {}
        if self._automation_seen:
            data[STORE_AUTOMATION_SEEN] = True
        if self._unit_list_known:
            data[STORE_UNITS_FLAGGED] = dict(self._unit_flagged)
        data[STORE_VALUES_FLAGGED] = dict(self._value_flagged)  # always with values_known: without it no list is read as known
        data[STORE_VALUES_KNOWN] = sorted(self._value_known)
        if self.battery_sign_wrong:
            data[STORE_BATTERY_SIGN] = dict(self._sign_about)
        if self._unsigned != SIGNED:
            data[STORE_BATTERY_UNSIGNED] = {"entity": self._sign_about["entity"], "level": self._unsigned}
        if self._follow_found:
            data[STORE_NOT_FOLLOWING] = {
                **self._sign_about,
                "found": [{"action": found.action, "since": found.since.isoformat(), "last": found.last.isoformat(), "power": found.power} for found in self._follow_found.values()],
            }
        if self._frozen is not None:
            data[STORE_CONSUMPTION_FROZEN] = {
                "entity": self._frozen.entity,
                "value": self._frozen.value,
                "since": self._frozen.since.isoformat(),
            }
        try:
            await self._store.async_save(data)
        except (OSError, HomeAssistantError) as err:
            _LOGGER.warning("Could not save the BattMind health check state: %s", err)

    # ------------------------------------------------------------------ #
    # Issues
    # ------------------------------------------------------------------ #

    def _issue_id(self, issue: str) -> str:
        return f"{self.entry.entry_id}_{issue}"

    def _push(self, issue: str, found: bool, placeholders: dict[str, str]) -> None:
        """The push notification of a repair: sent when it is raised and when it is over (each only once, whatever the number of
        checks that raise it again: management/notifier.py keeps what was sent)."""
        kind = PUSH_KINDS.get(issue)
        if kind is None or self._notifier is None:
            return
        if not found:
            self._notifier.report(kind, False)
        elif issue == ISSUE_ENTITIES_MISSING:
            # (not the battery level sensor: battery_level_lost says it, when its lost level starts to matter - one push per problem)
            lines = [
                line
                for value in (placeholders.get("missing"), placeholders.get("disabled"))
                if value and value != NOTHING
                for line in value.split("\n")
                if line.removeprefix("- ") != self._battery_level
            ]
            if lines:
                self._notifier.report(kind, True, entities="\n".join(lines))
            else:
                self._notifier.report(kind, False)
        else:
            self._notifier.report(kind, True, **placeholders)

    def _create(self, issue: str, placeholders: dict[str, str], text: str | None = None) -> None:
        """Raise the repair. text: the translation key when it is not the name of the repair."""
        self._push(issue, True, placeholders)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id(issue),
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=text or issue,
            translation_placeholders={"prefix": self.prefix, **placeholders},
        )

    def _delete(self, issue: str) -> None:
        self._push(issue, False, {})
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(issue))

    def _set_issue(self, issue: str, found: bool, placeholders: dict[str, str]) -> None:
        if found:
            self._create(issue, placeholders)
        else:
            self._delete(issue)
