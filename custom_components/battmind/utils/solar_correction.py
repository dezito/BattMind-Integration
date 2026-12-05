"""The pure rules of the solar forecast correction (switch solar_forecast_correction, engine/solar_correction.py).

Decided with the user:
 * The measured production of an hour is compared with the RAW forecast of the integration for that hour (kWh), taken at the end of
   the hour before, so it is the figure the plan worked from. The factor is never applied to what is stored.
 * By default only an hour whose solar sensor was lost is left out. A lost sensor is never a measurement of 0 W; a real 0 is. A sell price of 0
   or below and a full battery do not leave an hour out (user decision: the power is then just sold, the sun is not cut).
 * A system that limits its export can cut the sun (setup option solar_export_limited, user decision). Every hour is stored with
   what could have cut it ("limit": "full", "blocked" or "unknown"; none when the battery could take the sun), whatever the option
   and the switch say; only with the option set are those hours left out of the factor. Hours stored without the field count.
 * The factor is what was measured over what was forecast in the used hours of the last SOLAR_CORRECTION_DAYS days, kept between
   SOLAR_CORRECTION_LOW and SOLAR_CORRECTION_HIGH. Too little data gives 1.0 (no correction), never a guess.
"""
from __future__ import annotations

import datetime
import math

SOLAR_CORRECTION_DAYS = 14  # days (today and the 13 before it) the factor is made from; the hours are kept one day more
SOLAR_CORRECTION_MIN_DAYS = 7  # days with at least one used hour needed before the forecast is corrected
SOLAR_CORRECTION_MIN_HOURS = 20  # used hours needed
SOLAR_CORRECTION_MIN_KWH = 10.0  # forecast kWh of the used hours needed (a dark week should not decide the factor)
SOLAR_CORRECTION_MIN_HOUR_KWH = 0.3  # a forecast hour below this (dawn, dusk) is not measured: noise decides its ratio
SOLAR_CORRECTION_LOW = 0.5  # the factor is kept between these
SOLAR_CORRECTION_HIGH = 1.5
KEY_FORMAT = "%Y-%m-%dT%H"  # an hour in the stored data (naive local time, like the analysis hours)
# How the forecast was read for the stored hours. Without it, hours of Forecast.Solar may be from Home Assistant 2026.11 or later read
# one hour early (its keys moved, utils/solar_forecast.py), so there they are dropped once (user decision).
SOLAR_CORRECTION_READING = 2


def skip_reason(measured: bool) -> str | None:
    """Why an hour can't be counted (None: it counts): the solar sensor was lost ("gap")."""
    return None if measured else "gap"


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def solar_factor(pairs: dict, today: datetime.date, export_limited: bool = False) -> dict:
    """The factor of the closed hours (key -> {"raw", "meas", optional "skip" and "limit"}) of today and the 13 days before it.
    export_limited: the hours with a "limit" are left out as well.

    Returns the factor (1.0 without enough data), the status ("ok" or "too_little"), whether it was capped, the days and hours it is
    made from, their forecast and measured kWh, and how many hours were left out for each reason.
    """
    first = (today - datetime.timedelta(days=SOLAR_CORRECTION_DAYS - 1)).isoformat()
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
    result = {
        "factor": 1.0, "status": "too_little", "capped": False, "days": len(days), "hours": hours,
        "raw_kwh": round(raw, 2), "measured_kwh": round(measured, 2), "excluded": dict(sorted(excluded.items())),
    }
    if len(days) >= SOLAR_CORRECTION_MIN_DAYS and hours >= SOLAR_CORRECTION_MIN_HOURS and raw >= SOLAR_CORRECTION_MIN_KWH:
        ratio = measured / raw
        factor = min(max(ratio, SOLAR_CORRECTION_LOW), SOLAR_CORRECTION_HIGH)
        result.update(factor=round(factor, 3), status="ok", capped=factor != ratio)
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
