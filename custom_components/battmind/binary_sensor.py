"""BattMind binary sensors: what needs the user's attention, the cheapest and dearest hours of the day, the export stop at negative sell prices, and which parts the
last what-if result has."""
from __future__ import annotations

import datetime
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.const import MATCH_ALL
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, EXPORT_STOP_KEY, FLEXIBLE_RUN_NOW_KEY, MANUFACTURER, PRICE_HOURS_KEYS, PROBLEM_KEY, SIGNAL_SITE_VALUES, SITE_ISLANDED_KEY, SITE_TITLE, WHAT_IF_FLAGS
from .coordinator import BattMindCoordinator
from .coordinator.flexible import BattMindFlexibleLoad
from .utils.flexible import STATUS_PAUSED
from .coordinator.site import BattMindSite
from .entity import BattMindFlexibleEntity, BattMindUpdatingEntity

# the entities read the coordinator's data and change nothing
PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, BattMindSite):  # the main fuse (site entry): island operation
        async_add_entities([BattMindSiteIslanded(entry.runtime_data)])
        return
    if isinstance(entry.runtime_data, BattMindFlexibleLoad):  # a flexible load: whether it should run now
        async_add_entities([BattMindFlexibleRunNow(entry.runtime_data)])
        return
    coordinator: BattMindCoordinator = entry.runtime_data
    async_add_entities([
        BattMindProblem(coordinator),
        *(BattMindPriceHours(coordinator, key) for key in PRICE_HOURS_KEYS),
        BattMindExportStop(coordinator),
        *(BattMindWhatIfFlag(coordinator, key, part) for key, part in WHAT_IF_FLAGS.items()),
    ])


class BattMindProblem(BattMindUpdatingEntity, BinarySensorEntity, RestoreEntity):
    """On while something needs the user's attention (coordinator/problems.py), with the list in the attributes. Unknown until the
    checks have run after a start. What is shown is kept over a restart, so a problem that goes on keeps its time."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, "binary_sensor", PROBLEM_KEY)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+): nothing set up in
        async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        # before the base listens, so the first state written has the problems from before the restart
        if (last := await self.async_get_last_extra_data()) is not None:
            self.coordinator.problems.restore(last.as_dict(), dt_util.utcnow().timestamp())
        await super().async_added_to_hass()

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return RestoredExtraData(self.coordinator.problems.as_dict(dt_util.utcnow().timestamp()))

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.problems.state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.coordinator.problem_attributes


class BattMindSiteIslanded(BinarySensorEntity):
    """On while the grid is gone and an island limit is set (coordinator/site.py), like Cable Juice Planner's sensor, but only while
    the protection is on (the island fields count only then) and a reload starts from not islanded (CJP hands its state over). Off
    otherwise, also without a grid-available sensor. Only shown: BattMind itself does not act on it."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = SITE_ISLANDED_KEY
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, site: BattMindSite) -> None:
        self.site = site
        self._attr_unique_id = f"{site.entry.entry_id}_{SITE_ISLANDED_KEY}"
        self.entity_id = f"binary_sensor.battmind_{SITE_ISLANDED_KEY}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, site.entry.entry_id)},
            name=SITE_TITLE,
            manufacturer=MANUFACTURER,
            model=SITE_TITLE,
            entry_type=DeviceEntryType.SERVICE,
        )
        self._shown: tuple[Any, ...] | None = None

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+): nothing set up in
        async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._shown = (self.available, self.is_on, self.extra_state_attributes)
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SITE_VALUES, self._update))

    @callback
    def _update(self) -> None:
        shown = (self.available, self.is_on, self.extra_state_attributes)
        if shown == self._shown:
            return
        self._shown = shown
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self.site.values is not None

    @property
    def is_on(self) -> bool | None:
        values = self.site.values
        return None if values is None else values.islanded

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        values = self.site.values
        if values is None:
            return None
        return {"island_limit": values.island_limit, "island_binds": values.islanded and any(values.island_limit < fuse for fuse in values.fuse)}


