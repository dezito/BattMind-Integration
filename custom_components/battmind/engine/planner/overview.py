"""The overview markdown of the plan."""
from __future__ import annotations

import datetime
import logging
import math
from collections import defaultdict

from ...const import price_decimals
from ...utils.flexible_overview import FLEXIBLE_OVERVIEW_MARKER
from ...utils.formatting import emoji_parse, emoji_text_format
from ...utils.helpers import day_of_week_text, float_or_none, reset_time_to_hour
from ..plan_value import STORED_VALUE_ROW
from ._helpers import _group_hour_rules, _join_timestamps_by_hour, _joined_reason

_LOGGER = logging.getLogger(__name__)


def _finite(value) -> float | None:
    number = float_or_none(value)
    return number if number is not None and math.isfinite(number) else None


def _ev_hour(value, tz) -> datetime.datetime | None:
    """The local (naive) hour of a Cable Juice Planner charge_plan time."""
    try:
        timestamp = datetime.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(tz)
    return reset_time_to_hour(timestamp)


_STRIP = {"charge": "🟩", "sell": "🟧", "solar": "🟨", "hold": "🟦", "normal": "⬜", "past": "⬛"}
_STRIP_SOURCES = (  # later wins: what the hour does to the battery
    ("blocked_discharge_timestamps", "hold"),
    ("blocked_solar_charge_timestamps", "solar"),
    ("force_discharge_timestamps", "sell"),
    ("charging_sessions", "charge"),
)


def _naive(timestamp) -> datetime.datetime:
    """A timestamp (datetime or ISO text) as a naive local datetime."""
    if isinstance(timestamp, str):
        timestamp = datetime.datetime.fromisoformat(timestamp)
    return timestamp.replace(tzinfo=None)


def _day_strip(data: dict, now: datetime.datetime) -> str:
    """One square per hour of the day in two rows of 12 (what the plan does with the battery that hour)."""
    kinds: dict[int, str] = {}
    for source, kind in _STRIP_SOURCES:
        for timestamp in data[source]:
            kinds[_naive(timestamp).hour] = kind
    start = _naive(data["start_of_day"])
    cells = [
        _STRIP["past"] if start + datetime.timedelta(hours=hour + 1) <= now else _STRIP[kinds.get(hour, "normal")]
        for hour in range(24)
    ]
    return "<br>".join(f"**{first:02d}:00-{first + 11:02d}:59** {''.join(cells[first:first + 12])}" for first in (0, 12))


SOLAR_DAY_MIN_KWH = 0.1  # an hour with less surplus than this is no sun hour in the day text
SOLAR_DAY_TO_GRID_MIN_KWH = 0.5  # the surplus after the battery is full is only mentioned from this much
SOLAR_DAY_FULL_MARGIN = 0.5  # % under the maximum level that still counts as full


def _hour_ranges(hours: list[int]) -> str:
    """Hours of the day as ranges: [10, 11, 12, 15] -> '10:00-13:00, 15:00-16:00'."""
    ranges: list[list[int]] = []
    for hour in sorted(hours):
        if ranges and ranges[-1][1] == hour:
            ranges[-1][1] = hour + 1
        else:
            ranges.append([hour, hour + 1])
    return ", ".join(f"{first:02d}:00-{end:02d}:00" for first, end in ranges)


def _day_kwh(data: dict, key: str, field: str) -> float:
    """The kWh of a plan part of a day (missing or broken values count as 0)."""
    return sum(_finite(value.get(field)) or 0.0 for value in data[key].values() if isinstance(value, dict))


