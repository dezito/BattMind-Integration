# JavaScript tests of the dashboard cards

The same folder is in BattMind and Cable Juice Planner (`tests/test_frontend_shared.py` compares them when both are
checked out). Each `*_test.js` loads the integration's cards file (`custom_components/<domain>/frontend/<prefix>-cards.js`) in a stubbed DOM (no browser) and checks what the cards render. The tests get the card file and `cards.json` as arguments: `node <test> <card file> <cards.json>`. `html_text.js` is the one shared helper: `htmlText()` turns rendered HTML into text for a test's output, removing tags until none is left (a single pass is flagged by CodeQL as incomplete sanitization).

`cards.json` is a fixture: the apexcharts-card configs of both integrations' dashboard templates from before the port (`@@…@@` text keys unresolved), so the chart card is tested against every config shape the dashboards used. `config-template-card` wrappers are kept as `wrapper` so their variables can be evaluated.

## Running

pytest runs every script with Node (`tests/test_frontend_js.py`; set `CARDS_JS_RUNTIME` to a Node or Electron executable when Node is not installed). On Windows without Node:

```powershell
.\run_tests.ps1                # all tests
.\run_tests.ps1 demo smoke     # only tests whose name contains one of the words
.\run_tests.ps1 -ShowOutput    # also print each test's output
```

The script uses `node` when it is installed. Otherwise it runs VS Code's Electron as Node (`ELECTRON_RUN_AS_NODE=1`). A test fails on a non-zero exit code or a failure marker in its output (`FAIL`, `STILL ON`, `UNKNOWN DEMO CARD`, `REMOVED EFFECT BACK`, `NaN/undefined: n`, …).

## What each test covers

| Test | Covers |
|---|---|
| `smoke_test.js` | Every template chart renders without NaN, undefined or errors |
| `demo_test.js` | Every demo card on the Effekter tab: its effects are present, unknown demo cards are flagged, removed effects stay gone |
| `fx_toggle_test.js` | Each effect disappears when only that effect is switched off |
| `status_test.js` | Status card from the BattMind and CJP dashboards; plan boxes under the plan charts |
| `status_live_test.js` | The status card takes the sensors the integration names (`live`: gauge, battery, house, solar) before guessing, also for the chip colour; power in mW |
| `best_glow_test.js` | The best month glows for any money unit (symbols, kr, Ft, ISO codes), not for other units or with `effects_off: [best]` |
| `status2_test.js` | Status tiles: savings today and this week from history (also across a month change and without history), next plan step, next departure |
| `sky_test.js` | What is behind the gauge in each battery state (sun rays, rings, colours) |
| `solar_test.js` | Solar charging on the BattMind plan curve |
| `price_test.js`, `axis_test.js` | Price axis, sell line, solar axis sharing the zero line |
| `cheapest_test.js` | The plan box *cheapest 3 hours* from real prices only, never from forecast prices |
| `trim_test.js` | `span.trim_to`: the chart starts at the first point of that axis' data when it starts after the span's start |
| `axis_title_color_test.js` | A y-axis title in its `apex_config.title.style.color`; no colour, or no plain colour value, keeps the theme colour |
| `tip_test.js`, `bool_test.js` | Tooltip rows; on/off series shown as On/Off |
| `zoom_demo_test.js`, `zoom2_test.js` | Zoom tab labels; the price forecast chart's zoom centred on now |
| `ana_test.js` | Analysis effects appear only with the analysis flag; the strategy marks only analysis views |
| `batch_test.js` | Analysis features per template chart with realistic data (fan, you-are-here, ghost columns, key figure tiles, heatmap, trend, projection) |
| `batch3_test.js` | Calendar card, strategy inserting it, synced cursor, night and weekend shade |
| `labels_test.js` | Texts of the trend, projection and heatmap; projection without a clear decline |
| `dots_test.js` | Line between points only for averaged bands, not for single measurements |
| `fix3_test.js` | Zoom tabs per chart and language, last year's columns inside the axis, live sensor choice, fitted x axis map |
| `suggest_test.js` | The card picker's suggestion (`getEntitySuggestion`): chart and status card only for the integration's own sensors, and a config the card accepts |
