"""How good the consumption and the price forecasts were."""
from __future__ import annotations

import datetime

from ...utils.helpers import reset_time_to_hour
from .helpers import FORECAST_TYPES, _is_num, _num

FORECAST_AUTO_DAYS = 30  # days the automatic forecast type is judged over (switch auto_forecast_type)


FORECAST_AUTO_MIN_DAYS = 7  # days with a recorded forecast needed before the type is chosen automatically


FORECAST_AUTO_MARGIN = 0.05  # how much smaller another type's error must be before the automatic choice changes


PRICE_FORECAST_DAYS = 7  # days ahead a price forecast is recorded for


PRICE_HOURS_DAYS = 7  # days the hourly forecasts and real prices are kept


PRICE_CHART_DAYS = 2  # past days published for the hourly price chart


PRICE_CHART_LEADS = tuple(range(1, PRICE_FORECAST_DAYS + 1))  # days ahead shown in the charts


PRICE_DAY_MIN_HOURS = 20  # forecast hours needed to judge a day


PRICE_RANK_HOURS = 4  # the cheapest / most expensive hours of a day the forecast should find


PRICE_CORRECTION_DAYS = 30  # days the bias of the price forecast is measured over


PRICE_CORRECTION_MIN_DAYS = 7  # days needed per days ahead before the forecast is corrected


PRICE_CORRECTION_MAX = 0.5  # currency/kWh the forecast is corrected by at most


def forecast_errors(selected: list[dict]) -> dict | None:
    """The error of each consumption forecast type over the days (summarize_day's "forecast").

    days: the days with a recorded forecast, hours/actual: their hours and the measured kWh per
    hour; per type mae (kWh per hour), bias (> 0: too much), relative (mae / consumption) and
    forecast (what it expected per hour on average). None without a recorded forecast.
    """
    forecasts = [day["forecast"] for day in selected if isinstance(day.get("forecast"), dict) and _num(day["forecast"].get("hours"))]
    hours = sum(_num(forecast.get("hours")) for forecast in forecasts)
    use = sum(_num(forecast.get("use")) for forecast in forecasts)
    if not hours:
        return None
    result = {"days": len(forecasts), "hours": int(hours), "actual": round(use / hours, 3)}
    for kind in FORECAST_TYPES:
        absolute = sum(_num((forecast.get(kind) or [0, 0])[0]) for forecast in forecasts)
        bias = sum(_num((forecast.get(kind) or [0, 0])[1]) for forecast in forecasts)
        result[kind] = {
            "mae": round(absolute / hours, 3),
            "bias": round(bias / hours, 3),
            "relative": round(absolute / use, 3) if use > 0 else None,
            "forecast": round((use + bias) / hours, 3),
        }
    return result


def forecast_errors_by_weekday(closed: dict[str, dict], first: datetime.date) -> list[dict]:
    """forecast_errors() of the closed days from first per weekday: always 7 entries, Monday (0) first, each with its
    "weekday" and "best" (the type with the smallest error); a weekday without a recorded forecast has days 0 only."""
    weekdays = {}
    for date in closed:
        try:
            weekdays[date] = datetime.date.fromisoformat(date).weekday()
        except (TypeError, ValueError):
            continue  # a key that is no date (an old or imported database) is left out, never the whole analysis
    result = []
    for weekday in range(7):
        selected = [
            day for date, day in sorted(closed.items(), key=lambda item: str(item[0]))
            if weekdays.get(date) == weekday and date >= first.isoformat()
        ]
        errors = forecast_errors(selected)
        if errors is None:
            result.append({"weekday": weekday, "days": 0})
            continue
        result.append({"weekday": weekday, **errors, "best": min(FORECAST_TYPES, key=lambda kind: errors[kind]["mae"])})
    return result


def auto_forecast_choice(errors: dict | None, current: str, min_count: int, count_key: str) -> str | None:
    """The forecast type to use automatically: current, or another type whose error is
    FORECAST_AUTO_MARGIN smaller (so near-equal types don't swap back and forth).

    None while errors[count_key] (days or drives) is below min_count.
    """
    if not errors or _num(errors.get(count_key)) < min_count:
        return None
    if current not in FORECAST_TYPES:
        current = "ema"
    best = min(FORECAST_TYPES, key=lambda kind: errors[kind]["mae"])
    if errors[best]["mae"] < errors[current]["mae"] * (1 - FORECAST_AUTO_MARGIN):
        return best
    return current


def hourly_prices(prices: dict) -> dict[datetime.datetime, float]:
    """Prices per hour (15 minute prices averaged)."""
    sums: dict[datetime.datetime, list[float]] = {}
    for timestamp, price in prices.items():
        if isinstance(timestamp, datetime.datetime) and _is_num(price):
            bucket = sums.setdefault(reset_time_to_hour(timestamp), [0.0, 0.0])
            bucket[0] += price
            bucket[1] += 1
    return {hour: total / count for hour, (total, count) in sums.items()}


def evaluate_price_day(rows: list[dict]) -> dict[str, dict]:
    """The forecast of a day's hours against the real prices, per days ahead.

    rows: per hour {"real": price, "<days ahead>": forecast}. n hours, abs (sum |error|),
    bias (sum error, > 0: forecast too high), max (worst hour); cheap/dear: how many of the
    PRICE_RANK_HOURS cheapest/most expensive hours by the forecast really were, cheap_miss/
    dear_miss: currency/kWh lost on average by picking those hours instead of the real ones.
    """
    result: dict[str, dict] = {}
    rows = [row for row in rows if _is_num(row.get("real"))]
    for lead in range(1, PRICE_FORECAST_DAYS + 1):
        pairs = [(row[str(lead)], row["real"]) for row in rows if _is_num(row.get(str(lead)))]
        if len(pairs) < PRICE_DAY_MIN_HOURS:
            continue
        errors = [forecast - real for forecast, real in pairs]
        count = min(PRICE_RANK_HOURS, len(pairs))

        def ranked(by_forecast: bool, reverse: bool) -> list[int]:
            return sorted(range(len(pairs)), key=lambda i: pairs[i][0 if by_forecast else 1], reverse=reverse)[:count]

        def real_sum(indexes: list[int]) -> float:
            return sum(pairs[i][1] for i in indexes)

        cheap, cheapest = ranked(True, False), ranked(False, False)
        dear, dearest = ranked(True, True), ranked(False, True)
        result[str(lead)] = {
            "n": len(pairs),
            "abs": round(sum(abs(error) for error in errors), 3),
            "bias": round(sum(errors), 3),
            "max": round(max(abs(error) for error in errors), 3),
            "cheap": len(set(cheap) & set(cheapest)),
            "cheap_miss": round((real_sum(cheap) - real_sum(cheapest)) / count, 3),
            "dear": len(set(dear) & set(dearest)),
            "dear_miss": round((real_sum(dearest) - real_sum(dear)) / count, 3),
        }
    return result
