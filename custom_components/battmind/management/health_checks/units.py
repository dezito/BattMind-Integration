"""The health checks of the units, scales and signs of the power sensors, the battery level and the prices."""
from __future__ import annotations

import logging
import math
from typing import Any

from homeassistant.helpers import issue_registry as ir

from ...const import DOMAIN
from ...prices.spread import is_near_buy
from ...utils.power import power_unit_known, unit_factor_to_w
from ..dependency_checks import (
    ISSUE_BATTERY_FRACTION,
    ISSUE_BATTERY_SIGN,
    ISSUE_BATTERY_UNSIGNED,
    ISSUE_ENTITY_UNITS,
    ISSUE_POWER_WITHOUT_UNIT,
    ISSUE_PRICE_UNIT,
    ISSUE_SELL_NEAR_BUY,
    _lines,
)
from ..sign_check import SIGNED, UNSIGNED, judge_sign
from ..value_checks import (
    KW_LOOKING_MAX,
    POWER_SCALE_DAYS,
    VALUE_RECHECK,
    async_recorded_numbers,
    battery_fraction_verdict,
    could_be_fraction,
    could_be_kw,
    number_text,
    power_scale_verdict,
)
from .common import UNJUDGED_STATES, _utcnow

_LOGGER = logging.getLogger(__name__)

# the sensors flagged by power_without_unit or battery_level_fraction (entity id -> the repair), until they are judged OK again
STORE_VALUES_FLAGGED = "values_flagged"
VALUE_ISSUES = (ISSUE_POWER_WITHOUT_UNIT, ISSUE_BATTERY_FRACTION)
# the battery level is read as a percentage; a unit set to anything else is not read the way BattMind needs
BATTERY_LEVEL_UNIT = "%"


def _rounded_up_for_text(value: float) -> float:
    """The value rounded UP to the digits number_text shows (3 significant digits, whole numbers from 1000), so that the shown
    number is never below the value. The small margin keeps a float like 4.2 / 0.01 = 420.00000000000006 from rounding up again."""
    if value <= 0:
        return 0.0
    if value >= 1000:
        return float(math.ceil(value))
    step = 10.0 ** (math.floor(math.log10(value)) - 2)
    return math.ceil(value / step - 1e-9) * step


def _unit_ok(unit: Any, battery_level: bool) -> bool:
    """Whether the code reads the unit of the sensor: the power units of utils/power.py, or % for the battery level."""
    if battery_level:
        return not unit or unit == BATTERY_LEVEL_UNIT
    return power_unit_known(unit)


