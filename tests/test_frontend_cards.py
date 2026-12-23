"""The bundled dashboard cards: served by the integration, loaded on every page once, and the card file itself.

The card file is JavaScript, so its checks are text checks: the general regions, the element names and the in-card text
tables (every language, the same keys). The card suite (rendering) is a JavaScript test folder of the repository, run
with Node; it is added in a later phase.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.components import frontend
from homeassistant.components.http import HomeAssistantHTTP
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.battmind.coordinator import BattMindCoordinator
from custom_components.battmind.management import frontend as cards
from custom_components.battmind.management.frontend import CARDS_PATH, async_load_cards, async_unload_cards

from .conftest import async_join_workers, async_unload_and_join, set_source_states

# read before any test monkeypatches CARDS_FILE
REAL_CARDS_FILE = cards.CARDS_FILE
JS = REAL_CARDS_FILE.read_text(encoding="utf-8")


def _cards_urls(hass: HomeAssistant) -> list[str]:
    return sorted(url for url in hass.data[frontend.DATA_EXTRA_MODULE_URL].urls if url.startswith(CARDS_PATH))


@pytest.fixture
async def http_hass(hass: HomeAssistant) -> HomeAssistant:
    """Home Assistant with a web server and the frontend, the two things the cards need."""
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "frontend", {})
    return hass


async def test_two_entries_share_one_url(http_hass: HomeAssistant) -> None:
    await async_load_cards(http_hass, "first")
    await async_load_cards(http_hass, "second")
    urls = _cards_urls(http_hass)
    assert len(urls) == 1
    assert urls[0].startswith(f"{CARDS_PATH}?v=")

    async_unload_cards(http_hass, "first")
    assert _cards_urls(http_hass) == urls  # the second entry still needs the cards

    async_unload_cards(http_hass, "second")
    assert _cards_urls(http_hass) == []


async def test_load_after_unload_adds_url_without_registering_static_path_again(
    http_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    register = AsyncMock(wraps=http_hass.http.async_register_static_paths)
    monkeypatch.setattr(http_hass.http, "async_register_static_paths", register)

    await async_load_cards(http_hass, "first")
    async_unload_cards(http_hass, "first")
    assert _cards_urls(http_hass) == []

    await async_load_cards(http_hass, "first")
    assert len(_cards_urls(http_hass)) == 1
    assert register.await_count == 1  # static paths cannot be removed: registered once per process


async def test_file_is_served(http_hass: HomeAssistant, hass_client_no_auth) -> None:
    await async_load_cards(http_hass, "first")
    client = await hass_client_no_auth()

    response = await client.get(CARDS_PATH)

    assert response.status == 200
    body = await response.read()
    assert body == REAL_CARDS_FILE.read_bytes()
    assert b"customElements.define" in body


async def test_url_hash_follows_the_file_content(
    http_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    card_file = tmp_path / "battmind-cards.js"
    card_file.write_bytes(b"one")
    monkeypatch.setattr(cards, "CARDS_FILE", card_file)

    await async_load_cards(http_hass, "first")
    first_url = _cards_urls(http_hass)[0]
    assert first_url == f"{CARDS_PATH}?v={hashlib.sha256(b'one').hexdigest()[:12]}"
    async_unload_cards(http_hass, "first")

    card_file.write_bytes(b"two")
    await async_load_cards(http_hass, "first")

    assert _cards_urls(http_hass) == [f"{CARDS_PATH}?v={hashlib.sha256(b'two').hexdigest()[:12]}"]


async def test_no_web_server_is_not_an_error(hass: HomeAssistant) -> None:
    """Without http there is nothing to serve: setup goes on and no URL is added."""
    await async_load_cards(hass, "first")
    assert hass.data["battmind_cards"]["url"] is None
    assert hass.data["battmind_cards"]["entries"] == {"first"}
    async_unload_cards(hass, "first")
    assert hass.data["battmind_cards"]["entries"] == set()


async def test_config_entry_loads_and_unloads_the_cards(hass: HomeAssistant, loaded_entry) -> None:
    assert len(_cards_urls(hass)) == 1
    await async_unload_and_join(hass, loaded_entry)
    assert _cards_urls(hass) == []


async def test_unreadable_file_adds_no_url_and_recovers(
    http_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, tmp_path, caplog
) -> None:
    """A missing card file is logged and does not break setup; the next load, with the file there, adds the URL."""
    card_file = tmp_path / "missing.js"
    monkeypatch.setattr(cards, "CARDS_FILE", card_file)
    register = AsyncMock(wraps=http_hass.http.async_register_static_paths)
    monkeypatch.setattr(http_hass.http, "async_register_static_paths", register)

    await async_load_cards(http_hass, "first")

    assert _cards_urls(http_hass) == []
    assert "Could not read the BattMind dashboard cards" in caplog.text
    card_file.write_bytes(b"ok")
    await async_load_cards(http_hass, "second")
    assert len(_cards_urls(http_hass)) == 1
    assert register.await_count == 1  # the failed read did not make the static path register again


async def test_failed_setup_removes_the_cards(
    hass: HomeAssistant, mock_entry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later setup step fails after the cards were loaded: no cards URL remains (the on_unload callback runs)."""
    added: list[str] = []
    add = frontend.add_extra_js_url

    def record(hass_: HomeAssistant, url: str, es5: bool = False) -> None:
        added.append(url)
        add(hass_, url, es5)

    monkeypatch.setattr(frontend, "add_extra_js_url", record)

    def fail(self) -> None:
        raise RuntimeError("the test makes the last setup step fail")

    monkeypatch.setattr(BattMindCoordinator, "async_start", fail)
    set_source_states(hass)
    mock_entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(added) == 1  # the cards were loaded before the failure
    assert _cards_urls(hass) == []
    assert hass.data["battmind_cards"]["entries"] == set()
    await async_join_workers(hass, mock_entry.runtime_data)