class Overview:
    """The overview markdown of the plan."""

    def _log_plan_summary(self, charging_plan: dict, charge_hours: dict) -> None:
        """One INFO line per new plan + the details at DEBUG."""
        days = [day for day in charging_plan if isinstance(day, int)]
        charges = sorted(ts for ts in charge_hours if isinstance(ts, datetime.datetime))
        sales = sorted(ts for day in days for ts in charging_plan[day]["force_discharge_timestamps"])
        blocked = sum(len(charging_plan[day]["blocked_discharge_timestamps"]) for day in days)
        blocked_solar = sum(len(charging_plan[day]["blocked_solar_charge_timestamps"]) for day in days)
        cost = charge_hours.get("total_cost", 0.0)
        cost_text = "–" if cost is None else f"{cost:.2f}"  # "–": no charge of the plan has a price
        if charge_hours.get("kwh_without_price"):
            cost_text += f" + {charge_hours['kwh_without_price']:.2f} kWh without a price"
        _LOGGER.info(
            "New plan: %s charge hours (%.2f kWh, %s), %s sell periods, %s blocked discharge hours, %s blocked solar hours",
            len(charges), charge_hours.get("total_kwh", 0.0), cost_text, len(sales), blocked, blocked_solar,
        )
        for ts in charges:
            rules = [key for key, value in charge_hours[ts].items() if value is True]
            _LOGGER.debug("  charge %s: %.2f kWh at %s/kWh (%s)", ts, charge_hours[ts]["kWh"], charge_hours[ts]["Price"], ", ".join(rules))
        for day in days:
            for ts, data in sorted(charging_plan[day]["force_discharge_timestamps"].items()):
                _LOGGER.debug("  sell %s: %.2f kWh, profit %.2f (%s)", ts, data["kwh"], data["profit"], data["title"])

    def _plan_overview(self, overview: list[str], charging_plan: dict, days: list[int]) -> None:
        """📅 The charge/discharge plan: the result, then per day the hours of the day, the totals and the rows (hours with the same rule joined)."""
        t = self.t
        prefix = "ui.cheap_grid_charge_hours"
        valuta = t("ui.common.valuta")
        valuta_kwh = t("ui.common.valuta_kwh")
        try:
            overview.append("<center>\n")
            overview.append(f"## 📅 {t(f'{prefix}.plan_title')} ##")
            try:
                overview.extend(self._plan_summary_lines(valuta, valuta_kwh))  # the result first, then the schedule
            except Exception as err:  # noqa: BLE001 - the schedule is shown even without the key figures
                _LOGGER.exception("Failed to create the key figures of the plan: %s", err)
            now = self.now().replace(tzinfo=None)
            shadow = self.optimizer_shadow or {}
            # 💯 a due full charge the plan that controls the battery can't reach before its deadline (dropped)
            full_charge = getattr(self, "full_charge_plan", None)
            if full_charge and (full_charge.get("optimal_dropped") if shadow.get("controls") else not full_charge.get("rules_reached")):
                # the level the plan aims at (max - FULL_CHARGE_MARGIN): 99, or 94.5 for a max. level of 95.5 (not rounded away)
                level_text = f"{round(full_charge['full_level'], 1):g}"
                overview.append(f"\n💯 {t(f'{prefix}.full_charge_dropped', level=level_text)}\n")
            # ⏰ the battery level target: that it is on, what to expect and what it costs extra
            overview.extend(f"\n{line}\n" for line in self.level_target_lines())
            # 🤫 the quiet hours and 👆 the hours the user has chosen
            overview.extend(f"\n{line}\n" for line in self.grid_hours_lines())
            level_key = "battery_level" if shadow.get("controls") else "rules_battery_level"  # the plan that controls the battery
            levels = {_naive(hour["hour"]): hour.get(level_key) for hour in shadow.get("hours", []) if isinstance(hour, dict) and hour.get("hour")}
            body: list[str] = []
            later: list[str] = []  # the days after tomorrow, behind "show all days"
            planned_any = False  # a day with a planned charge or sale (a day with only the reasons for no charge or sale is no plan)
            for day in days:
                data = charging_plan[day]
                joined = {}
                joined.update(data["force_powerwall_max_hours_old_discharge_timestamps"])
                joined.update(data["blocked_discharge_timestamps"])
                joined.update(data["blocked_solar_charge_timestamps"])
                joined.update(
                    _join_timestamps_by_hour(
                        data["force_discharge_timestamps"],
                        valuta,
                        t("ui.common.total"),
                        lambda timestamp: self.price_provider.sell_periods_in_hour(timestamp) if self.price_provider else 1,
                    )
                )
                joined.update(data["charging_sessions"])
                # why nothing is sold that day: the planner's own reason (selling.py), shown only while the day has no sale
                no_sale_reason = "" if data["force_discharge_timestamps"] else data.get("force_discharge_timestamps_empty") or ""
                # why nothing is charged from the grid that day (engine/plan_value.py), likewise
                no_charge_reason = "" if data["charging_sessions"] else data.get("charging_sessions_empty") or ""
                if not joined and not no_sale_reason and not no_charge_reason:
                    continue
                planned_any = planned_any or bool(joined)
                lines = body if day <= 1 else later
                weekday = t(f"ui.calendar.weekday_names.{day_of_week_text(data['start_of_day'])}")
                day_name = f"{t(f'{prefix}.today' if day == 0 else f'{prefix}.tomorrow')} · " if day <= 1 else ""
                bought = _day_kwh(data, "charging_sessions", "kWh")
                sold = _day_kwh(data, "force_discharge_timestamps", "kwh")
                lines.append(f"#### {day_name}{weekday} {data['start_of_day'].strftime('%d/%m')}\n")
                lines.append(f"{_day_strip(data, now)}<br>📈 {bought:.1f} kWh · 📤 {sold:.1f} kWh\n")
                if no_charge_reason:
                    lines.append(f"{no_charge_reason}\n")
                if no_sale_reason:
                    lines.append(f"{no_sale_reason}\n")
                if not joined:
                    continue
                lines.append(f"| {t('ui.common.time')} | {t(f'{prefix}.action')} | 🔋 |")
                lines.append("|:---|:---|---:|")
                rows = [
                    (timestamp, value["reason"] if isinstance(value, dict) and "reason" in value else value)
                    for timestamp, value in sorted(joined.items(), key=lambda kv: kv[0])
                ]
                # a charge session is for its price period (15 minutes with 15 minute prices, the hour without), with the rules
                # and with the optimiser alike (split_hour_charge puts its hours in their cheapest periods)
                period_ends = {} if not self.price_provider else {
                    timestamp: self.price_provider.buy_period_end(timestamp) for timestamp in data["charging_sessions"]
                }
                for group in _group_hour_rules(rows, period_ends):
                    first, last = group[0][0], group[-1][0]
                    end = period_ends.get(last)
                    if end is None:
                        end = joined.get(last, {}).get("period_end") if isinstance(joined.get(last), dict) else None
                    if end is None:
                        end = reset_time_to_hour(last) + datetime.timedelta(hours=1)  # every range ends when the next begins
                    reason = group[0][1] if len(group) == 1 else _joined_reason(group)
                    level = _finite(levels.get(reset_time_to_hour(last)))  # the level at the end of the row
                    level_text = f"{level:.0f}%" if level is not None else "–"
                    lines.append(f"| **{first.strftime('%H:%M')}-{end.strftime('%H:%M')}** | {reason} | {level_text} |")
                lines.append("\n")
            if body or later:
                overview.append(
                    "\n" + " · ".join(f"{_STRIP[kind]} {t(f'{prefix}.legend_{kind}')}" for kind in ("charge", "sell", "solar", "hold", "normal", "past")) + "\n"
                )
            overview.extend(body)
            if later:
                overview.append(f"<details><summary><b>{t(f'{prefix}.show_all_days')}</b></summary>\n")
                overview.extend(later)
                overview.append("</details>\n")
            if not planned_any:
                overview.append(f"**{t(f'{prefix}.no_upcoming_charging_planned')}**\n")

            # all prices offline, or hours the provider has no price for, filled from the price history
            if self.grid_price_cache.get("missing_hours"):
                n_pairs = 4
                overview.append(f"\n\n<details><summary><b>{t('ui.cheap_grid_charge_hours.offline_prices')}!!!</b></summary>\n")
                by_day = defaultdict(list)
                for ts, price in sorted((ts, self.buy_value(price)) for ts, price in self.grid_price_cache["missing_hours"].items()):
                    by_day[ts.date()].append((ts.strftime("%H:%M"), f"{price:.2f}{valuta}"))
                for day_date in sorted(by_day):
                    rows = by_day[day_date]
                    overview.append(f"\n<b>{day_date.strftime('%d/%m')}</b>\n")
                    heads = [t("ui.common.time"), t("ui.common.price")] * n_pairs
                    overview.append("| " + " | ".join(heads) + " |\n| " + " | ".join([":---:", "---:"] * n_pairs) + " |")
                    for i in range(0, len(rows), n_pairs):
                        slice_pairs = rows[i:i + n_pairs]
                        while len(slice_pairs) < n_pairs:
                            slice_pairs.append(("&nbsp;", "&nbsp;"))
                        cells = []
                        for time_text, price_text in slice_pairs:
                            cells += [f"**{time_text}**", f"*{price_text}*"]
                        overview.append("| " + " | ".join(cells) + " |")
                    overview.append("")
                overview.append("\n</details>\n\n")
            overview.append("</center>\n")
            overview.append("***")
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Failed to create the charge/discharge plan overview: %s", err)

    def _solar_day_start_level(self, charging_plan: dict, day: int, hour: int) -> float | None:
        """The battery level in the plan at the start of an hour: the level at the end of the hour before (the first part of an
        hour's list is not the start level when the hour hits the maximum or minimum: the planner then writes [max, 0.0]).
        None when the plan has no level for it."""
        if hour > 0:
            previous = (charging_plan.get(day) or {}).get("battery_level_flow", {}).get(hour - 1)
        else:
            previous = (charging_plan.get(day - 1) or {}).get("battery_level_flow", {}).get(23) if day > 0 else None
        if previous:
            return sum(previous)
        if day == 0 and hour == self.now().hour:
            return _finite(self.get_battery_level())  # the hour that is going on: the level now
        return None

    def _solar_day_lines(self, charging_plan: dict, days: list[int]) -> list[str]:
        """☀️ One sentence per day (today and tomorrow) about the sun, from the same figures as the plan: the surplus per hour
        the plan counts on, when the battery is full, how much surplus there is no room for in it, and the hours solar charging
        is held back. What happens to that surplus is not said (it may go to the grid or to a car).

        Text only, never a decision. Without solar charging in the plan, or when the forecast does not cover all 24 hours of the day
        (the hour of a value would be a guess), a day has no text."""
        if not self.enabled("solar_charging"):
            return []
        t = self.t
        prefix = "ui.cheap_grid_charge_hours"
        maximum = self.config["solar"]["powerwall_battery_level_max"]
        now = self.now().replace(tzinfo=None)
        # the surplus without the caution with the solar forecast and what it has taken off (engine/solar_caution.py), {} without it
        caution = {row["day"]: (row["normal_kwh"], row["normal_kwh"] - row["kwh"]) for row in self.solar_caution_days()} if self.solar_caution_on() else {}
        lines = []
        for day in days:
            data = charging_plan.get(day)
            if day > 1 or not data:
                continue
            solar = data.get("solar_kwh_prediction") or []
            # an hour without a value is 0.0 in the list: the day is complete only when all 24 hours had one
            if len(solar) != 24 or data.get("solar_known_hours", len(solar)) != 24:
                continue
            surplus = [_finite(value) or 0.0 for value in solar]
            hours = [hour for hour in range(24) if (day > 0 or hour >= now.hour) and surplus[hour] >= SOLAR_DAY_MIN_KWH]
            normal_kwh, taken_kwh = caution.get(day, (0.0, 0.0))
            day_name = t(f"{prefix}.today" if day == 0 else f"{prefix}.tomorrow")
            if not hours:
                if taken_kwh >= SOLAR_DAY_MIN_KWH - 1e-9:  # the caution took all of it: no sun line would read as no sun
                    lines.append(t(f"{prefix}.solar_day_caution_all", day=day_name, kwh=f"{normal_kwh:.1f}"))
                continue
            parts = [
                t(
                    f"{prefix}.solar_day_surplus", day=day_name, kwh=f"{sum(surplus[hour] for hour in hours):.1f}",
                    start=f"{hours[0]:02d}:00", end=f"{hours[-1] + 1:02d}:00",
                )
            ]
            if taken_kwh >= SOLAR_DAY_MIN_KWH - 1e-9:
                parts.append(t(f"{prefix}.solar_day_caution", kwh=f"{taken_kwh:.1f}"))
            flow = data.get("battery_level_flow") or {}
            levels = {hour: sum(flow[hour]) for hour in hours if flow.get(hour)}  # the level at the end of the hour
            first_level = self._solar_day_start_level(charging_plan, day, hours[0])
            if first_level is not None and first_level >= maximum - SOLAR_DAY_FULL_MARGIN:
                # the battery is full before the sun (the plan charged it from the grid, or it stayed full): no room for the surplus
                parts.append(t(f"{prefix}.solar_day_already_full", kwh=f"{sum(surplus[hour] for hour in hours):.1f}"))
            elif levels:
                full = next((hour for hour in hours if hour in levels and levels[hour] >= maximum - SOLAR_DAY_FULL_MARGIN), None)
                if full is not None:
                    parts.append(t(f"{prefix}.solar_day_full", level=f"{levels[full]:.0f}", at=f"{full + 1:02d}:00"))
                    after = sum(surplus[hour] for hour in hours if hour > full)
                    if after >= SOLAR_DAY_TO_GRID_MIN_KWH:
                        parts.append(t(f"{prefix}.solar_day_to_grid", kwh=f"{after:.1f}"))
                else:
                    last = max(levels)
                    parts.append(t(f"{prefix}.solar_day_rises", level=f"{levels[last]:.0f}", at=f"{last + 1:02d}:00"))
            start = data["start_of_day"]
            held = set()
            for timestamp in data.get("blocked_solar_charge_timestamps") or {}:
                try:
                    moment = _naive(timestamp)
                except (AttributeError, TypeError, ValueError):
                    continue  # a stamp that is no time says nothing about an hour
                if moment.date() == start.date():
                    held.add(moment.hour)
            if held:
                parts.append(t(f"{prefix}.solar_day_blocked", hours=_hour_ranges(held)))
            lines.append(" ".join(parts))
        return lines

    def _plan_summary_lines(self, valuta: str, valuta_kwh: str) -> list[str]:
        """The bill of the period without and with the battery (the plan that controls it), item by item."""
        shadow = self.optimizer_shadow or {}
        controls = shadow.get("controls", False)
        summary = shadow.get("summary_optimal" if controls else "summary_rules")
        if not summary:
            return []
        t = self.t
        prefix = "ui.cheap_grid_charge_hours.plan_summary"
        without, with_battery, profit = summary["without"], summary["with"], summary["profit"]
        # the bill with neither solar panels nor battery (engine/optimizer.py without_solar_and_battery()): a column of its own in
        # front of the others, and what the sun saves on its own. Not without a figure (never a column of 0).
        bare = shadow.get("without_all") if isinstance(shadow.get("without_all"), dict) else None

        # ≈: hours without a price (chosen by the user) are in the bill at the average price of the others; the line under it says so
        estimate, unpriced = ("≈", f"{summary['kwh_without_price']:.1f}") if "kwh_without_price" in summary else ("", "")

        def money(value: float, kwh: float | None = None, note: str = "", mark: str = "") -> str:
            text = f"{mark}{value:.2f} {valuta}"
            if kwh is not None:
                text += f" ({kwh:.1f} kWh)"
            return f"{text}<br>({note})" if note else text

        def row(label: str, without_value, with_value, bold: bool = False, difference: float | None = None, credit: bool = False,
                bare_value=None, mark: str = "") -> str:
            """(value, kWh, note) per column, None = not there (–); the difference is with minus without (the column without
            solar and battery has no difference of its own: it is the first column, only when there is one).

            credit: money the period brings in (sales, energy left) is stored as a negative bill item; it is shown as a positive
            amount that is taken off the bill, and the difference is of the shown amounts (more income is +).
            mark: "≈" when the amounts are estimated.
            """
            if credit:
                without_value = (-without_value[0], *without_value[1:]) if without_value else None
                with_value = (-with_value[0], *with_value[1:]) if with_value else None
            if difference is None:
                difference = (with_value[0] if with_value else 0.0) - (without_value[0] if without_value else 0.0)
            cells = [
                money(*without_value, mark=mark) if without_value else "–",
                money(*with_value, mark=mark) if with_value else "–",
                f"{mark}{difference:.2f}",
            ]
            if bare is not None:
                cells.insert(0, f"{approx}{money(*bare_value)}" if bare_value else "–")
            if bold:
                label, cells = f"**{label}**", [f"**{cell}**" for cell in cells]
            return f"| {label} | {' | '.join(cells)} |"

        start, end = summary["start"], summary["end"]
        days = ((end - start).total_seconds() / 3600 + 1) / 24 if start and end else 0.0
        period = (
            f"{start.strftime('%d/%m %H:%M')} - {end.replace(minute=59).strftime('%d/%m %H:%M')} ({days:.1f} {t(f'{prefix}.days')})"
            if start and end else "-"
        )
        requirements = (shadow.get("requirements") or {}).get("optimal" if controls else "rules", 0.0)
        requirements_line = (
            [f"| **🎯 {t(f'{prefix}.requirements')}** | {requirements:.2f} {valuta} |"] if requirements >= 0.005 else []
        )
        energy_without = (without["energy_value"], None, t(f"{prefix}.kept")) if abs(without["energy_value"]) >= 0.005 else None
        energy_with = (with_battery["energy_value"], None, t(f"{prefix}.left")) if abs(with_battery["energy_value"]) >= 0.005 else None
        # what the sun saves on its own: the bill of the period without battery (without its energy credit) against without solar
        # either; and what both save against neither (the sun's saving and the battery's profit)
        solar_lines: list[str] = []
        # the head is the emoji of the history's column (a text would take the width of the table); ≈ marks a figure that is estimated
        # from the hours that have a forecast use (engine/optimizer.py without_solar_and_battery())
        approx = "≈" if estimate or (bare is not None and bare.get("estimated")) else ""
        without_all_head = f"{emoji_parse({'without_solar_battery': True})} | " if bare is not None else ""
        if bare is not None:
            solar_saving = bare["paid"] - without["paid"] - without["earned"]
            solar_lines = [
                f"| **☀️ {t(f'{prefix}.solar_saves')}** | {approx}{solar_saving:.2f} {valuta} |",
                f"| **💰 {t(f'{prefix}.together_saves')}** | {approx}{solar_saving + profit:.2f} {valuta} |",
            ]
        return [
            f"\n<details><summary><b>💰 {t(f'{prefix}.total')}: {estimate}{profit:.2f} {valuta} ({estimate}{summary['profit_per_kwh']:.2f} {valuta_kwh})</b><br>"
            f"📈 {summary['charged_grid_kwh']:.1f} kWh · 📤 {with_battery['sold_kwh']:.1f} kWh · ☀️ {summary['charged_solar_kwh']:.1f} kWh</summary>\n",
            f"|  | {without_all_head}{t(f'{prefix}.without')} | {t(f'{prefix}.with')} | {t(f'{prefix}.difference')} |",
            "|:---|---:|---:|---:|---:|" if bare is not None else "|:---|---:|---:|---:|",
            row(f"💸 {t(f'{prefix}.paid')}", (without["paid"],), (with_battery["paid"],), bold=True, bare_value=(bare["paid"],) if bare else None, mark=estimate),
            row(
                f"↳ 🏠 {t(f'{prefix}.to_house')}", (without["house_cost"], without["house_kwh"]), (with_battery["house_cost"], with_battery["house_kwh"]),
                bare_value=(bare["house_cost"], bare["house_kwh"]) if bare else None, mark=estimate,
            ),
            row(f"↳ 📈 {t(f'{prefix}.to_battery')}", None, (with_battery["battery_cost"], with_battery["battery_kwh"]), mark=estimate),
            # the battery system's standby use bought from the grid (switch standby_drain_in_plan; only with a drain)
            *([row(f"↳ 💤 {t(f'{prefix}.to_standby')}", None, (with_battery["standby_cost"], with_battery["standby_kwh"]), mark=estimate)] if "standby_cost" in with_battery else []),
            row(f"💵 {t(f'{prefix}.earned')}", (without["earned"],), (with_battery["earned"],), bold=True, credit=True),
            row(f"↳ ☀️ {t(f'{prefix}.solar_surplus')}", (without["solar_income"], without["solar_kwh"]), (with_battery["solar_income"], with_battery["solar_kwh"]), credit=True),
            row(f"↳ 📤 {t(f'{prefix}.from_battery')}", None, (with_battery["sold_income"], with_battery["sold_kwh"]), credit=True),
            row(f"🛠️ {t(f'{prefix}.wear')}", None, (with_battery["wear"],)),
            row(f"🔋 {t(f'{prefix}.energy')}", energy_without, energy_with, credit=True),
            row(
                f"= {t(f'{prefix}.bill')}",
                (without["bill"],),
                (with_battery["bill"],),
                bold=True,
                difference=-profit,  # the same as the title (not rounded twice)
                bare_value=(bare["bill"],) if bare else None,
                mark=estimate,
            ),
            "",
            "|  |  |",
            "|:---|---:|",
            *solar_lines,
            f"| **🔋 {t(f'{prefix}.delivers')}** | {summary['delivered_house_kwh'] + with_battery['sold_kwh']:.1f} kWh "
            f"({summary['delivered_house_kwh']:.1f} {t(f'{prefix}.to_house_short')}, {with_battery['sold_kwh']:.1f} {t(f'{prefix}.sold_short')}) |",
            f"| **🔋 {t(f'{prefix}.charged')}** | {summary['charged_grid_kwh'] + summary['charged_solar_kwh']:.1f} kWh "
            f"({summary['charged_grid_kwh']:.1f} {t(f'{prefix}.from_grid')}, {summary['charged_solar_kwh']:.1f} {t(f'{prefix}.from_solar')}) |",
            f"| **🔋 {t(f'{prefix}.end_level')}** | {summary['end_level']:.0f}% |",
            f"| **📆 {t(f'{prefix}.period')}** | {period} |",
            f"| **🧠 {t(f'{prefix}.controlled_by')}** | {t(f'{prefix}.optimizer') if controls else t(f'{prefix}.rules')} |",
            *requirements_line,
            *self._ev_charging_lines(start, end, with_battery["bill"], valuta, valuta_kwh, estimate),
            f"\n*{t(f'{prefix}.note')}*",
            *([f"\n*{estimate} {t(f'{prefix}.without_price', kwh=unpriced)}*"] if estimate else []),
            *([f"\n*{t(f'{prefix}.solar_note')}*"] if bare is not None else []),
            "</details>\n",
        ]

    def _ev_charging_totals(self, start: datetime.datetime, end: datetime.datetime) -> list[dict]:
        """The planned charging of each Cable Juice Planner car in the hours start..end; kwh None = no valid plan."""
        tz = self._snap.tz if self._snap else None
        cars = []
        for car in self._snap.ev_charging if self._snap else []:
            plan = car.get("charge_plan")
            hours, kwh, cost, valid = set(), 0.0, 0.0, isinstance(plan, list)
            for row in plan or []:
                hour = _ev_hour(row.get("time"), tz)
                row_kwh = _finite(row.get("kwh"))
                row_cost = _finite(row.get("cost"))
                if row_cost is None and row_kwh is not None and (price := _finite(row.get("price"))) is not None:
                    row_cost = row_kwh * price  # a Cable Juice Planner without the cost per hour
                if hour is None or row_kwh is None or row_cost is None:
                    valid = False  # never count a broken plan as no charging
                    break
                if start <= hour <= end:
                    hours.add(hour)
                    kwh += row_kwh
                    cost += row_cost
            name = str(car.get("name") or "-").replace("|", "/")
            cars.append({"name": name, "hours": len(hours), "kwh": kwh, "cost": cost} if valid else {"name": name, "hours": None, "kwh": None, "cost": None})
        return cars

    def _ev_charging_lines(self, start, end, bill: float, valuta: str, valuta_kwh: str, estimate: str = "") -> list[str]:
        """🚗 The cars' planned charging in the period and the bill incl. the cars (only with Cable Juice Planner cars).
        estimate: "≈" when the bill is estimated."""
        cars = self._ev_charging_totals(start, end) if start and end else []
        if not cars:
            return []
        t = self.t
        prefix = "ui.cheap_grid_charge_hours.plan_summary"

        if all(car["kwh"] is not None and car["kwh"] <= 0.0 and not car["hours"] for car in cars):  # nothing to show, not even a bill
            return ["", f"**🚗 {t(f'{prefix}.ev_title')}:** {t(f'{prefix}.ev_none')}"]
        shown = [car for car in cars if car["kwh"] is None or car["kwh"] > 0.0 or car["hours"]]  # cars without charging add nothing

        def cells(hours: int, kwh: float, cost: float) -> list[str]:
            return [str(hours), f"{kwh:.1f}", f"{cost:.2f} {valuta}", f"{cost / kwh:.2f}" if kwh > 0.0 else "–"]

        lines = [
            "",
            f"**🚗 {t(f'{prefix}.ev_title')}**",
            "",
            f"| {t(f'{prefix}.ev_car')} | {t(f'{prefix}.ev_hours')} | kWh | {t('ui.common.price')} | {valuta_kwh} |",
            "|:---|---:|---:|---:|---:|",
        ]
        for car in shown:
            values = cells(car["hours"], car["kwh"], car["cost"]) if car["kwh"] is not None else ["–", "–", t(f"{prefix}.ev_unavailable"), "–"]
            lines.append(f"| {car['name']} | {' | '.join(values)} |")
        if all(car["kwh"] is not None for car in cars):  # not with a car missing: the totals would be too low
            total_cost = sum(car["cost"] for car in cars)
            if len(shown) > 1:
                total = cells(sum(car["hours"] for car in cars), sum(car["kwh"] for car in cars), total_cost)
                lines.append(f"| **{t(f'{prefix}.total')}** | {' | '.join(f'**{cell}**' for cell in total)} |")
            lines += ["", "|  |  |", "|:---|---:|", f"| **= {t(f'{prefix}.ev_bill')}** | **{estimate}{bill + total_cost:.2f} {valuta}** |"]
        lines.append(f"\n*{t(f'{prefix}.ev_note')}*")
        return lines

    def _stored_value_row(self) -> list[str]:
        """💎 What a kWh in the battery is worth to the plan now (engine/plan_value.py), with what the same kWh has cost; – and why when it
        is not known. No row without a plan that has looked for it."""
        stored = self.stored_value
        if not isinstance(stored, dict):
            return []
        t, prefix = self.t, "ui.cheap_grid_charge_hours.battery_level_expenses"
        valuta_kwh, decimals = t("ui.common.valuta_kwh"), price_decimals(self.config)
        value, cost = _finite(stored.get("value")), _finite(stored.get("cost"))
        if value is None:
            text = f"–<br>({t(f'{prefix}.stored_value_{stored.get('reason') or 'unknown'}', kwh=f'{stored.get('kwh') or 1.0:g}')})"
        else:
            text = f"**{value:.{decimals}f} {valuta_kwh}**"
            if cost is not None:
                text += f"<br>({t(f'{prefix}.stored_value_cost')} **{cost:.{decimals}f} {valuta_kwh}**)"
        return [f"{STORED_VALUE_ROW}{t(f'{prefix}.stored_value')}** | {text} |"]

    def _build_overview(self, charging_plan, charge_hours, battery_expenses, solar_over_production) -> list[str]:  # noqa: C901
        t = self.t
        valuta = t("ui.common.valuta")
        valuta_kwh = t("ui.common.valuta_kwh")
        decimals = price_decimals(self.config)  # a per kWh amount: 3 decimals in a currency like the euro
        overview: list[str] = []
        days = sorted(k for k in charging_plan if isinstance(k, int))

        try:
            percentage = round(battery_expenses.get("percentage", 0.0), 0)
            solar_percentage = round(battery_expenses.get("solar_percentage", 0.0), 0)
            kwh = round(battery_expenses.get("kwh", 0.0), 1)
            solar_kwh = round(self.percentage_to_kwh(battery_expenses.get("solar_percentage", 0.0)), 1)
            cost_loss = round(battery_expenses.get("cost_loss", 0.0), 2)
            cost_wear = round(battery_expenses.get("cost_wear", 0.0), 2)
            cost = round(battery_expenses.get("cost", 0.0), 2)
            unit = round(battery_expenses.get("unit") or 0.0, decimals)
            unit_percentage = round(self.kwh_to_percentage(self.percentage_to_kwh(battery_expenses.get("unit") or 0.0)), decimals)
            cost_with_loss = round(battery_expenses.get("cost_with_loss_and_wear", 0.0), 2)
            unit_with_loss = round(battery_expenses.get("unit_with_loss_and_wear") or 0.0, decimals)
            unit_percentage_with_loss = round(
                self.kwh_to_percentage(self.percentage_to_kwh(battery_expenses.get("unit_with_loss_and_wear") or 0.0)), decimals
            )
            unit_kwh_with_loss_text = f"**{unit_with_loss:.{decimals}f} {valuta_kwh}**"
            unit_pct_with_loss_text = (
                f"<br>**{unit_percentage_with_loss:.{decimals}f} {t('ui.common.valuta_percentage')}**" if unit_with_loss != unit_percentage_with_loss else ""
            )
            unit_kwh_text = f"<br>(**{unit:.{decimals}f} {valuta_kwh}**)"
            unit_pct_text = f"<br>(**{unit_percentage:.{decimals}f} {t('ui.common.valuta_percentage')}**)" if unit != unit_percentage else ""
            cost_loss_kwh = round(battery_expenses.get("cost_loss", 0.0) / kwh, decimals) if kwh else 0.0
            cost_wear_kwh = round(battery_expenses.get("cost_wear", 0.0) / kwh, decimals) if kwh else 0.0
            loss_percentage = battery_expenses.get("loss_percentage", 0.0) * 100

            if kwh > 0.0:
                prefix = "ui.cheap_grid_charge_hours.battery_level_expenses"
                overview.append("<center>\n")
                overview.append(f"## 🔎 {t(f'{prefix}.title')} ##")
                overview.append("|  |  |")
                overview.append("|:---|---:|")
                overview.append(f"| **🔋 {t(f'{prefix}.current_battery_level')}** | **{percentage:.0f}% {kwh:.1f} kWh** |")
                if self.is_solar_configured():  # also 0%: the share is part of what the battery energy cost
                    overview.append(f"| **☀️ {t(f'{prefix}.solar_share')}** | **{solar_percentage:.0f}% {solar_kwh:.1f} kWh** |")
                overview.append(f"| **💰 {t(f'{prefix}.expense')}** | **{cost_with_loss:.2f} {valuta}**<br>(**{cost:.2f} {valuta}**) |")
                overview.append(
                    f"| **📊 {t(f'{prefix}.estimated_loss')}**<br>({t(f'{prefix}.charging_loss')} {loss_percentage:.1f}%) | "
                    f"**{cost_loss:.2f} {valuta}**<br>(**{cost_loss_kwh:.{decimals}f} {valuta_kwh}**) |"
                )
                overview.append(
                    f"| **🛠️ {t(f'{prefix}.estimated_wear_cost')}** | **{cost_wear:.2f} {valuta}**<br>(**{cost_wear_kwh:.{decimals}f} {valuta_kwh}**) |"
                )
                overview.append(
                    f"| **🧮 {t(f'{prefix}.unit_price')}** | {unit_kwh_with_loss_text}{unit_pct_with_loss_text}{unit_kwh_text}{unit_pct_text} |"
                )
                overview.extend(self._stored_value_row())
                overview.append("</center>\n")
                overview.append("***")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Failed to calculate battery level cost: %s", err)

        self._plan_overview(overview, charging_plan, days)
        overview.append(FLEXIBLE_OVERVIEW_MARKER)  # the flexible loads: the coordinator fills it in on the event loop

        try:
            if self.is_solar_configured():
                overview.append("<center>\n")
                if solar_over_production:
                    overview.append(f"## 🌞 {t('ui.cheap_grid_charge_hours.solar_production_title')} ##")
                    overview.append(f"| {t('ui.common.time')} |  |  |  | % |  | kWh |")
                    overview.append("|---|---:|:---|---:|---:|---|---:|")
                    for d in solar_over_production.values():
                        day_text = f"**{d['day']}**" if d["day"] else ""
                        date_text = f"**{d['date']}**" if d["date"] else ""
                        when_text = f"**{d['when']}**" if d["when"] else ""
                        emoji = emoji_parse({"solar_corrected": True}) if d["corrected"] else (f"**{emoji_text_format(d['emoji'])}**" if d["emoji"] else "")
                        pct = f"**{round(d['percentage'], 1)}**" if d["percentage"] else "**0**"
                        kwh_text = f"**{round(d['kWh'], 1)}**" if d["kWh"] else "**0.0**"
                        overview.append(f"| {day_text} | {date_text} | {when_text} | {emoji} | {pct} |  | {kwh_text} |")
                    try:  # text only: a failure never takes the table away
                        for line in self._solar_day_lines(charging_plan, days):
                            overview.append(f"\n☀️ {line}\n")
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.exception("Failed to create the solar day text: %s", err)
                else:
                    overview.append(f"### 🌞 {t('ui.cheap_grid_charge_hours.no_solar_production')} ##")
                overview.append("</center>\n")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Failed to create solar over production overview: %s", err)

        '''
        color = {"ema": "red", "trend": "yellow", "average": "green"}
        label = {"ema": "EMA", "trend": "Trend", "average": "Avg"}
        legend = "### 🔎 Prediction type <font color=red>EMA</font>/<font color=yellow>Trend</font>/<font color=green>Avg</font> ###"

        try:
            overview.append("<center>\n")
            overview.append("## 🔎 Group sorted Hour cost prediction ##")
            overview.append(legend)
            for day in days:
                overview.append("<details>\n")
                overview.append(f"<summary>🔎 Day {day}</summary>\n")
                overview.append("|  |  |")
                overview.append("|:---|---:|")
                for key in ("ema", "trend", "average"):
                    hours = ", ".join(f"{h:02d}" for h in charging_plan[day]["grouped_sorted_hour_cost_prediction"][key])
                    overview.append(f"| <font color={color[key]}>{label[key]}</font> | <font color={color[key]}>{hours}</font> |")
                overview.append("\n</details>\n")
            overview.append("</center>\n")
            overview.append("***")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Group sorted Hour cost prediction failed: %s", err)

        try:
            overview.append("<center>\n")
            overview.append("## 🔎 Group hour cost prediction ##")
            overview.append(legend)
            for day in days:
                overview.append("<details>\n")
                overview.append(f"<summary>🔎 Day {day} (discharge kwh: <b>{charging_plan[day]['discharge_kwh']:.1f}kWh</b>)</summary>\n")
                overview.append("| First | Hours | kwh<br>needed | price | cost |")
                overview.append("|:---:|:---:|:---:|:---:|:---:|")
                for key, col in ((self.forecast_type, "red"), ("trend", "yellow"), ("average", "green")):
                    for hour in charging_plan[day]["grouped_sorted_hour_cost_prediction"][key]:
                        group = charging_plan[day]["grouped_hour_cost_prediction"][key][hour]
                        hours_string = f"<font color={col}>" + ", ".join(f"{h:02d}" for h in group["hours"]) + "</font>"
                        kwh_string = f"<font color={col}>{group['total_kwh']:.1f}</font>" if group["total_kwh"] > 0.0 else ""
                        overview.append(
                            f"| **<font color={col}>{hour:02d}</font>** | {hours_string} | {kwh_string} | {group['avg_price']:.2f} | "
                            f"<font color={col}>{group['total_cost']:.2f}</font> |"
                        )
                overview.append("</details>\n")
            overview.append("</center>\n")
            overview.append("***")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Group hour cost prediction failed: %s", err)

        try:
            overview.append("<center>\n")
            overview.append("## 🔎 Sorted Hour cost prediction ##")
            overview.append(legend)
            for day in days:
                overview.append("<details>\n")
                overview.append(f"<summary>🔎 Day {day}</summary>\n")
                overview.append("|  |  |")
                overview.append("|:---|---:|")
                for key in ("ema", "trend", "average"):
                    hours = ", ".join(f"{h:02d}" for h in charging_plan[day]["sorted_hour_cost_prediction"][key])
                    overview.append(f"| <font color={color[key]}>{label[key]}</font> | <font color={color[key]}>{hours}</font> |")
                overview.append("\n</details>\n")
            overview.append("</center>\n")
            overview.append("***")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Sorted Hour cost prediction failed: %s", err)

        try:
            overview.append("<center>\n")
            overview.append("## 🔎 Hour cost prediction ##")
            overview.append(legend)
            last_battery_level = self.get_battery_level()
            for day in days:
                overview.append("<details>\n")
                overview.append(f"<summary>🔎 Day {day} (discharge kwh: **{charging_plan[day]['discharge_kwh']:.1f}kWh**)</summary>\n")
                overview.append("| Hour | kwh<br>needed | price | cost | 🔋 |")
                overview.append("|:---:|:---:|:---:|:---:|:---:|")
                prediction = charging_plan[day]["hour_cost_prediction"]
                for hour in prediction["ema"].keys():
                    ema = prediction["ema"][hour]
                    trend = prediction["trend"][hour]
                    avg = prediction["average"][hour]
                    battery_level = round(sum(charging_plan[day]["battery_level_flow"].get(hour, [0.0])), 1)
                    kwh_string = (
                        f"<font color=red>{ema['kwh']:.1f}</font> <br> <font color=yellow>{trend['kwh']:.1f}</font> / "
                        f"<font color=green>{avg['kwh']:.1f}</font>"
                        if ema["kwh"] > 0.0 or trend["kwh"] > 0.0 or avg["kwh"] > 0.0 else ""
                    )
                    cost_string = (
                        f"<font color=red>{ema['cost']:.2f}</font> <br> <font color=yellow>{trend['cost']:.2f}</font> / "
                        f"<font color=green>{avg['cost']:.2f}</font>"
                    )
                    battery_level_string = f"<font color=yellow>{battery_level:.1f}%</font>"
                    if battery_level < last_battery_level:
                        battery_level_string = f"<font color=red>{battery_level:.1f}%</font> 📉"
                    elif battery_level > last_battery_level:
                        battery_level_string = f"{emoji_parse({'charging': True})}<font color=green>{battery_level:.1f}%</font>"
                    last_battery_level = battery_level
                    overview.append(f"| **{hour:02d}** | {kwh_string} | {ema['price']:.2f} | {cost_string} | **{battery_level_string}** |")
                overview.append("</details>\n")
            overview.append("</center>\n")
            overview.append("***")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Hour cost prediction failed: %s", err)
        '''

        if overview:
            overview.append("<center>\n")
            overview.append(f"##### {t('ui.cheap_grid_charge_hours.last_scheduled')} {self.now()} #####")
            overview.append("</center>\n")
        return overview
