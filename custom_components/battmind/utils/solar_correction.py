"""The pure rules of the solar forecast correction (switch solar_forecast_correction, engine/solar_correction.py).

Decided with the user:
 * The measured production of an hour is compared with the RAW forecast of the integration for that hour (kWh), taken at the end of
   the hour before, so it is the figure the plan worked from. The factor is never applied to what is stored.
 * An hour is left out by its conditions, never by what it gave (that would bias the factor): a solar sensor that was lost, a sell
   price of 0 or below (the panels may be switched off or cut) or unknown, and a battery that was full at the start or the end of
   the hour (an export limit may cut the sun) or whose level is unknown. A lost sensor is never a measurement of 0 W; a real 0 is.
 * The factor is what was measured over what was forecast in the used hours of the last SOLAR_CORRECTION_DAYS days, kept between
   SOLAR_CORRECTION_LOW and SOLAR_CORRECTION_HIGH. Too little data gives 1.0 (no correction), never a guess.
"""
from __future__ import annotations

import datetime
import math

from ..const import FULL_CHARGE_MARGIN

SOLAR_CORRECTION_DAYS = 14  # days of closed hours the factor is made from (and kept)
SOLAR_CORRECTION_MIN_DAYS = 7  # days with at least one used hour needed before the forecast is corrected
SOLAR_CORRECTION_MIN_HOURS = 20  # used hours needed
SOLAR_CORRECTION_MIN_KWH = 10.0  # forecast kWh of the used hours needed (a dark week should not decide the factor)
SOLAR_CORRECTION_MIN_HOUR_KWH = 0.3  # a forecast hour below this (dawn, dusk) is not measured: noise decides its ratio
SOLAR_CORRECTION_LOW = 0.5  # the factor is kept between these
SOLAR_CORRECTION_HIGH = 1.5
KEY_FORMAT = "%Y-%m-%dT%H"  # an hour in the stored data (naive local time, like the analysis hours)
SKIP_REASONS = ("gap", "price", "full", "level")


def skip_reason(measured: bool, sell: float | None, level_start: float | None, level_end: float | None, level_max: float) -> str | None:
    """Why an hour can't be counted (None: it counts). The first that applies: the sensor was lost ("gap"), the sell price is 0 or
    below or unknown ("price"), the battery was full at the start or the end of the hour ("full") or its level is not known ("level")."""
    if not measured:
        return "gap"
    if sell is None or not math.isfinite(sell) or sell <= 0.0:
        return "price"
    if level_start is None or level_end is None:
        return "level"
    if max(level_start, level_end) >= level_max - FULL_CHARGE_MARGIN:
        return "full"
    return None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def solar_factor(pairs: dict, today: datetime.date) -> dict:
    """The factor of the closed hours (key -> {"raw", "meas", optional "skip"}) of the last SOLAR_CORRECTION_DAYS days.

    Returns the factor (1.0 without enough data), the status ("ok" or "too_little"), whether it was capped, the days and hours it is
    made from, their forecast and measured kWh, and how many hours were left out for each reason.
    """
    first = (today - datetime.timedelta(days=SOLAR_CORRECTION_DAYS)).isoformat()
    raw = measured = 0.0
    hours = 0
    days: set[str] = set()
    excluded: dict[str, int] = {}
    for key, entry in pairs.items():
        if not isinstance(key, str) or not isinstance(entry, dict) or key[:10] < first:
            continue
        if entry.get("skip"):
            excluded[entry["skip"]] = excluded.get(entry["skip"], 0) + 1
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


def clean_solar_correction(value) -> dict:
    """The stored data: {"source", "pairs", "pending"}. An old backup has none and a malformed one is dropped, never guessed."""
    value = value if isinstance(value, dict) else {}
    pairs = {}
    for key, entry in (value.get("pairs") if isinstance(value.get("pairs"), dict) else {}).items():
        if isinstance(key, str) and isinstance(entry, dict) and _number(entry.get("raw")) is not None and _number(entry.get("meas")) is not None:
            pairs[key] = {"raw": entry["raw"], "meas": entry["meas"], **({"skip": entry["skip"]} if entry.get("skip") in SKIP_REASONS else {})}
    pending = {key: raw for key, raw in (value.get("pending") if isinstance(value.get("pending"), dict) else {}).items() if isinstance(key, str) and _number(raw) is not None}
    return {"source": value["source"] if isinstance(value.get("source"), str) else None, "pairs": pairs, "pending": pending}
