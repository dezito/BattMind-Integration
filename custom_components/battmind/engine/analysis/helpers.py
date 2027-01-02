"""Constants and pure functions of the analysis."""
from __future__ import annotations

from statistics import median

ANALYSIS_DAYS = 400  # days kept in the database


# raised when the backfill reads more: the days from the statistics are read again (2: prices with state_class total,
# 3: the energy of the days recorded before FLOWS_VERSION is read again from the statistics)
ANALYSIS_BACKFILL_VERSION = 3


# analysis_db[BILL_BACKFILL_KEY]: the grid bills of the days without one have been made from the hourly statistics (month_bill.py). Its own
# marker, so the days above are not read again
BILL_BACKFILL_KEY = "bill_backfilled"
BILL_BACKFILL_VERSION = 1
# analysis_db[BILL_DAYS_KEY]: {date: the grid bill} of a day that has no entry in "days" (after a restored backup). Not in "days": a day
# with only a bill would count as one with an energy of 0 there
BILL_DAYS_KEY = "bill_days"


# the energy of a recorded day (charged, discharged ...) is measured with the states held until the next change;
# days without this marker were measured with lines between the rows, which counted a battery that blinks on a
# full battery as hours of charging: the backfill corrects them from the long-term statistics (the hourly means)
FLOWS_VERSION = 2


# a recorded day stays as it is (with its score) when the energy from the statistics differs less than this (kWh) in
# charged and discharged: its hours are no longer there, and the score needs the sell prices, which the statistics
# don't have
FLOWS_SCORE_TOLERANCE_KWH = 0.25


ANALYSIS_MONTHS = 13  # months published


ANALYSIS_LIST_DAYS = 31  # days published for the daily charts
FORECAST_WEEKDAY_DAYS = 56  # days the consumption forecast's error per weekday is shown for (8 of each weekday)


ANALYSIS_TABLE_DAYS = 14  # days published for the daily tables
ANALYSIS_SCORE_DAYS = 30  # days published for the hindsight score table and calendar (the 30 day figure counts these days)


EXPENSIVE_HOURS = 4  # the most expensive hours of a day that are checked for an empty battery


EMPTY_MARGIN = 2.0  # % above the minimum battery level that counts as empty


LOSS_DAY_MIN_CHARGED = 0.2  # battery sizes a day has to charge for its measured loss


LOSS_OUTLIER_MADS = 3.0  # a day whose loss is more than this many (scaled) median absolute deviations from the median is left out


LOSS_OUTLIER_MIN_DAYS = 10  # days with a measured loss needed before outliers are left out


FORECAST_TYPES = ("ema", "trend", "average")


# rules that charge from the grid / that discharge (sell) the battery, see CHARGING_TYPES
CHARGE_RULES = (
    "cheapest_hour_fill_planner", "most_expensive_planner", "needed_before_max_level_planner",
    "negative_price_planner", "full_charge_planner", "level_target", "chosen_hour", "grid_charge_to_sell",
)


SALE_RULES = (
    "most_profit", "sell_excess_kwh_available", "force_powerwall_max_hours_old_discharge",
    "discharge_before_solar", "grid_charge_to_sell",
)


DAY_SUMS = (
    "home", "ignored", "solar", "charged", "discharged", "solar_home", "battery_home", "grid_home",
    "solar_battery", "grid_battery", "export_solar", "export_battery", "solar_surplus",
)


MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)


def _num(value) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _r(value, decimals: int = 3):
    return round(float(value), decimals) if _is_num(value) else None


def split_flows(home: float, solar: float, charge: float, discharge: float) -> dict[str, float]:
    """kWh of an hour by source: solar first to the house, then the battery, the rest from the grid."""
    solar_home = min(solar, home)
    battery_home = min(discharge, home - solar_home)
    solar_left = solar - solar_home
    solar_battery = min(charge, solar_left)
    return {
        "solar_home": solar_home,
        "battery_home": battery_home,
        "grid_home": max(home - solar_home - battery_home, 0.0),
        "solar_battery": solar_battery,
        "grid_battery": charge - solar_battery,
        "export_solar": solar_left - solar_battery,
        "export_battery": discharge - battery_home,
    }


