"""The pure rules of the solar forecast correction (switch solar_forecast_correction, engine/solar_correction.py).

Decided with the user:
 * The measured production of an hour is compared with the RAW forecast of the integration for that hour (kWh), taken at the end of
   the hour before, so it is the figure the plan worked from. The factor is never applied to what is stored.
 * By default only an hour whose solar sensor was lost is left out, and an hour in which BattMind's export stop was on (binary sensor
   export_stop, engine/export_stop.py: the sun is cut on purpose there). A lost sensor is never a measurement of 0 W; a real 0 is. A
   sell price of 0 or below without the export stop and a full battery do not leave an hour out (user decision: the power is then just
   sold, the sun is not cut).
 * A system that limits its export can cut the sun (setup option solar_export_limited, user decision). Every hour is stored with
   what could have cut it ("limit": "full", "blocked" or "unknown"; none when the battery could take the sun), whatever the option
   and the switch say; only with the option set are those hours left out of the factor. Hours stored without the field count.
 * The factor is what was measured over what was forecast in the used hours of the last SOLAR_CORRECTION_DAYS days, kept between
   SOLAR_CORRECTION_LOW and SOLAR_CORRECTION_HIGH. Too little data gives 1.0 (no correction), never a guess.
 * The same is measured over the last SOLAR_RECENT_DAYS days alone (the "recent" factor). A grey spell makes the forecast too high for a
   few days and the 14 days answer too late. The plan counts on the recent factor only when it is below SOLAR_RECENT_MARGIN of the 14
   day one (so ordinary swings around a right forecast do not move it, at the price of a step of at least 10 % when it is crossed),
   so a sunny few days never raise it above the 14
   day factor (an asymmetric rule: counting on sun that does not come costs more than leaving some of it to the sale). Too little recent
   data leaves the 14 day factor as it is, and without a 14 day factor (under 7 days) the recent one is only shown, never counted on.
"""
from __future__ import annotations

import datetime
import math

SOLAR_CORRECTION_DAYS = 14  # days (today and the 13 before it) the factor is made from; the hours are kept one day more
SOLAR_CORRECTION_MIN_DAYS = 7  # days with at least one used hour needed before the forecast is corrected
SOLAR_CORRECTION_MIN_HOURS = 20  # used hours needed
SOLAR_CORRECTION_MIN_KWH = 10.0  # forecast kWh of the used hours needed (a dark week should not decide the factor)
SOLAR_CORRECTION_MIN_HOUR_KWH = 0.1  # a forecast hour below this (dawn, dusk) is not measured: noise decides its ratio (winter days are mostly weak hours)
SOLAR_CORRECTION_LOW = 0.25  # the factor is kept between these (a dark winter week gives a quarter of the forecast or less)
SOLAR_CORRECTION_HIGH = 1.5
SOLAR_RECENT_DAYS = 4  # days (today and the 3 before it) the recent factor is made from
SOLAR_RECENT_MIN_DAYS = 3  # days with at least one used hour needed
SOLAR_RECENT_MIN_HOURS = 8  # used hours needed
SOLAR_RECENT_MIN_KWH = 3.0  # forecast kWh of the used hours needed
SOLAR_RECENT_MARGIN = 0.9  # the recent factor counts only when it is below this share of the 14 day one: a forecast that is right on average swings around it
KEY_FORMAT = "%Y-%m-%dT%H"  # an hour in the stored data (naive local time, like the analysis hours)
# How the forecast was read for the stored hours. Without it, hours of Forecast.Solar may be from Home Assistant 2026.11 or later read
# one hour early (its keys moved, utils/solar_forecast.py), so there they are dropped once (user decision).
SOLAR_CORRECTION_READING = 2


def skip_reason(measured: bool, export_stopped: bool = False) -> str | None:
    """Why an hour can't be counted (None: it counts): the solar sensor was lost ("gap"), or the export stop was on in a part of it
    ("export_stop": the sun was cut on purpose, whatever the option solar_export_limited says)."""
    if not measured:
        return "gap"
    return "export_stop" if export_stopped else None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _window(pairs: dict, first: str, export_limited: bool) -> dict:
    """The used hours (key -> {"raw", "meas", optional "skip" and "limit"}) from the date `first` on, summed."""
    raw = measured = 0.0
    hours = 0
    days: set[str] = set()
    excluded: dict[str, int] = {}
    for key, entry in pairs.items():
        if not isinstance(key, str) or not isinstance(entry, dict) or key[:10] < first:
            continue
        if reason := entry.get("skip") or (entry.get("limit") if export_limited else None):
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        forecast, meas = _number(entry.get("raw")), _number(entry.get("meas"))
        if forecast is None or meas is None or forecast <= 0.0 or meas < 0.0:
            continue
        raw += forecast
        measured += meas
        hours += 1
        days.add(key[:10])
    return {"days": len(days), "hours": hours, "raw": raw, "measured": measured, "excluded": dict(sorted(excluded.items()))}


