"""Why a scored day lost most: the hours whose choice cost the most against the best possible plan, and what happened in them.

An hour's loss is what the day did in it: the hour's real cost, plus the best cost of the rest of the day from where the day
left the battery, minus the best cost of the rest of the day from where it found it. The losses add up to
actual - optimal_raw. Every "best cost of the rest of the day" is a run of hindsight_costs() on exactly what day_score() used,
and the 24 of them are too much for one job on the planning worker. So what they need is stored when the day is scored
(analysis_db["why_work"], the efficiency curves of that moment included) and a few of them run at each hour end of the next
day. The result is stored with the score as score["why"]: [{"r": reason, "h": hour of the day}], the dearest first.

A reason says what happened, not why BattMind chose it. An hour without a sure one has none (user decision): what the
battery could not do (full, empty, an action it doesn't have) is never named, and "did not follow" only where the plan check
judged the same hour so, with all its own exceptions (a limit, a part of an hour, an automation test).
"""
from __future__ import annotations

import datetime
import logging
import math

from ...const import scaled
from ...utils.efficiency import efficiency_at_power
from .helpers import EMPTY_MARGIN, _is_num
from .score import SCORE_MIN_POSSIBLE, SCORE_VERSION, hindsight_costs, score_figures

_LOGGER = logging.getLogger(__name__)

REASON_MIN_LOSS = 0.10  # DKK (user decision): an hour that lost less is not a reason
REASON_MAX = 2  # reasons kept per day
REASON_TOLERANCE_KWH = 0.2  # how much more the best plan must have moved than the day before the day did something else
REASON_HELD_SECONDS = 600  # held at least this long: "held"
REASON_ASKED_SECONDS = 2700  # an action asked for this long: the battery had to follow it
REASON_CHARGE_SECONDS = 900  # grid charging asked for less than this in a well known hour: little grid charging
REASON_KNOWN_SECONDS = 3240  # 90 % of the hour, the plan check's rule: before that nothing is said about what was not asked
REASON_IDLE_KWH = 0.1  # less than this: the battery did not do it
REASON_RUNS_MAX = 4  # runs of hindsight_costs() in one hour end at most
REASON_NEAR_SCORE = 0.9  # from this score a day is near optimal and shows one reason at most (user decision)

HOLD_ACTIONS = ("force_solar_only_charging", "battery_stopped")


def build_work(details: dict, score: dict, actions: dict, args: dict, min_loss: float, start_levels: dict | None = None) -> dict:
    """What the reasons of a scored day are calculated from, with plain types only (it is stored).

    details: day_score(details=); actions: {hour of the day: {action: seconds}}; args: the limits, the profit requirements,
    the reserve and the efficiency curves the day was scored with; min_loss: the least loss of an hour that is a reason;
    start_levels: {hour of the day: the measured battery level (%) it started at, None when unknown}. args may hold what
    decides what the battery could do: "level_min"/"level_max" (the configured %) and "no_grid" (no grid charging).
    """
    rows = details["rows"]
    return {
        "v": score["v"], "actual": score["actual"], "optimal_raw": score["optimal_raw"],
        "rows": [dict(row) for row in rows],
        **{key: list(details[key]) for key in ("real", "charge", "given", "level")},
        **{key: details[key] for key in ("low", "high", "target")},
        # the first row of every hour
        "starts": [index for index, row in enumerate(rows) if index == 0 or row["at"] != rows[index - 1]["at"]],
        "actions": {str(hour): dict(seconds) for hour, seconds in actions.items()},
        "start_levels": {str(hour): level for hour, level in (start_levels or {}).items()},
        "args": {**args, **{key: [list(point) for point in args[key]] for key in ("charge_curve", "discharge_curve")}},
        "min_loss": min_loss,
        "done": {},  # per hour (its number in "starts"): [best cost of the rest of the day, net AC kWh of its first hour]
    }


def _span(work: dict, number: int) -> tuple[int, int]:
    """The rows first..end of the hour with this number."""
    starts = work["starts"]
    return starts[number], starts[number + 1] if number + 1 < len(starts) else len(work["rows"])


