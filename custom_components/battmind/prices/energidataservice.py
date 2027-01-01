"""Energi Data Service price provider."""
from __future__ import annotations

import datetime
import logging
import math

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN

from ..utils.helpers import days_between, reset_time_to_hour
from .base import BasePriceProvider, GetState, _ZERO_TARIFFS, calculate_sell_price as _calculate_sell_price, is_number, price_timestamp

_LOGGER = logging.getLogger(__name__)

# The tariffs of the last complete read are used for this many days at most (they change at the turn of the year and, for some
# charge owners, at a season; a tariff a few weeks old is still far closer than none).
TARIFF_MEMORY_MAX_DAYS = 31
# A sell sensor without tariffs has this many hours to show that it never has any, when BattMind has not seen it before: it may only be
# without them for now, and the sales of the past would be made far too dear. Shorter than the hourly tries of a start (BACKFILL_TRIES)
SELL_PLAIN_HOURS = 12
# The prices of the good reads are kept this many hours back: the hours of today and tomorrow keep the price they were made with.
KEPT_PRICE_HOURS = 24
# A judged drop of a complete tariffs attribute (prices lacking part of the tariffs) that lasts longer than this is taken as the truth.
DROP_LIMIT_HOURS = 24
ADDITIONAL_TARIFFS = ("transmissions_nettarif", "systemtarif", "elafgift")
# How a read is compared with the kept prices of today: at least this many hours, and this share of them, in one category.
DROP_MIN_HOURS = 4
DROP_SHARE = 0.75
# The parts of the tariffs a price can lack: the grid tariff of the hour, the additional tariffs, or both.
DROP_CATEGORIES = ("hourly", "additional", "both")


def tariffs_attribute_ok(tariffs) -> bool:
    """True when the tariffs attribute has the three additional tariffs and the grid tariff of all 24 hours, as numbers."""
    try:
        additional = tariffs["additional_tariffs"]
        return (
            all(is_number(additional[key]) for key in ADDITIONAL_TARIFFS)
            and all(is_number(tariffs["tariffs"][str(hour)]) for hour in range(24))
        )
    except (KeyError, TypeError, ValueError):
        return False


def _tariff_mode(attributes: dict, entity_id: str) -> str:
    """"absent": the sensor has no tariffs attribute (tariffs not in use, or no read yet); "ok": the attribute is complete;
    "lost": it is there but incomplete. Its tariffs say nothing about the price: the price is judged against the kept prices."""
    state = attributes.get(entity_id) if entity_id else None
    if not isinstance(state, dict) or state.get("tariffs") is None:
        return "absent"
    return "ok" if tariffs_attribute_ok(state["tariffs"]) else "lost"


def _hourly_empty(attributes: dict, entity_id: str) -> bool:
    """True when the tariffs attribute has no grid tariff of any hour: Energi Data Service then adds no tariffs at all to the prices,
    whatever the additional tariffs show, so the whole price lacks them."""
    state = attributes.get(entity_id) if entity_id else None
    tariffs = state.get("tariffs") if isinstance(state, dict) else None
    return isinstance(tariffs, dict) and not tariffs.get("tariffs")


def _decimals_seen(values) -> int:
    """The most decimals any of the values has (up to 6): the sensor rounds its prices and tariffs to the decimals the user chose."""
    seen = 0
    for value in values:
        for digits in range(7):
            if abs(round(value, digits) - value) < 1e-9:
                seen = max(seen, digits)
                break
        else:
            return 6
    return seen


def _gap_category(gap: float, hourly: float, additional: float, tolerance: float) -> str:
    """The part of the tariffs a price lacks, from its gap to the kept price of the hour: "none", one of DROP_CATEGORIES, or
    "other". A part must be above 2 times the tolerance to be told apart from rounding (the smallest drop that counts); a smaller
    one is "other"."""
    if abs(gap) <= tolerance:
        return "none"
    margin = 2 * tolerance
    if hourly > margin and abs(gap - hourly) <= tolerance:
        return "hourly"
    if additional > margin and abs(gap - additional) <= tolerance:
        return "additional"
    if hourly + additional > margin and abs(gap - (hourly + additional)) <= tolerance:
        return "both"
    return "other"


