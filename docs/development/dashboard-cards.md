# Dashboard cards (bundled frontend)

Plan and reference for moving the generated dashboard off third-party Lovelace cards and onto cards that ship inside
the integration. BattMind and Cable Juice Planner follow the same plan; this file is the same in both repositories
except for the names in the examples.

## Decisions (user)

- The dashboard depends on no third-party card: ApexCharts, Config Template, Mushroom, Timer Bar and card-mod are
  all replaced. The generated dashboard uses only the integration's own cards and Home Assistant's built-in cards and
  badges, and no `card_mod` styling.
- The cards ship inside the integration and are available whenever it is installed. They are never published as a
  separate HACS or marketplace card, and the integration never writes Lovelace resources.
- BattMind and Cable Juice Planner each have their own copy of the cards (`battmind-*` and `cjp-*` elements), even
  where they do the same. The copies look and behave the same: general changes are made in both repositories in the
  same change; only integration-specific parts differ.
- The overview has no separate card for `sensor.<prefix>_current_charging_rule`. The status card takes its place, and
  the charging history (`sensor.<prefix>_charging_history`) takes the status card's old place.
- Headings have two levels in both dashboards: a group heading is `heading_style: title` (a span 4 section of its own),
  every section heading `heading_style: subtitle`.
- The overview has a Read more only where it had one before the port.
- A debug tab with every effect and state on demo data is added only when `input_boolean.dezito_show_debug_button`
  exists; its content shows while the boolean is on.
- A user's saved copy of the dashboard is not rewritten. When the generated dashboard changes card types and the user
  has a saved copy, a repair tells them to reset the dashboard to get the new cards.
- The card tests (JavaScript) live in the repository (`tests/frontend/`, the same folder in both).

## Architecture

- File: `custom_components/<domain>/frontend/<prefix>-cards.js` (`battmind-cards.js`, `cjp-cards.js`), one file without a build step. The release zip
  already contains every file under `custom_components/<domain>/`.
- Loading: the integration serves the file with `hass.http.async_register_static_paths` and loads it on every page
  with `frontend.add_extra_js_url`. It registers once per Home Assistant instance (Cable Juice Planner has one entry
  per car; guard in `hass.data`) and removes the URL when the last entry unloads. The URL carries a hash of the file
  content, so a new release is not served from the browser cache.
- Registry swap: Home Assistant frontends before 20261028 (Core before 2026.11) could run the extra modules before their
  scoped registry polyfill replaced `window.customElements`, so the elements sat in a registry the dashboard no longer
  reads (*Custom element doesn't exist*). The shared code watches `window.customElements` for a minute and, when it is
  swapped, defines every element again in the new registry with the same class, then stops (`tests/frontend/registry_swap_test.js`).
- Elements (BattMind): `battmind-chart-card` (apexcharts-card compatible config and history-graph style config),
  `battmind-template-card` (config-template-card compatible), `battmind-status-card`, `battmind-calendar-card`,
  `battmind-demo-card` and `battmind-effects-panel` (the debug tab), and the view strategy
  `ll-strategy-view-battmind-effects`, and `battmind-markdown-card`, `battmind-heading-card` and
  `battmind-progress-card`. Cable Juice Planner has the same set with the `cjp-` prefix, without the calendar (the progress
  card is registered too, as shared code, but its dashboard has no progress bar).
- Global names (the `window` helper object, `window.customCards` entries, the localStorage key for the demo toggles)
  carry the integration prefix. The synced-cursor window event `em-cursor` is shared on purpose, so charts of both
  integrations on one page follow each other; its detail format is identical in both files.
- Card picker: the chart and status cards' `window.customCards` entries carry `getEntitySuggestion` (Home Assistant
  2026.6+), so the picker suggests them for an entity: only for a sensor of the integration itself (its entity
  registry platform), the chart card with the sensor's history for a number or a sensor with a unit, the status card
  for a battery level or a power. Shared code; the other cards have no suggestion.
- Column detail: a click on a column of a chart with column series picks it (`_sel`, one timestamp). The other columns fade to
  30 % and a panel replaces the key-figure tiles above the plot: a tile per series with its value there and the change from the
  point before it, and the total of a stack. A series with `show.in_chart: false` is listed in the panel without being drawn, which
  is how a chart adds more figures of the same row. A second click on the same column clears it. On by default for `analysis: true`
  charts with columns (not the forecast error heatmap); `detail: true` / `false` overrides it. The running month or day is not
  compared with a whole one (the tile says so), and a chart with an x formatter of its own (stand-in dates) has no comparison.
  The panel or the tiles sit in a fixed `.slot` element before the plot: the morphing render pairs children by position, so an
  element that comes and goes in front of the plot would hand the plot's listeners to another element. Shared code; the tests
  are in `tests/frontend/detail_test.js`.
