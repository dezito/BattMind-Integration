"""What the user sees and sets of a flexible load that waits for room under the main fuse: the form and its checks, the row on
the dashboard and what its Read more says, the line in the battery's overview, and the texts in every language."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.template import Template

from custom_components.battmind.const import DOMAIN, FLEXIBLE_DEFAULTS, LANGUAGES, SITE_DEFAULTS
from custom_components.battmind.management.dashboard_build import FlexibleView, flexible_views
from custom_components.battmind.utils.flexible_fuse import FUSE_REASONS, FUSE_STATUSES
from custom_components.battmind.utils.flexible_options import flexible_errors, flexible_fuse, flexible_fuse_phases, flexible_options
from custom_components.battmind.utils.flexible_overview import render_section, summary_from_states
from custom_components.battmind.utils.formatting import load_texts
from custom_components.battmind.utils.grid_limit import BATTERY_PHASES

from .conftest import form_defaults
from .test_flexible_dashboard import RUN, RUN_NOW, _battery as _shown_battery, _card_text, _content, _flexible_load, _render
from .test_flexible_entry import _battery, _flexible, component  # noqa: F401 (component: the form tests' own set-up)
from .test_flexible_overview import TODAY, _local, _row, _state, _translator
from pytest_homeassistant.common import MockConfigEntry

ROOT = Path(__file__).parents[1] / "custom_components" / "battmind"
KEYS = ("fuse_limit", "fuse_phases", "fuse_pause")
VIEW = [FlexibleView("Pool", RUN, True, True)]


# --------------------------------------------------------------------------- #
# The form
# --------------------------------------------------------------------------- #


def _main_fuse(hass: HomeAssistant, **options) -> MockConfigEntry:
    sensors = {f"phase_l{i}_entity_id": f"sensor.site_l{i}" for i in (1, 2, 3)}
    entry = MockConfigEntry(domain=DOMAIN, title="BattMind – main fuse", data={"site": True}, options={**SITE_DEFAULTS, **sensors, **options})
    entry.add_to_hass(hass)
    return entry


async def _submit(hass: HomeAssistant, entry: MockConfigEntry, **changes):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), **changes})
    await hass.async_block_till_done()
    return result


async def test_a_load_from_before_the_option_shows_it_off_and_saving_it_stores_nothing_new(hass: HomeAssistant) -> None:
    entry = _flexible(hass, _battery(hass), power_kw=1.5)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    values = form_defaults(result)
    assert values["fuse_limit"] is False and values["fuse_pause"] is True and "fuse_phases" not in values
    assert (await _submit(hass, entry))["type"] is FlowResultType.CREATE_ENTRY
    assert not set(KEYS) & set(entry.options)


async def test_the_option_needs_the_power_and_the_phases_and_the_form_says_so(hass: HomeAssistant) -> None:
    entry = _flexible(hass, _battery(hass))
    result = await _submit(hass, entry, fuse_limit=True)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"power_kw": "fuse_power_required", "fuse_phases": "fuse_phases_required"}
    assert form_defaults(result)["fuse_limit"] is True  # what was chosen is still there
    result = await _submit(hass, entry, fuse_limit=True, fuse_phases="l2", power_kw=1.5)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["fuse_limit"] is True and entry.options["fuse_phases"] == "l2"
    assert "fuse_pause" not in entry.options  # may be paused: the default is not stored
    result = await _submit(hass, entry, fuse_pause=False)
    assert result["type"] is FlowResultType.CREATE_ENTRY and entry.options["fuse_pause"] is False


async def test_a_failed_page_does_not_bring_the_saved_choices_back(hass: HomeAssistant) -> None:
    entry = _flexible(hass, _battery(hass), power_kw=1.5, fuse_limit=True, fuse_phases="l1", fuse_pause=False)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    values = {**form_defaults(result), "fuse_limit": False, "fuse_pause": True}
    values.pop("fuse_phases")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**values, "window_start": "22:00", "window_end": "02:00", "hours": 5})
    assert result["errors"] == {"hours": "window_too_short"}
    shown = form_defaults(result)
    assert shown["fuse_limit"] is False and shown["fuse_pause"] is True and "fuse_phases" not in shown


@pytest.mark.parametrize(("site", "refused"), [
    ({"fuse_l1": 16, "fuse_l2": 25, "fuse_l3": 25, "margin": 2}, True),  # 3 kW is 13 A, 15.6 A to start: more than 14 A
    ({"fuse_l1": 25, "fuse_l2": 16, "fuse_l3": 16, "margin": 2}, False),  # only its own phase counts
    ({"fuse_l1": 16, "margin": 2, "fuse_protection": False}, False),
    (None, False),
])
async def test_a_load_that_could_never_start_is_refused(hass: HomeAssistant, site, refused) -> None:
    entry = _flexible(hass, _battery(hass))
    if site is not None:
        assert set(site) <= set(SITE_DEFAULTS)
        _main_fuse(hass, **site)
    result = await _submit(hass, entry, fuse_limit=True, fuse_phases="l1", power_kw=3.0)
    if refused:
        assert result["type"] is FlowResultType.FORM and result["errors"] == {"fuse_limit": "fuse_too_small"}
    else:
        assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize("value", [None, "", 0, 1, "true", "on", [], "yes"])
def test_only_a_real_yes_turns_the_option_on(value) -> None:
    assert flexible_fuse({"fuse_limit": value}) is False
    assert "fuse_limit" not in flexible_options({"name": "Pool", "fuse_limit": value})


@pytest.mark.parametrize("value", [None, "", "l4", 1, ["l1"], {"l1": 1}])
def test_phases_that_make_no_sense_are_no_phases(value) -> None:
    assert flexible_fuse_phases({"fuse_phases": value}) is None
    assert flexible_errors({**FLEXIBLE_DEFAULTS, "name": "Pool", "fuse_limit": True, "power_kw": 1.0, "fuse_phases": value})["fuse_phases"] == "fuse_phases_required"
    assert flexible_fuse_phases({}) is None and all(flexible_fuse_phases({"fuse_phases": key}) == phases for key, phases in BATTERY_PHASES.items())


# --------------------------------------------------------------------------- #
# The dashboard
# --------------------------------------------------------------------------- #


async def test_only_a_load_that_waits_for_room_has_the_row(hass: HomeAssistant) -> None:
    label = f"**{load_texts('en')['dashboard.flex_label_fuse']}:**"
    assert label in _card_text(_content(flexible=VIEW))
    without = _content(flexible=[FlexibleView("Pool", RUN, True)])
    assert label not in _card_text(without) and "fuse_status" not in without
    battery = _shown_battery(hass, "home")
    load = _flexible_load(hass, battery, "pool", power_kw=1.5)
    assert [view.fuse for view in flexible_views(hass, battery.entry_id)] == [False]
    hass.config_entries.async_update_entry(load, options={**load.options, "fuse_limit": True, "fuse_phases": "l1"})
    assert [view.fuse for view in flexible_views(hass, battery.entry_id)] == [True]


@pytest.mark.parametrize(("attributes", "expected"), [
    ({"fuse_status": "running", "fuse_reason": None, "fuse_held_hours": 0.0, "fuse_late": False}, "Runs"),
    (
        {"fuse_status": "waiting", "fuse_reason": "no_room", "fuse_held_hours": 1.52, "fuse_late": True},
        "Waits (too little room on its phases, or not yet for a minute) · 1.5 hours kept off in this window"
        " · cannot finish before the window ends because of the main fuse",
    ),
    (
        {"fuse_status": "paused", "fuse_reason": "overload", "fuse_retry_at": "2026-12-19T13:30:00+00:00", "fuse_held_hours": 0.02, "fuse_late": False},
        "Paused (the main fuse was overloaded) · can start again at the earliest at 14:30",
    ),
    (
        {"fuse_status": "inactive", "fuse_reason": "protection_off", "fuse_missed_hours": 1.25},
        "Not active (the protection of the main fuse is off) · 1.25 hours missing in the last window because of the main fuse",
    ),
    ({"fuse_status": "new_one", "fuse_reason": "new_why"}, "new_one (new_why)"),  # an unknown code is shown as it is
    ({}, "–"),
])
async def test_the_row_says_what_the_main_fuse_does(hass: HomeAssistant, attributes, expected) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    hass.states.async_set(RUN_NOW, "off", attributes)
    assert _render(hass, _content(flexible=VIEW)).splitlines()[-1] == f"- **Main fuse:** {expected}"


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_no_measurement_names_the_cars_too(language: str) -> None:
    assert "Cable Juice Planner" in load_texts(language)["dashboard.flex_fuse_reason_no_measurement"]


@pytest.mark.parametrize("language", list(LANGUAGES))
async def test_the_row_renders_every_word_in_every_language(hass: HomeAssistant, language: str) -> None:
    texts = load_texts(language)
    content = _content(language, VIEW)
    row = next(line for line in _card_text(content, language).splitlines() if "fuse_status" in line)
    template = Template(row, hass)
    for i in range(max(len(FUSE_STATUSES), len(FUSE_REASONS))):
        status, reason = FUSE_STATUSES[i % len(FUSE_STATUSES)], FUSE_REASONS[i % len(FUSE_REASONS)]
        hass.states.async_set(RUN_NOW, "off", {
            "fuse_status": status, "fuse_reason": reason, "fuse_held_hours": 2.0, "fuse_retry_at": "2026-12-19T13:30:00+00:00", "fuse_late": True,
            "fuse_missed_hours": 1.0,
        })
        text = template.async_render()
        words = (f"status_{status}", f"reason_{reason}", "held", "retry", "late", "missed")
        assert all(texts[f"dashboard.flex_fuse_{word}"] in text for word in words)
    # what the Read more below the card names is what the card shows
    assert f"**{texts['dashboard.flex_label_fuse']}**" in texts["dashboard.help_flexible"]
    assert f"*{texts['dashboard.flex_fuse_status_inactive']}*" in texts["dashboard.help_flexible"]


# --------------------------------------------------------------------------- #
# The overview
# --------------------------------------------------------------------------- #


def _overview(state: str, language: str = "en", **attributes) -> str:
    now = _local(2026, 12, 19, 10, 30)
    run = _state(state, status="planned", reason="need_covered", runs=[["2026-12-19T10:00:00+01:00", "2026-12-19T12:00:00+01:00"]], **attributes)
    following = _state("2026-12-19T15:00:00+01:00", next_end="2026-12-19T16:00:00+01:00")
    return _row(render_section([summary_from_states("Pool", run, following, now)], _translator(language), TODAY))


async def test_the_overview_says_that_a_load_waits_or_is_paused_and_that_it_will_be_late(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    following = "2026-12-19 15:00–16:00"
    assert _overview("off") == f"- **Pool**: {following}"
    assert _overview("off", fuse_status="ready", fuse_late=False) == f"- **Pool**: {following}"
    assert _overview("off", fuse_status="waiting", fuse_late=False) == f"- **Pool**: Waits for room under the main fuse · {following}"
    late = " · cannot finish before the window ends because of the main fuse"
    assert _overview("off", fuse_status="paused", fuse_late=True) == f"- **Pool**: Paused by the main fuse · {following}{late}"
    assert _overview("on", fuse_status="running", fuse_late=True).endswith(f"{following}{late}")


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_overview_has_its_words_in_every_language(language: str) -> None:
    texts = json.loads((ROOT / "texts" / f"{language}.json").read_text(encoding="utf-8"))["ui"]["flexible_overview"]
    for status in ("waiting", "paused"):
        assert texts[f"fuse_{status}"] in _overview("off", language, fuse_status=status)


# --------------------------------------------------------------------------- #
# The texts
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_texts_are_in_the_language_itself(language: str) -> None:
    """load_texts falls back to English, so the file itself is read."""
    def dashboard(code: str) -> dict[str, str]:
        return json.loads((ROOT / "texts" / f"{code}.json").read_text(encoding="utf-8"))["dashboard"]

    texts, english = dashboard(language), dashboard("en")
    keys = {key for key in english if key.startswith("flex_fuse_")} | {"flex_label_fuse"}
    assert {key.removeprefix("flex_fuse_status_") for key in keys if "_status_" in key} == set(FUSE_STATUSES)
    assert {key.removeprefix("flex_fuse_reason_") for key in keys if "_reason_" in key} == set(FUSE_REASONS)
    for key in keys:
        assert texts[key] and not set(texts[key]) & set("'\"{"), (language, key)  # they stand in Jinja strings
        assert language == "en" or texts[key] != english[key], (language, key)


@pytest.mark.parametrize("language", list(LANGUAGES))
def test_the_form_texts_are_on_both_pages_and_say_what_no_pause_means(language: str) -> None:
    translations = json.loads((ROOT / "translations" / f"{language}.json").read_text(encoding="utf-8"))
    pages = [translations[part]["step"]["flexible_load"] for part in ("config", "options")]
    assert all(pages[0][part][key] == pages[1][part][key] and pages[0][part][key] for part in ("data", "data_description") for key in KEYS)
    for part in ("config", "options"):
        assert all(translations[part]["error"][error] for error in ("fuse_power_required", "fuse_phases_required", "fuse_too_small"))
    assert "10" in pages[0]["data_description"]["fuse_pause"]  # the shortest pause, in minutes
    # the user's automation has to turn the device off too: said in the form and in the Read more, after the pause itself
    run_now = translations["entity"]["binary_sensor"]["flexible_run_now"]["name"]
    texts = json.loads((ROOT / "texts" / f"{language}.json").read_text(encoding="utf-8"))["dashboard"]  # (a line for each point, as written)
    fuse_line = next(line for line in texts["help_flexible"].splitlines() if f"**{texts['flex_label_fuse']}**" in line)
    assert pages[0]["data_description"]["fuse_pause"].count(run_now) == 2 and run_now in fuse_line
    # a restart can interrupt a load that may not be paused: a running sensor avoids it
    running = pages[0]["data"]["running_entity_id"].split(" (")[0].lower()
    assert running in pages[0]["data_description"]["fuse_pause"].lower() and running in fuse_line.lower()
    if language == "en":
        assert "is not stopped by an overload" in pages[0]["data_description"]["fuse_pause"]
