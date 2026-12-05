"""The JavaScript tests of the bundled dashboard cards (``tests/frontend``), run with Node.

Each ``*_test.js`` loads the integration's cards file in a stubbed DOM (no browser) and prints its checks. A test fails
on a non-zero exit code or on a failure marker in its output. The scripts are the same in BattMind and Cable Juice
Planner; a script that checks only one integration's own parts skips itself for the other.

Node is on the GitHub runners. Elsewhere set ``CARDS_JS_RUNTIME`` to a Node executable, or to an Electron one (such as
VS Code's ``Code.exe``, run as Node); without one the tests are skipped with a reason.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

FRONTEND = Path(__file__).resolve().parent / "frontend"
CARDS = sorted((Path(__file__).resolve().parents[1] / "custom_components").glob("*/frontend/*-cards.js"))
SCRIPTS = sorted(p.name for p in FRONTEND.glob("*_test.js"))
# a script reports a failed check with one of these words (each script's own summary line)
FAILED = re.compile(
    r"FAIL|PROBLEMS|STILL ON|UNKNOWN DEMO CARD|REMOVED EFFECT BACK|NaN/undefined: [1-9]|without the analysis flag: [1-9]"
    r"|redraw differs: [1-9]|LEAK|THROW|Error:"
)


def _runtime() -> tuple[str, dict[str, str]] | None:
    """Node, else the executable in CARDS_JS_RUNTIME (Electron runs as Node with ELECTRON_RUN_AS_NODE)."""
    env = dict(os.environ)
    if node := shutil.which("node"):
        return node, env
    if (other := os.environ.get("CARDS_JS_RUNTIME")) and Path(other).is_file():
        env["ELECTRON_RUN_AS_NODE"] = "1"
        return other, env
    return None


RUNTIME = _runtime()


def test_the_cards_file_and_the_scripts_are_there() -> None:
    assert len(CARDS) == 1, CARDS
    assert SCRIPTS, "no JavaScript tests in tests/frontend"
    assert (FRONTEND / "cards.json").is_file()


@pytest.mark.skipif(RUNTIME is None, reason="Node is not installed (or set CARDS_JS_RUNTIME)")
@pytest.mark.parametrize("script", SCRIPTS)
def test_the_cards_pass_the_javascript_test(script: str) -> None:
    runtime, env = RUNTIME
    result = subprocess.run(
        [runtime, str(FRONTEND / script), str(CARDS[0]), str(FRONTEND / "cards.json")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, cwd=FRONTEND, env=env,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output[-4000:]
    assert not FAILED.search(output), output[-4000:]
