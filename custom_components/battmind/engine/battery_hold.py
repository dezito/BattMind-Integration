"""Holding the battery for another consumer (the action battmind.hold_battery).

Another integration (Degree Dealer: an electric heater on cheap grid power) asks BattMind to keep the home battery from
discharging for a few minutes. Only the PUBLISHED action changes: discharge_allowed (normal operation, the battery feeds the
house) is published as force_solar_only_charging, which charges from the sun and does not discharge. The plan, its rules and
its history are not changed, and a hold never overrides a temperature stop, a planned sale, grid charging, a blocked solar
charge, the automation test, or the max. age rule (old energy must leave the battery, so it is not held).

Holds are engine memory only: a restart or an unload leaves none. Every source has its own expiry, stored as an aware UTC
time (a DST change is not read from the naive local clock); asking again replaces it, minutes 0 releases it. The battery is
held while any source holds it. Times are converted to Home Assistant's time zone only for what is shown.
"""
from __future__ import annotations

import datetime
import logging

from ..const import BATTERY_HOLD_ACTION, BATTERY_HOLD_KEEPS
from .planning import FORCED_ACTION_FAILURES

_LOGGER = logging.getLogger(__name__)


def hold_effect(action: str, unsupported: frozenset[str] | set[str], old_energy: bool = False) -> tuple[str, str | None]:
    """The action published for the plan's action while a hold is on, and why the battery is not held (None: it is held).

    The reasons (the response of battmind.hold_battery): old_energy (the max. age rule sells or uses old energy in this hour),
    not_supported (the inverter can not run force_solar_only_charging), planned_sale (the plan sells: force_discharge),
    blocked_solar_charge (the battery feeds the house at full power while the surplus is sold), not_running (no action).
    """
    if action in BATTERY_HOLD_KEEPS:
        return action, None  # the battery does not discharge into the house anyway
    if action == "discharge_allowed":
        if old_energy:
            return action, "old_energy"
        if BATTERY_HOLD_ACTION in unsupported:
            return action, "not_supported"
        return BATTERY_HOLD_ACTION, None
    if action == "force_discharge":
        return action, "planned_sale"
    if action == "blocked_solar_charge":
        return action, "blocked_solar_charge"
    return action, "not_running"


class BatteryHold:
    """The holds of other consumers and what the action sensor publishes because of them."""

    def battery_hold_set(self, source: str, minutes: int) -> dict:
        """battmind.hold_battery: the source holds the battery for minutes (replacing its expiry), or releases it (0).

        While the calculation keeps failing no hold is taken: the answer is not_running (see _battery_hold_state)."""
        if minutes > 0 and self.error_count < FORCED_ACTION_FAILURES:
            self._source_holds[source] = self._hold_now() + datetime.timedelta(minutes=minutes)
        else:
            self._source_holds.pop(source, None)
        return self.battery_hold_refresh(source)

    def battery_hold_refresh(self, source: str | None = None) -> dict:
        """Publish what the holds say now, without a calculation: the plan's action as it stands, held or not.

        Returns {"held", "until", "reason", "next_expiry"}: held is whether the battery does not discharge now, until the
        source's own expiry while it is held by that source (else None), next_expiry (aware UTC) the first expiry to come.
        """
        self._prune_source_holds()
        action = self.last_powerwall_action
        if action and self._automation_hold is None:
            # the test holds the sensor while it runs: it is not changed here
            published = self.battery_hold_published(action)
            if published != self._published_action:
                self.set_state("powerwall_action", published)
                self._published_action = published
                self.plan_check_note("test" if published != action else action)
                if self.error_count == 0:  # a failing calculation keeps its own rule text
                    self.set_charging_rule(f"{self.battery_hold_text()}\n{self._plan_rule}" if published != action else self._plan_rule)
                self.publish_appliance_advice()  # the battery covers nothing of a run while it is held (engine/appliance_advice.py)
            self._set_battery_hold_attributes(published != action)
        held, reason = self._battery_hold_state()
        until = self._source_holds.get(source) if source is not None else None
        return {
            "held": held,
            "until": self._battery_hold_iso(until) if held and until is not None else None,
            "reason": reason,
            "next_expiry": min(self._source_holds.values(), default=None),
        }

    def battery_hold_action(self, action: str, old_energy: bool) -> str | None:
        """The action to publish instead of action because of the holds, None when they change nothing."""
        self._prune_source_holds()
        if not self._source_holds:
            return None
        published, _reason = hold_effect(action, self.unsupported_actions(), old_energy)
        return published if published != action else None

    def battery_hold_published(self, action: str) -> str:
        """What the sensor should show for the plan's action now (the holds applied; the test is not looked at here)."""
        if not self._source_holds:
            return action
        return hold_effect(action, self.unsupported_actions(), self._plan_old_energy)[0]

    def battery_hold_text(self) -> str:
        """The rule text shown while a hold is on: who holds the battery, until when."""
        until = max(self._source_holds.values(), default=None)
        return self.t(
            "ui.battery_hold.rule",
            sources=", ".join(sorted(self._source_holds)),
            until=self._local_hhmm(until) if until is not None else "",
        )

    def _set_battery_hold_attributes(self, changed: bool) -> None:
        """held_by and held_until of the action sensor while a hold changes what is published (else both None)."""
        if changed and self._source_holds:
            self.set_attr("powerwall_action", "held_by", sorted(self._source_holds))
            self.set_attr("powerwall_action", "held_until", self._battery_hold_iso(max(self._source_holds.values())))
        else:
            self.set_attr("powerwall_action", "held_by", None)
            self.set_attr("powerwall_action", "held_until", None)

    def _battery_hold_state(self) -> tuple[bool, str | None]:
        """Whether the battery does not discharge now, and why not (None when it does not discharge)."""
        if self._automation_hold is not None:
            return False, "automation_test"  # the test's own action is on the sensor: a hold is not taken over it
        action = self.last_powerwall_action
        if not action or self.error_count >= FORCED_ACTION_FAILURES:
            return False, "not_running"
        if not self._source_holds:
            # nothing holds it: the plan's own action says whether the battery is kept from discharging
            return (True, None) if action in BATTERY_HOLD_KEEPS else (False, "released")
        _published, reason = hold_effect(action, self.unsupported_actions(), self._plan_old_energy)
        return reason is None, reason

    def _prune_source_holds(self) -> None:
        now = self._hold_now()
        for source, until in list(self._source_holds.items()):
            if now >= until:
                _LOGGER.info("The battery hold of %s ran out", source)
                del self._source_holds[source]

    def _hold_now(self) -> datetime.datetime:
        """The real clock, aware (UTC). A snapshot without it converts its local time (the fold of a repeated hour is lost)."""
        snapshot = self._snap
        if snapshot.now_utc is not None:
            return snapshot.now_utc
        return snapshot.now.replace(tzinfo=snapshot.tz).astimezone(datetime.timezone.utc)

    def _local_hhmm(self, moment: datetime.datetime) -> str:
        return moment.astimezone(self._snap.tz).strftime("%H:%M")

    def _battery_hold_iso(self, moment: datetime.datetime) -> str:
        """An aware UTC time as local time with the offset of Home Assistant's time zone."""
        return moment.astimezone(self._snap.tz).isoformat(timespec="seconds")