def grid_cost(kwh: float, buy: float, sell: float) -> float:
    """Cost of kWh from the grid (negative kWh: sold at the sell price)."""
    return kwh * buy if kwh > 0 else kwh * sell


def measured_loss(charged: float, discharged: float, stored: float, charge_efficiency: float) -> float | None:
    """Round trip loss of AC kWh charged and discharged while the battery gained stored kWh (battery side).

    The level change is counted as the AC kWh it took to charge it (stored / charge efficiency), so
    a day that empties or fills the battery is neither too lossy nor too efficient.
    """
    if charge_efficiency <= 0.0:
        return None
    charged_used = charged - stored / charge_efficiency
    return round(1 - discharged / charged_used, 3) if charged_used > 0.0 else None


def loss_days(days: dict[str, dict], kwh_per_percent: float, charge_efficiency: float, min_charged: float) -> tuple[dict[str, tuple[float, float, float]], set[str]]:
    """The days with a measured loss {date: (charged, discharged, stored kWh)} and the dates left out as outliers.

    A day needs min_charged kWh charged and its start and end level. With LOSS_OUTLIER_MIN_DAYS such
    days, a day whose loss is further than LOSS_OUTLIER_MADS scaled median absolute deviations from
    the median (e.g. a jump of the battery level or a day the battery hardly ran) is an outlier.
    """
    values: dict[str, tuple[float, float, float]] = {}
    losses: dict[str, float] = {}
    for date, day in days.items():
        charged, discharged = _num(day.get("charged")), _num(day.get("discharged"))
        if charged < min_charged or not _is_num(day.get("soc_start")) or not _is_num(day.get("soc_end")):
            continue
        stored = (day["soc_end"] - day["soc_start"]) * kwh_per_percent
        loss = measured_loss(charged, discharged, stored, charge_efficiency)
        if loss is not None:
            values[date] = (charged, discharged, stored)
            losses[date] = loss
    outliers: set[str] = set()
    if len(losses) >= LOSS_OUTLIER_MIN_DAYS:
        middle = median(losses.values())
        spread = median(abs(loss - middle) for loss in losses.values())
        limit = LOSS_OUTLIER_MADS * 1.4826 * max(spread, 0.01)
        outliers = {date for date, loss in losses.items() if abs(loss - middle) > limit}
    return values, outliers


def period_loss(values: dict[str, tuple[float, float, float]], outliers: set[str], charge_efficiency: float, min_charged: float,
                first: str = "", last: str = "9999") -> float | None:
    """Measured round trip loss of the days first..last of loss_days(), the outliers left out: what went in and did not come
    out. None while they charged less than min_charged."""
    selected = [value for date, value in values.items() if first <= date <= last and date not in outliers]
    charged = sum(value[0] for value in selected)
    if charged < min_charged:
        return None
    return measured_loss(charged, sum(value[1] for value in selected), sum(value[2] for value in selected), charge_efficiency)