def run_hours(work: dict, count: int) -> bool:
    """Calculate up to count more hours: True when all are done. An hour without a plan gets [None, None]: only the losses
    that need its figure are unknown (in whole hours a charge is whole level steps, which near the end of a day can miss the
    day's target by a part of a step)."""
    args = work["args"]

    def efficiency(curve: str):
        return lambda kw: efficiency_at_power(args[curve], kw * 1000.0, args["fallback"])

    for number in range(len(work["starts"])):
        if str(number) in work["done"]:
            continue
        if count <= 0:
            return False
        first, end = _span(work, number)
        moves: list = []
        cost = hindsight_costs(
            work["rows"][first:], work["level"][first], [work["target"]], work["low"], work["high"], args["max_charge"],
            args["max_discharge"], efficiency("charge_curve"), efficiency("discharge_curve"), args["wear"],
            min_profit_per_kwh=args["min_profit_per_kwh"], min_total_profit=args["min_total_profit"],
            min_sell_kwh=args["min_sell_kwh"], reserve=args["reserve"], first_rows=end - first, first_moves=moves,
        )[0]
        if cost is None:
            _LOGGER.debug("Score reasons: no plan for the rest of the day from hour %s", work["rows"][first]["at"])
        work["done"][str(number)] = [cost, None if cost is None else moves[0]]
        count -= 1
    return True


def hour_losses(work: dict) -> list[tuple[int, float]]:
    """[(hour of the day, what the day lost in it)] of finished work, in the day's order; an hour whose loss needs a figure
    that could not be calculated is left out."""
    losses = []
    for number in range(len(work["starts"])):
        first, end = _span(work, number)
        later = work["done"][str(number + 1)][0] if number + 1 < len(work["starts"]) else 0.0
        cost = work["done"][str(number)][0]
        if cost is not None and later is not None:
            losses.append((work["rows"][first]["at"], sum(work["real"][first:end]) + later - cost))
    return losses


def classify(hour: dict, best: float, seconds: dict, failed: str | None = None) -> str | None:
    """What happened in an hour that lost, or None when it can't be told.

    hour: the day's AC kWh "charge" and "given" (to the house and the grid), the house less the sun "load" and the kWh "sold",
    and "surplus" (the sun left some in a part of the hour), "empty" (at the lower limit when the hour started), "full" (at
    the upper limit when it started or ended; both also when the level is not known) and "no_grid" (grid charging is not one of the battery's actions); failed: the action
    the plan check judged the battery did not follow in the hour; best: the net AC kWh (charged - given) of the best plan from the level the hour started at; seconds: how long each action
    was published in the hour. The size of the best move is not used, only its direction and that it differs clearly: equal
    prices make several best sizes.
    """
    if not seconds or seconds.get("test"):
        return None
    moved = hour["charge"] - hour["given"]
    best_sold = max(-best - max(hour["load"], 0.0), 0.0)
    held = sum(seconds.get(action, 0.0) for action in HOLD_ACTIONS)
    grid = seconds.get("grid_charging", 0.0)
    sale = seconds.get("force_discharge", 0.0)
    if best > moved + REASON_TOLERANCE_KWH:  # the best plan put more into the battery, or took less out of it
        if best > REASON_TOLERANCE_KWH:
            if grid >= REASON_ASKED_SECONDS:
                return "not_followed" if failed == "grid_charging" else None
            if hour["surplus"] or hour["full"] or hour["no_grid"]:
                return None  # the sun's surplus, or a grid charge the battery could not take
            if grid < REASON_CHARGE_SECONDS and sum(seconds.values()) >= REASON_KNOWN_SECONDS:
                return "no_charge"
            return None
        if hour["sold"] > best_sold + REASON_TOLERANCE_KWH:
            return "sold_early"
        return "used_early" if hour["given"] > REASON_TOLERANCE_KWH else None
    if moved > best + REASON_TOLERANCE_KWH and best < -REASON_TOLERANCE_KWH:  # the best plan used the battery more
        if held >= REASON_HELD_SECONDS and not hour["empty"]:
            return "held"
        if sale >= REASON_ASKED_SECONDS and failed == "force_discharge" and best_sold > REASON_TOLERANCE_KWH:
            return "not_followed"
    return None


def hour_reason(work: dict, hour: int, failed: str | None = None) -> str | None:
    """classify() of an hour of finished work."""
    number = next(number for number, first in enumerate(work["starts"]) if work["rows"][first]["at"] == hour)
    first, end = _span(work, number)
    rows = work["rows"][first:end]
    args, level = work["args"], work["start_levels"].get(str(hour))
    ended = work["start_levels"].get(str(hour + 1))  # the level the next hour started at (not known for the last hour)
    values = {
        "surplus": any(row["load"] < 0.0 for row in rows),
        "empty": level is None or level <= args.get("level_min", 0.0) + EMPTY_MARGIN,
        # full when it started or ended there: either way it had no room for more
        "full": level is None or max(level, level if ended is None else ended) >= args.get("level_max", 100.0) - EMPTY_MARGIN,
        "no_grid": bool(args.get("no_grid")),
        "charge": sum(work["charge"][first:end]),
        "given": sum(work["given"][first:end]),
        "load": sum(row["load"] for row in rows),
        "sold": sum(max(given - max(row["load"], 0.0), 0.0) for row, given in zip(rows, work["given"][first:end])),
    }
    return classify(values, work["done"][str(number)][1], work["actions"].get(str(hour), {}), failed)


