# Test environment

For contributors and coding agents. Linked from `AGENTS.md`, which keeps the
test rules and the main commands.

## Devcontainer

`../.devcontainer/devcontainer.json` opens the workspace folder (both
integration repos and `ha-dev`) in a container with Home Assistant installed.
Inside it, run `python -m pytest` from the repository root; it is Linux, so no
shims are needed. The dev HA runs on `http://localhost:8123`; after a code
change run `bash ha-dev/devcontainer/restart.sh`, and
`bash ha-dev/devcontainer/restart.sh reset` wipes the state and seeds again.
Seeding creates a BattMind entry wired to the simulator entities.

The seed data and simulator entities are in `../ha-dev/devcontainer/seed.py`
(`SIM_ENTITIES`/`SEEDS`), the simulator in
`../ha-dev/config/packages/simulator.yaml`, synthetic history and backups in
`../ha-dev/devcontainer/history.py`, and HA config in
`../ha-dev/devcontainer/configuration.yaml`. Test the PyScript import with
`../ha-dev/dev.ps1 import-legacy` before adding the integration.

## Outside the devcontainer, on Windows

Run the suite with `../ha-dev/run_tests_windows.ps1 battmind
[pytest args]`. The first run installs Python 3.14 and the test requirements
in `%LOCALAPPDATA%\ha-dev-tests\venv`; the shims in `../ha-dev/windows`
(fcntl, resource, a pytest plugin that disables the socket guard and linecache's
file-staleness check) must be on `PYTHONPATH` when calling that venv directly.
The runner executes the suite in parallel with pytest-xdist and picks the number
of workers from what it is asked for, since starting them costs seconds: single
tests (`file::test`) run in one process, one file gets 4 workers, up to 5 files 8,
everything else 16 (never more than the logical processors; `HA_TEST_WORKERS`
overrides it). Pass `'-n' '0'` (quoted, otherwise PowerShell reads it as a script
parameter) to debug in one process with `-x`, `-s` or `--pdb`; it is also the
fastest for one small file, but much slower for a large one. The tests run from a
copy on the local disk (`%LOCALAPPDATA%\ha-dev-tests\src`), which is faster than
the network share: tracebacks show the copy's paths, edit the files here, and set
`HA_TEST_IN_PLACE=1` to run them where they are (breakpoints). Tests must not
depend on the run being slow: wait for real conditions or real time, not a fixed
number of `sleep(0)` yields. Nor may they really wait: at a start with a missing
or unavailable entity the integration waits 2 minutes, which the autouse fixture
`no_startup_waits` in `tests/conftest.py` sets to 0 seconds (a test of the wait
itself sets the real value back). `--durations=25` shows the slowest tests.
The system Python 3.11 lacks
HA/astral. Do not create the venv on a network drive; it installs extremely
slowly. The Docker run `../ha-dev/dev.ps1 test battmind [pytest args]` is the
reference. The dev HA runs locally in Docker Desktop, not on a remote server;
see `../ha-dev/README.md` (`ha-dev/dev.ps1 up|restart|reset|test`).
`tests/conftest.py` has `async_advance()` for timers.

The test configuration is in `pytest.ini`; test dependencies are pinned in
`requirements_test.txt`. They always target the newest released Home Assistant
Core (`pytest-homeassistant==<Core version>`, Python 3.14), as noted in that file
and in `AGENTS.md`.

If test dependencies are not installed, install the repository's declared
test requirements in the active environment:

```bash
python -m pip install -r requirements_test.txt
```

## JavaScript tests of the dashboard cards

`tests/frontend/` holds the JavaScript tests of the bundled cards (`custom_components/<domain>/frontend/<prefix>-cards.js`);
the folder is the same in BattMind and Cable Juice Planner. `tests/test_frontend_js.py` runs every `*_test.js` with Node
(on the GitHub runner Node is installed). Without Node the tests are skipped; set `CARDS_JS_RUNTIME` to a Node executable,
or to an Electron one such as VS Code's `Code.exe` (run as Node), to run them anyway. `tests/frontend/run_tests.ps1` runs
the same scripts on Windows and prints their output (`-ShowOutput`, or a test name to run only that one).
`tests/test_frontend_shared.py` compares the shared regions of the cards file, `tests/frontend/` and
`docs/development/dashboard-cards.md` with the sibling repository when it is checked out next to this one.

## GitHub Actions

`.github/workflows/tests.yml` runs the whole suite on every push and pull request on a Linux runner with
Python 3.14: it installs `requirements_test.txt` and runs `python -m pytest -q -n auto`, so it uses the same pinned
dependencies and `pytest.ini` as a local run. The README's *Tests* badge shows the result for `main`.
A second job in the same workflow, `ruff`, checks for errors only (`F` and `E9`, a pinned Ruff version, with
`--target-version py314`: the Python of the oldest supported Home Assistant), so it also shows on the *Tests* badge.
Run the command from the workflow locally with that version. Fix findings by hand: an import that looks unused
can be one the package passes on.
`requirements_test.txt` pins the same Ruff version, so the shared Windows venv has it. Change it together with the
`ruff` job and with both in Cable Juice Planner: the two requirements files are installed into that one venv.
The `pytest` job also measures the statement coverage of `custom_components` (`pytest-cov`, pinned in
`requirements_test.txt`) and fails under `--cov-fail-under` (94 %; 95 % when it was set). Lower it only as a
decision, never to get a change through; raise it when the coverage has grown. Local runs do not measure it; add
`--cov=custom_components --cov-report=term:skip-covered` to a full run to see it.
`.github/workflows/newest-ha.yml` runs the suite of `develop` once a week (Monday morning, and by hand) against the
newest released Home Assistant instead of the pins, with the frontend version that release pins, and warns when
the pins lag. A failure there is a reason to bump the pins and fix, not a broken `develop`. Scheduled workflows run
from the default branch, so it starts once it is on `main`.
`.github/workflows/validate.yml` (hassfest and HACS validation) is separate and has its own *Validate* badge.
If a test passes locally but fails there, first compare the Python and Home Assistant versions in
`requirements_test.txt` with the ones the workflow installs.