def summarize_day(rows: list[dict], soc_start: float | None, minimum: float) -> dict:
    """The hours of a day (sorted) added up."""
    day = dict.fromkeys(DAY_SUMS, 0.0)
    price_sum = price_hours = 0.0
    errors = {kind: [0.0, 0.0] for kind in FORECAST_TYPES}  # [sum |error|, sum error]
    predicted_hours = 0
    predicted_use = 0.0
    if soc_start is None and rows and _is_num(rows[0].get("soc")):
        # no previous day: the level at the end of the first hour
        soc_start = rows[0]["soc"]
    level = soc_start
    expensive: list[tuple[float, float | None, dict, dict]] = []
    for row in rows:
        home, solar = _num(row.get("home")), _num(row.get("solar"))
        charge, discharge = _num(row.get("charge")), _num(row.get("discharge"))
        flows = split_flows(home, solar, charge, discharge)
        for key, value in flows.items():
            day[key] += value
        day["home"] += home
        day["ignored"] += _num(row.get("ignored"))
        day["solar"] += solar
        day["charged"] += charge
        day["discharged"] += discharge
        day["solar_surplus"] += max(solar - _num(row.get("use")), 0.0)
        if _is_num(row.get("buy")):
            price_sum += row["buy"]
            price_hours += 1
            expensive.append((row["buy"], level, flows, row))
        prediction = row.get("pred") or {}
        if all(_is_num(prediction.get(kind)) for kind in FORECAST_TYPES):
            predicted_hours += 1
            predicted_use += _num(row.get("use"))
            for kind in FORECAST_TYPES:
                error = prediction[kind] - _num(row.get("use"))
                errors[kind][0] += abs(error)
                errors[kind][1] += error
        if _is_num(row.get("soc")):
            level = row["soc"]

    result = {key: round(value, 3) for key, value in day.items()}
    result["hours"] = len(rows)
    result["price_sum"] = round(price_sum, 3)
    result["price_hours"] = int(price_hours)
    result["soc_start"] = _r(soc_start, 1)
    result["soc_end"] = _r(level, 1)
    # the level at the end of the day is the one of its last hour: after a lost sensor in that hour the next day does not start from it
    result["soc_exact"] = bool(rows) and _is_num(rows[-1].get("soc"))
    if predicted_hours:
        result["forecast"] = {
            "hours": predicted_hours,
            "use": round(predicted_use, 3),
            **{kind: [round(errors[kind][0], 3), round(errors[kind][1], 3)] for kind in FORECAST_TYPES},
        }
    # the most expensive hours: was the battery empty while the house used grid power?
    empty = [
        (price, flows["grid_home"]) for price, start_level, flows, _ in sorted(expensive, key=lambda item: item[0], reverse=True)[:EXPENSIVE_HOURS]
        if start_level is not None and start_level <= minimum + EMPTY_MARGIN and flows["grid_home"] >= 0.05
    ]
    if expensive:
        result["expensive"] = {
            "hours": len(empty),
            "kwh": round(sum(kwh for _, kwh in empty), 3),
            "cost": round(sum(price * kwh for price, kwh in empty), 3),
        }
    return result


def rules_of_entries(entries: list[dict]) -> dict[str, dict[str, float]]:
    """Charging history entries of a day per rule: charged kWh (c) and cost (cc), discharged kWh (d),
    their value (v: what the house did not buy + sales) and the savings (s)."""
    result: dict[str, dict[str, float]] = {}

    def add(rule: str, share: float, **values: float) -> None:
        bucket = result.setdefault(rule, {"c": 0.0, "cc": 0.0, "d": 0.0, "v": 0.0, "s": 0.0})
        for key, value in values.items():
            bucket[key] += value * share

    for entry in entries:
        rules = {key for key, value in (entry.get("rules") or {}).items() if value is True}
        charged = entry.get("charged") if isinstance(entry.get("charged"), dict) else {}
        discharged = entry.get("discharged") if isinstance(entry.get("discharged"), dict) else {}
        prices = entry.get("prices") if isinstance(entry.get("prices"), dict) else {}
        c_kwh = _num(charged.get("kWh"))
        if c_kwh > 0.0:
            cost = _num(charged.get("cost"))
            local = min(_num(charged.get("kWh_from_local_energy")), c_kwh)
            grid = c_kwh - local
            # the cost split like the charge price: solar at the sell price, the rest at the buy price
            weight_local = local * max(_num(prices.get("sell_price")), 0.0)
            weight_grid = grid * max(_num(prices.get("buy_price")), 0.0)
            local_cost = cost * weight_local / (weight_local + weight_grid) if weight_local + weight_grid > 0 else cost * local / c_kwh
            if local > 0.0:
                add("solar", 1.0, c=local, cc=local_cost)
            if grid > 0.0:
                charge_rules = [rule for rule in CHARGE_RULES if rule in rules] or ["no_rule"]
                for rule in charge_rules:
                    add(rule, 1 / len(charge_rules), c=grid, cc=cost - local_cost)
        d_kwh = _num(discharged.get("kWh"))
        if d_kwh > 0.0:
            savings = _num(discharged.get("savings"))
            value = savings + _num(discharged.get("cost"))
            sale_rules = [rule for rule in SALE_RULES if rule in rules] or (["force_discharge"] if "force_discharge" in rules else ["discharging"])
            for rule in sale_rules:
                add(rule, 1 / len(sale_rules), d=d_kwh, v=value, s=savings)
    return {rule: {key: round(value, 3) for key, value in bucket.items()} for rule, bucket in result.items()}