async def test_concurrent_loads_add_one_url_and_register_once(
    http_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    register = AsyncMock(wraps=http_hass.http.async_register_static_paths)
    monkeypatch.setattr(http_hass.http, "async_register_static_paths", register)

    await asyncio.gather(async_load_cards(http_hass, "first"), async_load_cards(http_hass, "second"))

    assert len(_cards_urls(http_hass)) == 1
    assert register.await_count == 1


async def test_failing_registration_adds_no_url_and_logs(
    http_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """A static path that cannot be registered is logged; loading does not raise, so the entry's setup goes on."""
    monkeypatch.setattr(
        http_hass.http, "async_register_static_paths", AsyncMock(side_effect=RuntimeError("no static paths"))
    )

    await async_load_cards(http_hass, "first")

    assert _cards_urls(http_hass) == []
    assert "Could not serve the BattMind dashboard cards" in caplog.text
    assert http_hass.data["battmind_cards"]["entries"] == {"first"}


async def test_unload_during_the_file_read_leaves_no_url(
    http_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last entry unloads while the card file is being hashed: the URL is not added afterwards."""
    real_job = http_hass.async_add_executor_job

    async def unload_while_reading(func, *args):
        async_unload_cards(http_hass, "first")
        return await real_job(func, *args)

    monkeypatch.setattr(http_hass, "async_add_executor_job", unload_while_reading)

    await async_load_cards(http_hass, "first")

    assert _cards_urls(http_hass) == []
    assert http_hass.data["battmind_cards"]["entries"] == set()


async def test_failing_config_entry_setup_still_succeeds_without_cards(
    hass: HomeAssistant, mock_entry, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """The cards cannot be registered: the BattMind entry still sets up, without the cards URL."""
    original = HomeAssistantHTTP.async_register_static_paths

    async def refuse_cards_only(self, configs, *args, **kwargs):
        if any(config.url_path == CARDS_PATH for config in configs):
            raise RuntimeError("the test refuses the cards path")
        return await original(self, configs, *args, **kwargs)

    monkeypatch.setattr(HomeAssistantHTTP, "async_register_static_paths", refuse_cards_only)
    set_source_states(hass)
    mock_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _cards_urls(hass) == []
    assert "Could not serve the BattMind dashboard cards" in caplog.text
    await async_unload_and_join(hass, mock_entry)


# ---- the card file ----

GENERAL_RE = re.compile(r"/\* ---- general ---- \*/(.*?)/\* ---- end general ---- \*/", re.S)
INTEGRATION_RE = re.compile(r"/\* ---- integration ---- \*/(.*?)/\* ---- end integration ---- \*/", re.S)
# names of other integrations or their sensors: none may appear in the general regions (the Tesla product name
# "powerwall" is allowed; only the BattMind action name is not)
FORBIDDEN_IN_GENERAL = re.compile(
    r"battmind|cjp|Cable Juice|charge_timestamps|battery_level_flow|battery_forecast|charging_watts|charge_plan"
    r"|distance_forecast|powerwall_action|charger_action",
    re.I,
)
LANGUAGES = ("da", "en", "de", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
# the in-card text tables: top-level constants in the general region, and the SPEC.txt tables that extend three of them
TEXT_TABLES = ("TXT", "LTXT", "STATUS_TXT", "INSIGHT_TXT", "ZOOM_W", "SOLAR_TXT", "AVG_TXT", "SPOT_TXT", "DEBUG_OFF_TXT")
SPEC_TEXT_TABLES = ("LTXT", "STATUS_TXT", "INSIGHT_TXT")


def _value_end(text: str, start: int) -> int:
    """Index just after the JavaScript value (object, array or string) that starts at <start>.

    Brackets inside quoted strings are skipped, so placeholders such as {n} do not count. The sources use no
    template expressions inside these tables.
    """
    depth = 0
    quote = None
    i = start
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
                if depth == 0:
                    return i + 1
        elif ch in "'\"`":
            quote = ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("unterminated value in the card file")


def _language_values(body: str) -> dict[str, str]:
    """The source of the value of each language key (da, en, de, pl, uk, en-GB) in a table body."""
    lang_key = re.compile(r"(?<![\w-])(en-GB|da|en|de|pl|uk|nl|sv|nb|fr|fi|es|it)\s*:\s*(?=[{\['\"`])")
    values: dict[str, str] = {}
    pos = 0
    while match := lang_key.search(body, pos):
        end = _value_end(body, match.end())
        values[match.group(1)] = body[match.end() : end]
        pos = end
    return values


def _top_level_keys(value: str) -> frozenset[str]:
    """Keys of an object literal at its top level, whatever kind of value each one has (text, number, array, object)."""
    flat: list[str] = []
    depth = 0
    quote = None
    i = 0
    while i < len(value):
        ch = value[i]
        if quote is not None:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
            if depth == 1:
                flat.append("S")  # a string value, kept as one token
        elif ch in "{[":
            if depth == 1:
                flat.append(ch)
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 1:
                flat.append(ch)
        elif depth == 1:
            flat.append(ch)
        i += 1
    return frozenset(re.findall(r"(?:^|[{,])\s*(\w+)\s*:", "".join(flat)))


def _shape(value: str) -> tuple[str, Any]:
    """Kind of a value and its size: the keys of an object, the number of strings in an array, None for a string."""
    if value.startswith("{"):
        return "object", _top_level_keys(value)
    if value.startswith("["):
        return "array", len(re.findall(r"'[^']*'|\"[^\"]*\"|`[^`]*`", value))
    return "string", None


def _text_sources(name: str) -> dict[str, list[str]]:
    """Language -> the source texts of its value: the general table's, then the SPEC.txt table's for the extended ones."""
    top = re.search(rf"^const {name} = (?=\{{)", JS, re.M)
    assert top, f"const {name} is missing"
    sources = {lang: [value] for lang, value in _language_values(JS[top.end() : _value_end(JS, top.end())]).items()}
    if name in SPEC_TEXT_TABLES:
        nested = re.search(rf"^    {name}: (?=\{{)", JS, re.M)
        assert nested, f"SPEC.txt.{name} is missing"
        for lang, value in _language_values(JS[nested.end() : _value_end(JS, nested.end())]).items():
            sources.setdefault(lang, []).append(value)
    return sources


def _text_table(name: str) -> dict[str, tuple[str, Any]]:
    """Language -> (kind, size): the keys of an object (all parts merged), the entries of an array, None for a string."""
    table: dict[str, tuple[str, Any]] = {}
    for lang, parts in _text_sources(name).items():
        shapes = [_shape(part) for part in parts]
        kinds = {kind for kind, _ in shapes}
        assert len(kinds) == 1, f"{name}.{lang}: parts of different kinds {kinds}"
        if kinds == {"object"}:
            table[lang] = ("object", frozenset().union(*(keys for _, keys in shapes)))
        else:
            assert len(parts) == 1, f"{name}.{lang}: a {kinds} value is in more than one part"
            table[lang] = shapes[0]
    return table


def test_shape_counts_every_key_whatever_its_value() -> None:
    kind, keys = _shape("{ a: 1, b: 'x', c: [1, 2], d: { e: 'y' }, f: `t`, g: -1, h: true }")
    assert kind == "object"
    assert keys == frozenset({"a", "b", "c", "d", "f", "g", "h"})  # e is nested, not a key of this object


def test_card_file_has_the_marked_regions() -> None:
    general = GENERAL_RE.findall(JS)
    integration = INTEGRATION_RE.findall(JS)
    assert len(general) == 2
    assert len(integration) == 1
    # general, integration, general: the integration's own parts sit between the two general regions
    first_end = JS.index("/* ---- end general ---- */")
    assert first_end < JS.index("/* ---- integration ---- */") < JS.index("/* ---- end integration ---- */")
    assert JS.index("/* ---- end integration ---- */") < JS.rindex("/* ---- general ---- */")


def test_the_general_regions_name_no_integration() -> None:
    for block in GENERAL_RE.findall(JS):
        match = FORBIDDEN_IN_GENERAL.search(block)
        assert match is None, f"integration-specific name {match.group(0)!r} in a general region"


def test_elements_are_defined_with_the_integration_prefix() -> None:
    general = "".join(GENERAL_RE.findall(JS))
    integration = "".join(INTEGRATION_RE.findall(JS))
    assert "prefix: 'battmind'" in integration
    for suffix in ("chart-card", "template-card", "status-card", "demo-card", "effects-panel"):
        assert f"`${{P}}-{suffix}`" in general, suffix
    assert "`ll-strategy-view-${P}-effects`" in general
    assert "['battmind-calendar-card', EmCalendarCard]" in integration  # the integration's own element
    for card_type in ("battmind-chart-card", "battmind-status-card", "battmind-calendar-card"):
        assert f"type: '{card_type}'" in integration, card_type
    assert "window.customCards" in general
    assert "window[`__${P}Cards`]" in general


@pytest.mark.parametrize("name", TEXT_TABLES)
def test_text_table_has_every_language_with_the_same_keys(name: str) -> None:
    """Objects: the same keys in every language. Arrays: the same number of entries. Strings: only the languages."""
    table = _text_table(name)
    assert sorted(table) == sorted(LANGUAGES), f"{name}: languages"
    kinds = {kind for kind, _ in table.values()}
    assert len(kinds) == 1, f"{name}: mixed value types {kinds}"
    kind = kinds.pop()
    if kind == "string":
        return
    reference = table["en"][1]
    assert reference, f"{name}: no entries parsed for en"
    for lang, (_, size) in table.items():
        assert size == reference, f"{name}: {lang} differs from en: {size!r} vs {reference!r}"


@pytest.mark.parametrize("name", TEXT_TABLES)
def test_placeholders_match_across_languages(name: str) -> None:
    """Each key (or the string) uses the same {placeholders} in every language, so no text shows a raw {x}."""
    by_lang: dict[str, dict[str, list[str]]] = {}
    for lang, parts in _text_sources(name).items():
        found: dict[str, list[str]] = {}
        for part in parts:
            kind, _ = _shape(part)
            if kind == "object":
                for key, text in re.findall(r"(\w+)\s*:\s*'((?:[^'\\]|\\.)*)'", part):
                    found[key] = sorted(set(re.findall(r"\{(\w+)\}", text)))
            elif kind == "string":
                text = re.search(r"'((?:[^'\\]|\\.)*)'", part).group(1)
                found[""] = sorted(set(re.findall(r"\{(\w+)\}", text)))
        by_lang[lang] = found
    keys = set().union(*(set(found) for found in by_lang.values()))
    for key in keys:
        values = {lang: found.get(key) for lang, found in by_lang.items()}
        assert len({repr(v) for v in values.values()}) == 1, f"{name}.{key or '(string)'}: placeholders differ {values}"


def test_a_header_cell_follows_the_alignment_of_its_column() -> None:
    """The header of a right-aligned (---:) or centred (:---:) markdown column stands above its values, not to the left."""
    css = JS.split("const MARKDOWN_CSS = `", 1)[1].split("`;", 1)[0]
    assert "th{text-align:left;" in css
    assert 'th[align=right],th[style*="text-align: right"],th[style*="text-align:right"]{text-align:right}' in css
    assert 'th[align=center],th[style*="text-align: center"],th[style*="text-align:center"]{text-align:center}' in css
    assert css.index("th{text-align:left;") < css.index("th[align=right]")


def test_a_chart_with_its_own_x_labels_gets_no_kpi_tiles() -> None:
    """The weekday charts put weekday names on stand-in dates: tiles would name those dates ("Mon 7/12" for a Saturday)."""
    condition = next(line for line in JS.splitlines() if "fxk('kpitiles')" in line)
    assert "!this._hasXf" in condition