def _memory_from_store(data) -> dict | None:
    """The stored tariffs of the last complete read ({"date", "hourly": 24 numbers, "additional": 3 numbers}), None when damaged."""
    try:
        day = datetime.date.fromisoformat(data["date"])
        hourly = [float(value) for value in data["hourly"]]
        additional = {key: float(data["additional"][key]) for key in ADDITIONAL_TARIFFS}
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    values = [*hourly, *additional.values()]
    if len(hourly) != 24 or not all(math.isfinite(value) for value in values):
        return None
    return {"date": day, "hourly": hourly, "additional": additional}


def _prices_from_store(data) -> dict | None:
    """{local hour: price} of a stored map, None when damaged."""
    if not isinstance(data, dict):
        return None
    prices = {}
    try:
        for key, value in data.items():
            if not is_number(value):
                return None
            timestamp = datetime.datetime.fromisoformat(key)
            if timestamp.tzinfo is not None:
                return None  # the hours are local ones without an offset
            prices[timestamp] = float(value)
    except (TypeError, ValueError):
        return None
    return prices


def _kept_from_store(entry, entity_id: str) -> tuple[dict, dict] | None:
    """(kept prices as made, kept sensor prices) of one sensor, None when the entry is damaged or is for another entity."""
    if not isinstance(entry, dict) or entry.get("entity") != entity_id:
        return None
    made, raw = _prices_from_store(entry.get("made")), _prices_from_store(entry.get("raw"))
    return (made, raw) if made is not None and raw is not None else None


def _moment_from_store(value) -> datetime.datetime | None:
    """A stored naive local time, None when damaged."""
    try:
        moment = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is None else None


def _iso_prices(prices: dict) -> dict:
    return {timestamp.isoformat(): float(price) for timestamp, price in prices.items()}


def _since(kept: dict, maps: tuple[dict, ...], cutoff: datetime.datetime) -> dict:
    merged = dict(kept)
    for prices in maps:
        merged.update(prices)
    return {timestamp: price for timestamp, price in merged.items() if timestamp >= cutoff}