class BattMindFlexibleRunNow(BattMindFlexibleEntity, BinarySensorEntity):
    """On while the flexible load should run (coordinator/flexible.py): inside a run of the plan, which the runtime follows with
    the clock. Off without a plan (no battery, no price provider, a failed calculation, invalid settings; `reason` says which),
    except for the min run lock of a block that runs (an automation that follows it turns the load off until the battery's
    first plan, never on by a guess), outside the runs and after the window. The user's automation switches the load; BattMind
    never does."""

    # the runs of the window are the large part: not for the recorder (the rest are a few scalars)
    _unrecorded_attributes = frozenset({"runs"})

    def __init__(self, load: BattMindFlexibleLoad) -> None:
        super().__init__(load, "binary_sensor", FLEXIBLE_RUN_NOW_KEY)

    def _what_is_shown(self) -> tuple[Any, ...]:
        return (self.is_on, self.extra_state_attributes)

    @property
    def is_on(self) -> bool:
        return self.load.is_on()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        load = self.load
        plan = load.plan
        now = load.now_local()
        need = load.need_seconds()

        def hours(seconds: float | None) -> float | None:
            return None if seconds is None else round(seconds / 3600, 2)

        return {
            # the planning switch off: paused (nothing planned, nothing run), not "no plan"
            "status": STATUS_PAUSED if not load.planning else (plan.status if plan else None),
            # why there is no plan (the runtime's reason) before what the planner says
            "reason": load.reason if load.reason is not None or plan is None else plan.reason,
            "window_start": load.iso(plan.window_start if plan else load.window_start),
            "window_end": load.iso(plan.window_end if plan else load.window_end),
            # each edge with the offset of the pass it really lies in (the repeated autumn hour). For control, follow the state
            # itself: a run that crosses the autumn change has its runs and next_change settled only once the plan is made again
            # at the change
            "runs": load.runs_iso(),
            "need_hours": hours(plan.need_seconds) if plan else hours(need),
            "planned_hours": hours(plan.planned_seconds) if plan else None,
            "remaining_hours": hours(plan.remaining_seconds) if plan else None,
            "done_hours": hours(load.done_seconds) if load.settings is not None else None,
            "starts_used": load.starts_used,
            "cost_index": None if plan is None or plan.cost_index is None else round(plan.cost_index, 4),
            "mandatory_only": plan.mandatory_only if plan else None,
            "known_until": load.iso(plan.known_until) if plan else None,
            # None: every price slot could be chosen; else the plan was made on groups of this many minutes (the work budget)
            "resolution_minutes": plan.resolution_minutes if plan else None,
            "next_change": None if (change := load.upcoming(load.next_change(now))) is None else change.isoformat(timespec="minutes"),
            **self._fuse_attributes(),
        }

    def _fuse_attributes(self) -> dict[str, Any]:
        """The main fuse's part, only for a load that waits for room under it (coordinator/flexible_fuse.py)."""
        load, fuse = self.load, self.load.fuse
        if fuse is None:
            return {}
        now, retry_at = dt_util.utcnow(), fuse.retry_at()
        return {
            "fuse_status": fuse.status,
            "fuse_reason": fuse.reason,
            "fuse_since": None if fuse.since is None else dt_util.as_local(fuse.since).isoformat(timespec="seconds"),
            "fuse_retry_at": None if retry_at is None else dt_util.as_local(retry_at).isoformat(timespec="seconds"),
            # the current per phase a start needs (A)
            "fuse_needed": None if fuse.needed is None else round(fuse.needed, 1),
            "fuse_held_hours": round(fuse.held_seconds / 3600, 2),
            "fuse_late": load.fuse_late(now),
            "fuse_missed_hours": fuse.missed_hours,
        }


def _local(value: Any) -> datetime.datetime | None:
    """An ISO time of the engine as naive local time (the repeated autumn hour matches both of its halves), None if unreadable."""
    moment = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if moment is None:
        return None
    return dt_util.as_local(moment).replace(tzinfo=None) if moment.tzinfo else moment


class BattMindPriceHours(BattMindUpdatingEntity, BinarySensorEntity):
    """On in the x cheapest (cheap_now) or dearest (expensive_now) hours of the day (engine/live_values.py).

    The engine publishes the chosen hours of the days it has real prices for and the end of the last such day (known_until); this
    entity follows the clock itself, so the state changes at the hour and never stays on because a calculation failed or came
    late. After known_until, or without hours, it is off.
    """

    # the hours of two days: not for the recorder
    _unrecorded_attributes = frozenset({"hours"})

    def __init__(self, coordinator: BattMindCoordinator, key: str) -> None:
        super().__init__(coordinator, "binary_sensor", key)
        self._hours: list[datetime.datetime] = []
        self._known_until: datetime.datetime | None = None
        self._unsub_timer: CALLBACK_TYPE | None = None

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: the timer set up in async_added_to_hass is not keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._read_published()
        self._schedule()
        self.async_on_remove(self._cancel_timer)

    def _read_published(self) -> None:
        attributes = self.coordinator.attributes.get(self._key) or {}
        hours = attributes.get("hours")
        self._hours = sorted(hour for hour in (_local(value) for value in hours) if hour is not None) if isinstance(hours, list) else []
        self._known_until = _local(attributes.get("known_until"))

    @staticmethod
    def _now() -> datetime.datetime:
        return dt_util.now().replace(tzinfo=None)

    def _on_at(self, moment: datetime.datetime) -> bool:
        if self._known_until is None or moment >= self._known_until:
            return False
        return any(hour <= moment < hour + datetime.timedelta(hours=1) for hour in self._hours)

    def _next_change(self, moment: datetime.datetime) -> datetime.datetime | None:
        """The next hour start or end (or known_until) after moment at which the state changes."""
        if self._known_until is None or moment >= self._known_until:
            return None
        state = self._on_at(moment)
        edges = sorted({edge for hour in self._hours for edge in (hour, hour + datetime.timedelta(hours=1)) if edge > moment} | {self._known_until})
        return next((edge for edge in edges if self._on_at(edge) != state), None)

    @callback
    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    @callback
    def _schedule(self) -> None:
        """A timer at the next hour start or end: the state follows the clock without a new calculation."""
        self._cancel_timer()
        edges = [edge for hour in self._hours for edge in (hour, hour + datetime.timedelta(hours=1))]
        if self._known_until is not None:
            edges.append(self._known_until)
        now = self._now()
        upcoming = [edge for edge in edges if edge > now]
        if not upcoming:
            return
        # naive local time to an aware one: dt_util picks the first of a repeated hour, which is early enough to update again
        when = dt_util.as_utc(min(upcoming).replace(tzinfo=dt_util.get_default_time_zone()))
        self._unsub_timer = async_track_point_in_time(self.hass, self._timer_fired, when)

    @callback
    def _timer_fired(self, _now: datetime.datetime) -> None:
        self._unsub_timer = None
        self.async_write_ha_state()
        self._schedule()

    @callback
    def _handle_update(self, key: Any) -> None:
        if key == self._key:
            self._read_published()
            self._schedule()
            self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return self._on_at(self._now())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = dict(self.coordinator.attributes.get(self._key) or {})
        now = self._now()
        change = self._next_change(now)
        attributes["next_change"] = change.replace(tzinfo=dt_util.get_default_time_zone()).isoformat(timespec="minutes") if change else None
        if self._known_until is not None and now >= self._known_until and attributes.get("reason") is None:
            attributes["reason"] = "expired"
        return attributes