- Presets and the visual editor: a chart card with `preset: <name>` (and optionally `entity:`) needs no series, axes or code of its
  own, so the cards are usable on a page of the user's own. Every card has a visual editor (`static getConfigForm()` with
  `assertConfig`, which sends a card with series of its own, or a status row with options of its own, to the YAML editor). The
  engine is shared code: `expandPreset(config, hass)` builds the full chart config once `hass` exists (the card shows why when it
  cannot: no sensor, a sensor of another kind, no plan yet) and retries when the entity registry or a sensor it waits for changes;
  keys the user sets win over the preset's (`merge`). The chosen sensor must end in the preset's key (`sensor.<base>_<key>`); the
  base of its name decides the sibling sensors and renames the preset's default names (`SPEC.baseDefault`), so a second entry (instance,
  car) or another prefix reads its own sensors. A form's schema is static, so the options of every preset show for every preset.
- The generated presets: every chart of the dashboard template is a preset. `tools/gen_presets.py` (the same file in both
  repositories) reads the template with its includes and writes the presets and their texts (`dashboard.*` in every language)
  between the markers `generated presets` in the cards file; run it after a change of a chart, a text or the tables at the top
  of the script (`NAMES`, `LABELS`, `OPTIONS`, `LIVE_AXES`); `--check` fails when the block is out of date and never edit the block by hand.
  The template stays the one source of every chart: the generated dashboard still carries the full chart configs, and a preset
  is the same chart with what the builder fills in made options: `@@placeholders@@` of the language's texts (Home Assistant's
  language, not the integration's), `price_unit` (empty: Home Assistant's currency as a symbol, the one place a preset reads it, else no unit), `refund` (only the label: the
  card cannot read whether the prices have it off), the period (`graph_span`, else the plan's length from `SPEC.forecast`; a
  plan that is missing or over is an error), the external sensors the builder maps from the config entry (`soc`, `battery_power`,
  `price_sensor`, the Solcast `solar_forecast` with its day sensors derived from today's) and the live sensor of a chart's x axis.
  A sensor left empty leaves out the live marker or key that reads it; Solcast's default ids stay in the chart's code, as the
  builder leaves them. A preset's `need` (the sensor that is the entity of its series, `price_unit` when its title names the unit)
  must be set, else the card says which one. A chart inside a template card (`template: true`, possibly inside a conditional card)
  is evaluated with `evalVariables` and `resolveTemplates`, its condition is left out, and it is built again when a sensor of its
  `entities` or the plan changes (an error then replaces the chart). The builder's text swaps for a virtual car
  (`history_battery_virtual`, `soc_power_*_virtual`) need nothing in a preset: those texts sit in a history-style card (its own `title`),
  in a markdown table and in a "Read more" text (`soc_power_virtual_explain`), and no preset chart uses them (Cable Juice Planner's `tests/test_generated_presets.py` pins that). A chart that is a part of another (`SPLITS` in `tools/gen_presets.py`: the parent's series by index, with their axes, the tooltip's
  `enabledOnSeries` and per-series apex lists following, and optionally the title of one series as its own) is a preset of its own; the dashboard
  keeps the whole chart. Its dropdown text is in `SPLIT_LABELS` (all languages), it finds the integration by its parent's sensor, and
  the parity test compares it with the same split of the built chart. Add a split at the end, never rename one. The provider warning
  next to the price chart is a markdown card, not a chart, so it is not a preset. A preset chart built again (its plan or sensor changed) keeps the user's hidden series, zoom, pan and picked column while its
  period and its series (name and entity) are the same; otherwise it starts over. Preset names are user API: `tests/test_generated_presets.py`
  pins them. `tests/test_generated_presets.py` renders the dashboard in several languages, units and prefixes and
  `tests/frontend/generated_parity.js` compares each chart with the preset card's (with the sensor named and with only the preset chosen),
  and checks the texts of the visual editor. A hand-written preset (`build(options, texts, context)`) is possible and is how
  `tests/frontend/preset_engine_test.js` tests the engine on its own.
- Shared code sits between `/* ---- shared ---- */` and `/* ---- end shared ---- */`. Integration-specific code (status
  tiles and insights, calendar, demo scenarios, element names) is outside those regions.
- Live values come from the card config that the dashboard builder writes from the config entry, not from guessing:
  the "you are here" markers (`live` on the charts, both) and BattMind's status card (`live`: battery level, battery
  power, house consumption, solar production; a sensor that is not configured is left out). Cable Juice Planner's
  status card gets `hero` while the simulation is on; otherwise its rows' units and names decide.
- A row of the status card (an entry of `entities` given as an object) can have `hide_unavailable: true`: the row is left out
  while its entity is unavailable (an entity that exists only for some set-ups, e.g. the charger select of a car). Shared code.
- Battery power under `BAT_IDLE_W` (100 W) is the battery's own standby use, from 100 W it charges or discharges: the
  status card's gauge says idle, the chip says Battery in the neutral colour, and the gauge glow, stripe, sky, icon
  motion and flow dots stay off (the aurora keeps its neutral colours). Shared code.
- Analysis charts carry `analysis: true` in the template; the analysis-only effects need it.
- In-card texts are tables inside the JavaScript, in every dashboard language (`da`, `de`, `en`, `pl`, `uk`; Cable
  Juice Planner also `en-GB`, which falls back to `en`). A Python test checks that every table has the same keys in
  every language.