def eds_sell_costs(attributes: dict | None) -> dict[str, float] | None:
    """Energinet's net and system tariff from an Energi Data Service tariffs attribute, else None."""
    try:
        additional = (attributes or {})["tariffs"]["additional_tariffs"]
        costs = {
            "transmissions_nettarif": float(additional["transmissions_nettarif"]),
            "systemtarif": float(additional["systemtarif"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
    # NaN or infinity: the selling costs are broken, not missing - the sell price is dropped (see get_tariffs)
    return costs if all(is_number(value) for value in costs.values()) else dict.fromkeys(costs, math.nan)


class EnergiDataServicePriceProvider(BasePriceProvider):
    """https://github.com/MTrab/energidataservice (raw_today / raw_tomorrow / forecast attributes)."""

    source_name = "energidataservice"
    display_name = "Energi Data Service"
    buy_key = "energidataservice_buy_entity_id"
    # the regions of the Energi Data Service integration (its REGIONS): DK1/DK2, FI, EE, LT, LV, NO1-5, SE1-4, FR, NL, BE, AT, DE, LU
    countries = frozenset({"DK", "FI", "EE", "LT", "LV", "NO", "SE", "FR", "NL", "BE", "AT", "DE", "LU"})
    confirmed_countries = frozenset({"DK"})
    sell_key = "energidataservice_sell_entity_id"

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.buy_entity_id = self.entity_ids.get(self.buy_key, "")
        self.sell_entity_id = self.entity_ids.get(self.sell_key, "") or self.buy_entity_id
        # the tariff state of each sensor at the last read: "absent", "ok" or "lost" (_tariff_mode)
        self._modes: dict[str, str] = {"buy": "absent", "sell": "absent"}
        # what each sensor's read is, for its prices: "good", ("missing", category) or "unknown" (update)
        self._statuses: dict = {"buy": "good", "sell": "good"}
        # since when a complete attribute has been judged to lack part of its tariffs (None: not judged)
        self._drop_since: dict[str, datetime.datetime | None] = {"buy": None, "sell": None}
        self._drop_limit_logged = False
        # the tariffs of the last complete read: {"date", "hourly", "additional"} (one day, TARIFF_MEMORY_MAX_DAYS at most)
        self._memory: dict | None = None
        self._today: datetime.date | None = None
        # the sell sensor's own tariffs (past_sell_ready() only): when it last had the attribute, and since when it gives prices without
        self._sell_tariffs_seen: datetime.datetime | None = None
        self._sell_plain_since: datetime.datetime | None = None
        self._read_at: datetime.datetime | None = None
        # the prices of the good reads of today and tomorrow: as made (the buy price, the sell price) and the sensor's own
        self._kept: dict[str, dict] = {"buy": {}, "sell": {}}
        self._kept_raw: dict[str, dict] = {"buy": {}, "sell": {}}
        self._fallback_logged = False

    def sell_history_entity_ids(self) -> dict[str, str]:
        return {"price": self.sell_entity_id} if self.sell_entity_id else {}  # (the buy sensor without a sell sensor, as live)

    def past_sell_ready(self) -> bool:
        """Only after a read whose sell prices are judged to have their tariffs: otherwise calculate_sell_price() takes off only what the
        prices hold right now, and the past ones held them all.

        A sell sensor without the attribute: not when it had one within the last month (which of the past prices held them is not known),
        nor when neither sensor has it although there were tariffs (what a sale costs is not known). With tariffs on the buy sensor only
        it must have been seen without them for SELL_PLAIN_HOURS."""
        if not super().past_sell_ready() or self._statuses["sell"] != "good":
            return False
        if self._modes["sell"] != "absent":
            return True
        if self._sell_tariffs_seen is not None and self._read_at - self._sell_tariffs_seen <= datetime.timedelta(days=TARIFF_MEMORY_MAX_DAYS):
            return False
        if self._modes["buy"] == "absent":
            return self._memory_fresh() is None
        return self._sell_plain_since is not None and self._read_at - self._sell_plain_since >= datetime.timedelta(hours=SELL_PLAIN_HOURS)

    def _watch_sell_tariffs(self, now: datetime.datetime) -> None:
        """Remembers whether the sell sensor has tariffs of its own. A read without prices says nothing."""
        self._read_at = now = now.replace(tzinfo=None)
        if self._modes["sell"] != "absent":
            self._sell_tariffs_seen, self._sell_plain_since = now.replace(minute=0, second=0, microsecond=0), None
            return
        if self._sell_tariffs_seen is not None:
            self._sell_tariffs_seen = min(self._sell_tariffs_seen, now)  # (stored while the clock was wrong)
        if self._real(self.sell_entity_id) and (self._sell_plain_since is None or self._sell_plain_since > now):
            self._sell_plain_since = now

    def history_source(self, get_state: GetState) -> dict | None:
        source = super().history_source(get_state)
        sell_id = source and source["sell_entity_id"]
        if not sell_id:
            return source
        # Energi Data Service never records its tariffs attribute; a sensor without it is a raw
        # price (tariffs disabled), which the live planner uses as is. An unknown state keeps the
        # conservative assumption that tariffs are included.
        sell_state = get_state(sell_id)
        source["sell_includes_tariffs"] = (
            sell_state is None
            or sell_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            or bool(sell_state.attributes.get("tariffs"))
        )
        if not source["sell_includes_tariffs"]:
            # selling still costs Energinet's net and system tariff: from the buy sensor
            buy_state = get_state(source["buy_entity_id"])
            sell_costs = eds_sell_costs(buy_state.attributes if buy_state else None)
            if sell_costs and all(is_number(value) for value in sell_costs.values()):
                source["sell_costs"] = sell_costs
        return source

    def _entity(self, kind: str) -> str:
        return self.buy_entity_id if kind == "buy" else self.sell_entity_id

    def update(self, price_data: dict, now: datetime.datetime, tz: datetime.tzinfo | None = None) -> None:
        attributes = (price_data or {}).get("attributes") or {}
        unavailable = set((price_data or {}).get("unavailable", ()))
        self._modes = {"buy": _tariff_mode(attributes, self.buy_entity_id), "sell": _tariff_mode(attributes, self.sell_entity_id)}
        self._today = now.date()
        # the attributes, the time zone and the hour are needed before the base class sets them (the read is judged on them)
        self.attributes = attributes
        self.tz = tz
        self.current_hour = reset_time_to_hour(now)
        self._watch_sell_tariffs(now)
        cutoff = self.current_hour - datetime.timedelta(hours=KEPT_PRICE_HOURS)
        self._kept = {kind: _since(kept, (), cutoff) for kind, kept in self._kept.items()}
        self._kept_raw = {kind: _since(kept, (), cutoff) for kind, kept in self._kept_raw.items()}
        self._statuses = {kind: self._limit(kind, self._status(kind), now) for kind in ("buy", "sell")}
        super().update(price_data, now, tz)
        buy_good = self._modes["buy"] == "ok" and self._statuses["buy"] == "good"
        sell_good = (self._modes["sell"] == "ok" and self._statuses["sell"] == "good") or (self._modes["sell"] == "absent" and buy_good)
        self._keep(buy_good, sell_good, cutoff)
        if buy_good:
            self._remember(attributes[self.buy_entity_id]["tariffs"])
        elif self._modes["sell"] == "ok" and self._statuses["sell"] == "good":
            self._remember(attributes[self.sell_entity_id]["tariffs"])
        self._log_state(unavailable)

    # judging a read -------------------------------------------------- #

    def _amounts(self, entity_id: str, hour: int) -> dict | None:
        """The tariffs of an hour as the sensor has them when it is complete (the attribute), else the last complete read's."""
        tariffs = self._tariffs_of(entity_id)
        if tariffs_attribute_ok(tariffs):
            return {"tariffs": float(tariffs["tariffs"][str(hour)]), **{key: float(tariffs["additional_tariffs"][key]) for key in ADDITIONAL_TARIFFS}}
        memory = self._memory_fresh()
        if memory is None:
            return None
        return {"tariffs": memory["hourly"][hour], **memory["additional"]}

    def _parts(self, entity_id: str, hour: int, category: str | None):
        """(included, costs, missing) of an hour: the tariffs the price holds, the net and system tariff paid when selling, and
        the part of the tariffs the price lacks (category: one of DROP_CATEGORIES, or None for none). None when not known."""
        amounts = self._amounts(entity_id, hour)
        if amounts is None:
            return None
        missing = dict.fromkeys(amounts, 0.0)
        if category in ("hourly", "both"):
            missing["tariffs"] = amounts["tariffs"]
        if category in ("additional", "both"):
            missing.update({key: amounts[key] for key in ADDITIONAL_TARIFFS})
        included = {key: amounts[key] - missing[key] for key in amounts}
        costs = {key: amounts[key] for key in ("transmissions_nettarif", "systemtarif")}
        return included, costs, missing

    def _compare(self, kind: str) -> str | None:
        """What the read lacks, judged on the hours of today that have a kept price: "none", a DROP_CATEGORIES name, or None when
        the hours cannot decide it (too few, too mixed, or the amounts too small against the rounding)."""
        entity_id = self._entity(kind)
        if not entity_id:
            return None
        kept = self._kept_raw[kind]
        read = self._real(entity_id)
        rows = [(timestamp, price) for timestamp, price in read.items() if timestamp in kept]  # the kept hours of today and tomorrow
        if len(rows) < DROP_MIN_HOURS:
            return None
        # the prices and tariffs are rounded to the decimals the sensor shows: the gap differs from the tariffs shown by at most two units
        # of the last one (four rounded tariffs); half a unit more keeps the float comparison off that limit.
        # The decimals are taken from every value there is (a read of whole or round prices alone shows too few)
        state = self.attributes.get(entity_id)
        tariffs = state.get("tariffs") if isinstance(state, dict) and isinstance(state.get("tariffs"), dict) else {}
        shown = [*read.values(), *(kept[timestamp] for timestamp, _price in rows), *tariffs.get("tariffs", {}).values(),
                 *tariffs.get("additional_tariffs", {}).values()]
        tolerance = 2.5 * 10 ** -_decimals_seen([value for value in shown if is_number(value)])
        counts = dict.fromkeys(("none", "other", *DROP_CATEGORIES), 0)
        for timestamp, price in rows:
            gap = kept[timestamp] - price
            amounts = self._amounts(entity_id, timestamp.hour)
            if amounts is None:
                counts["none" if abs(gap) <= tolerance else "other"] += 1
            else:
                additional = sum(amounts[key] for key in ADDITIONAL_TARIFFS)
                counts[_gap_category(gap, amounts["tariffs"], additional, tolerance)] += 1
        best = max(("none", *DROP_CATEGORIES), key=lambda category: counts[category])
        if counts[best] >= DROP_MIN_HOURS and counts[best] >= DROP_SHARE * len(rows):
            return best
        return None

    def _status(self, kind: str):
        """"good": the prices are as the sensor gives them. ("missing", category): the sensor's prices lack part of the tariffs, and
        the hours that have a kept price keep it. "unknown": the read cannot be judged, the hours without a kept price are left out.
        An absent attribute means the tariffs are not in use: the prices are good as they are."""
        mode = self._modes[kind]
        if mode == "absent":
            return "good"
        if _hourly_empty(self.attributes, self._entity(kind)):
            return ("missing", "both")  # no tariffs at all in the prices: the good prices of the hours, else the remembered tariffs
        verdict = self._compare(kind)
        if verdict is None:
            return "good" if mode == "ok" else "unknown"  # a complete attribute is taken as it is when the hours cannot judge it
        if verdict == "none":
            return "good"
        return ("missing", verdict)

    def _limit(self, kind: str, status, now: datetime.datetime):
        """A complete attribute whose prices lack part of the tariffs for longer than DROP_LIMIT_HOURS is taken as the truth (once logged)."""
        if not isinstance(status, tuple) or self._modes[kind] != "ok":
            self._drop_since[kind] = None
            if not any(isinstance(self._drop_since[each], datetime.datetime) for each in self._drop_since):
                self._drop_limit_logged = False
            return status
        since = self._drop_since[kind] or now
        self._drop_since[kind] = since
        if now - since <= datetime.timedelta(hours=DROP_LIMIT_HOURS):
            return status
        if not self._drop_limit_logged:
            self._drop_limit_logged = True
            _LOGGER.info(
                "Energi Data Service tariffs have been missing from the prices for over %s hours although the tariffs are complete: the prices are taken as they are",
                DROP_LIMIT_HOURS,
            )
        return "good"

    def _keep(self, buy_good: bool, sell_good: bool, cutoff: datetime.datetime) -> None:
        """Keeps the prices of a good read (real prices only: a forecast is never kept as the price of its hour)."""
        if buy_good:
            self._kept["buy"] = _since(self._kept["buy"], (self.buy_real_prices,), cutoff)
            self._kept_raw["buy"] = _since(self._kept_raw["buy"], (self._real(self.buy_entity_id),), cutoff)
        if sell_good:
            self._kept["sell"] = _since(self._kept["sell"], (self.sell_real_prices,), cutoff)
            self._kept_raw["sell"] = _since(self._kept_raw["sell"], (self._real(self.sell_entity_id),), cutoff)

    def _remember(self, tariffs: dict) -> None:
        """The tariffs of a complete read, for today: the ones the reads without them are completed with."""
        self._memory = {
            "date": self._today,
            "hourly": [float(tariffs["tariffs"][str(hour)]) for hour in range(24)],
            "additional": {key: float(tariffs["additional_tariffs"][key]) for key in ADDITIONAL_TARIFFS},
        }

    def _memory_fresh(self) -> dict | None:
        if self._memory is None or self._today is None:
            return None
        return self._memory if 0 <= (self._today - self._memory["date"]).days <= TARIFF_MEMORY_MAX_DAYS else None

    def _log_state(self, unavailable: set) -> None:
        failing = self._statuses["buy"] != "good" or self._statuses["sell"] != "good"
        sensors = {self.buy_entity_id, self.sell_entity_id} - {""}
        if failing and not self._fallback_logged:
            self._fallback_logged = True
            _LOGGER.info(
                "Energi Data Service gave prices without their complete tariffs: the hours with a kept price keep it, the others get "
                "the last known tariffs (up to %s days old), and hours that have neither are left out until a read has the tariffs",
                TARIFF_MEMORY_MAX_DAYS,
            )
        elif not failing and self._fallback_logged and not sensors & unavailable:
            # a sensor that is unavailable gives no judgement either way: the state stays as it was
            self._fallback_logged = False
            _LOGGER.info("Energi Data Service prices have their complete tariffs again")

    # the price database -------------------------------------------------- #

    def tariff_memory_for_store(self) -> dict | None:
        """The tariffs of the last complete read for the price database (None when none is fresh)."""
        memory = self._memory_fresh()
        if memory is None:
            return None
        return {"date": memory["date"].isoformat(), "hourly": list(memory["hourly"]), "additional": dict(memory["additional"])}

    def load_tariff_memory(self, data) -> None:
        """Set the remembered tariffs from the price database (damaged or missing: none)."""
        self._memory = _memory_from_store(data) if isinstance(data, dict) else None

    def kept_prices_for_store(self) -> dict:
        """The kept prices of today and tomorrow per sensor, for the price database (kept over a restart and a reload)."""
        stored = {
            kind: {"entity": self._entity(kind), "made": _iso_prices(self._kept[kind]), "raw": _iso_prices(self._kept_raw[kind])}
            for kind in ("buy", "sell")
            if self._entity(kind)
        }
        for key, moment in (("tariffs_seen", self._sell_tariffs_seen), ("plain_since", self._sell_plain_since)):
            if moment is not None and "sell" in stored:
                stored["sell"][key] = moment.isoformat()  # (with the sensor's entity: another sensor starts over)
        return stored

    def load_kept_prices(self, data) -> None:
        """Set the kept prices from the price database. A damaged entry, or one of another sensor, is ignored."""
        for kind in ("buy", "sell"):
            loaded = _kept_from_store(data.get(kind) if isinstance(data, dict) else None, self._entity(kind))
            if loaded is not None:
                self._kept[kind], self._kept_raw[kind] = loaded
                if kind == "sell":
                    self._sell_tariffs_seen, self._sell_plain_since = (_moment_from_store(data[kind].get(key)) for key in ("tariffs_seen", "plain_since"))

    # prices ------------------------------------------------------------ #

    def _tariffs_of(self, entity_id: str) -> dict | None:
        state = self.attributes.get(entity_id)
        return state.get("tariffs") if isinstance(state, dict) else None

    def _loaded(self, kind: str) -> tuple[dict, dict, dict]:
        """(real, corrected, forecast) prices of a sensor, before the sell price is made. Real: the sensor's prices of today and
        tomorrow, or the kept ones of the hours of the read when it lacks tariffs. Corrected: the real ones of a read without
        complete tariffs that have no kept price, completed with the tariffs ("<provider>:corrected", never a real price).
        Forecast: the forecast rows, completed the same way when the read lacks tariffs."""
        entity_id = self._entity(kind)
        if self._wrong_unit(entity_id):
            return {}, {}, {}
        status = self._statuses[kind]
        if status == "good":
            return self._real(entity_id), {}, self._forecast(entity_id, sell=kind == "sell")
        kept = self._kept[kind]
        real = {timestamp: kept[timestamp] for timestamp in self._real(entity_id) if timestamp in kept}
        if not isinstance(status, tuple):
            return real, {}, {}  # unknown: nothing but the kept prices
        category = status[1]

        def completed(timestamp, price):
            if kind == "sell":
                return price  # the tariffs it lacks are left to the sell price
            parts = self._parts(entity_id, timestamp.hour, category)
            return None if parts is None else price + sum(parts[2].values())

        corrected = {}
        for timestamp, price in self._real(entity_id).items():
            if timestamp not in kept and (value := completed(timestamp, price)) is not None:
                corrected[timestamp] = value
        forecast = {}
        for timestamp, price in self._rows(self._attr(entity_id).get("forecast")):
            if days_between(self.current_hour, timestamp) > 0 and (value := completed(timestamp, price)) is not None:
                forecast[timestamp] = value + self._forecast_adder(timestamp, sell=kind == "sell")
        return real, corrected, forecast

    def _load_buy_real_prices(self):
        return self._loaded("buy")[0]

    def _load_buy_corrected_prices(self):
        return self._loaded("buy")[1]

    def _load_buy_forecast_prices(self):
        return self._loaded("buy")[2]

    def _load_sell_real_prices(self):
        return self._loaded("sell")[0]

    def _load_sell_corrected_prices(self):
        return self._loaded("sell")[1]

    def _load_sell_forecast_prices(self):
        return self._loaded("sell")[2]

    def calculate_sell_price(self, timestamp: datetime.datetime, price: float) -> float:
        mode, status = self._modes["sell"], self._statuses["sell"]
        if mode == "absent":
            # a raw sell price holds no tariffs; selling still costs the net and system tariff of the buy sensor, and when no
            # tariffs are in use at all there are none. Costs that are lost and not remembered: no sell price (never a too high one)
            costs = dict(_ZERO_TARIFFS)
            if self._modes["buy"] != "absent":
                parts = self._parts(self.buy_entity_id, timestamp.hour, None)
                if parts is None:
                    return math.nan
                costs = parts[1]
            return _calculate_sell_price(price, dict(_ZERO_TARIFFS), self.sell_fee, costs, self.decimals)
        if mode == "ok" and status == "good":
            return super().calculate_sell_price(timestamp, price)
        if status != "good" and (made := self._kept["sell"].get(timestamp)) is not None:
            return made  # a kept hour keeps the sell price it was made with
        if status == "unknown":
            return math.nan
        category = status[1] if isinstance(status, tuple) else None
        parts = self._parts(self.sell_entity_id, timestamp.hour, category)
        if parts is None:
            return math.nan
        return _calculate_sell_price(price, parts[0], self.sell_fee, parts[1], self.decimals)

    def get_tariffs(self, timestamp):
        try:
            tariffs = self._attr(self.sell_entity_id).get("tariffs")
            if not tariffs:
                return dict(_ZERO_TARIFFS)
            additional = tariffs["additional_tariffs"]
            result = {
                "transmissions_nettarif": additional["transmissions_nettarif"],
                "systemtarif": additional["systemtarif"],
                "elafgift": additional["elafgift"],
                "tariffs": tariffs["tariffs"][str(timestamp.hour)],
                "surcharge": 0.0,
            }
            if not all(is_number(value) for value in result.values()):
                # broken tariffs are not "no tariffs": NaN gives a sell price that is dropped (the hour gets the
                # price from the history or none), never a sell price that is too high
                _LOGGER.warning("Energi Data Service tariffs for %s are not finite numbers", timestamp)
                return dict.fromkeys(_ZERO_TARIFFS, math.nan)
            return result
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.debug("No Energi Data Service tariffs for %s: %s", timestamp, err)
            return dict(_ZERO_TARIFFS)

    def get_sell_costs(self, timestamp):
        """A raw sell sensor (no tariffs attribute) includes no tariffs, but selling still costs
        Energinet's net and system tariff: those of the buy sensor."""
        if self._attr(self.sell_entity_id).get("tariffs"):
            return None
        return eds_sell_costs(self.attributes.get(self.buy_entity_id))

    @classmethod
    def dashboard_entities(cls, prices: dict[str, str]) -> dict[str, str]:
        return {"sensor.energi_data_service": prices["energidataservice_buy_entity_id"]}

    def _rows(self, rows):
        for raw in rows or []:
            timestamp = price_timestamp(raw["hour"] if "hour" in raw else raw["time"], self.tz)
            price = raw["price"]
            if isinstance(timestamp, datetime.datetime) and is_number(price):
                yield timestamp, price

    def _real(self, entity_id: str) -> dict:
        if self._wrong_unit(entity_id):
            return {}
        attr = self._attr(entity_id)
        prices = {ts: p for ts, p in self._rows(attr.get("raw_today")) if days_between(self.current_hour, ts) == 0}
        if attr.get("tomorrow_valid"):
            prices.update(self._rows(attr.get("raw_tomorrow")))
        return dict(sorted(prices.items()))

    def _forecast(self, entity_id: str, sell: bool = False) -> dict:
        if self._wrong_unit(entity_id):
            return {}
        attr = self._attr(entity_id)
        return {
            ts: p + self._forecast_adder(ts, sell)
            for ts, p in self._rows(attr.get("forecast"))
            if days_between(self.current_hour, ts) > 0
        }
