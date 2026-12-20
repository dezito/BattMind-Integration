"""Guard for the recorder's attribute size limit.

Home Assistant's recorder drops ALL attributes of a state whose JSON is larger than 16384 bytes (after the entity's
`_unrecorded_attributes` are removed), with a warning. An entity with large attributes (plans, tables, price rows) must
therefore opt out of recording them: `_unrecorded_attributes = frozenset({MATCH_ALL})` keeps only device_class, unit,
friendly_name and state_class.

This test finds every BattMind entity class that has extra state attributes and fails for a class that neither has
MATCH_ALL nor is listed (with the reason) in SMALL_ATTRIBUTES, so a new heavy attribute is not forgotten.
"""
from __future__ import annotations

import importlib
import inspect

import pytest
from homeassistant.const import EVENT_STATE_CHANGED, MATCH_ALL
from homeassistant.core import Event, EventStateChangedData, State
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.json import json_bytes

PLATFORMS = ("sensor", "binary_sensor", "switch", "number", "select", "text", "button", "datetime")
PACKAGE = "custom_components.battmind"

# Classes with extra state attributes that are small and stay recorded (class name -> why they are small).
SMALL_ATTRIBUTES: dict[str, str] = {
    # one `unsupported_action` string, set only when the rule needs an action the inverter can't run
    "BattMindSwitch": "a single short string (unsupported_action)",
    # only the status word of the simulation
    "BattMindWhatIfProgressSensor": "a single short string (status)",
    # the hours of two days are the large part and are excluded by name (see PARTLY_UNRECORDED); the rest is a few scalars
    "BattMindPriceHours": "scalars (known_until, next_change, reason ...) once `hours` is excluded",
    # the planned runs of the window are the large part and are excluded by name; the rest is a few scalars
    "BattMindFlexibleRunNow": "scalars (status, reason, window, hours, known_until, next_change ...) once `runs` is excluded",
    # the end of the next run: one short ISO time (next_end); the other flexible sensors have no attributes
    "BattMindFlexibleSensor": "one short ISO time (next_end) of the next start, with its planned cost and unit (next_cost, next_cost_unit)",
    # the export stop: a reason, two prices and two counts (valid_until and period_end, which change every run, are unrecorded)
    "BattMindExportStop": "scalars (reason, sell_price, threshold, stops_today, max_stops)",
}
# Classes in SMALL_ATTRIBUTES whose one heavy attribute must be named in _unrecorded_attributes.
PARTLY_UNRECORDED: dict[str, str] = {"BattMindPriceHours": "hours", "BattMindFlexibleRunNow": "runs"}


def _effective_unrecorded(cls: type[Entity]) -> frozenset[str]:
    return frozenset(cls._unrecorded_attributes) | frozenset(cls._entity_component_unrecorded_attributes)


def _battmind_entity_classes() -> dict[str, type[Entity]]:
    """Every Entity class defined in a BattMind platform module, by name."""
    found: dict[str, type[Entity]] = {}
    for platform in PLATFORMS:
        module = importlib.import_module(f"{PACKAGE}.{platform}")
        for name, cls in vars(module).items():
            if inspect.isclass(cls) and issubclass(cls, Entity) and cls.__module__ == module.__name__:
                found[name] = cls
    return found


def _defines_attributes(cls: type) -> bool:
    """The class (or a BattMind base class) defines `extra_state_attributes` or assigns `_attr_extra_state_attributes`."""
    for base in cls.__mro__:
        if not base.__module__.startswith(PACKAGE):
            continue
        if "extra_state_attributes" in vars(base) or "_attr_extra_state_attributes" in vars(base):
            return True
        # also set on the instance, in __init__ or another method
        if "_attr_extra_state_attributes" in inspect.getsource(base):
            return True
    return False


ENTITY_CLASSES = _battmind_entity_classes()
WITH_ATTRIBUTES = {name: cls for name, cls in ENTITY_CLASSES.items() if _defines_attributes(cls)}
MATCH_ALL_CLASSES = {name: cls for name, cls in WITH_ATTRIBUTES.items() if MATCH_ALL in _effective_unrecorded(cls)}


def test_the_scan_finds_the_entities() -> None:
    """A broken scan (renamed module, changed detection) must not make the guard pass with nothing to check."""
    assert {"BattMindSensor", "BattMindSiteSensor", "BattMindPriceHours", "BattMindSwitch"} <= set(WITH_ATTRIBUTES)
    assert len(WITH_ATTRIBUTES) >= 8


@pytest.mark.parametrize("name", sorted(WITH_ATTRIBUTES))
def test_entity_attributes_are_kept_out_of_the_recorder_or_small(name: str) -> None:
    cls = WITH_ATTRIBUTES[name]
    if MATCH_ALL in _effective_unrecorded(cls):
        return
    assert name in SMALL_ATTRIBUTES, (
        f"{name} ({cls.__module__}) has extra state attributes but neither `_unrecorded_attributes = "
        f"frozenset({{MATCH_ALL}})` nor an entry in SMALL_ATTRIBUTES. The recorder drops all attributes of a state "
        f"over 16384 bytes: add MATCH_ALL, or list the class in tests/test_recorder_attributes.py with the reason "
        f"its attributes are small."
    )


def test_the_allowlist_has_no_stale_entries() -> None:
    for name in SMALL_ATTRIBUTES:
        assert name in WITH_ATTRIBUTES, f"SMALL_ATTRIBUTES lists {name}, which has no extra state attributes (renamed or removed?)"
        assert MATCH_ALL not in _effective_unrecorded(WITH_ATTRIBUTES[name]), (
            f"{name} has MATCH_ALL now: remove it from SMALL_ATTRIBUTES"
        )
    for name in PARTLY_UNRECORDED:
        assert name in SMALL_ATTRIBUTES, f"{name} is in PARTLY_UNRECORDED but not in SMALL_ATTRIBUTES"


@pytest.mark.parametrize("name", sorted(PARTLY_UNRECORDED))
def test_the_heavy_attribute_of_a_small_class_is_unrecorded(name: str) -> None:
    assert PARTLY_UNRECORDED[name] in _effective_unrecorded(WITH_ATTRIBUTES[name])


@pytest.mark.parametrize("name", sorted(MATCH_ALL_CLASSES))
def test_match_all_keeps_a_large_state_under_the_recorder_limit(name: str) -> None:
    """The recorder's own code: ~100 KB of attributes shrink to the four kept ones."""
    db_schema = pytest.importorskip("homeassistant.components.recorder.db_schema")
    cls = MATCH_ALL_CLASSES[name]
    attributes = {
        "device_class": "monetary",
        "unit_of_measurement": "kr",
        "friendly_name": "BattMind test",
        "state_class": "measurement",
        "plan": [{"hour": hour, "note": "x" * 90, "kwh": hour / 7} for hour in range(900)],
    }
    state = State(
        "sensor.bmtest_big",
        "1",
        attributes,
        state_info={"unrecorded_attributes": _effective_unrecorded(cls)},
    )
    assert len(json_bytes(attributes)) > 100_000, "the test data should be about 100 KB"
    event = Event(EVENT_STATE_CHANGED, EventStateChangedData(entity_id=state.entity_id, new_state=state, old_state=None))

    stored = db_schema.StateAttributes.shared_attrs_bytes_from_event(event, None)

    assert len(stored) < 12 * 1024
    assert b"plan" not in stored
    assert b"friendly_name" in stored  # the kept attributes survive; an emptied "{}" would be the recorder's drop