def reasons_of(work: dict, failed: dict | None = None) -> list[dict]:
    """The reasons of finished work: of the hours that lost at least min_loss, the dearest ones that have a reason.
    failed: {hour of the day: the action the plan check judged the battery did not follow}."""
    found: list[dict] = []
    for hour, loss in sorted(hour_losses(work), key=lambda item: -item[1]):
        if loss < work["min_loss"] or len(found) >= REASON_MAX:
            break
        if reason := hour_reason(work, hour, (failed or {}).get(hour)):
            found.append({"r": reason, "h": hour})
    return found


class AnalysisReasons:
    """Stores the work when a day is scored, and does it over the next day."""

    def reasons_start(self, key: str, score: dict, details: dict, actions: dict, start_levels: dict) -> None:
        """A day just scored: keep what its reasons are calculated from. actions: {hour of the day: {action: seconds}}.

        A day at 100 % or without a percent of its own has none. Never fails the score."""
        try:
            table = self.analysis_db["why_work"]
            table.pop(key, None)
            saved, possible = score_figures(score)
            if saved >= possible or possible <= max(score.get("noise", 0.0), scaled(self.config, SCORE_MIN_POSSIBLE)):
                return
            if not actions:
                return  # hours recorded before the actions were: nothing could be said
            solar = self.config["solar"]
            args = {
                "max_charge": self.max_kwh_charging, "max_discharge": self.max_kwh_discharging,
                "wear": abs(solar["powerwall_wear_cost_per_kwh"]),
                "min_profit_per_kwh": self.get_min_profit_per_kwh(), "min_total_profit": self.get_min_total_profit(),
                "min_sell_kwh": self.number("min_sell_kwh"), "reserve": self.percentage_to_kwh(self.number("usage_reserve")),
                "charge_curve": self.charging_efficiency_curve(), "discharge_curve": self.discharging_efficiency_curve(),
                "fallback": self._fallback_efficiency(),
                # what the battery could do, for what a reason may say
                "level_min": float(solar["powerwall_battery_level_min"]), "level_max": float(solar["powerwall_battery_level_max"]),
                "no_grid": "grid_charging" in self.unsupported_actions(),
            }
            table[key] = build_work(details, score, actions, args, scaled(self.config, REASON_MIN_LOSS), start_levels)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The reasons of %s could not be started", key)

    def reasons_hour_end(self, now: datetime.datetime) -> None:
        """Do the share of the stored work that finishes each day before the end of the day after it."""
        table = self.analysis_db.get("why_work") or {}
        for key in sorted(table):
            try:
                if key >= now.date().isoformat():
                    continue  # scored in this hour end: it starts with the next one
                work = table[key]
                score = (self.analysis_db["days"].get(key) or {}).get("score")
                deadline = datetime.datetime.combine(datetime.date.fromisoformat(key) + datetime.timedelta(days=2), datetime.time(0))
                if (
                    now >= deadline or work.get("v") != SCORE_VERSION or not isinstance(score, dict)
                    or any(not _is_num(score.get(name)) or score.get(name) != work.get(name) for name in ("v", "actual", "optimal_raw"))
                ):
                    del table[key]
                else:
                    pending = len(work["starts"]) - len(work["done"])
                    hour_ends = max(math.ceil((deadline - now).total_seconds() / 3600), 1)
                    done = run_hours(work, min(math.ceil(pending / hour_ends), REASON_RUNS_MAX))
                    if done:
                        # the plan check keeps its verdicts: the last hour's is made after the day was scored
                        failed = {
                            int(hour[-2:]): entry.get("a") for hour, entry in (self.analysis_db.get("plan_check") or {}).items()
                            if hour[:10] == key and isinstance(entry, dict) and entry.get("ok") is False
                        }
                        score["why"] = reasons_of(work, failed)
                        del table[key]
            except Exception:  # noqa: BLE001
                _LOGGER.exception("The reasons of %s could not be calculated", key)
                table.pop(key, None)
            self.mark_dirty("analysis")
