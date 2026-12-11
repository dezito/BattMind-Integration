"""The parts BattMind and Cable Juice Planner share must stay the same in both repositories.

The cards file's ``/* ---- shared ---- */`` regions (and the header above them), the JavaScript tests in
``tests/frontend`` and ``docs/development/dashboard-cards.md`` are copied between the two repositories: a general change
is made in both (see AGENTS.md, "Dashboard cards"). When the sibling repository is checked out next to this one, these
tests compare them; without it (as on the GitHub runners) they are skipped. Line endings are not compared: a checkout
(e.g. a git worktree with core.autocrlf) may give the same file CRLF in one repository and LF in the other.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
OWN = sorted((ROOT / "custom_components").glob("*/frontend/*-cards.js"))
SHARED = re.compile(r"/\* ---- shared ---- \*/\n(.*?)/\* ---- end shared ---- \*/", re.S)


def _prefix(cards: Path) -> str:
    return cards.name.removesuffix("-cards.js")


def _siblings() -> list[Path]:
    """The cards file of every other integration checked out next to this repository (a different prefix)."""
    if len(OWN) != 1:
        return []
    found = []
    for path in sorted(ROOT.parent.glob("*/custom_components/*/frontend/*-cards.js")):
        if path.resolve().is_relative_to(ROOT) or _prefix(path) == _prefix(OWN[0]):
            continue
        found.append(path)
    return found


SIBLINGS = _siblings()


def _shared(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return [text[: text.index("/* ---- shared ---- */")], *SHARED.findall(text)]


def _content(path: Path) -> bytes:
    """The file's bytes with CRLF line endings read as LF: only the line endings of a checkout may differ."""
    return path.read_bytes().replace(b"\r\n", b"\n")


def _repo(cards: Path) -> Path:
    return cards.parents[3]


def test_the_cards_file_has_its_regions() -> None:
    assert len(OWN) == 1
    text = OWN[0].read_text(encoding="utf-8")
    assert len(SHARED.findall(text)) == 2
    assert text.count("/* ---- integration ---- */") == 1


@pytest.mark.skipif(not SIBLINGS, reason="the sibling repository is not checked out next to this one")
@pytest.mark.parametrize("sibling", SIBLINGS, ids=lambda p: _repo(p).name)
def test_the_shared_regions_equal_the_siblings(sibling: Path) -> None:
    assert _shared(OWN[0]) == _shared(sibling)


@pytest.mark.skipif(not SIBLINGS, reason="the sibling repository is not checked out next to this one")
@pytest.mark.parametrize("sibling", SIBLINGS, ids=lambda p: _repo(p).name)
def test_the_javascript_tests_and_the_plan_equal_the_siblings(sibling: Path) -> None:
    other = _repo(sibling)
    own_tests = {p.name: _content(p) for p in (ROOT / "tests" / "frontend").iterdir() if p.is_file()}
    other_tests = {p.name: _content(p) for p in (other / "tests" / "frontend").iterdir() if p.is_file()}
    assert own_tests.keys() == other_tests.keys()
    assert [name for name in own_tests if own_tests[name] != other_tests[name]] == []
    plan = Path("docs") / "development" / "dashboard-cards.md"
    assert _content(ROOT / plan) == _content(other / plan)
