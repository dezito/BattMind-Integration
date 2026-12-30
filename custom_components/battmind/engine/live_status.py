"""What the live notification shows (``notify_live_status``): the planned grid charging or sale that is going on now.

BattMind has no plug-in and no session, so the live notification follows a window: the periods in a row of the plan that
have the same action (grid charging, or a forced discharge: a sale), from the one going on to the end of the last of them.
The notification starts with the window, is updated in place when the end or the level changes, and is removed when the
window is over or the action is no longer that one (the plan changes with the prices and the level: a window can be
shortened, extended or cancelled between two runs). The other actions fill most of the day and are no news.

This only says what is wanted (``JobResult.live``); sending it is management/notifier.py's work. The end level is what the
plan says the window adds or sells from the level now (the plan holds only what is left of the period going on, so nothing
is scaled here): a forecast (the text says "about"), and it has no level at all without a fresh level reading. Nothing is shown for a held test action of the user's automation.
"""
from __future__ import annotations

import datetime
import logging

from ..utils.helpers import float_or_none, reset_time_to_hour

_LOGGER = logging.getLogger(__name__)

LIVE_ACTIONS = ("grid_charging", "force_discharge")
# a window never looks further than this (a plan covers a few days)
LIVE_MAX_PERIODS = 200


class LiveStatus:
    """The window of the live notification, from the plan."""

    def live_status_update(self, action: str, held: bool) -> None:
        """After every plan: report the window going on now, or none. Never stops the plan."""
        if self._out is None:
            return
        try:
            want = None if held or action not in LIVE_ACTIONS else self._status_window(action)
            self._out.live, self._out.live_known = want, True
        except Exception:  # noqa: BLE001 - a notification that breaks must not stop the plan
            _LOGGER.exception("The live notification window could not be worked out")
            self._out.live, self._out.live_known = None, True  # (not a window that went on: the phone must not keep an old end)

    def live_status_clear(self) -> None:
        """The battery action was ended (a calculation that keeps failing): nothing is going on."""
        if self._out is not None:
            self._out.live, self._out.live_known = None, True

    def _status_window(self, action: str) -> dict | None:
        now = self.now().replace(tzinfo=None)
        level = self.get_battery_level_or_none(stale_ok=False)
        if action == "grid_charging":
            window = self._status_charge_window(now)
            drop = False
        else:
            window = self._status_sale_window(now)
            drop = True
        if window is None:
            return None
        end, amount = window
        end_level = None
        if level is not None and amount is not None:
            end_level = level - amount if drop else level + amount
            floor = max(
                float(self.config["solar"]["powerwall_battery_level_min"]), self.usage_reserve_level(), self.storm_floor_now(),
                self.level_target_floor_now(),
            )
            end_level = max(end_level, min(floor, level)) if drop else min(end_level, 100.0)
        return {
            "kind": action,
            "end": end.strftime("%H:%M"),
            "level": level,
            "end_level": end_level,
        }

    def _status_charge_window(self, now: datetime.datetime) -> tuple[datetime.datetime, float | None] | None:
        """(the end, the percent the window adds from now), the periods of grid charging in a row from the one going on."""
        start = self.current_hour_in_charge_hours()
        if start is None:
            return None
        provider = self.price_provider

        def period_end(timestamp: datetime.datetime) -> datetime.datetime:
            return provider.buy_period_end(timestamp) if provider is not None else reset_time_to_hour(timestamp) + datetime.timedelta(hours=1)

        end = period_end(start)
        gained: float | None = 0.0
        seen = {start}
        timestamp = start
        for _ in range(LIVE_MAX_PERIODS):
            session = self.charge_hours.get(timestamp)
            part = float_or_none(session.get("battery_level")) if isinstance(session, dict) else None
            if part is None or part < 0:
                gained = None  # a period without a figure: the end level is not known (never a guess)
            elif gained is not None:
                gained += part  # (the plan holds only what is left of the period going on)
            if end in seen or end not in self.charge_hours:
                break
            seen.add(end)
            timestamp, end = end, period_end(end)
        return end, gained

    def _status_sale_window(self, now: datetime.datetime) -> tuple[datetime.datetime, float | None] | None:
        """(the end, the percent the window sells from now), the sale periods in a row from the one going on."""
        sales = self._plan_today().get("force_discharge_timestamps", {})
        provider = self.price_provider

        def period_length(timestamp: datetime.datetime) -> datetime.timedelta:
            return datetime.timedelta(minutes=60 / (provider.sell_periods_in_hour(timestamp) if provider is not None else 1))

        start = self.current_period_in_force_discharge()
        if start is None:
            return None
        timestamp = start
        end = start + period_length(start)
        kwh: float | None = 0.0
        for _ in range(LIVE_MAX_PERIODS):
            sale = sales.get(timestamp)
            part = float_or_none(sale.get("kwh")) if isinstance(sale, dict) else None
            if part is None or part < 0:
                kwh = None
            elif kwh is not None:
                kwh += part
            if end not in sales:
                break
            timestamp, end = end, end + period_length(end)
        return end, None if kwh is None else self.kwh_to_percentage(kwh)
