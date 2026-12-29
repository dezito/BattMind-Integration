"""The price change trigger's state machine (coordinator/price_trigger.py) and its wiring in coordinator/events.py, with fakes for the
timers, the listener, the locked check and the plan request. The check is a mirror of CoordinatorEvents._async_price_check: it
judges one snapshot with the trigger's judge() and stores that snapshot. The real coordinator, the real providers and the real
lock are in test_price_trigger_loaded.py."""
from __future__ import annotations

import asyncio
import datetime
import logging
from types import SimpleNamespace

from custom_components.battmind.coordinator import events
from custom_components.battmind.coordinator.events import CoordinatorEvents
from custom_components.battmind.coordinator.price_trigger import (
    PRICE_CHECK_DEBOUNCE_SECONDS,
    PRICE_CHECK_MIN_INTERVAL_SECONDS,
    PriceChangeTrigger,
)

BUY = "sensor.buy_prices"
SELL = "sensor.sell_prices"
NETTARIFF = "sensor.sell_nettariff"
HOUR = datetime.datetime(2026, 12, 29, 12)
DEBOUNCE = PRICE_CHECK_DEBOUNCE_SECONDS
INTERVAL = PRICE_CHECK_MIN_INTERVAL_SECONDS


def _h(hours: int) -> datetime.datetime:
    return HOUR + datetime.timedelta(hours=hours)


class _Clock:
    """Fake timers: async_call_later stores the action; advance() runs what is due, in time order."""

    def __init__(self) -> None:
        self.now = 0.0
        self.timers: list[dict] = []

    def time(self) -> float:
        return self.now

    def later(self, _hass, delay: float, action):
        timer = {"due": self.now + delay, "action": action, "cancelled": False, "done": False}
        self.timers.append(timer)

        def cancel() -> None:
            timer["cancelled"] = True

        return cancel

    def pending(self) -> int:
        return sum(1 for t in self.timers if not t["cancelled"] and not t["done"])

    def advance(self, seconds: float) -> None:
        target = self.now + seconds
        while True:
            due = [t for t in self.timers if not t["cancelled"] and not t["done"] and t["due"] <= target]
            if not due:
                break
            timer = min(due, key=lambda t: t["due"])
            self.now = timer["due"]
            timer["done"] = True
            timer["action"](None)
        self.now = target


def _maps(buy: dict, sell: dict | None = None) -> tuple:
    """The four maps of the combined provider: buy, real buy, sell, real sell."""
    sell = sell if sell is not None else {_h(0): 0.5}
    return dict(buy), dict(buy), dict(sell), dict(sell)


class _Provider:
    """The combined provider's maps. entity is what the price entities give now; update() stores maps (the live provider)."""

    def __init__(self) -> None:
        self.buy, self.buy_real, self.sell, self.sell_real = _maps({_h(0): 1.0, _h(1): 1.1})
        self.entity: tuple = self.current()
        self.tariff_unknown = False
        self.tariffs_gone = False

    def price_entity_ids(self) -> list[str]:
        return [BUY, SELL, NETTARIFF]

    def get_buy_prices(self) -> dict:
        return self.buy

    def get_buy_real_prices(self) -> dict:
        return self.buy_real

    def get_sell_prices(self) -> dict:
        return self.sell

    def get_sell_real_prices(self) -> dict:
        return self.sell_real

    def has_unknown_tariff(self, _get_state) -> bool:
        return self.tariff_unknown

    def is_tariff_entity(self, entity_id: str) -> bool:
        return entity_id == NETTARIFF

    def usable(self, get_state) -> bool:
        for entity_id in self.price_entity_ids():
            state = get_state(entity_id)
            if state is None or state.state in ("unavailable", "unknown"):
                return False
        return not self.tariff_unknown and not self.tariffs_gone

    def current(self) -> tuple:
        return self.buy, self.buy_real, self.sell, self.sell_real

    def update(self, maps: tuple) -> None:
        self.buy, self.buy_real, self.sell, self.sell_real = maps