class BattMindExportStop(BattMindUpdatingEntity, BinarySensorEntity):
    """On while the export should be stopped: the real sell price of the price period going on is below the threshold
    (engine/export_stop.py). The user's automation stops the export; BattMind never does.

    The engine decides per price period and publishes its end (period_end) and how long the value counts (valid_until); this
    entity enforces both itself: off at period_end until a new calculation judges the next period (reason expired), and
    unavailable after valid_until, so a calculation that fails or comes late never leaves an old "on" standing. Nothing is
    restored after a restart: unavailable until the first calculation."""

    # valid_until and period_end change with every calculation and period: the reason and the prices stay in the history
    _unrecorded_attributes = frozenset({"valid_until", "period_end"})

    def __init__(self, coordinator: BattMindCoordinator) -> None:
        super().__init__(coordinator, "binary_sensor", EXPORT_STOP_KEY)
        self._unsub_timer: CALLBACK_TYPE | None = None

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: the timer set up in async_added_to_hass is not keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._schedule()
        self.async_on_remove(self._cancel_timer)

    def _moment(self, attribute: str) -> datetime.datetime | None:
        """A published time as UTC, None when missing or without an offset (never read as local time)."""
        value = (self.coordinator.attributes.get(self._key) or {}).get(attribute)
        moment = dt_util.parse_datetime(value) if isinstance(value, str) else None
        return dt_util.as_utc(moment) if moment is not None and moment.tzinfo else None

    @staticmethod
    def _utcnow() -> datetime.datetime:
        return dt_util.utcnow()

    def _valid(self) -> bool:
        until = self._moment("valid_until")
        return until is not None and self._utcnow() < until

    def _in_period(self) -> bool:
        end = self._moment("period_end")
        return end is not None and self._utcnow() < end

    @callback
    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    @callback
    def _schedule(self) -> None:
        """A timer at the next of period_end and valid_until: the state follows the clock without a new calculation."""
        self._cancel_timer()
        now = self._utcnow()
        upcoming = [moment for moment in (self._moment("period_end"), self._moment("valid_until")) if moment is not None and moment > now]
        if upcoming:
            self._unsub_timer = async_track_point_in_time(self.hass, self._timer_fired, min(upcoming))

    @callback
    def _timer_fired(self, _now: datetime.datetime) -> None:
        self._unsub_timer = None
        self.async_write_ha_state()
        self._schedule()

    @callback
    def _handle_update(self, key: Any) -> None:
        if key == self._key:
            self._schedule()
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._key in self.coordinator.attributes and self._valid()

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.get(self._key) is True and self._valid() and self._in_period()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = dict(self.coordinator.attributes.get(self._key) or {})
        if self.coordinator.data.get(self._key) is True and not self._in_period():
            attributes["reason"] = "expired"  # the period is over and no calculation has judged the next one yet
        return attributes


class BattMindWhatIfFlag(BattMindUpdatingEntity, BinarySensorEntity):
    """On when the last what-if result has this part (monthly data, a capacity interval or a module comparison).

    The what-if view uses it to show a chart only when there is something to show.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BattMindCoordinator, key: str, part: str) -> None:
        super().__init__(coordinator, "binary_sensor", key)
        self._part = part

    @property
    def is_on(self) -> bool:
        view = self.coordinator.what_if_view
        return bool(view) and view.get(self._part) is not None