- The cheapest-hours plan box (under the plan chart) uses real prices only and takes its price unit from the card config (`price_unit`, BattMind) or from a
  price sensor with a currency unit on the card (Cable Juice Planner). The cards never read Home Assistant's currency
  themselves; the dashboard builder writes the unit into the card config (phase 3), and BattMind's `price_unit` text
  follows Home Assistant's currency like the rest of its dashboard. The one exception is a chart preset on a page of the
  user's own: with no `price_unit` it uses the currency symbol (user decision).
- Day, week and month boundaries (the savings tiles, the calendar) use Home Assistant's time zone
  (`hass.config.time_zone`). The plan box times and the chart axes still use the browser's time zone, as the
  apexcharts cards did.
- The debug tab (effect labels, demo view, demo entity names) is Danish only: it is shown only while the developer's
  `input_boolean.dezito_show_debug_button` is on.

## Replacements

| Today | Replacement |
|---|---|
| `custom:apexcharts-card` | `<domain>-chart-card` (same config format) |
| `custom:config-template-card` | `<domain>-template-card` (same config format) |
| status `entities` card | `<domain>-status-card` |
| `history-graph` | `<domain>-chart-card` with the history-graph config |
| Mushroom entity card with the current charging rule | removed (decision above) |
| Mushroom template badges (debug info, recalculate history) | Home Assistant's built-in entity badge with the same tap action and visibility |
| Timer Bar (BattMind's what-if progress) | `battmind-progress-card` (Cable Juice Planner has no progress bar) |
| card-mod on markdown cards | `<domain>-markdown-card` (same markdown; the table and section styles move into its CSS) |
| card-mod on heading cards | `<domain>-heading-card` |

With no third-party card left, the missing-card check (`management/dashboard_cards.py`), its notification and texts, and
the card requirements in README and `docs/getting-started.md` are removed. A saved copy of the dashboard that still uses
a card type of the old generated dashboard (ApexCharts, Config Template, Timer Bar) gets a repair: raised from the saved
copy, re-evaluated when the copy is saved, cleared by a reset, a clean copy, turning the dashboard option off or removing
the entry. A user's own other cards (for example Mushroom or card-mod) do not raise it.

## Status

- Done in both integrations: phases 1 to 5 (the card file with the shared regions and every element above, the loading
  in Python, the template and builder, the read-more texts in every language, the removed card requirements and the
  saved-copy repair) with their Python tests, and phase 6 (the JavaScript tests in `tests/frontend/`, run by
  `tests/test_frontend_js.py`; `tests/test_frontend_shared.py` compares the shared parts with the sibling repository).
- Done: phase 7 (HA-dev: the generated dashboards use only the bundled and built-in cards, the debug tab shows with
  its boolean, the price chart check passes, no errors or blocking calls in the log; checked in the browser) and
  phase 8 (docs, the final reviews and their fixes, the full suites and Ruff). The migration is finished: the
  dashboards no longer use any third-party card.
- Done after the migration: the click on a column, and the presets with the visual editors above (a preset per chart of the
  template; the dashboard itself still uses the full chart configs, switching it to `preset:` cards would need the Python tests
  of the rendered series changed first). Not done: splitting the price chart (price, solar, plan) and the car/battery chart into
  more cards, which changes the template and the dashboard.

## Phases

Both integrations follow the same phases; the status above says where they stand. Cable Juice Planner's
`feature/charger-units` branch also changes the dashboard template and texts: the two meet at its merge.

1. Card file: the cards without the mockup's mirror strategy and without the other integration's parts; shared
   regions marked; the demo and effects code kept for the debug tab.
2. Python: static path and extra JS URL, single registration with several entries, cleanup on unload; tests.
3. Template and builder: card types swapped, `card_mod` removed, built-in badges, `analysis: true` on the analysis
   charts, the calendar after the monthly savings (BattMind), the charging-rule card removed and the status card and
   history moved, the debug view when the boolean exists, live sensors in the card config. `price_chart.yaml` is shared
   through `# @include`; change it in both repositories together and keep `expand_includes()` in sync.
4. Texts: the "Read more" texts of every changed section, in every language (the overview keeps a Read more only where it had
   one before the port).
5. Card requirements: the missing-card check, its repair and texts, README and getting-started; the repair for a saved
   dashboard copy that still uses the old card types.
6. Tests: the rendered dashboard contains only the integration's own cards and built-in types (no `card_mod`, no
   `mushroom-`, `timer-bar-`, `apexcharts-` or `config-template-`); every `custom:` type used is defined in the bundled
   JavaScript; the debug view only with the boolean; in-card text keys per language; the JavaScript tests in
   `tests/frontend/`, run by a pytest wrapper with Node (skipped with a reason when Node is missing; the GitHub runner
   has Node), plus a check that the shared regions match the sibling repository's copy when it is available.
7. HA-dev: apply and check the dashboard, read the log for blocking calls, update the card install list in
   `ha-dev/devcontainer/start.sh`.
8. Docs, reviewer, the full test suite once, Ruff.
9. The same for Cable Juice Planner.