class UnitChecks:
    """The checks of units, scales and signs, mixed into HealthWatcher."""

    async def _check_units(self) -> None:
        """entity_units: a power sensor with a unit the power conversion does not read, or a battery level in another unit
        than %. The sensors flagged last time are kept with their unit (in the store). The repair goes when every one of
        them is judged OK again or is no longer configured; a sensor without a state is not judged and keeps its flag.
        Without a stored list (the store is gone) the repair goes only when every sensor is judged and none is flagged."""
        configured = {entity_id for entity_id, _ in self._unit_entities}
        flagged = {entity_id: unit for entity_id, unit in self._unit_flagged.items() if entity_id in configured}
        unjudged = False
        for entity_id, battery_level in self._unit_entities:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in UNJUDGED_STATES:
                unjudged = True
                continue
            unit = state.attributes.get("unit_of_measurement") or None
            if _unit_ok(unit, battery_level):
                flagged.pop(entity_id, None)
            else:
                flagged[entity_id] = str(unit)
        if flagged != self._unit_flagged:
            self._unit_flagged = flagged
            self._unit_list_known = True
            await self._async_save()
        if flagged:
            self._create(ISSUE_ENTITY_UNITS, {"entities": _lines([f"{entity_id} ({unit})" for entity_id, unit in sorted(flagged.items())])})
        elif self._unit_list_known or not unjudged:
            self._delete(ISSUE_ENTITY_UNITS)

    async def _check_power_scale(self) -> None:
        """power_without_unit: the power sensors, judged as kW that is read as W (see _async_check_scale)."""
        await self._async_check_scale(ISSUE_POWER_WITHOUT_UNIT, [entity_id for entity_id, battery in self._unit_entities if not battery])

    async def _check_battery_scale(self) -> None:
        """battery_level_fraction: the battery level, judged as a share 0..1 that is read as a percentage."""
        await self._async_check_scale(ISSUE_BATTERY_FRACTION, [entity_id for entity_id, battery in self._unit_entities if battery])

    @property
    def battery_sign_doubted(self) -> bool:
        """Whether a discharge may read as a charge (battery_sign_wrong, or a sensor that may have no sign): the main fuse must not use the power."""
        return self.battery_sign_wrong or self._unsigned != SIGNED

    async def _check_battery_sign(self) -> None:
        """battery_sign_wrong and battery_power_unsigned: judged by sign_check.py on the history buffers, in the executor. None keeps
        a repair as it is. Another sensor (for the sign also another setting) than the one it was raised for is an answer too: it is
        then judged from the start."""
        wrong: bool | None = None
        unsigned: int | None = None
        entity_id = self._sign_about["entity"]
        if not entity_id or not self._battery_level:
            wrong, unsigned = False, SIGNED
        elif self._battery_rows is not None and (state := self.hass.states.get(entity_id)) is not None:
            unit = state.attributes.get("unit_of_measurement")
            if power_unit_known(unit):
                power, level = self._battery_rows()
                wrong, unsigned = await self.hass.async_add_executor_job(
                    judge_sign, power, level, _utcnow().timestamp(), unit_factor_to_w(unit), self._sign_about["inverted"]
                )
        wrong = False if wrong is None and self._sign_other else wrong
        unsigned = SIGNED if unsigned is None and self._unsigned_other else unsigned
        before = (self.battery_sign_wrong, self._unsigned, self._sign_other, self._unsigned_other)
        if wrong is not None:
            self.battery_sign_wrong, self._sign_other = wrong, False
        if unsigned is not None:
            # the hours that proved it leave the history: only SIGNED takes a finding back
            self._unsigned, self._unsigned_other = unsigned and max(unsigned, self._unsigned), False
        for issue, answer, found in (
            (ISSUE_BATTERY_SIGN, wrong, self.battery_sign_wrong),
            (ISSUE_BATTERY_UNSIGNED, unsigned, self._unsigned == UNSIGNED),
        ):
            if answer is not None or found:  # (found without an answer: the registry may have lost the repair in a restart)
                self._set_issue(issue, found, {"entity": entity_id})
        if before != (self.battery_sign_wrong, self._unsigned, self._sign_other, self._unsigned_other):
            await self._async_save()

    async def _async_check_scale(self, issue: str, entities: list[str]) -> None:
        """The verdict of each sensor: True (its values look wrong), False (positively fine) or None (can't tell: it keeps its
        flag). A sensor with a unit is fine for power (the unit is converted) and for the battery level in another unit than
        % (entity_units reports that). A sensor whose state could be in the wrong scale is judged by its history in the
        recorder: one read for all the sensors of the repair, and each sensor at most once per VALUE_RECHECK. The repair is
        raised for the flagged sensors. It is deleted when none is flagged any more and its list is known: read from the store,
        or every sensor of this repair was judged in one check (then an unclear sensor that is not flagged does not keep the
        repair). A list without a stored state and without a repair in the registry starts complete (nothing to forget). The
        list is per repair, so judging one repair's sensors never completes the list of the other. A failed history
        read keeps the verdicts and is not retried before VALUE_RECHECK."""
        battery = issue == ISSUE_BATTERY_FRACTION
        now = _utcnow()
        verdicts: dict[str, bool | None] = {}
        current: dict[str, float] = {}
        needs: list[str] = []
        for entity_id in entities:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in UNJUDGED_STATES:
                verdicts[entity_id] = None
                continue
            unit = state.attributes.get("unit_of_measurement") or None
            if unit is not None and not (battery and unit == BATTERY_LEVEL_UNIT):
                verdicts[entity_id] = self._judged_fine(entity_id)
                continue
            could = could_be_fraction(state.state) if battery else could_be_kw(state.state)
            if could is True:
                needs.append(entity_id)
                current[entity_id] = float(state.state)
            elif could is False:
                verdicts[entity_id] = self._judged_fine(entity_id)  # above the scale it is read in
            else:
                verdicts[entity_id] = None  # no number
        stale = [entity_id for entity_id in needs if entity_id not in self._value_read or now - self._value_read[entity_id] >= VALUE_RECHECK]
        if stale:
            failed = False
            try:
                numbers = await async_recorded_numbers(self.hass, stale)
            except Exception as err:  # noqa: BLE001 - the verdicts are kept and the read is not retried before VALUE_RECHECK
                failed = True
                self._log_read_failed(err)
                numbers = None
            else:
                self._value_read_failed = False
            for entity_id in stale:
                self._value_read[entity_id] = now
                if failed:
                    continue
                if numbers is None:  # no recorder: nothing to judge by, the sensor keeps its flag
                    self._value_verdict[entity_id] = None
                    continue
                values = [*numbers.get(entity_id, []), current[entity_id]]
                self._value_max[entity_id] = max(abs(value) for value in values)
                self._value_verdict[entity_id] = battery_fraction_verdict(values) if battery else power_scale_verdict(values)
        for entity_id in needs:
            verdicts[entity_id] = self._value_verdict.get(entity_id)

        flagged = dict(self._value_flagged)
        for entity_id in [entity_id for entity_id, found in flagged.items() if found == issue and entity_id not in entities]:
            del flagged[entity_id]  # no longer configured
        unclear = False
        for entity_id in entities:
            verdict = verdicts[entity_id]
            if verdict is True:
                flagged[entity_id] = issue
            elif verdict is False:
                flagged.pop(entity_id, None)
            else:
                unclear = True
        known_before = issue in self._value_known
        # no repair in the issue registry (a fresh start, or none was ever raised): nothing could have been forgotten, so the
        # list starts complete, also when one of its sensors is never judged
        if not known_before and ir.async_get(self.hass).async_get_issue(DOMAIN, self._issue_id(issue)) is None:
            self._value_known.add(issue)
        if not unclear:  # every sensor of this repair was judged: its list is complete
            self._value_known.add(issue)
        if flagged != self._value_flagged or (issue in self._value_known and not known_before):
            self._value_flagged = flagged
            await self._async_save()

        listed = [entity_id for entity_id in sorted(flagged) if flagged[entity_id] == issue]
        if listed:
            language = self.hass.config.language
            lines = []
            for entity_id in listed:
                seen = self._value_max.get(entity_id)  # the highest absolute value of the last history read
                if seen is None:  # never read (or the read failed): a number from the state alone could be below the real value
                    lines.append(entity_id)
                    continue
                current_value = self._current_abs(entity_id)
                if current_value is not None and current_value > seen:
                    # kept until the next history read (which holds this value too), so the number never goes down
                    seen = self._value_max[entity_id] = current_value
                lines.append(f"{entity_id} (≤ {number_text(_rounded_up_for_text(seen), language)})")
            placeholders = {"entities": _lines(lines), "days": str(POWER_SCALE_DAYS)}
            if not battery:
                placeholders["max"] = number_text(KW_LOOKING_MAX, language)
            self._create(issue, placeholders)  # again on each change: async_create_issue keeps the user's Ignore
        elif issue in self._value_known:  # the list is complete (read intact from the store, or every sensor judged in one check)
            self._delete(issue)

    def _current_abs(self, entity_id: str) -> float | None:
        """The absolute state value of a sensor now, None when it is no finite number."""
        state = self.hass.states.get(entity_id)
        try:
            value = abs(float(state.state)) if state is not None else None
        except (TypeError, ValueError):
            return None
        return value if value is not None and math.isfinite(value) else None

    def _judged_fine(self, entity_id: str) -> bool:
        """A sensor whose state is positively fine now: its verdict is False, and its read counts as made now, so an older True
        from the history is not raised again within VALUE_RECHECK."""
        self._value_verdict[entity_id] = False
        self._value_read[entity_id] = _utcnow()
        return False

    def _log_read_failed(self, err: Exception) -> None:
        """A failed history read is a warning the first time and debug after that, until a read works again."""
        if self._value_read_failed:
            _LOGGER.debug("BattMind could not read the history of the power and battery level sensors again: %s", err)
        else:
            self._value_read_failed = True
            _LOGGER.warning("BattMind could not read the history of the power and battery level sensors, retried later: %s", err)

    async def _check_price_units(self) -> None:
        """price_unit_scale: a price sensor in a subunit of its currency (øre, cent), per MWh or per Wh, judged by its unit (and, for a price sensor, the key it is configured under). The
        price provider is asked for it; None (no provider yet) judges nothing, and the repair stays as it is."""
        result = None if self._price_units is None else self._price_units()
        if result is None:
            return
        problems, judged = result
        if problems:
            self._create(ISSUE_PRICE_UNIT, {"entities": _lines([f"{entity_id} ({unit})" for entity_id, unit in problems])})
        elif judged:
            self._delete(ISSUE_PRICE_UNIT)

    async def _check_sell_near_buy(self) -> None:
        """sell_price_near_buy: today's real sell prices are (nearly) the buy prices. Judged by the price provider (prices/spread.py):
        (judged hours, near hours). None (too few real hours yet) keeps the repair as it is; a verdict that is not near removes it."""
        result = None if self._sell_near_buy is None else self._sell_near_buy()
        if result is None:
            return
        judged, near = result
        verdict = is_near_buy(judged, near)
        if verdict is None:
            return  # between the two shares (prices/spread.py): no verdict, the repair stays as it is
        self._set_issue(ISSUE_SELL_NEAR_BUY, verdict, {"judged": str(judged), "near": str(near)})