def _bounded(window: dict, min_days: int, min_hours: int, min_kwh: float) -> tuple[float, bool, bool]:
    """(factor, enough data, capped) of a window: 1.0 without enough data, else the ratio kept between the limits."""
    if window["days"] < min_days or window["hours"] < min_hours or window["raw"] < min_kwh:
        return 1.0, False, False
    ratio = window["measured"] / window["raw"]
    factor = min(max(ratio, SOLAR_CORRECTION_LOW), SOLAR_CORRECTION_HIGH)
    return factor, True, factor != ratio


def solar_factor(pairs: dict, today: datetime.date, export_limited: bool = False) -> dict:
    """The factor of the closed hours (key -> {"raw", "meas", optional "skip" and "limit"}) of today and the 13 days before it, replaced by
    the factor of today and the 3 days before it when that is below SOLAR_RECENT_MARGIN of it (only when the 14 days have enough data
    for a factor).
    export_limited: the hours with a "limit" are left out as well.

    Returns the factor (1.0 without enough data), the status ("ok" or "too_little"), whether it was capped, the days and hours of the 14 days
    it is made from, their forecast and measured kWh, how many hours were left out for each reason, the "recent" figures of the last days
    and the "basis" of the factor ("recent" when the last days gave clearly less, else "long"; "capped" then belongs to the recent factor).
    """
    day = datetime.timedelta(days=1)
    long = _window(pairs, (today - (SOLAR_CORRECTION_DAYS - 1) * day).isoformat(), export_limited)
    recent = _window(pairs, (today - (SOLAR_RECENT_DAYS - 1) * day).isoformat(), export_limited)
    result = {
        "factor": 1.0, "status": "too_little", "capped": False, "days": long["days"], "hours": long["hours"],
        "raw_kwh": round(long["raw"], 2), "measured_kwh": round(long["measured"], 2), "excluded": long["excluded"],
    }
    factor, enough, capped = _bounded(long, SOLAR_CORRECTION_MIN_DAYS, SOLAR_CORRECTION_MIN_HOURS, SOLAR_CORRECTION_MIN_KWH)
    if enough:
        result.update(factor=round(factor, 3), status="ok", capped=capped)
    recent_factor, recent_enough, recent_capped = _bounded(recent, SOLAR_RECENT_MIN_DAYS, SOLAR_RECENT_MIN_HOURS, SOLAR_RECENT_MIN_KWH)
    result["recent"] = {
        "factor": round(recent_factor, 3), "status": "ok" if recent_enough else "too_little", "capped": recent_capped, "days": recent["days"],
        "hours": recent["hours"], "raw_kwh": round(recent["raw"], 2), "measured_kwh": round(recent["measured"], 2),
    }
    result["basis"] = "long"
    if result["status"] == "ok" and recent_enough and recent_factor < result["factor"] * SOLAR_RECENT_MARGIN:  # it only lowers a factor that exists
        result.update(factor=round(recent_factor, 3), capped=recent_capped, basis="recent")
    return result


def clean_solar_correction(value, forecast_solar_by_start: bool = False) -> dict:
    """The stored data: {"source", "pairs", "pending", "reading"}. An old backup has none and a malformed one is dropped, never guessed.
    An hour that was left out for a reason this version does not know stays left out. forecast_solar_by_start: this Home Assistant keys
    Forecast.Solar by the start of a period (SOLAR_CORRECTION_READING)."""
    value = value if isinstance(value, dict) else {}
    pairs = {}
    for key, entry in (value.get("pairs") if isinstance(value.get("pairs"), dict) else {}).items():
        if not (isinstance(key, str) and isinstance(entry, dict) and _number(entry.get("raw")) is not None and _number(entry.get("meas")) is not None):
            continue
        skip = entry.get("skip")
        if skip is not None and not (isinstance(skip, str) and skip):
            continue  # a reason that is no text: the hour can not be judged
        limit = entry.get("limit")
        if limit is not None and not (isinstance(limit, str) and limit):
            limit = "unknown"
        pairs[key] = {"raw": entry["raw"], "meas": entry["meas"], **({"skip": skip} if skip else {}), **({"limit": limit} if limit else {})}
    pending = {key: raw for key, raw in (value.get("pending") if isinstance(value.get("pending"), dict) else {}).items() if isinstance(key, str) and _number(raw) is not None}
    source = value["source"] if isinstance(value.get("source"), str) else None
    if forecast_solar_by_start and source == "forecast_solar" and "reading" not in value:
        pairs, pending = {}, {}
    return {"source": source, "pairs": pairs, "pending": pending, "reading": SOLAR_CORRECTION_READING}