class _Double(CoordinatorEvents):
    """The events mixin with what the coordinator gives it: the provider, the locked check (a mirror), the plan request, the entry."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.now_value = HOUR
        self.hass = SimpleNamespace(states_by_id={}, listened=[], loop=SimpleNamespace(time=clock.time))
        self.hass.states = SimpleNamespace(get=lambda entity_id: self.hass.states_by_id.get(entity_id))
        self.provider = _Provider()
        self.prefix = "test"
        self._unsubs: list = []
        self._price_trigger = None
        self.started = True
        self.requests = 0  # plan requests (async_request_charge): each plans the prices the provider holds
        self.plan_error = False  # the plan fails: it does not count as planned
        self.stores = 0  # checks that stored their snapshot
        self.checks = 0  # checks that ran (under the lock, in the mirror)
        self.check_error: Exception | None = None
        self.gate: asyncio.Event | None = None  # a check waits here when set (a running trial, after its snapshot)
        self.lock_gate: asyncio.Event | None = None  # a check waits here when set (the wait for the job lock, before usable and the snapshot)
        self.tasks: list = []
        self.entry = SimpleNamespace(async_create_background_task=lambda _hass, coro, name: self.tasks.append(coro))
        for entity_id in (BUY, SELL, NETTARIFF):
            self.set_entity(entity_id, "1.0", {"unit_of_measurement": "DKK/kWh"})

    @property
    def price_provider(self):
        return self.provider

    def _local_now(self) -> datetime.datetime:
        return self.now_value

    def _price_maps(self):
        return self.provider.current()

    def async_request_charge(self, force: bool = False) -> None:
        self.requests += 1
        if not self.plan_error:
            self._price_trigger.note_plan(self.provider.current())

    async def _async_price_check(self):
        """The mirror of CoordinatorEvents._async_price_check: one snapshot (the entities now), judged, stored if it changes."""
        self.checks += 1
        if self.check_error is not None:
            raise self.check_error
        if self.lock_gate is not None:
            await self.lock_gate.wait()  # the wait for the job lock: the entities change meanwhile
        if self._price_trigger.closed:
            return "failed", None
        if not self.price_provider.usable(self.hass.states.get):  # asked again under the lock, as the coordinator does
            return "failed", None
        trial = self.provider.entity  # the snapshot, taken under the lock before the trial
        if self.gate is not None:
            await self.gate.wait()  # the trial runs on while the entities change
        if self._price_trigger.closed:
            return "failed", None
        stored = self._price_maps()
        outcome = self._price_trigger.judge(trial, stored)
        if outcome == "store":
            self.provider.update(trial)
            self.stores += 1
            stored = self._price_maps()
        return outcome, stored

    def set_entity(self, entity_id: str, state: str, attributes: dict | None = None) -> None:
        self.hass.states_by_id[entity_id] = SimpleNamespace(state=state, attributes=attributes or {})

    def fire(self, entity_id: str, old: tuple | None, new: tuple) -> None:
        """A state change event; old and new are (state, attributes), old None for a new entity."""
        def state(value):
            return None if value is None else SimpleNamespace(state=value[0], attributes=value[1])

        self._price_entity_changed(SimpleNamespace(data={"entity_id": entity_id, "old_state": state(old), "new_state": state(new)}))

    def settle(self, seconds: float) -> None:
        """Let the time pass: the timers run and start the checks they start (run them with run_tasks)."""
        self.clock.advance(seconds)

    async def run_tasks(self) -> None:
        while self.tasks:
            await self.tasks.pop(0)


def _start(monkeypatch) -> _Double:
    clock = _Clock()
    monkeypatch.setattr(events, "async_call_later", clock.later)
    monkeypatch.setattr(events, "async_track_state_change_event", lambda hass, entity_ids, action: _listen(hass, entity_ids, action))
    double = _Double(clock)
    double._register_price_entities()  # also raises one event: a change during the startup is checked
    double.async_request_charge()  # the startup plan: the prices it uses are the baseline
    return double


def _listen(hass, entity_ids, action):
    entry = (tuple(entity_ids), action)
    hass.listened.append(entry)
    return lambda: hass.listened.remove(entry)


def _changed(double: _Double, buy: dict) -> None:
    """The price entity now gives these buy prices (its data changed: an attribute), and the state change says so."""
    double.provider.entity = _maps(buy)
    double.fire(BUY, ("1.0", {"v": 1}), ("1.0", {"v": 2}))


def _judge_trigger(stored_hour: datetime.datetime = HOUR, planned: tuple | None = None) -> PriceChangeTrigger:
    trigger = PriceChangeTrigger(
        schedule_later=lambda _d, _a: (lambda: None), start_task=lambda _c: None, clock=lambda: 0.0,
        usable=lambda: True, check=None, plan=lambda: None, current_hour=lambda: stored_hour,
    )
    trigger._planned = planned
    return trigger


async def _check_and_run(double: _Double, seconds: float) -> None:
    double.settle(seconds)
    await double.run_tasks()


# ---- the judgement ------------------------------------------------------------------------------------------------------------

def test_a_trial_that_loses_a_future_hour_is_worse_even_when_the_plan_had_no_hour() -> None:
    stored = _maps({_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    partial = _maps({_h(0): 1.0, _h(1): 1.1})
    trigger = _judge_trigger(planned=None)
    assert trigger.judge(partial, stored) == "worse"


def test_an_empty_trial_is_worse_when_prices_are_stored() -> None:
    stored = _maps({_h(0): 1.0, _h(1): 1.1})
    assert _judge_trigger().judge(_maps({}, {}), stored) == "worse"


def test_a_trial_that_loses_a_future_hour_of_the_last_plan_is_worse_even_when_the_stored_prices_do_not_have_it() -> None:
    planned = _maps({_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    stored = _maps({_h(0): 1.0, _h(1): 1.1})
    partial = _maps({_h(0): 1.0, _h(1): 1.1})
    assert _judge_trigger(planned=planned).judge(partial, stored) == "worse"


def test_an_hour_that_has_ended_can_be_missing_without_it_being_worse() -> None:
    stored = _maps({_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    trial = _maps({_h(1): 1.1, _h(2): 0.95})  # hour 0 has ended (the current hour is hour 1)
    assert _judge_trigger(stored_hour=_h(1)).judge(trial, stored) == "store"


def test_a_change_in_an_ended_hour_only_is_unchanged() -> None:
    stored = _maps({_h(0): 1.0, _h(1): 1.1})
    trial = _maps({_h(0): 9.0, _h(1): 1.1})
    assert _judge_trigger(stored_hour=_h(1)).judge(trial, stored) == "unchanged"


# ---- the state machine ------------------------------------------------------------------------------------------------------

async def test_new_hours_are_checked_stored_and_planned_once(monkeypatch) -> None:
    double = _start(monkeypatch)
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    await _check_and_run(double, DEBOUNCE + 1)
    assert _h(2) in double.provider.buy
    assert double.stores == 1 and double.requests == 2  # the startup plan and this one


async def test_a_state_tick_alone_schedules_nothing(monkeypatch) -> None:
    double = _start(monkeypatch)
    await _check_and_run(double, DEBOUNCE + 1)
    checks = double.checks
    current = double.hass.states_by_id[BUY]
    double.fire(BUY, (current.state, current.attributes), (current.state, dict(current.attributes)))  # the same attributes
    await _check_and_run(double, DEBOUNCE + 1)
    assert double.checks == checks


async def test_an_unrelated_attribute_is_checked_but_nothing_is_stored_or_planned(monkeypatch) -> None:
    double = _start(monkeypatch)
    await _check_and_run(double, DEBOUNCE + 1)
    requests, checks = double.requests, double.checks
    double.fire(BUY, ("1.0", {"v": 1}), ("1.0", {"v": 2}))  # an attribute changed, the prices did not
    await _check_and_run(double, INTERVAL + DEBOUNCE)  # a check is at least 5 minutes after the one before
    assert double.checks == checks + 1
    assert double.stores == 0 and double.requests == requests


async def test_a_burst_is_checked_once(monkeypatch) -> None:
    double = _start(monkeypatch)
    await _check_and_run(double, DEBOUNCE + 1)
    checks = double.checks
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    double.clock.advance(5)
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.8})
    double.clock.advance(5)
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.7})
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert double.checks == checks + 1
    assert double.provider.buy[_h(2)] == 0.7


async def test_a_change_inside_the_interval_is_checked_when_the_interval_is_over(monkeypatch) -> None:
    double = _start(monkeypatch)
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    await _check_and_run(double, DEBOUNCE + 1)  # the change (and the startup's event, one check): checked, stored, planned
    assert double.checks == 1 and double.stores == 1 and double.requests == 2
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9, _h(3): 0.8})  # 0 s after the check
    await _check_and_run(double, 10)
    assert double.checks == 1  # nothing ran yet: the interval is not over
    await _check_and_run(double, INTERVAL - 11)  # 1 second before the interval is over
    assert double.checks == 1
    await _check_and_run(double, 1)  # the interval is over: the change is checked now
    assert double.checks == 2 and double.stores == 2 and double.requests == 3


async def test_a_change_during_a_running_check_is_checked_after_it(monkeypatch) -> None:
    double = _start(monkeypatch)
    double.gate = asyncio.Event()
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    double.settle(DEBOUNCE + 1)
    running = asyncio.ensure_future(double.tasks.pop(0))  # the check starts and waits at the gate
    await asyncio.sleep(0)
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9, _h(3): 0.8})  # changes while it runs: nothing else starts now
    assert double.tasks == []
    double.gate.set()
    await running
    assert double.clock.pending() == 1  # the change is checked when the interval is over
    await _check_and_run(double, INTERVAL)
    assert double.checks == 2 and double.stores == 2


async def test_partial_data_is_judged_and_nothing_stored_or_planned(monkeypatch) -> None:
    double = _start(monkeypatch)
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    await _check_and_run(double, DEBOUNCE + 1)
    stored, requests = dict(double.provider.buy), double.requests
    double.provider.entity = _maps({_h(0): 1.0, _h(1): 1.1})  # the sensor is rewritten with 2 hours of its 3
    double.fire(BUY, ("1.0", {"v": 2}), ("1.0", {"v": 3}))
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert double.provider.buy == stored and double.requests == requests


async def test_partial_data_does_not_overwrite_stored_prices_when_no_plan_was_noted(monkeypatch) -> None:
    """The first plan failed, so nothing is planned: the stored prices still have to be protected."""
    double = _start(monkeypatch)
    double.plan_error = True
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    await _check_and_run(double, DEBOUNCE + 1)  # stored, the plan fails
    assert double.stores == 1 and double._price_trigger._planned is not None
    double._price_trigger._planned = None  # no plan has ever been noted
    stored = dict(double.provider.buy)
    double.provider.entity = _maps({_h(0): 1.0})  # now an empty-ish partial read
    double.fire(BUY, ("1.0", {"v": 2}), ("1.0", {"v": 3}))
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert double.provider.buy == stored and double.stores == 1


async def test_a_change_back_to_the_planned_prices_stores_them_and_plans_nothing(monkeypatch) -> None:
    double = _start(monkeypatch)
    double.plan_error = True  # the last plan is the startup one: planned stays at the original prices
    original = dict(double.provider.buy)
    _changed(double, {_h(0): 1.0, _h(1): 1.5})  # the same hours, other prices
    await _check_and_run(double, DEBOUNCE + 1)  # stored, the plan fails: planned stays the original
    assert double.provider.buy != original
    requests = double.requests
    double.provider.entity = _maps(original)  # back at the planned prices
    double.fire(BUY, ("1.0", {"v": 2}), ("1.0", {"v": 3}))
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert double.provider.buy == original  # the stored prices are the ones the entity gives now
    assert double.requests == requests  # and the plan already uses them


async def test_a_failed_plan_does_not_count_as_planned(monkeypatch) -> None:
    double = _start(monkeypatch)
    double.plan_error = True
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    await _check_and_run(double, DEBOUNCE + 1)
    assert double._price_trigger._planned == _maps({_h(0): 1.0, _h(1): 1.1})  # the startup plan, not this change
    double.plan_error = False
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9, _h(3): 0.8})
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert double.requests == 3  # the next change is planned


async def test_nothing_is_checked_while_an_entity_is_unavailable_and_recovery_is_checked(monkeypatch) -> None:
    double = _start(monkeypatch)
    double.set_entity(BUY, "unavailable")
    checks = double.checks
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    await _check_and_run(double, DEBOUNCE + 1)
    assert double.checks == checks
    double.set_entity(BUY, "1.0", {"unit_of_measurement": "DKK/kWh"})
    double.fire(BUY, ("unavailable", {}), ("1.0", {"v": 3}))
    await _check_and_run(double, DEBOUNCE + 1)
    assert double.checks == checks + 1 and double.stores == 1


async def test_nothing_is_checked_while_a_selected_tariff_has_no_number(monkeypatch) -> None:
    double = _start(monkeypatch)
    double.provider.tariff_unknown = True
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    checks = double.checks
    await _check_and_run(double, DEBOUNCE + 1)
    assert double.checks == checks


async def test_nothing_is_checked_while_a_tariff_the_sell_prices_need_is_gone(monkeypatch) -> None:
    double = _start(monkeypatch)
    double.provider.tariffs_gone = True
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    checks = double.checks
    await _check_and_run(double, DEBOUNCE + 1)
    assert double.checks == checks
    double.provider.tariffs_gone = False
    double.fire(NETTARIFF, ("1.0", {}), ("1.0", {}))
    await _check_and_run(double, DEBOUNCE + 1)
    assert double.checks == checks + 1 and double.stores == 1


async def test_a_tariff_gone_while_the_check_waits_for_the_lock_is_not_stored(monkeypatch) -> None:
    """usable is asked when the check is due and again under the lock: a tariff that goes missing in the wait is not stored."""
    double = _start(monkeypatch)
    double.lock_gate = asyncio.Event()
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    double.settle(DEBOUNCE + 1)
    running = asyncio.ensure_future(double.tasks.pop(0))  # the check waits for the lock
    await asyncio.sleep(0)
    double.provider.tariffs_gone = True
    double.lock_gate.set()
    await running
    assert double.stores == 0
    assert _h(2) not in double.provider.buy


async def test_a_failed_check_logs_one_warning_and_the_next_check_runs(monkeypatch, caplog) -> None:
    caplog.set_level(logging.WARNING)
    double = _start(monkeypatch)
    double.check_error = RuntimeError("boom")
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    await _check_and_run(double, DEBOUNCE + 1)
    double.provider.entity = _maps({_h(0): 1.0, _h(1): 1.1, _h(2): 0.8})
    double.fire(BUY, ("1.0", {"v": 2}), ("1.0", {"v": 3}))
    double.check_error = None
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert [r for r in caplog.records if r.levelno == logging.WARNING and "price change check failed" in r.message] != []
    assert len([r for r in caplog.records if "price change check failed" in r.message]) == 1
    assert double.stores == 1


async def test_no_price_entities_means_no_listener(monkeypatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(events, "async_call_later", clock.later)
    monkeypatch.setattr(events, "async_track_state_change_event", lambda hass, entity_ids, action: _listen(hass, entity_ids, action))
    double = _Double(clock)
    double.provider.price_entity_ids = lambda: []
    double._register_price_entities()
    assert double.hass.listened == []
    assert clock.pending() == 0  # and no check is raised at the startup either


async def test_unload_cancels_the_timers_and_nothing_starts_after_it(monkeypatch) -> None:
    double = _start(monkeypatch)
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    unsubs = list(double._unsubs)
    for unsub in unsubs:
        unsub()
    assert double.clock.pending() == 0
    assert double.hass.listened == []
    double.settle(DEBOUNCE + 1)
    await double.run_tasks()
    assert double.stores == 0 and double.requests == 1


async def test_unload_while_a_check_runs_stores_and_plans_nothing(monkeypatch) -> None:
    double = _start(monkeypatch)
    double.gate = asyncio.Event()
    _changed(double, {_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    double.settle(DEBOUNCE + 1)
    running = asyncio.ensure_future(double.tasks.pop(0))
    await asyncio.sleep(0)
    for unsub in list(double._unsubs):
        unsub()
    double.gate.set()
    await running
    assert double.stores == 0 and double.requests == 1
    assert double.clock.pending() == 0


async def test_an_hour_rollover_with_the_same_prices_plans_nothing(monkeypatch) -> None:
    double = _start(monkeypatch)
    await _check_and_run(double, DEBOUNCE + 1)
    requests = double.requests
    double.now_value = HOUR + datetime.timedelta(hours=1)
    double.provider.entity = _maps(dict(double.provider.buy))  # the same prices as stored
    double.fire(BUY, ("1.0", {"v": 1}), ("1.0", {"v": 2}))
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert double.requests == requests and double.stores == 0


async def test_a_recovery_from_a_restored_unavailable_state_is_checked(monkeypatch) -> None:
    """Home Assistant writes unavailable with restored: True at an unload and at startup; the entity coming back with new prices
    is a change and is checked, while the unavailable state itself is not."""
    double = _start(monkeypatch)
    await _check_and_run(double, DEBOUNCE + 1)
    double.set_entity(BUY, "unavailable", {"restored": True})
    double.fire(BUY, ("1.0", {"v": 1}), ("unavailable", {"restored": True}))  # going unavailable: not checked as a change
    checks = double.checks
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert double.checks == checks
    double.provider.entity = _maps({_h(0): 1.0, _h(1): 1.1, _h(2): 0.9})
    double.set_entity(BUY, "1.0", {"unit_of_measurement": "DKK/kWh", "v": 2})
    double.fire(BUY, ("unavailable", {"restored": True}), ("1.0", {"v": 2}))  # the recovery
    await _check_and_run(double, INTERVAL + DEBOUNCE)
    assert double.checks == checks + 1 and double.stores == 1
